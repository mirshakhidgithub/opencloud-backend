"""Compute endpoints (spec §3.3): user VM listing, detail and actions."""

from cryptography.fernet import InvalidToken
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts import system_resources
from apps.audit.models import AuditLog
from apps.audit.services import record
from apps.authentication import vault
from apps.common.exceptions import AppError
from apps.integrations.zadara import launch as zadara_launch
from apps.integrations.zadara import resources as zadara_resources
from apps.integrations.zadara.exceptions import ZadaraError

from . import launch
from .models import ConsolePassword, MachineKey

# Zadara error code → the status we answer with.
_STATUS_BY_CODE = {
    'forbidden': 403,
    'console_forbidden': 403,
    'console_unavailable': 502,
    'not_found': 404,
    'conflict': 409,
    'protected': 409,
    'invalid_request': 400,
    'invalid_credentials': 401,
}


def _token(request) -> str:
    token = vault.get(request.session.session_key) if request.session.session_key else None
    if not token:
        raise AppError(message='Session expired, please sign in again.', code='session_expired', status_code=401)

    return token


def _fail(err: ZadaraError, fallback: str):
    raise AppError(
        message=err.message or fallback,
        code=err.code,
        status_code=_STATUS_BY_CODE.get(err.code, 502),
    )


def _hidden() -> AppError:
    # The cloud's own machines (a VPC's DNS server) are not the client's: as
    # absent by id as they are from the list.
    return AppError(message='Virtual machine not found.', code='not_found', status_code=404)


def _refuse_system_vm(token: str, vm_id: str) -> None:
    """Before acting on a machine: one read to make sure it is not the cloud's."""
    try:
        vm = zadara_resources.get_vm(token, vm_id)
    except ZadaraError as err:
        _fail(err, 'Failed to load the virtual machine')
    if system_resources.is_system_vm(vm):
        raise _hidden()


class VmListView(APIView):
    """GET /api/v1/user/vms — VMs of the user's current project."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        token = _token(request)

        try:
            # with_disks: the list shows the storage each machine uses and the
            # medium under it, which lives on the volumes rather than the VM.
            vms = zadara_resources.list_vms(token, with_disks=True)
        except ZadaraError as err:
            if err.code == 'forbidden':
                raise AppError(
                    message='No project-scoped access to virtual machines.',
                    code='forbidden',
                    status_code=403,
                )
            raise AppError(message='Failed to load virtual machines', code=err.code, status_code=502)

        vms = system_resources.without_system_vms(vms)

        return Response(
            {
                'data': vms,
                'meta': {
                    'total': len(vms),
                    # False when the volume list was refused, so the client can
                    # fall back to the root-disk size instead of showing blanks.
                    'diskInfo': any(vm.get('diskGiB') is not None for vm in vms),
                },
            }
        )


class VmCreateOptionsView(APIView):
    """GET /api/v1/user/vms/create-options — what a new machine can be made of,
    limited to what the account has left."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        offer = launch.options(request, _token(request))
        # The project's Windows key opens nothing for the client: not a choice.
        offer['keyPairs'] = [k for k in offer['keyPairs'] if not k['windows']]
        return Response({'data': offer})


