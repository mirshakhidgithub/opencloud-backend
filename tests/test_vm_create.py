"""
A client makes a machine of their own, inside what the account has left.

What must not happen:
  * a size, a disk or a public address offered that the account cannot hold;
  * a disk type the account does not pay for offered at all;
  * the cloud's own images, installers or (until priced) Windows offered;
  * a machine made from a request the offer did not allow — the offer is
    rebuilt on the server, never taken from the browser;
  * a suspended account making machines;
  * a public address left taken when attaching it failed;
  * a password left valid in the machine's user-data after the first sign-in.
"""

import re

import pytest

from apps.audit.models import AuditLog
from apps.integrations.zadara import launch as cloud
from apps.integrations.zadara import resources, service
from apps.integrations.zadara.exceptions import ZadaraError
from apps.orders import services
from apps.orders.models import Order

SSD, HDD, SPARE = 'vt-ssd', 'vt-hdd', 'vt-spare'


def row(name, allocated, limit=None):
    return {'name': name, 'allocated': allocated, 'limit': limit, 'unlimited': limit is None}


# Paid 4 vCPU / 8 GB / 100 GB SSD / 1 Elastic IP; the DNS machine (1 core, 2 GB,
# 4 GB SSD) on both sides; a 1 vCPU, 2 GB, 20 GB machine already runs.
DOMAIN_ROWS = [
    row('cores', 1 + 1, 5),
    row('ram_mb', 2048 + 2048, 10240),
    row('instances', 2, 5),
    row(f'volume_megabytes_{SSD}', (4 + 20) * 1024, 104 * 1024),
    row(f'volume_megabytes_{HDD}', 0, 0),
    row(f'volume_megabytes_{SPARE}', 0, 0),
]

TYPES = [
    {'name': 'z2.medium', 'vcpus': 1, 'ramMB': 2048, 'public': True, 'tags': []},
    {'name': 'z4.medium', 'vcpus': 1, 'ramMB': 4096, 'public': True, 'tags': []},
    {'name': 'z2.large', 'vcpus': 2, 'ramMB': 4096, 'public': True, 'tags': []},
    {'name': 'z4.large', 'vcpus': 2, 'ramMB': 8192, 'public': True, 'tags': []},  # 8 GB: 6 left
    {'name': 'z2.xlarge', 'vcpus': 4, 'ramMB': 8192, 'public': True, 'tags': []},  # 4 vCPU: 3 left
    {'name': 't2.micro', 'vcpus': 1, 'ramMB': 1024, 'public': True, 'tags': []},  # not a family we offer
    {'name': 'msit.VPC_DNS', 'vcpus': 1, 'ramMB': 2048, 'public': True, 'tags': []},
]


def image(id_, name, scope='public', minimum=10, state='ready', guest='linux'):
    return cloud.normalize_image(
        {
            'id': id_, 'name': name, 'scope': scope, 'state': state, 'guest_os': guest,
            'block_device_mapping': [{'boot_index': 0, 'volume_size_gib': minimum, 'disk_type': 'disk'}],
            'managing_resource': {'resource_type': None},
        }
    )


IMAGES = [
    image('img-ubuntu', 'Public - Ubuntu Server 24.04'),
    image('img-debian', 'Public - Debian 12', minimum=20),
    image('img-win', 'Public - Windows 2022 Standard', minimum=40, guest='windows'),
    image('img-dns', 'vpc-coredns-1.0-20241010-99baa15.qcow2_v1'),
    image('img-iso', 'Debian 13.iso', scope='project'),
    image('img-broken', 'Public - CentOS 7', state='error'),
]

SUBNETS = [
    {'id': 'net-1', 'name': 'default', 'cidrBlock': '172.31.0.0/24', 'vpcId': 'vpc-1', 'state': 'available',
     'isDefault': True, 'isDirect': False, 'availableIps': 250, 'projectId': 'proj-1'},
    {'id': 'net-other', 'name': 'theirs', 'cidrBlock': '10.0.0.0/24', 'vpcId': 'vpc-9', 'state': 'available',
     'isDefault': False, 'isDirect': False, 'availableIps': 250, 'projectId': 'proj-9'},
]

GROUPS = [
    {'id': 'sg-default', 'name': 'default', 'vpcId': 'vpc-1', 'ingress': [], 'projectId': 'proj-1'},
    {'id': 'sg-web', 'name': 'web', 'vpcId': 'vpc-1', 'ingress': ['tcp 22 · 0.0.0.0/0'], 'projectId': 'proj-1'},
    {'id': 'sg-elsewhere', 'name': 'default', 'vpcId': 'vpc-2', 'ingress': [], 'projectId': 'proj-1'},
]

VOLUME_TYPES = [
    {'id': SSD, 'name': 'ssd', 'media': 'SSD', 'available': True},
    {'id': HDD, 'name': 'hdd', 'media': 'HDD', 'available': True},
    {'id': SPARE, 'name': 'spare', 'media': 'SSD', 'available': True},
    {'id': 'vt-off', 'name': 'off', 'media': 'SSD', 'available': False},
]


class Cloud:
    def __init__(self):
        self.created = []
        self.keys = [{'name': 'laptop', 'fingerprint': 'aa:bb'}]
        self.eips = [{'id': 'eip-old', 'projectId': 'proj-1', 'instanceId': 'vm-old', 'publicIp': '94.0.0.1'}]
        self.ports = {}
        self.attached = []
        self.released = []
        self.fail_attach = False
        self.fail_create = None
        self.domain_reads = []

    def domain_quotas(self, token, domain_id):
        self.domain_reads.append((token, domain_id))
        if token != 'svc-token':
            raise ZadaraError('forbidden', 'member', status=403)
        return [dict(r) for r in DOMAIN_ROWS]

    def create_vm(self, token, **kw):
        if self.fail_create:
            raise self.fail_create
        self.created.append((token, kw))
        self.ports['vm-new'] = 'port-1'
        return {'id': 'vm-new', 'name': kw['name'], 'status': 'building', 'portId': None}

    def import_key_pair(self, token, name, public_key):
        self.keys.append({'name': name, 'fingerprint': 'cc'})
        return {'name': name, 'fingerprint': 'cc'}

    def allocate(self, token, project_id):
        self.eips.append({'id': 'eip-new', 'projectId': project_id, 'instanceId': None, 'publicIp': '94.0.0.2'})
        return {'id': 'eip-new', 'publicIp': '94.0.0.2'}

    def associate(self, token, eip_id, port):
        if self.fail_attach:
            raise ZadaraError('upstream_error', 'no', 500)
        self.attached.append((eip_id, port))

    def release(self, token, eip_id):
        self.released.append(eip_id)
        self.eips = [e for e in self.eips if e['id'] != eip_id]


