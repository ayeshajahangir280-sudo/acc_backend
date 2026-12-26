from django.contrib.auth import get_user_model
from rest_framework.permissions import BasePermission


def is_platform_admin(user):
    if not (user and getattr(user, "is_authenticated", False) and user.is_active):
        return False
    return bool(user.is_superuser or getattr(user, "platform_admin", None) is not None)


def main_admin():
    """The main administrator: the earliest active superuser. Cannot be removed or demoted through the API."""
    return get_user_model().objects.filter(is_superuser=True, is_active=True).order_by("id").first()


def account_status(user):
    a = getattr(user, "approval", None)
    return a.status if a is not None else "approved"


class IsPlatformAdmin(BasePermission):
    message = "Only a platform administrator can do this."

    def has_permission(self, request, view):
        return is_platform_admin(request.user)
