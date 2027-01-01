"""Platform administration: account registration, approvals, creating organizations / users, managing administrators.
Called only by platform-admin views (or the public registration view). Nothing here touches accounting data."""
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

from apps.core.errors import DomainError, Forbidden
from apps.organizations.models import Membership, Organization

from . import access
from .models import AccountApproval, PlatformAdmin

User = get_user_model()


def _clean(v, n=150):
    return " ".join(str(v or "").split())[:n]


def _derive_username(email):
    base = (_clean(email, 254).split("@")[0] or "user")[:140]
    name, n = base, 1
    while User.objects.filter(username__iexact=name).exists():
        n += 1
        name = f"{base}{n}"
    return name


def _new_user(*, username, email, password, full_name="", approval=None):
    """password=None: the account has NO usable password; the person sets their own through a one-time link (see setup_link)."""
    username, email = _clean(username), _clean(email, 254)
    if not username and password is None:
        username = _derive_username(email)
    if not username:
        raise DomainError("Choose a username.", "invalid_username")
    if User.objects.filter(username__iexact=username).exists():
        raise DomainError("That username is taken.", "username_taken")
    try:
        validate_email(email)
    except ValidationError:
        raise DomainError("Enter a valid email address.", "invalid_email")
    if User.objects.filter(email__iexact=email).exists():
        raise DomainError("An account with this email already exists.", "email_taken")
    if password is not None:
        try:
            validate_password(password or "", User(username=username, email=email))
        except ValidationError as e:
            raise DomainError(" ".join(e.messages), "weak_password")
    first, _, last = _clean(full_name).partition(" ")
    user = User.objects.create_user(username=username, email=email, password=password, first_name=first[:150], last_name=last[:150])
    if approval:
        AccountApproval.objects.create(user=user, status=approval)
    return user


def _find_user(ref):
    ref = _clean(ref, 254)
    q = User.objects.filter(username__iexact=ref) or User.objects.filter(email__iexact=ref)
    if not q.exists():
        raise DomainError("No user with that username or email.", "user_not_found")
    return q.first()


def setup_link(request, user, org_name=""):
    """One-time, expiring password-setup link for a user an administrator created (the existing password-reset mechanism: the token
    dies when the password is set). Emailed when mail is configured; the link is also returned so it can be copied. -> dict"""
    from django.conf import settings
    from django.core.mail import EmailMessage

    from apps.documents import mail
    from apps.organizations import members

    url, path = members.reset_link(request, user)
    sent = False
    if url and mail.is_configured():
        try:
            EmailMessage(subject="Set your Hisaab password",
                         body=(f"An administrator created an account for you{f' for {org_name}' if org_name else ''}.\n\nYour username: {user.get_username()}\n"
                               f"Open this link to choose your password (it works once and expires):\n{url}\n\nIf you did not expect this, ignore this email."),
                         from_email=settings.DEFAULT_FROM_EMAIL or None, to=[user.email]).send()
            sent = True
        except Exception:
            sent = False
    return {"setup_url": url, "setup_path": path, "emailed": sent, "username": user.get_username()}


def _assign_plan(org, actor, plan, billing_period="monthly"):
    if plan:
        from apps.subscriptions import services as subs

        subs.assign(org, actor, plan=plan, billing_period=billing_period)


# ---- registration -----------------------------------------------------------------------------------------------------------------
@transaction.atomic
def register(*, full_name, username, email, password, organization_name, plan="", billing_period="monthly", einvoicing=False,
             tax_profile=None):
    """Public sign-up. The account can sign in at once; a self-registered organization opens when its package is paid."""
    from apps.organizations.services import create_organization
    from apps.subscriptions.models import Plan

    name = _clean(organization_name, 200)
    if not name:
        raise DomainError("Enter the business name.", "invalid_organization")
    plan = _clean(plan, 30)
    if not plan:
        raise DomainError("Choose a plan.", "plan_required")
    if not Plan.objects.filter(code=plan, is_active=True).exists():
        raise DomainError("Unknown plan.", "plan_not_found")
    if billing_period not in ("monthly", "annual"):
        raise DomainError("Billing period must be monthly or annual.", "invalid_period")
    # Collected from every business, whichever package it picks, so e-invoicing can be registered for it later without asking again.
    from apps.einvoicing import services as einvoicing_services

    user = _new_user(username=username, email=email, password=password, full_name=full_name)
    profile = einvoicing_services.clean_profile(tax_profile or {})  # a refusal here rolls the new account back
    org = create_organization(user, name=name, base_currency="AED")
    Organization.objects.filter(pk=org.pk).update(requested_plan=plan, requested_billing_period=billing_period, self_registered=True,
                                                  requested_einvoicing=bool(einvoicing) and plan != "einvoicing", legal_name=profile["legal_name"])
    einvoicing_services.store_profile(org, user, profile)
    from apps.subscriptions.packages import sync

    sync(org.pk)
    return user, org