@pytest.fixture
def fake(monkeypatch):
    c = Cloud()
    monkeypatch.setattr(service, 'resolve_domain_id', lambda name: {'acme': 'dom-acme', 'legacy': 'dom-old'}.get(name))
    monkeypatch.setattr(service, 'get_service_token', lambda force=False: 'svc-token')
    monkeypatch.setattr(service, 'list_domain_projects', lambda did: {'proj-1': 'main'} if did == 'dom-acme' else {})
    monkeypatch.setattr(resources, 'list_domain_quotas', c.domain_quotas)
    monkeypatch.setattr(resources, 'list_subnets', lambda token: [dict(s) for s in SUBNETS])
    monkeypatch.setattr(resources, 'list_security_groups', lambda token: [dict(g) for g in GROUPS])
    monkeypatch.setattr(resources, 'list_volume_types', lambda token: [dict(v) for v in VOLUME_TYPES])
    monkeypatch.setattr(resources, 'list_elastic_ips', lambda token: [dict(e) for e in c.eips])
    monkeypatch.setattr(cloud, 'list_instance_types', lambda token: [dict(t) for t in TYPES])
    monkeypatch.setattr(cloud, 'list_images', lambda token: [dict(i) for i in IMAGES])
    monkeypatch.setattr(cloud, 'list_key_pairs', lambda token: [dict(k) for k in c.keys])
    monkeypatch.setattr(cloud, 'create_vm', c.create_vm)
    monkeypatch.setattr(cloud, 'import_key_pair', c.import_key_pair)
    monkeypatch.setattr(cloud, 'get_raw_vm', lambda token, vm_id: {'networks': [{'port_id': c.ports.get(vm_id)}]})
    monkeypatch.setattr(cloud, 'allocate_elastic_ip', c.allocate)
    monkeypatch.setattr(cloud, 'associate_elastic_ip', c.associate)
    monkeypatch.setattr(cloud, 'release_elastic_ip', c.release)
    return c


@pytest.fixture
def acme(db):
    """A self-service account that paid for 4 vCPU, 8 GB, 100 GB SSD and 2 Elastic IPs."""
    items = {'lines': [
        {'resource': 'vcpu', 'quantity': 4}, {'resource': 'ram_gb', 'quantity': 8},
        {'resource': 'ssd_gb', 'quantity': 100}, {'resource': 'elastic_ip', 'quantity': 2},
    ]}
    order = services.create_order(1_00, email='c@acme.uz', account_name='acme', items=items)
    Order.objects.filter(pk=order.pk).update(status=Order.ACTIVE, zadara_domain_id='dom-acme')
    return order


def offer(client):
    response = client.get('/api/v1/user/vms/create-options')
    assert response.status_code == 200, response.content
    return response.json()['data']


GOOD = {
    'name': 'web-1', 'imageId': 'img-ubuntu', 'size': 'z2.large', 'volumeTypeId': SSD, 'diskGiB': 30,
    'subnetId': 'net-1', 'keyPair': 'laptop',
}


def create(client, **changes):
    body = {**GOOD, **changes}
    body = {k: v for k, v in body.items() if v is not None}
    return client.post('/api/v1/user/vms/create', body, content_type='application/json')


# --- the offer ---------------------------------------------------------------


def test_only_sizes_that_fit_what_is_left_are_offered(client, signed_in, fake, acme):
    signed_in(account='acme')

    data = offer(client)

    # 3 vCPU and 6 GB left.
    assert [s['name'] for s in data['sizes']] == ['z2.medium', 'z4.medium', 'z2.large']
    assert data['capacity']['vcpus'] == 3
    assert data['capacity']['ramGB'] == 6
    assert data['blocked'] == []


def test_only_paid_disk_types_are_offered_with_the_space_left(client, signed_in, fake, acme):
    signed_in(account='acme')

    types = offer(client)['volumeTypes']

    assert [(t['id'], t['freeGiB']) for t in types] == [(SSD, 80)]


def test_the_clouds_images_installers_and_windows_are_not_offered(client, signed_in, fake, acme, settings):
    settings.VM_ALLOW_WINDOWS = False
    signed_in(account='acme')

    images = offer(client)['images']

    assert [(i['id'], i['name'], i['login']) for i in images] == [
        ('img-debian', 'Debian 12', 'debian'),
        ('img-ubuntu', 'Ubuntu Server 24.04', 'ubuntu'),
    ]


def test_windows_is_offered_once_switched_on(client, signed_in, fake, acme, settings):
    settings.VM_ALLOW_WINDOWS = True
    signed_in(account='acme')

    assert 'img-win' in [i['id'] for i in offer(client)['images']]


def test_networks_and_groups_are_the_current_projects(client, signed_in, fake, acme):
    signed_in(account='acme')

    data = offer(client)

    assert [s['id'] for s in data['subnets']] == ['net-1']
    assert [k['name'] for k in data['keyPairs']] == ['laptop']


def test_public_addresses_are_counted_against_what_was_paid(client, signed_in, fake, acme):
    signed_in(account='acme')

    assert offer(client)['publicIp'] == {'available': True, 'free': 1}

    fake.eips.append({'id': 'eip-2', 'projectId': 'proj-1', 'instanceId': None, 'publicIp': '94.0.0.3'})
    assert offer(client)['publicIp'] == {'available': False, 'free': 0}


