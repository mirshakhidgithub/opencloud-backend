"""
The client's own paid time, in the console (`/api/v1/user/subscription*`).

    GET  subscription                 limits, price a month, paid until, orders
    POST subscription/renew           {months, method} → a card payment link, or
                                      a bank-transfer invoice (companies only)
    GET  subscription/orders/<id>     one of this account's renewals — what the
                                      page asks after Paylov sends the client back
    POST subscription/change/quote    {limits} → up: the price for the rest of
                                      the period; down: from when, and what is
                                      in use above the new limits
    POST subscription/change          {limits, method} → up: an order to pay
                                      (link or invoice); down: scheduled
    DELETE subscription/downgrade     cancel a scheduled downgrade

The account is the signed-in user's own (`request.user.account`); an account
no order of ours created has no subscription, and the answer says so with
`data: null` rather than an error — the billing page then shows only usage.
"""

from django.conf import settings
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.exceptions import AppError

from . import pricing, services, subscriptions
from .models import Order
from .serializers import order_payload, subscription_payload


def _subscription(request):
    return subscriptions.for_account((request.user.account or '').strip())


def _required(request):
    subscription = _subscription(request)
    if subscription is None:
        raise AppError(message='This account has no subscription.', code='no_subscription', status_code=404)

    return subscription


def _fail(err: subscriptions.SubscriptionError):
    raise AppError(message=err.message, code=err.code, status_code=err.status_code, details=err.details)


def _created(order: Order) -> Response:
    payload = order_payload(order)
    if order.method == Order.CARD:
        payload['paymentUrl'] = services.payment_url(order)

    return Response({'data': payload}, status=201)


class SubscriptionView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        subscription = _subscription(request)
        if subscription is None:
            return Response({'data': None})

        # Each term priced as the order would be, so the figure on the button
        # is the figure Paylov is asked for — no multiplying on the page.
        try:
            monthly = pricing.quote(dict(subscription.limits), 1)
            next_monthly = subscriptions.quote(subscription, 1) if subscription.pending_limits else None
            prices = [
                {'months': months, 'total': q['total'], 'amountTiyin': q['amountTiyin']}
                for months in pricing.TERMS
                for q in [subscriptions.quote(subscription, months)]
            ]
        except pricing.QuoteError:
            monthly, next_monthly, prices = None, None, []

        renewals = subscription.orders.filter(kind__in=Order.PAID_TIME_KINDS).order_by('-created_at')[:20]

        return Response(
            {
                'data': {
                    **subscription_payload(subscription),
                    'monthly': monthly,
                    'nextMonthly': next_monthly,
                    'catalog': pricing.catalog(),
                    'terms': list(pricing.TERMS),
                    'prices': prices,
                    'orders': [order_payload(o) for o in renewals],
                    'bankDetails': settings.BANK_DETAILS if not subscription.applicant.is_individual else None,
                }
            }
        )


class SubscriptionRenewView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        subscription = _required(request)
        data = request.data if isinstance(request.data, dict) else {}
        months = data.get('months')
        method = data.get('method') or Order.CARD

        try:
            order = subscriptions.renew(subscription, months, method)
        except subscriptions.SubscriptionError as err:
            _fail(err)

        return _created(order)


def _requested(request, subscription):
    data = request.data if isinstance(request.data, dict) else {}
    new = subscriptions.clean_limits(data.get('limits'))

    return new, subscriptions.direction(subscription.limits, new), data


class SubscriptionChangeQuoteView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        subscription = _required(request)
        try:
            new, way, _ = _requested(request, subscription)
            answer = {'direction': way, 'limits': new, 'monthlyAfter': pricing.quote(new, 1)}
            if way == subscriptions.UP:
                answer['quote'] = subscriptions.upgrade_quote(subscription, new)
            elif way == subscriptions.DOWN:
                answer['effectiveFrom'] = subscription.paid_until.isoformat()
                answer['overLimits'] = subscriptions.over_limits(subscription, new)
        except subscriptions.SubscriptionError as err:
            _fail(err)

        return Response({'data': answer})


class SubscriptionChangeView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        subscription = _required(request)
        try:
            new, way, data = _requested(request, subscription)
            if way == subscriptions.UP:
                return _created(subscriptions.upgrade(subscription, new, data.get('method') or Order.CARD))
            if way == subscriptions.DOWN:
                subscription = subscriptions.schedule_downgrade(subscription, new)
                return Response({'data': subscription_payload(subscription)})
        except subscriptions.SubscriptionError as err:
            _fail(err)

        raise AppError(
            message='Add to some resources or take from others, not both at once.'
            if way == subscriptions.MIXED
            else 'These are the limits you have.',
            code='mixed_change' if way == subscriptions.MIXED else 'no_change',
            status_code=400,
        )


class SubscriptionDowngradeView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request):
        subscription = subscriptions.cancel_downgrade(_required(request))

        return Response({'data': subscription_payload(subscription)})


class SubscriptionOrderView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, order_id: int):
        subscription = _required(request)
        order = subscription.orders.filter(pk=order_id).first()
        if order is None:
            raise AppError(message='Order not found.', code='not_found', status_code=404)

        return Response({'data': order_payload(order)})
