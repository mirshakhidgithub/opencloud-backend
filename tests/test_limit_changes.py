"""
Changing a self-service account's limits within its paid time.

What must not happen:
  * more resources without paying for the rest of the period, or paying for
    more than is left of it;
  * an increase and a decrease slipped through as one change;
  * a downgrade that takes effect before the period already paid ends, or one
    scheduled while the account uses more than it allows;
  * a paid order applied over a subscription that moved since it was priced;
  * money given back by Paylov leaving what it paid for in place;
  * the quotas left at the old limits after a change.
"""

import json
import base64
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

import pytest
from django.core import mail
from django.utils import timezone

from apps.integrations.paylov import client as paylov
from apps.orders import pricing, quotas, review, services, subscriptions
from apps.orders.models import Order, Payment, Subscription
from test_subscriptions import LIMITS, PRICES, TX, make_subscription, perform, priced  # noqa: F401

CALLBACK = '/api/v1/payments/paylov/callback'
MORE = {**LIMITS, 'vcpu': 4}
LESS = {**LIMITS, 'ssd_gb': 50}


@pytest.fixture
def subscription(priced):  # noqa: F811
    return make_subscription(paid_until=timezone.now() + timedelta(days=20))


@pytest.fixture
def synced(monkeypatch):
    """Quota syncs asked for, by sign-up order id, instead of reaching the cloud."""
    calls = []
    monkeypatch.setattr(subscriptions, '_enqueue_quota_sync', calls.append)
    return calls


@pytest.fixture
def money_in(monkeypatch):
    monkeypatch.setattr(paylov, 'get_transaction', lambda tx: {'id': tx, 'status': 'payed'})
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


def change(client, limits, method=None):
    body = {'limits': limits, **({'method': method} if method else {})}
    return client.post('/api/v1/user/subscription/change', body, content_type='application/json')


# --- what is left of the period ----------------------------------------------


def test_the_rest_of_the_period_is_whole_months_then_days(subscription):
    now = timezone.now().replace(day=10, hour=12, minute=0, second=0, microsecond=0)
    subscription.paid_until = subscriptions.add_months(now, 1) + timedelta(days=5, hours=1)

    months, days, period = subscriptions.remaining(subscription, now)

    assert (months, days) == (1, 6)   # a started day counts
    anchor = subscriptions.add_months(now, 1)
    assert period == (subscriptions.add_months(anchor, 1) - anchor).days


def test_an_upgrade_costs_the_extra_for_what_is_left(subscription):
    now = timezone.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    subscription.paid_until = now + timedelta(days=10)
    _, days, period = subscriptions.remaining(subscription, now)

    quoted = subscriptions.upgrade_quote(subscription, MORE, now)

    extra = PRICES[pricing.Resource.VCPU] * 2 * Decimal(days) / Decimal(period)
    assert Decimal(quoted['total']) == extra.quantize(Decimal('0.01'), ROUND_HALF_UP)
    assert [(line['resource'], line['quantity']) for line in quoted['lines']] == [('vcpu', 2)]


# --- more, now -------------------------------------------------------------------


def test_the_client_orders_more_and_pays_by_card(client, signed_in, subscription):
    signed_in(account='acme')

    response = change(client, MORE)

    assert response.status_code == 201
    data = response.json()['data']
    order = Order.objects.get(pk=data['id'])
    assert (order.kind, order.method, order.subscription) == (Order.UPGRADE, Order.CARD, subscription)
    assert order.basis['from'] == LIMITS and order.basis['to'] == MORE
    assert order.amount_tiyin == subscriptions.upgrade_quote(subscription, MORE)['amountTiyin']
    assert 'paymentUrl' in data
    subscription.refresh_from_db()
    assert subscription.limits == LIMITS   # nothing until it is paid


def test_a_paid_upgrade_raises_the_limits_and_the_quotas(client, subscription, money_in, synced,
                                                        django_capture_on_commit_callbacks):
    order = subscriptions.upgrade(subscription, MORE)

    with django_capture_on_commit_callbacks(execute=True):
        assert perform(client, order).json()['result']['status'] == '0'

    order.refresh_from_db()
    subscription.refresh_from_db()
    assert order.status == Order.APPLIED
    assert subscription.limits == MORE
    assert synced == [subscription.origin_id]
    assert quotas.paid(subscription.origin) == MORE
    assert any('увеличены' in m.subject for m in mail.outbox)


def test_a_quote_names_the_price_without_ordering(client, signed_in, subscription):
    signed_in(account='acme')

    data = client.post('/api/v1/user/subscription/change/quote', {'limits': MORE},
                       content_type='application/json').json()['data']

    assert data['direction'] == 'up'
    assert data['quote']['amountTiyin'] == subscriptions.upgrade_quote(subscription, MORE)['amountTiyin']
    assert not Order.objects.filter(kind=Order.UPGRADE).exists()


