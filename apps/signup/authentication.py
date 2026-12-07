"""
Session authentication for applicants, on a session key of their own.

Same shape as `platform_admin.authentication`, and for the same reason: Django's
login machinery resolves `_auth_user_id` against `accounts.User`, and an
applicant is not one. An applicant session authenticates as nobody on the
cabinet's cloud endpoints, and a cabinet login authenticates as nobody here.

The session is shared with the cabinet's (one cookie), so signing out removes
only this key — flushing would also sign the browser out of the cabinet.
"""

from rest_framework.authentication import BaseAuthentication, SessionAuthentication
from rest_framework.permissions import BasePermission
from rest_framework.views import APIView

from .models import Applicant

SESSION_KEY = 'signup_applicant_id'


def start_session(request, applicant: Applicant) -> None:
    """Cycles the key so a cookie planted before sign-in cannot be fixed."""
    request.session.cycle_key()
    request.session[SESSION_KEY] = applicant.pk


def end_session(request) -> None:
    request.session.pop(SESSION_KEY, None)


class ApplicantSessionAuthentication(BaseAuthentication):
    def authenticate(self, request):
        applicant_id = request.session.get(SESSION_KEY)
        if not applicant_id:
            return None

        applicant = Applicant.objects.filter(pk=applicant_id).first()
        if applicant is None:
            end_session(request)
            return None

        # Same CSRF check DRF applies to session auth: every write needs the token.
        SessionAuthentication().enforce_csrf(request)

        return (applicant, None)

    def authenticate_header(self, request):
        # Makes "not signed in" a 401 rather than DRF's 403.
        return 'Session'


class IsApplicant(BasePermission):
    message = 'Sign in with your e-mail first.'

    def has_permission(self, request, view):
        return isinstance(request.user, Applicant)


class ApplicantAPIView(APIView):
    authentication_classes = [ApplicantSessionAuthentication]
    permission_classes = [IsApplicant]
