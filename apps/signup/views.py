"""
Self-service sign-up (cabinet process): `/api/v1/signup/*`.

    POST start            {email}                   → a code is e-mailed
    POST verify           {email, code}             → applicant session
    GET/PUT me            profile (company, contact, cloud account name)
    POST logout
    GET  catalog          what can be ordered, at what price      (public)
    POST quote            {items, months} → price, no order made  (public)
    GET/POST orders       own orders / place one → payment link
    GET  orders/<id>      one own order (the payment-return page polls this)
    POST orders/<id>/pay  a fresh payment link while the order is payable
"""

import logging
import re

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.exceptions import AppError
from apps.integrations.paylov.exceptions import PaylovError
from apps.integrations.zadara import service as zadara_service
from apps.integrations.zadara.exceptions import ZadaraError
from apps.orders import pricing
from apps.orders import services as order_services
from apps.orders.models import Order
from apps.orders.serializers import order_payload
from apps.common.net import client_ip

from . import codes
from .authentication import ApplicantAPIView, end_session, start_session
from .models import Applicant

logger = logging.getLogger('signup')

# Per client address: codes requested per hour. The per-address cooldown in
# `codes` stops one inbox being flooded; this stops one client walking many.
START_LIMIT_PER_HOUR = 20

PHONE_RE = re.compile(r'^\+998\d{9}$')
TAX_ID_RE = re.compile(r'^(\d{9}|\d{14})$')  # ИНН (9) or ПИНФЛ (14)
# A cloud account name: lowercase, starts with a letter, 3–32 characters.
ACCOUNT_RE = re.compile(r'^[a-z][a-z0-9-]{1,30}[a-z0-9]$')

TEXT_FIELDS = {
    'contactName': ('contact_name', 255),
    'legalName': ('legal_name', 255),
    'address': ('address', 500),
    'director': ('director', 255),
}

# An order in one of these blocks placing another: one account per applicant.
OPEN_ORDER_STATUSES = (Order.PAID, Order.APPROVED, Order.PROVISIONING, Order.ACTIVE, Order.PROVISION_FAILED)

# Who the client is, as it goes on the contract and decides how a debt is
# handled (a person is stopped automatically, a company by hand). Once an
# order is paid only an operator changes these: otherwise a person could turn
# into a company and never be stopped, or rewrite whom the contract is with.
LOCKED_ONCE_PAID = {
    'kind': 'kind',
    'legalName': 'legal_name',
    'taxId': 'tax_id',
    'address': 'address',
    'director': 'director',
}


def _has_paid_order(applicant: Applicant) -> bool:
    return applicant.orders.filter(status__in=OPEN_ORDER_STATUSES).exists()


def _email(raw) -> str:
    email = str(raw or '').strip().lower()
    try:
        validate_email(email)
    except ValidationError:
        raise AppError(message='Enter a valid e-mail address.', code='invalid_email', status_code=400)

    return email


def applicant_payload(applicant: Applicant) -> dict:
    return {
        'email': applicant.email,
        'kind': applicant.kind,
        'contactName': applicant.contact_name,
        'phone': applicant.phone,
        'legalName': applicant.legal_name,
        'taxId': applicant.tax_id,
        'address': applicant.address,
        'director': applicant.director,
        'accountName': applicant.account_name,
        'missingForOrder': [_camel(f) for f in applicant.missing_for_order()],
        'lockedFields': [*LOCKED_ONCE_PAID, 'accountName'] if _has_paid_order(applicant) else [],
    }


def _camel(field: str) -> str:
    head, *rest = field.split('_')
    return head + ''.join(part.title() for part in rest)


# -- Sign-in ----------------------------------------------------------------- #


class StartView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        email = _email(request.data.get('email'))

        ip_key = f'signup_start_ip:{client_ip(request)}'
        cache.add(ip_key, 0, timeout=3600)
        try:
            attempts = cache.incr(ip_key)
        except ValueError:
            attempts = 1
        if attempts > START_LIMIT_PER_HOUR:
            raise AppError(message='Too many requests. Try again later.', code='rate_limited', status_code=429)

        code = codes.issue(email)
        if code:
            try:
                send_mail(
                    'Код входа OpenCloud',
                    f'Ваш код: {code}\n\nОн действует {codes.TTL_SECONDS // 60} минут. '
                    'Если вы не запрашивали код, просто проигнорируйте это письмо.',
                    settings.DEFAULT_FROM_EMAIL,
                    [email],
                )
            except Exception:  # noqa: BLE001 - reported to the caller as a failure to send
                logger.exception('sign-up code for an address could not be sent')
                raise AppError(message='Could not send the code. Try again later.', code='email_failed', status_code=502)

        # The same answer whether a code went out or the last one is too recent.
        return Response({'data': {'detail': 'If the address is valid, a code is on its way.', 'resendAfter': codes.RESEND_SECONDS}})


