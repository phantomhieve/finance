"""Custom Django middleware for Vault."""
from __future__ import annotations

import time

from django.conf import settings
from django.utils.csp import CSP

_SESSION_TOUCH_INTERVAL_SECONDS = 24 * 60 * 60  # Renew sliding session cookie at most once per day
_SESSION_TOUCH_KEY = "_session_touched_at"
_SKIP_SESSION_PREFIXES = (
    "/static/",
    "/media/",
    "/favicon.ico",
    "/sw.js",
    "/apple-touch-icon",
)


class SlidingSessionMiddleware:
    """Renew authenticated sessions on a 24-hour sliding window without writing on every request.

    Replaces `SESSION_SAVE_EVERY_REQUEST = True`, avoiding a `django_session` DB write
    on every GET/image/API request while preserving the 30-day rolling session lifetime.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path or ""
        if not (
            path.startswith(_SKIP_SESSION_PREFIXES)
            or path.endswith("/photo/")
        ):
            user = getattr(request, "user", None)
            if user is not None and user.is_authenticated:
                now = int(time.time())
                last_touch = request.session.get(_SESSION_TOUCH_KEY, 0)
                if not isinstance(last_touch, (int, float)) or (now - last_touch) >= _SESSION_TOUCH_INTERVAL_SECONDS:
                    request.session[_SESSION_TOUCH_KEY] = now
        return self.get_response(request)


class AdminUnfoldCSPMiddleware:
    """Scope `'unsafe-eval'` strictly to Django Unfold admin (`/vault-manage/`),
    where standard Alpine.js requires it, so the user-facing app enforces a tighter CSP.

    Must be listed *after* `ContentSecurityPolicyMiddleware` so its response phase
    sets `response._csp_config` before `ContentSecurityPolicyMiddleware` serialises the header.
    """

    def __init__(self, get_response):
        self.get_response = get_response
        self._admin_prefix = f"{getattr(settings, '_ADMIN_PREFIX', '/vault-manage').rstrip('/')}/"

    def __call__(self, request):
        response = self.get_response(request)
        path = request.path or ""
        if path.startswith(self._admin_prefix) and not hasattr(response, "_csp_config"):
            base_csp = getattr(settings, "SECURE_CSP", None)
            if base_csp:
                script_src = list(base_csp.get("script-src", []))
                if CSP.UNSAFE_EVAL not in script_src:
                    script_src.append(CSP.UNSAFE_EVAL)
                response._csp_config = {**base_csp, "script-src": script_src}
        return response
