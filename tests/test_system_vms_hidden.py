"""
The cloud's own machines are not shown in the cabinet.

Every VPC gets a DNS machine the cloud creates and manages (`msit.VPC_DNS`,
tagged `system:managed_by_VPC`). A client did not ask for it, does not pay for
it, and stopping it would take their VPC's DNS down — so it is absent from every
list and total in the cabinet, and refused by id.
"""

import pytest

from apps.integrations.zadara import resources

CLIENT_VM = {
    'id': 'vm-1', 'name': 'web', 'status': 'active', 'vcpus': 2, 'ramMB': 4096, 'projectId': 'proj-1',
    'tags': [], 'instanceType': 'z4.medium', 'publicIps': [],
}
DNS_VM = {
    'id': 'dns-1', 'name': 'vpc-dns', 'status': 'active', 'vcpus': 1, 'ramMB': 2048, 'projectId': 'proj-1',
    'tags': ['system:managed_by_VPC', 'system:os_family_linux'], 'instanceType': 'msit.VPC_DNS', 'publicIps': [],
}
CLIENT_DISK = {
    'id': 'disk-1', 'name': 'web-root', 'sizeGiB': 50, 'attachedToId': 'vm-1', 'attachmentStatus': 'in-use',
    'media': 'SSD', 'projectId': 'proj-1',
}
DNS_DISK = {
    'id': 'disk-dns', 'name': '', 'sizeGiB': 4, 'attachedToId': 'dns-1', 'attachmentStatus': 'in-use',
    'media': 'SSD', 'projectId': 'proj-1',
}


@pytest.fixture
def cloud(monkeypatch):
    vms = {'vm-1': CLIENT_VM, 'dns-1': DNS_VM}
    acted = []
    monkeypatch.setattr(resources, 'list_vms', lambda token, **kw: [dict(CLIENT_VM), dict(DNS_VM)])
    monkeypatch.setattr(resources, 'list_volumes', lambda token, **kw: [dict(CLIENT_DISK), dict(DNS_DISK)])
    monkeypatch.setattr(resources, 'list_vpcs', lambda token: [])
    monkeypatch.setattr(resources, 'list_alarms', lambda token: [])
    monkeypatch.setattr(resources, 'get_vm', lambda token, vm_id: dict(vms[vm_id]))
    monkeypatch.setattr(resources, 'vm_action', lambda token, vm_id, action, force=False: acted.append((vm_id, action)))
    monkeypatch.setattr(resources, 'get_vm_console', lambda token, vm_id: acted.append((vm_id, 'console')) or {'url': 'x'})
    return acted


def test_the_machine_list_leaves_the_dns_machine_out(client, signed_in, cloud):
    signed_in()

    response = client.get('/api/v1/user/vms')

    assert response.status_code == 200
    assert [vm['id'] for vm in response.json()['data']] == ['vm-1']
    assert response.json()['meta']['total'] == 1


def test_the_dns_machine_is_not_found_by_id(client, signed_in, cloud):
    signed_in()

    assert client.get('/api/v1/user/vms/dns-1').status_code == 404
    assert client.get('/api/v1/user/vms/vm-1').status_code == 200


@pytest.mark.parametrize('path, body', [('actions', {'action': 'stop'}), ('console', {})])
def test_nothing_can_be_done_to_the_dns_machine(client, signed_in, cloud, path, body):
    signed_in()

    response = client.post(f'/api/v1/user/vms/dns-1/{path}', body, content_type='application/json')

    assert response.status_code == 404
    assert cloud == []


def test_the_clients_own_machine_still_takes_actions(client, signed_in, cloud):
    signed_in()

    response = client.post('/api/v1/user/vms/vm-1/actions', {'action': 'reboot'}, content_type='application/json')

    assert response.status_code == 200
    assert cloud == [('vm-1', 'reboot')]


def test_the_dashboard_totals_leave_the_dns_machine_out(client, signed_in, cloud):
    signed_in()

    data = client.get('/api/v1/user/dashboard').json()['data']

    assert data['vms']['total'] == 1
    assert data['vms']['vcpus'] == 2
    assert data['storage']['volumes'] == 1
    assert data['storage']['totalGiB'] == 50


def test_the_volume_list_leaves_the_dns_disk_out(client, signed_in, cloud):
    signed_in()

    response = client.get('/api/v1/user/volumes')

    assert response.status_code == 200
    assert [v['id'] for v in response.json()['data']] == ['disk-1']
