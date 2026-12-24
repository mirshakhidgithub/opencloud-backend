"""
An operator approves or rejects a paid order.

What must not happen:
  * an account approved on a callback Paylov's own records do not confirm;
  * a rejection that keeps the customer's money, or loses track of a refund
    Paylov refused;
  * a refund button that can take back the payment a running account stands on;
  * a SUPPORT operator, or a cabinet user, deciding anything.
"""

import json

import pytest
from django.core import mail

from apps.integrations.paylov import client as paylov
from apps.integrations.paylov.exceptions import PaylovError
from apps.orders import services
from apps.orders.models import Order, Payment
from apps.platform_admin.models import FINANCE, OPS, SUPPORT, AdminAction
from apps.signup.models import Applicant
from conftest import paylov_record

pytestmark = pytest.mark.urls('config.urls_admin')

API = '/api/v1/platform'
TX = '9bd1a92b-5cce-47c8-a2df-99a20836ab9e'
TX2 = '1f0e6c3a-77d2-4c1b-b1f5-6a0c2e4d8b90'


def perform(order, transaction_id=TX):
    return services.perform(
        {
            'transaction_id': transaction_id,
            'account': {'order_id': order.pk},
            'amount': order.amount_tiyin // 100,
            'amount_tiyin': order.amount_tiyin,
            'currency': 860,
        }
    )


@pytest.fixture
def paid_order(db):
    applicant = Applicant.objects.create(email='client@acme.uz', account_name='acme', legal_name='OOO Acme')
    order = services.create_order(
        23_740_000, email=applicant.email, applicant=applicant, account_name='acme', items={'total': '237400.00'}
    )
    perform(order)
    order.refresh_from_db()
    assert order.status == Order.PAID
    return order


@pytest.fixture
def paylov_says(monkeypatch):
    def _set(status):
        monkeypatch.setattr(paylov, 'get_transaction', lambda tx: paylov_record(tx, status) if status else None)

    return _set


@pytest.fixture
def cancels(monkeypatch):
    calls = []

    def fake_cancel(transaction_id):
        calls.append(transaction_id)
        return {'status': 'cancelled', 'transactionId': transaction_id}

    monkeypatch.setattr(paylov, 'cancel', fake_cancel)
    return calls


@pytest.fixture(autouse=True)
def no_worker(monkeypatch):
    """Approval hands account creation to Celery on commit; these tests are about
    the decision, so the hand-over is caught here (see test_provisioning)."""
    from apps.orders import review

    queued = []
    monkeypatch.setattr(review, 'enqueue_provisioning', lambda order_id: queued.append(order_id))
    return queued


def post(client, path, body=None):
    return client.post(path, data=json.dumps(body or {}), content_type='application/json')


# --- who may look and decide --------------------------------------------------


def test_the_queue_needs_an_operator(client, paid_order):
    assert client.get(f'{API}/orders').status_code in (401, 403)


def test_any_operator_sees_the_queue(client, platform_client, paid_order):
    platform_client(role=SUPPORT)

    response = client.get(f'{API}/orders?status=paid')

    assert response.status_code == 200
    [row] = response.json()['data']
    assert row['id'] == paid_order.pk
    assert row['applicant']['legalName'] == 'OOO Acme'
    assert row['payments'][0]['transactionId'] == TX
    assert row['paymentVerified'] is False


@pytest.mark.parametrize('role', [SUPPORT, FINANCE])
def test_only_owner_and_ops_decide(client, platform_client, paid_order, role, paylov_says, cancels):
    platform_client(role=role)
    paylov_says('payed')

    assert post(client, f'{API}/orders/{paid_order.pk}/approve').status_code == 403
    assert post(client, f'{API}/orders/{paid_order.pk}/reject', {'reason': 'no'}).status_code == 403
    paid_order.refresh_from_db()
    assert paid_order.status == Order.PAID
    assert cancels == []


# --- approve ------------------------------------------------------------------


def test_approve_confirms_the_payment_with_paylov_first(client, platform_client, paid_order, paylov_says):
    platform_client(role=OPS, email='ops@opencloud.uz')
    paylov_says('payed')

    response = post(client, f'{API}/orders/{paid_order.pk}/approve')

    assert response.status_code == 200
    paid_order.refresh_from_db()
    assert paid_order.status == Order.APPROVED
    assert paid_order.approved_by == 'ops@opencloud.uz'
    assert Payment.objects.get().verified_at is not None
    assert AdminAction.objects.filter(action='order.approve', outcome=AdminAction.SUCCESS).exists()


@pytest.mark.parametrize('status', [None, 'pending', 'cancel'])
def test_no_approval_on_money_paylov_does_not_confirm(client, platform_client, paid_order, paylov_says, status):
    platform_client(role=OPS)
    paylov_says(status)

    response = post(client, f'{API}/orders/{paid_order.pk}/approve')

    assert response.status_code == 409
    assert response.json()['error']['code'] == 'payment_unverified'
    paid_order.refresh_from_db()
    assert paid_order.status == Order.PAID
    assert AdminAction.objects.filter(action='order.approve', outcome=AdminAction.FAILURE).exists()


def test_no_approval_while_paylov_is_unreachable(client, platform_client, paid_order, monkeypatch):
    platform_client(role=OPS)

    def down(tx):
        raise PaylovError('timeout')

    monkeypatch.setattr(paylov, 'get_transaction', down)

    assert post(client, f'{API}/orders/{paid_order.pk}/approve').status_code == 502


def test_an_unpaid_order_cannot_be_approved(client, platform_client, db, paylov_says):
    platform_client(role=OPS)
    paylov_says('payed')
    order = services.create_order(100)

    response = post(client, f'{API}/orders/{order.pk}/approve')

    assert response.status_code == 409
    assert response.json()['error']['code'] == 'invalid_state'


