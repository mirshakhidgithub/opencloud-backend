"""
Where the cloud writes backups: its connections to object storage.

Routes and bodies are the console's own (its "External Endpoints" dialog). A
backup group takes only a `b2os` connection, not a plain `s3` one: that is
what the console offers there.
"""

import logging
import time

from .exceptions import ZadaraError
from .http import request

logger = logging.getLogger(__name__)

ENDPOINTS_PATH = '/api/v2/externalendpoints'
BACKUP_TYPE = 'b2os'
# The console's two choices for how the cloud reaches the storage.
NETWORKS = {'outbound': 'OutboundNetwork', 'frontend': 'FrontEndNetwork'}


def _json(resp, what: str):
    if resp.ok:
        try:
            return resp.json()
        except ValueError:
            return None
    # The body is not repeated: a refusal may quote the request, keys included.
    logger.info('%s refused: %s', what, resp.status_code)
    code = {401: 'session_expired', 403: 'forbidden', 404: 'not_found', 409: 'conflict'}.get(
        resp.status_code, 'invalid_request' if resp.status_code < 500 else 'upstream_error')
    raise ZadaraError(code, f'The cloud refused to {what} (HTTP {resp.status_code}).', resp.status_code)


def _endpoint(raw: dict) -> dict:
    details = raw.get('details') or {}
    permission = raw.get('permission') or {}
    return {
        'id': str(raw.get('id') or ''),
        'name': raw.get('name') or '',
        'type': raw.get('endpoint_type'),
        'state': raw.get('state'),
        'accessible': bool(raw.get('accessible')),
        'bucket': details.get('s3_bucket'),
        'url': details.get('s3_endpoint_url'),
        'network': details.get('b2os_network'),
        'scopeType': permission.get('scope_type'),
        'scopeId': permission.get('scope_id'),
    }


def list_backup_endpoints(token: str) -> list[dict]:
    data = _json(request('GET', ENDPOINTS_PATH, token=token), 'list its storage connections')
    rows = data if isinstance(data, list) else next((v for v in (data or {}).values() if isinstance(v, list)), [])
    return [_endpoint(r) for r in rows if isinstance(r, dict) and r.get('endpoint_type') == BACKUP_TYPE]


def create_backup_endpoint(token: str, *, name: str, project_id: str, bucket: str, url: str, region: str,
                           access_key: str, secret_key: str, network: str = 'outbound') -> dict:
    """Connect one project to its bucket; only that project can use it."""
    body = {
        'name': name,
        'description': 'Client backups (OpenCloud cabinet)',
        'endpoint_type': BACKUP_TYPE,
        'details': {
            's3_access_key': access_key,
            's3_secret_key': secret_key,
            's3_bucket': bucket,
            's3_verify_ssl': True,
            's3_region': region,
            's3_endpoint_url': url,
            'b2os_network': NETWORKS[network],
            'b2os_object_store_type': 'NGOS',
        },
        'permission': {'access_mode': 'read-write', 'scope_type': 'project', 'scope_id': project_id},
    }
    data = _json(request('POST', ENDPOINTS_PATH, token=token, json=body), 'connect the storage')
    return _endpoint(data if isinstance(data, dict) else {})


def wait_until_accessible(token: str, endpoint_id: str, *, timeout: float = 60, poll: float = 5) -> dict | None:
    """The connection once the cloud has reached the storage through it, or as
    it stands when the time is up."""
    deadline = time.monotonic() + timeout
    while True:
        found = next((e for e in list_backup_endpoints(token) if e['id'] == endpoint_id), None)
        if (found and found['accessible']) or time.monotonic() >= deadline:
            return found
        time.sleep(poll)
