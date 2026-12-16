"""
Does the provisioning account work, and can it read what account creation reads?

    python manage.py zadara_provisioner_check            # sign in + cluster-wide reads
    python manage.py zadara_provisioner_check har-test   # … and that account's project and quotas

In production, run it where the password is — the worker:

    docker compose -f docker-compose.prod.yml exec worker python manage.py zadara_provisioner_check

Read-only: it creates and changes nothing. Which also means it cannot prove the
write rights (create account, set quotas, enable VPC); those show on the first
real order, as a `forbidden` provisioning error naming the step.
"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.integrations.zadara import auth as zauth
from apps.integrations.zadara import provisioning as cloud
from apps.integrations.zadara import resources
from apps.integrations.zadara.exceptions import ZadaraError

# Which Symp API policy a refused read points at.
POLICY_HINT = {
    'accounts': 'IdentityFullAccess',
    'projects': 'IdentityFullAccess',
    'vpc': 'VPCFullAccess',
    'quotas': 'QuotasFullAccess',
    'vms': 'StratoReadOnlyAccess',
    'volumes': 'StratoReadOnlyAccess',
}


class Command(BaseCommand):
    help = 'Sign in with the provisioning account and try the reads account creation needs (read-only).'

    def add_arguments(self, parser):
        parser.add_argument('account', nargs='?', help='An existing cloud account to read, e.g. har-test')

    def handle(self, *args, **options):
        missing = [
            name
            for name in ('ZADARA_PROVISIONER_ACCOUNT', 'ZADARA_PROVISIONER_USERNAME', 'ZADARA_PROVISIONER_PASSWORD')
            if not getattr(settings, name)
        ]
        if missing:
            raise CommandError(
                f'Not configured here: {", ".join(missing)}. In production the password is '
                'only in the worker container — run this command there.'
            )

        try:
            result = zauth.authenticate(
                settings.ZADARA_PROVISIONER_ACCOUNT,
                settings.ZADARA_PROVISIONER_USERNAME,
                settings.ZADARA_PROVISIONER_PASSWORD,
                settings.ZADARA_PROVISIONER_PROJECT or None,
            )
        except ZadaraError as err:
            hint = ''
            if err.code == 'mfa_required':
                hint = ' The account has MFA on; an unattended login cannot answer it.'
            raise CommandError(f'Sign-in failed: {err.code}: {err.message}.{hint}')

        self.stdout.write(
            f'Signed in as {result.user_name} — scope {result.scope} '
            f'({result.project_name or result.account_name}), roles: {", ".join(result.roles) or "none"}'
        )
        token = result.token

        failures = 0
        domains = self._try('accounts', lambda: cloud.list_domains(token))
        if domains is None:
            failures += 1
        else:
            self._ok('accounts', f'{len(domains)} visible')

        for what, read in (('vms', lambda: resources.list_vms(token)), ('volumes', lambda: resources.list_volumes(token))):
            rows = self._try(what, read)
            if rows is None:
                failures += 1
            else:
                self._ok(what, f'{len(rows)} visible')

        vpc = self._try('vpc', lambda: cloud.is_vpc_project(token, ''))
        if vpc is None:
            failures += 1
        else:
            self._ok('vpc', 'VPC project list readable')

        if options['account']:
            failures += self._account(token, options['account'])

        if failures:
            raise CommandError(f'{failures} check(s) failed — see the policy named next to each.')

        self.stdout.write(self.style.SUCCESS(
            'All reads work. Write rights are not tested (this command changes nothing); '
            'a missing one shows on the first order as a "forbidden" provisioning error.'
        ))

    def _account(self, token: str, name: str) -> int:
        domain = self._try('accounts', lambda: cloud.find_domain(token, name))
        if domain is None:
            return 1
        if not domain:
            raise CommandError(f'No cloud account named "{name}".')

        failures = 0
        domain_id = str(domain.get('id'))
        project = self._try('projects', lambda: cloud.find_project(token, domain_id, name))
        if project is None:
            failures += 1
        else:
            self._ok('projects', f'{name}: project {"found" if project else "not found"}')

        names = self._try('quotas', lambda: cloud.domain_quota_names(token, domain_id))
        if names is None:
            failures += 1
        else:
            self._ok('quotas', f'{name}: {len(names)} quota keys')

        return failures

    def _try(self, what: str, read):
        """The read's result, or None after printing why it failed. A missing
        account is `False` from the caller's lookup, never None."""
        try:
            result = read()
        except ZadaraError as err:
            hint = f' → needs {POLICY_HINT[what]}' if err.code == 'forbidden' else ''
            self.stdout.write(self.style.ERROR(f'  ✗ {what}: {err.code}: {err.message}{hint}'))
            return None

        return False if result is None else result

    def _ok(self, what: str, detail: str):
        self.stdout.write(self.style.SUCCESS(f'  ✓ {what}: {detail}'))
