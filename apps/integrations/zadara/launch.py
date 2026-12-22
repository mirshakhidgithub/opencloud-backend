"""
What a new machine is made of, and the calls that make one.

Routes and bodies are the console's own (its VM-create wizard, key-pair and
Elastic IP dialogs, read from its bundle on 2026-12-21):

  GET  /api/v2/compute/instance-types                 sizes (cluster-wide)
  GET  /api/v2/machine-images                         images the token may use
  GET  /api/v2/compute/key-pairs                      the project's SSH keys
  POST /api/v2/compute/key-pairs                      {name, public_key}
  POST /api/v2/compute/vms                            see `create_vm`
  DELETE /api/v2/compute/vms/{id}
  PATCH  /api/v2/compute/vms/{id}                     {disable_delete} (delete protection)
  POST /api/v2/compute/vms/{id}/actions/get-password-data
                                                      Windows: the administrator password,
                                                      RSA-encrypted (PKCS#1 v1.5) with the key pair
  POST /api/v2/vpcs/elastic-ips                       {project_id} → {id, public_ip}
  POST /api/v2/vpcs/elastic-ips/association/{id}      {network_interface_id}
  DELETE /api/v2/vpcs/elastic-ips/association/{id}   detach
  DELETE /api/v2/vpcs/elastic-ips/{id}
  POST /api/v2/vpcs/security-groups                   {name, description, vpc_id}
  POST /api/v2/vpcs/security-groups/{id}/actions/set_rules
                                                      {permissions: {ip_permissions_ingress,
                                                                     ip_permissions_egress}}
  DELETE /api/v2/vpcs/security-groups/{id}

All of them run with the signed-in user's own token: the cloud checks their
rights and the account's quotas itself, so nothing here can create more than
the account may hold.
"""

import base64
import logging

from django.core.cache import cache

from .exceptions import ZadaraError
from .http import request
from .resources import ELASTIC_IPS_PATH, SECURITY_GROUPS_PATH, _cached_get, _items, invalidate, normalize_vm

logger = logging.getLogger('zadara')

INSTANCE_TYPES_PATH = '/api/v2/compute/instance-types'
IMAGES_PATH = '/api/v2/machine-images'
KEY_PAIRS_PATH = '/api/v2/compute/key-pairs'
CREATE_VM_PATH = '/api/v2/compute/vms'

_INSTANCE_TYPES_CACHE_KEY = 'zadara:instance_types'
# The list is cluster-wide and changes only when an operator adds a size.
INSTANCE_TYPES_CACHE_TTL = 60 * 60

# Images the cloud runs for itself (VPC DNS, NAT, load balancers, databases):
# they are visible to every account but are not something to boot a server from.
_SYSTEM_IMAGE_SUFFIX = '.qcow2_v1'


def _error_message(resp) -> str:
    """The cloud's own explanation, which is worth more than a status code."""
    try:
        body = resp.json()
    except ValueError:
        return ''
    if not isinstance(body, dict):
        return ''
    for key in ('message', 'error', 'detail', 'description'):
        value = body.get(key)
        if isinstance(value, dict):
            value = value.get('message')
        if isinstance(value, str) and value.strip():
            return value.strip()[:300]
    return ''


def _write(method: str, path: str, token: str, json: dict | None = None, *, what: str):
    resp = request(method, path, token=token, json=json)
    if resp.ok:
        try:
            return resp.json()
        except ValueError:
            return None

    message = _error_message(resp)
    logger.info('%s refused: %s %s', what, resp.status_code, message[:200])
    if resp.status_code == 401:
        raise ZadaraError('session_expired', 'Your session with the cloud has expired, please sign in again.', 401)
    if resp.status_code == 403:
        raise ZadaraError('forbidden', message or f'You are not allowed to {what}.', 403)
    if resp.status_code == 404:
        raise ZadaraError('not_found', message or 'Not found.', 404)
    if resp.status_code == 409:
        raise ZadaraError('conflict', message or 'Conflict.', 409)
    if resp.status_code in (400, 413, 422):
        # Quotas are refused as a 4xx with the reason in the body.
        raise ZadaraError('invalid_request', message or f'The cloud refused to {what}.', 400)
    raise ZadaraError('upstream_error', message or f'Zadara returned status {resp.status_code}', resp.status_code)


