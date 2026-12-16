"""
Creating an approved client's account in the cloud.

The same steps an MSP admin takes in the console by hand, in the same order:

    domain   the account, named as the client chose
    project  one project, named like the account
    vpc      the project becomes a VPC project (the cloud then creates the
             default VPC and its DNS machine on its own)
    user     the client's user, `<account>-admin`, with a random password
             nobody ever sees and must_change_password set
    access   the onboarding policies, tenant_admin and _member_ (as by hand)
    quotas   paid package + the cloud's own machines (see `quotas`)

then, once active, a password-reset link goes to the client: they set their own
password through our reset page, so no password ever travels by e-mail.

Every step is resumable. What it creates is saved on the order before the next
step starts; a retry skips what is saved and looks up by name what might have
been created just before a crash. An account that already exists under the
client's name is adopted only if it carries this order's marker — it could be
someone else's.
"""

import logging
import secrets
import string

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.integrations.zadara import identity
from apps.integrations.zadara import password as zadara_password
from apps.integrations.zadara import provisioning as cloud
from apps.integrations.zadara import resources, service
from apps.billing.models import Resource
from apps.integrations.zadara.exceptions import ZadaraError

from . import notify, quotas, subscriptions
from .models import Order

logger = logging.getLogger('provisioning')

STARTABLE = (Order.APPROVED, Order.PROVISION_FAILED)


class ProvisioningError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def marker(order: Order) -> str:
    """Written as the account's and project's description: how a retry tells
    an account it created from one that merely has the same name."""
    return f'opencloud-order:{order.pk}'


def username_for(order: Order) -> str:
    return f'{order.account_name}-admin'


def _password() -> str:
    """Never shown, never stored, never sent: it only has to satisfy the cloud's
    password policy until the client replaces it through the reset link."""
    alphabet = string.ascii_letters + string.digits + '!@#$%^&*-_=+'
    while True:
        candidate = ''.join(secrets.choice(alphabet) for _ in range(32))
        if (
            any(c.islower() for c in candidate)
            and any(c.isupper() for c in candidate)
            and any(c.isdigit() for c in candidate)
            and any(not c.isalnum() for c in candidate)
        ):
            return candidate


def _save(order: Order, **fields) -> None:
    for name, value in fields.items():
        setattr(order, name, value)
    order.save(update_fields=list(fields))


def _check_config() -> None:
    if not settings.ZADARA_ONBOARDING_EDGENET_IP_POOL_ID:
        raise ProvisioningError('config', 'ZADARA_ONBOARDING_EDGENET_IP_POOL_ID is not set.')
    if not settings.ZADARA_ONBOARDING_ROLES:
        raise ProvisioningError('config', 'ZADARA_ONBOARDING_ROLES is not set.')


# -- Steps ------------------------------------------------------------------- #


def _domain(order: Order, token: str) -> None:
    if order.zadara_domain_id:
        return

    existing = cloud.find_domain(token, order.account_name)
    if existing:
        if (existing.get('description') or '') != marker(order):
            raise ProvisioningError(
                'account_name_taken', f'A cloud account named "{order.account_name}" already exists.'
            )
        domain_id = existing.get('id')
    else:
        domain_id = cloud.create_domain(token, order.account_name, marker(order)).get('id')

    if not domain_id:
        raise ProvisioningError('unexpected', 'The cloud returned no account id.')
    _save(order, zadara_domain_id=str(domain_id))


def _project(order: Order, token: str) -> None:
    if order.zadara_project_id:
        return

    existing = cloud.find_project(token, order.zadara_domain_id, order.account_name)
    project = existing or cloud.create_project(token, order.zadara_domain_id, order.account_name, marker(order))
    if not project.get('id'):
        raise ProvisioningError('unexpected', 'The cloud returned no project id.')
    _save(order, zadara_project_id=str(project['id']))


def _vpc(order: Order, token: str) -> None:
    if not cloud.is_vpc_project(token, order.zadara_project_id):
        cloud.enable_vpc(token, order.zadara_project_id, settings.ZADARA_ONBOARDING_EDGENET_IP_POOL_ID)


