"""
Machines the cloud runs inside a client's project for its own purposes.

Every VPC gets a DNS machine the cloud creates and manages itself (seen on the
live cluster, 2026-12-07):

    instanceType  "msit.VPC_DNS"
    tags          ["system:managed_by_VPC", "system:os_family_linux"]
    metadata      {"managing_service": "VPC", "permissions": "internal"}

The client did not ask for it and cannot use it, so it is neither billed nor
counted against what they paid for: the collector leaves it out, and the
account's quota is raised by exactly what these machines hold. Nor is it shown:
the cabinet leaves these machines and their disks out of every list and total,
and refuses to act on one by id — stopping it would take the VPC's DNS down.

The cloud marks them itself — a `system:managed_by_*` tag — so that mark is the
test, with the instance type as a second witness. No name patterns.
"""

SYSTEM_TAG_PREFIX = 'system:managed_by_'
SYSTEM_INSTANCE_TYPE_PREFIX = 'msit.'


def is_system_vm(vm: dict) -> bool:
    """`vm` as `resources.normalize_vm` returns it."""
    tags = vm.get('tags') or []
    if any(str(tag).startswith(SYSTEM_TAG_PREFIX) for tag in tags):
        return True

    return str(vm.get('instanceType') or '').startswith(SYSTEM_INSTANCE_TYPE_PREFIX)


def system_vm_ids(vms) -> set[str]:
    return {vm['id'] for vm in vms if vm.get('id') and is_system_vm(vm)}


def is_system_volume(volume: dict, system_ids: set[str]) -> bool:
    """A disk counts as the machine's it is attached to (the DNS machine's boot disk)."""
    return bool(volume.get('attachedToId')) and volume['attachedToId'] in system_ids


def without_system_vms(vms) -> list[dict]:
    return [vm for vm in vms if not is_system_vm(vm)]


def without_system_volumes(volumes, vms) -> list[dict]:
    """`vms` is the full machine list the volumes are judged against."""
    ids = system_vm_ids(vms)

    return [volume for volume in volumes if not is_system_volume(volume, ids)]


def quota_held(vms, volumes, project_ids) -> dict[str, int]:
    """What the cloud's machines in these projects hold, by quota name: `cores`,
    `ram_mb`, `instances`, and per volume type `volumes_<type>` (count) and
    `volume_megabytes_<type>` (MB) — the units the cloud's quota rows use."""
    project_ids = set(project_ids)
    system = [vm for vm in vms if vm.get('projectId') in project_ids and is_system_vm(vm)]
    held: dict[str, int] = {}

    def add(name: str, amount: int) -> None:
        held[name] = held.get(name, 0) + amount

    for vm in system:
        add('cores', int(vm.get('vcpus') or 0))
        add('ram_mb', int(vm.get('ramMB') or 0))
        add('instances', 1)

    ids = {vm['id'] for vm in system if vm.get('id')}
    for volume in volumes:
        type_id = volume.get('volumeTypeId')
        if type_id and is_system_volume(volume, ids):
            add(f'volumes_{type_id}', 1)
            add(f'volume_megabytes_{type_id}', int(volume.get('sizeGiB') or 0) * 1024)

    return held


def without_system_quota(rows, held: dict[str, int], *, limits: bool = True) -> list[dict]:
    """Quota rows (as `resources.normalize_quota` gives them) with the cloud's
    machines taken out of the allocation — and, with `limits`, out of the
    ceiling too, where that ceiling was raised for them (self-service accounts:
    see `orders.quotas`). What is left is what the client paid for and uses."""
    result = []
    for row in rows:
        amount = held.get(row.get('name') or '', 0)
        if not amount:
            result.append(row)
            continue

        row = dict(row)
        row['allocated'] = max((row.get('allocated') or 0) - amount, 0)
        if limits and not row.get('unlimited') and row.get('limit') is not None:
            row['limit'] = max(row['limit'] - amount, 0)
        limit = row.get('limit')
        row['usedPercent'] = (
            round(row['allocated'] / limit * 100, 1) if not row.get('unlimited') and limit else None
        )
        result.append(row)

    return result