# ---------------------------------------------------------------------------
# Catalogues
# ---------------------------------------------------------------------------


def list_instance_types(token: str) -> list[dict]:
    cached = cache.get(_INSTANCE_TYPES_CACHE_KEY)
    if cached is not None:
        return cached

    data = _cached_get(INSTANCE_TYPES_PATH, token)
    types = [
        {
            'name': str(t.get('name') or ''),
            'vcpus': int(t.get('vcpus') or 0),
            'ramMB': int(t.get('memory_mb') or 0),
            'public': bool(t.get('is_public', True)),
            'tags': [str(tag) for tag in t.get('tags') or []],
        }
        for t in _items(data, 'instance_types')
        if isinstance(t, dict) and t.get('name')
    ]
    if types:
        cache.set(_INSTANCE_TYPES_CACHE_KEY, types, INSTANCE_TYPES_CACHE_TTL)

    return types


def _boot_disk_gib(raw: dict) -> int:
    for mapping in raw.get('block_device_mapping') or []:
        if isinstance(mapping, dict) and mapping.get('boot_index') == 0:
            return int(mapping.get('volume_size_gib') or 0)
    return int(raw.get('total_size_gb') or 0)


def _is_installer(raw: dict) -> bool:
    """An ISO boots an installer, not a ready system: no use without a console."""
    if str(raw.get('name') or '').lower().endswith('.iso'):
        return True
    return any(
        isinstance(m, dict) and m.get('disk_type') == 'cdrom' for m in raw.get('block_device_mapping') or []
    )


def image_os(name: str, guest_os: str = '') -> str:
    text = f'{name} {guest_os}'.lower()
    return 'windows' if 'windows' in text or 'win' in text.split() else 'linux'


def normalize_image(raw: dict) -> dict:
    name = str(raw.get('name') or '')
    return {
        'id': str(raw.get('id') or ''),
        'name': name.removeprefix('Public - '),
        'rawName': name,
        'scope': raw.get('scope') or '',
        'state': raw.get('state') or '',
        'os': image_os(name, str(raw.get('guest_os') or '')),
        'minDiskGiB': _boot_disk_gib(raw),
        'installer': _is_installer(raw),
        'system': name.endswith(_SYSTEM_IMAGE_SUFFIX) or bool((raw.get('managing_resource') or {}).get('resource_type')),
        'projectId': str(raw['project_id']) if raw.get('project_id') else None,
    }


def list_images(token: str) -> list[dict]:
    data = _cached_get(IMAGES_PATH, token)
    return [normalize_image(i) for i in _items(data, 'machine_images') if isinstance(i, dict)]


def _is_rsa(raw: dict) -> bool | None:
    """Whether a key can carry a Windows password (only RSA encrypts); None
    when the cloud does not say what kind of key it is."""
    public_key = raw.get('public_key')
    if not isinstance(public_key, str) or not public_key.strip():
        return None
    return public_key.strip().startswith('ssh-rsa ')


def list_key_pairs(token: str) -> list[dict]:
    data = _cached_get(KEY_PAIRS_PATH, token)
    return [
        {
            'name': str(k.get('name') or ''),
            'fingerprint': k.get('fingerprint') or '',
            'rsa': _is_rsa(k),
            'publicKey': k.get('public_key') if isinstance(k.get('public_key'), str) else None,
        }
        for k in _items(data, 'key_pairs')
        if isinstance(k, dict) and k.get('name')
    ]


