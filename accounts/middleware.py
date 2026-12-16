from django.conf import settings


class SecurityHeadersMiddleware:
    """Strict CSP (no inline script or style anywhere) plus a few headers
    Django's SecurityMiddleware does not set."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.path.startswith("/django-admin/"):
            # Django's own admin uses inline scripts; it is superuser-only.
            csp = "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
        else:
            host = request.get_host() if request.META.get("HTTP_HOST") else ""
            ws = f" wss://{host} ws://{host}" if host and settings.DEBUG else (f" wss://{host}" if host else "")
            csp = (
                "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
                f"font-src 'self'; connect-src 'self'{ws} {settings.AXONDESK_AGENT_URL}; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'"
            )
        response.setdefault("Content-Security-Policy", csp)
        response.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), fullscreen=(self), window-management=(self)")
        response.setdefault("Cross-Origin-Resource-Policy", "same-origin")
        if request.path.startswith(("/exam/", "/staff/", "/college/")):
            response.setdefault("Cache-Control", "no-store")
        return response
