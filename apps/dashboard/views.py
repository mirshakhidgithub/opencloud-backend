"""Dashboard summary (spec §3.2): the numbers behind the console home page."""

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts import system_resources
from apps.authentication import vault
from apps.common.concurrency import gather
from apps.common.exceptions import AppError
from apps.integrations.zadara import resources as zadara_resources
from apps.integrations.zadara.exceptions import ZadaraError

RUNNING = ('active', 'running')


class DashboardView(APIView):
    """
    GET /api/v1/user/dashboard — counts for the current project.

    Read with the user's own project-scoped token, so the answer is naturally
    limited to what they may see. Each section is fetched independently and a
    refusal degrades that section only: a user without volume rights should
    still get their machine count rather than an empty page.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        token = vault.get(request.session.session_key) if request.session.session_key else None
        if not token:
            raise AppError(message='Session expired, please sign in again.', code='session_expired', status_code=401)

        summary = {}

        # Four unrelated reads: fetched together, since the page cannot render
        # until the slowest of them lands either way.
        results = gather(
            {
                'vms': lambda: zadara_resources.list_vms(token),
                'storage': lambda: zadara_resources.list_volumes(token),
                'networks': lambda: zadara_resources.list_vpcs(token),
                'alarms': lambda: zadara_resources.list_alarms(token),
            }
        )
        unavailable = [name for name, result in results.items() if not result.ok]

        # The cloud's own machines (a VPC's DNS server) and their disks are not
        # the client's, so they are not in the client's totals either.
        all_vms = results['vms'].value
        vms = system_resources.without_system_vms(all_vms) if all_vms is not None else None
        summary['vms'] = (
            {
                'total': len(vms),
                'running': sum(1 for v in vms if v['status'].lower() in RUNNING),
                'vcpus': sum(v['vcpus'] for v in vms),
                'ramMB': sum(v['ramMB'] for v in vms),
                'withPublicIp': sum(1 for v in vms if v.get('publicIps')),
            }
            if vms is not None
            else None
        )

        volumes = results['storage'].value
        if volumes is not None and all_vms is not None:
            volumes = system_resources.without_system_volumes(volumes, all_vms)
        summary['storage'] = (
            {
                'volumes': len(volumes),
                'totalGiB': sum(v['sizeGiB'] for v in volumes),
                'attached': sum(1 for v in volumes if v['attachmentStatus'] == 'in-use'),
                'media': zadara_resources.media_totals(volumes),
            }
            if volumes is not None
            else None
        )

        vpcs = results['networks'].value
        summary['networks'] = {'vpcs': len(vpcs)} if vpcs is not None else None

        alarms = results['alarms'].value
        summary['alarms'] = (
            {
                'open': sum(1 for a in alarms if a['state'] != 'closed'),
                'total': len(alarms),
            }
            if alarms is not None
            else None
        )

        return Response(
            {
                'data': summary,
                'meta': {
                    'project': request.session.get('zadara_project_name'),
                    'unavailable': unavailable,
                },
            }
        )


class DashboardMetricsView(APIView):
    """
    GET /api/v1/user/dashboard/metrics?period=… — utilisation of the whole
    current project, aggregated by the cloud rather than summed by us.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        token = vault.get(request.session.session_key) if request.session.session_key else None
        if not token:
            raise AppError(message='Session expired, please sign in again.', code='session_expired', status_code=401)

        project_id = request.session.get('zadara_project_id')
        if not project_id:
            raise AppError(
                message='This session has no project scope, so there is nothing to chart.',
                code='no_project_scope',
                status_code=409,
            )

        period = (request.query_params.get('period') or '24h').strip()

        try:
            metrics = zadara_resources.get_project_metrics(token, project_id, period)
        except ZadaraError as err:
            status = 400 if err.code == 'invalid_request' else 502
            raise AppError(message='Failed to load project utilisation', code=err.code, status_code=status)

        return Response({'data': metrics})
