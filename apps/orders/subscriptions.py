"""
A self-service account's limits and the balance that pays for them.

    created   when the first order's account is ready: the time that order
              bought becomes the opening balance
    charged   once a day (Asia/Tashkent): that day at the limits of the moment,
              a month's price split over the month's days — a whole month costs
              exactly the monthly price; the balance may go below zero, and
              that is the debt
    topped up by the client, from the cabinet: an order for 1/3/6/12 months of
              some limits, by card (Paylov) or — a company only — by bank
              transfer that an operator marks as received; once the money is
              confirmed it goes on the balance (the debt is paid first), with
              nobody's approval, and limits it was priced at replace the
              current ones
    changed   at once, either way: fewer resources are refused while the
              account uses more, and charge less from the next day; more are
              charged for the rest of today at once, and need a balance that
              still pays for tomorrow — otherwise the client tops up with them
    reversed  money Paylov gives back is taken off the balance again
    suspended for not paying — see `orders.suspension`; not charged meanwhile
    reminded  7 and 3 days before the balance runs out, on the last day it
              covers, and once it has run out

The money is confirmed the way an operator's approval confirms it: Paylov's own
API, asked with our credentials, says the transaction is paid. A callback alone
is a claim made with a shared password, and moves nothing.
"""

import calendar
import logging
import math
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.billing.models import Resource
from apps.integrations.paylov.exceptions import PaylovError

from . import notify, pricing, quotas, services
from .models import LedgerEntry, Order, Payment, Subscription

logger = logging.getLogger('payments')

# Days are the customers' days, not the server's UTC ones.
LOCAL = ZoneInfo('Asia/Tashkent')

# Days before the end on which a reminder goes out; -1 is "lapsed".
REMINDER_STAGES = (7, 3, 0, -1)

# How far ahead `paid_until` is looked for: a balance worth more is "10 years".
HORIZON_DAYS = 3660


class SubscriptionError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 409, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}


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


# -- Days and money ---------------------------------------------------------- #


def local_day(moment=None) -> date:
    return timezone.localtime(moment or timezone.now(), LOCAL).date()


def day_start(day: date) -> datetime:
    return datetime.combine(day, time(0), tzinfo=LOCAL)


def monthly_tiyin(limits: dict) -> int:
    """A month of `limits` at today's prices, VAT as the price list has it.
    Raises `pricing.QuoteError` when they cannot be priced."""
    return pricing.quote(dict(limits), 1)['amountTiyin']


def day_charge(monthly: int, day: date) -> int:
    """The share of a monthly price that falls on `day`. The shares of a month
    add up to the monthly price exactly: no tiyin made or lost to rounding."""
    days = calendar.monthrange(day.year, day.month)[1]

    return monthly * day.day // days - monthly * (day.day - 1) // days


def runs_out(balance: int, monthly: int, after: date) -> date:
    """The first day after `after` that `balance` does not pay for in full."""
    day = after + timedelta(days=1)
    for _ in range(HORIZON_DAYS):
        cost = day_charge(monthly, day)
        if balance < cost:
            break
        balance -= cost
        day += timedelta(days=1)

    return day


def _record(subscription: Subscription, kind: str, amount: int, **fields) -> LedgerEntry:
    subscription.balance_tiyin += amount

    return LedgerEntry.objects.create(
        subscription=subscription, kind=kind, amount_tiyin=amount, balance_after=subscription.balance_tiyin, **fields
    )


def _refresh_paid_until(subscription: Subscription, debt_from: date | None = None) -> None:
    """Where the balance runs out. In debt it stays at the day the debt began
    (`debt_from`, when the caller knows it)."""
    if subscription.charged_through is None:
        return
    if subscription.balance_tiyin < 0:
        start = day_start(debt_from or subscription.charged_through)
        if subscription.paid_until > start:
            subscription.paid_until = start
        return
    try:
        monthly = monthly_tiyin(subscription.limits)
    except pricing.QuoteError:
        logger.error('"%s": limits %s cannot be priced', subscription.account_name, subscription.limits)
        return
    subscription.paid_until = day_start(runs_out(subscription.balance_tiyin, monthly, subscription.charged_through))


