import json

from django.conf import settings
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.errors import DomainError, Forbidden
from apps.organizations.models import Membership

from . import billing


def _owned(user, organization_id):
    """Only the owner pays for an organization. Works before it has a package, so the plan-checked permission is not used."""
    m = None
    if str(organization_id or "").isdigit():
        m = Membership.objects.select_related("organization").filter(user=user, organization_id=organization_id, role="owner",
                                                                     is_active=True, organization__is_active=True,
                                                                     organization__approval_status="approved").first()
    if m is None:
        raise Forbidden("Only the owner of this organization can pay for its package.", "owner_only")
    return m.organization


def _app_url(request):
    base = settings.FRONTEND_URL
    origin = request.META.get("HTTP_ORIGIN", "")
    if not base and origin in settings.CORS_ALLOWED_ORIGINS:
        base = origin
    return (base or "").rstrip("/")


class CheckoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        org = _owned(request.user, request.META.get("HTTP_X_ORGANIZATION_ID"))
        url = billing.checkout(org, request.user, plan=request.data.get("plan"),
                               billing_period=request.data.get("billing_period", "monthly"), base_url=_app_url(request),
                               einvoicing=request.data.get("einvoicing") in (True, "true", "1", 1))
        return Response({"url": url})


class ConfirmView(APIView):
    """The customer is back from Stripe. The payment is checked with Stripe, so this works even before the webhook arrives."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not Membership.objects.filter(user=request.user, role="owner", is_active=True).exists():
            raise Forbidden("Only the owner of this organization can pay for its package.", "owner_only")
        session = billing.get_session(request.data.get("session_id"))
        _owned(request.user, (session.get("metadata") or {}).get("organization"))
        sub = billing.activate(session)
        return Response({"organization": sub.organization_id, "plan": sub.plan.name})


class WebhookView(APIView):
    """Called by Stripe. The signature is the authentication."""

    permission_classes = []
    authentication_classes = []
    throttle_classes = []

    def post(self, request):
        payload = request.body
        if not billing.verify_signature(payload, request.META.get("HTTP_STRIPE_SIGNATURE")):
            return Response({"detail": "Invalid signature."}, status=403)
        try:
            billing.handle_event(json.loads(payload))
        except DomainError as e:
            # a non-2xx answer makes Stripe send the event again later
            return Response({"detail": e.message, "code": e.code}, status=503 if e.code.startswith("payment") else 200)
        return Response({"received": True})