def test_a_full_account_is_told_so(client, signed_in, fake, acme, monkeypatch):
    monkeypatch.setattr(
        fake, 'domain_quotas',
        lambda token, did: [row('cores', 5, 5), row('ram_mb', 10240, 10240), row(f'volume_megabytes_{SSD}', 0, 1024)],
    )
    monkeypatch.setattr(resources, 'list_domain_quotas', fake.domain_quotas)
    signed_in(account='acme')

    data = offer(client)

    assert data['sizes'] == []
    assert 'compute' in data['blocked']
    assert create(client).status_code == 400


def test_the_account_quotas_are_read_for_the_callers_own_account(client, signed_in, fake, acme):
    signed_in(account='acme')

    offer(client)

    assert fake.domain_reads == [('svc-token', 'dom-acme')]


def test_an_account_we_did_not_set_up_is_read_with_its_own_token(client, signed_in, fake, db):
    signed_in(account='legacy', token='tok-legacy')

    data = offer(client)

    # The member may not read the account document: no ceiling we know of, so
    # the cloud decides, and every offered size is shown.
    assert fake.domain_reads == [('tok-legacy', 'dom-old')]
    assert data['capacity']['known'] is False
    assert 'z2.xlarge' in [s['name'] for s in data['sizes']]
    assert data['publicIp'] == {'available': True, 'free': None}


def test_a_suspended_account_cannot_make_machines(client, signed_in, fake, acme, monkeypatch):
    from apps.compute import launch

    original = launch.resolve_account

    def suspended(user):
        account = original(user)
        account.suspended = True
        return account

    monkeypatch.setattr(launch, 'resolve_account', suspended)
    signed_in(account='acme')

    assert client.get('/api/v1/user/vms/create-options').status_code == 403
    response = create(client)
    assert response.status_code == 403
    assert response.json()['error']['code'] == 'account_suspended'
    assert fake.created == []


# --- making it ---------------------------------------------------------------


def test_a_machine_is_made_with_the_users_own_token(client, signed_in, fake, acme):
    signed_in(account='acme', token='tok-acme')

    response = create(client)

    assert response.status_code == 201, response.content
    token, args = fake.created[0]
    assert token == 'tok-acme'
    assert args.pop('user_data').startswith('#cloud-config\n')
    assert args == {
        'name': 'web-1', 'image_id': 'img-ubuntu', 'instance_type': 'z2.large', 'volume_type_id': SSD,
        'disk_gib': 30, 'subnet_id': 'net-1', 'security_group_ids': ['sg-default'], 'key_pair': 'laptop',
        'protect': False,
    }
    assert response.json()['meta']['login'] == 'ubuntu'
    entry = AuditLog.objects.get(action='vm.create')
    assert (entry.resource_id, entry.outcome) == ('vm-new', AuditLog.SUCCESS)


@pytest.mark.parametrize('changes, field', [
    ({'size': 'z4.large'}, 'size'),           # 8 GB: only 6 left
    ({'size': 'z2.xlarge'}, 'size'),          # 4 vCPU: only 3 left
    ({'size': 't2.micro'}, 'size'),           # not offered
    ({'volumeTypeId': HDD}, 'volumeTypeId'),  # not paid for
    ({'diskGiB': 81}, 'diskGiB'),             # 80 GiB left
    ({'imageId': 'img-debian', 'diskGiB': 15}, 'diskGiB'),  # the image needs 20
    ({'imageId': 'img-win'}, 'diskGiB'),     # Windows needs 40
    ({'imageId': 'img-dns'}, 'imageId'),
    ({'subnetId': 'net-other'}, 'subnetId'),
    ({'securityGroupIds': ['sg-elsewhere']}, 'securityGroupIds'),
    ({'name': '1web'}, 'name'),
    ({'name': 'web_1'}, 'name'),
    ({'keyPair': 'nobody'}, 'keyPair'),
    ({'keyPair': None}, 'access'),
    ({'keyPair': None, 'password': 'short1'}, 'password'),
    ({'keyPair': None, 'publicKey': 'not a key'}, 'publicKey'),
])
def test_what_was_not_offered_is_refused(client, signed_in, fake, acme, changes, field):
    signed_in(account='acme')

    response = create(client, **changes)

    assert response.status_code == 400, response.content
    assert response.json()['error']['details']['field'] == field
    assert fake.created == []


def test_a_password_must_be_changed_at_the_first_sign_in(client, signed_in, fake, acme):
    signed_in(account='acme')

    response = create(client, keyPair=None, password='Str0ng-pass"word')

    assert response.status_code == 201
    user_data = fake.created[0][1]['user_data']
    assert user_data.startswith('#cloud-config\n')
    assert 'password: "Str0ng-pass\\"word"' in user_data
    assert 'chpasswd: { expire: true }' in user_data
    # Not written to our own log.
    assert 'Str0ng' not in str(AuditLog.objects.get(action='vm.create').detail)


def _console_password(client, monkeypatch, vm_id='vm-new'):
    monkeypatch.setattr(resources, 'get_vm', lambda token, vm_id: {'id': vm_id, 'name': 'web-1', 'tags': []})
    return client.post(f'/api/v1/user/vms/{vm_id}/console-password', {'name': 'web-1'},
                       content_type='application/json')


def test_a_linux_machine_with_a_key_gets_a_password_for_its_screen(client, signed_in, fake, acme, monkeypatch):
    import subprocess

    from apps.compute.models import ConsolePassword

    signed_in(account='acme')

    response = create(client)

    assert response.status_code == 201, response.content
    assert response.json()['meta']['consolePassword'] is True
    shown = _console_password(client, monkeypatch)
    assert shown.status_code == 200, shown.content
    login, password = shown.json()['data']['login'], shown.json()['data']['password']
    assert login == 'ubuntu' and re.fullmatch(r'([a-z2-9]{4}-){3}[a-z2-9]{4}', password)

    # The machine is given a hash of that very password, and SSH refuses it.
    user_data = fake.created[0][1]['user_data']
    hashed = re.search(r'^password: "(\$6\$([^$]+)\$[^"]+)"$', user_data, re.M)
    again = subprocess.run(['openssl', 'passwd', '-6', '-salt', hashed[2], '-stdin'], input=password,
                           capture_output=True, text=True, check=True).stdout.strip()
    assert again == hashed[1]
    assert 'ssh_pwauth: false' in user_data and 'expire: false' in user_data

    # In the clear nowhere: not in the user-data, the database, the answer or the log.
    assert password not in user_data and password not in response.content.decode()
    assert password not in ConsolePassword.objects.get(vm_id='vm-new').password
    assert AuditLog.objects.filter(action='vm.console_password', resource_id='vm-new').count() == 1
    assert not any(password in str(e.__dict__) for e in AuditLog.objects.all())