def _user(order: Order, token: str) -> None:
    if order.zadara_user_id:
        return

    name = username_for(order)
    user = cloud.find_user(token, order.zadara_domain_id, name)
    if user is None:
        identity.create_user(
            token,
            order.zadara_domain_id,
            name,
            order.email,
            _password(),
            must_change_password=True,
            project_id='',
        )
        # Read back rather than trust the create answer's shape.
        user = cloud.find_user(token, order.zadara_domain_id, name)
    if not user or not user.get('id'):
        raise ProvisioningError('unexpected', f'User "{name}" was not found after creating it.')

    _save(order, zadara_user_id=str(user['id']), zadara_username=name)


def _access(order: Order, token: str) -> None:
    # PUTs: setting the same thing twice is harmless, so no "already done" check.
    if settings.ZADARA_ONBOARDING_STRATO_POLICY_IDS:
        cloud.set_strato_policies(
            token, order.zadara_user_id, order.zadara_project_id, settings.ZADARA_ONBOARDING_STRATO_POLICY_IDS
        )
    if settings.ZADARA_ONBOARDING_AWS_POLICY_IDS:
        cloud.set_aws_policies(
            token, order.zadara_user_id, order.zadara_project_id, settings.ZADARA_ONBOARDING_AWS_POLICY_IDS
        )
    for role in settings.ZADARA_ONBOARDING_ROLES:
        identity.grant_project_role(token, order.zadara_project_id, order.zadara_user_id, role)


def overhead_for(token: str, project_ids) -> quotas.Overhead | None:
    """What the cloud's own machines hold in these projects, measured."""
    vms = resources.list_vms(token)
    volumes = resources.list_volumes(token)

    return quotas.measured_overhead(vms, volumes, project_ids)


def apply_quotas(order: Order, token: str, overhead: quotas.Overhead) -> dict:
    available = cloud.domain_quota_names(token, order.zadara_domain_id)
    limits = quotas.limits(quotas.paid(order), overhead, available)
    if limits != order.quota_limits:
        cloud.set_domain_quotas(token, order.zadara_domain_id, limits)
        _save(order, quota_limits=limits)

    return limits


def _quotas(order: Order, token: str) -> None:
    # The DNS machine may still be starting; until it can be measured, room is
    # reserved for one. The periodic sync replaces the estimate with the real thing.
    overhead = overhead_for(token, [order.zadara_project_id]) or quotas.estimated_overhead(vpcs=1)
    apply_quotas(order, token, overhead)


STEPS = (
    ('domain', _domain),
    ('project', _project),
    ('vpc', _vpc),
    ('user', _user),
    ('access', _access),
    ('quotas', _quotas),
)


# -- Running it -------------------------------------------------------------- #


def _claim(order_id: int) -> Order | None:
    """Move the order into `provisioning`, once: two workers given the same
    order must not both create its account."""
    with transaction.atomic():
        order = Order.objects.select_for_update().filter(pk=order_id).first()
        if order is None or order.status not in STARTABLE:
            return None
        _save(order, status=Order.PROVISIONING, provision_error='')

    return order


def provision(order_id: int) -> Order | None:
    order = _claim(order_id)
    if order is None:
        logger.info('order %s: not in a state to provision; skipped', order_id)
        return None

    try:
        _save(order, provision_step='config')
        _check_config()
        token = cloud.provisioner_token()
        for name, step in STEPS:
            _save(order, provision_step=name)
            step(order, token)
    except (ProvisioningError, quotas.QuotaError, ZadaraError) as err:
        message = f'{order.provision_step}: {err.code}: {getattr(err, "message", str(err))}'
        _save(order, status=Order.PROVISION_FAILED, provision_error=message[:2000])
        logger.error('order %s: provisioning failed at %s', order.pk, message)
        notify.provisioning_failed(order)
        return order

    _save(order, status=Order.ACTIVE, provision_step='done', provisioned_at=timezone.now())
    logger.info('order %s: account "%s" is active', order.pk, order.account_name)
    subscription = subscriptions.create_for(order)
    if subscription is not None and subscriptions.signup_payment_gone(order):
        # Paylov gave the money back while the account was being created.
        subscriptions.reverse_signup(order)

    invited = _invite(order)
    notify.account_ready(order, invited=invited)

    return order


