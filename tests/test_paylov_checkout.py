"""
Paying for an order through Paylov Checkout.

The money path has few moving parts and every one of them fails expensively:

  * a callback that is not from Paylov marks an order paid;
  * a link the customer edited pays 1 sum for a 1 000 000 sum package;
  * a retried `perform` records the same money twice, or a second checkout's
    money disappears without anyone owing it back;
  * an order that is paid is never confirmed against Paylov's own records.
"""

import base64
import json
from datetime import timedelta
from urllib.parse import parse_qs

import pytest
from django.utils import timezone

from apps.integrations.paylov import checkout
from apps.integrations.paylov import client as paylov
from apps.integrations.paylov.exceptions import PaylovError
from apps.orders import services, tasks
from apps.orders.models import Order, Payment
from conftest import paylov_record

URL = '/api/v1/payments/paylov/callback'
TX = '9bd1a92b-5cce-47c8-a2df-99a20836ab9e'
TX2 = '1f0e6c3a-77d2-4c1b-b1f5-6a0c2e4d8b90'


def basic(login='paylov', password='callback-secret'):
    return 'Basic ' + base64.b64encode(f'{login}:{password}'.encode()).decode()


def call(client, method, params, *, auth=None, rpc_id=1234567):
    body = {'jsonrpc': '2.0', 'id': rpc_id, 'method': method, 'params': params}
    return client.post(URL, data=json.dumps(body), content_type='application/json', HTTP_AUTHORIZATION=auth or basic())


def params(order, *, amount_tiyin=None, currency=860, transaction_id=None):
    amount = order.amount_tiyin if amount_tiyin is None else amount_tiyin
    p = {'account': {'order_id': order.pk}, 'amount': amount // 100, 'amount_tiyin': amount, 'currency': currency}
    if transaction_id:
        p['transaction_id'] = transaction_id
    return p


def status(response):
    return response.json()['result']['status']


@pytest.fixture
def order(db):
    return services.create_order(50_000, email='client@acme.uz')  # 500 sum


# --- the link -----------------------------------------------------------------


def test_link_carries_the_order_amount_in_tiyin(order):
    url = services.payment_url(order)

    assert url.startswith('https://checkout.paylov.test/checkout/create/')
    query = parse_qs(base64.b64decode(url.rsplit('/', 1)[1]).decode())
    assert query['merchant_id'] == ['6f1c2a8e-0b7d-4c55-9a4e-2f3b1d0c9e77']
    assert query['amount'] == ['50000']
    assert query['amount_in_tiyin'] == ['True']
    assert query['currency_id'] == ['860']
    assert query['account.order_id'] == [str(order.pk)]
    assert query['return_url'] == [f'https://cabinet.test/orders/payment-return?order={order.pk}']


def test_no_link_for_an_order_that_cannot_be_paid(order):
    order.status = Order.PAID
    order.save()

    with pytest.raises(ValueError):
        services.payment_url(order)


def test_no_link_without_a_merchant(order, settings):
    settings.PAYLOV_MERCHANT_ID = ''

    with pytest.raises(PaylovError):
        checkout.payment_url(order.pk, order.amount_tiyin)


# --- who may call -------------------------------------------------------------


@pytest.mark.parametrize(
    'auth',
    [
        '',
        basic(password='wrong'),
        basic(login='someone-else'),
        'Bearer callback-secret',
        'Basic !!!not-base64!!!',
    ],
)
def test_callback_refuses_anyone_without_paylovs_credentials(client, order, auth):
    response = call(client, 'transaction.perform', params(order, transaction_id=TX), auth=auth or 'Basic ')

    assert response.status_code == 401
    order.refresh_from_db()
    assert order.status == Order.AWAITING_PAYMENT
    assert not Payment.objects.exists()


def test_callback_refuses_everyone_when_no_credentials_are_configured(client, order, settings):
    settings.PAYLOV_CALLBACK_LOGIN = ''
    settings.PAYLOV_CALLBACK_PASSWORD = ''

    response = call(client, 'transaction.perform', params(order, transaction_id=TX), auth=basic('', ''))

    assert response.status_code == 401
    assert not Payment.objects.exists()


def test_callback_takes_no_get(client, db):
    assert client.get(URL, HTTP_AUTHORIZATION=basic()).status_code == 405


def test_callback_answers_bare_json_rpc(client, order):
    response = call(client, 'transaction.check', params(order), rpc_id=42)

    assert response.status_code == 200
    assert response.json() == {'jsonrpc': '2.0', 'id': 42, 'result': {'status': '0', 'statusText': 'OK'}}


def test_malformed_requests_get_json_rpc_errors(client, db):
    bad_json = client.post(URL, data='{nope', content_type='application/json', HTTP_AUTHORIZATION=basic())
    unknown = call(client, 'transaction.steal', {})
    no_params = client.post(
        URL,
        data=json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'transaction.check', 'params': []}),
        content_type='application/json',
        HTTP_AUTHORIZATION=basic(),
    )

    assert bad_json.json()['error']['code'] == -32700
    assert unknown.json()['error']['code'] == -32601
    assert no_params.json()['error']['code'] == -32602