class VmCreateView(APIView):
    """POST /api/v1/user/vms/create — make a machine with the user's own token.

    The offer is rebuilt here rather than trusted from the browser: sizes, disk
    and addresses are checked against what the account has left right now.
    Audited, successful or not.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        token = _token(request)
        offer = launch.options(request, token)
        plan = launch.validate(request.data if isinstance(request.data, dict) else {}, offer)
        name = plan['create']['name']
        summary = plan['summary']

        key_id = ''
        if plan['new_key']:
            try:
                added = zadara_launch.import_key_pair(token, plan['new_key']['name'], plan['new_key']['publicKey'])
                key_id = added.get('id', '')
            except ZadaraError as err:
                record(request, 'keypair.create', resource_type='keypair', resource_name=plan['new_key']['name'],
                       outcome=AuditLog.FAILURE, error_code=err.code)
                _fail(err, 'The cloud did not accept this SSH key')
            record(request, 'keypair.create', resource_type='keypair', resource_name=plan['new_key']['name'])

        project_key = None
        if plan['windows_key']:
            project_key = _windows_key(request, token, offer)
            plan['create']['key_pair'] = project_key.key_name

        access_group = plan['access_group']
        group_id = None
        if access_group:
            group_id = _create_access_group(request, token, access_group)
            plan['create']['security_group_ids'] = [*plan['create']['security_group_ids'], group_id]

        try:
            vm = zadara_launch.create_vm(token, **plan['create'])
        except ZadaraError as err:
            record(request, 'vm.create', resource_type='vm', resource_name=name, outcome=AuditLog.FAILURE,
                   error_code=err.code, detail=summary)
            if group_id:
                # Made for this machine alone: no machine, no group.
                zadara_launch.delete_security_group(token, group_id, quiet=True)
            _fail(err, 'The cloud did not create the machine')

        record(request, 'vm.create', resource_type='vm', resource_id=vm['id'], resource_name=name, detail=summary)

        made = plan['made_key']
        if project_key is not None:
            MachineKey.objects.update_or_create(
                vm_id=vm['id'],
                defaults={'key_name': project_key.key_name, 'key_id': project_key.key_id, 'private_key': '',
                          'project_key': project_key},
            )
        elif made:
            # A key made for this machine goes with it.
            MachineKey.objects.update_or_create(
                vm_id=vm['id'], defaults={'key_name': made['name'], 'key_id': key_id, 'private_key': ''}
            )

        if plan['console_password']:
            ConsolePassword.objects.update_or_create(
                vm_id=vm['id'],
                defaults={'login': plan['login'], 'password': launch.seal(plan['console_password'])},
            )

        public_ip = None
        public_ip_status = 'none'
        if plan['public_ip']:
            public_ip, public_ip_status = _attach_public_ip(request, token, vm['id'], name, vm.pop('portId', None))
        vm.pop('portId', None)

        return Response(
            {
                'data': vm,
                'meta': {
                    'login': plan['login'],
                    'consolePassword': bool(plan['console_password']),
                    'publicIp': public_ip,
                    'publicIpStatus': public_ip_status,
                },
            },
            status=201,
        )


def _windows_key(request, token: str, offer: dict):
    """The project's Windows key, made the first time; audited when made."""
    project_id = request.session.get('zadara_project_id') or ''
    try:
        key, added = launch.project_windows_key(token, project_id, offer['keyPairs'])
    except ZadaraError as err:
        record(request, 'keypair.create', resource_type='keypair', resource_name=launch.WINDOWS_KEY_NAME,
               outcome=AuditLog.FAILURE, error_code=err.code)
        _fail(err, 'The cloud did not accept the Windows key')
    if added:
        record(request, 'keypair.create', resource_type='keypair', resource_name=key.key_name,
               detail={'windows': True})
    return key


def _create_access_group(request, token: str, group: dict) -> str:
    ingress = [zadara_launch.tcp_from_anywhere(port, label.upper()) for port, label in zip(group['ports'], group['labels'])]
    try:
        group_id = zadara_launch.create_security_group(
            token, name=group['name'], vpc_id=group['vpc_id'], description=group['description'], ingress=ingress
        )
    except ZadaraError as err:
        record(request, 'sg.create', resource_type='security_group', resource_name=group['name'],
               outcome=AuditLog.FAILURE, error_code=err.code, detail={'ports': group['ports']})
        _fail(err, 'The cloud did not create the security group')
    record(request, 'sg.create', resource_type='security_group', resource_id=group_id, resource_name=group['name'],
           detail={'ports': group['ports']})
    return group_id


def _attach_public_ip(request, token: str, vm_id: str, name: str, port: str | None):
    """(address, status): 'attached', 'pending' (no network interface yet, so
    the client retries) or 'failed'."""
    project_id = request.session.get('zadara_project_id')
    port = port or launch.wait_for_port(token, vm_id)
    if not port or not project_id:
        return None, 'pending'

    try:
        eip = launch.attach_public_ip(token, project_id, port)
    except ZadaraError as err:
        record(request, 'eip.attach', resource_type='vm', resource_id=vm_id, resource_name=name,
               outcome=AuditLog.FAILURE, error_code=err.code)
        return None, 'failed'

    record(request, 'eip.attach', resource_type='vm', resource_id=vm_id, resource_name=name,
           detail={'publicIp': eip['publicIp']})
    return eip['publicIp'], 'attached'


class VmPublicIpView(APIView):
    """POST /api/v1/user/vms/{id}/public-ip — give a machine a public address,
    within what the account may hold."""

    permission_classes = [IsAuthenticated]

    def post(self, request, vm_id: str):
        token = _token(request)
        offer = launch.options(request, token)
        if not offer['publicIp']['available']:
            raise AppError(message='The account has no public addresses left.', code='limit_reached', status_code=400)

        _refuse_system_vm(token, vm_id)
        try:
            vm = zadara_resources.get_vm(token, vm_id)
        except ZadaraError as err:
            _fail(err, 'Failed to load the virtual machine')
        if vm.get('publicIps'):
            raise AppError(message='This machine already has a public address.', code='conflict', status_code=409)

        name = (request.data.get('name') or vm.get('name') or '').strip()
        public_ip, status = _attach_public_ip(request, token, vm_id, name, None)
        if status == 'pending':
            raise AppError(message='The machine is not on the network yet; try again in a minute.',
                           code='not_ready', status_code=409)
        if status == 'failed':
            raise AppError(message='The cloud did not attach a public address.', code='upstream_error',
                           status_code=502)

        return Response({'data': {'publicIp': public_ip}})


