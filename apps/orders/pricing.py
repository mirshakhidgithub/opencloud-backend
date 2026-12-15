"""
What a package costs.

A new customer orders against the DEFAULT price list — they have no account yet,
so no account's own list can apply to them. Prices are per unit per month, as in
`billing.rates`; a package is paid for `months` up front.

VAT goes through `billing.invoices.split_vat`, the one place that knows which
side of the price it sits on, so the configurator and the invoice cannot
disagree about tax.

Money stays `Decimal` here and leaves as a decimal string: the figure the
customer was quoted is the figure that becomes `amount_tiyin`, with no float in
between to shave a tiyin off.
"""

from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings

from apps.billing.invoices import split_vat, vat_rate
from apps.billing.models import Resource
from apps.billing.rates import rate_map, resolve_tariff

# What one order may hold. Not a capacity plan — a guard against a typo
# (10 000 vCPU) turning into an invoice someone actually pays.
#
# Only what the cloud can cap with a quota is sold up front: a prepaid package
# is enforced by the account's quotas. Snapshot storage has no capacity quota
# in the cloud, so it is not offered here.
MAX_QUANTITY = {
    Resource.VCPU: 128,
    Resource.RAM_GB: 1024,
    Resource.SSD_GB: 50_000,
    Resource.HDD_GB: 100_000,
    Resource.ELASTIC_IP: 32,
}

# A package has to be able to run at least one machine.
REQUIRED = (Resource.VCPU, Resource.RAM_GB)
DISKS = (Resource.SSD_GB, Resource.HDD_GB)

# Prepaid terms, in months.
TERMS = (1, 3, 6, 12)

_CENT = Decimal('0.01')


class QuoteError(ValueError):
    def __init__(self, message: str, field: str | None = None):
        super().__init__(message)
        self.message = message
        self.field = field


def _money(value: Decimal) -> Decimal:
    return value.quantize(_CENT, ROUND_HALF_UP)


def _prices() -> tuple[dict, str]:
    tariff = resolve_tariff('')
    prices = {resource: price for resource, price in rate_map(tariff).items() if resource in MAX_QUANTITY}

    return prices, (tariff.currency if tariff else 'UZS')


def catalog() -> dict:
    """What can be ordered, at what price. Unpriced resources are left out: a
    resource with no price would otherwise be handed out for free."""
    prices, currency = _prices()

    return {
        'currency': currency,
        'terms': list(TERMS),
        'vatRate': float(vat_rate()),
        'vatIncludedInPrices': bool(settings.BILLING_PRICES_INCLUDE_VAT),
        'items': [
            {
                'resource': resource.value,
                'label': resource.label,
                'pricePerMonth': str(_money(prices[resource])),
                'max': MAX_QUANTITY[resource],
                'required': resource in REQUIRED,
            }
            for resource in Resource
            if resource in prices
        ],
    }


def _quantity(resource: Resource, raw) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        if isinstance(raw, str) and raw.strip().isdigit():
            raw = int(raw.strip())
        else:
            raise QuoteError('Quantities are whole numbers.', resource.value)

    if raw < 0 or raw > MAX_QUANTITY[resource]:
        raise QuoteError(f'{resource.label}: from 0 to {MAX_QUANTITY[resource]}.', resource.value)

    return raw


def quote(raw_items, months) -> dict:
    """Price a package. Raises `QuoteError` naming the field at fault."""
    if isinstance(months, bool) or months not in TERMS:
        raise QuoteError(f'The term is one of {", ".join(map(str, TERMS))} months.', 'months')
    if not isinstance(raw_items, dict) or not raw_items:
        raise QuoteError('Choose what to order.', 'items')

    prices, currency = _prices()
    quantities: dict[Resource, int] = {}

    for key, raw in raw_items.items():
        try:
            resource = Resource(key)
        except ValueError:
            raise QuoteError(f'Unknown resource "{key}".', 'items')
        if resource not in prices:
            raise QuoteError(f'{resource.label} cannot be ordered right now.', resource.value)

        quantity = _quantity(resource, raw)
        if quantity:
            quantities[resource] = quantity

    for resource in REQUIRED:
        if resource not in quantities:
            raise QuoteError(f'A package needs at least one {resource.label}.', resource.value)
    if not any(resource in quantities for resource in DISKS):
        raise QuoteError('A package needs disk space (SSD or HDD).', 'items')

    lines = []
    net = Decimal(0)
    for resource in Resource:
        if resource not in quantities:
            continue
        price = prices[resource]
        total = _money(price * quantities[resource] * months)
        net += total
        lines.append(
            {
                'resource': resource.value,
                'label': resource.label,
                'quantity': quantities[resource],
                'pricePerMonth': str(_money(price)),
                'months': months,
                'total': str(total),
            }
        )

    subtotal, vat, total = split_vat(net)

    return {
        'currency': currency,
        'months': months,
        'lines': lines,
        'subtotal': str(subtotal),
        'vatRate': float(vat_rate()),
        'vatAmount': str(vat),
        'total': str(total),
        'amountTiyin': int((total * 100).to_integral_value(ROUND_HALF_UP)),
    }


def upgrade_quote(current: dict, new: dict, months: int, days: int, period_days: int) -> dict:
    """What more of some resources costs for the rest of a paid period: the
    extra quantity at today's monthly price, for `months` whole months and
    `days` of the next one (a month of `period_days` days). Only increases are
    priced; the caller makes sure there are no decreases."""
    if months < 0 or days < 0 or period_days <= 0 or (months == 0 and days == 0):
        raise QuoteError('Nothing is left of the paid period to price.', 'months')

    prices, currency = _prices()
    factor = Decimal(months) + Decimal(days) / Decimal(period_days)
    lines = []
    net = Decimal(0)
    for resource in Resource:
        extra = int(new.get(resource.value, 0)) - int(current.get(resource.value, 0))
        if extra <= 0:
            continue
        if resource not in prices:
            raise QuoteError(f'{resource.label} cannot be ordered right now.', resource.value)
        total = _money(prices[resource] * extra * factor)
        net += total
        lines.append(
            {
                'resource': resource.value,
                'label': resource.label,
                'quantity': extra,
                'pricePerMonth': str(_money(prices[resource])),
                'months': months,
                'days': days,
                'total': str(total),
            }
        )
    if not lines:
        raise QuoteError('Nothing is added.', 'items')

    subtotal, vat, total = split_vat(net)

    return {
        'currency': currency,
        'months': months,
        'days': days,
        'periodDays': period_days,
        'lines': lines,
        'subtotal': str(subtotal),
        'vatRate': float(vat_rate()),
        'vatAmount': str(vat),
        'total': str(total),
        'amountTiyin': int((total * 100).to_integral_value(ROUND_HALF_UP)),
    }