def import_key_pair(token: str, name: str, public_key: str) -> dict:
    data = _write('POST', KEY_PAIRS_PATH, token, {'name': name, 'public_key': public_key}, what='add this key')
    invalidate(token)
    data = data if isinstance(data, dict) else {}
    return {
        'name': str(data.get('name') or name),
        'id': str(data.get('id') or ''),
        'fingerprint': data.get('fingerprint') or '',
    }


def delete_key_pair(token: str, key_id: str, name: str) -> None:
    """Delete a key pair: by its id when the cloud gave one, else by name."""
    last = None
    for ident in dict.fromkeys(i for i in (key_id, name) if i):
        try:
            _write('DELETE', f'{KEY_PAIRS_PATH}/{ident}', token, what='delete this key')
            invalidate(token)
            return
        except ZadaraError as err:
            last = err
    if last:
        raise last


# ---------------------------------------------------------------------------
# Making a machine
# ---------------------------------------------------------------------------


def create_vm(
    token: str,
    *,
    name: str,
    image_id: str,
    instance_type: str,
    volume_type_id: str,
    disk_gib: int,
    subnet_id: str,
    security_group_ids: list[str],
    key_pair: str | None = None,
    user_data: str | None = None,
    protect: bool = False,
) -> dict:
    """Create and power up one machine. Returns it as `normalize_vm` gives it,
    plus `portId`, the network interface a public address attaches to (it may
    be missing while the cloud is still wiring the machine)."""
    body = {
        'name': name,
        'image-id': image_id,
        'instance-type': instance_type,
        'pool': volume_type_id,
        'disk-size': disk_gib,
        'networks': [{'net_id': subnet_id, 'security_group_ids': security_group_ids}],
        'powerup': True,
        'restart-on-failure': False,
        'disable_delete': bool(protect),
        'metadata': {},
        'tags': [],
        'volumes_to_attach': [],
    }
    if key_pair:
        body['key-pair'] = key_pair
    if user_data:
        # Base64, as the console sends it (its cloud-init field reads the file
        # in READ_MODE_BASE64): plain text is accepted but never reaches
        # cloud-init — a password sent that way did not work (2026-12-21).
        body['user-data'] = encode_user_data(user_data)

    data = _write('POST', CREATE_VM_PATH, token, body, what='create this machine')
    invalidate(token)

    raw = data if isinstance(data, dict) else {}
    vm = normalize_vm(raw)
    vm['portId'] = port_id(raw)

    return vm


def encode_user_data(text: str) -> str:
    return base64.b64encode(text.encode()).decode('ascii')


def port_id(raw: dict) -> str | None:
    """The first network interface of a raw VM document."""
    for network in raw.get('networks') or []:
        if isinstance(network, dict) and network.get('port_id'):
            return str(network['port_id'])
    return None


def get_raw_vm(token: str, vm_id: str) -> dict:
    resp = request('GET', f'{CREATE_VM_PATH}/{vm_id}', token=token)
    if resp.status_code == 404:
        raise ZadaraError('not_found', 'This virtual machine no longer exists', 404)
    if not resp.ok:
        raise ZadaraError('upstream_error', f'Zadara returned status {resp.status_code}', resp.status_code)
    try:
        raw = resp.json()
    except ValueError:
        raw = {}
    return raw if isinstance(raw, dict) else {}


def allocate_elastic_ip(token: str, project_id: str) -> dict:
    data = _write('POST', ELASTIC_IPS_PATH, token, {'project_id': project_id}, what='take a public address')
    invalidate(token)
    data = data if isinstance(data, dict) else {}
    return {'id': str(data.get('id') or ''), 'publicIp': data.get('public_ip')}


def associate_elastic_ip(token: str, eip_id: str, network_interface_id: str) -> None:
    _write(
        'POST',
        f'{ELASTIC_IPS_PATH}/association/{eip_id}',
        token,
        {'network_interface_id': network_interface_id},
        what='attach the public address',
    )
    invalidate(token)


