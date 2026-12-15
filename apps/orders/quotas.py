"""
From a paid package to the account's quotas in the cloud.

    quota = what the client paid for + what the cloud's own machines hold

The second term is the DNS machine the cloud puts in every VPC (see
`accounts.system_resources`). It lives inside the client's account and counts
against its quotas, so without it a client who paid for 4 vCPU could run 3.
It is added exactly — measured from the machines that exist — so the client
gains nothing they did not pay for, however many VPCs they create.

Storage is granted per volume type: the paid SSD capacity on the one SSD type
configured for onboarding, the paid HDD capacity on the HDD one, and every
other type gets only what the cloud's machines already hold on it — so no
capacity is free on a type nobody paid for.

Every key the package is priced on must be capped, or it is free: a quota this
module cannot set stops provisioning with an error rather than leaving it open.
The one exception is Elastic IPs: this cloud has no quota for them, so with
ZADARA_QUOTA_KEY_ELASTIC_IP empty they are left uncapped and the quota sync
watches them instead (`provisioning.watch_elastic_ips`).
"""

from dataclasses import dataclass, field

from django.conf import settings

from apps.accounts import system_resources
from apps.billing.models import Resource

MB_PER_GB = 1024
VOLUME_CAPACITY_PREFIX = 'volume_megabytes_'


class QuotaError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class Overhead:
    """What the cloud's own machines hold in an account."""

    vcpus: int = 0
    ram_mb: int = 0
    instances: int = 0
    disk_mb_by_type: dict[str, int] = field(default_factory=dict)


def package(order) -> dict[str, int]:
    """resource → quantity, from the quote stored on the order."""
    lines = (order.items or {}).get('lines') if isinstance(order.items, dict) else None

    return {line['resource']: int(line['quantity']) for line in (lines or []) if line.get('resource')}


def paid(order) -> dict[str, int]:
    """What the account created by this sign-up order pays for now: its
    subscription's limits once it has one (they change with upgrades and
    downgrades), the order's own package before that."""
    from .models import Subscription

    subscription = Subscription.objects.filter(origin_id=order.pk).only('limits').first()
    if subscription is not None and subscription.limits:
        return {key: int(value) for key, value in subscription.limits.items()}

    return package(order)


def estimated_overhead(vpcs: int = 1) -> Overhead:
    """Before the cloud's machines can be measured — right after the account is
    created, the DNS machine may still be starting."""
    disk_type = settings.ZADARA_ONBOARDING_SSD_VOLUME_TYPE_ID or settings.ZADARA_ONBOARDING_HDD_VOLUME_TYPE_ID

    return Overhead(
        vcpus=settings.ZADARA_SYSTEM_VM_VCPUS * vpcs,
        ram_mb=settings.ZADARA_SYSTEM_VM_RAM_MB * vpcs,
        instances=vpcs,
        disk_mb_by_type={disk_type: settings.ZADARA_SYSTEM_VM_DISK_GB * MB_PER_GB * vpcs} if disk_type else {},
    )


def measured_overhead(vms, volumes, project_ids) -> Overhead | None:
    """The cloud's machines in these projects, or None when there are none yet."""
    project_ids = set(project_ids)
    system = [vm for vm in vms if vm.get('projectId') in project_ids and system_resources.is_system_vm(vm)]
    if not system:
        return None

    ids = {vm['id'] for vm in system}
    overhead = Overhead(
        vcpus=sum(int(vm.get('vcpus') or 0) for vm in system),
        ram_mb=sum(int(vm.get('ramMB') or 0) for vm in system),
        instances=len(system),
    )
    for volume in volumes:
        if system_resources.is_system_volume(volume, ids) and volume.get('volumeTypeId'):
            type_id = volume['volumeTypeId']
            overhead.disk_mb_by_type[type_id] = (
                overhead.disk_mb_by_type.get(type_id, 0) + int(volume.get('sizeGiB') or 0) * MB_PER_GB
            )

    return overhead


def _require(available: set[str], key: str, why: str) -> None:
    if key not in available:
        raise QuotaError('quota_key_missing', f'The account has no quota "{key}" ({why}); check the settings.')


def limits(paid: dict[str, int], overhead: Overhead, available: set[str]) -> dict[str, int]:
    """The account quotas for a paid package (`paid`). `available` is the quota
    names the account actually has — a key that is not there cannot be set."""
    vcpus = paid.get(Resource.VCPU.value, 0)
    ram_gb = paid.get(Resource.RAM_GB.value, 0)
    ssd_gb = paid.get(Resource.SSD_GB.value, 0)
    hdd_gb = paid.get(Resource.HDD_GB.value, 0)
    eips = paid.get(Resource.ELASTIC_IP.value, 0)

    if not vcpus or not ram_gb:
        raise QuotaError('no_package', 'The order carries no package to set quotas from.')

    for key in ('cores', 'ram_mb', 'instances'):
        _require(available, key, 'compute')

    result = {
        'cores': vcpus + overhead.vcpus,
        'ram_mb': ram_gb * MB_PER_GB + overhead.ram_mb,
        # Every machine takes at least one vCPU, so the vCPU count bounds the
        # number of machines; this cap never binds before `cores` does.
        'instances': vcpus + overhead.instances,
    }

    ssd_type = settings.ZADARA_ONBOARDING_SSD_VOLUME_TYPE_ID
    hdd_type = settings.ZADARA_ONBOARDING_HDD_VOLUME_TYPE_ID
    if ssd_gb and not ssd_type:
        raise QuotaError('ssd_type_unset', 'SSD was paid for but ZADARA_ONBOARDING_SSD_VOLUME_TYPE_ID is not set.')
    if hdd_gb and not hdd_type:
        raise QuotaError('hdd_type_unset', 'HDD was paid for but ZADARA_ONBOARDING_HDD_VOLUME_TYPE_ID is not set.')
    for type_id, gb in ((ssd_type, ssd_gb), (hdd_type, hdd_gb)):
        if gb:
            _require(available, f'{VOLUME_CAPACITY_PREFIX}{type_id}', 'paid storage')

    for key in sorted(available):
        if not key.startswith(VOLUME_CAPACITY_PREFIX):
            continue
        type_id = key[len(VOLUME_CAPACITY_PREFIX):]
        paid_mb = ssd_gb * MB_PER_GB if type_id == ssd_type else hdd_gb * MB_PER_GB if type_id == hdd_type else 0
        result[key] = paid_mb + overhead.disk_mb_by_type.get(type_id, 0)

    # Capped even when none were bought, where the cloud has such a quota: an
    # uncapped Elastic IP is a free one. Where it has none, the key is left
    # empty and the quota sync reports an account holding more than it paid for.
    eip_key = settings.ZADARA_QUOTA_KEY_ELASTIC_IP
    if eip_key:
        _require(available, eip_key, 'Elastic IP')
        result[eip_key] = eips

    return result
