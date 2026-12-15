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
    upgraded  more of some resources, now: the extra at today's price for what
              is left of the paid period, and the quotas raised once it is paid
    downgraded  fewer, from the end of the period already paid (no refund for
              time paid at the higher limits); refused while the account uses
              more than the new limits; renewals are priced at the new limits
    held      a paid order whose subscription moved since it was priced (another
              order went through first) is not applied but left to an operator
    reversed  money Paylov gives back undoes what its order applied
    reminded  7 and 3 days before the end, on the last day, and once it lapsed

The money is confirmed the way an operator's approval confirms it: Paylov's own
API, asked with our credentials, says the transaction is paid. A callback alone
is a claim made with a shared password, and extends nothing.
"""

import calendar
import logging
import math
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.billing.models import Resource
from apps.integrations.paylov.exceptions import PaylovError

from . import notify, pricing, quotas, services
from .models import Order, Payment, Subscription

logger = logging.getLogger('payments')

# Reminder days are counted on the customers' calendar, not the server's UTC.
LOCAL = ZoneInfo('Asia/Tashkent')

# Days before the end on which a reminder goes out; -1 is "lapsed".
REMINDER_STAGES = (7, 3, 0, -1)


class SubscriptionError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 409, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}


def _iso(moment) -> str:
    return moment.isoformat()


def _same_moment(iso: str | None, moment) -> bool:
    parsed = parse_datetime(iso) if iso else None

    return parsed is not None and parsed == moment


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


def next_limits(subscription: Subscription) -> dict:
    """The limits the next period is paid for: a scheduled downgrade's, or the
    current ones."""
    return dict(subscription.pending_limits or subscription.limits)


def quote(subscription: Subscription, months: int) -> dict:
    """The next period's limits at today's prices, for `months`."""
    return pricing.quote(next_limits(subscription), months)


def renew(subscription: Subscription, months: int, method: str = Order.CARD) -> Order:
    """An order for `months` more of the next period's limits."""
    _check_method(subscription, method)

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
    return _attach(order, subscription, Order.RENEWAL, method, {'limits': next_limits(subscription)})


def _check_method(subscription: Subscription, method: str) -> None:
    if method not in (Order.CARD, Order.BANK):
        raise SubscriptionError('invalid_method', 'Pay by card or by bank transfer.', 400)
    if method == Order.BANK and subscription.applicant.is_individual:
        raise SubscriptionError('bank_for_companies', 'Bank transfer is for companies; pay by card.', 400)


def _attach(order: Order, subscription: Subscription, kind: str, method: str, basis: dict) -> Order:
    """Make a fresh order one of this subscription's. A card order lives as long
    as a sign-up's; a bank transfer is given days, as transfers take them."""
    order.kind = kind
    order.method = method
    order.subscription = subscription
    order.basis = basis
    fields = ['kind', 'method', 'subscription', 'basis']
    if method == Order.BANK:
        order.expires_at = timezone.now() + timedelta(days=settings.BANK_TRANSFER_DAYS)
        fields.append('expires_at')
    order.save(update_fields=fields)

    return order


# -- Changing the limits ----------------------------------------------------- #

UP, DOWN, SAME, MIXED = 'up', 'down', 'same', 'mixed'


def clean_limits(raw) -> dict:
    """A requested package, checked the way a sign-up's is (whole numbers, the
    caps, vCPU + RAM + a disk), as resource → quantity without zeroes."""
    try:
        quoted = pricing.quote(raw, 1)
    except pricing.QuoteError as err:
        raise SubscriptionError('invalid_quote', err.message, 400, {'field': err.field})

    return {line['resource']: int(line['quantity']) for line in quoted['lines']}


def direction(current: dict, new: dict) -> str:
    keys = set(current) | set(new)
    more = any(int(new.get(k, 0)) > int(current.get(k, 0)) for k in keys)
    less = any(int(new.get(k, 0)) < int(current.get(k, 0)) for k in keys)
    if more and less:
        return MIXED
    if more:
        return UP
    if less:
        return DOWN

    return SAME


