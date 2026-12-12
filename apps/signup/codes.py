"""
One-time sign-in codes sent by e-mail.

Six digits, ten minutes, five tries. The code is never stored: the cache holds an
HMAC of it (keyed by SECRET_KEY), so a Redis dump yields nothing to type in.
A resend is held back for a minute, so the endpoint cannot be used to flood an
inbox — which is also why `issue` returning None is not reported to the caller.
"""

import hashlib
import hmac
import secrets
import time

from django.conf import settings
from django.core.cache import cache

TTL_SECONDS = 10 * 60
MAX_ATTEMPTS = 5
RESEND_SECONDS = 60

_CODE_PREFIX = 'signup_code:'
_COOLDOWN_PREFIX = 'signup_code_sent:'


def _email_key(email: str) -> str:
    # Hashed so an address never appears as a cache key in plain text.
    return hashlib.sha256(email.encode()).hexdigest()


def _digest(email: str, code: str) -> str:
    return hmac.new(settings.SECRET_KEY.encode(), f'{email}:{code}'.encode(), hashlib.sha256).hexdigest()


def issue(email: str) -> str | None:
    """A fresh code for this address, or None while the last one is too recent."""
    key = _email_key(email)
    if not cache.add(f'{_COOLDOWN_PREFIX}{key}', 1, timeout=RESEND_SECONDS):
        return None

    code = f'{secrets.randbelow(10**6):06d}'
    cache.set(
        f'{_CODE_PREFIX}{key}',
        {'digest': _digest(email, code), 'attempts': 0, 'expires': time.time() + TTL_SECONDS},
        timeout=TTL_SECONDS,
    )

    return code


def consume(email: str, code: str) -> bool:
    """True once, for the right code. A wrong one counts against the limit."""
    cache_key = f'{_CODE_PREFIX}{_email_key(email)}'
    entry = cache.get(cache_key)
    if not entry:
        return False

    code = (code or '').strip()
    if code.isdigit() and len(code) == 6 and hmac.compare_digest(entry['digest'], _digest(email, code)):
        cache.delete(cache_key)
        return True

    entry['attempts'] += 1
    remaining = int(entry['expires'] - time.time())
    if entry['attempts'] >= MAX_ATTEMPTS or remaining <= 0:
        cache.delete(cache_key)
    else:
        cache.set(cache_key, entry, timeout=remaining)

    return False
