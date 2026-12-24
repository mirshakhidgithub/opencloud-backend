"""
Orders waiting for an operator (`/api/v1/platform/orders*`).

    GET  orders?status=paid           the queue (any status; all when omitted)
    GET  orders/<id>                  one order with its applicant and payments
    POST orders/<id>/approve          OWNER/OPS — only on money Paylov confirms
    POST orders/<id>/reject {reason}  OWNER/OPS — refunds every live payment
    POST orders/<id>/provision        OWNER/OPS — retry a failed account creation
    POST payments/<id>/refund         OWNER/OPS/FINANCE — duplicates, or a
                                      rejected order's refund that failed
    POST orders/<id>/transfer-received {reference}
                                      OWNER/FINANCE — a renewal paid by bank
                                      top-up; puts its money on the balance
    GET  subscriptions?overdue=1      self-service accounts, their balance and
                                      where it runs out (overdue: in debt)
    GET  subscriptions/<id>/ledger    one account's balance movements
    PATCH subscriptions/<id> {customerKind}
                                      OWNER/OPS — company or individual: decides
                                      whether a debt suspends it by itself
    POST subscriptions/<id>/suspend {reason}
                                      OWNER/OPS — cut off now (machines stopped,
                                      cloud sign-in closed); stays until resumed
    POST subscriptions/<id>/resume    OWNER/OPS — let it back in
    POST subscriptions/<id>/sync      OWNER/OPS — retry what the cloud refused

Every decision lands in the action log, failures included.
"""

from django.db.models import Q
from rest_framework.response import Response

from apps.common.exceptions import AppError
from apps.common.pagination import EnvelopePagination
from apps.orders import review, subscriptions
from apps.orders.models import Order, Subscription
from apps.orders.serializers import ledger_payload, order_payload, payment_payload, subscription_payload

from . import services
from .authentication import PlatformAPIView
from .models import AdminAction
from .permissions import CanWriteBilling, CanWriteOrBill, CanWritePlatform, IsPlatformAdmin


def _orders():
    return Order.objects.select_related('applicant').prefetch_related('payments')


def _fail(request, action: str, err: review.ReviewError, *, target_id, target_account: str = ''):
    services.record(
        request,
        action,
        target_type='order' if action.startswith('order.') else 'payment',
        target_id=str(target_id),
        target_account=target_account,
        outcome=AdminAction.FAILURE,
        error_code=err.code,
    )
    raise AppError(message=err.message, code=err.code, status_code=err.status_code)


class OrdersView(PlatformAPIView):
    permission_classes = [IsPlatformAdmin]

    def get(self, request):
        qs = _orders()
        params = request.query_params

        if status := params.get('status'):
            qs = qs.filter(status=status)
        if kind := params.get('kind'):
            qs = qs.filter(kind=kind)
        if search := (params.get('q') or '').strip():
            qs = qs.filter(
                Q(email__icontains=search)
                | Q(account_name__icontains=search)
                | Q(applicant__legal_name__icontains=search)
                | Q(applicant__tax_id=search)
            )

        paginator = EnvelopePagination()
        page = paginator.paginate_queryset(qs, request, view=self)

        return paginator.get_paginated_response([order_payload(o, operator=True) for o in page])


class OrderDetailView(PlatformAPIView):
    permission_classes = [IsPlatformAdmin]

    def get(self, request, order_id: int):
        order = _orders().filter(pk=order_id).first()
        if order is None:
            raise AppError(message='No such order.', code='not_found', status_code=404)

        return Response({'data': order_payload(order, operator=True)})


class OrderApproveView(PlatformAPIView):
    permission_classes = [CanWritePlatform]

    def post(self, request, order_id: int):
        try:
            order = review.approve(order_id, request.user.email)
        except review.ReviewError as err:
            _fail(request, 'order.approve', err, target_id=order_id)

        services.record(
            request, 'order.approve', target_type='order', target_id=str(order.pk), target_account=order.account_name
        )

        return Response({'data': order_payload(_orders().get(pk=order.pk), operator=True)})


class OrderRejectView(PlatformAPIView):
    permission_classes = [CanWritePlatform]

    def post(self, request, order_id: int):
        reason = request.data.get('reason') if isinstance(request.data, dict) else ''
        try:
            order = review.reject(order_id, request.user.email, str(reason or ''))
        except review.ReviewError as err:
            _fail(request, 'order.reject', err, target_id=order_id)

        order = _orders().get(pk=order.pk)
        payload = order_payload(order, operator=True)
        services.record(
            request,
            'order.reject',
            target_type='order',
            target_id=str(order.pk),
            target_account=order.account_name,
            detail={'reason': order.reject_reason, 'refundsOutstanding': payload['refundsOutstanding']},
        )

        return Response({'data': payload})


class PaymentRefundView(PlatformAPIView):
    permission_classes = [CanWriteOrBill]

    def post(self, request, payment_id: int):
        try:
            payment = review.refund_by_operator(payment_id)
        except review.ReviewError as err:
            _fail(request, 'payment.refund', err, target_id=payment_id)

        services.record(
            request,
            'payment.refund',
            target_type='payment',
            target_id=str(payment.pk),
            target_account=payment.order.account_name,
            detail={'transactionId': payment.transaction_id, 'orderId': payment.order_id},
        )

        return Response({'data': payment_payload(payment)})


class OrderProvisionView(PlatformAPIView):
    permission_classes = [CanWritePlatform]

    def post(self, request, order_id: int):
        try:
            order = review.retry_provisioning(order_id)
        except review.ReviewError as err:
            _fail(request, 'order.provision', err, target_id=order_id)

        services.record(
            request, 'order.provision', target_type='order', target_id=str(order.pk), target_account=order.account_name
        )

        return Response({'data': order_payload(_orders().get(pk=order.pk), operator=True)}, status=202)


