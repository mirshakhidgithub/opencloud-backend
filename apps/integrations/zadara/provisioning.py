"""
Creating a client in the cloud — the calls the console makes when an MSP admin
creates an account by hand, captured from the live console (2026-12-07):

  POST  /api/v2/identity/domains          {name, description}           → 201 {id, ...}
  POST  /api/v2/identity/projects         {name, domain_id, description} → 201 {id, ...}
  POST  /api/v2/vpcs/projects             {project_id, edgenet_ip_pool_id} → 202
        (turns the project into a VPC project; the cloud then creates the
        default VPC and its DNS machine on its own)
  POST  /api/v2/identity/users            see `identity.create_user`
  PUT   /api/v2/identity/users/{uid}/strato-policies {policy_ids, project_id} → 204
  PUT   /api/v2/identity/users/{uid}/aws-policies    {policy_ids, project_id} → 204
  PUT   /api/v2/identity/projects/{pid}/users/{uid}/roles/{role}            → 204
  PATCH /api/v2/quotas/limits/domains/{did} {"limits": {name: value, ...}}  → 204

Called with the PROVISIONER token — a separate MSP login with the right to
create accounts. Not the service account: that one is read-only on purpose and
is used by the cabinet process on every sign-in; the authority to create
accounts must not sit there. The provisioner credentials are only needed by the
admin panel process and the Celery worker.

Lookups here read the cloud directly, never through the response cache: they
decide whether something has to be created, and a stale "not there" would
create it twice.
"""

import logging
import time
from urllib.parse import quote

from django.conf import settings

from . import auth as zauth
from .exceptions import ZadaraError
from .http import request

logger = logging.getLogger('zadara')

DOMAINS_PATH = '/api/v2/identity/domains'
PROJECTS_PATH = '/api/v2/identity/projects'
USERS_PATH = '/api/v2/identity/users'
VPC_PROJECTS_PATH = '/api/v2/vpcs/projects'
DOMAIN_QUOTAS_PATH = '/api/v2/quotas/limits/domains/{}'

_TTL_SECONDS = 3 * 60 * 60
_cache = {'token': None, 'exp': 0.0}


def is_configured() -> bool:
    return bool(
        settings.ZADARA_PROVISIONER_ACCOUNT
        and settings.ZADARA_PROVISIONER_USERNAME
        and settings.ZADARA_PROVISIONER_PASSWORD
    )


def provisioner_token(force: bool = False) -> str:
    now = time.time()
    if not force and _cache['token'] and now < _cache['exp'] - 120:
        return _cache['token']

    if not is_configured():
        raise ZadaraError('not_configured', 'The provisioning account (ZADARA_PROVISIONER_*) is not configured')

    result = zauth.authenticate(
        settings.ZADARA_PROVISIONER_ACCOUNT,
        settings.ZADARA_PROVISIONER_USERNAME,
        settings.ZADARA_PROVISIONER_PASSWORD,
        settings.ZADARA_PROVISIONER_PROJECT or None,
    )
    _cache['token'] = result.token
    _cache['exp'] = now + _TTL_SECONDS
    logger.info('zadara provisioner token issued (scope=%s, roles=%s)', result.scope, result.roles)

    return result.token


def _description(resp) -> str:
    try:
        body = resp.json()
    except ValueError:
        return ''
    if isinstance(body, dict):
        error = body.get('error')
        if isinstance(error, dict):
            return str(error.get('message') or '')
        return str(body.get('description') or body.get('message') or '')
    return ''


def _checked(resp, action: str):
    """The JSON body of a successful call, or a ZadaraError saying what failed."""
    if resp.ok:
        try:
            return resp.json()
        except ValueError:
            return None

    detail = _description(resp)
    if resp.status_code in (401, 403):
        raise ZadaraError('forbidden', f'Not allowed to {action}{": " + detail if detail else ""}', resp.status_code)
    if resp.status_code == 404:
        raise ZadaraError('not_found', f'Not found while trying to {action}', 404)
    if resp.status_code == 409:
        raise ZadaraError('conflict', f'Conflict while trying to {action}{": " + detail if detail else ""}', 409)
    if resp.status_code == 400:
        raise ZadaraError('invalid_request', f'The cloud refused to {action}: {detail or "bad request"}', 400)

    raise ZadaraError('upstream_error', f'The cloud answered {resp.status_code} to: {action}', resp.status_code)


def _items(data, key: str) -> list[dict]:
    items = data if isinstance(data, list) else (data or {}).get(key, [])

    return [item for item in items if isinstance(item, dict)]


# -- Account (domain) -------------------------------------------------------- #


def list_domains(token: str) -> list[dict]:
    return _items(_checked(request('GET', DOMAINS_PATH, token=token), 'list accounts'), 'domains')


def find_domain(token: str, name: str) -> dict | None:
    # This deployment rejects ?name= on /domains; list and match locally.
    return next((d for d in list_domains(token) if str(d.get('name', '')).lower() == name.lower()), None)


def create_domain(token: str, name: str, description: str) -> dict:
    data = _checked(
        request('POST', DOMAINS_PATH, token=token, json={'name': name, 'description': description}),
        f'create account "{name}"',
    )

    return data or {}


