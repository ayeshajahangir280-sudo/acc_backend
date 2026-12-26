from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import MySubscriptionView, PlanViewSet, PublicPlansView, SubscriptionAdminViewSet

router = DefaultRouter()
router.register("plans", PlanViewSet, basename="plan")
router.register("platform/subscriptions", SubscriptionAdminViewSet, basename="platform-subscription")
urlpatterns = [path("public/plans/", PublicPlansView.as_view())] + router.urls + [path("subscription/", MySubscriptionView.as_view(), name="my-subscription")]