class OrderTransferReceivedView(PlatformAPIView):
    permission_classes = [CanWriteBilling]

    def post(self, request, order_id: int):
        reference = request.data.get('reference') if isinstance(request.data, dict) else ''
        try:
            order = subscriptions.mark_transfer_received(order_id, request.user.email, str(reference or ''))
        except subscriptions.SubscriptionError as err:
            services.record(
                request,
                'order.transfer_received',
                target_type='order',
                target_id=str(order_id),
                outcome=AdminAction.FAILURE,
                error_code=err.code,
            )
            raise AppError(message=err.message, code=err.code, status_code=err.status_code)

        services.record(
            request,
            'order.transfer_received',
            target_type='order',
            target_id=str(order.pk),
            target_account=order.account_name,
            detail={'reference': str(reference).strip(), 'amountTiyin': order.amount_tiyin},
        )

        return Response({'data': order_payload(_orders().get(pk=order.pk), operator=True)})


class SubscriptionsView(PlatformAPIView):
    permission_classes = [IsPlatformAdmin]

    def get(self, request):
        from django.utils import timezone

        qs = Subscription.objects.select_related('applicant', 'origin')
        if request.query_params.get('overdue') in ('1', 'true'):
            qs = qs.filter(paid_until__lte=timezone.now())
        if request.query_params.get('suspended') in ('1', 'true'):
            qs = qs.filter(suspended_at__isnull=False)
        if search := (request.query_params.get('q') or '').strip():
            qs = qs.filter(Q(account_name__icontains=search) | Q(applicant__email__icontains=search))

        paginator = EnvelopePagination()
        page = paginator.paginate_queryset(qs, request, view=self)

        return paginator.get_paginated_response([subscription_payload(s, operator=True) for s in page])


class SubscriptionLedgerView(PlatformAPIView):
    permission_classes = [IsPlatformAdmin]

    def get(self, request, subscription_id: int):
        subscription = Subscription.objects.filter(pk=subscription_id).first()
        if subscription is None:
            raise AppError(message='No such subscription.', code='not_found', status_code=404)

        paginator = EnvelopePagination()
        page = paginator.paginate_queryset(subscription.ledger.order_by('-created_at', '-pk'), request, view=self)

        return paginator.get_paginated_response([ledger_payload(e) for e in page])


def _subscription(subscription_id: int) -> Subscription:
    subscription = Subscription.objects.select_related('applicant', 'origin').filter(pk=subscription_id).first()
    if subscription is None:
        raise AppError(message='No such subscription.', code='not_found', status_code=404)

    return subscription


def _answer(subscription_id: int, status: int = 200) -> Response:
    return Response({'data': subscription_payload(_subscription(subscription_id), operator=True)}, status=status)


class SubscriptionDetailView(PlatformAPIView):
    permission_classes = [CanWritePlatform]

    def patch(self, request, subscription_id: int):
        from apps.signup.models import Applicant

        subscription = _subscription(subscription_id)
        kind = request.data.get('customerKind') if isinstance(request.data, dict) else None
        if kind not in dict(Applicant.KIND_CHOICES):
            raise AppError(message='customerKind is "company" or "individual".', code='invalid_request', status_code=400)

        applicant = subscription.applicant
        previous = applicant.kind
        applicant.kind = kind
        applicant.save(update_fields=['kind', 'updated_at'])
        services.record(
            request,
            'subscription.kind',
            target_type='subscription',
            target_id=str(subscription.pk),
            target_account=subscription.account_name,
            detail={'from': previous, 'to': kind},
        )

        return _answer(subscription.pk)


class _SuspensionAction(PlatformAPIView):
    permission_classes = [CanWritePlatform]
    action = ''

    def run(self, request, subscription: Subscription):
        raise NotImplementedError

    def post(self, request, subscription_id: int):
        subscription = _subscription(subscription_id)
        try:
            detail = self.run(request, subscription) or {}
        except subscriptions.SubscriptionError as err:
            services.record(
                request,
                self.action,
                target_type='subscription',
                target_id=str(subscription.pk),
                target_account=subscription.account_name,
                outcome=AdminAction.FAILURE,
                error_code=err.code,
            )
            raise AppError(message=err.message, code=err.code, status_code=err.status_code)

        services.record(
            request,
            self.action,
            target_type='subscription',
            target_id=str(subscription.pk),
            target_account=subscription.account_name,
            detail=detail,
        )

        return _answer(subscription.pk, 202)


class SubscriptionSuspendView(_SuspensionAction):
    action = 'account.suspend'

    def run(self, request, subscription):
        from apps.orders import suspension

        reason = str((request.data.get('reason') if isinstance(request.data, dict) else '') or '').strip()
        if not reason:
            raise subscriptions.SubscriptionError('reason_required', 'Say why the account is suspended.', 400)
        suspension.suspend(subscription.pk, request.user.email, reason)

        return {'reason': reason, 'balanceTiyin': subscription.balance_tiyin}


class SubscriptionResumeView(_SuspensionAction):
    action = 'account.resume'

    def run(self, request, subscription):
        from apps.orders import suspension

        suspension.resume(subscription.pk, request.user.email)

        return {'balanceTiyin': subscription.balance_tiyin}


class SubscriptionSyncView(_SuspensionAction):
    action = 'account.cloud_sync'

    def run(self, request, subscription):
        from apps.orders.tasks import sync_suspension

        sync_suspension.delay(subscription.pk)
