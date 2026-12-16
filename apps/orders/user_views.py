"""
The client's own limits and balance, in the console (`/api/v1/user/subscription*`).

    GET  subscription                 limits, balance, price a day and a month,
                                      where the balance runs out, the top-ups,
                                      the latest balance movements and orders
    POST subscription/renew           {months, method, limits?} → a top-up: a
                                      card payment link, or a bank-transfer
                                      invoice (companies only); with `limits`,
                                      priced at them and switching to them once paid
    GET  subscription/orders/<id>     one of this account's orders — what the
                                      page asks after Paylov sends the client back
    POST subscription/change/quote    {limits} → what switching now costs and
                                      whether the balance allows it
    POST subscription/change          {limits} → switched now, paid from the balance

The account is the signed-in user's own (`request.user.account`); an account
no order of ours created has no subscription, and the answer says so with
`data: null` rather than an error — the billing page then shows only usage.
"""

from datetime import timedelta

from django.conf import settings
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.exceptions import AppError
from apps.common.permissions import IsAdmin

from . import pricing, services, subscriptions
from .models import Order
from .serializers import ledger_payload, order_payload, subscription_payload

LEDGER_ROWS = 60


def full_payload(subscription) -> dict:
    """Everything the billing page shows. Each term priced as the order would
    be, so the figure on the button is the figure Paylov is asked for."""
    try:
        monthly = pricing.quote(dict(subscription.limits), 1)
        tomorrow = subscriptions.local_day() + timedelta(days=1)
        daily = subscriptions.day_charge(monthly['amountTiyin'], tomorrow)
        prices = [
            {'months': months, 'total': q['total'], 'amountTiyin': q['amountTiyin']}
            for months in pricing.TERMS
            for q in [subscriptions.quote(subscription, months)]
        ]
    except pricing.QuoteError:
        monthly, daily, prices = None, None, []

    # The shortest term that pays the whole debt: what brings a suspended
    # account back. None when no term does (then several top-ups are needed).
    debt = -subscription.balance_tiyin
    debt_months = None
    if debt > 0:
        debt_months = next((p['months'] for p in prices if p['amountTiyin'] >= debt), None)

    orders = subscription.orders.filter(kind__in=Order.PAID_TIME_KINDS).order_by('-created_at')[:20]
    ledger = subscription.ledger.order_by('-created_at', '-pk')[:LEDGER_ROWS]

    return {
        **subscription_payload(subscription),
        'monthly': monthly,
        'dailyTiyin': daily,
        'catalog': pricing.catalog(),
        'terms': list(pricing.TERMS),
        'prices': prices,
        'debtMonths': debt_months,
        'orders': [order_payload(o) for o in orders],
        'ledger': [ledger_payload(e) for e in ledger],
        'bankDetails': settings.BANK_DETAILS if not subscription.applicant.is_individual else None,
    }


def _subscription(request):
    return subscriptions.for_account((request.user.account or '').strip())


def _required(request):
    subscription = _subscription(request)
    if subscription is None:
        raise AppError(message='This account has no subscription.', code='no_subscription', status_code=404)

    return subscription


def _fail(err: subscriptions.SubscriptionError):
    raise AppError(message=err.message, code=err.code, status_code=err.status_code, details=err.details)


def _created(order: Order, return_to: str | None = None) -> Response:
    payload = order_payload(order)
    if order.method == Order.CARD:
        payload['paymentUrl'] = services.payment_url(order, return_to)

    return Response({'data': payload}, status=201)


def _data(request) -> dict:
    return request.data if isinstance(request.data, dict) else {}


class SubscriptionView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        subscription = _subscription(request)
        if subscription is None:
            return Response({'data': None})

        return Response({'data': full_payload(subscription)})


class SubscriptionRenewView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        subscription = _required(request)
        data = _data(request)
        try:
            limits = subscriptions.clean_limits(data['limits']) if data.get('limits') else None
            order = subscriptions.renew(subscription, data.get('months'), data.get('method') or Order.CARD, limits)
        except subscriptions.SubscriptionError as err:
            _fail(err)

        return _created(order)


class SubscriptionChangeQuoteView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        subscription = _required(request)
        try:
            new = subscriptions.clean_limits(_data(request).get('limits'))
            answer = subscriptions.change_quote(subscription, new)
        except subscriptions.SubscriptionError as err:
            _fail(err)

        return Response({'data': answer})


class SubscriptionChangeView(APIView):
    # Bigger limits cost the account more every day: the account's own
    # administrator decides that. Anyone may top the balance up.
    permission_classes = [IsAdmin]

    def post(self, request):
        subscription = _required(request)
        try:
            new = subscriptions.clean_limits(_data(request).get('limits'))
            subscription = subscriptions.change(subscription, new)
        except subscriptions.SubscriptionError as err:
            _fail(err)

        return Response({'data': subscription_payload(subscription)})


class SubscriptionOrderView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, order_id: int):
        subscription = _required(request)
        order = subscription.orders.filter(pk=order_id).first()
        if order is None:
            raise AppError(message='Order not found.', code='not_found', status_code=404)

        return Response({'data': order_payload(order)})
