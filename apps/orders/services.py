"""
What an order does when Paylov speaks to us, and when we ask Paylov back.

Paylov's Checkout calls two methods on our callback (JSON-RPC):

  transaction.check   — "may I take this amount for this order?"  Nothing has
                        been charged yet; refusing here stops the payment.
  transaction.perform — "I took it." Carries Paylov's transaction id.

Answers are a status string: "0" OK, "3" maintenance, "5" invalid amount,
"303" order not found, "+1" a merchant-defined refusal named in statusText.

A third, `transaction.cancel`, is a notification that a payment was reversed.

`perform` must be idempotent — nothing in Paylov's documentation rules out a
retry, so the same transaction id arriving twice answers OK twice and is
recorded once.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.integrations.paylov import checkout
from apps.integrations.paylov import client as paylov

from . import notify
from .models import UZS, Order, Payment

logger = logging.getLogger('payments')

OK = '0'
MAINTENANCE = '3'
INVALID_AMOUNT = '5'
ORDER_NOT_FOUND = '303'
REFUSED = '+1'

# Paylov's spelling.
PAYLOV_PAID = 'payed'
PAYLOV_REVERSED = frozenset({'cancel', 'refunded', 'failed'})

# How far back the verifier keeps asking about a payment it could not confirm.
VERIFY_WINDOW = timedelta(days=7)


@dataclass(frozen=True)
class Answer:
    status: str
    text: str


def _ok() -> Answer:
    return Answer(OK, 'OK')


# -- Orders ------------------------------------------------------------------ #


def create_order(
    amount_tiyin: int,
    *,
    email: str = '',
    description: str = '',
    items=None,
    applicant=None,
    account_name: str = '',
    months: int = 1,
) -> Order:
    if amount_tiyin <= 0:
        raise ValueError('An order must cost something.')

    return Order.objects.create(
        amount_tiyin=amount_tiyin,
        currency=UZS,
        email=email,
        description=description,
        items=items or [],
        applicant=applicant,
        account_name=account_name,
        months=months,
        expires_at=timezone.now() + timedelta(minutes=settings.ORDER_PAYMENT_TTL_MINUTES),
    )


def payment_url(order: Order, return_to: str | None = None) -> str:
    if not order.is_payable:
        raise ValueError('This order can no longer be paid.')

    # A renewal is paid from the console, and goes back there — unless it was
    # paid from the e-mail sign-in (a suspended account), which says where.
    if return_to is None and order.kind in Order.PAID_TIME_KINDS:
        return_to = settings.PAYLOV_RENEWAL_RETURN_URL

    return checkout.payment_url(order.pk, order.amount_tiyin, currency=order.currency, return_to=return_to)


def expire_orders() -> int:
    """Close orders nobody paid in time. `check` refuses them either way; this
    only makes the status say so."""
    return Order.objects.filter(status=Order.AWAITING_PAYMENT, expires_at__lte=timezone.now()).update(
        status=Order.EXPIRED
    )


# -- Reading Paylov's params ------------------------------------------------- #


def _int(value) -> int | None:
    """A non-negative integer from JSON, refusing bools and fractions."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())

    return None


def _not_found(method: str, params: dict) -> Answer:
    """Answer "order not found", saying in the log what Paylov sent: the
    `account` it named and which params came, so a wrong shape shows. Only
    `account` is logged in full (cut short), never the other values."""
    logger.warning(
        'paylov %s: order not found (account=%.300r, params=%s)',
        method,
        params.get('account'),
        sorted(str(key)[:40] for key in params)[:20],
    )

    return Answer(ORDER_NOT_FOUND, 'Order not found')


def _order_id(params: dict) -> int | None:
    account = params.get('account')
    if not isinstance(account, dict):
        return None

    order_id = _int(account.get('order_id'))
    # Past bigint no row can match, and some backends error instead of saying so.
    return order_id if order_id is not None and order_id < 2**63 else None


def _transaction_id(params: dict) -> str | None:
    raw = str(params.get('transaction_id') or '').strip()
    try:
        return str(uuid.UUID(raw))
    except ValueError:
        return None


def _matches(order: Order, params: dict) -> bool:
    """Amount and currency exactly as the order says. `amount_tiyin` is the
    precise figure; `amount` (whole sum) would round tiyin away."""
    return _int(params.get('amount_tiyin')) == order.amount_tiyin and _int(params.get('currency')) == order.currency


# -- Callback methods -------------------------------------------------------- #


