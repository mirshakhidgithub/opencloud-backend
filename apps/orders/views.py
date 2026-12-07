"""
Paylov's callback: POST /api/v1/payments/paylov/callback (JSON-RPC 2.0).

A plain Django view, not DRF, on purpose: the project's DRF renderer wraps every
answer in our `{"data": ...}` envelope, and Paylov expects bare JSON-RPC. It is
also not a browser request, so it carries neither our session nor a CSRF token —
the Basic auth Paylov registered for this URL is what lets it in.
"""

import base64
import binascii
import hmac
import json
import logging

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import services

logger = logging.getLogger('payments')

METHODS = {
    'transaction.check': services.check,
    'transaction.perform': services.perform,
    # A notification (no `id`): Paylov checks only for a 2xx, and retries up
    # to 3 times, 60 s apart, on anything else.
    'transaction.cancel': services.cancel,
}


def _credentials(request) -> tuple[str, str] | None:
    header = request.META.get('HTTP_AUTHORIZATION', '')
    scheme, _, encoded = header.partition(' ')
    if scheme.lower() != 'basic' or not encoded:
        return None

    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode('utf-8')
    except (binascii.Error, UnicodeDecodeError):
        return None

    login, sep, password = decoded.partition(':')

    return (login, password) if sep else None


def _authorized(request) -> bool:
    expected_login = settings.PAYLOV_CALLBACK_LOGIN
    expected_password = settings.PAYLOV_CALLBACK_PASSWORD
    if not expected_login or not expected_password:
        # Fail closed: an unconfigured secret must not mean "anyone may pay".
        logger.error('paylov callback refused: PAYLOV_CALLBACK_LOGIN/PASSWORD are not set')
        return False

    given = _credentials(request)
    if given is None:
        return False

    # Both compared, always, in constant time: no early exit on the login.
    login_ok = hmac.compare_digest(given[0].encode(), expected_login.encode())
    password_ok = hmac.compare_digest(given[1].encode(), expected_password.encode())

    return login_ok and password_ok


def _rpc_error(rpc_id, code: int, message: str) -> JsonResponse:
    return JsonResponse({'jsonrpc': '2.0', 'id': rpc_id, 'error': {'code': code, 'message': message}})


@csrf_exempt
@require_POST
def paylov_callback(request):
    if not _authorized(request):
        logger.warning('paylov callback: bad or missing credentials from %s', request.META.get('REMOTE_ADDR'))
        response = HttpResponse(status=401)
        response['WWW-Authenticate'] = 'Basic realm="paylov"'
        return response

    try:
        body = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        return _rpc_error(None, -32700, 'Parse error')

    if not isinstance(body, dict):
        return _rpc_error(None, -32600, 'Invalid Request')

    rpc_id = body.get('id')
    handler = METHODS.get(body.get('method'))
    if handler is None:
        return _rpc_error(rpc_id, -32601, 'Method not found')

    params = body.get('params')
    if not isinstance(params, dict):
        return _rpc_error(rpc_id, -32602, 'Invalid params')

    answer = handler(params)

    return JsonResponse({'jsonrpc': '2.0', 'id': rpc_id, 'result': {'status': answer.status, 'statusText': answer.text}})
