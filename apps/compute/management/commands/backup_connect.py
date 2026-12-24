"""
Give a project a place for its backups: its own bucket, connected to the cloud.

    python manage.py backup_connect <project id>            # check only, changes nothing
    python manage.py backup_connect <project id> --apply    # make the bucket and the connection

Safe to repeat: what is already there is used as it is. In production, run it
in the worker — the storage keys are mounted there only.
"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.integrations import object_storage
from apps.integrations.zadara import auth as zauth
from apps.integrations.zadara import backup
from apps.integrations.zadara.exceptions import ZadaraError


class Command(BaseCommand):
    help = "Make a project's backup bucket and connect it to the cloud."

    def add_arguments(self, parser):
        parser.add_argument('project_id')
        parser.add_argument('--apply', action='store_true', help='make what is missing (default: only look)')
        parser.add_argument('--network', choices=sorted(backup.NETWORKS), default='outbound')

    def handle(self, *args, project_id, apply, network, **options):
        try:
            self._run(project_id, apply, network)
        except object_storage.StorageError as err:
            raise CommandError(str(err))
        except ZadaraError as err:
            raise CommandError(f'{err.code}: {err.message}')

    def _run(self, project_id, apply, network):
        bucket = object_storage.bucket_name(project_id)
        buckets = object_storage.list_buckets()
        self.stdout.write(f'Storage: the keys work, {len(buckets)} bucket(s)')
        self.stdout.write(f'Bucket {bucket}: {"there" if bucket in buckets else "missing"}')

        token = zauth.authenticate(
            settings.ZADARA_PROVISIONER_ACCOUNT, settings.ZADARA_PROVISIONER_USERNAME,
            settings.ZADARA_PROVISIONER_PASSWORD, settings.ZADARA_PROVISIONER_PROJECT or None,
        ).token
        # Its own project only: another's connection to this bucket is no use here.
        found = next((e for e in backup.list_backup_endpoints(token)
                      if e['bucket'] == bucket and e['scopeId'] == project_id), None)
        self.stdout.write(f'Connection: {self._describe(found)}')
        if not apply:
            self.stdout.write('Nothing changed; add --apply to make what is missing.')
            return

        if object_storage.ensure_bucket(bucket):
            self.stdout.write(f'Bucket {bucket}: made')
        if found is None:
            found = backup.create_backup_endpoint(
                token, name=f'backup-{project_id[:8]}', project_id=project_id, bucket=bucket,
                url=settings.BACKUP_S3_ENDPOINT, region=settings.BACKUP_S3_REGION,
                access_key=settings.BACKUP_S3_ACCESS_KEY, secret_key=settings.BACKUP_S3_SECRET_KEY, network=network,
            )
        if not found['accessible']:
            found = backup.wait_until_accessible(token, found['id'])
        self.stdout.write(f'Connection: {self._describe(found)}')
        if not found or not found['accessible']:
            raise CommandError('The cloud does not reach the storage through this connection.')
        self.stdout.write(self.style.SUCCESS('Ready for backups.'))

    @staticmethod
    def _describe(found) -> str:
        if not found:
            return 'missing'
        return (f'{found["name"]} ({found["id"]}), {found["network"]}, '
                f'{"reachable" if found["accessible"] else "NOT reachable"}')