@pytest.mark.parametrize('changes', [
    {'keyPair': None, 'password': 'Str0ng-password'},                    # the client's own password
    {'imageId': 'img-win', 'size': 'z2.large', 'keyPair': None},         # Windows has its own
])
def test_no_screen_password_where_there_is_another(client, signed_in, fake, acme, monkeypatch, settings, changes):
    settings.VM_ALLOW_WINDOWS = True
    signed_in(account='acme')

    response = create(client, **{**(WIN if 'imageId' in changes else {}), **changes})

    assert response.status_code == 201, response.content
    assert response.json()['meta']['consolePassword'] is False
    missing = _console_password(client, monkeypatch)
    assert missing.status_code == 404 and missing.json()['error']['code'] == 'no_saved_password'


def test_a_machine_the_cloud_does_not_show_keeps_its_screen_password(client, signed_in, fake, acme, monkeypatch):
    from apps.compute import launch as compute_launch
    from apps.compute.models import ConsolePassword

    ConsolePassword.objects.create(vm_id='vm-other', login='ubuntu', password=compute_launch.seal('abcd-efgh'))
    signed_in(account='acme')

    def refused(token, vm_id):
        raise ZadaraError('forbidden', 'no', 403)

    monkeypatch.setattr(resources, 'get_vm', refused)
    response = client.post('/api/v1/user/vms/vm-other/console-password', {}, content_type='application/json')

    assert response.status_code == 403 and 'abcd' not in response.content.decode()


def test_the_screen_password_goes_with_the_machine(client, signed_in, fake, acme, doomed):
    from apps.compute.models import ConsolePassword

    ConsolePassword.objects.create(vm_id='vm-old', login='ubuntu', password='x')
    signed_in(account='acme')

    assert client.delete('/api/v1/user/vms/vm-old').status_code == 200
    assert not ConsolePassword.objects.exists()


def test_a_pasted_public_key_is_added_to_the_project_first(client, signed_in, fake, acme):
    signed_in(account='acme')
    key = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGq0 me@laptop'

    response = create(client, keyPair=None, publicKey=key)

    assert response.status_code == 201
    assert 'web-1-key' in [k['name'] for k in fake.keys]
    assert fake.created[0][1]['key_pair'] == 'web-1-key'


def test_chosen_groups_are_kept(client, signed_in, fake, acme):
    signed_in(account='acme')

    create(client, securityGroupIds=['sg-web', 'sg-default'])

    assert fake.created[0][1]['security_group_ids'] == ['sg-web', 'sg-default']


def test_a_refusal_from_the_cloud_is_passed_on_and_audited(client, signed_in, fake, acme):
    fake.fail_create = ZadaraError('invalid_request', 'Quota exceeded for cores', 400)
    signed_in(account='acme')

    response = create(client)

    assert response.status_code == 400
    assert response.json()['error']['message'] == 'Quota exceeded for cores'
    assert AuditLog.objects.get(action='vm.create').outcome == AuditLog.FAILURE


# --- public address ----------------------------------------------------------


def test_a_public_address_is_attached_to_the_new_machine(client, signed_in, fake, acme):
    signed_in(account='acme')

    response = create(client, publicIp=True)

    assert response.status_code == 201
    assert response.json()['meta']['publicIp'] == '94.0.0.2'
    assert response.json()['meta']['publicIpStatus'] == 'attached'
    assert fake.attached == [('eip-new', 'port-1')]


def test_an_address_that_could_not_be_attached_is_given_back(client, signed_in, fake, acme):
    fake.fail_attach = True
    signed_in(account='acme')

    response = create(client, publicIp=True)

    # The machine is made; the address is not kept.
    assert response.status_code == 201
    assert response.json()['meta']['publicIpStatus'] == 'failed'
    assert fake.released == ['eip-new']


def test_no_address_beyond_what_was_paid(client, signed_in, fake, acme):
    fake.eips.append({'id': 'eip-2', 'projectId': 'proj-1', 'instanceId': None, 'publicIp': '94.0.0.3'})
    signed_in(account='acme')

    response = create(client, publicIp=True)

    assert response.status_code == 400
    assert response.json()['error']['code'] == 'limit_reached'
    assert fake.created == []


def test_the_create_routes_are_not_taken_for_machine_ids(client, signed_in, fake, acme, monkeypatch):
    seen = []
    monkeypatch.setattr(resources, 'get_vm', lambda token, vm_id: seen.append(vm_id) or {})
    signed_in(account='acme')

    client.get('/api/v1/user/vms/create-options')

    assert seen == []


def test_user_data_goes_to_the_cloud_in_base64(monkeypatch):
    import base64

    sent = {}

    class Resp:
        ok = True
        status_code = 201

        def json(self):
            return {'id': 'vm-1', 'networks': [{'port_id': 'p-1'}]}

    monkeypatch.setattr(cloud, 'request', lambda method, path, token=None, json=None: sent.update(json) or Resp())
    monkeypatch.setattr(cloud, 'invalidate', lambda token: None)

    vm = cloud.create_vm(
        'tok', name='a', image_id='i', instance_type='z2.medium', volume_type_id='v', disk_gib=20,
        subnet_id='n', security_group_ids=['g'], user_data='#cloud-config\npassword: "x"\n', protect=True,
    )

    assert base64.b64decode(sent['user-data']).decode() == '#cloud-config\npassword: "x"\n'
    assert sent['pool'] == 'v' and sent['networks'] == [{'net_id': 'n', 'security_group_ids': ['g']}]
    assert vm['portId'] == 'p-1'
    assert sent['disable_delete'] is True


# --- the machine's own security group ---------------------------------------


