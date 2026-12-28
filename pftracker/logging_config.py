"""Structured JSON logging, secret/PII redaction, request correlation, and optional Loki Push handler.

Designed for Vault's dual-mode deployment:
- **k3s / container native (default in production)**: single-line structured JSON to ``stdout``
  for Grafana Alloy / Promtail scraping with zero extra infrastructure dependencies.
- **Optional direct Grafana Loki Push API**: enabled when ``LOKI_URL`` is set, using stdlib
  ``urllib.request`` + bounded non-blocking background batching, low-cardinality stream labels,
  exponential backoff, fork-safety for Gunicorn workers, and ``atexit``/lifespan flush for CronJobs.
- **Local development**: human-readable text formatter when ``DJANGO_DEBUG=True`` unless overridden
  via ``DJANGO_LOG_FORMAT=json``.
- **MCP stdio safety**: automatically routes console logs to ``stderr`` when ``run_mcp_server``
  runs in stdio mode so MCP JSON-RPC frames on ``stdout`` are never corrupted.

This module intentionally avoids importing Django at import time so ``gunicorn.conf.py`` can import
it safely before Django initializes.
"""
from __future__ import annotations

import atexit
import contextvars
import datetime
from decimal import Decimal
import gzip
import ipaddress
import json
import logging
import os
from pathlib import Path
import queue
import re
import sys
import threading
import time
import traceback
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse, urlunparse
from urllib.request import (
    HTTPDefaultErrorHandler,
    HTTPErrorProcessor,
    HTTPHandler,
    HTTPRedirectHandler,
    HTTPSHandler,
    OpenerDirector,
    Request,
    UnknownHandler,
)
import uuid
import weakref

# ---------------------------------------------------------------------------
# Request / Actor Log Context (ContextVar holding a per-request mutable dict)
# ---------------------------------------------------------------------------

_log_context: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "vault_log_context",
    default=None,
)

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_LOKI_LABEL_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_DISALLOWED_LOKI_LABELS = frozenset({
    "request_id",
    "path",
    "url",
    "user_id",
    "group_id",
    "message",
    "traceback",
    "client_ip",
    "logger",
})

_CRON_COMMANDS = frozenset({
    "sync_expenses",
    "ai_categorize_day",
    "backfill_statements",
    "expense_reminders",
    "send_expense_summary",
    "sync_sheets",
    "refresh_prices",
    "take_snapshot",
    "generate_insights",
    "appreciate_land",
    "send_weekly_brief",
    "send_monthly_summary",
    "send_fy_review",
    "backup_db",
})
_MIGRATE_COMMANDS = frozenset({
    "migrate",
    "makemigrations",
    "createcachetable",
    "collectstatic",
})

_HEALTHZ_PATHS = frozenset({"/healthz", "/healthz/"})
_STATIC_PREFIXES = ("/static/", "/favicon.ico", "/apple-touch-icon")

# Standard LogRecord attributes excluded when harvesting structured ``extra`` fields
_STANDARD_LOG_RECORD_ATTRS = frozenset({
    "args",
    "asctime",
    "color_message",
    "created",
    "exc_info",
    "exc_text",
    "filename",
    "funcName",
    "levelname",
    "levelno",
    "lineno",
    "message",
    "module",
    "msecs",
    "msg",
    "name",
    "pathname",
    "process",
    "processName",
    "relativeCreated",
    "stack_info",
    "taskName",
    "thread",
    "threadName",
})


def sanitize_request_id(raw: str | None) -> str:
    """Validate an incoming X-Request-ID header or mint a fresh 16-hex-char ID."""
    if raw:
        candidate = raw.strip()
        if _REQUEST_ID_RE.match(candidate):
            return candidate
    return uuid.uuid4().hex[:16]


def start_request_context(
    request_id: str | None = None,
    **extra: Any,
) -> tuple[dict[str, Any], contextvars.Token]:
    """Bind a fresh mutable per-request log context dict and return ``(ctx, token)``."""
    ctx: dict[str, Any] = {"request_id": sanitize_request_id(request_id)}
    for k, v in extra.items():
        if v is not None:
            ctx[k] = v
    token = _log_context.set(ctx)
    return ctx, token


def get_log_context() -> dict[str, Any]:
    """Return the active request log context dict, or an empty dict if outside a request."""
    ctx = _log_context.get()
    return ctx if ctx is not None else {}


def set_log_actor(user_id: int | None, group_id: int | None = None) -> None:
    """Attach authenticated integer user_id and group_id (never username/email) to log context."""
    ctx = _log_context.get()
    if ctx is None:
        return
    if user_id is not None:
        try:
            ctx["user_id"] = int(user_id)
        except (TypeError, ValueError):
            pass
    if group_id is not None:
        try:
            ctx["group_id"] = int(group_id)
        except (TypeError, ValueError):
            pass


def reset_log_context(token: contextvars.Token) -> None:
    """Restore the previous ContextVar value."""
    _log_context.reset(token)


# ---------------------------------------------------------------------------
# Secret & Financial PII Redaction
# ---------------------------------------------------------------------------

