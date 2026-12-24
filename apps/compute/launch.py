"""
A client makes a machine of their own, inside what their account may hold.

The cloud enforces the account's quotas on its own; this module exists so the
client is shown only what fits — sizes, disk media and space, public addresses
— and is told why something does not, before the cloud refuses it.

What is free comes from the account's quota document: `limit - allocated` for
cores, RAM, machines and each volume type's capacity. On a self-service account
the ceilings are exactly what was paid for plus what the cloud's DNS machine
holds (`orders.quotas`), and since that machine counts on both sides, the
difference is what the client may still use. Public addresses have no quota on
this cloud: for a self-service account they are counted against what was paid,
for any other account the cloud's own rules apply.

Defaults chosen here (settings can change them):
- sizes come from the z2/z4/z8 families (1:2, 1:4, 1:8 vCPU to GB) — what the
  clients' machines already run;
- installers (ISO) and the cloud's own images are not offered, and Windows is
  off until its licences are priced (VM_ALLOW_WINDOWS);
- a password is given to Linux through cloud-init and must be changed at the
  first sign-in, so the copy left in the machine's user-data stops working;
- a Linux machine signed in to by key also gets a password for its screen
  (Console), kept sealed here and refused by SSH, for a client who loses the key.
"""

import base64
import re
import secrets
import subprocess
import time
from dataclasses import dataclass, field

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from django.conf import settings

from apps.authentication import vault
from apps.billing.models import Resource
from apps.common.concurrency import gather
from apps.common.exceptions import AppError
from apps.integrations.zadara import launch as cloud
from apps.integrations.zadara import resources as zadara_resources
from apps.integrations.zadara import service as zadara_service
from apps.integrations.zadara.exceptions import ZadaraError
from apps.orders import quotas as order_quotas
from apps.orders.models import Order, Subscription

MB_PER_GB = 1024
NAME_RE = re.compile(r'^[A-Za-z][A-Za-z0-9-]{0,62}$')
KEY_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')
PUBLIC_KEY_RE = re.compile(r'^(ssh-(rsa|ed25519|dss)|ecdsa-sha2-nistp(256|384|521)|sk-[a-z0-9-]+@openssh\.com) [A-Za-z0-9+/=]+( [^\n\r]*)?$')
MAX_DISK_GIB = 4096
PASSWORD_MIN = 10
# Typed by hand into the machine's screen, which takes no paste: small letters
# and digits that are not mistaken for one another. 16 of 31 is 79 bits.
CONSOLE_PASSWORD_ALPHABET = 'abcdefghjkmnpqrstuvwxyz23456789'

# Ports a machine's own group can open to the internet (`<name>-access`). The
# VPC's default group lets in only its own members, so without one a machine
# with a public address answers nothing from outside.
OPEN_PORTS = {'ssh': 22, 'rdp': 3389, 'http': 80, 'https': 443}
WINDOWS_LOGIN = 'Administrator'
WINDOWS_KEY_NAME = 'opencloud-windows'
ACCESS_GROUP_SUFFIX = '-access'

# How long to wait for the new machine's network interface before giving up on
# attaching its public address in the same request (the client can retry).
PORT_WAIT_SECONDS = 20
# How long a delete waits for the machine to be gone before tidying up after it.
DELETE_WAIT_SECONDS = 40
# The cloud deletes only a stopped machine: how long to wait for it to stop.
# Stop + delete waits stay under nginx's 120 s for the cabinet API.
STOP_WAIT_SECONDS = 50
STOPPED = ('shutoff', 'stopped')
DELETE_POLL_SECONDS = 3
PORT_POLL_SECONDS = 2


def _bad(message: str, field_name: str | None = None, code: str = 'invalid_request') -> AppError:
    return AppError(message=message, code=code, status_code=400, details={'field': field_name} if field_name else None)


# ---------------------------------------------------------------------------
# The account and what it has left
# ---------------------------------------------------------------------------


@dataclass
class Account:
    name: str
    domain_id: str | None
    managed: bool
    suspended: bool = False
    # resource → quantity paid for. Read with the account, on the request's own
    # database connection: `capacity` runs on a worker thread.
    paid: dict[str, int] = field(default_factory=dict)