@pytest.fixture
def groups(fake, monkeypatch):
    made = {'created': [], 'deleted': [], 'fail': None}

    def create(token, *, name, vpc_id, description, ingress):
        if made['fail']:
            raise made['fail']
        made['created'].append({'name': name, 'vpc_id': vpc_id, 'ingress': ingress})
        return 'sg-new'

    monkeypatch.setattr(cloud, 'create_security_group', create)
    monkeypatch.setattr(cloud, 'delete_security_group', lambda token, gid, quiet=False: made['deleted'].append(gid))
    return made


def test_chosen_ports_get_a_group_of_their_own(client, signed_in, fake, acme, groups):
    signed_in(account='acme')

    response = create(client, openPorts=['https', 'ssh'])

    assert response.status_code == 201, response.content
    group = groups['created'][0]
    assert (group['name'], group['vpc_id']) == ('web-1-access', 'vpc-1')
    assert [(r['from_port'], r['ip_ranges'][0]['cidr_ip']) for r in group['ingress']] == [(22, '0.0.0.0/0'), (443, '0.0.0.0/0')]
    # The default group stays as it was, and the machine is in both.
    assert fake.created[0][1]['security_group_ids'] == ['sg-default', 'sg-new']
    assert AuditLog.objects.get(action='sg.create').resource_id == 'sg-new'


def test_no_ports_no_group(client, signed_in, fake, acme, groups):
    signed_in(account='acme')

    create(client)

    assert groups['created'] == []


def test_the_group_goes_when_the_machine_is_not_made(client, signed_in, fake, acme, groups):
    fake.fail_create = ZadaraError('invalid_request', 'Quota exceeded', 400)
    signed_in(account='acme')

    assert create(client, openPorts=['ssh']).status_code == 400

    assert groups['deleted'] == ['sg-new']


def test_no_machine_without_its_group(client, signed_in, fake, acme, groups):
    groups['fail'] = ZadaraError('forbidden', 'no', 403)
    signed_in(account='acme')

    assert create(client, openPorts=['ssh']).status_code == 403
    assert fake.created == []


@pytest.mark.parametrize('ports', [['telnet'], 'ssh'])
def test_only_known_ports_are_opened(client, signed_in, fake, acme, groups, ports):
    signed_in(account='acme')

    response = create(client, openPorts=ports)

    assert response.status_code == 400
    assert response.json()['error']['details']['field'] == 'openPorts'


def test_a_taken_group_name_is_refused(client, signed_in, fake, acme, groups, monkeypatch):
    taken = [*GROUPS, {'id': 'sg-x', 'name': 'web-1-access', 'vpcId': 'vpc-1', 'ingress': [], 'projectId': 'proj-1'}]
    monkeypatch.setattr(resources, 'list_security_groups', lambda token: [dict(g) for g in taken])
    signed_in(account='acme')

    response = create(client, openPorts=['ssh'])

    assert response.status_code == 400
    assert groups['created'] == []


def test_a_group_whose_rules_failed_is_deleted(monkeypatch):
    calls = []

    class Resp:
        def __init__(self, ok, body=None, status=200):
            self.ok, self.status_code, self._body = ok, status, body

        def json(self):
            return self._body

    def fake_request(method, path, token=None, json=None):
        calls.append((method, path))
        if path.endswith('/set_rules'):
            return Resp(False, {'message': 'bad rule'}, 400)
        return Resp(True, {'id': 'sg-1'})

    monkeypatch.setattr(cloud, 'request', fake_request)
    monkeypatch.setattr(cloud, 'invalidate', lambda token: None)

    with pytest.raises(ZadaraError):
        cloud.create_security_group('t', name='a-access', vpc_id='v', description='d', ingress=[])

    assert calls[-1] == ('DELETE', '/api/v2/vpcs/security-groups/sg-1')


# --- deleting a machine ------------------------------------------------------


@pytest.fixture
def doomed(fake, monkeypatch):
    """vm-old (94.0.0.1, in default and its own web-old-access group) and what
    the cloud did when it was deleted."""
    state = {'vms': {'vm-old'}, 'deleted': [], 'groups_deleted': [], 'detached': [],
             'fail_delete': None, 'fail_group': None, 'stopped': set(), 'actions': [], 'protected': False, 'protection': []}
    groups = [*GROUPS, {'id': 'sg-old', 'name': 'web-old-access', 'vpcId': 'vpc-1', 'ingress': [], 'projectId': 'proj-1'},
              {'id': 'sg-other', 'name': 'web-old-access', 'vpcId': 'vpc-2', 'ingress': [], 'projectId': 'proj-1'}]

    def raw(token, vm_id):
        if vm_id not in state['vms']:
            raise ZadaraError('not_found', 'gone', 404)
        status = 'shutoff' if vm_id in state['stopped'] else 'active'
        return {'id': vm_id, 'name': 'web-old', 'status': status, 'disable_delete': state['protected'],
                'security_groups': [{'id': 'sg-default'}, {'id': 'sg-old'}]}

    def vm_action(token, vm_id, action, force=False):
        state['actions'].append((vm_id, action, force))
        state['stopped'].add(vm_id)

    def delete_vm(token, vm_id):
        if vm_id not in state['stopped']:
            raise ZadaraError('invalid_request', 'Instance must be stopped before removal', 400)
        if state['fail_delete']:
            raise state['fail_delete']
        state['deleted'].append(vm_id)
        state['vms'].discard(vm_id)

    def delete_group(token, gid, quiet=False):
        if state['fail_group']:
            raise state['fail_group']
        state['groups_deleted'].append(gid)

    monkeypatch.setattr(resources, 'get_vm', lambda token, vm_id: {'id': vm_id, 'name': 'web-old', 'tags': []})
    monkeypatch.setattr(resources, 'list_security_groups', lambda token: [dict(g) for g in groups])
    monkeypatch.setattr(cloud, 'get_raw_vm', raw)
    monkeypatch.setattr(cloud, 'delete_vm', delete_vm)
    monkeypatch.setattr(resources, 'vm_action', vm_action)

    def protect(token, vm_id, on):
        state['protection'].append(on)
        state['protected'] = on

    monkeypatch.setattr(cloud, 'set_delete_protection', protect)
    monkeypatch.setattr('apps.compute.launch.DELETE_POLL_SECONDS', 0)
    monkeypatch.setattr(cloud, 'detach_elastic_ip', lambda token, eid: state['detached'].append(eid))
    monkeypatch.setattr(cloud, 'delete_security_group', delete_group)
    return state


