"""
A self-service account's paid time, after the first order.

    created   when the first order's account is ready: the package it bought,
              paid from that moment for the months it bought
    renewed   by the client, from the cabinet: an order for the same limits for
              1/3/6/12 months, by card (Paylov) or — a company only — by bank
              transfer that an operator marks as received
    applied   once the money is confirmed, with nobody's approval: the period
              moves forward from where it stood, so time used while unpaid is
              paid for first (the debt), and the rest is new time
    reminded  7 and 3 days before the end, on the last day, and once it lapsed

The money is confirmed the way an operator's approval confirms it: Paylov's own
API, asked with our credentials, says the transaction is paid. A callback alone
is a claim made with a shared password, and extends nothing.
"""

import calendar
import logging
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.integrations.paylov.exceptions import PaylovError

from . import notify, pricing, quotas, services
from .models import Order, Payment, Subscription

logger = logging.getLogger('payments')

# Reminder days are counted on the customers' calendar, not the server's UTC.
LOCAL = ZoneInfo('Asia/Tashkent')

# Days before the end on which a reminder goes out; -1 is "lapsed".
REMINDER_STAGES = (7, 3, 0, -1)


class SubscriptionError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def add_months(moment, months: int):
    """The same day `months` later; the 31st becomes the month's last day."""
    month = moment.month - 1 + months
    year = moment.year + month // 12
    month = month % 12 + 1

    return moment.replace(year=year, month=month, day=min(moment.day, calendar.monthrange(year, month)[1]))


def for_account(account_name: str) -> Subscription | None:
    if not account_name:
        return None

    return Subscription.objects.select_related('applicant', 'origin').filter(account_name__iexact=account_name).first()


# -- Created with the account ------------------------------------------------ #


def create_for(order: Order) -> Subscription | None:
    """The subscription a newly active sign-up order gives its account. Safe to
    call twice. An order made by hand (no applicant) gets none."""
    if order.kind != Order.SIGNUP or order.applicant_id is None or not order.zadara_domain_id:
        return None

    start = order.provisioned_at or timezone.now()
    subscription, created = Subscription.objects.get_or_create(
        origin=order,
        defaults={
            'applicant_id': order.applicant_id,
            'account_name': order.account_name,
            'zadara_domain_id': order.zadara_domain_id,
            'limits': quotas.package(order),
            'paid_until': add_months(start, order.months or 1),
        },
    )
    if created:
        logger.info('order %s: subscription for "%s" paid until %s', order.pk, order.account_name, subscription.paid_until)

    return subscription


# -- Renewal ----------------------------------------------------------------- #


def quote(subscription: Subscription, months: int) -> dict:
    """The current limits at today's prices, for `months`."""
    return pricing.quote(dict(subscription.limits), months)


def renew(subscription: Subscription, months: int, method: str = Order.CARD) -> Order:
    """An order for `months` more of the same limits. A card order lives as long
    as a sign-up's; a bank transfer is given days, as transfers take them."""
    if method not in (Order.CARD, Order.BANK):
        raise SubscriptionError('invalid_method', 'Pay by card or by bank transfer.', 400)
    if method == Order.BANK and subscription.applicant.is_individual:
        raise SubscriptionError('bank_for_companies', 'Bank transfer is for companies; pay by card.', 400)

    try:
        quoted = quote(subscription, months)
    except pricing.QuoteError as err:
        raise SubscriptionError('invalid_quote', err.message, 400)

    order = services.create_order(
        quoted['amountTiyin'],
        email=subscription.email,
        description=f'OpenCloud: {subscription.account_name}, продление на {months} мес.',
        items=quoted,
        applicant=subscription.applicant,
        account_name=subscription.account_name,
        months=months,
    )
    order.kind = Order.RENEWAL
    order.method = method
    order.subscription = subscription
    fields = ['kind', 'method', 'subscription']
    if method == Order.BANK:
        order.expires_at = timezone.now() + timedelta(days=settings.BANK_TRANSFER_DAYS)
        fields.append('expires_at')
    order.save(update_fields=fields)

    return order


# -- Money in ---------------------------------------------------------------- #


