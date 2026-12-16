from django.urls import path

from . import views

urlpatterns = [
    path("questions/", views.question_list, name="question_list"),
    path("questions/new/", views.question_edit, name="question_new"),
    path("questions/<int:pk>/", views.question_edit, name="question_edit"),
    path("questions/<int:pk>/delete/", views.question_delete, name="question_delete"),
    path("questions/import/", views.question_import, name="question_import"),
]
