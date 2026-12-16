from django.urls import path

from . import views

urlpatterns = [
    path("settings/", views.college_settings, name="college_settings"),
    path("staff/", views.staff_list, name="staff_list"),
    path("staff/<int:pk>/toggle/", views.staff_toggle, name="staff_toggle"),
    path("staff/<int:pk>/password/", views.staff_password, name="staff_password"),
    path("audit/", views.audit_log, name="audit_log"),
    path("audit/students/", views.audit_students, name="audit_students"),
]
