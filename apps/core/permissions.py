from rest_framework.permissions import SAFE_METHODS, BasePermission

ORG_HEADER = "HTTP_X_ORGANIZATION_ID"
WRITE_ROLES = {"owner", "admin", "accountant"}
ADMIN_ROLES = {"owner", "admin"}


class IsOrgMember(BasePermission):
    """Resolves the active organization from the X-Organization-ID header and checks membership.

    Sets request.organization / request.membership. Viewers are read-only.
    """

    message = "You do not have access to this organization."

    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated):
            return False
        raw = request.META.get(ORG_HEADER)
        if not raw or not raw.isdigit():
            self.message = "X-Organization-ID header is required."
            return False
        from apps.organizations.models import Membership

        membership = (
            Membership.objects.select_related("organization")
            .filter(user=user, organization_id=int(raw), organization__is_active=True, is_active=True)
            .first()
        )
        if membership is None:
            return False
        if membership.organization.approval_status != "approved":
            from apps.core.errors import Forbidden

            raise Forbidden("This organization is " + ("waiting for administrator approval." if membership.organization.approval_status == "pending"
                                                       else "not approved.") , "organization_not_approved")
        request.organization = membership.organization
        request.membership = membership
        from . import perms

        if membership.role == "sales" and type(view).__name__ not in perms.SALES_VIEWS:
            self.message = "Your account can only submit invoices."
            return False
        try:
            need = perms.resolve(request, view)
        except perms.Unmapped:
            # Fail closed: an endpoint that is not in the permission table cannot be used.
            self.message = "This action is not permitted."
            return False
        if need is None or perms.has(membership, *need):
            from apps.subscriptions import access

            access.check(request, view, need)  # plan features and expired subscriptions (organizations without a plan: no effect)
            return True
        module, action = need
        labels = dict((m[0], m[1]) for m in perms.MODULES)
        label = " or ".join(labels.get(m, m) for m in module) if isinstance(module, tuple) else labels.get(module, module)
        verb = " or ".join(action) if isinstance(action, tuple) else action
        self.message = f"You do not have permission to {verb} in {label}."
        return False