def test_a_deleted_machine_takes_its_address_and_group_with_it(client, signed_in, fake, acme, doomed):
    signed_in(account='acme')

    response = client.delete('/api/v1/user/vms/vm-old')

    assert response.status_code == 200, response.content
    data = response.json()['data']
    # Running: powered off first, as the cloud deletes only a stopped machine.
    assert doomed['actions'] == [('vm-old', 'stop', True)]
    assert doomed['deleted'] == ['vm-old']
    assert fake.released == ['eip-old'] and data['releasedIps'] == ['94.0.0.1']
    # Only its own group, not the default nor a namesake in another VPC.
    assert doomed['groups_deleted'] == ['sg-old']
    assert data['leftovers'] == []
    assert AuditLog.objects.get(action='vm.delete').outcome == AuditLog.SUCCESS


def test_what_could_not_be_tidied_is_reported_not_raised(client, signed_in, fake, acme, doomed):
    doomed['fail_group'] = ZadaraError('conflict', 'in use', 409)
    signed_in(account='acme')

    response = client.delete('/api/v1/user/vms/vm-old')

    assert response.status_code == 200, response.content
    assert response.json()['data']['leftovers'] == [{'type': 'security_group', 'id': 'sg-old', 'name': 'web-old-access'}]


def test_a_refused_delete_keeps_everything(client, signed_in, fake, acme, doomed):
    doomed['fail_delete'] = ZadaraError('forbidden', 'protected', 403)
    signed_in(account='acme')

    response = client.delete('/api/v1/user/vms/vm-old')

    assert response.status_code == 403
    assert fake.released == [] and doomed['groups_deleted'] == []
    assert AuditLog.objects.get(action='vm.delete').outcome == AuditLog.FAILURE


def test_the_clouds_own_machine_cannot_be_deleted(client, signed_in, fake, acme, doomed, monkeypatch):
    from apps.accounts import system_resources

    monkeypatch.setattr(system_resources, 'is_system_vm', lambda vm: True)
    signed_in(account='acme')

    response = client.delete('/api/v1/user/vms/vm-old')

    assert response.status_code == 404
    assert doomed['deleted'] == []


def test_a_machine_slow_to_go_has_its_address_detached_first(fake, doomed, monkeypatch):
    from apps.compute import launch

    monkeypatch.setattr(cloud, 'delete_vm', lambda token, vm_id: doomed['deleted'].append(vm_id))  # stays listed
    doomed['stopped'].add('vm-old')

    result = launch.remove_vm('t', 'vm-old', timeout=0)

    assert result['gone'] is False
    assert doomed['detached'] == ['eip-old'] and fake.released == ['eip-old']


def test_a_machine_that_will_not_stop_is_not_deleted(fake, doomed, monkeypatch):
    from apps.compute import launch

    monkeypatch.setattr(resources, 'vm_action', lambda *a, **k: None)  # never stops

    with pytest.raises(ZadaraError) as err:
        launch.remove_vm('t', 'vm-old', stop_timeout=0)

    assert err.value.code == 'conflict'
    assert doomed['deleted'] == [] and fake.released == []


def test_a_protected_machine_is_kept_unless_the_protection_is_taken_off(client, signed_in, fake, acme, doomed):
    doomed['protected'] = True
    signed_in(account='acme')

    response = client.delete('/api/v1/user/vms/vm-old', {}, content_type='application/json')

    assert response.status_code == 409
    assert response.json()['error']['code'] == 'protected'
    assert doomed['deleted'] == [] and doomed['actions'] == [] and doomed['protection'] == []


def test_taking_the_protection_off_in_the_confirmation_deletes_it(client, signed_in, fake, acme, doomed):
    doomed['protected'] = True
    signed_in(account='acme')

    response = client.delete('/api/v1/user/vms/vm-old', {'removeProtection': True}, content_type='application/json')

    assert response.status_code == 200, response.content
    assert doomed['protection'] == [False]
    assert doomed['deleted'] == ['vm-old']
    assert AuditLog.objects.get(action='vm.delete').detail['unprotected'] is True


def test_a_machine_not_deleted_after_all_stays_protected(fake, doomed, monkeypatch):
    from apps.compute import launch

    doomed['protected'] = True
    monkeypatch.setattr(resources, 'vm_action', lambda *a, **k: None)  # never stops

    with pytest.raises(ZadaraError):
        launch.remove_vm('t', 'vm-old', unprotect=True, stop_timeout=0)

    assert doomed['protection'] == [False, True]


def test_a_machine_can_be_made_protected_from_deletion(client, signed_in, fake, acme):
    signed_in(account='acme')

    response = create(client, deleteProtection=True)

    assert response.status_code == 201, response.content
    assert fake.created[0][1]['protect'] is True
    assert create(client, name='web-2').status_code == 201
    assert fake.created[1][1]['protect'] is False


# --- Windows -----------------------------------------------------------------

RSA_KEY = 'ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQC7 me@laptop'
WIN = {'imageId': 'img-win', 'size': 'z2.large', 'diskGiB': 40, 'keyPair': None}


def _rsa_pair():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                            serialization.NoEncryption()).decode()
    public = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
    return key, pem, f'{public.decode()} win-1-key'


def _project_key(**fields):
    from apps.compute import launch as compute_launch
    from apps.compute.models import ProjectKey

    key, pem, public = _rsa_pair()
    made = ProjectKey.objects.create(**{'project_id': 'proj-1', 'key_name': 'opencloud-windows', 'key_id': 'kp-w',
                                        'public_key': public, 'private_key': compute_launch.seal(pem), **fields})
    return made, key


def test_windows_is_offered_with_its_login_and_minimum_size(client, signed_in, fake, acme):
    signed_in(account='acme')

    win = next(i for i in offer(client)['images'] if i['id'] == 'img-win')

    assert (win['login'], win['minVcpus'], win['minRamMB']) == ('Administrator', 2, 4096)


