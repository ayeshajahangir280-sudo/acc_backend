"""Stripe Checkout for plan subscriptions. Card details are entered on Stripe's page and never reach this server.

An organization's package is opened only from what Stripe itself reports (the session / invoice is re-read from Stripe with
the secret key), never from what a browser or a webhook body claims."""
import hashlib
import hmac
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.core.errors import DomainError
from apps.organizations.models import Organization

from . import access, services
from .models import EINVOICE_QUOTA, EINVOICING_PLAN, Plan, Subscription, SubscriptionPayment

log = logging.getLogger(__name__)
API = "https://api.stripe.com/v1"
VERSION = "2024-06-20"  # pinned: the field names read below belong to this version
SIGNATURE_TOLERANCE = 300


def configured():
    return bool(settings.STRIPE_SECRET_KEY)


def api(method, path, params=None):
    if not configured():
        raise DomainError("Online payment is not set up yet. Please try again later.", "payments_not_configured")
    data = urllib.parse.urlencode(params or {})
    url = f"{API}{path}" + (f"?{data}" if data and method != "POST" else "")
    req = urllib.request.Request(url, data=data.encode() if method == "POST" else None, method=method,
                                 headers={"Authorization": f"Bearer {settings.STRIPE_SECRET_KEY}", "Stripe-Version": VERSION})
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            return json.load(res)
    except urllib.error.HTTPError as e:
        log.error("Stripe %s %s failed: %s %s", method, path, e.code, e.read()[:500])
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        log.error("Stripe %s %s failed: %s", method, path, e)
    raise DomainError("The payment service could not be reached. Please try again.", "payment_provider_error")


def payable(org):
    """True when this organization needs to pay: never subscribed, on a trial, or its package has expired or been cancelled."""
    sub = access.current(org)
    if sub is None:
        return org.self_registered
    return sub.is_trial or access.effective_status(sub) in ("expired", "cancelled")


def checkout(org, user, *, plan, billing_period, base_url, einvoicing=False):
    """Returns the address of Stripe's payment page for this package."""
    if not payable(org):
        raise DomainError("This organization already has an active package.", "already_subscribed")
    chosen = Plan.objects.filter(code=str(plan or ""), is_active=True).first()
    if chosen is None:
        raise DomainError("Choose a package.", "plan_not_found")
    if billing_period not in ("monthly", "annual"):
        raise DomainError("Billing period must be monthly or annual.", "invalid_period")
    items = [(chosen, f"{chosen.name} package")]
    addon = bool(einvoicing) and chosen.code != EINVOICING_PLAN
    if addon:
        extra = Plan.objects.filter(code=EINVOICING_PLAN, is_active=True).first()
        if extra is None:
            raise DomainError("E-invoicing is not available right now.", "plan_not_found")
        items.append((extra, "E-Invoicing add-on"))
    if settings.STRIPE_SECRET_KEY.startswith(("sk_live_", "rk_live_")):
        for item, _ in items:
            if item.pricing_status != Plan.Pricing.CONFIRMED:
                raise DomainError(f"The price of the {item.name} package has not been confirmed yet, so it cannot be charged.", "plan_not_confirmed")
    if not base_url:
        raise DomainError("Online payment is not set up yet (the web app address is missing).", "payments_not_configured")
    meta = {"organization": str(org.pk), "plan": chosen.code, "billing_period": billing_period, "user": str(user.pk),
            "einvoicing": "1" if addon else "0"}
    params = {
        "mode": "subscription",
        "client_reference_id": str(org.pk),
        "success_url": f"{base_url}/?session_id={{CHECKOUT_SESSION_ID}}",
        "cancel_url": f"{base_url}/?payment=cancelled",
        **{f"metadata[{k}]": v for k, v in meta.items()},
    }
    for n, (item, label) in enumerate(items):  # one line per package, so Stripe's page shows each price and the total
        price = item.annual_price if billing_period == "annual" else item.monthly_price
        params.update({
            f"line_items[{n}][quantity]": 1,
            f"line_items[{n}][price_data][currency]": item.currency.lower(),
            f"line_items[{n}][price_data][unit_amount]": int(price * 100),
            f"line_items[{n}][price_data][recurring][interval]": "year" if billing_period == "annual" else "month",
            f"line_items[{n}][price_data][product_data][name]": label,
        })
    if user.email:
        params["customer_email"] = user.email
    return api("POST", "/checkout/sessions", params)["url"]


def get_session(session_id):
    if not re.fullmatch(r"cs_[A-Za-z0-9_]{1,200}", str(session_id or "")):
        raise DomainError("Unknown payment session.", "invalid_session")
    return api("GET", f"/checkout/sessions/{session_id}", {"expand[]": "subscription"})


def _day(timestamp):
    return timezone.localtime(datetime.fromtimestamp(int(timestamp), tz=timezone.get_current_timezone())).date()


def _record(sub, amount_cents, reference):
    """One payment row per Stripe invoice, however many times Stripe tells us about it."""
    if not amount_cents or SubscriptionPayment.objects.filter(organization_id=sub.organization_id, reference__iexact=reference).exists():
        return
    services._record_payment(sub, None, {"amount": Decimal(amount_cents) / 100, "paid_on": timezone.localdate(), "method": "stripe",
                                         "reference": reference})


