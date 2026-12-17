from django.urls import path

from . import views_admin
from . import views_faculty as v

urlpatterns = [
    path("", v.dashboard, name="staff_dashboard"),
    path("search/", views_admin.command_search, name="command_search"),
    path("notifications/", views_admin.notifications, name="staff_notifications"),
    path("exams/", v.exam_list, name="exam_list"),
    path("exams/new/", v.exam_edit, name="exam_new"),
    path("exams/<int:pk>/", v.exam_detail, name="exam_detail"),
    path("exams/<int:pk>/edit/", v.exam_edit, name="exam_edit"),
    path("exams/<int:pk>/publish/", v.exam_publish, name="exam_publish"),
    path("exams/<int:pk>/close/", v.exam_close, name="exam_close"),
    path("exams/<int:pk>/projector/", v.exam_projector, name="exam_projector"),
    path("exams/<int:pk>/monitor/", v.exam_monitor, name="exam_monitor"),
    path("exams/<int:pk>/monitor/data/", v.monitor_data, name="monitor_data"),
    path("exams/<int:pk>/students/<int:student_pk>/action/", v.monitor_action, name="monitor_action"),
    path("exams/<int:pk>/students/<int:student_pk>/violations/", v.attempt_violations, name="attempt_violations"),
    path("exams/<int:pk>/students/<int:student_pk>/recovery/", v.issue_recovery_code, name="issue_recovery_code"),
    path("exams/<int:pk>/students/<int:student_pk>/proctoring/", v.attempt_proctoring, name="attempt_proctoring"),
    path("exams/<int:pk>/snapshots/<int:snapshot_pk>/", v.proctor_snapshot, name="proctor_snapshot"),
    path("exams/<int:pk>/students/<int:student_pk>/", v.attempt_detail, name="attempt_detail"),
    path("exams/<int:pk>/results/", v.exam_results, name="exam_results"),
    path("exams/<int:pk>/results.csv", v.exam_results_csv, name="exam_results_csv"),
    path("exams/<int:pk>/results/publish/", v.exam_publish_results, name="exam_publish_results"),
]