def remaining(subscription: Subscription, now=None) -> tuple[int, int, int]:
    """What is left of the paid period: whole calendar months, then days (a
    started day counts) of a month that has `period_days` days."""
    now = now or timezone.now()
    end = subscription.paid_until
    months = 0
    while add_months(now, months + 1) <= end:
        months += 1
    anchor = add_months(now, months)
    period_days = (add_months(anchor, 1) - anchor).days
    days = max(math.ceil((end - anchor).total_seconds() / 86400), 0)
    if days >= period_days:
        months, days = months + 1, 0

    return months, days, period_days


def _changeable(subscription: Subscription) -> None:
    if subscription.is_overdue:
        raise SubscriptionError('overdue', 'The paid period is over: renew first, then change the limits.')


def upgrade_quote(subscription: Subscription, new: dict, now=None) -> dict:
    months, days, period_days = remaining(subscription, now)
    try:
        return pricing.upgrade_quote(dict(subscription.limits), new, months, days, period_days)
    except pricing.QuoteError as err:
        raise SubscriptionError('invalid_quote', err.message, 400, {'field': err.field})


def upgrade(subscription: Subscription, new: dict, method: str = Order.CARD) -> Order:
    """An order for more of some resources until the paid period ends. Applied
    — limits and quotas raised — once its money is confirmed."""
    _check_method(subscription, method)
    _changeable(subscription)
    if subscription.pending_limits:
        raise SubscriptionError(
            'downgrade_scheduled', 'A downgrade is scheduled: cancel it before adding resources.'
        )
    if direction(subscription.limits, new) != UP:
        raise SubscriptionError('not_an_upgrade', 'Only increases are paid now; decreases start next period.', 400)

    quoted = upgrade_quote(subscription, new)
    order = services.create_order(
        quoted['amountTiyin'],
        email=subscription.email,
        description=f'OpenCloud: {subscription.account_name}, увеличение лимитов',
        items=quoted,
        applicant=subscription.applicant,
        account_name=subscription.account_name,
        months=quoted['months'],
    )

    return _attach(
        order,
        subscription,
        Order.UPGRADE,
        method,
        {'from': dict(subscription.limits), 'to': new, 'paidUntil': _iso(subscription.paid_until)},
    )


def usage(subscription: Subscription) -> dict:
    """What the account holds now, per priced resource, in the package's units
    (GB rounded up) and without the cloud's own machines."""
    from apps.accounts import system_resources
    from apps.integrations.zadara import resources, service

    token = service.get_service_token()
    domain_id = subscription.zadara_domain_id
    project_ids = list(service.list_domain_projects(domain_id))
    held = system_resources.quota_held(resources.list_vms(token), resources.list_volumes(token), project_ids)
    rows = system_resources.without_system_quota(resources.list_domain_quotas(token, domain_id), held, limits=False)
    allocated = {row.get('name'): int(row.get('allocated') or 0) for row in rows}

    def gb(megabytes: int) -> int:
        return math.ceil(megabytes / quotas.MB_PER_GB)

    ssd = settings.ZADARA_ONBOARDING_SSD_VOLUME_TYPE_ID
    hdd = settings.ZADARA_ONBOARDING_HDD_VOLUME_TYPE_ID

    return {
        Resource.VCPU.value: allocated.get('cores', 0),
        Resource.RAM_GB.value: gb(allocated.get('ram_mb', 0)),
        Resource.SSD_GB.value: gb(allocated.get(f'{quotas.VOLUME_CAPACITY_PREFIX}{ssd}', 0)) if ssd else 0,
        Resource.HDD_GB.value: gb(allocated.get(f'{quotas.VOLUME_CAPACITY_PREFIX}{hdd}', 0)) if hdd else 0,
        Resource.ELASTIC_IP.value: subscription.origin.elastic_ips_used,
    }


