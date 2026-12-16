"""
Cutting off an account that does not pay, and letting it back in.

    individual  its balance ran out and stayed below zero for the grace days
                (SUBSCRIPTION_GRACE_DAYS, 3) → suspended by itself; resumed by
                itself once a payment brings the balance back to zero or more
    company     only by an operator, from the admin panel, and resumed by one

Suspended means, in the cloud: the account (Zadara domain) disabled — every
sign-in of its users refused, console, API and CLI alike, so nobody starts the
machines again — and its machines stopped, except the cloud's own (coredns).
Nothing is deleted: the data is kept for SUBSCRIPTION_RETENTION_DAYS (30), and
after that the operators are told to decide; deleting is theirs to do by hand.

While suspended, the balance is not charged: the account is not used, and the
debt does not grow. Charging starts again the day after it is resumed.

The client, being unable to sign in to the cloud, pays from the e-mail sign-in
(`/signup` → `/orders`) — the same one the first order was placed from.

The wanted state lives on the subscription (`suspended_at`) and is set in the
database first; bringing the cloud to it is the worker's (`sync`), which
records what it did (`cloud_blocked`, `stopped_vms`) and what the cloud refused
(`cloud_error`). Whatever is out of step is retried by the hourly pass.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.signup.models import Applicant

from . import notify
from .models import Subscription
from .subscriptions import SubscriptionError

logger = logging.getLogger('payments')

_RUNNING = {'active', 'running'}
_LOCK_SECONDS = 15 * 60


def grace_ends(subscription: Subscription):
    """When an individual's unpaid account is suspended, or None while it is paid."""
    if subscription.balance_tiyin >= 0:
        return None

    return subscription.paid_until + timedelta(days=settings.SUBSCRIPTION_GRACE_DAYS)


def retention_ends(subscription: Subscription):
    if subscription.suspended_at is None:
        return None

    return subscription.suspended_at + timedelta(days=settings.SUBSCRIPTION_RETENTION_DAYS)


# -- The wanted state -------------------------------------------------------- #


def suspend(pk: int, by: str, reason: str = '') -> Subscription:
    with transaction.atomic():
        subscription = Subscription.objects.select_for_update().select_related('applicant', 'origin').get(pk=pk)
        if subscription.is_suspended:
            raise SubscriptionError('already_suspended', 'This account is suspended already.')

        subscription.suspended_at = timezone.now()
        subscription.suspended_by = by
        subscription.suspend_reason = (reason or '').strip()[:500]
        subscription.retention_notified = False
        subscription.save(update_fields=['suspended_at', 'suspended_by', 'suspend_reason', 'retention_notified'])
        transaction.on_commit(lambda: _after(subscription, notify.account_suspended))

    logger.warning('"%s" suspended by %s (balance %s)', subscription.account_name, by, subscription.balance_tiyin)

    return subscription


def resume(pk: int, by: str) -> Subscription:
    with transaction.atomic():
        subscription = Subscription.objects.select_for_update().select_related('applicant', 'origin').get(pk=pk)
        if not subscription.is_suspended:
            raise SubscriptionError('not_suspended', 'This account is not suspended.')

        subscription.suspended_at = None
        subscription.suspended_by = ''
        subscription.suspend_reason = ''
        subscription.retention_notified = False
        subscription.save(update_fields=['suspended_at', 'suspended_by', 'suspend_reason', 'retention_notified'])
        transaction.on_commit(lambda: _after(subscription, notify.account_resumed, by=by))

    logger.warning('"%s" resumed by %s (balance %s)', subscription.account_name, by, subscription.balance_tiyin)

    return subscription


def _after(subscription: Subscription, notice, **kwargs) -> None:
    from .tasks import sync_suspension

    sync_suspension.delay(subscription.pk)
    notice(subscription, **kwargs)


def resume_if_paid(pk: int) -> bool:
    """After money came in: an account suspended for its debt comes back once
    the debt is paid. One an operator suspended stays as the operator left it."""
    subscription = Subscription.objects.filter(pk=pk).first()
    if subscription is None or subscription.suspended_by != Subscription.AUTO or subscription.balance_tiyin < 0:
        return False
    try:
        resume(pk, Subscription.AUTO)
    except SubscriptionError:
        return False

    return True


# -- The cloud --------------------------------------------------------------- #


def in_step(subscription: Subscription) -> bool:
    """The cloud does what the subscription wants: blocked while suspended;
    open, with every machine we stopped started again, while not."""
    if subscription.is_suspended:
        return subscription.cloud_blocked

    return not subscription.cloud_blocked and not subscription.stopped_vms