# Anonymous, so DRF would skip the CSRF check: without it another site could
# sign a visitor's browser in to an account of its choosing (login CSRF).
@method_decorator(csrf_protect, name='dispatch')
class VerifyView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        email = _email(request.data.get('email'))
        if not codes.consume(email, str(request.data.get('code') or '')):
            raise AppError(message='The code is wrong or has expired.', code='invalid_code', status_code=401)

        applicant, _ = Applicant.objects.get_or_create(email=email)
        applicant.last_login_at = timezone.now()
        applicant.save(update_fields=['last_login_at'])
        start_session(request, applicant)

        return Response({'data': applicant_payload(applicant)})


class LogoutView(ApplicantAPIView):
    def post(self, request):
        end_session(request)
        return Response({'data': {'detail': 'ok'}})


# -- Profile ----------------------------------------------------------------- #


class MeView(ApplicantAPIView):
    def get(self, request):
        return Response({'data': applicant_payload(request.user)})

    def put(self, request):
        applicant: Applicant = request.user
        data = request.data if isinstance(request.data, dict) else {}
        errors: dict[str, str] = {}

        if _has_paid_order(applicant):
            # The form sends every field back; only a real change is refused.
            for key, field in LOCKED_ONCE_PAID.items():
                if key in data and self._normalized(key, data.get(key)) != getattr(applicant, field):
                    errors[key] = 'Fixed once an order is paid. Ask support to change it.'
            if errors:
                raise AppError(message='Some fields need fixing.', code='validation_error', status_code=400, details=errors)

        if 'kind' in data:
            kind = str(data.get('kind') or '')
            if kind in dict(Applicant.KIND_CHOICES):
                applicant.kind = kind
            else:
                errors['kind'] = 'Either "company" or "individual".'

        for key, (field, limit) in TEXT_FIELDS.items():
            if key in data:
                value = str(data.get(key) or '').strip()
                if len(value) > limit:
                    errors[key] = f'At most {limit} characters.'
                else:
                    setattr(applicant, field, value)

        if 'phone' in data:
            phone = re.sub(r'[\s()-]', '', str(data.get('phone') or ''))
            if phone and not PHONE_RE.match(phone):
                errors['phone'] = 'Phone as +998XXXXXXXXX.'
            else:
                applicant.phone = phone

        if 'taxId' in data:
            tax_id = re.sub(r'\s', '', str(data.get('taxId') or ''))
            if tax_id and not TAX_ID_RE.match(tax_id):
                errors['taxId'] = 'ИНН is 9 digits, ПИНФЛ is 14.'
            else:
                applicant.tax_id = tax_id

        # Checked on the result, not the request: switching to "individual" with
        # a company's ИНН already on file must be caught too.
        if (
            applicant.is_individual
            and 'taxId' not in errors
            and applicant.tax_id
            and len(applicant.tax_id) != Applicant.PINFL_LENGTH
        ):
            errors['taxId'] = 'An individual is identified by ПИНФЛ, 14 digits.'

        # A person has no director; one left over from a company profile would
        # end up on their contract.
        if applicant.is_individual:
            applicant.director = ''

        if 'accountName' in data:
            name = str(data.get('accountName') or '').strip().lower()
            problem = self._account_name_problem(applicant, name)
            if problem:
                errors['accountName'] = problem
            else:
                applicant.account_name = name

        if errors:
            raise AppError(message='Some fields need fixing.', code='validation_error', status_code=400, details=errors)

        try:
            with transaction.atomic():
                applicant.save()
        except IntegrityError:
            raise AppError(
                message='Some fields need fixing.',
                code='validation_error',
                status_code=400,
                details={'accountName': 'This name is taken.'},
            )

        return Response({'data': applicant_payload(applicant)})

    @staticmethod
    def _normalized(key: str, raw) -> str:
        value = str(raw or '')
        return re.sub(r'\s', '', value) if key == 'taxId' else value.strip()

    @staticmethod
    def _account_name_problem(applicant: Applicant, name: str) -> str | None:
        if name == applicant.account_name:
            return None
        if applicant.orders.filter(status__in=OPEN_ORDER_STATUSES).exists():
            return 'The account name cannot change once an order is paid.'
        if not name:
            return None
        if not ACCOUNT_RE.match(name):
            return 'Lowercase letters, digits and "-", 3–32 characters, starting with a letter.'
        if Applicant.objects.filter(account_name=name).exclude(pk=applicant.pk).exists():
            return 'This name is taken.'

        # Best effort: the cloud may be unreachable. Provisioning checks again.
        try:
            if zadara_service.resolve_domain_id(name):
                return 'This name is taken.'
        except ZadaraError as err:
            logger.warning('could not check account name against the cloud: %s', err.code)

        return None


