"""
Creating an approved client's account in the cloud, and keeping its quotas.

What must not happen:
  * an account created twice, or someone else's account adopted, on a retry;
  * quotas that leave a paid resource uncapped, give capacity on a volume type
    nobody paid for, or charge the cloud's own DNS machine to the client;
  * the cloud's own machines on the client's bill.

The cloud is a fake standing in for `apps.integrations.zadara` at its edge.
"""

import json

import pytest
from django.core import mail

from apps.billing import collector
from apps.integrations.zadara import identity, resources, service
from apps.integrations.zadara import password as zadara_password
from apps.integrations.zadara import provisioning as cloud
from apps.integrations.zadara.exceptions import ZadaraError
from apps.orders import provisioning, review, services
from apps.orders.models import Order
from apps.platform_admin.models import OPS
from apps.signup.models import Applicant
from conftest import paylov_record

PACKAGE = {
    'lines': [
        {'resource': 'vcpu', 'quantity': 4},
        {'resource': 'ram_gb', 'quantity': 8},
        {'resource': 'ssd_gb', 'quantity': 100},
        {'resource': 'elastic_ip', 'quantity': 2},
    ],
    'months': 1,
}

QUOTA_NAMES = {
    'cores', 'ram_mb', 'instances', 'images', 'snapshots',
    'volume_megabytes_vt-ssd', 'volume_megabytes_vt-hdd', 'volume_megabytes_vt-other',
    'volumes_vt-ssd', 'elastic_ips',
}


def dns_vm(project_id, vm_id='dns-1'):
    """As `normalize_vm` returns the cloud's DNS machine (shape seen live)."""
    return {
        'id': vm_id, 'name': 'vpc-dns', 'status': 'active', 'vcpus': 1, 'ramMB': 2048,
        'instanceType': 'msit.VPC_DNS', 'tags': ['system:managed_by_VPC', 'system:os_family_linux'],
        'projectId': project_id,
    }


def dns_disk(project_id, vm_id='dns-1', type_id='vt-other'):
    return {'id': f'disk-{vm_id}', 'sizeGiB': 4, 'attachedToId': vm_id, 'volumeTypeId': type_id, 'media': 'SSD',
            'projectId': project_id}


