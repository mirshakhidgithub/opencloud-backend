"""
The S3 storage client backups go to — one service user, one bucket a project.

The user's keys live in files mounted into the worker alone, like the
provisioning password. A client never sees them: the cloud is given them once,
inside the connection it writes the copies through (`zadara.backup`).
"""

import re

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings

BUCKET_RE = re.compile(r'^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$')


class StorageError(Exception):
    """What went wrong, in words that carry no key."""


def configured() -> bool:
    return bool(settings.BACKUP_S3_ACCESS_KEY and settings.BACKUP_S3_SECRET_KEY)


def bucket_name(project_id: str) -> str:
    """The project's own bucket: named by id, as a project can be renamed."""
    name = f'{settings.BACKUP_S3_BUCKET_PREFIX}-{project_id}'.lower()
    if not project_id or not BUCKET_RE.match(name):
        raise StorageError(f'"{name}" cannot be a bucket name.')
    return name


def _client():
    if not configured():
        raise StorageError('The backup storage keys are not set here (they are mounted into the worker only).')
    return boto3.client(
        's3',
        endpoint_url=settings.BACKUP_S3_ENDPOINT,
        region_name=settings.BACKUP_S3_REGION,
        aws_access_key_id=settings.BACKUP_S3_ACCESS_KEY,
        aws_secret_access_key=settings.BACKUP_S3_SECRET_KEY,
        config=Config(signature_version='s3v4', s3={'addressing_style': 'path'}, connect_timeout=10,
                      read_timeout=30, retries={'max_attempts': 2}),
    )


def _call(what: str, call):
    try:
        return call()
    except ClientError as err:
        code = err.response.get('Error', {}).get('Code') or 'unknown'
        raise StorageError(f'The storage refused to {what}: {code}.') from None
    except BotoCoreError as err:
        raise StorageError(f'The storage did not answer when asked to {what}: {type(err).__name__}.') from None


def list_buckets() -> list[str]:
    """Every bucket of the backup user: also the check that its keys work."""
    client = _client()
    return [b['Name'] for b in _call('list buckets', client.list_buckets).get('Buckets') or []]


def ensure_bucket(name: str) -> bool:
    """Make the bucket unless the backup user has it already; True when made."""
    if name in list_buckets():
        return False
    client = _client()
    _call('create a bucket', lambda: client.create_bucket(Bucket=name))
    return True
