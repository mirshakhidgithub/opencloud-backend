"""
A self-service account's balance, charged by the day, and its limits changed
against it.

What must not happen:
  * a month charged for more or less than its monthly price;
  * a day charged twice, or a missed day never charged;
  * time paid before the balance lost, or given twice, when it becomes money;
  * more resources without the money for them, or a decrease while the
    account uses more than it allows;
  * money that Paylov does not confirm, or that it gives back, left on the balance;
  * the quotas left at the old limits after a change.
"""

import base64
import json
from datetime import date, datetime, timedelta

import pytest
from django.core import mail
from django.utils import timezone

from apps.integrations.paylov import client as paylov
from apps.orders import quotas, services, subscriptions
from apps.orders.models import LedgerEntry, Order
from apps.orders.subscriptions import LOCAL, day_charge, day_start, local_day, monthly_tiyin
from test_subscriptions import LIMITS, TX, make_subscription, perform, priced  # noqa: F401
from conftest import paylov_record

CALLBACK = '/api/v1/payments/paylov/callback'
MORE = {**LIMITS, 'vcpu': 4}
LESS = {**LIMITS, 'ssd_gb': 50}


def opened(subscription, today=None, balance=None):
    """Open the balance (today paid); `balance` puts that much on it instead."""
    today = today or local_day()
    assert subscriptions.open_balance(subscription, today)
    if balance is not None:
        subscription.balance_tiyin = balance
        subscriptions._refresh_paid_until(subscription)
        subscription.save()
    subscription.refresh_from_db()
    return subscription


@pytest.fixture
def subscription(priced):  # noqa: F811
    return opened(make_subscription(paid_until=timezone.now() + timedelta(days=20)))


@pytest.fixture
def synced(monkeypatch):
    """Quota syncs asked for, by sign-up order id, instead of reaching the cloud."""
    calls = []
    monkeypatch.setattr(subscriptions, '_enqueue_quota_sync', calls.append)
    return calls


@pytest.fixture
def money_in(monkeypatch):
    monkeypatch.setattr(paylov, 'get_transaction', lambda tx: paylov_record(tx))
    monkeypatch.setattr(services, '_enqueue_settlement', lambda order_id: subscriptions.settle(order_id))


@pytest.fixture
def usage_is(monkeypatch):
    def _set(**used):
        monkeypatch.setattr(subscriptions, 'usage', lambda s: {**{k: 0 for k in LIMITS}, **used})
    _set()
    return _set


def cancel_notice(client, order, tx=TX):
    auth = 'Basic ' + base64.b64encode(b'paylov:callback-secret').decode()
    body = {'jsonrpc': '2.0', 'method': 'transaction.cancel',
            'params': {'transaction_id': tx, 'status': 'cancelled', 'account': {'order_id': str(order.pk)}}}
    return client.post(CALLBACK, data=json.dumps(body), content_type='application/json', HTTP_AUTHORIZATION=auth)


def change(client, limits):
    return client.post('/api/v1/user/subscription/change', {'limits': limits}, content_type='application/json')


# --- a day's share ----------------------------------------------------------------


