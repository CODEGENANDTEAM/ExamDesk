from django.urls import path

from . import views_staff as v

urlpatterns = [
    path("", v.assignment_list, name="upload_list"),
    path("new/", v.assignment_edit, name="upload_new"),
    path("<int:pk>/", v.assignment_detail, name="upload_detail"),
    path("<int:pk>/edit/", v.assignment_edit, name="upload_edit"),
    path("<int:pk>/publish/", v.assignment_publish, name="upload_publish"),
    path("<int:pk>/close/", v.assignment_close, name="upload_close"),
    path("<int:pk>/templates/", v.template_add, name="upload_template_add"),
    path("<int:pk>/templates/<int:tpk>/delete/", v.template_delete, name="upload_template_delete"),
    path("<int:pk>/templates/<int:tpk>/file/", v.template_file, name="upload_template_file"),
    path("<int:pk>/recheck/", v.recheck, name="upload_recheck"),
    path("<int:pk>/progress/", v.progress, name="upload_progress"),
    path("<int:pk>/results/", v.results, name="upload_results"),
    path("<int:pk>/results.csv", v.results_csv, name="upload_results_csv"),
    path("<int:pk>/pairs/<int:mpk>/", v.pair_detail, name="upload_pair"),
    path("<int:pk>/pairs/<int:mpk>/review/", v.pair_review, name="upload_pair_review"),
    path("<int:pk>/submissions/<int:spk>/file/", v.submission_file, name="upload_submission_file"),
]