_SAVED = ['balance_tiyin', 'charged_through', 'paid_until', 'limits']


# -- Created with the account ------------------------------------------------ #


def create_for(order: Order) -> Subscription | None:
    """The subscription a newly active sign-up order gives its account, its
    balance opened from the months the order paid for. Safe to call twice. An
    order made by hand (no applicant) gets none."""
    if order.kind != Order.SIGNUP or order.applicant_id is None or not order.zadara_domain_id:
        return None

    start = order.provisioned_at or timezone.now()
    with transaction.atomic():
        subscription, created = Subscription.objects.get_or_create(
            origin=order,
            defaults={
                'applicant_id': order.applicant_id,
                'account_name': order.account_name,
                'zadara_domain_id': order.zadara_domain_id,
                'limits': quotas.package(order),
                # From the start of the day it began on, which is charged whole.
                'paid_until': add_months(day_start(local_day(start)), order.months or 1),
            },
        )
        if created:
            open_balance(subscription, local_day(start))
            logger.info(
                'order %s: subscription for "%s", balance %s, paid until %s',
                order.pk, order.account_name, subscription.balance_tiyin, subscription.paid_until,
            )

    return subscription


def open_balance(subscription: Subscription, today: date | None = None) -> bool:
    """Turn paid time into money, once: an account from before the balance, or
    a new one (its sign-up bought months). The days after today up to
    `paid_until` are worth what they cost at today's prices for its limits;
    today is taken as paid. Time already run out opens as the debt for the days
    since. False when the limits cannot be priced: the next run tries again."""
    if subscription.charged_through is not None:
        return True
    today = today or local_day()
    try:
        monthly = monthly_tiyin(subscription.limits)
    except pricing.QuoteError:
        logger.error('"%s": limits %s cannot be priced; balance not opened', subscription.account_name, subscription.limits)
        return False

    end = subscription.paid_until
    if end > day_start(today + timedelta(days=1)):
        amount, day = 0, today + timedelta(days=1)
        while day_start(day) < end:
            amount += day_charge(monthly, day)
            day += timedelta(days=1)
    else:
        amount, day = 0, local_day(end)
        if day_start(day) < end:
            day += timedelta(days=1)   # the day it ran out on was paid in part: taken as paid
        while day <= today:
            amount -= day_charge(monthly, day)
            day += timedelta(days=1)

    _record(subscription, LedgerEntry.OPENING, amount, order=subscription.origin, limits=dict(subscription.limits))
    subscription.charged_through = today
    _refresh_paid_until(subscription)
    subscription.save(update_fields=_SAVED)

    return True


# -- The daily charge -------------------------------------------------------- #


def charge(subscription: Subscription, today: date) -> int:
    """Charge every day from the last one charged through `today`, at the
    current limits. Called with the subscription locked. Returns days charged."""
    if subscription.charged_through is None:
        open_balance(subscription, today)
        return 0
    if subscription.charged_through >= today:
        return 0
    if subscription.is_suspended:
        # Not used while cut off, so not charged: the days pass, the debt stays.
        subscription.charged_through = today
        subscription.save(update_fields=['charged_through'])
        return 0
    try:
        monthly = monthly_tiyin(subscription.limits)
    except pricing.QuoteError:
        logger.error('"%s": limits %s cannot be priced; not charged', subscription.account_name, subscription.limits)
        return 0

    debt_from = None
    days = 0
    day = subscription.charged_through + timedelta(days=1)
    while day <= today:
        was_paid = subscription.balance_tiyin >= 0
        _record(subscription, LedgerEntry.CHARGE, -day_charge(monthly, day), day=day, limits=dict(subscription.limits))
        if was_paid and subscription.balance_tiyin < 0:
            debt_from = day
        subscription.charged_through = day
        days += 1
        day += timedelta(days=1)

    _refresh_paid_until(subscription, debt_from)
    subscription.save(update_fields=_SAVED)

    return days