def resolve_account(user) -> Account:
    name = (user.account or '').strip()
    subscription = Subscription.objects.filter(account_name__iexact=name).first() if name else None
    order = (
        Order.objects.filter(status=Order.ACTIVE, account_name__iexact=name).exclude(zadara_domain_id='').first()
        if name
        else None
    )
    domain_id = (subscription.zadara_domain_id if subscription else None) or (order.zadara_domain_id if order else None)
    if subscription is not None and subscription.limits:
        paid = {key: int(value) for key, value in subscription.limits.items()}
    elif order is not None:
        paid = order_quotas.paid(order)
    else:
        paid = {}

    return Account(
        name=name,
        domain_id=domain_id,
        managed=bool(domain_id),
        suspended=bool(subscription and subscription.suspended_at),
        paid=paid,
    )


@dataclass
class Capacity:
    """What is left. None means "no ceiling we know of"."""

    known: bool = False
    cores: int | None = None
    ram_mb: int | None = None
    instances: int | None = None
    # volume type id → free GiB; a type missing here has no ceiling we know of.
    disk_gib: dict[str, int] = field(default_factory=dict)
    # volume type ids with a capacity quota at all.
    disk_capped: set[str] = field(default_factory=set)
    elastic_ips: int | None = None

    def disk_free(self, type_id: str) -> int | None:
        if type_id in self.disk_capped:
            return self.disk_gib.get(type_id, 0)
        return None

    def as_dict(self) -> dict:
        return {
            'known': self.known,
            'vcpus': self.cores,
            'ramGB': None if self.ram_mb is None else self.ram_mb // MB_PER_GB,
            'instances': self.instances,
            'diskGiB': dict(self.disk_gib),
            'publicIps': self.elastic_ips,
        }


def _free(row: dict) -> int | None:
    if row.get('unlimited') or row.get('limit') is None:
        return None
    return max(0, int(row['limit']) - int(row.get('allocated') or 0))


def capacity(account: Account, token: str) -> Capacity:
    if not account.domain_id:
        domain_id = zadara_service.resolve_domain_id(account.name) if account.name else None
    else:
        domain_id = account.domain_id
    if not domain_id:
        return Capacity()

    try:
        # A self-service account's user is a member, whom the cloud refuses the
        # account document: read it as we set it, for their own account only.
        reader = zadara_service.get_service_token() if account.managed else token
        rows = zadara_resources.list_domain_quotas(reader, domain_id)
    except ZadaraError:
        return Capacity()

    result = Capacity(known=True)
    for row in rows:
        name = row.get('name') or ''
        if name == 'cores':
            result.cores = _free(row)
        elif name == 'ram_mb':
            result.ram_mb = _free(row)
        elif name == 'instances':
            result.instances = _free(row)
        elif name.startswith(order_quotas.VOLUME_CAPACITY_PREFIX):
            type_id = name[len(order_quotas.VOLUME_CAPACITY_PREFIX):]
            free = _free(row)
            if free is not None:
                result.disk_capped.add(type_id)
                result.disk_gib[type_id] = free // MB_PER_GB

    if account.managed:
        result.elastic_ips = _free_elastic_ips(account, domain_id)

    return result


def _free_elastic_ips(account: Account, domain_id: str) -> int:
    paid = account.paid.get(Resource.ELASTIC_IP.value, 0)
    try:
        service_token = zadara_service.get_service_token()
        project_ids = set(zadara_service.list_domain_projects(domain_id))
        used = sum(1 for e in zadara_resources.list_elastic_ips(service_token) if e.get('projectId') in project_ids)
    except ZadaraError:
        # Unknown use: do not hand out what may already be taken.
        return 0
    return max(0, paid - used)


# ---------------------------------------------------------------------------
# What the wizard offers
# ---------------------------------------------------------------------------


def _family(name: str) -> str:
    return name.split('.', 1)[0]