def test_an_order_is_decided_once(client, platform_client, paid_order, paylov_says, cancels):
    platform_client(role=OPS)
    paylov_says('payed')
    post(client, f'{API}/orders/{paid_order.pk}/approve')

    assert post(client, f'{API}/orders/{paid_order.pk}/reject', {'reason': 'changed mind'}).status_code == 409
    assert cancels == []


def test_the_applicant_hears_about_the_approval(client, platform_client, paid_order, paylov_says,
                                                django_capture_on_commit_callbacks):
    platform_client(role=OPS)
    paylov_says('payed')

    with django_capture_on_commit_callbacks(execute=True):
        post(client, f'{API}/orders/{paid_order.pk}/approve')

    assert any('одобрен' in m.subject and m.to == ['client@acme.uz'] for m in mail.outbox)


# --- reject -------------------------------------------------------------------


def test_reject_needs_a_reason(client, platform_client, paid_order, cancels):
    platform_client(role=OPS)

    response = post(client, f'{API}/orders/{paid_order.pk}/reject', {'reason': '  '})

    assert response.status_code == 400
    assert cancels == []


def test_reject_gives_every_payment_back(client, platform_client, paid_order, cancels):
    perform(paid_order, TX2)  # a duplicate, also to be returned
    platform_client(role=OPS)

    response = post(client, f'{API}/orders/{paid_order.pk}/reject', {'reason': 'Documents do not match'})

    assert response.status_code == 200
    assert sorted(cancels) == sorted([TX, TX2])
    paid_order.refresh_from_db()
    assert paid_order.status == Order.REJECTED
    assert paid_order.reject_reason == 'Documents do not match'
    assert all(p.cancelled_at for p in Payment.objects.all())
    assert response.json()['data']['refundsOutstanding'] == 0
    assert any('отклонён' in m.subject and 'Documents do not match' in m.body for m in mail.outbox)


def test_a_refused_refund_stays_visible_and_can_be_retried(client, platform_client, paid_order, monkeypatch):
    platform_client(role=OPS)

    def refuse(tx):
        raise PaylovError('transaction_not_available_for_cancel', 'no')

    monkeypatch.setattr(paylov, 'cancel', refuse)
    response = post(client, f'{API}/orders/{paid_order.pk}/reject', {'reason': 'Fraud check failed'})

    # The decision stands; the money is outstanding and says why.
    assert response.status_code == 200
    assert response.json()['data']['refundsOutstanding'] == 1
    payment = Payment.objects.get()
    assert payment.refund_error == 'transaction_not_available_for_cancel'
    assert payment.cancelled_at is None

    monkeypatch.setattr(paylov, 'cancel', lambda tx: {'status': 'cancelled'})
    retry = post(client, f'{API}/payments/{payment.pk}/refund')

    assert retry.status_code == 200
    payment.refresh_from_db()
    assert payment.cancelled_at is not None
    assert payment.refund_error == ''


def test_a_late_cancel_webhook_does_not_reopen_a_rejected_order(client, platform_client, paid_order, cancels):
    platform_client(role=OPS)
    post(client, f'{API}/orders/{paid_order.pk}/reject', {'reason': 'no'})

    services.cancel({'transaction_id': TX, 'status': 'cancelled', 'account': {'order_id': str(paid_order.pk)}})

    paid_order.refresh_from_db()
    assert paid_order.status == Order.REJECTED


# --- the refund button --------------------------------------------------------


def test_a_duplicate_can_be_refunded_on_an_approved_order(client, platform_client, paid_order, paylov_says, cancels):
    perform(paid_order, TX2)
    platform_client(role=FINANCE)
    paylov_says('payed')
    paid_order.status = Order.APPROVED
    paid_order.save()
    duplicate = Payment.objects.get(transaction_id=TX2)

    response = post(client, f'{API}/payments/{duplicate.pk}/refund')

    assert response.status_code == 200
    assert cancels == [TX2]


def test_the_payment_an_account_stands_on_is_not_a_refund_button(client, platform_client, paid_order, cancels):
    platform_client(role=FINANCE)
    paid_order.status = Order.APPROVED
    paid_order.save()
    settling = Payment.objects.get(transaction_id=TX)

    response = post(client, f'{API}/payments/{settling.pk}/refund')

    assert response.status_code == 409
    assert response.json()['error']['code'] == 'refund_not_allowed'
    assert cancels == []


def test_support_cannot_refund(client, platform_client, paid_order, cancels):
    perform(paid_order, TX2)
    platform_client(role=SUPPORT)
    duplicate = Payment.objects.get(transaction_id=TX2)

    assert post(client, f'{API}/payments/{duplicate.pk}/refund').status_code == 403
    assert cancels == []


# --- the paid notice ----------------------------------------------------------


def test_operators_and_applicant_hear_about_a_payment(db, django_capture_on_commit_callbacks):
    applicant = Applicant.objects.create(email='client@acme.uz', account_name='acme')
    order = services.create_order(100_00, email=applicant.email, applicant=applicant, account_name='acme')

    with django_capture_on_commit_callbacks(execute=True):
        perform(order)

    recipients = [m.to for m in mail.outbox]
    assert ['client@acme.uz'] in recipients
    assert ['ops@opencloud.test'] in recipients


def test_a_retried_perform_does_not_mail_twice(db, django_capture_on_commit_callbacks):
    order = services.create_order(100_00, email='client@acme.uz')

    with django_capture_on_commit_callbacks(execute=True):
        perform(order)
        perform(order)

    assert sum(1 for m in mail.outbox if m.to == ['client@acme.uz']) == 1
