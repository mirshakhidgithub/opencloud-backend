"""
Fixes from the December 2026 security review, each held by a test.

  * the client's address comes from nginx, not from a header the client writes;
  * who the client is (kind, legal details) is fixed once an order is paid;
  * Paylov's own record must name the same order and the same sum;
  * money given back for an approved sign-up does not leave a free account;
  * a blocked cabinet user is signed out at the next request;
  * second-factor codes cannot be guessed without end;
  * only an account's administrator raises its limits;
  * the sign-in endpoints check CSRF, and do not tell account names apart.
"""

from types import SimpleNamespace

import pytest
from django.core import mail
from django.test import Client

from apps.accounts.models import User
from apps.accounts.roles import USER
from apps.authentication import mfa
from apps.common.net import client_ip
from apps.integrations.paylov import client as paylov
from apps.integrations.zadara.exceptions import ZadaraError
from apps.orders import services, subscriptions
from apps.orders.models import LedgerEntry, Order, Payment
from conftest import paylov_record
from test_signup import BASE, PROFILE, applicant_client  # noqa: F401
from test_subscriptions import LIMITS, make_subscription, priced  # noqa: F401

TX = '3c9e2f10-5a4b-4c7d-8e1f-2a3b4c5d6e7f'


# --- the client's address -------------------------------------------------------


def test_the_address_is_the_one_nginx_saw_not_the_one_the_client_wrote():
    request = SimpleNamespace(
        META={'HTTP_X_FORWARDED_FOR': '6.6.6.6, 10.0.0.1', 'HTTP_X_REAL_IP': '203.0.113.9', 'REMOTE_ADDR': '172.18.0.1'}
    )

    assert client_ip(request) == '203.0.113.9'


def test_without_a_proxy_the_socket_address_is_used():
    request = SimpleNamespace(META={'HTTP_X_FORWARDED_FOR': '6.6.6.6', 'REMOTE_ADDR': '127.0.0.1'})

    assert client_ip(request) == '127.0.0.1'


# --- who the client is, once they have paid -------------------------------------


def _paid(applicant):
    order = services.create_order(1_00, email=applicant.email, applicant=applicant, account_name='acme')
    Order.objects.filter(pk=order.pk).update(status=Order.PAID)
    return order


def test_before_paying_the_client_can_still_change_who_they_are(client, applicant_client):  # noqa: F811
    applicant_client()

    response = client.put(f'{BASE}/me', {'kind': 'individual', 'taxId': '12345678901234'}, content_type='application/json')

    assert response.status_code == 200
    assert response.json()['data']['lockedFields'] == []


@pytest.mark.parametrize(
    'change',
    [
        {'kind': 'individual'},
        {'taxId': '987654321'},
        {'legalName': 'OOO Other'},
        {'director': 'Somebody Else'},
        {'address': 'Samarkand'},
        {'accountName': 'other'},
    ],
)
def test_after_paying_only_an_operator_changes_who_the_client_is(client, applicant_client, change):  # noqa: F811
    applicant = applicant_client()
    _paid(applicant)

    response = client.put(f'{BASE}/me', change, content_type='application/json')

    assert response.status_code == 400
    assert set(response.json()['error']['details']) == set(change)
    applicant.refresh_from_db()
    assert applicant.kind == 'company'
    assert applicant.tax_id == '123456789'


def test_after_paying_the_form_still_saves_contacts_and_unchanged_details(client, applicant_client):  # noqa: F811
    applicant = applicant_client()
    _paid(applicant)

    # The form sends every field back, the locked ones unchanged.
    response = client.put(
        f'{BASE}/me', {**PROFILE, 'kind': 'company', 'contactName': 'Vali Aliyev'}, content_type='application/json'
    )

    assert response.status_code == 200, response.content
    assert response.json()['data']['contactName'] == 'Vali Aliyev'
    assert 'kind' in response.json()['data']['lockedFields']


# --- Paylov's record must be this payment ---------------------------------------


@pytest.fixture
def recorded(db):
    order = services.create_order(5_000_00, email='c@acme.uz')
    Order.objects.filter(pk=order.pk).update(status=Order.PAID)
    return Payment.objects.create(
        order=order, provider=Payment.PAYLOV, transaction_id=TX, amount_tiyin=order.amount_tiyin, currency=860
    )


def test_a_matching_record_verifies_the_payment(recorded, monkeypatch):
    monkeypatch.setattr(paylov, 'get_transaction', lambda tx: paylov_record(tx))

    assert services.verify_payment(recorded).verified_at is not None


@pytest.mark.parametrize(
    'tamper',
    [
        lambda r: r.update(amount_in_tiyin=1_00),
        lambda r: r.update(account=[{'name': 'order_id', 'value': '999999'}]),
        lambda r: r.pop('account'),
        lambda r: r.pop('amount_in_tiyin'),
    ],
)
def test_a_real_transaction_of_another_order_or_sum_does_not_count(recorded, monkeypatch, tamper):
    record = paylov_record(TX)
    tamper(record)
    monkeypatch.setattr(paylov, 'get_transaction', lambda tx: record)

    payment = services.verify_payment(recorded)

    assert payment.verified_at is None
    assert payment.provider_status == 'mismatch'


# --- money given back after the sign-up was approved ----------------------------


def _signup_paid(applicant_email='c@acme.uz', status=Order.APPROVED):
    order = services.create_order(1_000_00, email=applicant_email, account_name='acme')
    Order.objects.filter(pk=order.pk).update(status=status)
    Payment.objects.create(
        order=order, provider=Payment.PAYLOV, transaction_id=TX, amount_tiyin=order.amount_tiyin, currency=860
    )
    order.refresh_from_db()
    return order