def _sizes(types: list[dict], cap: Capacity) -> list[dict]:
    families = tuple(settings.VM_INSTANCE_FAMILIES)
    sizes = []
    for t in types:
        if not t['public'] or _family(t['name']) not in families or not t['vcpus'] or not t['ramMB']:
            continue
        if t['vcpus'] > settings.VM_MAX_VCPUS:
            continue
        fits = (cap.cores is None or t['vcpus'] <= cap.cores) and (cap.ram_mb is None or t['ramMB'] <= cap.ram_mb)
        if not fits:
            continue
        sizes.append(
            {
                'name': t['name'],
                'family': _family(t['name']),
                'vcpus': t['vcpus'],
                'ramGB': round(t['ramMB'] / MB_PER_GB, 1) if t['ramMB'] % MB_PER_GB else t['ramMB'] // MB_PER_GB,
                'ramMB': t['ramMB'],
            }
        )
    sizes.sort(key=lambda s: (s['vcpus'], s['ramMB']))
    return sizes


def _images(raw: list[dict]) -> list[dict]:
    images = []
    for image in raw:
        if image['system'] or image['installer'] or image['state'] != 'ready':
            continue
        if image['os'] == 'windows' and not settings.VM_ALLOW_WINDOWS:
            continue
        images.append(
            {
                'id': image['id'],
                'name': image['name'],
                'os': image['os'],
                'minDiskGiB': max(image['minDiskGiB'], 1),
                'own': image['scope'] != 'public',
                'login': default_login(image['rawName']) if image['os'] == 'linux' else WINDOWS_LOGIN,
            }
        )
        if image['os'] == 'windows':
            images[-1]['minVcpus'] = settings.VM_WINDOWS_MIN_VCPUS
            images[-1]['minRamMB'] = settings.VM_WINDOWS_MIN_RAM_MB
    images.sort(key=lambda i: (i['own'], i['name'].lower()))
    return images


_LOGINS = (
    ('ubuntu', 'ubuntu'),
    ('debian', 'debian'),
    ('almalinux', 'almalinux'),
    ('alma', 'almalinux'),
    ('rocky', 'rocky'),
    ('centos stream', 'cloud-user'),
    ('centos', 'centos'),
    ('fedora', 'fedora'),
    ('opensuse', 'opensuse'),
    ('cirros', 'cirros'),
)


def default_login(image_name: str) -> str | None:
    """The user a cloud image's cloud-init sets up; None when we cannot tell."""
    text = image_name.lower()
    for hint, login in _LOGINS:
        if hint in text:
            return login
    return None


def _volume_types(types: list[dict], cap: Capacity) -> list[dict]:
    result = []
    for vt in types:
        if not vt.get('available'):
            continue
        free = cap.disk_free(vt['id'])
        if cap.known and free is not None and free <= 0:
            continue
        if cap.known and free is None and cap.disk_capped:
            # Some types are capped and this one is not listed at all: it is
            # not one the account pays for.
            continue
        result.append({'id': vt['id'], 'name': vt['name'], 'media': vt.get('media') or '', 'freeGiB': free})
    result.sort(key=lambda v: (v['media'] != 'SSD', v['name']))
    return result


def _marked_keys(key_pairs: list[dict], project_id: str) -> list[dict]:
    """The project's keys, its Windows key marked: the client never holds that
    one's private half, so a Linux machine made with it could not be entered."""
    from .models import ProjectKey

    kept = ProjectKey.objects.filter(project_id=project_id).first()
    return [
        {**k, 'windows': kept is not None and k['name'] == kept.key_name
         and _key_body(k.get('publicKey')) in (None, _key_body(kept.public_key))}
        for k in key_pairs
    ]