def charge_due(now=None) -> dict:
    """One pass, hourly: each account charged up to today. A missed run is
    caught up by the next one, day by day."""
    today = local_day(now)
    charged = opened = 0
    stale = Subscription.objects.filter(charged_through__isnull=True) | Subscription.objects.filter(
        charged_through__lt=today
    )
    for pk in stale.values_list('pk', flat=True):
        with transaction.atomic():
            subscription = Subscription.objects.select_for_update().get(pk=pk)
            if subscription.charged_through is None:
                opened += open_balance(subscription, today)
            else:
                charged += charge(subscription, today)

    return {'charged': charged, 'opened': opened}


# -- Top-up ------------------------------------------------------------------ #


def quote(subscription: Subscription, months: int, limits: dict | None = None) -> dict:
    """`months` of `limits` (the current ones unless given) at today's prices."""
    return pricing.quote(dict(limits or subscription.limits), months)


def renew(subscription: Subscription, months: int, method: str = Order.CARD, limits: dict | None = None) -> Order:
    """An order for `months` of money onto the balance, priced at `limits` —
    the current ones, or new ones the account switches to once it is paid."""
    _check_method(subscription, method)
    new = dict(limits or subscription.limits)
    if new != subscription.limits:
        _check_fits(subscription, new)

    try:
        quoted = quote(subscription, months, new)
    except pricing.QuoteError as err:
        raise SubscriptionError('invalid_quote', err.message, 400)

    order = services.create_order(
        quoted['amountTiyin'],
        email=subscription.email,
        description=f'OpenCloud: {subscription.account_name}, пополнение баланса на {months} мес.',
        items=quoted,
        applicant=subscription.applicant,
        account_name=subscription.account_name,
        months=months,
    )
    return _attach(order, subscription, Order.RENEWAL, method, {'limits': new, 'from': dict(subscription.limits)})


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


def _extra_today(subscription: Subscription, new: dict, today: date) -> int:
    """What the rest of today costs more at `new` — today is paid at the
    current limits already. Nothing back for fewer: the day is used."""
    if subscription.charged_through is None or subscription.charged_through < today:
        return 0
    more = day_charge(monthly_tiyin(new), today) - day_charge(monthly_tiyin(subscription.limits), today)

    return max(more, 0)


def change_quote(subscription: Subscription, new: dict, now=None) -> dict:
    """What switching to `new` now means: the price a month and a day before
    and after, what today costs more, whether the balance allows it, where it
    then runs out, what is in use above any decrease, and the top-ups at `new`."""
    today = local_day(now)
    way = direction(subscription.limits, new)
    try:
        monthly_now = monthly_tiyin(subscription.limits)
        monthly_after = monthly_tiyin(new)
        extra = _extra_today(subscription, new, today)
        top_ups = [
            {'months': months, 'total': q['total'], 'amountTiyin': q['amountTiyin']}
            for months in pricing.TERMS
            for q in [pricing.quote(new, months)]
        ]
    except pricing.QuoteError as err:
        raise SubscriptionError('invalid_quote', err.message, 400, {'field': err.field})

    tomorrow = today + timedelta(days=1)
    balance = subscription.balance_tiyin - extra
    need = max(day_charge(monthly_after, tomorrow) - balance, 0) if monthly_after > monthly_now else 0
    through = subscription.charged_through or today

    return {
        'direction': way,
        'limits': new,
        'monthlyNowTiyin': monthly_now,
        'monthlyAfterTiyin': monthly_after,
        'dailyNowTiyin': day_charge(monthly_now, tomorrow),
        'dailyAfterTiyin': day_charge(monthly_after, tomorrow),
        'extraTodayTiyin': extra,
        'balanceAfterTiyin': balance,
        'enough': need == 0,
        'needTiyin': need,
        'paidUntilAfter': day_start(runs_out(balance, monthly_after, through)).isoformat() if balance >= 0 else None,
        'overLimits': over_limits(subscription, new) if way in (DOWN, MIXED) else [],
        'topUps': top_ups,
    }


