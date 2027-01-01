from django.contrib import admin

from .models import UserPackage


@admin.register(UserPackage)
class UserPackageAdmin(admin.ModelAdmin):
    """Read-only: which user has which package. "status" and "valid_until" are as of the last change."""

    list_display = ["username", "email", "organization_name", "role", "package", "billing_period", "status", "valid_until"]
    list_filter = ["package", "status"]
    search_fields = ["username", "email", "organization_name"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