def _image_os(token: str, image_id: str | None) -> str | None:
    """'windows' or 'linux' from the image catalogue; None when unknown."""
    if not image_id:
        return None
    try:
        image = next((i for i in zadara_launch.list_images(token) if i['id'] == image_id), None)
    except ZadaraError:
        return None
    return image['os'] if image else None


class VmPasswordDataView(APIView):
    """POST /api/v1/user/vms/{id}/password-data — a Windows machine's
    administrator password, still encrypted with the client's key: it is
    decrypted in their browser, and the private key never reaches us."""

    permission_classes = [IsAuthenticated]

    def post(self, request, vm_id: str):
        token = _token(request)
        _refuse_system_vm(token, vm_id)
        name = (request.data.get('name') or '').strip()

        try:
            data = zadara_launch.get_password_data(token, vm_id)
        except ZadaraError as err:
            record(request, 'vm.password_data', resource_type='vm', resource_id=vm_id, resource_name=name,
                   outcome=AuditLog.FAILURE, error_code=err.code)
            _fail(err, 'The cloud did not give the password')

        record(request, 'vm.password_data', resource_type='vm', resource_id=vm_id, resource_name=name,
               detail={'ready': bool(data)})
        return Response({'data': {'passwordData': data}})


class VmPasswordView(APIView):
    """POST /api/v1/user/vms/{id}/password — a Windows machine's administrator
    password, decrypted with the key the cabinet kept for it: its project's
    Windows key, or for an older machine its own. Only
    for whoever the cloud lets read the machine; the password is not stored
    and never written to the audit log."""

    permission_classes = [IsAuthenticated]

    def post(self, request, vm_id: str):
        token = _token(request)
        _refuse_system_vm(token, vm_id)
        name = (request.data.get('name') or '').strip()

        made = MachineKey.objects.filter(vm_id=vm_id).select_related('project_key').first()
        if made is None or not made.sealed_key:
            raise AppError(message='No key is kept for this machine: use the key file.', code='no_saved_key',
                           status_code=404)

        try:
            data = zadara_launch.get_password_data(token, vm_id)
        except ZadaraError as err:
            record(request, 'vm.password', resource_type='vm', resource_id=vm_id, resource_name=name,
                   outcome=AuditLog.FAILURE, error_code=err.code)
            _fail(err, 'The cloud did not give the password')

        password = None
        if data:
            try:
                password = launch.decrypt_windows_password(made.sealed_key, data)
            except (ValueError, TypeError, InvalidToken):
                record(request, 'vm.password', resource_type='vm', resource_id=vm_id, resource_name=name,
                       outcome=AuditLog.FAILURE, error_code='wrong_key')
                raise AppError(message='The kept key does not open this password.', code='wrong_key',
                               status_code=409)

        record(request, 'vm.password', resource_type='vm', resource_id=vm_id, resource_name=name,
               detail={'ready': bool(password)})
        return Response({'data': {'password': password}})


class VmConsolePasswordView(APIView):
    """POST /api/v1/user/vms/{id}/console-password — the password a Linux
    machine was made with, for its screen. Only for whoever the cloud lets read
    the machine; every showing is audited, the password itself never is."""

    permission_classes = [IsAuthenticated]

    def post(self, request, vm_id: str):
        token = _token(request)
        _refuse_system_vm(token, vm_id)
        name = (request.data.get('name') or '').strip()

        kept = ConsolePassword.objects.filter(vm_id=vm_id).first()
        if kept is None:
            raise AppError(message='No password is kept for this machine.', code='no_saved_password', status_code=404)

        password = launch.unseal(kept.password)
        record(request, 'vm.console_password', resource_type='vm', resource_id=vm_id, resource_name=name)
        return Response({'data': {'login': kept.login, 'password': password}})


