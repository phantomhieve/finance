"""Custom Django middleware for Vault."""
from __future__ import annotations

import time

from django.conf import settings
from django.utils.csp import CSP

from pftracker.logging_config import (
    emit_http_access_log,
    get_log_context,
    reset_log_context,
    resolve_client_ip,
    set_log_actor,
    start_request_context,
)

_SESSION_TOUCH_INTERVAL_SECONDS = 24 * 60 * 60  # Renew sliding session cookie at most once per day
_SESSION_TOUCH_KEY = "_session_touched_at"
_SKIP_SESSION_PREFIXES = (
    "/static/",
    "/media/",
    "/favicon.ico",
    "/sw.js",
    "/apple-touch-icon",
)


def _extract_django_client_ip(request) -> str:
    return resolve_client_ip(
        request.META.get("REMOTE_ADDR") or "",
        cf_connecting_ip=request.META.get("HTTP_CF_CONNECTING_IP") or "",
        x_forwarded_for=request.META.get("HTTP_X_FORWARDED_FOR") or "",
        trust_cf_header=getattr(settings, "TRUST_CF_CONNECTING_IP", None),
    )


def _attach_actor(request) -> None:
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        set_log_actor(getattr(user, "pk", None), getattr(user, "group_id", None))


class RequestContextMiddleware:
    """Enrich per-request log context with authenticated user_id/group_id and X-Request-ID.

    Under ASGI (``pftracker.asgi:application``), the outer ``RequestObservabilityMiddleware``
    owns the ``request_id`` lifecycle and emits the single structured ``vault.access`` log;
    this middleware only populates ``request.request_id`` and ``user_id``/``group_id`` into
    the shared mutable context dict (surviving ``sync_to_async`` back to ASGI).

    Under WSGI / ``manage.py runserver`` / Django ``TestCase`` client (where ASGI middleware
    does not run), this middleware owns the lifecycle, sets ``X-Request-ID`` on the response,
    and emits the structured ``vault.access`` log with identical ``/healthz`` suppression.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        existing = get_log_context()
        if existing.get("request_id"):
            request.request_id = existing["request_id"]
            _attach_actor(request)
            response = self.get_response(request)
            _attach_actor(request)
            return response

        incoming_rid = request.META.get("HTTP_X_REQUEST_ID")
        method = (request.method or "GET").upper()
        path = request.path or "/"
        ctx, token = start_request_context(request_id=incoming_rid, method=method, path=path)
        rid = ctx["request_id"]
        request.request_id = rid
        _attach_actor(request)

        t0 = time.perf_counter()
        status_code = 500
        try:
            response = self.get_response(request)
            status_code = getattr(response, "status_code", 200)
            _attach_actor(request)
            if "X-Request-ID" not in response:
                response["X-Request-ID"] = rid
            return response
        finally:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            emit_http_access_log(
                method=method,
                path=path,
                status=status_code,
                duration_ms=duration_ms,
                client_ip=_extract_django_client_ip(request),
            )
            reset_log_context(token)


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