class FakeCloud:
    def __init__(self):
        self.domains = {}        # id -> {id, name, description}
        self.projects = {}       # id -> {id, name, domain_id}
        self.vpc_projects = set()
        self.users = {}          # id -> {id, name, domain_id, email}
        self.quotas = {}         # domain_id -> limits
        self.calls = []
        self.vms = []
        self.volumes = []
        self.fail = {}           # call name -> ZadaraError to raise once
        self.reset_requests = []

    def _maybe_fail(self, name):
        err = self.fail.pop(name, None)
        if err:
            raise err

    def install(self, monkeypatch):
        monkeypatch.setattr(cloud, 'provisioner_token', lambda force=False: 'prov-token')
        monkeypatch.setattr(cloud, 'is_configured', lambda: True)
        monkeypatch.setattr(cloud, 'find_domain', self.find_domain)
        monkeypatch.setattr(cloud, 'create_domain', self.create_domain)
        monkeypatch.setattr(cloud, 'find_project', self.find_project)
        monkeypatch.setattr(cloud, 'create_project', self.create_project)
        monkeypatch.setattr(cloud, 'is_vpc_project', lambda token, pid: pid in self.vpc_projects)
        monkeypatch.setattr(cloud, 'enable_vpc', self.enable_vpc)
        monkeypatch.setattr(cloud, 'find_user', self.find_user)
        monkeypatch.setattr(cloud, 'set_strato_policies', self.set_strato)
        monkeypatch.setattr(cloud, 'set_aws_policies', self.set_aws)
        monkeypatch.setattr(cloud, 'domain_quota_names', lambda token, did: set(QUOTA_NAMES))
        monkeypatch.setattr(cloud, 'set_domain_quotas', self.set_quotas)
        monkeypatch.setattr(identity, 'create_user', self.create_user)
        monkeypatch.setattr(identity, 'grant_project_role', self.grant_role)
        monkeypatch.setattr(resources, 'list_vms', lambda token, **kw: list(self.vms))
        monkeypatch.setattr(resources, 'list_volumes', lambda token, **kw: list(self.volumes))
        monkeypatch.setattr(
            service, 'list_domain_projects',
            lambda did: {pid: p['name'] for pid, p in self.projects.items() if p['domain_id'] == did},
        )
        monkeypatch.setattr(zadara_password, 'request_reset', self.request_reset)
        return self

    def find_domain(self, token, name):
        return next((d for d in self.domains.values() if d['name'] == name), None)

    def create_domain(self, token, name, description):
        self._maybe_fail('create_domain')
        self.calls.append(('create_domain', name, description))
        did = f'dom-{len(self.domains) + 1}'
        self.domains[did] = {'id': did, 'name': name, 'description': description}
        return dict(self.domains[did])

    def find_project(self, token, domain_id, name):
        return next((p for p in self.projects.values() if p['domain_id'] == domain_id and p['name'] == name), None)

    def create_project(self, token, domain_id, name, description=''):
        self.calls.append(('create_project', domain_id, name))
        pid = f'proj-{len(self.projects) + 1}'
        self.projects[pid] = {'id': pid, 'name': name, 'domain_id': domain_id}
        return dict(self.projects[pid])

    def enable_vpc(self, token, project_id, pool_id):
        self.calls.append(('enable_vpc', project_id, pool_id))
        self.vpc_projects.add(project_id)
        return {}

    def find_user(self, token, domain_id, name):
        return next((u for u in self.users.values() if u['domain_id'] == domain_id and u['name'] == name), None)

    def create_user(self, token, domain_id, name, email, password, must_change_password=True, project_id=''):
        self._maybe_fail('create_user')
        self.calls.append(('create_user', domain_id, name, email, must_change_password))
        assert len(password) >= 16
        uid = f'user-{len(self.users) + 1}'
        self.users[uid] = {'id': uid, 'name': name, 'domain_id': domain_id, 'email': email}
        return {}

    def set_strato(self, token, user_id, project_id, policy_ids):
        self.calls.append(('strato', user_id, project_id, tuple(policy_ids)))

    def set_aws(self, token, user_id, project_id, policy_ids):
        self.calls.append(('aws', user_id, project_id, tuple(policy_ids)))

    def grant_role(self, token, project_id, user_id, role='_member_'):
        self.calls.append(('role', project_id, user_id, role))

    def set_quotas(self, token, domain_id, limits):
        self._maybe_fail('set_quotas')
        self.calls.append(('quotas', domain_id))
        self.quotas[domain_id] = dict(limits)

    def request_reset(self, account, username, email, url_template):
        self._maybe_fail('request_reset')
        self.reset_requests.append((account, username, email))

    def named(self, name):
        return [c for c in self.calls if c[0] == name]


@pytest.fixture
def fake_cloud(monkeypatch):
    return FakeCloud().install(monkeypatch)


@pytest.fixture
def approved(db):
    applicant = Applicant.objects.create(email='client@acme.uz', account_name='acme')
    order = services.create_order(
        10_000_00, email=applicant.email, applicant=applicant, account_name='acme', items=PACKAGE
    )
    Order.objects.filter(pk=order.pk).update(status=Order.APPROVED)
    order.refresh_from_db()
    return order


# --- the happy path -----------------------------------------------------------


def test_an_approved_order_becomes_an_account(fake_cloud, approved):
    order = provisioning.provision(approved.pk)

    assert order.status == Order.ACTIVE
    assert order.provisioned_at is not None
    [(_, name, description)] = fake_cloud.named('create_domain')
    assert name == 'acme'
    assert description == f'opencloud-order:{order.pk}'
    assert fake_cloud.named('create_project') == [('create_project', order.zadara_domain_id, 'acme')]
    assert fake_cloud.named('enable_vpc') == [('enable_vpc', order.zadara_project_id, 'pool-1')]
    assert fake_cloud.named('create_user') == [
        ('create_user', order.zadara_domain_id, 'acme-admin', 'client@acme.uz', True)
    ]
    assert order.zadara_username == 'acme-admin'


def test_the_client_gets_the_roles_given_by_hand(fake_cloud, approved):
    # tenant_admin, so the client manages their own users; the cloud refuses
    # it the account's quotas, so the prepaid limits still hold.
    order = provisioning.provision(approved.pk)

    roles = [call[3] for call in fake_cloud.named('role')]
    assert roles == ['tenant_admin', '_member_']
    assert fake_cloud.named('strato') == [('strato', order.zadara_user_id, order.zadara_project_id, ('strato-1',))]
    assert fake_cloud.named('aws') == [('aws', order.zadara_user_id, order.zadara_project_id, ('aws-1',))]


def test_the_client_sets_their_own_password_through_a_reset_link(fake_cloud, approved):
    provisioning.provision(approved.pk)

    assert fake_cloud.reset_requests == [('acme', 'acme-admin', 'client@acme.uz')]
    [ready] = [m for m in mail.outbox if 'готов' in m.subject]
    assert 'acme-admin' in ready.body
    assert 'Сброс пароля' in ready.body