def _check_fits(subscription: Subscription, new: dict) -> None:
    if direction(subscription.limits, new) not in (DOWN, MIXED):
        return
    problems = over_limits(subscription, new)
    if problems:
        raise SubscriptionError(
            'usage_exceeds', 'The account uses more than the new limits allow.', 409, {'overLimits': problems}
        )


def change(subscription: Subscription, new: dict, now=None) -> Subscription:
    """Switch to `new` limits now, paid from the balance. Fewer are refused
    while in use; more need a balance that, after the rest of today at them,
    still pays for tomorrow."""
    if subscription.is_suspended:
        raise SubscriptionError('suspended', 'The account is suspended: pay the debt first.')
    if direction(subscription.limits, new) == SAME:
        raise SubscriptionError('no_change', 'These are the limits you have.', 400)
    _check_fits(subscription, new)   # asks the cloud: before the lock, not under it

    today = local_day(now)
    with transaction.atomic():
        subscription = Subscription.objects.select_for_update().select_related('applicant', 'origin').get(
            pk=subscription.pk
        )
        if subscription.charged_through is None and not open_balance(subscription, today):
            raise SubscriptionError('unpriced', 'The limits cannot be priced right now.', 503)
        try:
            monthly_after = monthly_tiyin(new)
            raising = monthly_after > monthly_tiyin(subscription.limits)
            extra = _extra_today(subscription, new, today)
        except pricing.QuoteError as err:
            raise SubscriptionError('invalid_quote', err.message, 400, {'field': err.field})
        if raising:
            need = day_charge(monthly_after, today + timedelta(days=1)) - (subscription.balance_tiyin - extra)
            if need > 0:
                raise SubscriptionError(
                    'insufficient_balance',
                    'The balance does not pay for the new limits: top up with them instead.',
                    409,
                    {'needTiyin': need},
                )
        _switch(subscription, new, extra)

    return subscription


def _switch(subscription: Subscription, new: dict, extra: int, order: Order | None = None) -> None:
    """Put `new` limits on a locked subscription, charging `extra` for today."""
    previous = dict(subscription.limits)
    if extra:
        _record(subscription, LedgerEntry.CHANGE, -extra, day=subscription.charged_through, order=order, limits=dict(new))
    subscription.limits = dict(new)
    _refresh_paid_until(subscription)
    subscription.save(update_fields=_SAVED)
    transaction.on_commit(lambda: _limits_changed(subscription, previous))
    logger.info('"%s": limits %s (were %s), today +%s', subscription.account_name, new, previous, extra)


def _limits_changed(subscription: Subscription, previous: dict) -> None:
    _enqueue_quota_sync(subscription.origin_id)
    notify.limits_changed(subscription, previous)


def _enqueue_quota_sync(order_id: int) -> None:
    from .tasks import sync_account_quotas

    sync_account_quotas.delay(order_id)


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


# -- Money in ---------------------------------------------------------------- #


