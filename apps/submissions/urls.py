from rest_framework.routers import DefaultRouter

from .views import NotificationViewSet, SubmissionViewSet

router = DefaultRouter()
router.register("sales-submissions", SubmissionViewSet, basename="sales-submission")
router.register("submission-notifications", NotificationViewSet, basename="submission-notification")
urlpatterns = router.urls
