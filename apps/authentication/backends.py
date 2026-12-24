"""
Auth backend for Zadara-backed session login.

We authenticate against Zadara in the view (not here) and then call
`django.contrib.auth.login(request, user, backend=...)`. This backend only needs
to resolve a user from the session (`get_user`).
"""

from django.contrib.auth import get_user_model
from django.contrib.auth.backends import BaseBackend

User = get_user_model()


class ZadaraSessionBackend(BaseBackend):
    def authenticate(self, request, **kwargs):  # noqa: D401 - login is done in the view
        return None

    def get_user(self, user_id):
        # Read on every request: a user an operator blocks is signed out at
        # their next click, not when the session would have run out.
        user = User.objects.filter(pk=user_id).first()
        if user is None or user.is_blocked:
            return None
        return user