# -- Project ----------------------------------------------------------------- #


def find_project(token: str, domain_id: str, name: str) -> dict | None:
    data = _checked(request('GET', f'{PROJECTS_PATH}?domain_id={quote(domain_id)}', token=token), 'list projects')

    return next(
        (
            p
            for p in _items(data, 'projects')
            if not p.get('is_domain') and str(p.get('name', '')).lower() == name.lower()
        ),
        None,
    )


def create_project(token: str, domain_id: str, name: str, description: str = '') -> dict:
    data = _checked(
        request(
            'POST',
            PROJECTS_PATH,
            token=token,
            json={'name': name, 'domain_id': domain_id, 'description': description},
        ),
        f'create project "{name}"',
    )

    return data or {}


# -- VPC project ------------------------------------------------------------- #


def is_vpc_project(token: str, project_id: str) -> bool:
    data = _checked(request('GET', VPC_PROJECTS_PATH, token=token), 'list VPC projects')

    return any(str(p.get('project_id')) == project_id for p in _items(data, 'projects'))


def enable_vpc(token: str, project_id: str, edgenet_ip_pool_id: str) -> dict:
    data = _checked(
        request(
            'POST',
            VPC_PROJECTS_PATH,
            token=token,
            json={'project_id': project_id, 'edgenet_ip_pool_id': edgenet_ip_pool_id},
        ),
        'turn the project into a VPC project',
    )

    return data or {}


# -- User -------------------------------------------------------------------- #


def find_user(token: str, domain_id: str, name: str) -> dict | None:
    data = _checked(request('GET', f'{USERS_PATH}?domain_id={quote(domain_id)}', token=token), 'list users')

    return next((u for u in _items(data, 'users') if str(u.get('name', '')).lower() == name.lower()), None)


def set_strato_policies(token: str, user_id: str, project_id: str, policy_ids: list[str]) -> None:
    _checked(
        request(
            'PUT',
            f'{USERS_PATH}/{user_id}/strato-policies',
            token=token,
            json={'policy_ids': list(policy_ids), 'project_id': project_id},
        ),
        'attach Strato policies',
    )


def set_aws_policies(token: str, user_id: str, project_id: str, policy_ids: list[str]) -> None:
    _checked(
        request(
            'PUT',
            f'{USERS_PATH}/{user_id}/aws-policies',
            token=token,
            json={'policy_ids': list(policy_ids), 'project_id': project_id},
        ),
        'attach AWS policies',
    )


# -- Quotas ------------------------------------------------------------------ #


def domain_quota_names(token: str, domain_id: str) -> set[str]:
    data = _checked(request('GET', DOMAIN_QUOTAS_PATH.format(domain_id), token=token), 'read account quotas')
    rows = data if isinstance(data, list) else (data or {}).get('quotas', [])

    return {str(row.get('name')) for row in rows if isinstance(row, dict) and row.get('name')}


def set_domain_quotas(token: str, domain_id: str, limits: dict[str, int]) -> None:
    if not limits:
        return
    _checked(
        request('PATCH', DOMAIN_QUOTAS_PATH.format(domain_id), token=token, json={'limits': limits}),
        'set account quotas',
    )


# -- Suspension -------------------------------------------------------------- #
# Tested on a test account (2026-12-16): a disabled domain refuses every sign-in
# of its users — console, API, CLI — and its VPC keeps running. PUT is not an
# endpoint here; PATCH is. Stopping a machine of another account needs an MSP
# token with VMFullAccess; the cloud's own machines answer 403 "Cannot alter
# internal resource" whatever the rights.

VMS_PATH = '/api/v2/vms'


def set_domain_enabled(token: str, domain_id: str, enabled: bool) -> None:
    _checked(
        request('PATCH', f'{DOMAINS_PATH}/{quote(domain_id)}', token=token, json={'enabled': bool(enabled)}),
        'enable the account' if enabled else 'disable the account',
    )


def domain_project_ids(token: str, domain_id: str) -> set[str]:
    data = _checked(request('GET', f'{PROJECTS_PATH}?domain_id={quote(domain_id)}', token=token), 'list projects')

    return {str(p['id']) for p in _items(data, 'projects') if p.get('id') and p.get('domain_id') == domain_id}


def list_domain_vms(token: str, domain_id: str) -> list[dict]:
    """The account's machines, read fresh (never from the response cache):
    what is about to be stopped or started must be what is there now."""
    from .resources import normalize_vm

    projects = domain_project_ids(token, domain_id)
    data = _checked(request('GET', VMS_PATH, token=token), 'list machines')

    return [vm for vm in (normalize_vm(raw) for raw in _items(data, 'vms')) if vm['projectId'] in projects]


def vm_power(token: str, vm_id: str, on: bool) -> None:
    body = {'action': 'powerup'} if on else {'action': 'shutdown', 'force': False}
    _checked(
        request('POST', f'{VMS_PATH}/{quote(vm_id)}/action', token=token, json=body),
        'start the machine' if on else 'stop the machine',
    )