def test_the_first_windows_machine_makes_the_projects_key(client, signed_in, fake, acme):
    from apps.compute.models import MachineKey, ProjectKey

    signed_in(account='acme')

    response = create(client, **WIN)

    assert response.status_code == 201, response.content
    args = fake.created[0][1]
    assert args['key_pair'] == 'opencloud-windows' and args['user_data'] is None
    assert response.json()['meta']['login'] == 'Administrator'
    kept = ProjectKey.objects.get(project_id='proj-1')
    assert kept.public_key.startswith('ssh-rsa ') and kept.private_key and 'PRIVATE KEY' not in kept.private_key
    assert MachineKey.objects.get(vm_id='vm-new').project_key == kept
    assert AuditLog.objects.filter(action='keypair.create', resource_name='opencloud-windows').count() == 1


def test_later_windows_machines_reuse_the_projects_key(client, signed_in, fake, acme):
    from apps.compute.models import ProjectKey

    kept, _ = _project_key()
    fake.keys.append({'name': 'opencloud-windows', 'fingerprint': 'w', 'publicKey': kept.public_key})
    signed_in(account='acme')

    response = create(client, **WIN)

    assert response.status_code == 201, response.content
    assert fake.created[0][1]['key_pair'] == 'opencloud-windows'
    assert [k['name'] for k in fake.keys].count('opencloud-windows') == 1
    assert ProjectKey.objects.count() == 1
    assert not AuditLog.objects.filter(action='keypair.create').exists()


def test_the_windows_key_is_not_a_choice_for_linux(client, signed_in, fake, acme):
    """Its private half stays on the server: a Linux machine made with it
    could not be entered."""
    kept, _ = _project_key()
    fake.keys.append({'name': 'opencloud-windows', 'fingerprint': 'w', 'publicKey': kept.public_key})
    signed_in(account='acme')

    assert [k['name'] for k in offer(client)['keyPairs']] == ['laptop']

    # A page opened before this change can still name it.
    response = create(client, keyPair='opencloud-windows')
    assert response.status_code == 400
    assert not fake.created


def test_the_clients_own_key_under_the_windows_name_is_still_offered(client, signed_in, fake, acme):
    fake.keys.append({'name': 'opencloud-windows', 'fingerprint': 'x', 'publicKey': RSA_KEY})
    signed_in(account='acme')

    assert [k['name'] for k in offer(client)['keyPairs']] == ['laptop', 'opencloud-windows']


def test_a_projects_key_deleted_in_the_console_is_put_back(client, signed_in, fake, acme):
    kept, _ = _project_key()
    signed_in(account='acme')

    response = create(client, **WIN)

    assert response.status_code == 201, response.content
    assert any(k['name'] == 'opencloud-windows' for k in fake.keys)
    assert fake.created[0][1]['key_pair'] == 'opencloud-windows'


def test_a_key_of_someone_elses_under_the_name_is_left_alone(client, signed_in, fake, acme):
    from apps.compute.models import ProjectKey

    fake.keys.append({'name': 'opencloud-windows', 'fingerprint': 'x', 'publicKey': RSA_KEY})
    signed_in(account='acme')

    response = create(client, **WIN)

    assert response.status_code == 201, response.content
    assert fake.created[0][1]['key_pair'] == 'opencloud-windows-2'
    assert ProjectKey.objects.get().key_name == 'opencloud-windows-2'


@pytest.mark.parametrize('changes', [
    {'keyPair': 'laptop'},
    {'password': 'Q7x!Secret-123'},
    {'publicKey': RSA_KEY, 'privateKey': 'whatever'},
])
def test_a_windows_machine_ignores_any_access_an_older_page_sends(client, signed_in, fake, acme, changes):
    signed_in(account='acme')

    response = create(client, **{**WIN, **changes})

    assert response.status_code == 201, response.content
    args = fake.created[0][1]
    assert args['key_pair'] == 'opencloud-windows' and args['user_data'] is None
    assert [k['name'] for k in fake.keys] == ['laptop', 'opencloud-windows']


def test_windows_needs_its_minimum_size(client, signed_in, fake, acme):
    signed_in(account='acme')

    response = create(client, **{**WIN, 'size': 'z2.medium'})

    assert response.status_code == 400
    assert response.json()['error']['details']['field'] == 'size'
    assert fake.created == []


def test_a_key_the_cloud_refuses_makes_no_machine(client, signed_in, fake, acme, monkeypatch):
    def refuse(token, name, public_key):
        raise ZadaraError('forbidden', 'no', 403)

    monkeypatch.setattr(cloud, 'import_key_pair', refuse)
    signed_in(account='acme')

    response = create(client, **WIN)

    assert response.status_code == 403
    assert fake.created == []
    assert AuditLog.objects.get(action='keypair.create').outcome == AuditLog.FAILURE


def test_rdp_is_opened_in_the_machines_own_group(client, signed_in, fake, acme, groups):
    signed_in(account='acme')

    response = create(client, **WIN, openPorts=['rdp', 'https'])

    assert response.status_code == 201, response.content
    assert [r['from_port'] for r in groups['created'][0]['ingress']] == [3389, 443]


def test_the_encrypted_password_is_handed_over_as_is(client, signed_in, fake, acme, monkeypatch):
    monkeypatch.setattr(resources, 'get_vm', lambda token, vm_id: {'id': vm_id, 'name': 'win-1', 'tags': []})
    monkeypatch.setattr(cloud, 'get_password_data', lambda token, vm_id: 'c2VjcmV0')
    signed_in(account='acme')

    response = client.post('/api/v1/user/vms/vm-win/password-data', {'name': 'win-1'}, content_type='application/json')

    assert response.status_code == 200, response.content
    assert response.json()['data'] == {'passwordData': 'c2VjcmV0'}
    entry = AuditLog.objects.get(action='vm.password_data')
    assert entry.detail == {'ready': True} and 'c2VjcmV0' not in str(entry.__dict__)


@pytest.mark.parametrize('body, expected', [
    ({'password_data': ' c2VjcmV0\n'}, 'c2VjcmV0'),
    ({'passwordData': 'c2VjcmV0'}, 'c2VjcmV0'),
    ({'password_data': ''}, None),
    (None, None),
])
def test_the_password_data_is_read_from_the_clouds_answer(monkeypatch, body, expected):
    monkeypatch.setattr(cloud, '_write', lambda *a, **k: body)

    assert cloud.get_password_data('t', 'vm-1') == expected