def options(request, token: str) -> dict:
    account = resolve_account(request.user)
    if account.suspended:
        raise AppError(
            message='The account is suspended for non-payment. Pay to create machines again.',
            code='account_suspended',
            status_code=403,
        )

    project_id = request.session.get('zadara_project_id')
    results = gather(
        {
            'capacity': lambda: capacity(account, token),
            'types': lambda: cloud.list_instance_types(token),
            'images': lambda: cloud.list_images(token),
            'keys': lambda: cloud.list_key_pairs(token),
            'subnets': lambda: zadara_resources.list_subnets(token),
            'groups': lambda: zadara_resources.list_security_groups(token),
            'volumeTypes': lambda: zadara_resources.list_volume_types(token),
        }
    )
    for name in ('types', 'images', 'subnets'):
        if not results[name].ok:
            err = results[name].error
            raise AppError(
                message='Could not load what a new machine can be made of.',
                code=getattr(err, 'code', 'upstream_error'),
                status_code=403 if getattr(err, 'code', '') == 'forbidden' else 502,
            )

    cap = results['capacity'].value if results['capacity'].ok else Capacity()

    subnets = [
        {'id': s['id'], 'name': s['name'] or s['cidrBlock'] or s['id'], 'cidr': s['cidrBlock'], 'vpcId': s['vpcId'],
         'isDefault': s['isDefault'], 'availableIps': s['availableIps']}
        for s in results['subnets'].value
        if (not project_id or s['projectId'] in (None, project_id)) and s['state'] == 'available' and not s['isDirect']
    ]
    subnets.sort(key=lambda s: (not s['isDefault'], s['name'].lower()))

    groups = [
        {'id': g['id'], 'name': g['name'], 'vpcId': g['vpcId'], 'ingress': g['ingress']}
        for g in (results['groups'].value if results['groups'].ok else [])
        if not project_id or g['projectId'] in (None, project_id)
    ]

    volume_types = _volume_types(results['volumeTypes'].value, cap) if results['volumeTypes'].ok else []

    sizes = _sizes(results['types'].value, cap)
    blocked = []
    if cap.known and cap.instances is not None and cap.instances <= 0:
        blocked.append('instances')
    if not sizes:
        blocked.append('compute')
    if not volume_types:
        blocked.append('disk')
    if not subnets:
        blocked.append('network')

    return {
        'capacity': cap.as_dict(),
        'sizes': sizes,
        'images': _images(results['images'].value),
        'volumeTypes': volume_types,
        'subnets': subnets,
        'securityGroups': groups,
        'keyPairs': _marked_keys(results['keys'].value if results['keys'].ok else [], project_id or ''),
        'publicIp': {
            'available': cap.elastic_ips is None or cap.elastic_ips > 0,
            'free': cap.elastic_ips,
        },
        'managed': account.managed,
        'blocked': blocked,
        'passwordMinLength': PASSWORD_MIN,
    }


# ---------------------------------------------------------------------------
# Making it
# ---------------------------------------------------------------------------


def _text(data: dict, key: str) -> str:
    value = data.get(key)
    return value.strip() if isinstance(value, str) else ''


def _password_user_data(password: str) -> str:
    # `password` sets the image's default user's password; `expire` makes the
    # client choose a new one at the first sign-in, so this copy, which stays
    # readable in the machine's user-data, stops being the real one.
    quoted = password.replace('\\', '\\\\').replace('"', '\\"')
    return '\n'.join(
        [
            '#cloud-config',
            f'password: "{quoted}"',
            'chpasswd: { expire: true }',
            'ssh_pwauth: true',
            '',
        ]
    )


def new_console_password() -> str:
    groups = (''.join(secrets.choice(CONSOLE_PASSWORD_ALPHABET) for _ in range(4)) for _ in range(4))
    return '-'.join(groups)


def _console_user_data(password: str) -> str:
    # Any program in the machine can read its user-data, and the image's user
    # may become root: only a hash goes there. SSH stays with the key.
    hashed = subprocess.run(['openssl', 'passwd', '-6', '-stdin'], input=password, capture_output=True, text=True,
                            check=True, timeout=10).stdout.strip()
    return '\n'.join(
        [
            '#cloud-config',
            f'password: "{hashed}"',
            'chpasswd: { expire: false }',
            'ssh_pwauth: false',
            '',
        ]
    )


def _check_password(password: str) -> None:
    if len(password) < PASSWORD_MIN:
        raise _bad(f'The password needs at least {PASSWORD_MIN} characters.', 'password')
    if len(password) > 128:
        raise _bad('The password is too long.', 'password')
    if not (re.search(r'[A-Za-z]', password) and re.search(r'\d', password)):
        raise _bad('The password needs letters and digits.', 'password')
    if any(ch in password for ch in '\r\n\t') or not password.isprintable():
        raise _bad('The password has characters that cannot be used.', 'password')


