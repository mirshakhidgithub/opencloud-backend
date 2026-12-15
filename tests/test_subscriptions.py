"""
A self-service account's paid time after its first order.

What must not happen:
  * time added for money Paylov does not confirm, or added twice;
  * a late payment buying time from today, skipping the days used unpaid;
  * a renewal waiting for an operator, or an operator approving one;
  * a private person invoiced for bank transfer, or a transfer marked by
    someone who may not touch money;
  * one account seeing or paying another's renewals;
  * a reminder sent twice.
"""

import json
from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import base64
import pytest
from django.core import mail
from django.utils import timezone

from apps.billing.models import Resource, Tariff, TariffRate
from apps.integrations.paylov import client as paylov
from apps.orders import pricing, provisioning, review, services, subscriptions
from apps.orders.models import Order, Payment, Subscription
from apps.platform_admin.models import FINANCE, OPS
from apps.signup.models import Applicant

PRICES = {
    Resource.VCPU: Decimal('46000'),
    Resource.RAM_GB: Decimal('12600'),
    Resource.SSD_GB: Decimal('1900'),
    Resource.HDD_GB: Decimal('500'),
    Resource.ELASTIC_IP: Decimal('50000'),
}
LIMITS = {'vcpu': 2, 'ram_gb': 4, 'ssd_gb': 100, 'elastic_ip': 1}
CALLBACK = '/api/v1/payments/paylov/callback'
TX = '7d4f8a6e-1c2b-4e3f-9a8b-0c1d2e3f4a5b'


@pytest.fixture
def priced(db):
    tariff = Tariff.objects.create(name='Default', currency='UZS')
    for resource, price in PRICES.items():
        TariffRate.objects.create(tariff=tariff, resource=resource, price_per_month=price)
    return tariff


def make_subscription(account='acme', kind=Applicant.INDIVIDUAL, paid_until=None, email='client@acme.uz'):
    applicant = Applicant.objects.create(email=email, account_name=account, kind=kind)
    origin = services.create_order(1_00, email=email, applicant=applicant, account_name=account)
    Order.objects.filter(pk=origin.pk).update(status=Order.ACTIVE, zadara_domain_id=f'dom-{account}')
    return Subscription.objects.create(
        origin=origin,
        applicant=applicant,
        account_name=account,
        zadara_domain_id=f'dom-{account}',
        limits=dict(LIMITS),
        paid_until=paid_until or timezone.now() + timedelta(days=10),
    )


@pytest.fixture
def subscription(priced):
    return make_subscription()


@pytest.fixture
def paylov_confirms(monkeypatch):
    monkeypatch.setattr(paylov, 'get_transaction', lambda tx: {'id': tx, 'status': 'payed'})


@pytest.fixture
def settle_inline(monkeypatch):
    """The worker, run in place: what the callback queues happens at once."""
    monkeypatch.setattr(services, '_enqueue_settlement', lambda order_id: subscriptions.settle(order_id))


def perform(client, order, tx=TX):
    auth = 'Basic ' + base64.b64encode(b'paylov:callback-secret').decode()
    body = {
        'jsonrpc': '2.0', 'id': 1, 'method': 'transaction.perform',
        'params': {'transaction_id': tx, 'account': {'order_id': order.pk}, 'amount': order.amount_tiyin // 100,
                   'amount_tiyin': order.amount_tiyin, 'currency': 860},
    }
    return client.post(CALLBACK, data=json.dumps(body), content_type='application/json', HTTP_AUTHORIZATION=auth)


# --- created with the account -------------------------------------------------


def test_an_active_signup_order_gets_its_subscription(db):
    applicant = Applicant.objects.create(email='c@acme.uz', account_name='acme')
    order = services.create_order(
        1_00, email='c@acme.uz', applicant=applicant, account_name='acme', months=3,
        items={'lines': [{'resource': 'vcpu', 'quantity': 2}, {'resource': 'ram_gb', 'quantity': 4}]},
    )
    start = datetime(2027, 1, 31, 9, 0, tzinfo=dt_timezone.utc)
    Order.objects.filter(pk=order.pk).update(status=Order.ACTIVE, zadara_domain_id='dom-1', provisioned_at=start)
    order.refresh_from_db()

    subscription = subscriptions.create_for(order)
    assert subscriptions.create_for(order) == subscription   # twice is once

    assert subscription.limits == {'vcpu': 2, 'ram_gb': 4}
    assert subscription.paid_until == datetime(2027, 4, 30, 9, 0, tzinfo=dt_timezone.utc)
    assert subscription.account_name == 'acme'


