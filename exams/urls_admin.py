from django.urls import path

from . import views_admin as v

urlpatterns = [
    path("lab-pcs/", v.lab_pc_list, name="lab_pc_list"),
    path("lab-pcs/authorise-pending/", v.lab_pc_authorise_pending, name="lab_pc_authorise_pending"),
    path("lab-pcs/<int:pk>/", v.lab_pc_action, name="lab_pc_action"),
    path("permissions/", v.permission_list, name="permission_list"),
    path("permissions/<int:pk>/delete/", v.permission_delete, name="permission_delete"),
]