# --- transaction.check --------------------------------------------------------


def test_check_accepts_the_exact_amount(client, order):
    assert status(call(client, 'transaction.check', params(order))) == '0'


@pytest.mark.parametrize('amount_tiyin', [100, 49_999, 50_001, 5_000_000])
def test_check_refuses_any_other_amount(client, order, amount_tiyin):
    assert status(call(client, 'transaction.check', params(order, amount_tiyin=amount_tiyin))) == '5'


def test_check_refuses_another_currency(client, order):
    assert status(call(client, 'transaction.check', params(order, currency=840))) == '5'


def test_check_does_not_round_tiyin_away(client, db):
    order = services.create_order(50_050)  # 500.50 sum

    assert status(call(client, 'transaction.check', params(order, amount_tiyin=50_000))) == '5'


@pytest.mark.parametrize('account', [{}, {'order_id': 999_999}, {'order_id': 'abc'}, {'order_id': True}, None])
def test_check_unknown_order(client, db, account):
    p = {'account': account, 'amount': 500, 'amount_tiyin': 50_000, 'currency': 860}

    assert status(call(client, 'transaction.check', p)) == '303'


def test_unknown_order_is_logged_with_what_paylov_sent(client, db, caplog):
    # A list, as Paylov's own transaction API shows `account`: not our shape.
    account = [{'name': 'order_id', 'value': '10'}]
    p = {'account': account, 'amount': 500, 'amount_tiyin': 50_000, 'currency': 860}

    with caplog.at_level('WARNING', logger='payments'):
        assert status(call(client, 'transaction.check', p)) == '303'

    message = caplog.records[-1].getMessage()
    assert 'paylov check: order not found' in message
    assert "'name': 'order_id'" in message and "'value': '10'" in message
    assert "['account', 'amount', 'amount_tiyin', 'currency']" in message


def test_perform_without_order_id_is_logged(client, db, caplog):
    p = {'transaction_id': '5f1c1c9e-3a1b-4c2d-9e8f-0a1b2c3d4e5f', 'account': {'order': 7}, 'amount_tiyin': 50_000, 'currency': 860}

    with caplog.at_level('WARNING', logger='payments'):
        assert status(call(client, 'transaction.perform', p)) == '303'

    assert "paylov perform: order not found (account={'order': 7}" in caplog.records[-1].getMessage()


def test_check_refuses_a_paid_order(client, order):
    order.status = Order.PAID
    order.save()

    response = call(client, 'transaction.check', params(order))
    assert response.json()['result'] == {'status': '+1', 'statusText': 'order_already_paid'}


def test_check_refuses_an_expired_order(client, order):
    order.expires_at = timezone.now() - timedelta(seconds=1)
    order.save()

    response = call(client, 'transaction.check', params(order))
    assert response.json()['result'] == {'status': '+1', 'statusText': 'order_expired'}


# --- transaction.perform ------------------------------------------------------


def test_perform_marks_the_order_paid_and_records_the_payment(client, order):
    assert status(call(client, 'transaction.perform', params(order, transaction_id=TX))) == '0'

    order.refresh_from_db()
    assert order.status == Order.PAID
    assert order.paid_at is not None

    payment = Payment.objects.get()
    assert payment.order == order
    assert payment.transaction_id == TX
    assert payment.amount_tiyin == 50_000
    assert not payment.is_duplicate
    assert payment.verified_at is None  # a callback is a claim until Paylov's API agrees


def test_a_retried_perform_is_recorded_once(client, order):
    first = call(client, 'transaction.perform', params(order, transaction_id=TX))
    second = call(client, 'transaction.perform', params(order, transaction_id=TX))

    assert status(first) == status(second) == '0'
    assert Payment.objects.count() == 1


def test_a_second_payment_for_a_paid_order_is_kept_as_a_duplicate(client, order):
    call(client, 'transaction.perform', params(order, transaction_id=TX))
    response = call(client, 'transaction.perform', params(order, transaction_id=TX2))

    # The money was taken; refusing would lose track of it. Record it, flag it.
    assert status(response) == '0'
    assert Payment.objects.count() == 2
    assert Payment.objects.get(transaction_id=TX2).is_duplicate


def test_perform_after_expiry_still_settles_the_order(client, order):
    order.expires_at = timezone.now() - timedelta(minutes=5)
    order.save()

    assert status(call(client, 'transaction.perform', params(order, transaction_id=TX))) == '0'
    order.refresh_from_db()
    assert order.status == Order.PAID