def test_an_order_made_by_hand_gets_none(db):
    order = services.create_order(1_00)
    Order.objects.filter(pk=order.pk).update(status=Order.ACTIVE, zadara_domain_id='dom-x')
    order.refresh_from_db()

    assert subscriptions.create_for(order) is None


@pytest.mark.parametrize('start, months, end', [
    (date(2027, 1, 31), 1, date(2027, 2, 28)),
    (date(2028, 1, 31), 1, date(2028, 2, 29)),
    (date(2027, 11, 15), 3, date(2028, 2, 15)),
    (date(2027, 6, 30), 12, date(2028, 6, 30)),
])
def test_months_are_calendar_months(start, months, end):
    assert subscriptions.add_months(start, months) == end


# --- the cabinet ----------------------------------------------------------------


def test_the_client_sees_their_paid_time(client, signed_in, subscription):
    signed_in(account='acme')

    data = client.get('/api/v1/user/subscription').json()['data']

    assert data['accountName'] == 'acme'
    assert data['limits'] == LIMITS
    assert data['overdue'] is False
    assert data['monthly']['amountTiyin'] == pricing.quote(LIMITS, 1)['amountTiyin']
    assert data['terms'] == [1, 3, 6, 12]
    assert [(p['months'], p['amountTiyin']) for p in data['prices']] == [
        (m, pricing.quote(LIMITS, m)['amountTiyin']) for m in (1, 3, 6, 12)
    ]
    assert data['bankDetails'] is None   # a private person pays by card


def test_an_account_without_a_subscription_is_told_so(client, signed_in, db):
    signed_in(account='legacy')

    assert client.get('/api/v1/user/subscription').json() == {'data': None}
    assert client.post('/api/v1/user/subscription/renew', {'months': 1}, content_type='application/json').status_code == 404


def test_renewal_by_card_is_an_order_for_the_same_limits(client, signed_in, subscription):
    signed_in(account='acme')

    response = client.post('/api/v1/user/subscription/renew', {'months': 3}, content_type='application/json')

    assert response.status_code == 201
    data = response.json()['data']
    order = Order.objects.get(pk=data['id'])
    assert (order.kind, order.method, order.subscription, order.months) == (Order.RENEWAL, Order.CARD, subscription, 3)
    assert order.amount_tiyin == pricing.quote(LIMITS, 3)['amountTiyin']
    assert order.applicant == subscription.applicant

    encoded = data['paymentUrl'].rsplit('/', 1)[1]
    query = parse_qs(base64.b64decode(encoded).decode())
    assert query['return_url'] == [f'https://cabinet.test/console/billing?order={order.pk}']


def test_a_term_outside_the_list_is_refused(client, signed_in, subscription):
    signed_in(account='acme')

    response = client.post('/api/v1/user/subscription/renew', {'months': 2}, content_type='application/json')

    assert response.status_code == 400


def test_one_account_cannot_see_anothers_renewal(client, signed_in, subscription):
    other = make_subscription(account='other', email='x@other.uz')
    theirs = subscriptions.renew(other, 1)
    signed_in(account='acme')

    assert client.get(f'/api/v1/user/subscription/orders/{theirs.pk}').status_code == 404


# --- money in -------------------------------------------------------------------


def test_a_paid_renewal_extends_the_subscription_with_nobody_approving(
    client, subscription, paylov_confirms, settle_inline, django_capture_on_commit_callbacks
):
    before = subscription.paid_until
    order = subscriptions.renew(subscription, 1)

    with django_capture_on_commit_callbacks(execute=True):
        assert perform(client, order).json()['result']['status'] == '0'

    order.refresh_from_db()
    subscription.refresh_from_db()
    assert order.status == Order.APPLIED
    assert subscription.paid_until == subscriptions.add_months(before, 1)
    to_client = [m for m in mail.outbox if m.to == ['client@acme.uz']]
    assert len(to_client) == 1 and 'оплачен до' in to_client[0].subject
    assert not any('ждёт решения' in m.subject for m in mail.outbox)