# ---- approvals --------------------------------------------------------------------------------------------------------------------
def _decide_user(user, actor, status, note=""):
    a, _ = AccountApproval.objects.get_or_create(user=user)
    a.status, a.note, a.decided_by, a.decided_at = status, _clean(note, 300), actor, timezone.now()
    a.save()
    if status != "approved":
        from rest_framework.authtoken.models import Token

        Token.objects.filter(user=user).delete()  # signed-in sessions end at once
    return a


@transaction.atomic
def approve_organization(org, actor, *, plan="", billing_period="", note="", payment=None, trial_days=None):
    """Approval is a separate decision from payment and from subscription validity. A SELF-REGISTERED organization is never opened without
    a confirmed plan AND either a payment already received (payment={amount, paid_on, method, reference}) or an explicitly authorised trial
    (trial_days plus a written reason in `note`). Other organizations may be approved without a plan (they stay unrestricted)."""
    from apps.subscriptions.models import Subscription

    org = Organization.objects.select_for_update().get(pk=org.pk)
    has_sub = Subscription.objects.filter(organization=org).exists()
    plan = plan or (org.requested_plan if org.self_registered and not has_sub else "")
    billing_period = billing_period or org.requested_billing_period or "monthly"
    if org.self_registered and not has_sub:
        if not plan:
            raise DomainError("Choose a plan: a registered organization cannot be approved without one.", "plan_required")
        if payment is None and not trial_days:
            raise DomainError("Record the payment received, or explicitly authorise a trial, before approving a registered organization.",
                              "payment_or_trial_required")
        if payment is not None and trial_days:
            raise DomainError("Choose either a payment or a trial, not both.", "payment_or_trial_required")
        if trial_days:
            try:
                trial_days = int(trial_days)
            except (TypeError, ValueError):
                raise DomainError("Enter the trial length in days.", "invalid_trial")
            if not 1 <= trial_days <= 365:
                raise DomainError("A trial lasts between 1 and 365 days.", "invalid_trial")
            if len(_clean(note, 300)) < 3:
                raise DomainError("Write the reason the trial is authorised.", "trial_reason_required")
    if has_sub and (payment is not None or trial_days):
        raise DomainError("This organization already has a subscription; record payments from Plans & subscriptions.", "already_subscribed")
    org.approval_status, org.approval_note, org.approval_decided_by, org.approval_decided_at = "approved", _clean(note, 300), actor, timezone.now()
    org.save()
    for m in Membership.objects.filter(organization=org, role="owner").select_related("user"):  # the applicant becomes usable with it
        if access.account_status(m.user) == "pending":
            _decide_user(m.user, actor, "approved", "Approved with the organization")
    if plan and not has_sub:
        from apps.subscriptions import services as subs

        subs.assign(org, actor, plan=plan, billing_period=billing_period, trial_days=trial_days or None, payment=payment,
                    einvoicing=org.requested_einvoicing,
                    notes=(f"Trial authorised: {_clean(note, 250)}" if trial_days else ""))
    return org


@transaction.atomic
def reject_organization(org, actor, reason=""):
    reason = _clean(reason, 300)
    if len(reason) < 3:
        raise DomainError("Give a reason for rejecting.", "reason_required")
    org = Organization.objects.select_for_update().get(pk=org.pk)
    org.approval_status, org.approval_note, org.approval_decided_by, org.approval_decided_at = "rejected", reason, actor, timezone.now()
    org.save()
    return org


def approve_user(user, actor, note=""):
    return _decide_user(user, actor, "approved", note)