def test_a_reset_link_that_fails_does_not_undo_the_account(fake_cloud, approved):
    fake_cloud.fail['request_reset'] = ZadaraError('upstream_error', 'mail down')

    order = provisioning.provision(approved.pk)

    assert order.status == Order.ACTIVE
    [ready] = [m for m in mail.outbox if 'готов' in m.subject]
    assert 'Забыли пароль' in ready.body


# --- quotas -------------------------------------------------------------------


def test_quotas_are_the_package_plus_room_for_the_dns_machine(fake_cloud, approved):
    order = provisioning.provision(approved.pk)

    limits = fake_cloud.quotas[order.zadara_domain_id]
    assert limits['cores'] == 4 + 1
    assert limits['ram_mb'] == 8 * 1024 + 2048
    assert limits['instances'] == 4 + 1
    # Paid SSD on the SSD type, plus the estimated DNS disk until it can be measured.
    assert limits['volume_megabytes_vt-ssd'] == 100 * 1024 + 4 * 1024
    # Nothing on types nobody paid for.
    assert limits['volume_megabytes_vt-hdd'] == 0
    assert limits['volume_megabytes_vt-other'] == 0
    assert limits['elastic_ips'] == 2
    assert order.quota_limits == limits


def test_a_dns_machine_already_running_is_measured_not_estimated(fake_cloud, approved, monkeypatch):
    # The project id the fake will hand out first.
    fake_cloud.vms = [dns_vm('proj-1'), {'id': 'client-vm', 'vcpus': 8, 'ramMB': 8192, 'projectId': 'proj-1',
                                         'tags': [], 'instanceType': 'z4.large'}]
    fake_cloud.volumes = [dns_disk('proj-1')]

    order = provisioning.provision(approved.pk)

    limits = fake_cloud.quotas[order.zadara_domain_id]
    assert limits['cores'] == 4 + 1          # the client's own machine is theirs to fit, not overhead
    assert limits['volume_megabytes_vt-other'] == 4 * 1024
    assert limits['volume_megabytes_vt-ssd'] == 100 * 1024


def test_elastic_ips_are_capped_even_when_none_were_bought(fake_cloud, db):
    order = services.create_order(
        1_00, email='c@x.uz', account_name='noip',
        items={'lines': [{'resource': 'vcpu', 'quantity': 1}, {'resource': 'ram_gb', 'quantity': 1},
                         {'resource': 'hdd_gb', 'quantity': 10}]},
    )
    Order.objects.filter(pk=order.pk).update(status=Order.APPROVED)

    order = provisioning.provision(order.pk)

    assert fake_cloud.quotas[order.zadara_domain_id]['elastic_ips'] == 0


def test_without_an_elastic_ip_quota_the_rest_is_still_capped(fake_cloud, approved, settings):
    # This cloud has no Elastic IP quota: the key stays empty, the account is
    # created, and everything else is capped as before.
    settings.ZADARA_QUOTA_KEY_ELASTIC_IP = ''

    order = provisioning.provision(approved.pk)

    assert order.status == Order.ACTIVE
    limits = fake_cloud.quotas[order.zadara_domain_id]
    assert 'elastic_ips' not in limits
    assert limits['cores'] == 4 + 1
    assert limits['volume_megabytes_vt-hdd'] == 0


# --- Elastic IPs, watched where they cannot be capped -------------------------


def eip(project_id, n):
    return {'id': f'eip-{project_id}-{n}', 'publicIp': f'203.0.113.{n}', 'projectId': project_id}


@pytest.fixture
def active(fake_cloud, approved, settings, monkeypatch):
    settings.ZADARA_QUOTA_KEY_ELASTIC_IP = ''
    fake_cloud.elastic_ips = []
    monkeypatch.setattr(service, 'get_service_token', lambda force=False: 'svc-token')
    monkeypatch.setattr(resources, 'list_elastic_ips', lambda token: list(fake_cloud.elastic_ips))
    order = provisioning.provision(approved.pk)
    mail.outbox.clear()
    return order


def over_notices():
    return [m for m in mail.outbox if 'Elastic IP' in m.subject]


def test_elastic_ips_within_the_paid_number_raise_nothing(fake_cloud, active):
    pid = active.zadara_project_id
    fake_cloud.elastic_ips = [eip(pid, 1), eip(pid, 2), eip('someone-else', 3)]

    result = provisioning.sync_quotas()

    active.refresh_from_db()
    assert active.elastic_ips_used == 2
    assert result['elastic_ips_over'] == 0
    assert over_notices() == []


