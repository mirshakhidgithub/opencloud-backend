"""
What an account's quotas are called in this cloud, and which volume type is SSD
or HDD — the ids the onboarding settings ask for.

    python manage.py zadara_quota_keys har-test

Read-only, through the service account.
"""

from django.core.management.base import BaseCommand, CommandError

from apps.integrations.zadara import resources, service
from apps.integrations.zadara.exceptions import ZadaraError


class Command(BaseCommand):
    help = "List an account's quota keys and the cluster's volume types (read-only)."

    def add_arguments(self, parser):
        parser.add_argument('account', help='Cloud account (domain) name, e.g. har-test')

    def handle(self, *args, **options):
        try:
            token = service.get_service_token()
            domain_id = service.resolve_domain_id(options['account'])
            if not domain_id:
                raise CommandError(f'No cloud account named "{options["account"]}".')

            rows = resources.list_domain_quotas(token, domain_id)
            types = resources.volume_type_index(token)
        except ZadaraError as err:
            raise CommandError(f'Cloud: {err.code}: {err.message}')

        self.stdout.write(f'Quotas of {options["account"]} ({domain_id}):')
        for row in rows:
            limit = 'unlimited' if row['unlimited'] else row['limit']
            medium = f' [{row["media"] or "?"} {row["volumeType"]}]' if row['volumeTypeId'] else ''
            self.stdout.write(f'  {row["name"]:<60} {limit!s:>12}  {row["displayName"]}{medium}')

        self.stdout.write('\nVolume types (for ZADARA_ONBOARDING_SSD/HDD_VOLUME_TYPE_ID):')
        for type_id, entry in types.items():
            self.stdout.write(f'  {type_id}  {entry.get("media") or "?":<4} {entry.get("name")}')

        self.stdout.write(
            '\nZADARA_QUOTA_KEY_ELASTIC_IP is the row above about elastic / floating / public IPs.'
        )
