from django.urls import path

from . import views

urlpatterns = [
    path("departments/", views.department_list, name="department_list"),
    path("departments/<int:pk>/", views.department_edit, name="department_edit"),
    path("subjects/", views.subject_list, name="subject_list"),
    path("subjects/<int:pk>/", views.subject_edit, name="subject_edit"),
    path("classes/", views.class_list, name="class_list"),
    path("classes/<int:pk>/", views.class_edit, name="class_edit"),
    path("students/", views.student_list, name="student_list"),
    path("students/new/", views.student_edit, name="student_new"),
    path("students/<int:pk>/", views.student_edit, name="student_edit"),
    path("students/import/", views.student_import, name="student_import"),
]
