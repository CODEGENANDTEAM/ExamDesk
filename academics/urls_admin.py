from django.urls import path

from . import views

urlpatterns = [
    path("classes/", views.class_list, name="class_list"),
    path("classes/<int:pk>/", views.class_edit, name="class_edit"),
    path("students/", views.student_list, name="student_list"),
    path("students/new/", views.student_edit, name="student_new"),
    path("students/<int:pk>/", views.student_edit, name="student_edit"),
    path("students/import/", views.student_import, name="student_import"),
]
