"""Host-based routing: uploaddesk.<domain> is served by this same app with its own URLconf.

Sessions and CSRF cookies are host-only (no Domain attribute; in production the
``__Host-`` prefix makes browsers enforce that), so a student's UploadDesk session
and a faculty member's ExamDesk session never share a cookie.
"""
from __future__ import annotations

from django.conf import settings
from django.core.exceptions import DisallowedHost


def request_host(request) -> str:
    try:
        host = request.get_host()
    except DisallowedHost:
        return ""
    return host.rsplit(":", 1)[0].lower() if not host.endswith("]") else host.lower()


def is_upload_host(request) -> bool:
    return bool(settings.UPLOADDESK_HOSTS) and request_host(request) in settings.UPLOADDESK_HOSTS


class UploadDeskHostMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.uploaddesk = is_upload_host(request)
        if request.uploaddesk:
            request.urlconf = "uploaddesk.urls_public"
        response = self.get_response(request)
        if request.uploaddesk or request.path.startswith("/upload/"):
            response.setdefault("Cache-Control", "no-store")
        return response