def test_a_late_payment_pays_for_the_days_used_first(client, priced, paylov_confirms, settle_inline,
                                                    django_capture_on_commit_callbacks):
    lapsed = timezone.now() - timedelta(days=5)
    subscription = make_subscription(paid_until=lapsed)
    order = subscriptions.renew(subscription, 1)

    with django_capture_on_commit_callbacks(execute=True):
        perform(client, order)

    subscription.refresh_from_db()
    # From where it stood, not from today: the five days were used.
    assert subscription.paid_until == subscriptions.add_months(lapsed, 1)
    assert any('Задолженность' in m.body for m in mail.outbox)


def test_money_paylov_does_not_confirm_extends_nothing(client, subscription, settle_inline, monkeypatch,
                                                      django_capture_on_commit_callbacks):
    monkeypatch.setattr(paylov, 'get_transaction', lambda tx: None)
    before = subscription.paid_until
    order = subscriptions.renew(subscription, 1)

    with django_capture_on_commit_callbacks(execute=True):
        perform(client, order)

    order.refresh_from_db()
    subscription.refresh_from_db()
    assert order.status == Order.PAID
    assert subscription.paid_until == before


def test_the_verifier_applies_it_once_paylov_confirms(client, subscription, monkeypatch,
                                                     django_capture_on_commit_callbacks):
    from apps.orders import tasks

    monkeypatch.setattr(services, '_enqueue_settlement', lambda order_id: None)   # the worker was down
    order = subscriptions.renew(subscription, 1)
    with django_capture_on_commit_callbacks(execute=True):
        perform(client, order)
    monkeypatch.setattr(paylov, 'get_transaction', lambda tx: {'id': tx, 'status': 'payed'})
    before = subscription.paid_until

    assert tasks.verify_payments()['renewed'] == 1
    assert tasks.verify_payments()['renewed'] == 0   # once

    subscription.refresh_from_db()
    assert subscription.paid_until == subscriptions.add_months(before, 1)


def test_an_operator_cannot_approve_or_reject_a_renewal(client, subscription, monkeypatch,
                                                       django_capture_on_commit_callbacks):
    monkeypatch.setattr(services, '_enqueue_settlement', lambda order_id: None)
    order = subscriptions.renew(subscription, 1)
    with django_capture_on_commit_callbacks(execute=True):
        perform(client, order)

    with pytest.raises(review.ReviewError) as approve:
        review.approve(order.pk, 'ops@opencloud.uz')
    with pytest.raises(review.ReviewError) as reject:
        review.reject(order.pk, 'ops@opencloud.uz', 'no')

    assert approve.value.code == reject.value.code == 'not_a_signup'


# --- bank transfer --------------------------------------------------------------


def test_a_private_person_is_not_invoiced_for_transfer(client, signed_in, subscription):
    signed_in(account='acme')

    response = client.post('/api/v1/user/subscription/renew', {'months': 1, 'method': 'bank'},
                           content_type='application/json')

    assert response.status_code == 400
    assert response.json()['error']['code'] == 'bank_for_companies'


@pytest.fixture
def company(priced):
    return make_subscription(account='corp', kind=Applicant.COMPANY, email='buh@corp.uz')


def test_a_company_gets_a_transfer_invoice_with_days_to_pay(client, signed_in, company):
    signed_in(account='corp')

    assert client.get('/api/v1/user/subscription').json()['data']['bankDetails'].startswith('OpenCloud LLC')
    response = client.post('/api/v1/user/subscription/renew', {'months': 1, 'method': 'bank'},
                           content_type='application/json')

    assert response.status_code == 201
    data = response.json()['data']
    assert 'paymentUrl' not in data
    order = Order.objects.get(pk=data['id'])
    assert order.method == Order.BANK
    assert order.expires_at > timezone.now() + timedelta(days=9)


@pytest.mark.urls('config.urls_admin')
def test_finance_marks_a_transfer_received_and_the_time_is_added(client, platform_client, company):
    order = subscriptions.renew(company, 3, Order.BANK)
    before = company.paid_until
    platform_client(role=FINANCE)

    response = client.post(f'/api/v1/platform/orders/{order.pk}/transfer-received', {'reference': 'PP-1442'},
                           content_type='application/json')

    assert response.status_code == 200
    order.refresh_from_db()
    company.refresh_from_db()
    assert order.status == Order.APPLIED
    assert company.paid_until == subscriptions.add_months(before, 3)
    payment = order.payments.get()
    assert (payment.provider, payment.verified_at is not None) == (Payment.BANK, True)
    assert payment.payload['reference'] == 'PP-1442'

    again = client.post(f'/api/v1/platform/orders/{order.pk}/transfer-received', {'reference': 'PP-1442'},
                        content_type='application/json')
    assert again.status_code == 409
    company.refresh_from_db()
    assert company.paid_until == subscriptions.add_months(before, 3)