def activate(session):
    """Open the package a completed, paid Checkout session bought. Safe to call more than once."""
    meta = session.get("metadata") or {}
    stripe_sub = session.get("subscription")
    if session.get("status") != "complete" or session.get("payment_status") not in ("paid", "no_payment_required") or not stripe_sub:
        raise DomainError("The payment has not been completed.", "payment_incomplete")
    replaced = ""
    with transaction.atomic():
        org = Organization.objects.select_for_update().filter(pk=meta.get("organization")).first()
        plan = Plan.objects.filter(code=meta.get("plan")).first()
        period = meta.get("billing_period")
        if org is None or plan is None or period not in ("monthly", "annual"):
            raise DomainError("This payment does not belong to this application.", "invalid_session")
        sub = Subscription.objects.select_for_update().filter(organization=org).first()
        if sub is not None and sub.external_subscription_id == stripe_sub["id"]:
            return sub  # already opened (webhook and return page both report it)
        if sub is not None and not payable(org):
            log.error("Organization %s paid twice: Stripe subscription %s needs a refund.", org.pk, stripe_sub["id"])
            return sub
        old_plan = sub.plan if sub else None
        replaced = sub.external_subscription_id if sub and sub.payment_provider == "stripe" else ""
        today = timezone.localdate()
        sub = sub or Subscription(organization=org, started_on=today)
        sub.plan, sub.billing_period, sub.status, sub.is_trial = plan, period, "active", False
        sub.current_period_start, sub.current_period_end = today, _day(stripe_sub["current_period_end"])
        sub.einvoicing_addon = meta.get("einvoicing") == "1"
        sub.einvoice_quota = EINVOICE_QUOTA[period] if sub.einvoicing_addon or plan.code == EINVOICING_PLAN else None
        sub.price = Decimal(session["amount_total"]) / 100
        sub.currency = session["currency"].upper()
        sub.payment_provider = "stripe"
        sub.external_customer_id, sub.external_subscription_id = session.get("customer") or "", stripe_sub["id"]
        sub.save()
        services._event(sub, "assigned", None, from_plan=old_plan, to_plan=plan, period=period, price=sub.price, until=sub.current_period_end)
        _record(sub, session["amount_total"], stripe_sub.get("latest_invoice") or session["id"])
    if replaced:  # stop the expired Stripe subscription from retrying its old card charge
        try:
            api("DELETE", f"/subscriptions/{replaced}")
        except DomainError:
            pass  # already cancelled at Stripe
    return sub


def invoice_paid(invoice_id):
    """A renewal charge succeeded: extend the package."""
    invoice = api("GET", f"/invoices/{urllib.parse.quote(str(invoice_id), safe='')}")
    if invoice.get("status") != "paid" or not invoice.get("subscription"):
        return
    mine = Subscription.objects.filter(payment_provider="stripe", external_subscription_id=invoice["subscription"])
    if not mine.exists():
        return  # the first payment: checkout.session.completed opens it
    end = _day(api("GET", f"/subscriptions/{invoice['subscription']}")["current_period_end"])
    with transaction.atomic():
        sub = mine.select_for_update().select_related("plan").first()
        if end > sub.current_period_end:
            sub.current_period_start, sub.current_period_end, sub.status = timezone.localdate(), end, "active"
            sub.save()
            services._event(sub, "renewed", None, to_plan=sub.plan, until=end, price=sub.price)
        _record(sub, invoice.get("amount_paid"), invoice["id"])


def subscription_ended(stripe_subscription_id):
    with transaction.atomic():
        sub = Subscription.objects.select_for_update().filter(payment_provider="stripe",
                                                              external_subscription_id=stripe_subscription_id).first()
        if sub is not None and sub.status != "cancelled":
            sub.status = "cancelled"
            sub.save()
            services._event(sub, "status_changed", None, note="Cancelled at Stripe")


def verify_signature(payload, header):
    """Stripe-Signature: t=<unix time>,v1=<HMAC-SHA256 of "t.payload">."""
    secret = settings.STRIPE_WEBHOOK_SECRET
    parts = [p.split("=", 1) for p in str(header or "").split(",") if "=" in p]
    stamp = next((v for k, v in parts if k == "t"), "")
    if not secret or not stamp.isdigit() or abs(time.time() - int(stamp)) > SIGNATURE_TOLERANCE:
        return False
    expected = hmac.new(secret.encode(), stamp.encode() + b"." + payload, hashlib.sha256).hexdigest()
    return any(k == "v1" and hmac.compare_digest(expected.encode(), v.encode()) for k, v in parts)


def handle_event(event):
    kind, obj = event.get("type"), (event.get("data") or {}).get("object") or {}
    if kind in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        session = get_session(obj.get("id"))
        if session.get("payment_status") != "unpaid" and (session.get("metadata") or {}).get("organization"):
            activate(session)
    elif kind == "invoice.paid":
        invoice_paid(obj.get("id"))
    elif kind == "customer.subscription.deleted":
        subscription_ended(obj.get("id"))
