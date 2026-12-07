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
