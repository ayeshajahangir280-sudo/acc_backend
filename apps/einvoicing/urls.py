from rest_framework.routers import DefaultRouter

from .views import EInvoiceSettingsViewSet, EInvoiceViewSet

router = DefaultRouter()
router.register("einvoice-settings", EInvoiceSettingsViewSet, basename="einvoice-settings")
router.register("einvoices", EInvoiceViewSet, basename="einvoice")
urlpatterns = router.urls