def test_a_key_pair_says_whether_it_is_rsa():
    assert cloud._is_rsa({'public_key': RSA_KEY}) is True
    assert cloud._is_rsa({'public_key': 'ssh-ed25519 AAAA me'}) is False
    assert cloud._is_rsa({}) is None


# --- a key made for a Linux machine ------------------------------------------

def test_a_new_key_takes_a_free_name_when_the_default_is_taken(client, signed_in, fake, acme):
    fake.keys = [{'name': 'web-1-key', 'fingerprint': 'aa', 'rsa': True}]
    signed_in(account='acme')

    response = create(client, keyPair=None, publicKey=RSA_KEY)

    assert response.status_code == 201, response.content
    assert fake.created[0][1]['key_pair'] == 'web-1-key-2'


def test_a_retry_reuses_the_key_the_failed_attempt_added(client, signed_in, fake, acme):
    fake.keys = [{'name': 'web-key', 'fingerprint': 'aa', 'rsa': True, 'publicKey': f'{RSA_KEY} other-comment'}]
    signed_in(account='acme')

    response = create(client, keyPair=None, publicKey=RSA_KEY, keyName='web-key')

    assert response.status_code == 201, response.content
    assert fake.created[0][1]['key_pair'] == 'web-key'
    assert [k['name'] for k in fake.keys] == ['web-key']


def test_a_different_key_under_a_taken_name_is_refused(client, signed_in, fake, acme):
    fake.keys = [{'name': 'web-key', 'fingerprint': 'aa', 'rsa': True, 'publicKey': 'ssh-rsa AAAAother me'}]
    signed_in(account='acme')

    response = create(client, keyPair=None, publicKey=RSA_KEY, keyName='web-key')

    assert response.status_code == 400
    assert response.json()['error']['details']['field'] == 'keyName'


# --- the Windows password shown again; which key goes with a machine ---------

def _encrypted(key, text=b'Pa55-word!'):
    import base64

    from cryptography.hazmat.primitives.asymmetric import padding

    return base64.b64encode(key.public_key().encrypt(text, padding.PKCS1v15())).decode()


def _password(client, monkeypatch, data):
    monkeypatch.setattr(resources, 'get_vm', lambda token, vm_id: {'id': vm_id, 'name': 'win-1', 'tags': []})
    monkeypatch.setattr(cloud, 'get_password_data', lambda token, vm_id: data)
    return client.post('/api/v1/user/vms/vm-win/password', {'name': 'win-1'}, content_type='application/json')


def test_the_projects_key_shows_the_windows_password(client, signed_in, fake, acme, monkeypatch):
    from apps.compute.models import MachineKey

    kept, key = _project_key()
    MachineKey.objects.create(vm_id='vm-win', key_name=kept.key_name, project_key=kept)
    signed_in(account='acme')

    response = _password(client, monkeypatch, _encrypted(key))

    assert response.status_code == 200, response.content
    assert response.json()['data'] == {'password': 'Pa55-word!'}
    entry = AuditLog.objects.get(action='vm.password')
    assert entry.detail == {'ready': True} and 'Pa55' not in str(entry.__dict__)


def test_an_older_machines_own_kept_key_still_shows_its_password(client, signed_in, fake, acme, monkeypatch):
    from apps.compute import launch as compute_launch
    from apps.compute.models import MachineKey

    key, pem, _ = _rsa_pair()
    MachineKey.objects.create(vm_id='vm-win', key_name='win-1-key', private_key=compute_launch.seal(pem))
    signed_in(account='acme')

    response = _password(client, monkeypatch, _encrypted(key))

    assert response.status_code == 200, response.content
    assert response.json()['data'] == {'password': 'Pa55-word!'}


def test_no_kept_key_sends_the_client_to_the_key_file(client, signed_in, fake, acme, monkeypatch):
    signed_in(account='acme')

    response = _password(client, monkeypatch, 'c2VjcmV0')

    assert response.status_code == 404
    assert response.json()['error']['code'] == 'no_saved_key'


@pytest.mark.parametrize('others, deleted', [
    ([], ['web-old-key']),
    ([{'id': 'vm-2', 'keyPair': 'web-old-key'}], []),      # another machine still signs in with it
])
def test_the_machines_own_key_goes_with_it(client, signed_in, fake, acme, doomed, monkeypatch, others, deleted):
    from apps.compute.models import MachineKey

    MachineKey.objects.create(vm_id='vm-old', key_name='web-old-key', key_id='kp-1')
    gone = []
    monkeypatch.setattr(resources, 'list_vms', lambda token: [{'id': 'vm-old', 'keyPair': 'web-old-key'}, *others])
    monkeypatch.setattr(cloud, 'delete_key_pair', lambda token, key_id, name: gone.append((key_id, name)))
    signed_in(account='acme')

    response = client.delete('/api/v1/user/vms/vm-old')

    assert response.status_code == 200, response.content
    assert response.json()['data']['deletedKeys'] == deleted
    assert gone == ([('kp-1', 'web-old-key')] if deleted else [])
    assert not MachineKey.objects.filter(vm_id='vm-old').exists()


def test_the_projects_windows_key_stays_when_its_last_machine_goes(client, signed_in, fake, acme, doomed,
                                                                   monkeypatch):
    from apps.compute.models import MachineKey, ProjectKey

    kept, _ = _project_key()
    MachineKey.objects.create(vm_id='vm-old', key_name=kept.key_name, project_key=kept)
    gone = []
    monkeypatch.setattr(resources, 'list_vms', lambda token: [{'id': 'vm-old', 'keyPair': kept.key_name}])
    monkeypatch.setattr(cloud, 'delete_key_pair', lambda token, key_id, name: gone.append(name))
    signed_in(account='acme')

    response = client.delete('/api/v1/user/vms/vm-old')

    assert response.status_code == 200, response.content
    assert response.json()['data']['deletedKeys'] == [] and gone == []
    assert ProjectKey.objects.filter(pk=kept.pk).exists()
    assert not MachineKey.objects.filter(vm_id='vm-old').exists()