def reject_user(user, actor, reason=""):
    reason = _clean(reason, 300)
    if len(reason) < 3:
        raise DomainError("Give a reason for rejecting.", "reason_required")
    if access.is_platform_admin(user):
        raise Forbidden("An administrator cannot be rejected. Remove them as an administrator first.", "admin_protected")
    return _decide_user(user, actor, "rejected", reason)


# ---- admin-created organizations and users ---------------------------------------------------------------------------------------------
@transaction.atomic
def create_organization_for(actor, *, name, owner, base_currency="AED", legal_name="", plan="", billing_period="monthly"):
    """owner: {"user": "<username or email>"} for an existing account, or {email, full_name[, username]} for a new one, who then sets
    their own password through a one-time link. Returns (org, owner_user, created_new_user)."""
    from apps.organizations.services import create_organization

    name = _clean(name, 200)
    if not name:
        raise DomainError("Enter the organization name.", "invalid_organization")
    created = False
    if owner.get("user"):
        user = _find_user(owner["user"])
        if access.account_status(user) != "approved":
            raise DomainError("That account is not approved.", "user_not_approved")
    else:
        user = _new_user(username=owner.get("username", ""), email=owner.get("email"), password=None, full_name=owner.get("full_name", ""))
        created = True
    org = create_organization(user, name=name, legal_name=_clean(legal_name, 200), base_currency=(base_currency or "AED").upper()[:3])
    Organization.objects.filter(pk=org.pk).update(approval_decided_by=actor, approval_decided_at=timezone.now())
    _assign_plan(org, actor, plan, billing_period)
    return org, user, created


@transaction.atomic
def create_user_for(actor, *, username="", email="", full_name="", organization=None, role="accountant", branch=None, user_ref=""):
    """An approved account without a password (they set it through a one-time link). With `organization`, also a membership
    (the plan's seat limit applies). An existing account is referenced by user_ref and gets no new link. -> (user, membership, created)"""
    created = not user_ref
    user = _find_user(user_ref) if user_ref else _new_user(username=username, email=email, password=None, full_name=full_name)
    if access.account_status(user) != "approved":
        raise DomainError("That account is not approved.", "user_not_approved")
    m = add_member(actor, organization, user, role=role, branch_id=branch) if organization is not None else None
    return user, m, created


@transaction.atomic
def add_member(actor, org, user, *, role, branch_id=None):
    """Administrator adds an existing, approved user to an organization (owners and admins of the organization cannot do this)."""
    from apps.organizations import members
    from apps.subscriptions import limits

    members._lock(org)
    role = members._valid_role(role)
    if Membership.objects.filter(organization=org, user=user).exists():
        raise DomainError("This person is already a member of that organization.", "already_member")
    limits.check_seat(org, include_pending=False)
    branch = members._branch_for(org, branch_id)
    m = Membership.objects.create(organization=org, user=user, role=role, permissions=None, invited_by=actor)
    members._grant_branch(m, branch)
    members._record(org, actor, members.AccessChange.Event.MEMBER_ADDED, target_user=user, membership_id=m.pk,
                    details={"role": [None, role], "added_by_platform_admin": True})
    return m


# ---- administrators -------------------------------------------------------------------------------------------------------------------
@transaction.atomic
def add_admin(actor, *, user_ref="", username="", email="", full_name=""):
    created = not user_ref
    user = _find_user(user_ref) if user_ref else _new_user(username=username, email=email, password=None, full_name=full_name)
    if access.account_status(user) != "approved":
        raise DomainError("That account is not approved.", "user_not_approved")
    if access.is_platform_admin(user):
        raise DomainError("That user is already an administrator.", "already_admin")
    return PlatformAdmin.objects.create(user=user, created_by=actor), created


def remove_admin(actor, user):
    main = access.main_admin()
    if main is not None and user.pk == main.pk:
        raise Forbidden("The main administrator cannot be removed.", "main_admin_protected")
    row = getattr(user, "platform_admin", None)
    if row is None:
        raise Forbidden("This account is a superuser, managed outside the application; only administrators added here can be removed.",
                        "superuser_protected")
    if user.pk == actor.pk:
        raise Forbidden("You cannot remove yourself as an administrator.", "self_change")
    row.delete()