def test_perform_refuses_a_wrong_amount(client, order):
    assert status(call(client, 'transaction.perform', params(order, amount_tiyin=100, transaction_id=TX))) == '5'

    order.refresh_from_db()
    assert order.status == Order.AWAITING_PAYMENT
    assert not Payment.objects.exists()


def test_perform_refuses_a_transaction_reused_for_another_order(client, order):
    other = services.create_order(50_000)
    call(client, 'transaction.perform', params(order, transaction_id=TX))

    response = call(client, 'transaction.perform', params(other, transaction_id=TX))

    assert response.json()['result']['status'] == '+1'
    other.refresh_from_db()
    assert other.status == Order.AWAITING_PAYMENT


@pytest.mark.parametrize('transaction_id', [None, '', 'not-a-uuid'])
def test_perform_needs_a_transaction_id(client, order, transaction_id):
    p = params(order)
    p['transaction_id'] = transaction_id

    assert status(call(client, 'transaction.perform', p)) == '+1'
    assert not Payment.objects.exists()


def test_perform_unknown_order(client, db):
    p = {'transaction_id': TX, 'account': {'order_id': 424242}, 'amount': 500, 'amount_tiyin': 50_000, 'currency': 860}

    assert status(call(client, 'transaction.perform', p)) == '303'


# --- transaction.cancel -------------------------------------------------------


def cancel_notice(client, transaction_id, order_id, *, auth=None):
    """Shape from developer.paylov.uz/subscribe/payment/cancel-webhook: a
    notification (no id), `amount_in_tiyin`, order id as a string."""
    body = {
        'jsonrpc': '2.0',
        'method': 'transaction.cancel',
        'params': {
            'transaction_id': transaction_id,
            'status': 'cancelled',
            'account': {'order_id': str(order_id)},
            'amount': 500,
            'amount_in_tiyin': 50_000,
            'cancel_time': 1767162243,
        },
    }
    return client.post(URL, data=json.dumps(body), content_type='application/json', HTTP_AUTHORIZATION=auth or basic())


def test_cancel_reverses_the_payment_and_the_order(client, order):
    call(client, 'transaction.perform', params(order, transaction_id=TX))
    Payment.objects.filter(transaction_id=TX).update(verified_at=timezone.now(), provider_status='payed')

    response = cancel_notice(client, TX, order.pk)

    assert response.status_code == 200
    payment = Payment.objects.get(transaction_id=TX)
    assert payment.cancelled_at is not None
    assert payment.verified_at is None  # a reversed payment pays for nothing
    order.refresh_from_db()
    assert order.status == Order.PAYMENT_CANCELLED


def test_cancel_delivered_twice_is_applied_once(client, order):
    call(client, 'transaction.perform', params(order, transaction_id=TX))
    cancel_notice(client, TX, order.pk)
    first = Payment.objects.get(transaction_id=TX).cancelled_at

    assert cancel_notice(client, TX, order.pk).status_code == 200
    assert Payment.objects.get(transaction_id=TX).cancelled_at == first


def test_cancel_of_an_unknown_transaction_is_acknowledged(client, db):
    # Refusing would only make Paylov repeat it; it is logged instead.
    response = cancel_notice(client, TX, 777)

    assert response.status_code == 200
    assert status(response) == '0'


def test_cancelling_the_settling_payment_hands_over_to_the_duplicate(client, order):
    call(client, 'transaction.perform', params(order, transaction_id=TX))
    call(client, 'transaction.perform', params(order, transaction_id=TX2))

    cancel_notice(client, TX, order.pk)

    order.refresh_from_db()
    assert order.status == Order.PAID  # still paid — by the second payment
    assert not Payment.objects.get(transaction_id=TX2).is_duplicate


def test_cancel_needs_credentials(client, order):
    call(client, 'transaction.perform', params(order, transaction_id=TX))

    assert cancel_notice(client, TX, order.pk, auth=basic(password='wrong')).status_code == 401
    assert Payment.objects.get(transaction_id=TX).cancelled_at is None


def test_verifier_leaves_cancelled_payments_alone(client, order, monkeypatch):
    call(client, 'transaction.perform', params(order, transaction_id=TX))
    cancel_notice(client, TX, order.pk)
    monkeypatch.setattr(paylov, 'get_transaction', lambda tx: pytest.fail('must not re-verify a cancelled payment'))

    tasks.verify_payments()


# --- verifying against Paylov's API -------------------------------------------


@pytest.fixture
def paid(client, order):
    call(client, 'transaction.perform', params(order, transaction_id=TX))
    return Payment.objects.get(transaction_id=TX)


