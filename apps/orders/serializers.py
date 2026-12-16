"""Orders as the API shows them — to their applicant, and to operators.

`amountTiyin` is the exact figure; `amount` is the same money as a decimal
string for display. No floats: they would round a tiyin away sooner or later.
"""

from apps.billing.models import Resource

from . import quotas
from .models import LedgerEntry, Order, Payment, Subscription


def money(tiyin: int) -> str:
    return f'{tiyin // 100}.{tiyin % 100:02d}'


def signed_money(tiyin: int) -> str:
    return ('-' if tiyin < 0 else '') + money(abs(tiyin))


def ledger_payload(entry: LedgerEntry) -> dict:
    return {
        'id': entry.pk,
        'kind': entry.kind,
        'amountTiyin': entry.amount_tiyin,
        'amount': signed_money(entry.amount_tiyin),
        'balanceAfterTiyin': entry.balance_after,
        'day': entry.day.isoformat() if entry.day else None,
        'orderId': entry.order_id,
        'limits': entry.limits or None,
        'createdAt': _at(entry.created_at),
    }


def _at(value):
    return value.isoformat() if value else None


def payment_payload(payment: Payment) -> dict:
    return {
        'id': payment.pk,
        'provider': payment.provider,
        'transactionId': payment.transaction_id,
        'amountTiyin': payment.amount_tiyin,
        'amount': money(payment.amount_tiyin),
        'isDuplicate': payment.is_duplicate,
        'providerStatus': payment.provider_status,
        'verifiedAt': _at(payment.verified_at),
        'checkedAt': _at(payment.checked_at),
        'cancelledAt': _at(payment.cancelled_at),
        'refundRequestedAt': _at(payment.refund_requested_at),
        'refundError': payment.refund_error or None,
        'performedAt': _at(payment.performed_at),
    }


def order_payload(order: Order, *, operator: bool = False) -> dict:
    data = {
        'id': order.pk,
        'status': order.status,
        'kind': order.kind,
        'method': order.method,
        'subscriptionId': order.subscription_id,
        'accountName': order.account_name,
        'months': order.months,
        'items': order.items,
        # The limits it was priced at (`limits`; an old upgrade's `to`), and the
        # account's when it was ordered (`from`).
        'change': {k: v for k, v in (order.basis or {}).items() if k in ('from', 'to', 'limits')} or None,
        'amountTiyin': order.amount_tiyin,
        'amount': money(order.amount_tiyin),
        'currency': order.currency,
        'createdAt': _at(order.created_at),
        'expiresAt': _at(order.expires_at),
        'payable': order.is_payable,
        'paidAt': _at(order.paid_at),
        'approvedAt': _at(order.approved_at),
        'rejectedAt': _at(order.rejected_at),
        'rejectReason': order.reject_reason or None,
        'provisionedAt': _at(order.provisioned_at),
        # How to sign in, once there is something to sign in to.
        'username': order.zadara_username or None if order.status == Order.ACTIVE else None,
    }
    if not operator:
        return data

    applicant = order.applicant
    payments = list(order.payments.all())
    settling = next((p for p in payments if not p.cancelled_at and not p.is_duplicate), None)

    data.update(
        {
            'email': order.email,
            'description': order.description,
            'approvedBy': order.approved_by or None,
            'rejectedBy': order.rejected_by or None,
            'provisioning': {
                'step': order.provision_step or None,
                'error': order.provision_error or None,
                'domainId': order.zadara_domain_id or None,
                'projectId': order.zadara_project_id or None,
                'userId': order.zadara_user_id or None,
                'quotaLimits': order.quota_limits or {},
                'elasticIps': {
                    'paid': quotas.paid(order).get(Resource.ELASTIC_IP.value, 0),
                    'used': order.elastic_ips_used,
                },
            },
            'applicant': (
                {
                    'id': applicant.pk,
                    'email': applicant.email,
                    'kind': applicant.kind,
                    'contactName': applicant.contact_name,
                    'phone': applicant.phone,
                    'legalName': applicant.legal_name,
                    'taxId': applicant.tax_id,
                    'address': applicant.address,
                    'director': applicant.director,
                }
                if applicant
                else None
            ),
            'payments': [payment_payload(p) for p in payments],
            'paymentVerified': bool(settling and settling.verified_at),
            # Money held that this order no longer stands on: duplicates, and
            # everything on a rejected order. An operator has to see it.
            'refundsOutstanding': sum(
                1
                for p in payments
                if not p.cancelled_at and (p.is_duplicate or order.status == Order.REJECTED)
            ),
        }
    )

    return data


def _suspends_at(subscription: Subscription):
    from django.conf import settings

    from .suspension import grace_ends

    if subscription.is_suspended or not subscription.applicant.is_individual or not settings.SUBSCRIPTION_AUTO_SUSPEND:
        return None

    return grace_ends(subscription)


def subscription_payload(subscription: Subscription, *, operator: bool = False) -> dict:
    from .subscriptions import days_left
    from .suspension import retention_ends

    applicant = subscription.applicant
    data = {
        'id': subscription.pk,
        'accountName': subscription.account_name,
        'customerKind': applicant.kind,
        'limits': subscription.limits,
        'paidUntil': _at(subscription.paid_until),
        'daysLeft': days_left(subscription),
        'overdue': subscription.is_overdue,
        'balanceTiyin': subscription.balance_tiyin,
        'balance': signed_money(subscription.balance_tiyin),
        'chargedThrough': subscription.charged_through.isoformat() if subscription.charged_through else None,
        'suspended': subscription.is_suspended,
        'suspendedAt': _at(subscription.suspended_at) if subscription.suspended_at else None,
        'suspendedAuto': subscription.suspended_by == subscription.AUTO,
        'suspendReason': subscription.suspend_reason or None,
        # Where the data stops being kept unasked, and — for an individual in
        # debt, not yet suspended — when the suspension comes.
        'keptUntil': _at(kept) if (kept := retention_ends(subscription)) else None,
        'suspendsAt': _at(due) if (due := _suspends_at(subscription)) else None,
    }
    if operator:
        data.update(
            {
                'suspendedBy': subscription.suspended_by or None,
                'cloudBlocked': subscription.cloud_blocked,
                'cloudError': subscription.cloud_error or None,
                'stoppedVms': len(subscription.stopped_vms or []),
                'email': subscription.email,
                'legalName': applicant.legal_name or None,
                'originOrderId': subscription.origin_id,
                'createdAt': _at(subscription.created_at),
            }
        )

    return data