def over_limits(subscription: Subscription, new: dict) -> list[dict]:
    """Where the account holds more than `new` allows. Raises when the cloud
    cannot be asked: an unknown usage must not pass for none."""
    from apps.integrations.zadara.exceptions import ZadaraError

    try:
        used = usage(subscription)
    except ZadaraError as err:
        raise SubscriptionError('usage_unavailable', f'Could not read what the account uses ({err.code}).', 502)

    return [
        {'resource': key, 'used': used[key], 'limit': int(new.get(key, 0))}
        for key in used
        if used[key] > int(new.get(key, 0))
    ]


def schedule_downgrade(subscription: Subscription, new: dict) -> Subscription:
    """Fewer resources from the end of the period already paid. Refused while
    the account uses more than the new limits allow: the client frees them first."""
    _changeable(subscription)
    if direction(subscription.limits, new) != DOWN:
        raise SubscriptionError('not_a_downgrade', 'Only decreases are scheduled; increases are paid now.', 400)

    problems = over_limits(subscription, new)
    if problems:
        raise SubscriptionError(
            'usage_exceeds', 'The account uses more than the new limits allow.', 409, {'overLimits': problems}
        )

    subscription.pending_limits = new
    subscription.pending_from = subscription.paid_until
    subscription.save(update_fields=['pending_limits', 'pending_from'])
    logger.info('"%s": downgrade to %s from %s', subscription.account_name, new, subscription.pending_from)
    transaction.on_commit(lambda: notify.downgrade_scheduled(subscription))

    return subscription


def cancel_downgrade(subscription: Subscription) -> Subscription:
    if subscription.pending_limits:
        subscription.pending_limits = {}
        subscription.pending_from = None
        subscription.save(update_fields=['pending_limits', 'pending_from'])
        logger.info('"%s": scheduled downgrade cancelled', subscription.account_name)

    return subscription


def apply_due_downgrades(now=None) -> int:
    """Switch every scheduled downgrade whose date has come. Hourly."""
    now = now or timezone.now()
    switched = 0
    for pk in Subscription.objects.filter(pending_from__lte=now).exclude(pending_limits={}).values_list('pk', flat=True):
        with transaction.atomic():
            subscription = Subscription.objects.select_for_update().get(pk=pk)
            if not subscription.pending_limits or subscription.pending_from > now:
                continue
            previous = dict(subscription.limits)
            subscription.limits = dict(subscription.pending_limits)
            subscription.pending_limits = {}
            subscription.pending_from = None
            subscription.save(update_fields=['limits', 'pending_limits', 'pending_from'])
            transaction.on_commit(lambda s=subscription, p=previous: _limits_changed(s, p, notify.downgrade_applied))
        switched += 1
        logger.info('"%s": downgraded to %s', subscription.account_name, subscription.limits)

    return switched


def _limits_changed(subscription: Subscription, previous: dict, notice) -> None:
    _enqueue_quota_sync(subscription.origin_id)
    notice(subscription, previous)


def _enqueue_quota_sync(order_id: int) -> None:
    from .tasks import sync_account_quotas

    sync_account_quotas.delay(order_id)


# -- Money in ---------------------------------------------------------------- #


def _stale(order: Order, subscription: Subscription) -> str | None:
    """Why this order no longer fits the subscription it was priced against,
    or None. Orders made before `basis` existed are taken as they are."""
    basis = order.basis or {}
    if order.kind == Order.RENEWAL:
        if 'limits' in basis and basis['limits'] != next_limits(subscription):
            return 'the limits changed since the renewal was priced'
    elif order.kind == Order.UPGRADE:
        if basis.get('from') != subscription.limits:
            return 'the limits changed since the upgrade was priced'
        if not _same_moment(basis.get('paidUntil'), subscription.paid_until):
            return 'the paid period changed since the upgrade was priced'

    return None