def _invite(order: Order) -> bool:
    """Ask the cloud to e-mail a reset link through our page. Not fatal: the
    account exists either way, and "Forgot password" does the same."""
    try:
        zadara_password.request_reset(
            order.account_name, order.zadara_username, order.email, settings.PASSWORD_RESET_URL_TEMPLATE
        )
    except ZadaraError as err:
        logger.warning('order %s: reset link not sent (%s)', order.pk, err.code)
        return False

    return True


def sync_quotas() -> dict:
    """Keep every self-service account's quotas at paid + the cloud's own
    machines, as VPCs (and their DNS machines) come and go."""
    orders = list(Order.objects.filter(status=Order.ACTIVE).exclude(zadara_domain_id=''))
    if not orders:
        return {'accounts': 0}

    token = cloud.provisioner_token()
    vms = resources.list_vms(token)
    volumes = resources.list_volumes(token)
    elastic_ips = _list_elastic_ips()

    changed = failed = over = 0
    for order in orders:
        try:
            project_ids = list(service.list_domain_projects(order.zadara_domain_id))
            if _sync_one(order, token, vms, volumes, project_ids):
                changed += 1
            if elastic_ips is not None and watch_elastic_ips(order, elastic_ips, project_ids):
                over += 1
        except (quotas.QuotaError, ZadaraError) as err:
            failed += 1
            logger.error('quota sync for order %s (%s): %s', order.pk, order.account_name, err.code)

    return {'accounts': len(orders), 'changed': changed, 'failed': failed, 'elastic_ips_over': over}


def _sync_one(order: Order, token: str, vms, volumes, project_ids) -> bool:
    overhead = quotas.measured_overhead(vms, volumes, project_ids) or quotas.Overhead()
    before = dict(order.quota_limits)

    return apply_quotas(order, token, overhead) != before


def sync_account(order_id: int) -> dict | None:
    """One account's quotas, now — after its limits changed (raised or
    lowered by the client) rather than at the next sweep."""
    order = Order.objects.filter(pk=order_id, status=Order.ACTIVE).exclude(zadara_domain_id='').first()
    if order is None:
        return None

    token = cloud.provisioner_token()
    project_ids = list(service.list_domain_projects(order.zadara_domain_id))
    _sync_one(order, token, resources.list_vms(token), resources.list_volumes(token), project_ids)
    order.refresh_from_db(fields=['quota_limits'])
    logger.info('order %s: quotas of "%s" set to %s', order.pk, order.account_name, order.quota_limits)

    return order.quota_limits


def _list_elastic_ips() -> list[dict] | None:
    """Every Elastic IP in the cluster, through the service token (it sees all
    accounts, as the billing collector does), or None when the list failed: a
    missing count must not read as "holds none"."""
    try:
        return resources.list_elastic_ips(service.get_service_token())
    except ZadaraError as err:
        logger.warning('quota sync: Elastic IPs unavailable (%s); not watched this run', err.code)
        return None


def watch_elastic_ips(order: Order, elastic_ips: list[dict], project_ids) -> bool:
    """Count the account's Elastic IPs and say whether it holds more than it
    paid for. This cloud has no quota to cap them, so an operator is told
    instead: by e-mail once per rise above the paid number, not every run."""
    project_ids = set(project_ids)
    used = sum(1 for eip in elastic_ips if eip.get('projectId') in project_ids)
    paid = quotas.paid(order).get(Resource.ELASTIC_IP.value, 0)
    previous = order.elastic_ips_used

    if used != previous:
        _save(order, elastic_ips_used=used)
    if used <= paid:
        return False

    logger.warning('order %s (%s): %s Elastic IPs held, %s paid for', order.pk, order.account_name, used, paid)
    if used > previous:
        notify.elastic_ips_over(order, used=used, paid=paid)

    return True