def _key_body(public_key) -> str | None:
    """The type and key of an OpenSSH public key, without its comment."""
    parts = public_key.split() if isinstance(public_key, str) else []
    return ' '.join(parts[:2]) if len(parts) >= 2 else None


def seal(text: str) -> str:
    return vault.fernet().encrypt(text.encode()).decode()


def unseal(sealed: str) -> str:
    return vault.fernet().decrypt(sealed.encode()).decode()


def decrypt_windows_password(sealed_key: str, password_data: str) -> str:
    """The administrator password from the cloud's `passwordData` (RSA,
    PKCS#1 v1.5), with a key kept by `ProjectKey` or, for an older machine,
    `MachineKey`."""
    pem = vault.fernet().decrypt(sealed_key.encode())
    key = serialization.load_pem_private_key(pem, password=None)
    return key.decrypt(base64.b64decode(''.join(password_data.split())), padding.PKCS1v15()).decode()


def project_windows_key(token: str, project_id: str, key_pairs: list[dict]):
    """The project's Windows key, made on its first Windows machine, and
    whether it was added to the cloud just now.

    Windows images here run no first-boot script (tried 2026-12-22: a password
    set by one never took), but they set a random administrator password and
    hand it over encrypted with the machine's key. One key per project, kept
    here, opens them all — no key pair per machine to pile up and delete.
    A key deleted in the console is put back; a name taken by another key
    moves this one to a free name.
    """
    from django.db import IntegrityError, transaction

    from .models import ProjectKey

    taken = {k['name']: k for k in key_pairs}
    kept = ProjectKey.objects.filter(project_id=project_id).first()
    if kept is not None:
        there = taken.get(kept.key_name)
        if there is not None and _key_body(there.get('publicKey')) in (None, _key_body(kept.public_key)):
            return kept, False
        name = kept.key_name if there is None else _free_key_name(WINDOWS_KEY_NAME, set(taken))
        added = cloud.import_key_pair(token, name, kept.public_key)
        kept.key_name, kept.key_id = name, added.get('id', '')
        kept.save(update_fields=['key_name', 'key_id'])
        return kept, True

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                            serialization.NoEncryption()).decode()
    public = key.public_key().public_bytes(serialization.Encoding.OpenSSH,
                                           serialization.PublicFormat.OpenSSH).decode()
    name = _free_key_name(WINDOWS_KEY_NAME, set(taken))
    added = cloud.import_key_pair(token, name, public)
    try:
        with transaction.atomic():
            made = ProjectKey.objects.create(project_id=project_id, key_name=name, key_id=added.get('id', ''),
                                             public_key=public, private_key=seal(pem))
        return made, True
    except IntegrityError:
        # Another request made the project's key at the same moment: theirs
        # is the one, this copy goes.
        try:
            cloud.delete_key_pair(token, added.get('id', ''), name)
        except ZadaraError:
            pass
        return ProjectKey.objects.get(project_id=project_id), False


def _free_key_name(base: str, taken: set[str]) -> str:
    """`web-1-key`, or `web-1-key-2`… when a machine of that name had one."""
    if base not in taken:
        return base
    return next(f'{base}-{n}' for n in range(2, len(taken) + 3) if f'{base}-{n}' not in taken)


