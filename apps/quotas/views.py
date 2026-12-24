"""
Quota endpoints (spec §3.7): how much of the account's allowance is used.

The cloud keeps the ceilings on the ACCOUNT and the consumption on each
PROJECT, so a useful page needs both: the project answers "what am I using",
the account answers "how close are we to the limit". Both are read with the
caller's own token — a user's right to see their own allowance is the cloud's
decision, not ours — with one exception.

A self-service account (one an order of ours created) has its quotas set by us,
and its user is a plain member, whom the cloud refuses the account document.
For those accounts the account half is read with the service token — for the
caller's own account only — and the cloud's own machines (a VPC's DNS server)
are taken out of both halves, ceilings included, since we raised the ceilings
by exactly that: the page shows what was paid for, as the rest of the cabinet
does. Other accounts are shown as the cloud reports them.
"""

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts import system_resources
from apps.authentication import vault
from apps.common.concurrency import gather
from apps.common.exceptions import AppError
from apps.integrations.zadara import resources as zadara_resources
from apps.integrations.zadara import service as zadara_service
from apps.integrations.zadara.exceptions import ZadaraError
from apps.orders.models import Order


class UserQuotaView(APIView):
    """
    GET /api/v1/user/quotas — the current project's usage next to the account's
    ceilings.

    Each half is fetched independently: a member who may not read the account
    document still gets their project numbers, and the missing half is named in
    `meta.unavailable` instead of blanking the page.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        token = vault.get(request.session.session_key) if request.session.session_key else None
        if not token:
            raise AppError(message='Session expired, please sign in again.', code='session_expired', status_code=401)

        project_id = request.session.get('zadara_project_id')
        account = (request.user.account or '').strip()
        unavailable = []

        # Read here, not in the fetch below: that runs on a worker thread, and a
        # database query belongs to the request's own connection.
        managed_domains = set(
            Order.objects.filter(status=Order.ACTIVE, account_name__iexact=account)
            .exclude(zadara_domain_id='')
            .values_list('zadara_domain_id', flat=True)
        ) if account else set()

        # What the cloud's machines hold, per project: set by account_half for a
        # self-service account, used afterwards on the project half too.
        system_held = {}

        # The account's quota document needs its domain id first, so that pair
        # stays sequential; the project's document does not depend on either and
        # runs alongside them.
        def account_half():
            domain_id = zadara_service.resolve_domain_id(account) if account else None
            if not domain_id:
                return None
            if domain_id not in managed_domains:
                return zadara_resources.list_domain_quotas(token, domain_id)

            service_token = zadara_service.get_service_token()
            rows = zadara_resources.list_domain_quotas(service_token, domain_id)
            try:
                project_ids = list(zadara_service.list_domain_projects(domain_id))
                vms = zadara_resources.list_vms(service_token)
                volumes = zadara_resources.list_volumes(service_token, label_media=False)
            except ZadaraError:
                # Without the machine list the numbers stay as the cloud has
                # them, the DNS machine included, rather than none at all.
                unavailable.append('system')
                return rows

            for pid in project_ids:
                system_held[pid] = system_resources.quota_held(vms, volumes, [pid])
            held = system_resources.quota_held(vms, volumes, project_ids)

            return system_resources.without_system_quota(rows, held)

        sources = {'account': account_half}
        if project_id:
            sources['project'] = lambda: zadara_resources.list_project_quotas(token, project_id)
        else:
            unavailable.append('project')

        results = gather(sources)

        project = results['project'].value if 'project' in results else None
        account_quotas = results['account'].value
        if project is not None and project_id in system_held:
            # The project's own ceilings were not raised for the DNS machine;
            # only what it holds comes out.
            project = system_resources.without_system_quota(project, system_held[project_id], limits=False)
        unavailable += [name for name, result in results.items() if not result.ok or result.value is None]

        if project is None and account_quotas is None:
            raise AppError(message='Failed to load quotas', code='upstream_error', status_code=502)

        # Only the rows with a real ceiling can be "close to full" — the rest
        # are unlimited on this cluster and must not be reported as pressure.
        limited = [q for q in (account_quotas or []) if not q['unlimited']]

        return Response(
            {
                'data': {
                    'project': project,
                    'account': account_quotas,
                },
                'meta': {
                    'account': account,
                    'project': request.session.get('zadara_project_name'),
                    'limitsSet': len(limited),
                    'nearLimit': sum(1 for q in limited if (q['usedPercent'] or 0) >= 80),
                    'unavailable': sorted(set(unavailable)),
                },
            }
        )