def sync(pk: int) -> str:
    """Bring the cloud to what the subscription wants. Run by the worker, one
    at a time per account; repeated until nothing is left to do."""
    if not cache.add(f'suspension-sync:{pk}', 1, _LOCK_SECONDS):
        return 'busy'
    try:
        for _ in range(3):
            subscription = Subscription.objects.filter(pk=pk).first()
            if subscription is None:
                return 'gone'
            if in_step(subscription):
                return 'in_sync'
            if subscription.is_suspended:
                _block(subscription)
            else:
                _unblock(subscription)

        return 'changed'
    finally:
        cache.delete(f'suspension-sync:{pk}')


def _save(pk: int, **fields) -> None:
    # Only these columns: the balance may be moving at the same time.
    Subscription.objects.filter(pk=pk).update(**fields)


def _block(subscription: Subscription) -> None:
    from apps.accounts.system_resources import is_system_vm
    from apps.integrations.zadara import provisioning
    from apps.integrations.zadara.exceptions import ZadaraError

    domain = subscription.zadara_domain_id
    stopped = list(subscription.stopped_vms or [])
    errors = []
    try:
        token = provisioning.provisioner_token()
        # First the sign-in: a machine stopped while its owner can still sign
        # in is a machine started again.
        provisioning.set_domain_enabled(token, domain, False)
        for vm in provisioning.list_domain_vms(token, domain):
            if is_system_vm(vm) or vm['status'].lower() not in _RUNNING:
                continue
            try:
                provisioning.vm_power(token, vm['id'], False)
            except ZadaraError as err:
                errors.append(f'{vm["name"] or vm["id"]}: {err}')
                continue
            if vm['id'] not in stopped:
                stopped.append(vm['id'])
    except ZadaraError as err:
        errors.append(str(err))

    _save(subscription.pk, stopped_vms=stopped, cloud_blocked=not errors, cloud_error='; '.join(errors)[:500])
    if errors:
        logger.error('"%s": not fully blocked: %s', subscription.account_name, errors)
    else:
        logger.warning('"%s": blocked in the cloud, %d machine(s) stopped', subscription.account_name, len(stopped))


def _unblock(subscription: Subscription) -> None:
    from apps.integrations.zadara import provisioning
    from apps.integrations.zadara.exceptions import ZadaraError

    domain = subscription.zadara_domain_id
    left = list(subscription.stopped_vms or [])
    errors = []
    try:
        token = provisioning.provisioner_token()
        provisioning.set_domain_enabled(token, domain, True)
        for vm_id in list(left):
            try:
                provisioning.vm_power(token, vm_id, True)
            except ZadaraError as err:
                if err.code != 'not_found':  # deleted meanwhile: nothing to start
                    errors.append(f'{vm_id}: {err}')
                    continue
            left.remove(vm_id)
    except ZadaraError as err:
        errors.append(str(err))

    _save(subscription.pk, stopped_vms=left, cloud_blocked=bool(errors), cloud_error='; '.join(errors)[:500])
    if errors:
        logger.error('"%s": not fully unblocked: %s', subscription.account_name, errors)
    else:
        logger.warning('"%s": unblocked in the cloud', subscription.account_name)


# -- The hourly pass --------------------------------------------------------- #


def due_for_suspension(now=None):
    now = now or timezone.now()

    return Subscription.objects.filter(
        suspended_at__isnull=True,
        balance_tiyin__lt=0,
        applicant__kind=Applicant.INDIVIDUAL,
        paid_until__lte=now - timedelta(days=settings.SUBSCRIPTION_GRACE_DAYS),
    )


def enforce(now=None) -> dict:
    now = now or timezone.now()
    out = {'suspended': 0, 'resumed': 0, 'synced': 0, 'retentionOver': 0}

    if settings.SUBSCRIPTION_AUTO_SUSPEND:
        for pk in due_for_suspension(now).values_list('pk', flat=True):
            try:
                suspend(pk, Subscription.AUTO, f'Долг не погашен {settings.SUBSCRIPTION_GRACE_DAYS} дн.')
                out['suspended'] += 1
            except SubscriptionError:
                pass

    paid = Subscription.objects.filter(suspended_by=Subscription.AUTO, balance_tiyin__gte=0)
    for pk in paid.values_list('pk', flat=True):
        out['resumed'] += resume_if_paid(pk)

    out_of_step = Subscription.objects.filter(
        Q(suspended_at__isnull=False, cloud_blocked=False)
        | Q(suspended_at__isnull=True, cloud_blocked=True)
        | (Q(suspended_at__isnull=True) & ~Q(stopped_vms=[]))
    )
    for pk in out_of_step.values_list('pk', flat=True):
        if sync(pk) != 'busy':
            out['synced'] += 1

    over = Subscription.objects.select_related('applicant', 'origin').filter(
        suspended_at__lte=now - timedelta(days=settings.SUBSCRIPTION_RETENTION_DAYS), retention_notified=False
    )
    for subscription in over:
        _save(subscription.pk, retention_notified=True)
        notify.retention_over(subscription)
        out['retentionOver'] += 1

    return out
