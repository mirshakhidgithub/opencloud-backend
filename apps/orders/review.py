"""
An operator's decision on a paid order: approve it, or reject it and give the
money back.

Approval acts only on money Paylov's own API confirms. The callback that marked
the order paid is a claim made with a shared password; before an account is
built on it, the transaction is looked up with our credentials — now, if the
background verifier has not done it yet.

Rejection is two steps that cannot be one transaction: the decision is a row
here, the refund is a call to Paylov. The decision is committed first, so a
refund that fails leaves a rejected order with money outstanding — visible to
operators (`refund_error`) and retried from the panel — rather than a refund
that happened for an order still marked paid.
"""

import logging

from django.db import transaction
from django.utils import timezone

from apps.integrations.paylov import client as paylov
from apps.integrations.paylov.exceptions import PaylovError

from . import notify, services
from .models import Order, Payment

logger = logging.getLogger('payments')

REASON_MAX = 1000


class ReviewError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _locked(order_id: int) -> Order:
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    if order is None:
        raise ReviewError('not_found', 'No such order.', 404)

    return order


def _expect_paid(order: Order) -> None:
    if order.kind != Order.SIGNUP:
        raise ReviewError('not_a_signup', 'Only a sign-up order is reviewed; a renewal applies itself once paid.')
    if order.status != Order.PAID:
        raise ReviewError('invalid_state', f'Only a paid order can be decided on; this one is "{order.status}".')


def approve(order_id: int, operator_email: str) -> Order:
    order = Order.objects.filter(pk=order_id).first()
    if order is None:
        raise ReviewError('not_found', 'No such order.', 404)
    _expect_paid(order)

    payment = order.settling_payment()
    if payment is None:
        raise ReviewError('no_payment', 'This order has no payment it could stand on.')

    # Outside any lock: this is a network call.
    if not payment.verified_at:
        try:
            payment = services.verify_payment(payment)
        except PaylovError as err:
            raise ReviewError('payment_unverified', f'Could not ask Paylov about the payment ({err.code}).', 502)
        if not payment.verified_at:
            raise ReviewError(
                'payment_unverified',
                f'Paylov does not confirm this payment (status "{payment.provider_status}").',
            )

    with transaction.atomic():
        order = _locked(order_id)
        _expect_paid(order)  # may have changed while Paylov was asked

        order.status = Order.APPROVED
        order.approved_at = timezone.now()
        order.approved_by = operator_email
        order.save(update_fields=['status', 'approved_at', 'approved_by'])
        transaction.on_commit(lambda: notify.order_approved(order))
        transaction.on_commit(lambda: enqueue_provisioning(order.pk))

    logger.info('order %s approved by %s', order.pk, operator_email)

    return order


def enqueue_provisioning(order_id: int) -> None:
    """Hand the account's creation to the worker: it is several calls to the
    cloud, too slow and too fallible for the operator's request."""
    from .tasks import provision_order

    provision_order.delay(order_id)


def retry_provisioning(order_id: int) -> Order:
    order = Order.objects.filter(pk=order_id).first()
    if order is None:
        raise ReviewError('not_found', 'No such order.', 404)
    if order.status != Order.PROVISION_FAILED:
        raise ReviewError('invalid_state', f'Only a failed provisioning is retried; this order is "{order.status}".')

    enqueue_provisioning(order.pk)

    return order


def reject(order_id: int, operator_email: str, reason: str) -> Order:
    reason = (reason or '').strip()
    if not reason:
        raise ReviewError('reason_required', 'Say why the order is rejected — the customer is told.', 400)
    if len(reason) > REASON_MAX:
        raise ReviewError('reason_too_long', f'Keep the reason under {REASON_MAX} characters.', 400)

    with transaction.atomic():
        order = _locked(order_id)
        _expect_paid(order)

        order.status = Order.REJECTED
        order.rejected_at = timezone.now()
        order.rejected_by = operator_email
        order.reject_reason = reason
        order.save(update_fields=['status', 'rejected_at', 'rejected_by', 'reject_reason'])

    logger.info('order %s rejected by %s', order.pk, operator_email)

    for payment in order.payments.filter(cancelled_at__isnull=True):
        refund(payment)

    notify.order_rejected(order)

    return order


def refund(payment: Payment) -> Payment:
    """Ask Paylov to give this payment back. Idempotent on our side: a payment
    already cancelled is left alone. The result is on the row, never raised —
    the caller decides what a failure means."""
    if payment.cancelled_at:
        return payment

    payment.refund_requested_at = timezone.now()
    payment.save(update_fields=['refund_requested_at'])

    try:
        paylov.cancel(payment.transaction_id)
    except PaylovError as err:
        payment.refund_error = err.code[:64]
        payment.save(update_fields=['refund_error'])
        logger.error('refund of %s (order %s) failed: %s', payment.transaction_id, payment.order_id, err.code)
        return payment

    payment.cancelled_at = timezone.now()
    payment.provider_status = 'cancelled'
    payment.verified_at = None
    payment.refund_error = ''
    payment.save(update_fields=['cancelled_at', 'provider_status', 'verified_at', 'refund_error'])
    logger.warning('refunded %s (order %s)', payment.transaction_id, payment.order_id)

    return payment


def refund_by_operator(payment_id: int) -> Payment:
    """The panel's refund button. Only money the order does not stand on: a
    duplicate, or anything on a rejected order. Refunding the payment of an
    approved order is not a button — it would leave a running account unpaid."""
    payment = Payment.objects.select_related('order').filter(pk=payment_id).first()
    if payment is None:
        raise ReviewError('not_found', 'No such payment.', 404)
    if payment.cancelled_at:
        raise ReviewError('already_refunded', 'This payment has already been given back.')
    if not (payment.is_duplicate or payment.order.status in (Order.REJECTED, Order.HELD)):
        raise ReviewError(
            'refund_not_allowed', 'Only a duplicate payment, or one on a rejected or held order, is refunded here.'
        )
    if payment.provider != Payment.PAYLOV:
        raise ReviewError('refund_not_allowed', 'A bank transfer is given back by the bank, not from here.')

    payment = refund(payment)
    if not payment.cancelled_at:
        raise ReviewError('refund_failed', f'Paylov refused the refund ({payment.refund_error}).', 502)

    order = payment.order
    if order.status == Order.HELD and not order.payments.filter(cancelled_at__isnull=True).exists():
        order.status = Order.PAYMENT_CANCELLED
        order.save(update_fields=['status'])

    return payment
