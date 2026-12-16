"""
The provisioning password reaches the Celery worker and nothing else.

It can create accounts, users and quotas anywhere in the cloud. The shared .env
goes into every container — the public cabinet API included — so in production
the password must come from a secret file mounted into the worker alone, and
any other arrangement stops the process from starting rather than running
with the password where it does not belong.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.management import CommandError, call_command

from apps.integrations.zadara import auth as zauth
from apps.integrations.zadara import provisioning as cloud
from apps.integrations.zadara import resources
from apps.integrations.zadara.dto import AuthResult
from apps.integrations.zadara.exceptions import ZadaraError
from config.settings.base import _secret

BASE_DIR = Path(__file__).resolve().parent.parent
GUARD_MESSAGE = 'provisioning password'
ENV_MESSAGE = 'ZADARA_PROVISIONER_PASSWORD is set as an environment variable'


# -- reading the secret ------------------------------------------------------ #


def test_the_secret_is_read_from_the_file(tmp_path, monkeypatch):
    secret = tmp_path / 'pw'
    secret.write_text(' s3cret with spaces \n')
    monkeypatch.setenv('SAMPLE_SECRET_FILE', str(secret))
    monkeypatch.setenv('SAMPLE_SECRET', 'from-the-environment')

    # Only the newline `echo` leaves is dropped; the file wins over the variable.
    assert _secret('SAMPLE_SECRET') == ' s3cret with spaces '


def test_without_a_file_the_variable_is_used(monkeypatch):
    monkeypatch.delenv('SAMPLE_SECRET_FILE', raising=False)
    monkeypatch.setenv('SAMPLE_SECRET', 'dev-value')

    assert _secret('SAMPLE_SECRET') == 'dev-value'


def test_a_named_file_that_cannot_be_read_stops_the_start(tmp_path, monkeypatch):
    monkeypatch.setenv('SAMPLE_SECRET_FILE', str(tmp_path / 'missing'))

    with pytest.raises(ImproperlyConfigured, match='SAMPLE_SECRET_FILE'):
        _secret('SAMPLE_SECRET')


# -- production refuses the password anywhere but the worker ----------------- #


def _start_production(**overrides) -> str:
    """Import the production settings in a fresh interpreter; return the error
    text, or '' when they load. Every value is set explicitly, so a developer's
    own .env cannot leak in (django-environ never overrides a set variable)."""
    env = {
        'PATH': os.environ.get('PATH', ''),
        'DJANGO_SETTINGS_MODULE': 'config.settings.prod',
        'DJANGO_SECRET_KEY': 'x' * 64,
        'TOKEN_VAULT_KEY': 'k' * 44,
        'USE_REDIS_CACHE': 'true',
        'DATABASE_URL': 'postgres://u:p@localhost:5432/db',
        'ZADARA_PROVISIONER_PASSWORD': '',
        'ZADARA_PROVISIONER_PASSWORD_FILE': '',
        'OPENCLOUD_PROCESS': '',
        **overrides,
    }
    proc = subprocess.run(
        [sys.executable, '-c', 'import config.settings.prod'],
        cwd=BASE_DIR, env=env, capture_output=True, text=True, timeout=60,
    )

    return proc.stderr if proc.returncode else ''


@pytest.fixture
def secret_file(tmp_path):
    path = tmp_path / 'zadara_provisioner_password'
    path.write_text('provisioner-password\n')
    return str(path)


def test_the_worker_starts_with_the_password_file(secret_file):
    assert _start_production(ZADARA_PROVISIONER_PASSWORD_FILE=secret_file, OPENCLOUD_PROCESS='worker') == ''


@pytest.mark.parametrize('process', ['cabinet', 'admin', 'beat', ''])
def test_any_other_process_holding_the_password_refuses_to_start(secret_file, process):
    error = _start_production(ZADARA_PROVISIONER_PASSWORD_FILE=secret_file, OPENCLOUD_PROCESS=process)

    assert GUARD_MESSAGE in error


def test_the_password_as_an_environment_variable_refuses_to_start():
    error = _start_production(ZADARA_PROVISIONER_PASSWORD='in-the-shared-env', OPENCLOUD_PROCESS='worker')

    assert ENV_MESSAGE in error


def test_processes_without_the_password_start():
    for process in ('cabinet', 'admin', 'beat'):
        assert _start_production(OPENCLOUD_PROCESS=process) == ''


def _compose_services() -> dict[str, str]:
    """Each service's block of docker-compose.prod.yml, as text (no YAML
    library in the requirements, and the file is flat enough to split)."""
    text = (BASE_DIR / 'docker-compose.prod.yml').read_text()
    services = text.split('\nservices:\n', 1)[1]
    services = re.split(r'\n(?=\S)', services, maxsplit=1)[0]  # up to the next top-level key
    blocks = re.split(r'^  ([\w-]+):\n', services, flags=re.M)[1:]

    return dict(zip(blocks[::2], blocks[1::2]))


def test_the_compose_file_mounts_the_secret_into_the_worker_alone():
    services = _compose_services()

    assert {'web', 'web-admin', 'worker', 'beat'} <= set(services)
    holders = {name for name, block in services.items() if '- zadara_provisioner_password' in block}
    assert holders == {'worker'}
    for name, block in services.items():
        assert not re.search(r'^\s+ZADARA_PROVISIONER_PASSWORD:', block, re.M), name


# -- the check command ------------------------------------------------------- #


def _signed_in(*args, **kwargs):
    return AuthResult(
        token='tok', scope='project', user_id='u1', user_name='msp_provisioner', email=None,
        account_id='msp', account_name='test_msp', project_id='p1', project_name='Test Project',
        roles=['msp_admin'],
    )


@pytest.fixture
def readable_cloud(monkeypatch):
    monkeypatch.setattr(zauth, 'authenticate', _signed_in)
    monkeypatch.setattr(cloud, 'list_domains', lambda token: [{'id': 'd1', 'name': 'har-test'}])
    monkeypatch.setattr(cloud, 'find_domain', lambda token, name: {'id': 'd1', 'name': name} if name == 'har-test' else None)
    monkeypatch.setattr(cloud, 'find_project', lambda token, domain_id, name: {'id': 'p9'})
    monkeypatch.setattr(cloud, 'is_vpc_project', lambda token, project_id: False)
    monkeypatch.setattr(cloud, 'domain_quota_names', lambda token, domain_id: {'cores', 'ram_mb'})
    monkeypatch.setattr(resources, 'list_vms', lambda token, **kw: [])
    monkeypatch.setattr(resources, 'list_volumes', lambda token, **kw: [])
    writes = []
    for name in ('create_domain', 'create_project', 'enable_vpc', 'set_domain_quotas', 'set_strato_policies', 'set_aws_policies'):
        monkeypatch.setattr(cloud, name, lambda *a, _n=name, **kw: writes.append(_n))
    return writes


def test_the_check_reads_and_changes_nothing(readable_cloud, capsys):
    call_command('zadara_provisioner_check', 'har-test')

    out = capsys.readouterr().out
    assert 'msp_provisioner' in out
    assert '2 quota keys' in out
    assert readable_cloud == []


def test_a_refused_read_names_the_policy_it_needs(readable_cloud, monkeypatch, capsys):
    def refused(token, domain_id):
        raise ZadaraError('forbidden', 'Not allowed to read account quotas', 403)

    monkeypatch.setattr(cloud, 'domain_quota_names', refused)

    with pytest.raises(CommandError, match='1 check'):
        call_command('zadara_provisioner_check', 'har-test')

    assert 'QuotasFullAccess' in capsys.readouterr().out


def test_an_unknown_account_is_said_so(readable_cloud):
    with pytest.raises(CommandError, match='No cloud account named "nope"'):
        call_command('zadara_provisioner_check', 'nope')


def test_where_the_password_is_absent_the_check_says_where_to_run(readable_cloud, settings):
    settings.ZADARA_PROVISIONER_PASSWORD = ''

    with pytest.raises(CommandError, match='worker container'):
        call_command('zadara_provisioner_check')