def check(params: dict) -> Answer:
    order_id = _order_id(params)
    order = Order.objects.filter(pk=order_id).first() if order_id is not None else None
    if order is None:
        return _not_found('check', params)

    if order.status == Order.PAID:
        return Answer(REFUSED, 'order_already_paid')
    if not order.is_payable:
        return Answer(REFUSED, 'order_expired')

    if not _matches(order, params):
        logger.warning(
            'paylov check: order %s amount/currency mismatch (asked %s/%s, order %s/%s)',
            order.pk,
            params.get('amount_tiyin'),
            params.get('currency'),
            order.amount_tiyin,
            order.currency,
        )
        return Answer(INVALID_AMOUNT, 'Invalid amount')

    return _ok()


def perform(params: dict) -> Answer:
    transaction_id = _transaction_id(params)
    if transaction_id is None:
        return Answer(REFUSED, 'invalid_transaction_id')

    order_id = _order_id(params)
    if order_id is None:
        return _not_found('perform', params)

    try:
        with transaction.atomic():
            # The order row is the lock: two performs for one order — the same
            # transaction retried, or two checkouts racing — go one at a time.
            order = Order.objects.select_for_update().filter(pk=order_id).first()
            if order is None:
                return _not_found('perform', params)

            existing = Payment.objects.filter(provider=Payment.PAYLOV, transaction_id=transaction_id).first()
            if existing is not None:
                if existing.order_id != order.pk:
                    logger.error(
                        'paylov perform: transaction %s already recorded for order %s, now claimed for order %s',
                        transaction_id,
                        existing.order_id,
                        order.pk,
                    )
                    return Answer(REFUSED, 'transaction_order_mismatch')
                return _ok()  # a retry of something already recorded

            if not _matches(order, params):
                logger.error(
                    'paylov perform: order %s amount/currency mismatch (paid %s/%s, order %s/%s), transaction %s',
                    order.pk,
                    params.get('amount_tiyin'),
                    params.get('currency'),
                    order.amount_tiyin,
                    order.currency,
                    transaction_id,
                )
                return Answer(INVALID_AMOUNT, 'Invalid amount')

            # An expired order still accepts the money: `check` passed before the
            # deadline and the customer has been charged. Refusing now would
            # leave the payment taken and the order unpaid.
            duplicate = order.status not in (Order.AWAITING_PAYMENT, Order.EXPIRED)

            Payment.objects.create(
                order=order,
                provider=Payment.PAYLOV,
                transaction_id=transaction_id,
                amount_tiyin=order.amount_tiyin,
                currency=order.currency,
                is_duplicate=duplicate,
                payload=params,
            )

            if duplicate:
                logger.error(
                    'paylov perform: order %s was already %s; transaction %s recorded as a duplicate to refund',
                    order.pk,
                    order.status,
                    transaction_id,
                )
            else:
                order.status = Order.PAID
                order.paid_at = timezone.now()
                order.save(update_fields=['status', 'paid_at'])
                logger.info('paylov perform: order %s paid, transaction %s', order.pk, transaction_id)
                # After commit: a notice about a payment that then rolled back
                # would be worse than none. A renewal needs no operator: it is
                # confirmed with Paylov and applied by the worker.
                if order.kind in Order.PAID_TIME_KINDS:
                    transaction.on_commit(lambda: _enqueue_settlement(order.pk))
                else:
                    transaction.on_commit(lambda: notify.order_paid(order))
    except IntegrityError:
        # The same transaction inserted concurrently by a retry that won the race.
        if Payment.objects.filter(provider=Payment.PAYLOV, transaction_id=transaction_id, order_id=order_id).exists():
            return _ok()
        raise

    return _ok()


def _enqueue_settlement(order_id: int) -> None:
    from .tasks import settle_renewal

    settle_renewal.delay(order_id)


