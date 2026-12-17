from django.urls import path

from . import views_student as v

urlpatterns = [
    path("", v.signin, name="upload_signin"),
    path("submission/", v.home, name="upload_home"),
    path("submission/upload/", v.upload, name="upload_file"),
    path("submission/receipt/<int:pk>/", v.receipt, name="upload_receipt"),
    path("submission/template/<int:pk>/", v.template_download, name="upload_template"),
    path("signout/", v.signout, name="upload_signout"),
]
