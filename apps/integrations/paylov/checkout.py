"""
Paylov Checkout links (developer.paylov.uz/merchants/creating-payment-link).

A link is the payment page's address with the order's parameters inside it: a
URL query string, base64-encoded as a whole, appended to the checkout path.

It is built here and handed to the browser — which means a browser can just as
well build one of its own, with any amount it likes. So nothing in the link is
trusted: `transaction.check` compares what Paylov is about to take against the
amount stored on the order and refuses a mismatch.
"""

import base64
from urllib.parse import urlencode

from django.conf import settings

from .exceptions import PaylovError

UZS = 860


def return_url(order_id: int, base: str | None = None) -> str:
    """Where the customer lands after paying. Says which order, nothing more:
    the page has to ask the backend whether the money actually arrived."""
    base = base or settings.PAYLOV_RETURN_URL
    separator = '&' if '?' in base else '?'

    return f'{base}{separator}order={order_id}'


def payment_url(order_id: int, amount_tiyin: int, *, currency: int = UZS, return_to: str | None = None) -> str:
    merchant_id = settings.PAYLOV_MERCHANT_ID
    if not merchant_id:
        raise PaylovError('not_configured', 'PAYLOV_MERCHANT_ID is not set')
    if amount_tiyin <= 0:
        raise ValueError('An order must cost something to be paid for.')

    # Tiyin, not sum: amounts are integers end to end, and a float never gets
    # near money. `amount_in_tiyin=True` tells Paylov which unit this is.
    params = [
        ('merchant_id', merchant_id),
        ('amount', amount_tiyin),
        ('amount_in_tiyin', 'True'),
        ('currency_id', currency),
        ('account.order_id', order_id),
        ('return_url', return_url(order_id, return_to)),
    ]
    encoded = base64.b64encode(urlencode(params).encode()).decode()

    return f'{settings.PAYLOV_CHECKOUT_URL.rstrip("/")}/{encoded}'
