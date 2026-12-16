"""Background work for orders. Scheduled by Celery beat (see settings)."""

import logging

from celery import shared_task

from apps.integrations.paylov import client as paylov
from apps.integrations.paylov.exceptions import PaylovError

from . import provisioning, services, subscriptions

logger = logging.getLogger('payments')

# Per run. A backlog larger than this drains over the next runs.
BATCH = 100


@shared_task(name='orders.verify_payments')
def verify_payments() -> dict:
    expired = services.expire_orders()

    if not paylov.is_configured():
        logger.info('paylov API is not configured; payments stay unverified')
        return {'expired': expired, 'skipped': True}

    verified = failed = 0
    for payment in services.payments_to_verify()[:BATCH]:
        try:
            if services.verify_payment(payment).verified_at:
                verified += 1
        except PaylovError as err:
            failed += 1
            logger.warning('paylov verify: transaction %s: %s', payment.transaction_id, err.code)

    # Renewals whose confirmation did not go through right after the callback.
    renewed = sum(1 for order_id in list(subscriptions.renewals_to_settle()[:BATCH]) if subscriptions.settle(order_id))

    return {'expired': expired, 'verified': verified, 'failed': failed, 'renewed': renewed}


@shared_task(name='orders.settle_renewal')
def settle_renewal(order_id: int) -> str | None:
    order = subscriptions.settle(order_id)

    return order.status if order else None


@shared_task(name='orders.subscription_reminders')
def subscription_reminders() -> dict:
    return subscriptions.send_reminders()


@shared_task(name='orders.subscription_charges')
def subscription_charges() -> dict:
    """Each account's balance charged for its days so far. Hourly: the first
    run after midnight in Tashkent charges the new day."""
    return subscriptions.charge_due()


@shared_task(name='orders.subscription_enforcement')
def subscription_enforcement() -> dict:
    """Suspend who is due, resume who paid, retry what the cloud refused."""
    from . import suspension

    return suspension.enforce()


@shared_task(name='orders.sync_suspension')
def sync_suspension(subscription_id: int) -> str:
    """Block or unblock one account in the cloud, as its subscription wants.
    A failure is recorded on it and retried by the hourly pass."""
    from . import suspension

    return suspension.sync(subscription_id)


@shared_task(name='orders.sync_account_quotas', autoretry_for=(Exception,), retry_backoff=60, max_retries=5)
def sync_account_quotas(order_id: int) -> dict | None:
    """One account's quotas after its limits changed. Retried: limits that are
    paid for must reach the cloud; the 15-minute sweep is the backstop."""
    return provisioning.sync_account(order_id)


@shared_task(name='orders.provision')
def provision_order(order_id: int) -> str | None:
    """Create an approved order's account in the cloud. Safe to run twice:
    the order is claimed under a lock, and every step resumes."""
    order = provisioning.provision(order_id)

    return order.status if order else None


@shared_task(name='orders.sync_quotas')
def sync_quotas() -> dict:
    from apps.integrations.zadara import provisioning as cloud

    if not cloud.is_configured():
        logger.info('provisioning account is not configured; quotas not synced')
        return {'skipped': True}

    return provisioning.sync_quotas()