def apply(order_id: int) -> Order | None:
    """Put a paid renewal's months on its subscription, once. Only on money
    confirmed: Paylov's API for a card, an operator for a transfer."""
    with transaction.atomic():
        order = Order.objects.select_for_update().filter(pk=order_id).first()
        if order is None or order.kind != Order.RENEWAL or order.status != Order.PAID:
            return None
        payment = order.settling_payment()
        if payment is None or not payment.verified_at:
            return None

        subscription = Subscription.objects.select_for_update().get(pk=order.subscription_id)
        before = subscription.paid_until
        subscription.paid_until = add_months(before, order.months)
        subscription.save(update_fields=['paid_until'])

        order.status = Order.APPLIED
        order.save(update_fields=['status'])

        transaction.on_commit(lambda: notify.renewal_applied(order, subscription, was_overdue=before <= order.paid_at))

    logger.info(
        'order %s: "%s" paid until %s (was %s)', order.pk, subscription.account_name, subscription.paid_until, before
    )

    return order


def settle(order_id: int) -> Order | None:
    """Confirm a paid renewal with Paylov and apply it. Run after the callback
    and again by the periodic verifier until it goes through."""
    order = Order.objects.filter(pk=order_id, kind=Order.RENEWAL, status=Order.PAID).first()
    if order is None:
        return None

    payment = order.settling_payment()
    if payment is not None and not payment.verified_at and payment.provider == Payment.PAYLOV:
        try:
            services.verify_payment(payment)
        except PaylovError as err:
            logger.warning('order %s: renewal not confirmed yet (%s)', order.pk, err.code)
            return None

    return apply(order.pk)


def renewals_to_settle():
    return Order.objects.filter(kind=Order.RENEWAL, status=Order.PAID).values_list('pk', flat=True)


def mark_transfer_received(order_id: int, operator_email: str, reference: str) -> Order:
    """An operator saw the bank transfer arrive. From here it is a paid order
    like any other — and, being confirmed by a person, already verified."""
    reference = (reference or '').strip()
    if not reference:
        raise SubscriptionError('reference_required', 'Give the payment order number from the bank statement.', 400)

    with transaction.atomic():
        order = Order.objects.select_for_update().filter(pk=order_id).first()
        if order is None:
            raise SubscriptionError('not_found', 'No such order.', 404)
        if order.kind != Order.RENEWAL or order.method != Order.BANK:
            raise SubscriptionError('not_a_transfer', 'Only a renewal invoiced for bank transfer is marked here.')
        if order.status not in (Order.AWAITING_PAYMENT, Order.EXPIRED):
            raise SubscriptionError('invalid_state', f'This order is already "{order.status}".')

        now = timezone.now()
        Payment.objects.create(
            order=order,
            provider=Payment.BANK,
            transaction_id=f'bank:{order.pk}:{reference}'[:64],
            amount_tiyin=order.amount_tiyin,
            currency=order.currency,
            provider_status='received',
            verified_at=now,
            payload={'reference': reference, 'markedBy': operator_email},
        )
        order.status = Order.PAID
        order.paid_at = now
        order.save(update_fields=['status', 'paid_at'])

    logger.info('order %s: bank transfer %s marked received by %s', order.pk, reference, operator_email)

    return apply(order.pk) or order


# -- Reminders --------------------------------------------------------------- #


def days_left(subscription: Subscription, today=None) -> int:
    today = today or timezone.localdate(timezone=LOCAL)

    return (timezone.localtime(subscription.paid_until, LOCAL).date() - today).days


def _stage(days: int) -> int | None:
    if days > REMINDER_STAGES[0]:
        return None
    if days < 0:
        return -1

    return min(stage for stage in REMINDER_STAGES if stage >= days)


def send_reminders(today=None) -> dict:
    """One pass a day: each subscription gets the reminder for where it stands,
    unless that one was sent already. A missed day sends the current stage, not
    every stage it skipped."""
    sent = 0
    for subscription in Subscription.objects.select_related('applicant', 'origin'):
        days = days_left(subscription, today)
        stage = _stage(days)
        if stage is None:
            continue

        key = f'{timezone.localtime(subscription.paid_until, LOCAL).date()}:{stage}'
        if subscription.last_reminder == key:
            continue

        subscription.last_reminder = key
        subscription.save(update_fields=['last_reminder'])
        if stage == -1:
            notify.subscription_lapsed(subscription)
        else:
            notify.subscription_ending(subscription, days=days)
        sent += 1

    return {'sent': sent}
