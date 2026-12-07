"""
Paylov Merchant API — the calls WE make (developer.paylov.uz).

Only what the order flow needs: a transaction's status (to confirm a callback
against Paylov's own records) and cancel (refunds, used once approval lands),
plus onboarding, which turns Paylov's one-off token into API credentials.

Auth is either a ready Bearer token from settings, or the OAuth2 password grant
(Basic consumer_key:consumer_secret → access token for an hour). An issued
token is kept in the cache encrypted with the vault's key: Redis is shared, and
a merchant token there is a key to refunds.

Responses come in one envelope, `{"result": ..., "error": {"code", "message"}}`;
anything else is reported as `upstream_error`.
"""

import logging

import requests
from django.conf import settings
from django.core.cache import cache

from apps.authentication.vault import fernet

from .exceptions import PaylovError

logger = logging.getLogger('paylov')

TOKEN_PATH = '/merchant/oauth2/token/'
TRANSACTIONS_PATH = '/merchant/getTransactions/'
CANCEL_PATH = '/merchant/payment/cancel/'
ONBOARDING_PATH = '/merchant/onboarding/'

_TOKEN_CACHE_KEY = 'paylov:access_token'
# Ask for a new token a little before Paylov stops accepting the old one.
_TOKEN_MARGIN_SECONDS = 120


def is_configured() -> bool:
    if not settings.PAYLOV_API_URL:
        return False
    if settings.PAYLOV_ACCESS_TOKEN:
        return True

    return all(
        (
            settings.PAYLOV_CONSUMER_KEY,
            settings.PAYLOV_CONSUMER_SECRET,
            settings.PAYLOV_USERNAME,
            settings.PAYLOV_PASSWORD,
        )
    )


def _url(path: str) -> str:
    base = settings.PAYLOV_API_URL
    if not base:
        raise PaylovError('not_configured', 'PAYLOV_API_URL is not set')

    return f'{base.rstrip("/")}{path}'


def _send(method: str, path: str, **kwargs) -> requests.Response:
    try:
        return requests.request(method, _url(path), timeout=settings.PAYLOV_HTTP_TIMEOUT, **kwargs)
    except requests.Timeout:
        raise PaylovError('timeout', 'Paylov did not answer in time')
    except requests.RequestException as err:
        logger.warning('paylov %s %s failed: %s', method, path, type(err).__name__)
        raise PaylovError('network_error', 'Could not reach Paylov')


def _body(resp: requests.Response) -> dict:
    try:
        body = resp.json()
    except ValueError:
        body = None

    if not isinstance(body, dict):
        raise PaylovError('upstream_error', f'Paylov answered {resp.status_code} without JSON', resp.status_code)

    error = body.get('error')
    if error:
        if isinstance(error, dict):
            code = str(error.get('code') or 'upstream_error')
            message = str(error.get('message') or code)
        else:
            code, message = 'upstream_error', str(error)
        raise PaylovError(code, message, resp.status_code)

    if not resp.ok:
        raise PaylovError('upstream_error', f'Paylov answered {resp.status_code}', resp.status_code)

    return body


def _payload(body: dict) -> dict:
    """The useful part: under `result` when enveloped, the body itself if not."""
    result = body.get('result')

    return result if isinstance(result, dict) else body


# -- Token ------------------------------------------------------------------- #


def _issue_token() -> str:
    resp = _send(
        'POST',
        TOKEN_PATH,
        auth=(settings.PAYLOV_CONSUMER_KEY, settings.PAYLOV_CONSUMER_SECRET),
        json={
            'grant_type': 'password',
            'username': settings.PAYLOV_USERNAME,
            'password': settings.PAYLOV_PASSWORD,
        },
    )
    data = _payload(_body(resp))
    token = data.get('access_token')
    if not token:
        raise PaylovError('upstream_error', 'Paylov issued no access token')

    try:
        lifetime = int(data.get('expires_in') or 3600)
    except (TypeError, ValueError):
        lifetime = 3600

    cache.set(
        _TOKEN_CACHE_KEY,
        fernet().encrypt(str(token).encode()).decode(),
        timeout=max(60, lifetime - _TOKEN_MARGIN_SECONDS),
    )
    logger.info('paylov access token issued (lifetime %ss)', lifetime)

    return str(token)


def access_token(force: bool = False) -> str:
    if settings.PAYLOV_ACCESS_TOKEN:
        return settings.PAYLOV_ACCESS_TOKEN

    if not is_configured():
        raise PaylovError('not_configured', 'Paylov API credentials are not set')

    if not force:
        cached = cache.get(_TOKEN_CACHE_KEY)
        if cached:
            try:
                return fernet().decrypt(cached.encode()).decode()
            except Exception:
                cache.delete(_TOKEN_CACHE_KEY)

    return _issue_token()


def _authorized(method: str, path: str, **kwargs) -> dict:
    """One call with the current token; on a 401, one more with a fresh one."""
    resp = _send(method, path, headers={'Authorization': f'Bearer {access_token()}'}, **kwargs)

    if resp.status_code == 401 and not settings.PAYLOV_ACCESS_TOKEN:
        cache.delete(_TOKEN_CACHE_KEY)
        resp = _send(method, path, headers={'Authorization': f'Bearer {access_token(force=True)}'}, **kwargs)

    return _body(resp)


# -- Transactions ------------------------------------------------------------ #


def get_transaction(transaction_id: str) -> dict | None:
    """Paylov's record of one transaction, or None when it has none.

    Statuses as Paylov spells them: created, transfer, pending, waiting,
    payed, failed, cancel, refunded.
    """
    body = _authorized('GET', TRANSACTIONS_PATH, params={'id': transaction_id})
    items = (_payload(body) or {}).get('transactions') or []

    return items[0] if items and isinstance(items[0], dict) else None


def cancel(transaction_id: str) -> dict:
    """Give the money back (whole transaction). Irreversible."""
    body = _authorized('POST', CANCEL_PATH, json={'transactionId': transaction_id})

    return _payload(body)


# -- Onboarding -------------------------------------------------------------- #


def onboarding_check(token: str) -> dict:
    """Whether an onboarding token is valid. Read-only: it does not use it up."""
    return _payload(_body(_send('GET', ONBOARDING_PATH, params={'token': token})))


def onboarding_register(token: str, username: str, password: str) -> dict:
    """Exchange the onboarding token for consumer_key / consumer_secret.

    Paylov shows the secret exactly once — the caller must store it now.
    """
    resp = _send('POST', ONBOARDING_PATH, params={'token': token}, json={'username': username, 'password': password})

    return _payload(_body(resp))
