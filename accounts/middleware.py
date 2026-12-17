from django.conf import settings


class SecurityHeadersMiddleware:
    """Strict CSP (no inline script or style anywhere) plus a few headers
    Django's SecurityMiddleware does not set."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        camera_page = getattr(request, "examdesk_camera_page", False) is True
        if request.path.startswith("/django-admin/"):
            # Django's own admin uses inline scripts; it is superuser-only.
            csp = "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
        else:
            host = request.get_host() if request.META.get("HTTP_HOST") else ""
            ws = f" wss://{host} ws://{host}" if host and settings.DEBUG else (f" wss://{host}" if host else "")
            # The mobile (camera-proctored) exam page runs MediaPipe face tracking, which is
            # WebAssembly served from our own static files. 'wasm-unsafe-eval' lets the page
            # compile WebAssembly only; it does NOT allow eval() or new Function() for JavaScript.
            # No other page gets it.
            script = "'self' 'wasm-unsafe-eval'" if camera_page else "'self'"
            csp = (
                f"default-src 'self'; script-src {script}; style-src 'self'; img-src 'self' data: blob:; "
                f"font-src 'self'; connect-src 'self'{ws} {settings.AXONDESK_AGENT_URL}; "
                "frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'"
            )
        response.setdefault("Content-Security-Policy", csp)
        # The camera is allowed for this origin on the mobile exam page only.
        response.setdefault(
            "Permissions-Policy",
            f"camera=({'self' if camera_page else ''}), microphone=(), geolocation=(), payment=(), fullscreen=(self), window-management=(self)",
        )
        response.setdefault("Cross-Origin-Resource-Policy", "same-origin")
        if request.path.startswith(("/exam/", "/staff/", "/college/")):
            response.setdefault("Cache-Control", "no-store")
        return response