_GEMINI_KEY_RE = re.compile(r"AIza[0-9A-Za-z\-_]{30,40}")
_GOOGLE_OAUTH_ACCESS_RE = re.compile(r"\bya29\.[0-9A-Za-z\-_.]{20,}")
_GOOGLE_OAUTH_REFRESH_RE = re.compile(r"(?<![A-Za-z0-9_])1//[0-9A-Za-z\-_]{20,}")
_GITHUB_TOKEN_RE = re.compile(
    r"\b(?:(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"
)
_GENERIC_API_KEY_RE = re.compile(r"(?i)\b(?:sk-[A-Za-z0-9_-]{20,}|shakti-[A-Za-z0-9_-]{10,})\b")
_FERNET_BLOB_RE = re.compile(r"\bgAAAAAB[A-Za-z0-9_\-=]{40,}\b")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")
_URI_CRED_RE = re.compile(
    r"(?i)\b((?:https?|postgres(?:ql)?|mysql|redis|rediss|amqp|mongodb(?:\+srv)?)://[^:/\s@\"']*:)(?:[^/\s@\"']+)(@)"
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(authorization[ \t]*[:=][ \t]*[\"']?(?:(?:bearer|basic|token|digest)[ \t]+)?)(\[[A-Z0-9_]*REDACTED\]|[^\s\"',;}\]]+)"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)\b(bearer[ \t]+)([A-Za-z0-9_\-\.=+/]{15,})")
_BASIC_TOKEN_RE = re.compile(r"(?i)\b(basic[ \t]+)([A-Za-z0-9+/=]{12,})")
_COOKIE_QUOTED_RE = re.compile(r"(?i)([\"']?(?:set-)?cookie[\"']?[ \t]*[:=][ \t]*[\"'])([^\"']+)([\"'])")
_COOKIE_HEADER_RE = re.compile(r"(?i)(\b(?:set-)?cookie[ \t]*:[ \t]*)([^\r\n]+)")
_SECRET_KV_QUOTED_RE = re.compile(
    r"(?i)([\"']?(?:password|passwd|pwd|statement_password|portfolio_password|"
    r"token|access_token|refresh_token|refresh_token_enc|id_token|"
    r"api_key|apikey|shakti_api_key|gemini_api_key|client_secret|secret_key|"
    r"django_secret_key|expenses_encryption_key|secret|authorization|"
    r"x-api-key|x-scope-orgid|x_scope_orgid|google_credentials_json|"
    r"sessionid|session_id|csrftoken|csrf_token|private_key|code_verifier|"
    r"loki_auth_token)[\"']?[ \t]*+[:=][ \t]*+[\"'])([^\"']{3,})([\"'])"
)
_SECRET_KV_UNQUOTED_RE = re.compile(
    r"(?i)((?:^|[?&;,\s(])(?:password|passwd|pwd|statement_password|portfolio_password|"
    r"token|access_token|refresh_token|refresh_token_enc|id_token|"
    r"api_key|apikey|shakti_api_key|gemini_api_key|client_secret|secret_key|"
    r"django_secret_key|expenses_encryption_key|secret|x-api-key|x-scope-orgid|"
    r"x_scope_orgid|google_credentials_json|sessionid|session_id|"
    r"csrftoken|csrf_token|private_key|code_verifier|loki_auth_token)"
    r"[ \t]*+[:=][ \t]*+)(\[[A-Z0-9_]*REDACTED\]|[^\s&;,\"')\]}]+)"
)
_QUERY_SECRET_RE = re.compile(r"(?i)([?&](?:key|code|code_verifier)=)(\[[A-Z0-9_]*REDACTED\]|[^\s&\"'<>]+)")

_ALREADY_REDACTED_RE = re.compile(r"^\[[A-Z0-9_]*REDACTED\]$")

# Sensitive structured-log / dict key names (normalized: lowercase, '-' -> '_')
_SENSITIVE_KEY_NAMES = frozenset({
    "password",
    "passwd",
    "pwd",
    "statement_password",
    "portfolio_password",
    "secret",
    "secret_key",
    "django_secret_key",
    "expenses_encryption_key",
    "token",
    "access_token",
    "refresh_token",
    "refresh_token_enc",
    "id_token",
    "api_key",
    "apikey",
    "shakti_api_key",
    "gemini_api_key",
    "authorization",
    "cookie",
    "set_cookie",
    "x_api_key",
    "x_scope_orgid",
    "client_secret",
    "private_key",
    "google_credentials_json",
    "sessionid",
    "session_id",
    "csrftoken",
    "csrf_token",
    "code_verifier",
    "loki_auth_token",
})
_SENSITIVE_KEY_SUFFIXES = (
    "_password",
    "_passwd",
    "_pwd",
    "_secret",
    "_secret_key",
    "_token",
    "_token_enc",
    "_api_key",
    "_apikey",
    "_private_key",
    "_credentials",
    "_credentials_json",
    "_encryption_key",
)

_MAX_SCRUB_DEPTH = 12

# Financial PII (strictly linear O(N) patterns — no overlapping whitespace quantifiers)
_PAN_RE = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")
_AADHAAR_RE = re.compile(r"\b\d{4}[ -]\d{4}[ -]\d{4}\b")
_ACCOUNT_NO_RE = re.compile(
    r"(?i)\b((?:a/c|acct?|account)(?:[ \t]++no\.?)?(?:[ \t]*+(?:is|:|#))?[ \t]*+)(\d{9,18})\b"
)
_OTP_RE = re.compile(
    r"(?i)\b((?:otp|one[ \t]++time[ \t]++password|mpin|ipin|pin|verification[ \t]++code)(?:[ \t]*+(?:is|:))?[ \t]*+)(\d{4,8})\b"
)
_DELIMITED_CARD_RE = re.compile(r"\b\d{4}[ -]\d{4}[ -]\d{4}[ -]\d{4}\b")
_CONTIGUOUS_CARD_RE = re.compile(r"\b[3456]\d{12,18}\b")


def _is_sensitive_key(key: str) -> bool:
    norm = key.strip().lower().replace("-", "_")
    return norm in _SENSITIVE_KEY_NAMES or norm.endswith(_SENSITIVE_KEY_SUFFIXES)


def _redact_group2(match: re.Match[str]) -> str:
    val = match.group(2).strip()
    if _ALREADY_REDACTED_RE.match(val):
        return match.group(0)
    return f"{match.group(1)}[REDACTED]"


def _redact_token_group2(match: re.Match[str]) -> str:
    val = match.group(2).strip()
    if _ALREADY_REDACTED_RE.match(val):
        return match.group(0)
    return f"{match.group(1)}[TOKEN_REDACTED]"


def _redact_quoted_group2(match: re.Match[str]) -> str:
    val = match.group(2).strip()
    if _ALREADY_REDACTED_RE.match(val):
        return match.group(0)
    return f"{match.group(1)}[REDACTED]{match.group(3)}"


def _luhn_valid(digits: str) -> bool:
    """Return True if a contiguous digit string satisfies the Luhn check digit algorithm."""
    total = 0
    reverse_digits = digits[::-1]
    for idx, ch in enumerate(reverse_digits):
        n = ord(ch) - 48
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return (total % 10) == 0


def _redact_contiguous_card(match: re.Match[str]) -> str:
    digits = match.group(0)
    if _luhn_valid(digits):
        return "[CARD_REDACTED]"
    return digits


def redact_log_text(text: str) -> str:
    """Scrub secrets, auth headers, cookies, URI credentials, and financial PII from log text."""
    if not text:
        return ""
    text = _GEMINI_KEY_RE.sub("[GEMINI_KEY_REDACTED]", text)
    text = _GOOGLE_OAUTH_ACCESS_RE.sub("[OAUTH_TOKEN_REDACTED]", text)
    text = _GOOGLE_OAUTH_REFRESH_RE.sub("[OAUTH_REFRESH_REDACTED]", text)
    text = _GITHUB_TOKEN_RE.sub("[API_KEY_REDACTED]", text)
    text = _GENERIC_API_KEY_RE.sub("[API_KEY_REDACTED]", text)
    text = _FERNET_BLOB_RE.sub("[FERNET_REDACTED]", text)
    text = _JWT_RE.sub("[JWT_REDACTED]", text)
    text = _URI_CRED_RE.sub(r"\1[REDACTED]\2", text)
    text = _AUTH_HEADER_RE.sub(_redact_group2, text)
    text = _BEARER_TOKEN_RE.sub(_redact_token_group2, text)
    text = _BASIC_TOKEN_RE.sub(_redact_token_group2, text)
    text = _COOKIE_QUOTED_RE.sub(_redact_quoted_group2, text)
    text = _COOKIE_HEADER_RE.sub(_redact_group2, text)
    text = _SECRET_KV_QUOTED_RE.sub(_redact_quoted_group2, text)
    text = _SECRET_KV_UNQUOTED_RE.sub(_redact_group2, text)
    text = _QUERY_SECRET_RE.sub(_redact_group2, text)
    text = _DELIMITED_CARD_RE.sub("[CARD_REDACTED]", text)
    text = _CONTIGUOUS_CARD_RE.sub(_redact_contiguous_card, text)
    text = _ACCOUNT_NO_RE.sub(r"\1[ACCOUNT_REDACTED]", text)
    text = _PAN_RE.sub("[PAN_REDACTED]", text)
    text = _AADHAAR_RE.sub("[AADHAAR_REDACTED]", text)
    text = _OTP_RE.sub(r"\1[OTP_REDACTED]", text)
    return text


def _scrub_value(value: Any, depth: int = 0) -> Any:
    """Recursively redact sensitive keys & strings inside structured extra payloads."""
    if isinstance(value, str):
        return redact_log_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if depth >= _MAX_SCRUB_DEPTH:
        return redact_log_text(str(value))[:512]
    if isinstance(value, dict):
        scrubbed: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _is_sensitive_key(key_str) and v is not None:
                scrubbed[key_str] = "[REDACTED]"
            else:
                scrubbed[key_str] = _scrub_value(v, depth + 1)
        return scrubbed
    if isinstance(value, (list, tuple)):
        return [_scrub_value(item, depth + 1) for item in value]
    return value


class SecretRedactionFilter(logging.Filter):
    """Logging filter that scrubs secrets & financial PII from messages, args, tracebacks, and extras."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = redact_log_text(rendered)
        record.args = None

        if record.exc_text:
            record.exc_text = redact_log_text(record.exc_text)
        elif record.exc_info and isinstance(record.exc_info, tuple) and record.exc_info[0] is not None:
            try:
                formatted_exc = "".join(traceback.format_exception(*record.exc_info)).rstrip()
                record.exc_text = redact_log_text(formatted_exc)
            except Exception:
                pass

        for key in list(record.__dict__.keys()):
            if key in _STANDARD_LOG_RECORD_ATTRS or key.startswith("_"):
                continue
            val = record.__dict__[key]
            if _is_sensitive_key(key) and val is not None:
                record.__dict__[key] = "[REDACTED]"
            elif isinstance(val, (str, dict, list, tuple)):
                record.__dict__[key] = _scrub_value(val)

        return True


# ---------------------------------------------------------------------------
# Environment / Component Helpers
# ---------------------------------------------------------------------------

def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("true", "1", "yes", "on")


def _env_float(name: str, default: float, min_val: float, max_val: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
    except ValueError:
        return default
    return max(min_val, min(max_val, val))


def _env_int(name: str, default: int, min_val: int, max_val: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        return default
    return max(min_val, min(max_val, val))


def is_mcp_stdio_mode(argv: list[str] | None = None) -> bool:
    """Return True when running ``manage.py run_mcp_server`` in stdio transport mode."""
    args = sys.argv if argv is None else argv
    return "run_mcp_server" in args and "--sse" not in args


def detect_management_command(argv: list[str] | None = None) -> str | None:
    """Return the Django management subcommand if invoked via manage.py, else None."""
    args = sys.argv if argv is None else argv
    if len(args) >= 2 and os.path.basename(args[0]) == "manage.py":
        cmd = args[1].strip()
        if cmd and not cmd.startswith("-"):
            return cmd
    return None


def detect_component(argv: list[str] | None = None) -> str:
    """Resolve the Vault process component label (web, cron, migrate, mcp, cli, test)."""
    explicit = os.environ.get("LOG_COMPONENT", "").strip().lower()
    if explicit:
        return re.sub(r"[^a-z0-9_-]", "", explicit)[:32] or "web"
    args = sys.argv if argv is None else argv
    if any("gunicorn" in a or "uvicorn" in a for a in args[:2]):
        return "web"
    cmd = detect_management_command(args)
    if cmd is None:
        return "web"
    if cmd == "run_mcp_server":
        return "mcp"
    if cmd == "runserver":
        return "web"
    if cmd == "test":
        return "test"
    if cmd in _MIGRATE_COMMANDS:
        return "migrate"
    if cmd in _CRON_COMMANDS:
        return "cron"
    return "cli"


def resolve_service_name() -> str:
    raw = os.environ.get("LOG_SERVICE_NAME", "vault").strip()
    return raw or "vault"


def resolve_env_name(debug: bool) -> str:
    raw = os.environ.get("VAULT_ENV", "").strip()
    if raw:
        return raw
    return "dev" if debug else "prod"


def resolve_log_format(debug: bool) -> str:
    raw = os.environ.get("DJANGO_LOG_FORMAT", "").strip().lower()
    if raw in ("json", "text"):
        return raw
    return "text" if debug else "json"


# ---------------------------------------------------------------------------
# Structured JSON & Readable Text Formatters
# ---------------------------------------------------------------------------

def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, (datetime.date, datetime.datetime)):
        return obj.isoformat()
    if isinstance(obj, uuid.UUID):
        return str(obj)
    if isinstance(obj, Path):
        return redact_log_text(str(obj))
    if isinstance(obj, BaseException):
        return redact_log_text(f"{type(obj).__name__}: {obj}")
    return redact_log_text(str(obj))


class JsonLogFormatter(logging.Formatter):
    """Single-line compact JSON formatter optimized for Grafana Loki ``| json`` LogQL pipelines."""

    def __init__(
        self,
        service: str = "vault",
        env: str = "prod",
        component: str = "web",
        command: str | None = None,
    ) -> None:
        super().__init__()
        self.service = service
        self.env = env
        self.component = component
        self.command = command

    def format(self, record: logging.LogRecord) -> str:
        ts = (
            datetime.datetime.fromtimestamp(record.created, tz=datetime.timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        try:
            message = redact_log_text(record.getMessage())
        except Exception:
            message = redact_log_text(str(record.msg))

        payload: dict[str, Any] = {
            "timestamp": ts,
            "level": record.levelname,
            "logger": record.name,
            "message": message,
            "service": self.service,
            "env": self.env,
            "component": self.component,
            "pid": record.process,
        }
        if self.command:
            payload["command"] = self.command

        ctx = get_log_context()
        if ctx:
            for key in ("request_id", "method", "path", "user_id", "group_id"):
                val = ctx.get(key)
                if val is not None:
                    payload[key] = _scrub_value(val)

        # Merge caller-provided ``extra={...}`` structured fields
        for key, val in record.__dict__.items():
            if key in _STANDARD_LOG_RECORD_ATTRS or key.startswith("_"):
                continue
            if val is not None:
                payload[key] = "[REDACTED]" if _is_sensitive_key(key) else _scrub_value(val)

        # Exception & traceback capture (always redacted)
        if record.exc_info and isinstance(record.exc_info, tuple) and record.exc_info[0] is not None:
            payload["exc_type"] = record.exc_info[0].__name__
            exc_text = record.exc_text or self.formatException(record.exc_info)
            payload["traceback"] = redact_log_text(exc_text)
        elif record.exc_text:
            payload["traceback"] = redact_log_text(record.exc_text)

        return json.dumps(
            payload,
            default=_json_default,
            ensure_ascii=False,
            separators=(",", ":"),
        )


class TextLogFormatter(logging.Formatter):
    """Readable single-line local-dev formatter with request/actor correlation tags."""

    def __init__(self, service: str = "vault", env: str = "dev", component: str = "web") -> None:
        super().__init__()
        self.service = service
        self.env = env
        self.component = component

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S")
        try:
            message = redact_log_text(record.getMessage())
        except Exception:
            message = redact_log_text(str(record.msg))

        ctx = get_log_context()
        tags: list[str] = []
        rid = record.__dict__.get("request_id") or ctx.get("request_id")
        uid = record.__dict__.get("user_id") if "user_id" in record.__dict__ else ctx.get("user_id")
        gid = record.__dict__.get("group_id") if "group_id" in record.__dict__ else ctx.get("group_id")
        if rid:
            tags.append(f"rid={rid}")
        if uid is not None:
            tags.append(f"u={uid}")
        if gid is not None:
            tags.append(f"g={gid}")
        tag_str = f" [{' '.join(tags)}]" if tags else ""

        line = f"[{ts}] {record.levelname} {record.name}{tag_str} {message}"

        exc_text = record.exc_text
        if not exc_text and record.exc_info and isinstance(record.exc_info, tuple) and record.exc_info[0] is not None:
            exc_text = self.formatException(record.exc_info)
        if exc_text:
            line = f"{line}\n{redact_log_text(exc_text)}"
        return line


# ---------------------------------------------------------------------------
# Optional Direct Grafana Loki Push API Handler (Stdlib, Non-Blocking, Fork-Safe)
# ---------------------------------------------------------------------------

def normalize_loki_url(raw_url: str | None) -> str | None:
    """Validate LOKI_URL (http/https only, no embedded credentials) and normalize to ``/loki/api/v1/push``.

    Returns ``None`` when empty or invalid (fail-open, never raises during startup).
    """
    if not raw_url:
        return None
    url = raw_url.strip()
    if not url or any(ch in url for ch in ("\r", "\n", "\t", " ")):
        return None
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    if not parsed.netloc or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None

    path = parsed.path or ""
    stripped_path = path.rstrip("/")
    if stripped_path.endswith("/loki/api/v1/push"):
        norm_path = stripped_path
    elif not stripped_path:
        norm_path = "/loki/api/v1/push"
    else:
        norm_path = f"{stripped_path}/loki/api/v1/push"

    return urlunparse((
        parsed.scheme.lower(),
        parsed.netloc,
        norm_path,
        "",
        "",
        "",
    ))


class _NoRedirectHandler(HTTPRedirectHandler):
    """Fail-closed redirect handler preventing Loki credential forwarding and SSRF pivots."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise HTTPError(req.full_url, code, f"Redirects are disabled for Loki push (HTTP {code})", headers, fp)

    def http_error_302(self, req, fp, code, msg, headers):
        raise HTTPError(req.full_url, code, f"Redirects are disabled for Loki push (HTTP {code})", headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _build_loki_opener() -> OpenerDirector:
    """Build a dedicated HTTP/HTTPS-only opener with redirects, FTP, and File handlers disabled."""
    opener = OpenerDirector()
    for handler in (
        UnknownHandler(),
        HTTPHandler(),
        HTTPSHandler(),
        _NoRedirectHandler(),
        HTTPDefaultErrorHandler(),
        HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


_LOKI_OPENER = _build_loki_opener()


def _loki_urlopen(req: Request, timeout: float = 2.0) -> Any:
    """Execute a Loki push request using the hardened, redirect-disabled HTTP/HTTPS opener."""
    return _LOKI_OPENER.open(req, timeout=timeout)


def parse_loki_labels(raw_labels: str | None) -> dict[str, str]:
    """Parse ``k1=v1,k2=v2`` static Loki stream labels, rejecting invalid or high-cardinality keys."""
    labels: dict[str, str] = {}
    if not raw_labels:
        return labels
    for pair in raw_labels.split(","):
        pair = pair.strip()
        if not pair or "=" not in pair:
            continue
        k, _, v = pair.partition("=")
        key = k.strip()
        val = v.strip()
        if not key or not val:
            continue
        if key.lower() in _DISALLOWED_LOKI_LABELS:
            continue
        if not _LOKI_LABEL_NAME_RE.match(key):
            continue
        if any(ch in val for ch in ("\r", "\n")):
            continue
        labels[key] = val[:128]
    return labels


_ACTIVE_LOKI_HANDLERS: weakref.WeakSet[LokiPushHandler] = weakref.WeakSet()
_LOKI_REGISTRY_LOCK = threading.Lock()
_LOKI_STOP_SENTINEL = object()
_LOKI_FLUSH_SENTINEL = object()


def flush_loki_handlers(timeout: float = 2.0) -> None:
    """Drain and flush all active LokiPushHandler instances (called on atexit / lifespan / worker_exit)."""
    with _LOKI_REGISTRY_LOCK:
        handlers = list(_ACTIVE_LOKI_HANDLERS)
    for handler in handlers:
        try:
            handler.flush(timeout=timeout)
        except Exception:
            pass


def _close_loki_handlers_on_exit() -> None:
    with _LOKI_REGISTRY_LOCK:
        handlers = list(_ACTIVE_LOKI_HANDLERS)
    for handler in handlers:
        try:
            handler.close()
        except Exception:
            pass


atexit.register(_close_loki_handlers_on_exit)


class LokiPushHandler(logging.Handler):
    """Non-blocking, bounded-memory, fork-safe stdlib Grafana Loki Push API handler.

    Guarantees:
    - ``emit()`` never blocks request threads (``put_nowait`` with drop-on-full counter).
    - Stream labels stay strictly low-cardinality (``service``, ``env``, ``component``, ``level``,
      plus static ``LOKI_LABELS``). High-cardinality metadata stays inside the JSON log line.
    - Fail-open with exponential backoff (2s..60s) and zero recursive logging.
    - Fork-safe across Gunicorn master -> worker forks via PID tracking & lazy thread startup.
    - Graceful queue drain on ``flush()`` / ``close()`` / ``atexit`` for short-lived k8s CronJobs.
    """

    def __init__(
        self,
        url: str,
        *,
        tenant_id: str = "",
        auth_token: str = "",
        service: str = "vault",
        env: str = "prod",
        component: str = "web",
        extra_labels: dict[str, str] | str | None = None,
        timeout: float = 2.0,
        batch_size: int = 50,
        flush_interval: float = 2.0,
        queue_maxsize: int = 2000,
        compress: bool = True,
        level: int | str = logging.INFO,
    ) -> None:
        super().__init__(level=level)
        self.dropped_count = 0
        self.sent_batches = 0
        self.failed_batches = 0
        self._consecutive_failures = 0
        self._backoff_until = 0.0
        self._last_stderr_warn = 0.0

        self.endpoint = normalize_loki_url(url)
        self.disabled = self.endpoint is None
        if self.disabled:
            self._write_stderr(f"LokiPushHandler disabled: invalid LOKI_URL ({redact_log_text(str(url))})")

        self.tenant_id = self._clean_header_value(tenant_id)
        self.auth_header = self._build_auth_header(auth_token)
        self.timeout = max(0.2, min(15.0, float(timeout)))
        self.batch_size = max(1, min(500, int(batch_size)))
        self.flush_interval = max(0.1, min(30.0, float(flush_interval)))
        self.queue_maxsize = max(10, min(50_000, int(queue_maxsize)))
        self.compress = compress

        parsed_extra = (
            parse_loki_labels(extra_labels)
            if isinstance(extra_labels, str)
            else {
                k: str(v)[:128]
                for k, v in (extra_labels or {}).items()
                if _LOKI_LABEL_NAME_RE.match(k) and k.lower() not in _DISALLOWED_LOKI_LABELS
            }
        )
        self.base_labels: dict[str, str] = {
            **parsed_extra,
            "service": service or "vault",
            "env": env or "prod",
            "component": component or "web",
        }

        self._pid = os.getpid()
        self._init_runtime_state()

        if not self.disabled:
            with _LOKI_REGISTRY_LOCK:
                _ACTIVE_LOKI_HANDLERS.add(self)

    @staticmethod
    def _clean_header_value(val: str | None) -> str:
        if not val:
            return ""
        cleaned = val.strip()
        if any(ch in cleaned for ch in ("\r", "\n")):
            return ""
        return cleaned

    @classmethod
    def _build_auth_header(cls, token: str | None) -> str:
        cleaned = cls._clean_header_value(token)
        if not cleaned:
            return ""
        lower = cleaned.lower()
        if lower.startswith(("bearer ", "basic ")):
            return cleaned
        return f"Bearer {cleaned}"

    def _init_runtime_state(self) -> None:
        self._state_lock = threading.Lock()
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=self.queue_maxsize)
        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None

    def _reset_after_fork(self) -> None:
        """Reset locks, queue, and thread handle cleanly inside a freshly forked child process."""
        self._pid = os.getpid()
        self._consecutive_failures = 0
        self._backoff_until = 0.0
        self._init_runtime_state()

    def _ensure_worker_started(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        with self._state_lock:
            if self._stop_event.is_set():
                return
            if self._worker is not None and self._worker.is_alive():
                return
            t = threading.Thread(
                target=self._run_worker,
                name=f"vault-loki-push-{self._pid}",
                daemon=True,
            )
            t.start()
            self._worker = t

    def _write_stderr(self, msg: str) -> None:
        """Emit a rate-limited diagnostic directly to stderr (never via Python logging)."""
        now = time.monotonic()
        if (now - self._last_stderr_warn) < 60.0:
            return
        self._last_stderr_warn = now
        try:
            sys.stderr.write(f"[vault-loki] {redact_log_text(msg)}\n")
            sys.stderr.flush()
        except Exception:
            pass

    def emit(self, record: logging.LogRecord) -> None:
        if self.disabled:
            return
        try:
            if os.getpid() != self._pid:
                self._reset_after_fork()
            if self._stop_event.is_set():
                return
            line = self.format(record)
            labels = {**self.base_labels, "level": record.levelname.lower()}
            stream_key = tuple(sorted(labels.items()))
            ts_ns = int(record.created * 1_000_000_000)
            self._ensure_worker_started()
            try:
                self._queue.put_nowait((stream_key, ts_ns, line))
            except queue.Full:
                self.dropped_count += 1
        except Exception:
            # Fail-open: Loki issues must never crash application code.
            self.dropped_count += 1

    def _run_worker(self) -> None:
        batch: list[tuple[tuple[tuple[str, str], ...], int, str]] = []
        pending_flush_events: list[threading.Event] = []
        deadline = time.monotonic() + self.flush_interval

        try:
            while True:
                remaining = max(0.05, deadline - time.monotonic())
                force_flush = False
                try:
                    item = self._queue.get(timeout=remaining)
                    if item is _LOKI_STOP_SENTINEL:
                        # Drain queued records prior to exit, stopping early if Loki is unreachable
                        while True:
                            while len(batch) < self.batch_size:
                                try:
                                    nxt = self._queue.get_nowait()
                                except queue.Empty:
                                    break
                                if nxt is _LOKI_STOP_SENTINEL:
                                    continue
                                if isinstance(nxt, tuple) and len(nxt) == 2 and nxt[0] is _LOKI_FLUSH_SENTINEL:
                                    pending_flush_events.append(nxt[1])
                                    continue
                                batch.append(nxt)
                            if not batch:
                                break
                            ok = self._send_batch(batch, shutting_down=True)
                            batch.clear()
                            if not ok:
                                break
                        return
                    if isinstance(item, tuple) and len(item) == 2 and item[0] is _LOKI_FLUSH_SENTINEL:
                        pending_flush_events.append(item[1])
                        # Drain any queued entries ahead of/with this flush request
                        while len(batch) < self.batch_size:
                            try:
                                nxt = self._queue.get_nowait()
                            except queue.Empty:
                                break
                            if nxt is _LOKI_STOP_SENTINEL:
                                if batch:
                                    self._send_batch(batch, shutting_down=True)
                                    batch.clear()
                                return
                            if isinstance(nxt, tuple) and len(nxt) == 2 and nxt[0] is _LOKI_FLUSH_SENTINEL:
                                pending_flush_events.append(nxt[1])
                                continue
                            batch.append(nxt)
                        force_flush = True
                    else:
                        batch.append(item)
                except queue.Empty:
                    pass

                now = time.monotonic()
                if batch and (len(batch) >= self.batch_size or now >= deadline or force_flush):
                    self._send_batch(batch, shutting_down=False)
                    batch.clear()
                    deadline = time.monotonic() + self.flush_interval

                if force_flush and pending_flush_events:
                    for ev in pending_flush_events:
                        ev.set()
                    pending_flush_events.clear()

                if self._stop_event.is_set() and self._queue.empty() and not batch:
                    return
        finally:
            for ev in pending_flush_events:
                ev.set()
            pending_flush_events.clear()

    def _build_payload(
        self,
        batch: list[tuple[tuple[tuple[str, str], ...], int, str]],
    ) -> bytes:
        grouped: dict[tuple[tuple[str, str], ...], list[tuple[int, str]]] = {}
        for stream_key, ts_ns, line in batch:
            grouped.setdefault(stream_key, []).append((ts_ns, line))

        streams = []
        for stream_key, entries in grouped.items():
            entries.sort(key=lambda item: item[0])
            values: list[list[str]] = []
            last_ts = 0
            for ts_ns, line in entries:
                if ts_ns <= last_ts:
                    ts_ns = last_ts + 1
                last_ts = ts_ns
                values.append([str(ts_ns), line])
            streams.append({
                "stream": dict(stream_key),
                "values": values,
            })

        return json.dumps({"streams": streams}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def _send_batch(
        self,
        batch: list[tuple[tuple[tuple[str, str], ...], int, str]],
        *,
        shutting_down: bool,
    ) -> bool:
        if not batch or not self.endpoint:
            return True
        now = time.monotonic()
        if not shutting_down and now < self._backoff_until:
            self.dropped_count += len(batch)
            return False

        body = self._build_payload(batch)
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "vault-loki-handler/1.0",
        }
        if self.tenant_id:
            headers["X-Scope-OrgID"] = self.tenant_id
        if self.auth_header:
            headers["Authorization"] = self.auth_header
        if self.compress and len(body) >= 1024:
            body = gzip.compress(body)
            headers["Content-Encoding"] = "gzip"

        req = Request(self.endpoint, data=body, headers=headers, method="POST")
        try:
            with _loki_urlopen(req, timeout=self.timeout) as resp:
                status = getattr(resp, "status", 200)
                if 200 <= status < 300:
                    self.sent_batches += 1
                    self._consecutive_failures = 0
                    self._backoff_until = 0.0
                    return True
                raise HTTPError(self.endpoint, status, f"HTTP {status}", hdrs=None, fp=None)
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            self.failed_batches += 1
            self._consecutive_failures += 1
            backoff = min(60.0, 2.0 * (2 ** min(self._consecutive_failures - 1, 5)))
            self._backoff_until = time.monotonic() + backoff
            self._write_stderr(
                f"Push failed ({type(exc).__name__}: {redact_log_text(str(exc))}); backing off {backoff:.0f}s"
            )
            return False
        except Exception as exc:
            self.failed_batches += 1
            self._consecutive_failures += 1
            self._backoff_until = time.monotonic() + 30.0
            self._write_stderr(
                f"Unexpected push error ({type(exc).__name__}: {redact_log_text(str(exc))})"
            )
            return False

    def flush(self, timeout: float = 2.0) -> None:
        if self.disabled or os.getpid() != self._pid:
            return
        worker = self._worker
        if worker is None or not worker.is_alive():
            return
        ev = threading.Event()
        try:
            self._queue.put_nowait((_LOKI_FLUSH_SENTINEL, ev))
        except queue.Full:
            return
        ev.wait(timeout=max(0.1, timeout))

    def close(self) -> None:
        if not self.disabled and os.getpid() == self._pid:
            self._stop_event.set()
            worker = self._worker
            if worker is not None and worker.is_alive():
                try:
                    self._queue.put_nowait(_LOKI_STOP_SENTINEL)
                except queue.Full:
                    try:
                        self._queue.get_nowait()
                        self._queue.put_nowait(_LOKI_STOP_SENTINEL)
                    except Exception:
                        pass
                worker.join(timeout=2.0)
        super().close()


def _register_fork_hook() -> None:
    if hasattr(os, "register_at_fork"):
        def _after_fork_in_child() -> None:
            global _LOKI_REGISTRY_LOCK
            _LOKI_REGISTRY_LOCK = threading.Lock()
            for handler in list(_ACTIVE_LOKI_HANDLERS):
                try:
                    handler._reset_after_fork()
                except Exception:
                    pass

        os.register_at_fork(after_in_child=_after_fork_in_child)


_register_fork_hook()


# ---------------------------------------------------------------------------
# Unified Access Log Helper & Pure-ASGI SSE-Safe Observability Middleware
# ---------------------------------------------------------------------------

access_logger = logging.getLogger("vault.access")


def should_log_http_access(path: str, status: int) -> bool:
    """Return False when noisy successful healthcheck probes should be silenced."""
    if path in _HEALTHZ_PATHS and status == 200 and not _env_bool("LOG_HEALTHZ_SUCCESS", default=False):
        return False
    return True


def emit_http_access_log(
    *,
    method: str,
    path: str,
    status: int,
    duration_ms: float,
    client_ip: str = "",
) -> None:
    """Emit a single structured HTTP access log entry with appropriate severity."""
    if not should_log_http_access(path, status):
        return

    if status >= 500:
        level = logging.ERROR
    elif status >= 400:
        level = logging.WARNING
    elif path.startswith(_STATIC_PREFIXES):
        level = logging.DEBUG
    else:
        level = logging.INFO

    access_logger.log(
        level,
        "%s %s %d (%.1fms)",
        method,
        path,
        status,
        duration_ms,
        extra={
            "method": method,
            "path": path,
            "status": status,
            "duration_ms": round(duration_ms, 2),
            "client_ip": client_ip or None,
        },
    )


_TRUSTED_PROXY_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
)


def is_trusted_proxy_ip(addr: str) -> bool:
    """Return True when *addr* is a loopback or private/RFC1918 reverse-proxy IP."""
    if not addr:
        return False
    try:
        ip = ipaddress.ip_address(addr.strip())
        return any(ip in net for net in _TRUSTED_PROXY_NETS)
    except ValueError:
        return False


def resolve_client_ip(
    peer_ip: str,
    *,
    cf_connecting_ip: str = "",
    x_forwarded_for: str = "",
    trust_cf_header: bool | None = None,
) -> str:
    """Resolve client IP from proxy headers only when the peer is a trusted proxy (or TRUST_CF_CONNECTING_IP)."""
    peer = (peer_ip or "").strip()
    trusted_proxy = is_trusted_proxy_ip(peer)
    if trust_cf_header is None:
        trust_cf = _env_bool("TRUST_CF_CONNECTING_IP", default=False)
    else:
        trust_cf = bool(trust_cf_header)

    cf_ip = (cf_connecting_ip or "").strip()
    if cf_ip and (trust_cf or trusted_proxy):
        return cf_ip[:64]

    xff = (x_forwarded_for or "").strip()
    if xff and trusted_proxy:
        return xff.split(",", 1)[0].strip()[:64]

    return peer[:64]


def _extract_asgi_header(headers: list[tuple[bytes, bytes]], target: bytes) -> str:
    for k, v in headers:
        if k.lower() == target:
            return v.decode("latin1", errors="ignore").strip()
    return ""


def _extract_asgi_client_ip(scope: dict[str, Any], raw_headers: list[tuple[bytes, bytes]]) -> str:
    client = scope.get("client")
    peer_ip = str(client[0]) if (client and isinstance(client, (list, tuple)) and client[0]) else ""
    return resolve_client_ip(
        peer_ip,
        cf_connecting_ip=_extract_asgi_header(raw_headers, b"cf-connecting-ip"),
        x_forwarded_for=_extract_asgi_header(raw_headers, b"x-forwarded-for"),
    )


class RequestObservabilityMiddleware:
    """Pure ASGI middleware providing X-Request-ID correlation & structured HTTP access logs.

    Avoids Starlette's ``BaseHTTPMiddleware`` so Server-Sent Events (``/mcp/sse``) stream without
    buffering. Covers both Django routes (``/``) and Starlette MCP routes (``/mcp``).
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        raw_headers: list[tuple[bytes, bytes]] = list(scope.get("headers") or [])
        rid = sanitize_request_id(_extract_asgi_header(raw_headers, b"x-request-id"))
        method = str(scope.get("method") or "GET").upper()
        path = str(scope.get("path") or "/")
        client_ip = _extract_asgi_client_ip(scope, raw_headers)

        _, token = start_request_context(request_id=rid, method=method, path=path)
        t0 = time.perf_counter()
        status_code = 500
        response_started = False

        async def send_wrapper(message: dict[str, Any]) -> None:
            nonlocal status_code, response_started
            if message.get("type") == "http.response.start":
                response_started = True
                status_code = int(message.get("status", 200))
                resp_headers = list(message.get("headers") or [])
                has_rid = any(k.lower() == b"x-request-id" for k, _ in resp_headers)
                if not has_rid:
                    resp_headers.append((b"x-request-id", rid.encode("ascii")))
                    message = {**message, "headers": resp_headers}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            if not response_started:
                status_code = 500
            raise
        finally:
            duration_ms = (time.perf_counter() - t0) * 1000.0
            emit_http_access_log(
                method=method,
                path=path,
                status=status_code,
                duration_ms=duration_ms,
                client_ip=client_ip,
            )
            reset_log_context(token)


# ---------------------------------------------------------------------------
# DictConfig Builders (Shared by Django settings.py & gunicorn.conf.py)
# ---------------------------------------------------------------------------

def _resolve_console_stream(argv: list[str] | None = None) -> str:
    # Stdio MCP transport owns stdout for JSON-RPC framing — never allow logs on stdout.
    if is_mcp_stdio_mode(argv):
        return "ext://sys.stderr"
    explicit = os.environ.get("DJANGO_LOG_STREAM", "").strip().lower()
    if explicit == "stderr":
        return "ext://sys.stderr"
    if explicit == "stdout":
        return "ext://sys.stdout"
    return "ext://sys.stdout"


def _build_common_components(
    *,
    debug: bool,
    argv: list[str] | None = None,
    allow_loki_in_tests: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[str]]:
    service = resolve_service_name()
    env_name = resolve_env_name(debug)
    component = detect_component(argv)
    command = detect_management_command(argv)
    log_format = resolve_log_format(debug)
    stream = _resolve_console_stream(argv)

    filters: dict[str, Any] = {
        "redact_secrets": {
            "()": "pftracker.logging_config.SecretRedactionFilter",
        },
    }

    formatters: dict[str, Any] = {
        "json": {
            "()": "pftracker.logging_config.JsonLogFormatter",
            "service": service,
            "env": env_name,
            "component": component,
            "command": command,
        },
        "text": {
            "()": "pftracker.logging_config.TextLogFormatter",
            "service": service,
            "env": env_name,
            "component": component,
        },
    }

    handlers: dict[str, Any] = {
        "console": {
            "class": "logging.StreamHandler",
            "stream": stream,
            "formatter": log_format,
            "filters": ["redact_secrets"],
        },
    }
    active_handlers = ["console"]

    is_test_run = (command == "test")
    raw_loki_url = os.environ.get("LOKI_URL", "").strip()
    loki_endpoint = normalize_loki_url(raw_loki_url)
    if raw_loki_url and not loki_endpoint:
        try:
            sys.stderr.write(
                f"[vault-loki] Ignoring invalid LOKI_URL ({redact_log_text(raw_loki_url)}); "
                "must be an http:// or https:// URL.\n"
            )
        except Exception:
            pass
    if loki_endpoint and (allow_loki_in_tests or not is_test_run):
        handlers["loki"] = {
            "()": "pftracker.logging_config.LokiPushHandler",
            "url": loki_endpoint,
            "tenant_id": os.environ.get("LOKI_TENANT_ID", ""),
            "auth_token": os.environ.get("LOKI_AUTH_TOKEN", ""),
            "service": service,
            "env": env_name,
            "component": component,
            "extra_labels": os.environ.get("LOKI_LABELS", ""),
            "timeout": _env_float("LOKI_TIMEOUT", 2.0, 0.2, 15.0),
            "batch_size": _env_int("LOKI_BATCH_SIZE", 50, 1, 500),
            "flush_interval": _env_float("LOKI_FLUSH_INTERVAL", 2.0, 0.1, 30.0),
            "queue_maxsize": _env_int("LOKI_QUEUE_MAXSIZE", 2000, 10, 50_000),
            "level": os.environ.get("LOKI_MIN_LEVEL", "INFO").strip().upper() or "INFO",
            "formatter": "json",
            "filters": ["redact_secrets"],
        }
        active_handlers.append("loki")

    return filters, formatters, handlers, active_handlers


def build_django_logging(
    *,
    debug: bool = False,
    argv: list[str] | None = None,
    allow_loki_in_tests: bool = False,
) -> dict[str, Any]:
    """Build Django's ``LOGGING`` dictConfig with structured JSON/text output, redaction, and Loki."""
    filters, formatters, handlers, active_handlers = _build_common_components(
        debug=debug,
        argv=argv,
        allow_loki_in_tests=allow_loki_in_tests,
    )
    app_level = os.environ.get("DJANGO_LOG_LEVEL", "INFO").strip().upper() or "INFO"
    root_level = os.environ.get("DJANGO_ROOT_LOG_LEVEL", "WARNING").strip().upper() or "WARNING"

    loggers: dict[str, Any] = {
        # Vault application & observability loggers
        "pftracker": {"handlers": active_handlers, "level": app_level, "propagate": False},
        "tracker": {"handlers": active_handlers, "level": app_level, "propagate": False},
        "portfolio": {"handlers": active_handlers, "level": app_level, "propagate": False},
        "expenses": {"handlers": active_handlers, "level": app_level, "propagate": False},
        "jewellery": {"handlers": active_handlers, "level": app_level, "propagate": False},
        "mcp_server": {"handlers": active_handlers, "level": app_level, "propagate": False},
        "vault.access": {"handlers": active_handlers, "level": app_level, "propagate": False},
        # Server lifecycle logs (formatted identically; raw uvicorn.access disabled unless explicit file path)
        "gunicorn.error": {"handlers": active_handlers, "level": app_level, "propagate": False},
        "uvicorn.error": {"handlers": active_handlers, "level": app_level, "propagate": False},
        # Django framework loggers
        "django.request": {"handlers": active_handlers, "level": "ERROR", "propagate": False},
        "django.security": {"handlers": active_handlers, "level": "WARNING", "propagate": False},
        "django.db.backends": {
            "handlers": active_handlers,
            "level": "DEBUG" if _env_bool("DJANGO_SQL_LOG", default=False) else "WARNING",
            "propagate": False,
        },
        # Noisy third-party libraries
        "pypdf._cmap": {"handlers": active_handlers, "level": "ERROR", "propagate": False},
        "httpx": {"handlers": active_handlers, "level": "WARNING", "propagate": False},
        "httpcore": {"handlers": active_handlers, "level": "WARNING", "propagate": False},
        "urllib3": {"handlers": active_handlers, "level": "WARNING", "propagate": False},
        "googleapiclient.discovery_cache": {"handlers": active_handlers, "level": "ERROR", "propagate": False},
        "PIL": {"handlers": active_handlers, "level": "WARNING", "propagate": False},
    }

    _raw_gunicorn_access = os.environ.get("GUNICORN_ACCESS_LOG", "-").strip()
    if _raw_gunicorn_access in ("", "-"):
        loggers["gunicorn.access"] = {"handlers": [], "level": "WARNING", "propagate": False}
        loggers["uvicorn.access"] = {"handlers": [], "level": "WARNING", "propagate": False}

    return {
        "version": 1,
        "disable_existing_loggers": False,
        "filters": filters,
        "formatters": formatters,
        "handlers": handlers,
        "loggers": loggers,
        "root": {
            "handlers": active_handlers,
            "level": root_level,
        },
    }


def build_gunicorn_logconfig(
    debug: bool | None = None,
    access_log_file: str | None = None,
) -> dict[str, Any]:
    """Build Gunicorn ``logconfig_dict`` matching Django's JSON/text format & redaction.

    Keeps Gunicorn arbiter & Uvicorn worker lifecycle logs structured in the same JSON schema.
    When ``access_log_file`` is unset or ``'-'``, disables raw plain-text ``uvicorn.access`` /
    ``gunicorn.access`` (handled by ``RequestObservabilityMiddleware`` -> ``vault.access`` with
    ``request_id`` and ``/healthz`` filtering). When an explicit file path is provided, wires a
    redacted ``WatchedFileHandler`` so legacy file-based access logs keep working.
    """
    if debug is None:
        debug = _env_bool("DJANGO_DEBUG", default=False)
    filters, formatters, handlers, active_handlers = _build_common_components(debug=debug)
    app_level = os.environ.get("GUNICORN_LOG_LEVEL", os.environ.get("DJANGO_LOG_LEVEL", "INFO")).strip().upper() or "INFO"

    access_handlers: list[str] = []
    access_level = "WARNING"
    cleaned_access_file = (access_log_file or "").strip()
    if cleaned_access_file and cleaned_access_file != "-":
        handlers["gunicorn_access_file"] = {
            "class": "logging.handlers.WatchedFileHandler",
            "filename": cleaned_access_file,
            "formatter": resolve_log_format(debug),
            "filters": ["redact_secrets"],
        }
        access_handlers = ["gunicorn_access_file"]
        access_level = "INFO"

    return {
        "version": 1,
        "disable_existing_loggers": False,
        "filters": filters,
        "formatters": formatters,
        "handlers": handlers,
        "loggers": {
            "gunicorn.error": {
                "handlers": active_handlers,
                "level": app_level,
                "propagate": False,
            },
            "gunicorn.access": {
                "handlers": access_handlers,
                "level": access_level,
                "propagate": False,
            },
            "uvicorn.error": {
                "handlers": active_handlers,
                "level": app_level,
                "propagate": False,
            },
            "uvicorn.access": {
                "handlers": access_handlers,
                "level": access_level,
                "propagate": False,
            },
        },
        "root": {
            "handlers": active_handlers,
            "level": os.environ.get("DJANGO_ROOT_LOG_LEVEL", "WARNING").strip().upper() or "WARNING",
        },
    }