def test_verifier_confirms_a_payment_paylov_has_as_paid(paid, monkeypatch):
    monkeypatch.setattr(paylov, 'get_transaction', lambda tx: paylov_record(tx))

    result = tasks.verify_payments()

    paid.refresh_from_db()
    assert result['verified'] == 1
    assert paid.verified_at is not None
    assert paid.provider_status == 'payed'


@pytest.mark.parametrize('record', [None, {'status': 'cancel'}, {'status': 'pending'}])
def test_verifier_does_not_confirm_anything_else(paid, monkeypatch, record):
    monkeypatch.setattr(paylov, 'get_transaction', lambda tx: record)

    tasks.verify_payments()

    paid.refresh_from_db()
    assert paid.verified_at is None
    assert paid.checked_at is not None


def test_verifier_survives_paylov_being_down(paid, monkeypatch):
    def down(tx):
        raise PaylovError('timeout')

    monkeypatch.setattr(paylov, 'get_transaction', down)

    assert tasks.verify_payments()['failed'] == 1
    paid.refresh_from_db()
    assert paid.verified_at is None


def test_verifier_skips_without_api_credentials(paid, settings, monkeypatch):
    settings.PAYLOV_API_URL = ''
    monkeypatch.setattr(paylov, 'get_transaction', lambda tx: pytest.fail('must not call Paylov'))

    assert tasks.verify_payments()['skipped'] is True


def test_stale_unpaid_orders_expire(order):
    order.expires_at = timezone.now() - timedelta(seconds=1)
    order.save()

    tasks.verify_payments()

    order.refresh_from_db()
    assert order.status == Order.EXPIRED


# --- API client ---------------------------------------------------------------


class FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    @property
    def ok(self):
        return 200 <= self.status_code < 300

    def json(self):
        if self._body is None:
            raise ValueError('no json')
        return self._body


def test_client_issues_a_token_once_and_reuses_it(monkeypatch, db):
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if url.endswith('/merchant/oauth2/token/'):
            return FakeResponse(200, {'access_token': 'acc-1', 'expires_in': 3600})
        return FakeResponse(200, {'result': {'totalTransaction': 1, 'transactions': [{'id': TX, 'status': 'payed'}]}, 'error': None})

    monkeypatch.setattr(paylov.requests, 'request', fake_request)

    assert paylov.get_transaction(TX)['status'] == 'payed'
    assert paylov.get_transaction(TX)['status'] == 'payed'

    token_calls = [c for c in calls if c[1].endswith('/merchant/oauth2/token/')]
    assert len(token_calls) == 1
    assert token_calls[0][2]['auth'] == ('test-key', 'test-secret')
    assert token_calls[0][2]['json']['grant_type'] == 'password'
    lookups = [c for c in calls if c[1].endswith('/merchant/getTransactions/')]
    assert lookups[0][2]['headers'] == {'Authorization': 'Bearer acc-1'}
    assert lookups[0][2]['params'] == {'id': TX}


def test_client_prefers_a_static_token(monkeypatch, settings, db):
    settings.PAYLOV_ACCESS_TOKEN = 'static-sandbox-token'
    seen = []

    def fake_request(method, url, **kwargs):
        seen.append(url)
        assert kwargs['headers'] == {'Authorization': 'Bearer static-sandbox-token'}
        return FakeResponse(200, {'result': {'totalTransaction': 0, 'transactions': []}, 'error': None})

    monkeypatch.setattr(paylov.requests, 'request', fake_request)

    assert paylov.get_transaction(TX) is None
    assert not any(url.endswith('/merchant/oauth2/token/') for url in seen)


def test_client_raises_paylovs_own_error_code(monkeypatch, settings, db):
    settings.PAYLOV_ACCESS_TOKEN = 'tok'
    monkeypatch.setattr(
        paylov.requests,
        'request',
        lambda *a, **k: FakeResponse(400, {'result': None, 'error': {'code': 'transaction_not_available_for_cancel', 'message': 'no'}}),
    )

    with pytest.raises(PaylovError) as err:
        paylov.cancel(TX)

    assert err.value.code == 'transaction_not_available_for_cancel'


def test_client_retries_once_with_a_fresh_token_on_401(monkeypatch, db):
    tokens = iter(['old', 'new'])
    used = []

    def fake_request(method, url, **kwargs):
        if url.endswith('/merchant/oauth2/token/'):
            return FakeResponse(200, {'access_token': next(tokens), 'expires_in': 3600})
        used.append(kwargs['headers']['Authorization'])
        if kwargs['headers']['Authorization'] == 'Bearer old':
            return FakeResponse(401, {'result': None, 'error': {'code': 'unauthorized', 'message': 'expired'}})
        return FakeResponse(200, {'result': {'transactions': []}, 'error': None})

    monkeypatch.setattr(paylov.requests, 'request', fake_request)

    assert paylov.get_transaction(TX) is None
    assert used == ['Bearer old', 'Bearer new']