def validate(data: dict, offer: dict) -> dict:
    """The request, checked against what `options` offered. Returns the
    arguments for `launch.create_vm` plus what is done after it."""
    if 'compute' in offer['blocked'] or 'instances' in offer['blocked']:
        raise _bad('The account has no vCPU or RAM left for another machine.', 'size', code='limit_reached')
    if 'disk' in offer['blocked']:
        raise _bad('The account has no disk space left.', 'disk', code='limit_reached')

    name = _text(data, 'name')
    if not NAME_RE.match(name):
        raise _bad('Name: Latin letters, digits and "-", starting with a letter, up to 63 characters.', 'name')

    image = next((i for i in offer['images'] if i['id'] == _text(data, 'imageId')), None)
    if image is None:
        raise _bad('Choose an image from the list.', 'imageId')

    size = next((s for s in offer['sizes'] if s['name'] == _text(data, 'size')), None)
    if size is None:
        raise _bad('This size does not fit into what the account has left.', 'size', code='limit_reached')

    if size['vcpus'] < image.get('minVcpus', 0) or size['ramMB'] < image.get('minRamMB', 0):
        raise _bad(f'This image needs at least {image["minVcpus"]} vCPU and {image["minRamMB"] // MB_PER_GB} GB RAM.',
                   'size')

    volume_type = next((v for v in offer['volumeTypes'] if v['id'] == _text(data, 'volumeTypeId')), None)
    if volume_type is None:
        raise _bad('Choose a disk type from the list.', 'volumeTypeId')

    disk = data.get('diskGiB')
    if isinstance(disk, str) and disk.strip().isdigit():
        disk = int(disk.strip())
    if isinstance(disk, bool) or not isinstance(disk, int):
        raise _bad('Disk size is a whole number of GiB.', 'diskGiB')
    if disk < image['minDiskGiB']:
        raise _bad(f'This image needs at least {image["minDiskGiB"]} GiB.', 'diskGiB')
    if disk > MAX_DISK_GIB:
        raise _bad(f'At most {MAX_DISK_GIB} GiB.', 'diskGiB')
    if volume_type['freeGiB'] is not None and disk > volume_type['freeGiB']:
        raise _bad(f'The account has {volume_type["freeGiB"]} GiB of this disk type left.', 'diskGiB', code='limit_reached')

    subnet = next((s for s in offer['subnets'] if s['id'] == _text(data, 'subnetId')), None)
    if subnet is None:
        raise _bad('Choose a network from the list.', 'subnetId')

    requested = data.get('securityGroupIds') or []
    if not isinstance(requested, list) or not all(isinstance(g, str) for g in requested):
        raise _bad('Security groups are a list.', 'securityGroupIds')
    in_vpc = [g for g in offer['securityGroups'] if g['vpcId'] == subnet['vpcId']]
    if requested:
        known = {g['id'] for g in in_vpc}
        if not set(requested) <= known:
            raise _bad('A security group is not in this network\'s VPC.', 'securityGroupIds')
        group_ids = list(dict.fromkeys(requested))
    else:
        group_ids = [g['id'] for g in in_vpc if g['name'] == 'default'][:1]

    key_pair = _text(data, 'keyPair')
    public_key = _text(data, 'publicKey')
    password = data.get('password') if isinstance(data.get('password'), str) else ''
    new_key = None
    made_key = None

    windows = image['os'] == 'windows'
    if windows:
        # Made with the project's own key (`project_windows_key`), which the
        # server keeps to show the password: whatever access is named here,
        # an older page's key or password, is not used.
        key_pair = public_key = password = ''
    if key_pair:
        known = next((k for k in offer['keyPairs'] if k['name'] == key_pair), None)
        if known is None or known.get('windows'):
            raise _bad('No such SSH key in this project.', 'keyPair')
    if public_key:
        if not PUBLIC_KEY_RE.match(public_key) or len(public_key) > 16384:
            raise _bad('This does not look like an OpenSSH public key.', 'publicKey')
        taken = {k['name'] for k in offer['keyPairs']}
        key_name = _text(data, 'keyName') or _free_key_name(f'{name}-key', taken)
        if not KEY_NAME_RE.match(key_name):
            raise _bad('Key name: Latin letters, digits, ".", "_" and "-".', 'keyName')
        same = next((k for k in offer['keyPairs'] if k['name'] == key_name), None)
        if same is not None and _key_body(same.get('publicKey')) != _key_body(public_key):
            raise _bad('A key with this name already exists; pick it from the list or rename.', 'keyName')
        # The same key already there (a retry after the machine failed): used
        # as it is, not added again.
        new_key = None if same is not None else {'name': key_name, 'publicKey': public_key}
        key_pair = key_name
        made_key = {'name': key_name}

    user_data = None
    if password:
        _check_password(password)
        user_data = _password_user_data(password)

    console_password = None
    if image['os'] == 'linux' and key_pair and not password and image['login']:
        console_password = new_console_password()
        user_data = _console_user_data(console_password)

    if image['os'] == 'linux' and not key_pair and not password:
        raise _bad('Choose how to sign in: an SSH key or a password.', 'access')

    open_ports = data.get('openPorts') or []
    if not isinstance(open_ports, list) or not all(p in OPEN_PORTS for p in open_ports):
        raise _bad(f'Ports to open are some of: {", ".join(OPEN_PORTS)}.', 'openPorts')
    open_ports = [p for p in OPEN_PORTS if p in open_ports]
    access_group = None
    if open_ports:
        group_name = f'{name}{ACCESS_GROUP_SUFFIX}'
        if any(g['name'] == group_name for g in in_vpc):
            raise _bad(f'A security group "{group_name}" already exists in this VPC.', 'openPorts')
        access_group = {
            'name': group_name,
            'vpc_id': subnet['vpcId'],
            'description': f'Inbound {", ".join(p.upper() for p in open_ports)} for {name}',
            'ports': [OPEN_PORTS[p] for p in open_ports],
            'labels': open_ports,
        }

    public_ip = bool(data.get('publicIp'))
    if public_ip and not offer['publicIp']['available']:
        raise _bad('The account has no public addresses left.', 'publicIp', code='limit_reached')

    return {
        'create': {
            'name': name,
            'image_id': image['id'],
            'instance_type': size['name'],
            'volume_type_id': volume_type['id'],
            'disk_gib': disk,
            'subnet_id': subnet['id'],
            'security_group_ids': group_ids,
            'key_pair': key_pair or None,
            'user_data': user_data,
            'protect': bool(data.get('deleteProtection')),
        },
        'new_key': new_key,
        'made_key': made_key,
        'windows_key': windows,
        'console_password': console_password,
        'access_group': access_group,
        'public_ip': public_ip,
        'login': image['login'],
        'summary': {
            'image': image['name'],
            'size': size['name'],
            'vcpus': size['vcpus'],
            'ramGB': size['ramGB'],
            'diskGiB': disk,
            'media': volume_type['media'],
            'publicIp': public_ip,
            'openPorts': open_ports,
            'deleteProtection': bool(data.get('deleteProtection')),
            'access': 'key' if key_pair or windows else 'password' if password else 'console',
        },
    }