class VmDetailView(APIView):
    """GET /api/v1/user/vms/{id} — one machine, with the details a card needs;
    DELETE removes it."""

    permission_classes = [IsAuthenticated]

    def get(self, request, vm_id: str):
        token = _token(request)

        try:
            vm = zadara_resources.get_vm(token, vm_id)
        except ZadaraError as err:
            _fail(err, 'Failed to load the virtual machine')

        if system_resources.is_system_vm(vm):
            raise _hidden()

        vm['os'] = _image_os(token, vm.get('imageId'))
        made = MachineKey.objects.filter(vm_id=vm_id).select_related('project_key').first()
        vm['passwordKept'] = bool(made and made.sealed_key)
        vm['consolePassword'] = ConsolePassword.objects.filter(vm_id=vm_id).exists()
        return Response({'data': vm})

    def delete(self, request, vm_id: str):
        """Delete the machine, with its public addresses and its own access group."""
        token = _token(request)
        _refuse_system_vm(token, vm_id)
        name = (request.data.get('name') or '').strip()

        try:
            result = launch.remove_vm(token, vm_id, unprotect=bool(request.data.get('removeProtection')))
        except ZadaraError as err:
            record(request, 'vm.delete', resource_type='vm', resource_id=vm_id, resource_name=name,
                   outcome=AuditLog.FAILURE, error_code=err.code)
            _fail(err, 'The cloud did not delete the machine')

        launch.remove_machine_key(token, vm_id, result)
        ConsolePassword.objects.filter(vm_id=vm_id).delete()
        record(request, 'vm.delete', resource_type='vm', resource_id=vm_id, resource_name=result['name'] or name,
               detail={k: result[k] for k in ('unprotected', 'releasedIps', 'deletedGroups', 'deletedKeys', 'leftovers',
                                               'gone')})

        return Response({'data': {'id': vm_id, **result}})


class VmActionView(APIView):
    """POST /api/v1/user/vms/{id}/actions — start, stop or reboot a machine.

    Every attempt is audited, successful or not: this is the first endpoint in
    the cabinet that changes something in the cloud.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request, vm_id: str):
        token = _token(request)
        action = (request.data.get('action') or '').strip().lower()
        force = bool(request.data.get('force'))

        if action not in zadara_resources.VM_ACTIONS:
            raise AppError(
                message=f'Unknown action. Expected one of: {", ".join(zadara_resources.VM_ACTIONS)}.',
                code='invalid_request',
                status_code=400,
            )

        # Named before the action so the audit entry is readable even if the
        # machine disappears right after.
        name = (request.data.get('name') or '').strip()

        _refuse_system_vm(token, vm_id)

        try:
            zadara_resources.vm_action(token, vm_id, action, force=force)
        except ZadaraError as err:
            record(
                request,
                f'vm.{action}',
                resource_type='vm',
                resource_id=vm_id,
                resource_name=name,
                outcome=AuditLog.FAILURE,
                error_code=err.code,
                detail={'force': force} if action == 'stop' else {},
            )
            _fail(err, 'The cloud refused this action')

        record(
            request,
            f'vm.{action}',
            resource_type='vm',
            resource_id=vm_id,
            resource_name=name,
            detail={'force': force} if action == 'stop' else {},
        )

        # The cloud applies the change asynchronously; the fresh state is what
        # the client should show while it settles.
        try:
            vm = zadara_resources.get_vm(token, vm_id)
        except ZadaraError:
            vm = {'id': vm_id, 'status': 'unknown'}

        return Response({'data': vm, 'meta': {'action': action}})


class VmConsoleView(APIView):
    """POST /api/v1/user/vms/{id}/console — open a VNC console session.

    A POST, not a GET: it makes the cloud hand out a session. Audited for the
    same reason — console access is as good as sitting at the machine.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request, vm_id: str):
        token = _token(request)
        name = (request.data.get('name') or '').strip()

        _refuse_system_vm(token, vm_id)

        try:
            session = zadara_resources.get_vm_console(token, vm_id)
        except ZadaraError as err:
            record(
                request,
                'vm.console',
                resource_type='vm',
                resource_id=vm_id,
                resource_name=name,
                outcome=AuditLog.FAILURE,
                error_code=err.code,
            )

            if err.code == 'console_forbidden':
                raise AppError(
                    message='Console access is not enabled for this machine. '
                    'The project owner has to allow it in the cloud console.',
                    code='console_forbidden',
                    status_code=403,
                )
            _fail(err, 'Could not open the console')

        record(request, 'vm.console', resource_type='vm', resource_id=vm_id, resource_name=name)

        return Response({'data': session})


class VmMetricsView(APIView):
    """
    GET /api/v1/user/vms/{id}/metrics?period=1h|6h|24h|7d|30d — utilisation
    history for one machine, read with the user's own token.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, vm_id: str):
        token = _token(request)
        period = (request.query_params.get('period') or '24h').strip()

        try:
            metrics = zadara_resources.get_vm_metrics(token, vm_id, period)
        except ZadaraError as err:
            _fail(err, 'Failed to load utilisation history')

        return Response({'data': metrics})