def test_more_elastic_ips_than_paid_tells_the_operators_once(fake_cloud, active, caplog):
    pid = active.zadara_project_id
    fake_cloud.elastic_ips = [eip(pid, n) for n in range(1, 4)]   # 3 held, 2 paid

    with caplog.at_level('WARNING', logger='payments'):
        assert provisioning.sync_quotas()['elastic_ips_over'] == 1
    assert '3 Elastic IPs held, 2 paid for' in caplog.text
    [notice] = over_notices()
    assert notice.to == ['ops@opencloud.test']
    assert 'используется 3, оплачено 2' in notice.body

    # Next run, nothing new: still reported in the log, not mailed again.
    provisioning.sync_quotas()
    assert len(over_notices()) == 1

    # One more on top: mailed again.
    fake_cloud.elastic_ips.append(eip(pid, 4))
    provisioning.sync_quotas()
    assert len(over_notices()) == 2
    active.refresh_from_db()
    assert active.elastic_ips_used == 4


def test_an_unreadable_elastic_ip_list_is_not_read_as_none_held(fake_cloud, active, monkeypatch):
    pid = active.zadara_project_id
    fake_cloud.elastic_ips = [eip(pid, n) for n in range(1, 4)]
    provisioning.sync_quotas()

    def down(token):
        raise ZadaraError('upstream_error', 'down')

    monkeypatch.setattr(resources, 'list_elastic_ips', down)
    result = provisioning.sync_quotas()

    active.refresh_from_db()
    assert active.elastic_ips_used == 3
    assert result['failed'] == 0


@pytest.mark.urls('config.urls_admin')
def test_the_operator_sees_paid_and_held_elastic_ips(fake_cloud, active, client, platform_client):
    fake_cloud.elastic_ips = [eip(active.zadara_project_id, 1)]
    provisioning.sync_quotas()
    platform_client(role=OPS)

    response = client.get(f'/api/v1/platform/orders/{active.pk}')

    assert response.status_code == 200
    assert response.json()['data']['provisioning']['elasticIps'] == {'paid': 2, 'used': 1}


def test_sync_follows_the_dns_machines_as_vpcs_are_added(fake_cloud, approved):
    order = provisioning.provision(approved.pk)
    pid = order.zadara_project_id

    # The client created a second VPC: two DNS machines now.
    fake_cloud.vms = [dns_vm(pid, 'dns-1'), dns_vm(pid, 'dns-2')]
    fake_cloud.volumes = [dns_disk(pid, 'dns-1'), dns_disk(pid, 'dns-2')]
    provisioning.sync_quotas()

    limits = fake_cloud.quotas[order.zadara_domain_id]
    assert limits['cores'] == 4 + 2
    assert limits['ram_mb'] == 8 * 1024 + 2 * 2048
    assert limits['volume_megabytes_vt-other'] == 2 * 4 * 1024
    assert limits['volume_megabytes_vt-ssd'] == 100 * 1024


def test_sync_writes_nothing_when_nothing_changed(fake_cloud, approved):
    order = provisioning.provision(approved.pk)
    pid = order.zadara_project_id
    fake_cloud.vms = [dns_vm(pid)]
    fake_cloud.volumes = [dns_disk(pid)]
    provisioning.sync_quotas()
    writes = len(fake_cloud.named('quotas'))

    provisioning.sync_quotas()

    assert len(fake_cloud.named('quotas')) == writes


# --- retries and safety -------------------------------------------------------


def test_a_failed_step_is_resumed_without_recreating_what_exists(fake_cloud, approved):
    fake_cloud.fail['create_user'] = ZadaraError('upstream_error', 'cloud hiccup')

    first = provisioning.provision(approved.pk)
    assert first.status == Order.PROVISION_FAILED
    assert first.provision_error.startswith('user:')
    assert any('Не удалось создать аккаунт' in m.subject for m in mail.outbox)

    second = provisioning.provision(approved.pk)

    assert second.status == Order.ACTIVE
    assert len(fake_cloud.named('create_domain')) == 1
    assert len(fake_cloud.named('create_project')) == 1
    assert len(fake_cloud.named('create_user')) == 1


def test_an_account_this_order_created_is_adopted_after_a_crash(fake_cloud, approved):
    # Created on a previous attempt that died before saving the id.
    fake_cloud.domains['dom-9'] = {'id': 'dom-9', 'name': 'acme', 'description': f'opencloud-order:{approved.pk}'}

    order = provisioning.provision(approved.pk)

    assert order.status == Order.ACTIVE
    assert order.zadara_domain_id == 'dom-9'
    assert fake_cloud.named('create_domain') == []


