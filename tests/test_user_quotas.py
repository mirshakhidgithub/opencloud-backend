"""
The cabinet's quota page.

A self-service account's user is a plain member: the cloud refuses them the
account's quota document (403), so the page read it with the service token —
for their own account only — and shows what was paid for: the cloud's DNS
machine, which we added to the ceilings, comes out of ceilings and usage alike.
Any other account is shown as the cloud reports it, read with the user's token.
"""

import pytest

from apps.integrations.zadara import resources, service
from apps.integrations.zadara.exceptions import ZadaraError
from apps.orders import services
from apps.orders.models import Order

SSD = 'vt-ssd'


def row(name, allocated, limit=None):
    limited = limit is not None
    return {
        'name': name, 'displayName': name, 'group': 'compute', 'category': '', 'units': '', 'kind': 'count',
        'allocated': allocated, 'limit': limit, 'unlimited': not limited,
        'usedPercent': round(allocated / limit * 100, 1) if limited and limit else None,
        'volumeTypeId': None, 'volumeType': '', 'media': '',
    }


DOMAIN_ROWS = [
    # Paid 2 cores / 4 GB / 100 GB SSD; the DNS machine (1 core, 2 GB, 4 GB disk) on top.
    row('cores', 1 + 1, 3),
    row('ram_mb', 2048 + 1024, 6144),
    row('instances', 1 + 1, 3),
    row(f'volume_megabytes_{SSD}', 4096 + 20 * 1024, 106496),
    row(f'volumes_{SSD}', 2),
    row('images', 0, 10),
]

PROJECT_ROWS = [row('cores', 2), row(f'volume_megabytes_{SSD}', 4096 + 20 * 1024)]

DNS_VM = {'id': 'dns-1', 'projectId': 'proj-1', 'vcpus': 1, 'ramMB': 2048, 'instanceType': 'msit.VPC_DNS',
          'tags': ['system:managed_by_VPC']}
CLIENT_VM = {'id': 'vm-1', 'projectId': 'proj-1', 'vcpus': 1, 'ramMB': 1024, 'instanceType': 'z4.small', 'tags': []}
OTHER_DNS = {**DNS_VM, 'id': 'dns-x', 'projectId': 'someone-else'}
VOLUMES = [
    {'id': 'd-dns', 'attachedToId': 'dns-1', 'volumeTypeId': SSD, 'sizeGiB': 4, 'projectId': 'proj-1'},
    {'id': 'd-1', 'attachedToId': 'vm-1', 'volumeTypeId': SSD, 'sizeGiB': 20, 'projectId': 'proj-1'},
]


@pytest.fixture
def cloud(monkeypatch):
    calls = []

    def domain_quotas(token, domain_id):
        calls.append(('domain', token, domain_id))
        if token != 'svc-token':
            raise ZadaraError('forbidden', 'member', status=403)
        return [dict(r) for r in DOMAIN_ROWS]

    monkeypatch.setattr(service, 'resolve_domain_id', lambda name: {'acme': 'dom-acme', 'legacy': 'dom-old'}.get(name))
    monkeypatch.setattr(service, 'get_service_token', lambda force=False: 'svc-token')
    monkeypatch.setattr(service, 'list_domain_projects', lambda did: {'proj-1': 'acme'} if did == 'dom-acme' else {})
    monkeypatch.setattr(resources, 'list_domain_quotas', domain_quotas)
    monkeypatch.setattr(resources, 'list_project_quotas', lambda token, pid: [dict(r) for r in PROJECT_ROWS])
    monkeypatch.setattr(resources, 'list_vms', lambda token, **kw: [DNS_VM, CLIENT_VM, OTHER_DNS])
    monkeypatch.setattr(resources, 'list_volumes', lambda token, **kw: list(VOLUMES))
    return calls


@pytest.fixture
def self_service(db):
    order = services.create_order(1_00, email='c@acme.uz', account_name='acme')
    Order.objects.filter(pk=order.pk).update(status=Order.ACTIVE, zadara_domain_id='dom-acme')


def by_name(rows):
    return {r['name']: r for r in rows}


def test_a_self_service_client_sees_what_was_paid_for(client, signed_in, cloud, self_service):
    signed_in(account='acme', project_id='proj-1')

    response = client.get('/api/v1/user/quotas')

    assert response.status_code == 200
    account = by_name(response.json()['data']['account'])
    assert (account['cores']['allocated'], account['cores']['limit']) == (1, 2)
    assert (account['ram_mb']['allocated'], account['ram_mb']['limit']) == (1024, 4096)
    assert (account['instances']['allocated'], account['instances']['limit']) == (1, 2)
    disk = account[f'volume_megabytes_{SSD}']
    assert (disk['allocated'], disk['limit'], disk['usedPercent']) == (20 * 1024, 100 * 1024, 20.0)
    assert account[f'volumes_{SSD}']['allocated'] == 1
    assert account['images'] == by_name(DOMAIN_ROWS)['images']
    assert response.json()['meta']['unavailable'] == []
    # Read for the caller's own account, and only that one.
    assert ('domain', 'svc-token', 'dom-acme') in cloud
    assert all(call[2] == 'dom-acme' for call in cloud)


def test_the_project_half_leaves_the_dns_machine_out_too(client, signed_in, cloud, self_service):
    signed_in(account='acme', project_id='proj-1')

    project = by_name(client.get('/api/v1/user/quotas').json()['data']['project'])

    assert project['cores']['allocated'] == 1
    assert project[f'volume_megabytes_{SSD}']['allocated'] == 20 * 1024


def test_any_other_account_is_read_with_the_users_own_token(client, signed_in, cloud, db):
    signed_in(account='legacy', project_id='proj-9', token='tok-legacy')

    response = client.get('/api/v1/user/quotas')

    assert response.status_code == 200
    assert cloud == [('domain', 'tok-legacy', 'dom-old')]
    assert response.json()['data']['account'] is None
    assert 'account' in response.json()['meta']['unavailable']
    # The project half is untouched: nothing taken out of an account we did not set up.
    assert by_name(response.json()['data']['project'])['cores']['allocated'] == 2


def test_an_account_whose_order_is_not_active_is_not_read_with_the_service_token(client, signed_in, cloud, db):
    order = services.create_order(1_00, email='c@acme.uz', account_name='acme')
    Order.objects.filter(pk=order.pk).update(status=Order.PROVISION_FAILED, zadara_domain_id='dom-acme')
    signed_in(account='acme', project_id='proj-1')

    client.get('/api/v1/user/quotas')

    assert all(call[1] != 'svc-token' for call in cloud)


def test_without_the_machine_list_the_cloud_numbers_are_shown(client, signed_in, cloud, self_service, monkeypatch):
    def down(token, **kw):
        raise ZadaraError('upstream_error', 'down')

    monkeypatch.setattr(resources, 'list_vms', down)
    signed_in(account='acme', project_id='proj-1')

    response = client.get('/api/v1/user/quotas')

    assert by_name(response.json()['data']['account'])['cores']['limit'] == 3
    assert 'system' in response.json()['meta']['unavailable']