def test_more_of_one_and_less_of_another_is_refused(client, signed_in, subscription):
    signed_in(account='acme')

    response = change(client, {**LIMITS, 'vcpu': 4, 'ssd_gb': 50})

    assert response.status_code == 400
    assert response.json()['error']['code'] == 'mixed_change'


def test_an_overdue_account_renews_before_it_changes(client, signed_in, priced):  # noqa: F811
    make_subscription(paid_until=timezone.now() - timedelta(days=1))
    signed_in(account='acme')

    response = change(client, MORE)

    assert response.status_code == 409
    assert response.json()['error']['code'] == 'overdue'


def test_an_upgrade_paid_after_the_subscription_moved_is_held(client, subscription, money_in, synced, monkeypatch,
                                                             django_capture_on_commit_callbacks):
    upgrade = subscriptions.upgrade(subscription, MORE)
    renewal = subscriptions.renew(subscription, 1)
    with django_capture_on_commit_callbacks(execute=True):
        perform(client, renewal, tx='11111111-1111-4111-8111-111111111111')
        perform(client, upgrade)

    upgrade.refresh_from_db()
    subscription.refresh_from_db()
    assert upgrade.status == Order.HELD
    assert subscription.limits == LIMITS   # priced for a shorter period: not applied
    assert any('не применён' in m.subject for m in mail.outbox)

    # The operator gives the money back from the panel.
    monkeypatch.setattr(paylov, 'cancel', lambda tx: None)
    payment = upgrade.payments.get()
    review.refund_by_operator(payment.pk)
    upgrade.refresh_from_db()
    assert upgrade.status == Order.PAYMENT_CANCELLED


# --- fewer, from the next period ----------------------------------------------


def test_a_downgrade_waits_for_the_end_of_the_paid_period(client, signed_in, subscription, usage_is, synced,
                                                          django_capture_on_commit_callbacks):
    signed_in(account='acme')

    response = change(client, LESS)

    assert response.status_code == 200
    subscription.refresh_from_db()
    assert subscription.limits == LIMITS
    assert subscription.pending_limits == LESS
    assert subscription.pending_from == subscription.paid_until

    assert subscriptions.apply_due_downgrades(now=subscription.paid_until - timedelta(minutes=1)) == 0
    with django_capture_on_commit_callbacks(execute=True):
        assert subscriptions.apply_due_downgrades(now=subscription.paid_until) == 1
    subscription.refresh_from_db()
    assert subscription.limits == LESS and not subscription.pending_limits
    assert synced == [subscription.origin_id]


def test_a_renewal_after_a_downgrade_is_priced_at_the_new_limits(subscription, usage_is):
    subscriptions.schedule_downgrade(subscription, LESS)

    order = subscriptions.renew(subscription, 1)

    assert order.amount_tiyin == pricing.quote(LESS, 1)['amountTiyin']


def test_a_downgrade_below_what_is_in_use_is_refused(client, signed_in, subscription, usage_is):
    usage_is(ssd_gb=80)
    signed_in(account='acme')

    response = change(client, LESS)

    assert response.status_code == 409
    error = response.json()['error']
    assert error['code'] == 'usage_exceeds'
    assert error['details']['overLimits'] == [{'resource': 'ssd_gb', 'used': 80, 'limit': 50}]
    subscription.refresh_from_db()
    assert not subscription.pending_limits


def test_no_upgrade_while_a_downgrade_is_scheduled_until_it_is_cancelled(client, signed_in, subscription, usage_is):
    subscriptions.schedule_downgrade(subscription, LESS)
    signed_in(account='acme')

    assert change(client, MORE).json()['error']['code'] == 'downgrade_scheduled'
    assert client.delete('/api/v1/user/subscription/downgrade').status_code == 200
    assert change(client, MORE).status_code == 201


# --- money given back ------------------------------------------------------------


def test_a_reversed_renewal_takes_its_months_back(client, subscription, money_in,
                                                 django_capture_on_commit_callbacks):
    before = subscription.paid_until
    order = subscriptions.renew(subscription, 1)
    with django_capture_on_commit_callbacks(execute=True):
        perform(client, order)

    with django_capture_on_commit_callbacks(execute=True):
        cancel_notice(client, order)

    order.refresh_from_db()
    subscription.refresh_from_db()
    assert order.status == Order.PAYMENT_CANCELLED
    assert subscription.paid_until == before
    assert any('отменена в Paylov' in m.subject for m in mail.outbox)


def test_a_reversed_upgrade_takes_its_limits_back(client, subscription, money_in, synced,
                                                 django_capture_on_commit_callbacks):
    order = subscriptions.upgrade(subscription, MORE)
    with django_capture_on_commit_callbacks(execute=True):
        perform(client, order)

    with django_capture_on_commit_callbacks(execute=True):
        cancel_notice(client, order)

    subscription.refresh_from_db()
    assert subscription.limits == LIMITS
    assert synced == [subscription.origin_id, subscription.origin_id]   # raised, then lowered again