@pytest.mark.urls('config.urls_admin')
def test_operations_may_not_mark_money_received(client, platform_client, company):
    order = subscriptions.renew(company, 1, Order.BANK)
    platform_client(role=OPS, email='ops@opencloud.uz')

    response = client.post(f'/api/v1/platform/orders/{order.pk}/transfer-received', {'reference': 'PP-1'},
                           content_type='application/json')

    assert response.status_code == 403


@pytest.mark.urls('config.urls_admin')
def test_a_card_order_cannot_be_marked_as_a_transfer(client, platform_client, company):
    order = subscriptions.renew(company, 1, Order.CARD)
    platform_client(role=FINANCE)

    response = client.post(f'/api/v1/platform/orders/{order.pk}/transfer-received', {'reference': 'PP-1'},
                           content_type='application/json')

    assert response.status_code == 409


@pytest.mark.urls('config.urls_admin')
def test_operators_list_overdue_accounts(client, platform_client, priced):
    make_subscription(account='late', paid_until=timezone.now() - timedelta(days=1), email='l@late.uz')
    make_subscription(account='fine', email='f@fine.uz')
    platform_client(role=OPS)

    rows = client.get('/api/v1/platform/subscriptions?overdue=1').json()['data']

    assert [r['accountName'] for r in rows] == ['late']
    assert rows[0]['overdue'] is True


# --- reminders ------------------------------------------------------------------


def reminders_on(day):
    return subscriptions.send_reminders(today=day)['sent']


def test_reminders_go_out_once_per_stage(priced):
    # 18:59 UTC on the 20th is 23:59 on the 20th in Tashkent.
    make_subscription(paid_until=datetime(2027, 3, 20, 18, 59, tzinfo=dt_timezone.utc))

    assert reminders_on(date(2027, 3, 12)) == 0     # 8 days out
    assert reminders_on(date(2027, 3, 13)) == 1     # 7
    assert reminders_on(date(2027, 3, 14)) == 0     # still the 7-day stage
    assert reminders_on(date(2027, 3, 17)) == 1     # 3
    assert reminders_on(date(2027, 3, 20)) == 1     # the last day
    assert reminders_on(date(2027, 3, 21)) == 1     # lapsed
    assert reminders_on(date(2027, 3, 25)) == 0

    subjects = [m.subject for m in mail.outbox]
    assert sum('заканчивается' in s for s in subjects) == 3
    assert any('сегодня' in s for s in subjects)
    assert any(s.startswith('[OpenCloud]') and 'физлицо' in s for s in subjects)


def test_a_missed_day_sends_the_current_stage_only(priced):
    make_subscription(paid_until=datetime(2027, 3, 20, 12, 0, tzinfo=dt_timezone.utc))

    assert reminders_on(date(2027, 3, 18)) == 1     # the first run is 2 days out
    assert len(mail.outbox) == 1 and 'через 2 дн.' in mail.outbox[0].subject


def test_a_renewal_starts_the_reminders_over(priced):
    subscription = make_subscription(paid_until=datetime(2027, 3, 20, 12, 0, tzinfo=dt_timezone.utc))
    reminders_on(date(2027, 3, 13))
    subscription.paid_until = subscriptions.add_months(subscription.paid_until, 1)
    subscription.save()

    assert reminders_on(date(2027, 4, 13)) == 1


# --- the account is created ----------------------------------------------------


def test_provisioning_an_account_gives_it_a_subscription(monkeypatch, db):
    applicant = Applicant.objects.create(email='c@acme.uz', account_name='acme')
    order = services.create_order(
        1_00, email='c@acme.uz', applicant=applicant, account_name='acme',
        items={'lines': [{'resource': 'vcpu', 'quantity': 1}]},
    )
    Order.objects.filter(pk=order.pk).update(status=Order.APPROVED, zadara_domain_id='dom-acme')

    def done(order, token):
        pass

    monkeypatch.setattr(provisioning, 'STEPS', (('noop', done),))
    monkeypatch.setattr(provisioning, '_check_config', lambda: None)
    monkeypatch.setattr(provisioning.cloud, 'provisioner_token', lambda force=False: 'tok')
    monkeypatch.setattr(provisioning, '_invite', lambda order: True)

    provisioning.provision(order.pk)

    assert Subscription.objects.get(origin=order).limits == {'vcpu': 1}