def wait_for_port(token: str, vm_id: str, *, timeout: float = PORT_WAIT_SECONDS) -> str | None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            port = cloud.port_id(cloud.get_raw_vm(token, vm_id))
        except ZadaraError:
            port = None
        if port or time.monotonic() >= deadline:
            return port
        time.sleep(PORT_POLL_SECONDS)


def attach_public_ip(token: str, project_id: str, port: str) -> dict:
    """Take an address and attach it; the address is given back if attaching
    fails, so a failure never leaves the client holding (and paying for) one."""
    eip = cloud.allocate_elastic_ip(token, project_id)
    if not eip['id']:
        raise ZadaraError('upstream_error', 'The cloud gave no address.', 502)
    try:
        cloud.associate_elastic_ip(token, eip['id'], port)
    except ZadaraError:
        try:
            cloud.release_elastic_ip(token, eip['id'])
        except ZadaraError:
            pass
        raise
    return eip


# ---------------------------------------------------------------------------
# Deleting a machine, and what was made for it
# ---------------------------------------------------------------------------


def _group_ids(raw: dict) -> set[str]:
    ids = set()
    for g in raw.get('security_groups') or []:
        if isinstance(g, str):
            ids.add(g)
        elif isinstance(g, dict):
            gid = g.get('id') or g.get('security_group_id')
            if gid:
                ids.add(str(gid))
    return ids