def cancel(params: dict) -> Answer:
    """`transaction.cancel`: Paylov reversed a payment (developer.paylov.uz/
    subscribe/payment/cancel-webhook). Started by the customer, by Paylov's
    staff, or by our own refund — the money is back with the customer.

    Always answers OK once the transaction id is readable: the webhook may come
    more than once, and anything but a 2xx only makes Paylov repeat it. An
    unknown transaction is logged, not refused — refusing would not make it known.
    """
    transaction_id = _transaction_id(params)
    if transaction_id is None:
        return Answer(REFUSED, 'invalid_transaction_id')

    with transaction.atomic():
        payment = (
            Payment.objects.select_for_update()
            .filter(provider=Payment.PAYLOV, transaction_id=transaction_id)
            .first()
        )
        if payment is None:
            logger.error(
                'paylov cancel: transaction %s is not one we recorded (params %s)',
                transaction_id,
                sorted(str(key)[:40] for key in params)[:20],
            )
            return _ok()
        if payment.cancelled_at:
            return _ok()  # delivered again

        order = Order.objects.select_for_update().get(pk=payment.order_id)

        payment.cancelled_at = timezone.now()
        payment.provider_status = 'cancelled'
        payment.verified_at = None
        payment.save(update_fields=['cancelled_at', 'provider_status', 'verified_at'])

        live = order.payments.filter(cancelled_at__isnull=True).order_by('performed_at')
        if not live.exists():
            if order.status in (Order.PAID, Order.HELD):
                order.status = Order.PAYMENT_CANCELLED
                order.save(update_fields=['status'])
            elif order.status == Order.APPLIED:
                from . import subscriptions

                subscriptions.reverse(order)
            elif order.kind == Order.SIGNUP and order.status in (Order.APPROVED, Order.PROVISION_FAILED):
                # Not being created right now: it never will be.
                order.status = Order.PAYMENT_CANCELLED
                order.save(update_fields=['status'])
                transaction.on_commit(lambda: notify.signup_payment_reversed(order))
            elif order.kind == Order.SIGNUP and order.status == Order.PROVISIONING:
                # Creation cannot be stopped half way; it takes the money off
                # the new balance when it finishes (provisioning.provision).
                transaction.on_commit(lambda: notify.signup_payment_reversed(order))
            elif order.kind == Order.SIGNUP and order.status == Order.ACTIVE:
                from . import subscriptions

                subscription = subscriptions.reverse_signup(order)
                transaction.on_commit(lambda: notify.signup_payment_reversed(order, subscription))
        elif not payment.is_duplicate:
            # The payment that settled the order is gone but a duplicate is still
            # held: that one now pays for the order instead of awaiting a refund.
            successor = live.first()
            if successor.is_duplicate:
                successor.is_duplicate = False
                successor.save(update_fields=['is_duplicate'])

    logger.warning('paylov cancel: transaction %s for order %s reversed', transaction_id, payment.order_id)

    return _ok()


# -- Verification ------------------------------------------------------------ #


def verify_payment(payment: Payment) -> Payment:
    """Ask Paylov's API about a payment a callback announced.

    Basic auth on the callback is a shared password; if it ever leaks, anyone
    can claim an order is paid. Paylov's API, called with our own credentials,
    cannot be talked into confirming a transaction it does not have.
    """
    record = paylov.get_transaction(payment.transaction_id)
    now = timezone.now()

    payment.checked_at = now
    payment.provider_status = str((record or {}).get('status') or 'not_found')[:32]

    mismatch = _record_mismatch(payment, record) if record is not None else None

    if record is None:
        logger.error('paylov verify: transaction %s (order %s) unknown to Paylov', payment.transaction_id, payment.order_id)
    elif mismatch:
        # Paylov has the transaction, but for another order or another sum: a
        # callback with the right password and a real transaction id of some
        # other, cheaper payment. Never counted as paid; operators look.
        logger.error(
            'paylov verify: transaction %s does not match order %s (%s); not counted as paid',
            payment.transaction_id,
            payment.order_id,
            mismatch,
        )
        payment.provider_status = 'mismatch'
        payment.verified_at = None
    elif payment.provider_status == PAYLOV_PAID:
        payment.verified_at = payment.verified_at or now
    elif payment.provider_status in PAYLOV_REVERSED:
        logger.warning(
            'paylov verify: transaction %s (order %s) is %s at Paylov',
            payment.transaction_id,
            payment.order_id,
            payment.provider_status,
        )

    payment.save(update_fields=['checked_at', 'provider_status', 'verified_at'])

    return payment


def _record_mismatch(payment: Payment, record: dict) -> str | None:
    """Why Paylov's record is not this payment, or None when it is.

    The callback names the order and the sum; Paylov's own record must say the
    same, or a real transaction for 1 000 sum could pay a 1 000 000 order.
    """
    amount = _int(record.get('amount_in_tiyin'))
    if amount != payment.amount_tiyin:
        return f'amount {amount} at Paylov, {payment.amount_tiyin} recorded'

    account = record.get('account')
    entries = account if isinstance(account, list) else []
    order_ids = {
        str(entry.get('value')).strip()
        for entry in entries
        if isinstance(entry, dict) and entry.get('name') == 'order_id'
    }
    if order_ids != {str(payment.order_id)}:
        return f'order {sorted(order_ids) or "none"} at Paylov'

    return None


def payments_to_verify():
    return Payment.objects.filter(
        verified_at__isnull=True,
        cancelled_at__isnull=True,
        performed_at__gte=timezone.now() - VERIFY_WINDOW,
    )
