from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path

from accounts import views as account_views

urlpatterns = [
    path("", account_views.home, name="home"),
    path("login/", account_views.LoginView.as_view(), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("healthz/live/", account_views.health_live, name="health_live"),
    path("healthz/ready/", account_views.health_ready, name="health_ready"),
    path("college/", include("accounts.urls")),
    path("college/", include("academics.urls_admin")),
    path("college/", include("exams.urls_admin")),
    path("staff/", include("academics.urls_staff")),
    path("staff/", include("exams.urls_faculty")),
    path("staff/uploads/", include("uploaddesk.urls_staff")),
    path("exam/", include("exams.urls_student")),
    # UploadDesk student pages. In production they live on their own host
    # (UPLOADDESK_HOSTS, see uploaddesk/middleware.py); here they redirect there.
    path("upload/", include("uploaddesk.urls_student")),
    path("django-admin/", admin.site.urls),
]