@pytest.mark.parametrize('status', [Order.APPROVED, Order.PROVISION_FAILED])
def test_an_approved_signup_whose_money_came_back_is_never_created(
    db, status, django_capture_on_commit_callbacks
):
    order = _signup_paid(status=status)

    with django_capture_on_commit_callbacks(execute=True):
        services.cancel({'transaction_id': TX})

    order.refresh_from_db()
    assert order.status == Order.PAYMENT_CANCELLED
    assert any('ops@opencloud.test' in m.to and 'не создан' in m.body for m in mail.outbox)


def test_an_account_already_created_loses_the_money_from_its_balance(
    priced, django_capture_on_commit_callbacks  # noqa: F811
):
    subscription = make_subscription()
    subscriptions.open_balance(subscription)
    before = subscription.balance_tiyin
    origin = subscription.origin
    Payment.objects.create(
        order=origin, provider=Payment.PAYLOV, transaction_id=TX, amount_tiyin=origin.amount_tiyin, currency=860
    )

    with django_capture_on_commit_callbacks(execute=True):
        services.cancel({'transaction_id': TX})
        services.cancel({'transaction_id': TX})  # Paylov repeats itself

    subscription.refresh_from_db()
    assert subscription.balance_tiyin == before - origin.amount_tiyin
    assert LedgerEntry.objects.filter(subscription=subscription, kind=LedgerEntry.REVERSAL).count() == 1
    assert any('ops@opencloud.test' in m.to and 'acme' in m.body for m in mail.outbox)


def test_an_account_being_created_loses_the_money_once_it_is_ready(
    priced, django_capture_on_commit_callbacks  # noqa: F811
):
    subscription = make_subscription()
    subscriptions.open_balance(subscription)
    before = subscription.balance_tiyin
    origin = subscription.origin
    Order.objects.filter(pk=origin.pk).update(status=Order.PROVISIONING)
    Payment.objects.create(
        order=origin, provider=Payment.PAYLOV, transaction_id=TX, amount_tiyin=origin.amount_tiyin, currency=860
    )

    with django_capture_on_commit_callbacks(execute=True):
        services.cancel({'transaction_id': TX})

    origin.refresh_from_db()
    assert origin.status == Order.PROVISIONING   # creation is not cut off half way
    assert subscriptions.signup_payment_gone(origin)

    # What provisioning.provision does once the account is there.
    subscriptions.reverse_signup(origin)
    subscription.refresh_from_db()
    assert subscription.balance_tiyin == before - origin.amount_tiyin


# --- a blocked cabinet user ------------------------------------------------------


def test_a_blocked_user_is_signed_out_at_the_next_request(client, signed_in):
    user = signed_in()
    assert client.get('/api/v1/auth/me').status_code == 200

    User.objects.filter(pk=user.pk).update(status=User.STATUS_BLOCKED)

    assert client.get('/api/v1/auth/me').status_code in (401, 403)


# --- second-factor codes ---------------------------------------------------------


def test_a_ticket_allows_five_codes_and_then_is_gone(db):
    ticket = mfa.issue('acme', 'alice', None, 'receipt')

    assert all(mfa.spend_attempt(ticket) for _ in range(mfa.MAX_ATTEMPTS))
    assert mfa.spend_attempt(ticket) is False
    assert mfa.load(ticket) is None


def test_the_sixth_code_is_refused_without_asking_the_cloud(client, db, monkeypatch):
    from apps.integrations.zadara import auth as zadara_auth

    tried = []

    def wrong(*args, **kwargs):
        tried.append(1)
        raise ZadaraError('invalid_credentials', 'Invalid code', 401)

    monkeypatch.setattr(zadara_auth, 'authenticate_totp', wrong)
    ticket = mfa.issue('Acme', 'alice', None, 'receipt')
    body = {'account': 'Acme', 'username': 'alice', 'mfaToken': ticket, 'mfaCode': '000000'}

    for _ in range(mfa.MAX_ATTEMPTS):
        assert client.post('/api/v1/auth/login', body, content_type='application/json').status_code == 401
    response = client.post('/api/v1/auth/login', body, content_type='application/json')

    assert response.json()['error']['code'] == 'mfa_expired'
    assert len(tried) == mfa.MAX_ATTEMPTS


# --- the cabinet's sign-in -------------------------------------------------------


def test_an_unknown_account_is_just_a_wrong_sign_in(client, db, monkeypatch):
    from apps.integrations.zadara import auth as zadara_auth

    def missing(*args, **kwargs):
        raise ZadaraError('account_not_found', 'Account not found', 404)

    monkeypatch.setattr(zadara_auth, 'authenticate', missing)

    response = client.post(
        '/api/v1/auth/login', {'account': 'ghost', 'username': 'a', 'password': 'b'}, content_type='application/json'
    )

    assert response.status_code == 401
    assert response.json()['error']['code'] == 'invalid_credentials'


@pytest.mark.parametrize('path', ['/api/v1/auth/login', f'{BASE}/verify'])
def test_sign_in_needs_the_csrf_token(db, path):
    browser = Client(enforce_csrf_checks=True)

    response = browser.post(path, {'account': 'a', 'email': 'a@b.uz'}, content_type='application/json')

    assert response.status_code == 403


# --- who may raise the limits ----------------------------------------------------


def test_a_member_cannot_raise_the_limits_but_can_see_the_balance(client, signed_in, priced):  # noqa: F811
    make_subscription(account='acme')
    signed_in(account='acme', role=USER)

    assert client.get('/api/v1/user/subscription').status_code == 200
    response = client.post(
        '/api/v1/user/subscription/change', {'limits': {**LIMITS, 'vcpu': 8}}, content_type='application/json'
    )

    assert response.status_code == 403
