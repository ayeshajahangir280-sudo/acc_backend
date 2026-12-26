from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import AuthenticationFailed

from .access import account_status


class ApprovedTokenAuthentication(TokenAuthentication):
    """A user whose account is still pending, or was rejected, cannot use the API even with a token."""

    def authenticate_credentials(self, key):
        user, token = super().authenticate_credentials(key)
        if account_status(user) != "approved":
            raise AuthenticationFailed("Your account has not been approved.")
        return user, token
