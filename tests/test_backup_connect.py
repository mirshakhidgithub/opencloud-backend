"""
Backup storage: what must not go wrong.

  * a key in the output, a log or an error;
  * one project's copies in another's bucket, or a connection others can use;
  * a look that changes something, or a repeat that makes a second connection.
"""

import io
import logging
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError
from django.core.management import CommandError, call_command

from apps.integrations import object_storage
from apps.integrations.zadara import auth, backup
from apps.integrations.zadara.exceptions import ZadaraError

PROJECT = 'b2eafeba00000000000000000000abcd'
BUCKET = f'opencloud-backup-{PROJECT}'
ACCESS, SECRET = 'AKTESTACCESS', 'sEcReT-test-key'


class Reply:
    def __init__(self, status, body):
        self.status_code, self.ok, self._body, self.text = status, status < 400, body, str(body)

    def json(self):
        return self._body


@pytest.fixture
def cloud(monkeypatch, settings):
    settings.BACKUP_S3_ACCESS_KEY, settings.BACKUP_S3_SECRET_KEY = ACCESS, SECRET
    state = SimpleNamespace(buckets=['other'], endpoints=[], posted=[], refuse=None, reachable=True)

    def create_bucket(Bucket):
        state.buckets.append(Bucket)

    monkeypatch.setattr(object_storage, '_client', lambda: SimpleNamespace(
        list_buckets=lambda: {'Buckets': [{'Name': b} for b in state.buckets]}, create_bucket=create_bucket))

    def request(method, path, *, token=None, json=None):
        assert path == '/api/v2/externalendpoints' and token == 'tok'
        if method == 'GET':
            return Reply(200, state.endpoints)
        if state.refuse:
            return Reply(state.refuse, {'message': f'bad request: {json}'})
        state.posted.append(json)
        made = {**json, 'id': 'ep-1', 'state': 'ready', 'accessible': state.reachable}
        state.endpoints.append(made)
        return Reply(201, made)

    monkeypatch.setattr(backup, 'request', request)
    monkeypatch.setattr(auth, 'authenticate', lambda *a, **k: SimpleNamespace(token='tok'))
    return state


def run(*args):
    out = io.StringIO()
    call_command('backup_connect', PROJECT, *args, stdout=out)
    return out.getvalue()


def test_a_look_changes_nothing(cloud):
    out = run()

    assert 'missing' in out and cloud.buckets == ['other'] and cloud.posted == []


def test_a_project_gets_its_own_bucket_and_connection(cloud):
    out = run('--apply')

    assert BUCKET in cloud.buckets and 'Ready for backups' in out
    [sent] = cloud.posted
    assert sent['endpoint_type'] == 'b2os' and sent['details']['s3_bucket'] == BUCKET
    assert sent['details']['b2os_network'] == 'OutboundNetwork' and sent['details']['s3_verify_ssl'] is True
    assert sent['permission'] == {'access_mode': 'read-write', 'scope_type': 'project', 'scope_id': PROJECT}
    assert SECRET not in out and ACCESS not in out


def test_a_repeat_makes_nothing_new(cloud):
    run('--apply')
    run('--apply')

    assert len(cloud.posted) == 1 and cloud.buckets.count(BUCKET) == 1


def test_a_refusal_does_not_repeat_the_keys(cloud, caplog):
    cloud.refuse = 400

    with caplog.at_level(logging.DEBUG), pytest.raises(CommandError) as err:
        run('--apply')

    assert SECRET not in str(err.value) + caplog.text and ACCESS not in str(err.value) + caplog.text


def test_an_unreachable_storage_is_not_called_ready(cloud, monkeypatch):
    cloud.reachable = False
    monkeypatch.setattr(backup, 'wait_until_accessible', lambda token, eid: backup.list_backup_endpoints(token)[0])

    with pytest.raises(CommandError, match='does not reach'):
        run('--apply')


def test_without_keys_it_says_so(settings):
    settings.BACKUP_S3_ACCESS_KEY = settings.BACKUP_S3_SECRET_KEY = ''

    with pytest.raises(CommandError, match='keys are not set'):
        run()


def test_a_storage_error_names_only_its_code(monkeypatch, settings):
    settings.BACKUP_S3_ACCESS_KEY, settings.BACKUP_S3_SECRET_KEY = ACCESS, SECRET

    def refuse():
        raise ClientError({'Error': {'Code': 'InvalidAccessKeyId', 'Message': f'no such key {ACCESS}'}}, 'ListBuckets')

    monkeypatch.setattr(object_storage, '_client', lambda: SimpleNamespace(list_buckets=refuse))
    with pytest.raises(object_storage.StorageError) as err:
        object_storage.list_buckets()
    assert 'InvalidAccessKeyId' in str(err.value) and ACCESS not in str(err.value)


@pytest.mark.parametrize('project', ['', '../other', 'a b', 'x' * 60])
def test_an_odd_project_id_makes_no_bucket_name(project):
    with pytest.raises(object_storage.StorageError):
        object_storage.bucket_name(project)


def test_only_backup_connections_are_listed(cloud):
    cloud.endpoints[:] = [{'id': '1', 'endpoint_type': 's3', 'details': {'s3_bucket': BUCKET}}]

    assert backup.list_backup_endpoints('tok') == []


def test_a_cloud_refusal_keeps_its_kind(cloud):
    cloud.refuse = 403

    with pytest.raises(ZadaraError) as err:
        backup.create_backup_endpoint('tok', name='n', project_id=PROJECT, bucket=BUCKET, url='u', region='r',
                                      access_key=ACCESS, secret_key=SECRET)
    assert err.value.code == 'forbidden'
