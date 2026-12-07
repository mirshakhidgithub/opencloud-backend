"""
Orders waiting for an operator (`/api/v1/platform/orders*`).

    GET  orders?status=paid           the queue (any status; all when omitted)
    GET  orders/<id>                  one order with its applicant and payments
    POST orders/<id>/approve          OWNER/OPS — only on money Paylov confirms
    POST orders/<id>/reject {reason}  OWNER/OPS — refunds every live payment
    POST orders/<id>/provision        OWNER/OPS — retry a failed account creation
    POST payments/<id>/refund         OWNER/OPS/FINANCE — duplicates, or a
                                      rejected order's refund that failed

Every decision lands in the action log, failures included.
"""

from django.db.models import Q
from rest_framework.response import Response

from apps.common.exceptions import AppError
from apps.common.pagination import EnvelopePagination
from apps.orders import review
from apps.orders.models import Order
from apps.orders.serializers import order_payload, payment_payload

from . import services
from .authentication import PlatformAPIView
from .models import AdminAction
from .permissions import CanWriteOrBill, CanWritePlatform, IsPlatformAdmin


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
