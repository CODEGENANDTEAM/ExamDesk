"""URLconf for the UploadDesk host (e.g. uploaddesk.codexonic.cloud): student pages only.

Staff manage submissions on the ExamDesk host (/staff/uploads/).
"""
from django.urls import include, path

from accounts import views as account_views

urlpatterns = [
    path("", include("uploaddesk.urls_student")),
    path("healthz/live/", account_views.health_live, name="health_live"),
    path("healthz/ready/", account_views.health_ready, name="health_ready"),
]
