from django.contrib import admin
from django.contrib.auth.admin import UserAdmin

from .models import AuditLog, College, User


def superuser_only(request):
    return request.user.is_active and request.user.is_superuser


# Django admin is for the platform superuser only, never for college staff.
admin.site.has_permission = superuser_only
admin.site.site_header = "ExamDesk platform admin"


@admin.register(User)
class ExamDeskUserAdmin(UserAdmin):
    fieldsets = UserAdmin.fieldsets + (("College", {"fields": ("college", "role")}),)
    list_display = ("username", "college", "role", "is_active", "is_superuser")
    list_filter = ("college", "role", "is_active")


@admin.register(College)
class CollegeAdmin(admin.ModelAdmin):
    list_display = ("name", "violation_policy", "created_at")


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "college", "actor", "action", "target", "ip")
    list_filter = ("college", "action")
    readonly_fields = [f.name for f in AuditLog._meta.fields]
