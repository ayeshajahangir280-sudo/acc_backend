from rest_framework.routers import DefaultRouter

from .views import AdminAdminViewSet, AuditLogView, OrganizationAdminViewSet, OverviewView, UserAdminViewSet

router = DefaultRouter()
router.register("platform/organizations", OrganizationAdminViewSet, basename="platform-organization")
router.register("platform/users", UserAdminViewSet, basename="platform-user")
router.register("platform/admins", AdminAdminViewSet, basename="platform-admin")
router.register("platform/audit", AuditLogView, basename="platform-audit")
router.register("platform/overview", OverviewView, basename="platform-overview")
urlpatterns = router.urls