def test_someone_elses_account_with_the_same_name_is_never_adopted(fake_cloud, approved):
    fake_cloud.domains['dom-9'] = {'id': 'dom-9', 'name': 'acme', 'description': 'a real customer'}

    order = provisioning.provision(approved.pk)

    assert order.status == Order.PROVISION_FAILED
    assert 'account_name_taken' in order.provision_error
    assert order.zadara_domain_id == ''
    assert [c for c in fake_cloud.calls if c[0] != 'create_domain'] == []


@pytest.mark.parametrize('status', [Order.PAID, Order.REJECTED, Order.ACTIVE, Order.PROVISIONING])
def test_only_an_approved_or_failed_order_is_provisioned(fake_cloud, approved, status):
    Order.objects.filter(pk=approved.pk).update(status=status)

    assert provisioning.provision(approved.pk) is None
    assert fake_cloud.calls == []


# --- approval hands over to the worker; the panel retries ----------------------


@pytest.mark.urls('config.urls_admin')
def test_approval_queues_the_account_creation(client, platform_client, db, monkeypatch,
                                              django_capture_on_commit_callbacks):
    from apps.integrations.paylov import client as paylov

    queued = []
    monkeypatch.setattr(review, 'enqueue_provisioning', lambda order_id: queued.append(order_id))
    monkeypatch.setattr(paylov, 'get_transaction', lambda tx: paylov_record(tx))
    order = services.create_order(10_000_00, email='c@acme.uz', account_name='acme', items=PACKAGE)
    services.perform({'transaction_id': '9bd1a92b-5cce-47c8-a2df-99a20836ab9e', 'account': {'order_id': order.pk},
                      'amount': 10_000, 'amount_tiyin': 10_000_00, 'currency': 860})
    platform_client(role=OPS)

    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(f'/api/v1/platform/orders/{order.pk}/approve', content_type='application/json')

    assert response.status_code == 200
    assert queued == [order.pk]


@pytest.mark.urls('config.urls_admin')
def test_the_panel_retries_a_failed_creation(client, platform_client, approved, monkeypatch):
    queued = []
    monkeypatch.setattr(review, 'enqueue_provisioning', lambda order_id: queued.append(order_id))
    Order.objects.filter(pk=approved.pk).update(status=Order.PROVISION_FAILED, provision_error='user: boom')
    platform_client(role=OPS)

    response = client.post(f'/api/v1/platform/orders/{approved.pk}/provision', data=json.dumps({}),
                           content_type='application/json')

    assert response.status_code == 202
    assert queued == [approved.pk]


@pytest.mark.urls('config.urls_admin')
def test_the_panel_does_not_rerun_a_live_account(client, platform_client, approved, monkeypatch):
    monkeypatch.setattr(review, 'enqueue_provisioning', lambda order_id: pytest.fail('must not queue'))
    Order.objects.filter(pk=approved.pk).update(status=Order.ACTIVE)
    platform_client(role=OPS)

    response = client.post(f'/api/v1/platform/orders/{approved.pk}/provision', data=json.dumps({}),
                           content_type='application/json')

    assert response.status_code == 409


# --- the bill leaves the cloud's machines out ----------------------------------


def test_the_dns_machine_and_its_disk_are_not_billed(monkeypatch):
    client_vm = {'id': 'vm-1', 'status': 'active', 'vcpus': 2, 'ramMB': 4096, 'projectId': 'proj-1',
                 'tags': [], 'instanceType': 'z4.medium'}
    client_disk = {'id': 'disk-1', 'sizeGiB': 50, 'attachedToId': 'vm-1', 'media': 'SSD', 'projectId': 'proj-1'}
    monkeypatch.setattr(collector.zadara_resources, 'list_vms', lambda token: [client_vm, dns_vm('proj-1')])
    monkeypatch.setattr(collector.zadara_resources, 'list_volumes', lambda token: [client_disk, dns_disk('proj-1')])
    monkeypatch.setattr(collector.zadara_resources, 'list_elastic_ips', lambda token: [])
    monkeypatch.setattr(collector.zadara_resources, 'list_volume_snapshots', lambda token: [])

    measured = collector.measure_cluster('svc-token')['proj-1']

    assert measured['vms_total'] == 1
    assert measured['vcpus'] == 2
    assert measured['ram_mb'] == 4096
    assert measured['ssd_gib'] == 50