def detach_elastic_ip(token: str, eip_id: str) -> None:
    _write('DELETE', f'{ELASTIC_IPS_PATH}/association/{eip_id}', token, what='detach the public address')
    invalidate(token)


def get_password_data(token: str, vm_id: str) -> str | None:
    """A Windows machine's administrator password, base64 of the RSA-encrypted
    bytes, as the console's "Get password" asks for it; None until the machine
    has set it (some minutes after its first boot)."""
    data = _write('POST', f'{CREATE_VM_PATH}/{vm_id}/actions/get-password-data', token, what='read the password')
    if isinstance(data, str):
        value = data
    elif isinstance(data, dict):
        value = data.get('password_data') or data.get('passwordData') or data.get('password-data')
    else:
        value = None
    return value.strip() if isinstance(value, str) and value.strip() else None


def set_delete_protection(token: str, vm_id: str, on: bool) -> None:
    """Turn a machine's delete protection on or off, as the console's edit
    dialog does: a PATCH with only the changed field."""
    _write('PATCH', f'{CREATE_VM_PATH}/{vm_id}', token, {'disable_delete': bool(on)},
           what='change the delete protection')
    invalidate(token)


def delete_vm(token: str, vm_id: str) -> None:
    """Ask the cloud to delete a machine; it goes away asynchronously."""
    _write('DELETE', f'{CREATE_VM_PATH}/{vm_id}', token, what='delete the machine')
    invalidate(token)


def release_elastic_ip(token: str, eip_id: str) -> None:
    _write('DELETE', f'{ELASTIC_IPS_PATH}/{eip_id}', token, what='release the public address')
    invalidate(token)


# ---------------------------------------------------------------------------
# A machine's own security group
#
# Rules are in the VPC API's (EC2) shape, as the console's create dialog sends
# them; `set_rules` replaces both lists, so egress is written out as well —
# everything out, as the VPC's default group has it.
# ---------------------------------------------------------------------------

ALLOW_ALL_EGRESS = {
    'ip_protocol': -1, 'from_port': 0, 'to_port': 0, 'groups': [],
    'ip_ranges': [{'cidr_ip': '0.0.0.0/0', 'description': ''}],
    'ipv6_ranges': [{'cidr_ipv6': '::/0', 'description': ''}],
}


def tcp_from_anywhere(port: int, description: str = '') -> dict:
    return {
        'ip_protocol': 'tcp', 'from_port': port, 'to_port': port, 'groups': [],
        'ip_ranges': [{'cidr_ip': '0.0.0.0/0', 'description': description}],
        'ipv6_ranges': [],
    }


def create_security_group(token: str, *, name: str, vpc_id: str, description: str, ingress: list[dict]) -> str:
    """Make a group with exactly these inbound rules (and all outbound).
    Returns its id. A group whose rules could not be set is deleted again."""
    data = _write('POST', SECURITY_GROUPS_PATH, token, {'name': name, 'description': description, 'vpc_id': vpc_id},
                  what='create a security group')
    group_id = str((data or {}).get('id') or '') if isinstance(data, dict) else ''
    if not group_id:
        raise ZadaraError('upstream_error', 'The cloud did not return the new security group.', 502)

    try:
        _write(
            'POST',
            f'{SECURITY_GROUPS_PATH}/{group_id}/actions/set_rules',
            token,
            {'permissions': {'ip_permissions_ingress': ingress, 'ip_permissions_egress': [ALLOW_ALL_EGRESS]}},
            what='set the security group rules',
        )
    except ZadaraError:
        delete_security_group(token, group_id, quiet=True)
        raise
    finally:
        invalidate(token)

    return group_id


def delete_security_group(token: str, group_id: str, *, quiet: bool = False) -> None:
    try:
        _write('DELETE', f'{SECURITY_GROUPS_PATH}/{group_id}', token, what='delete the security group')
    except ZadaraError:
        if not quiet:
            raise
        logger.warning('security group %s left behind after a failed create', group_id)
    invalidate(token)