# -- Catalog and quote ------------------------------------------------------- #


class CatalogView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        return Response({'data': pricing.catalog()})


def _quote(data) -> dict:
    data = data if isinstance(data, dict) else {}
    try:
        return pricing.quote(data.get('items'), data.get('months', 1))
    except pricing.QuoteError as err:
        raise AppError(
            message=err.message,
            code='invalid_package',
            status_code=400,
            details={'field': err.field} if err.field else {},
        )


class QuoteView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        return Response({'data': _quote(request.data)})


# -- Orders ------------------------------------------------------------------ #


def _payment_url(order: Order) -> str:
    try:
        return order_services.payment_url(order)
    except PaylovError:
        logger.exception('payment link for order %s could not be built', order.pk)
        raise AppError(message='Payments are unavailable right now.', code='payments_unavailable', status_code=503)


class OrdersView(ApplicantAPIView):
    def get(self, request):
        return Response({'data': [order_payload(o) for o in request.user.orders.all()]})

    def post(self, request):
        applicant: Applicant = request.user

        missing = applicant.missing_for_order()
        if missing:
            raise AppError(
                message='Complete your profile first.',
                code='profile_incomplete',
                status_code=400,
                details={'missing': [_camel(f) for f in missing]},
            )
        if applicant.orders.filter(status__in=OPEN_ORDER_STATUSES).exists():
            raise AppError(message='You already have a paid order.', code='order_in_progress', status_code=409)

        quoted = _quote(request.data)
        order = order_services.create_order(
            quoted['amountTiyin'],
            email=applicant.email,
            description=f'OpenCloud: {applicant.account_name}, {quoted["months"]} мес.',
            items=quoted,
            applicant=applicant,
            account_name=applicant.account_name,
            months=quoted['months'],
        )

        return Response({'data': {**order_payload(order), 'paymentUrl': _payment_url(order)}}, status=201)


def _own_order(request, order_id: int) -> Order:
    order = request.user.orders.filter(pk=order_id).first()
    if order is None:
        # Someone else's order is "not found", not "forbidden": ids are sequential.
        raise AppError(message='Order not found.', code='not_found', status_code=404)

    return order


class OrderDetailView(ApplicantAPIView):
    def get(self, request, order_id: int):
        return Response({'data': order_payload(_own_order(request, order_id))})


class OrderPayView(ApplicantAPIView):
    def post(self, request, order_id: int):
        order = _own_order(request, order_id)
        if not order.is_payable:
            raise AppError(
                message='This order can no longer be paid. Place a new one.',
                code='order_not_payable',
                status_code=409,
            )

        return Response({'data': {'paymentUrl': _payment_url(order)}})


# -- The account's balance, from the e-mail sign-in --------------------------- #
# The way a suspended account pays: its users cannot sign in to the cloud, and
# so not to the console either — the person who ordered it still can, here.


def _own_subscription(request):
    from apps.orders.models import Subscription

    return Subscription.objects.select_related('applicant', 'origin').filter(applicant=request.user).first()


class SubscriptionView(ApplicantAPIView):
    """GET /signup/subscription — the balance, the debt and the top-ups; null
    before the account exists."""

    def get(self, request):
        from apps.orders.user_views import full_payload

        subscription = _own_subscription(request)

        return Response({'data': full_payload(subscription) if subscription else None})


class SubscriptionRenewView(ApplicantAPIView):
    """POST /signup/subscription/renew {months, method} — a top-up at the current
    limits; a card payment comes back to the e-mail sign-in's pages."""

    def post(self, request):
        from apps.orders import subscriptions
        from apps.orders.user_views import _created, _fail

        subscription = _own_subscription(request)
        if subscription is None:
            raise AppError(message='There is no account yet.', code='no_subscription', status_code=404)
        data = request.data if isinstance(request.data, dict) else {}
        try:
            order = subscriptions.renew(subscription, data.get('months'), data.get('method') or Order.CARD)
        except subscriptions.SubscriptionError as err:
            _fail(err)
        try:
            return _created(order, settings.PAYLOV_RETURN_URL)
        except PaylovError:
            logger.exception('payment link for order %s could not be built', order.pk)
            raise AppError(message='Payments are unavailable right now.', code='payments_unavailable', status_code=503)