def apply(order_id: int) -> Order | None:
    """Put a paid renewal's months, or an upgrade's limits, on its subscription,
    once. Only on money confirmed: Paylov's API for a card, an operator for a
    transfer. An order priced against a subscription that has moved since is
    held for an operator instead — applying it would give more than was paid
    for, or charge for what is already there."""
    with transaction.atomic():
        order = Order.objects.select_for_update().filter(pk=order_id).first()
        if order is None or order.kind not in Order.PAID_TIME_KINDS or order.status != Order.PAID:
            return None
        payment = order.settling_payment()
        if payment is None or not payment.verified_at:
            return None

        subscription = Subscription.objects.select_for_update().get(pk=order.subscription_id)
        reason = _stale(order, subscription)
        if reason:
            order.status = Order.HELD
            order.save(update_fields=['status'])
            transaction.on_commit(lambda: notify.order_held(order, subscription, reason))
            logger.warning('order %s: paid but held — %s', order.pk, reason)
            return order

        if order.kind == Order.RENEWAL:
            before = subscription.paid_until
            subscription.paid_until = add_months(before, order.months)
            subscription.save(update_fields=['paid_until'])
            order.basis = {**order.basis, 'applied': {'before': _iso(before), 'after': _iso(subscription.paid_until)}}
            transaction.on_commit(
                lambda: notify.renewal_applied(order, subscription, was_overdue=before <= order.paid_at)
            )
            logger.info(
                'order %s: "%s" paid until %s (was %s)',
                order.pk, subscription.account_name, subscription.paid_until, before,
            )
        else:
            previous = dict(subscription.limits)
            subscription.limits = dict(order.basis['to'])
            subscription.save(update_fields=['limits'])
            order.basis = {**order.basis, 'applied': {'limits': dict(subscription.limits)}}
            transaction.on_commit(lambda: _limits_changed(subscription, previous, notify.upgrade_applied))
            logger.info('order %s: "%s" limits %s (were %s)', order.pk, subscription.account_name, subscription.limits, previous)

        order.status = Order.APPLIED
        order.save(update_fields=['status', 'basis'])

    return order


def reverse(order: Order) -> None:
    """Paylov gave an applied order's money back: undo what it applied. Called
    by the cancel webhook inside its transaction, the order locked. Exact when
    nothing moved the subscription since; otherwise the best undo is made and
    an operator is told to look."""
    if order.status != Order.APPLIED or order.subscription_id is None:
        return

    subscription = Subscription.objects.select_for_update().get(pk=order.subscription_id)
    applied = (order.basis or {}).get('applied') or {}
    exact = True
    if order.kind == Order.RENEWAL:
        if _same_moment(applied.get('after'), subscription.paid_until) and applied.get('before'):
            subscription.paid_until = parse_datetime(applied['before'])
        else:
            subscription.paid_until = add_months(subscription.paid_until, -order.months)
            exact = False
        subscription.save(update_fields=['paid_until'])
    elif order.kind == Order.UPGRADE:
        if subscription.limits == applied.get('limits', order.basis.get('to')):
            subscription.limits = dict(order.basis['from'])
            subscription.save(update_fields=['limits'])
            transaction.on_commit(lambda: _enqueue_quota_sync(subscription.origin_id))
        else:
            exact = False

    order.status = Order.PAYMENT_CANCELLED
    order.save(update_fields=['status'])
    transaction.on_commit(lambda: notify.payment_reversed(order, subscription, exact=exact))
    logger.warning('order %s: payment reversed; undone %s', order.pk, 'exactly' if exact else 'approximately')


def settle(order_id: int) -> Order | None:
    """Confirm a paid renewal with Paylov and apply it. Run after the callback
    and again by the periodic verifier until it goes through."""
    order = Order.objects.filter(pk=order_id, kind__in=Order.PAID_TIME_KINDS, status=Order.PAID).first()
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
    return Order.objects.filter(kind__in=Order.PAID_TIME_KINDS, status=Order.PAID).values_list('pk', flat=True)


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
        if order.kind not in Order.PAID_TIME_KINDS or order.method != Order.BANK:
            raise SubscriptionError('not_a_transfer', 'Only an order invoiced for bank transfer is marked here.')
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
