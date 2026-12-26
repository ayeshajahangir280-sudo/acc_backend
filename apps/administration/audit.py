from .models import AdminAuditLog


def log(request, action, *, target_type="", target_id=None, target_label="", **detail):
    """Record a sensitive administrative action. Never stores passwords or links; `detail` values are stringified."""
    user = getattr(request, "user", None)
    ip = (request.META.get("REMOTE_ADDR") or None) if request is not None else None
    return AdminAuditLog.objects.create(actor=user if user is not None and user.is_authenticated else None, actor_name=getattr(user, "username", "")[:150],
                                        action=action, target_type=target_type, target_id=target_id, target_label=str(target_label)[:200],
                                        detail={k: str(v) for k, v in detail.items() if v not in (None, "")}, ip_address=ip)