def _wait_gone(token: str, vm_id: str, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        try:
            cloud.get_raw_vm(token, vm_id)
        except ZadaraError as err:
            if err.code == 'not_found':
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(DELETE_POLL_SECONDS)


def _stop_first(token: str, vm_id: str, raw: dict, timeout: float) -> None:
    """The cloud refuses to delete a running machine ("Instance must be stopped
    before removal"): power it off — it is going anyway — and wait for it."""
    if str(raw.get('status') or '').lower() in STOPPED:
        return
    zadara_resources.vm_action(token, vm_id, 'stop', force=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(DELETE_POLL_SECONDS)
        try:
            if str(cloud.get_raw_vm(token, vm_id).get('status') or '').lower() in STOPPED:
                return
        except ZadaraError as err:
            if err.code == 'not_found':
                return
    raise ZadaraError('conflict', 'The machine did not stop in time; try deleting it again in a minute.', 409)


def remove_vm(token: str, vm_id: str, *, unprotect: bool = False, timeout: float = DELETE_WAIT_SECONDS,
              stop_timeout: float = STOP_WAIT_SECONDS) -> dict:
    """Stop and delete a machine, then give back its public addresses (so the account may
    take them again) and delete the `<name>-access` group made with it.

    The machine's own delete is the only step that can fail the request: what
    cannot be tidied up after it is reported in `leftovers`, never raised.

    A protected machine is deleted only when `unprotect` says the client took
    the protection off in the confirmation; it is then switched off first.
    """
    raw = cloud.get_raw_vm(token, vm_id)
    protected = bool(raw.get('disable_delete'))
    if protected and not unprotect:
        raise ZadaraError('protected', 'This machine is protected from deletion; take the protection off first.', 409)
    name = str(raw.get('name') or '')
    eips = [e for e in zadara_resources.list_elastic_ips(token) if e['instanceId'] == vm_id and e['id']]
    vm_groups = _group_ids(raw)
    access_name = f'{name}{ACCESS_GROUP_SUFFIX}' if name else None
    access = [
        g
        for g in zadara_resources.list_security_groups(token)
        if access_name and g['name'] == access_name and (not vm_groups or g['id'] in vm_groups)
    ]

    if protected:
        cloud.set_delete_protection(token, vm_id, False)
    try:
        _stop_first(token, vm_id, raw, stop_timeout)
        cloud.delete_vm(token, vm_id)
    except ZadaraError:
        if protected:
            # Not deleted after all: it stays protected, as it was.
            try:
                cloud.set_delete_protection(token, vm_id, True)
            except ZadaraError:
                pass
        raise

    result = {'name': name, 'unprotected': protected, 'releasedIps': [], 'deletedGroups': [], 'leftovers': []}
    gone = _wait_gone(token, vm_id, timeout)

    for eip in eips:
        try:
            if not gone:
                cloud.detach_elastic_ip(token, eip['id'])
            cloud.release_elastic_ip(token, eip['id'])
            result['releasedIps'].append(eip['publicIp'])
        except ZadaraError:
            # Detaching may fail because the machine already let go of it.
            try:
                cloud.release_elastic_ip(token, eip['id'])
                result['releasedIps'].append(eip['publicIp'])
            except ZadaraError:
                result['leftovers'].append({'type': 'public_ip', 'id': eip['id'], 'name': eip['publicIp']})

    for group in access:
        # A group still held by the machine cannot go; it is left if so.
        try:
            cloud.delete_security_group(token, group['id'])
            result['deletedGroups'].append(group['name'])
        except ZadaraError:
            result['leftovers'].append({'type': 'security_group', 'id': group['id'], 'name': group['name']})

    result['gone'] = gone
    return result


def remove_machine_key(token: str, vm_id: str, result: dict) -> None:
    """The key the cabinet made for this machine goes with it — unless another
    machine still signs in with it, then only the record of it here goes."""
    from .models import MachineKey

    result.setdefault('deletedKeys', [])
    made = MachineKey.objects.filter(vm_id=vm_id).first()
    if made is None:
        return
    if made.project_key_id:
        # The project's Windows key: the other machines' passwords need it.
        made.delete()
        return
    try:
        others = [v for v in zadara_resources.list_vms(token) if v.get('id') != vm_id]
    except ZadaraError:
        result['leftovers'].append({'type': 'key_pair', 'id': made.key_id, 'name': made.key_name})
        return
    if not any(v.get('keyPair') == made.key_name for v in others):
        try:
            cloud.delete_key_pair(token, made.key_id, made.key_name)
            result['deletedKeys'].append(made.key_name)
        except ZadaraError:
            result['leftovers'].append({'type': 'key_pair', 'id': made.key_id, 'name': made.key_name})
            return
    made.delete()
