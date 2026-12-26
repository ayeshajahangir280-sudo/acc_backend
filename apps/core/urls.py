from django.urls import path

from .views import AuditLogView, PasswordResetConfirmView, InvitationAcceptView, InvitationLookupView, LoginView, LogoutView, MeView, RegisterView

urlpatterns = [
    path("auth/login/", LoginView.as_view()),
    path("auth/logout/", LogoutView.as_view()),
    path("auth/register/", RegisterView.as_view()),
    path("auth/me/", MeView.as_view()),
    path("auth/password-reset/confirm/", PasswordResetConfirmView.as_view()),
    path("audit/", AuditLogView.as_view()),
    path("auth/invitations/lookup/", InvitationLookupView.as_view()),
    path("auth/invitations/accept/", InvitationAcceptView.as_view()),
]