@pytest.mark.parametrize('year, month', [(2027, 1), (2027, 2), (2028, 2), (2027, 4)])
def test_a_months_days_add_up_to_its_price_exactly(year, month):
    monthly = 1_714_800_00 + 7   # not divisible by any month's length
    days = (date(year + month // 12, month % 12 + 1, 1) - date(year, month, 1)).days

    shares = [day_charge(monthly, date(year, month, d)) for d in range(1, days + 1)]

    assert sum(shares) == monthly
    assert max(shares) - min(shares) <= 1


# --- the opening balance ------------------------------------------------------------


def test_paid_time_opens_as_the_money_its_days_cost(priced):  # noqa: F811
    today = date(2027, 3, 10)
    # Paid until 15:00 on 20 March in Tashkent: the 11th to the 20th are paid for.
    subscription = make_subscription(paid_until=datetime(2027, 3, 20, 15, 0, tzinfo=LOCAL))

    opened(subscription, today)

    monthly = monthly_tiyin(LIMITS)
    assert subscription.balance_tiyin == sum(day_charge(monthly, date(2027, 3, d)) for d in range(11, 21))
    assert subscription.charged_through == today
    assert subscription.paid_until == day_start(date(2027, 3, 21))
    assert subscription.ledger.get().kind == LedgerEntry.OPENING
    assert subscriptions.open_balance(subscription, today)   # once
    assert subscription.ledger.count() == 1


def test_time_run_out_opens_as_the_debt_for_the_days_since(priced):  # noqa: F811
    today = date(2027, 3, 10)
    lapsed = datetime(2027, 3, 7, 0, 0, tzinfo=LOCAL)   # the 7th to the 10th unpaid
    subscription = make_subscription(paid_until=lapsed)

    opened(subscription, today)

    monthly = monthly_tiyin(LIMITS)
    assert subscription.balance_tiyin == -sum(day_charge(monthly, date(2027, 3, d)) for d in range(7, 11))
    assert subscription.paid_until == lapsed   # the debt began there, and stays there


def test_a_new_account_opens_with_the_months_its_order_bought(priced):  # noqa: F811
    from apps.signup.models import Applicant

    applicant = Applicant.objects.create(email='c@acme.uz', account_name='acme')
    order = services.create_order(1_00, email='c@acme.uz', applicant=applicant, account_name='acme', months=1,
                                  items={'lines': [{'resource': k, 'quantity': v} for k, v in LIMITS.items()]})
    start = datetime(2027, 3, 1, 10, 0, tzinfo=LOCAL)
    Order.objects.filter(pk=order.pk).update(status=Order.ACTIVE, zadara_domain_id='dom-1', provisioned_at=start)
    order.refresh_from_db()

    subscription = subscriptions.create_for(order)

    # 1 March is paid (today), the 2nd to the 31st are the opening balance.
    monthly = monthly_tiyin(LIMITS)
    assert subscription.balance_tiyin == monthly - day_charge(monthly, date(2027, 3, 1))
    assert subscription.paid_until == day_start(date(2027, 4, 1))


# --- the daily charge -----------------------------------------------------------------


def test_each_day_is_charged_once_and_missed_days_are_caught_up(priced):  # noqa: F811
    subscription = opened(make_subscription(), date(2027, 3, 10), balance=10_000_000_00)
    monthly = monthly_tiyin(LIMITS)

    assert subscriptions.charge_due(now=day_start(date(2027, 3, 13)) + timedelta(hours=1))['charged'] == 3
    assert subscriptions.charge_due(now=day_start(date(2027, 3, 13)) + timedelta(hours=5))['charged'] == 0

    subscription.refresh_from_db()
    charges = subscription.ledger.filter(kind=LedgerEntry.CHARGE)
    assert sorted(c.day for c in charges) == [date(2027, 3, 11), date(2027, 3, 12), date(2027, 3, 13)]
    assert subscription.balance_tiyin == 10_000_000_00 - sum(day_charge(monthly, c.day) for c in charges)
    assert subscription.charged_through == date(2027, 3, 13)


def test_a_balance_that_runs_out_becomes_a_debt_from_that_day(priced):  # noqa: F811
    monthly = monthly_tiyin(LIMITS)
    one_day = day_charge(monthly, date(2027, 3, 11))
    subscription = opened(make_subscription(), date(2027, 3, 10), balance=one_day)
    assert subscription.paid_until == day_start(date(2027, 3, 12))

    subscriptions.charge_due(now=day_start(date(2027, 3, 14)) + timedelta(hours=1))

    subscription.refresh_from_db()
    assert subscription.balance_tiyin < 0
    assert subscription.paid_until == day_start(date(2027, 3, 12))


# --- money in -------------------------------------------------------------------------


def test_a_top_up_pays_the_debt_first(client, priced, money_in, django_capture_on_commit_callbacks):  # noqa: F811
    subscription = opened(make_subscription(), balance=-100_000_00)
    order = subscriptions.renew(subscription, 1)

    with django_capture_on_commit_callbacks(execute=True):
        perform(client, order)

    subscription.refresh_from_db()
    assert subscription.balance_tiyin == order.amount_tiyin - 100_000_00
    assert subscription.paid_until > timezone.now()
    assert subscription.ledger.filter(kind=LedgerEntry.PAYMENT, order=order).exists()
    assert any('погашен долг' in m.body for m in mail.outbox)


def test_a_top_up_with_more_switches_to_it_once_paid(client, signed_in, subscription, money_in, synced,
                                                    django_capture_on_commit_callbacks):
    signed_in(account='acme')
    response = client.post('/api/v1/user/subscription/renew', {'months': 1, 'limits': MORE},
                           content_type='application/json')
    assert response.status_code == 201
    order = Order.objects.get(pk=response.json()['data']['id'])
    assert order.amount_tiyin == monthly_tiyin(MORE)
    subscription.refresh_from_db()
    assert subscription.limits == LIMITS   # nothing until it is paid

    with django_capture_on_commit_callbacks(execute=True):
        perform(client, order)

    subscription.refresh_from_db()
    assert subscription.limits == MORE
    assert synced == [subscription.origin_id]
    assert quotas.paid(subscription.origin) == MORE


def test_a_top_up_priced_at_limits_that_moved_since_only_credits(client, subscription, money_in, synced,
                                                                usage_is, django_capture_on_commit_callbacks):
    order = subscriptions.renew(subscription, 1, limits=MORE)
    subscriptions.change(subscription, LESS)
    before = Order.objects.get(pk=order.pk)
    subscription.refresh_from_db()
    balance = subscription.balance_tiyin

    with django_capture_on_commit_callbacks(execute=True):
        perform(client, before)

    subscription.refresh_from_db()
    assert subscription.limits == LESS
    assert subscription.balance_tiyin == balance + order.amount_tiyin


def test_an_upgrade_ordered_before_the_balance_is_credited_and_applied(client, subscription, money_in, synced,
                                                                      django_capture_on_commit_callbacks):
    order = services.create_order(500_00, applicant=subscription.applicant, account_name='acme')
    Order.objects.filter(pk=order.pk).update(
        kind=Order.UPGRADE, subscription=subscription, basis={'from': LIMITS, 'to': MORE, 'paidUntil': 'x'}
    )
    order.refresh_from_db()
    balance = subscription.balance_tiyin

    with django_capture_on_commit_callbacks(execute=True):
        perform(client, order)

    subscription.refresh_from_db()
    assert subscription.limits == MORE
    extra = subscription.ledger.filter(kind=LedgerEntry.CHANGE).first()
    assert subscription.balance_tiyin == balance + 500_00 + (extra.amount_tiyin if extra else 0)


def test_money_paylov_gives_back_leaves_the_balance(client, subscription, money_in,
                                                    django_capture_on_commit_callbacks):
    balance = subscription.balance_tiyin
    order = subscriptions.renew(subscription, 1)
    with django_capture_on_commit_callbacks(execute=True):
        perform(client, order)

    with django_capture_on_commit_callbacks(execute=True):
        cancel_notice(client, order)

    order.refresh_from_db()
    subscription.refresh_from_db()
    assert order.status == Order.PAYMENT_CANCELLED
    assert subscription.balance_tiyin == balance
    assert subscription.ledger.filter(kind=LedgerEntry.REVERSAL, amount_tiyin=-order.amount_tiyin).exists()
    assert any('отменена в Paylov' in m.subject for m in mail.outbox)


# --- changing the limits ----------------------------------------------------------------


def test_fewer_resources_cost_less_from_tomorrow(client, signed_in, subscription, usage_is, synced,
                                                 django_capture_on_commit_callbacks):
    signed_in(account='acme')
    balance, paid_until = subscription.balance_tiyin, subscription.paid_until

    with django_capture_on_commit_callbacks(execute=True):
        response = change(client, LESS)

    assert response.status_code == 200
    subscription.refresh_from_db()
    assert subscription.limits == LESS
    assert subscription.balance_tiyin == balance        # today was used: nothing back
    assert subscription.paid_until > paid_until         # the money lasts longer
    assert synced == [subscription.origin_id]
    assert any('изменены' in m.subject for m in mail.outbox)


def test_fewer_than_in_use_is_refused(client, signed_in, subscription, usage_is):
    usage_is(ssd_gb=80)
    signed_in(account='acme')

    response = change(client, LESS)

    assert response.status_code == 409
    error = response.json()['error']
    assert error['code'] == 'usage_exceeds'
    assert error['details']['overLimits'] == [{'resource': 'ssd_gb', 'used': 80, 'limit': 50}]
    subscription.refresh_from_db()
    assert subscription.limits == LIMITS


def test_more_resources_charge_the_rest_of_today_at_once(client, signed_in, subscription, synced):
    signed_in(account='acme')
    balance, paid_until = subscription.balance_tiyin, subscription.paid_until
    today = local_day()
    extra = day_charge(monthly_tiyin(MORE), today) - day_charge(monthly_tiyin(LIMITS), today)

    response = change(client, MORE)

    assert response.status_code == 200
    subscription.refresh_from_db()
    assert subscription.limits == MORE
    assert subscription.balance_tiyin == balance - extra
    assert subscription.ledger.get(kind=LedgerEntry.CHANGE).amount_tiyin == -extra
    assert subscription.paid_until < paid_until


def test_more_without_the_money_for_tomorrow_is_refused(client, signed_in, priced):  # noqa: F811
    opened(make_subscription(), balance=0)
    signed_in(account='acme')

    response = change(client, MORE)

    assert response.status_code == 409
    error = response.json()['error']
    assert error['code'] == 'insufficient_balance'
    assert error['details']['needTiyin'] > 0


def test_more_of_one_and_less_of_another_is_one_change(client, signed_in, subscription, usage_is, synced):
    signed_in(account='acme')

    response = change(client, {**LIMITS, 'vcpu': 4, 'ssd_gb': 50})

    assert response.status_code == 200
    subscription.refresh_from_db()
    assert subscription.limits == {**LIMITS, 'vcpu': 4, 'ssd_gb': 50}


def test_the_same_limits_are_no_change(client, signed_in, subscription):
    signed_in(account='acme')

    assert change(client, LIMITS).json()['error']['code'] == 'no_change'


def test_a_quote_says_what_a_change_costs_without_making_it(client, signed_in, subscription, usage_is):
    signed_in(account='acme')

    data = client.post('/api/v1/user/subscription/change/quote', {'limits': MORE},
                       content_type='application/json').json()['data']

    tomorrow = local_day() + timedelta(days=1)
    assert data['direction'] == 'up'
    assert data['dailyAfterTiyin'] == day_charge(monthly_tiyin(MORE), tomorrow)
    assert data['monthlyAfterTiyin'] == monthly_tiyin(MORE)
    assert data['enough'] is True and data['needTiyin'] == 0
    assert [t['months'] for t in data['topUps']] == [1, 3, 6, 12]
    subscription.refresh_from_db()
    assert subscription.limits == LIMITS


def test_the_cabinet_shows_the_balance_and_its_movements(client, signed_in, subscription):
    signed_in(account='acme')

    data = client.get('/api/v1/user/subscription').json()['data']

    assert data['balanceTiyin'] == subscription.balance_tiyin
    assert data['dailyTiyin'] == day_charge(monthly_tiyin(LIMITS), local_day() + timedelta(days=1))
    assert [e['kind'] for e in data['ledger']] == ['opening']
