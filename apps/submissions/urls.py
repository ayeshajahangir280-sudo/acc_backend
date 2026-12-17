from rest_framework.routers import DefaultRouter

from .views import InvoiceNumberRangeViewSet, NotificationViewSet, SubmissionViewSet

router = DefaultRouter()
router.register("sales-submissions", SubmissionViewSet, basename="sales-submission")
router.register("invoice-number-ranges", InvoiceNumberRangeViewSet, basename="invoice-number-range")
router.register("submission-notifications", NotificationViewSet, basename="submission-notification")
urlpatterns = router.urls