def apply(order_id: int) -> Order | None:
    """Put a paid order's money on its subscription's balance, once — and, when
    it was priced at other limits than the account had, switch to them, unless
    the limits moved since (then the money alone goes on, and the client
    changes them from the cabinet). Only on money confirmed: Paylov's API for a
    card, an operator for a transfer."""
    with transaction.atomic():
        order = Order.objects.select_for_update().filter(pk=order_id).first()
        if order is None or order.kind not in Order.PAID_TIME_KINDS or order.status != Order.PAID:
            return None
        payment = order.settling_payment()
        if payment is None or not payment.verified_at:
            return None

        subscription = Subscription.objects.select_for_update().select_related('applicant', 'origin').get(
            pk=order.subscription_id
        )
        today = local_day()
        if subscription.charged_through is None:
            open_balance(subscription, today)
        was_in_debt = subscription.balance_tiyin < 0

        _record(subscription, LedgerEntry.PAYMENT, order.amount_tiyin, order=order)
        basis = order.basis or {}
        target = basis.get('to') or basis.get('limits')
        switched = False
        if target and basis.get('from') and target != basis['from']:
            if subscription.limits == basis['from']:
                try:
                    extra = _extra_today(subscription, target, today)
                except pricing.QuoteError:
                    extra = 0
                _switch(subscription, target, extra, order)
                switched = True
            else:
                logger.warning('order %s: limits moved since it was priced; money credited, limits kept', order.pk)
        if not switched:
            _refresh_paid_until(subscription)
            subscription.save(update_fields=_SAVED)

        order.basis = {**basis, 'applied': {'balanceAfter': subscription.balance_tiyin, 'limitsSwitched': switched}}
        order.status = Order.APPLIED
        order.save(update_fields=['status', 'basis'])
        transaction.on_commit(lambda: notify.topup_applied(order, subscription, was_in_debt=was_in_debt))
        if subscription.is_suspended:
            transaction.on_commit(lambda: _resume_if_paid(subscription.pk))
        logger.info(
            'order %s: "%s" +%s, balance %s, paid until %s',
            order.pk, subscription.account_name, order.amount_tiyin, subscription.balance_tiyin, subscription.paid_until,
        )

    return order


def _resume_if_paid(pk: int) -> None:
    from .suspension import resume_if_paid

    resume_if_paid(pk)


def reverse(order: Order) -> None:
    """Paylov gave an applied order's money back: take it off the balance
    again. Limits it switched to stay — the balance pays for them, or runs
    out. Called by the cancel webhook inside its transaction, the order locked."""
    if order.status != Order.APPLIED or order.subscription_id is None:
        return

    subscription = Subscription.objects.select_for_update().select_related('applicant', 'origin').get(
        pk=order.subscription_id
    )
    if subscription.charged_through is None:
        open_balance(subscription)
    _record(subscription, LedgerEntry.REVERSAL, -order.amount_tiyin, order=order)
    _refresh_paid_until(subscription)
    subscription.save(update_fields=_SAVED)

    order.status = Order.PAYMENT_CANCELLED
    order.save(update_fields=['status'])
    transaction.on_commit(lambda: notify.payment_reversed(order, subscription))
    logger.warning('order %s: payment reversed; balance %s', order.pk, subscription.balance_tiyin)


def reverse_signup(order: Order) -> Subscription | None:
    """Paylov gave back the money of a sign-up order whose account exists: what
    it paid for opened the balance, so it comes off the balance again and the
    account goes the way of any debtor. Once only; None when there is no
    account (yet)."""
    if order.kind != Order.SIGNUP:
        return None
    with transaction.atomic():
        subscription = Subscription.objects.select_for_update().filter(origin=order).first()
        if subscription is None:
            return None
        if LedgerEntry.objects.filter(subscription=subscription, order=order, kind=LedgerEntry.REVERSAL).exists():
            return subscription
        if subscription.charged_through is None:
            open_balance(subscription)
        _record(subscription, LedgerEntry.REVERSAL, -order.amount_tiyin, order=order)
        _refresh_paid_until(subscription)
        subscription.save(update_fields=_SAVED)
    logger.warning(
        'order %s: sign-up payment reversed; "%s" balance %s',
        order.pk, subscription.account_name, subscription.balance_tiyin,
    )

    return subscription


def signup_payment_gone(order: Order) -> bool:
    """Every payment of this order has been given back."""
    return order.payments.exists() and not order.payments.filter(cancelled_at__isnull=True).exists()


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
    # A suspended account was told so, and is told again by nothing here.
    for subscription in Subscription.objects.select_related('applicant', 'origin').filter(suspended_at__isnull=True):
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
