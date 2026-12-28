"""Comprehensive tests for structured JSON logging, secret/PII redaction,
request correlation (ASGI / Django / MCP / ThreadPool), /healthz suppression,
and optional Grafana Loki Push API handler.
"""
from __future__ import annotations

import asyncio
import gzip
import io
import json
import logging
import os
from unittest import mock
from urllib.error import HTTPError, URLError
from urllib.request import FileHandler, FTPHandler, Request

from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings

from pftracker.concurrency import DjangoSafeThreadPoolExecutor
from pftracker.logging_config import (
    _LOKI_OPENER,
    _NoRedirectHandler,
    JsonLogFormatter,
    LokiPushHandler,
    RequestObservabilityMiddleware,
    SecretRedactionFilter,
    TextLogFormatter,
    build_django_logging,
    build_gunicorn_logconfig,
    detect_component,
    get_log_context,
    normalize_loki_url,
    parse_loki_labels,
    redact_log_text,
    reset_log_context,
    resolve_client_ip,
    sanitize_request_id,
    set_log_actor,
    start_request_context,
)


class _FakeHTTPResponse:
    def __init__(self, status: int = 204):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class RedactionAndFormatterTests(SimpleTestCase):
    def test_redact_log_text_scrubs_secrets_and_financial_pii(self):
        gemini_key = "AIza" + "SyA9876543210abcdefghijklmno12345"
        oauth_access = "ya29.a0AfH6SMBx1234567890abcdefghijklmnop"
        oauth_refresh = "1//0gAbCdEfGhIjKlMnOpQrStUvWxYz123456"
        github_pat = "ghp_" + "A" * 36
        jwt_tok = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV"
        fernet_blob = "gAAAAAB" + "x" * 60

        samples = [
            (f"Gemini error key={gemini_key}", gemini_key, "[GEMINI_KEY_REDACTED]"),
            (f"OAuth access {oauth_access}", oauth_access, "[OAUTH_TOKEN_REDACTED]"),
            (f"Refresh token {oauth_refresh}", oauth_refresh, "[OAUTH_REFRESH_REDACTED]"),
            (f"GitHub {github_pat}", github_pat, "[API_KEY_REDACTED]"),
            (f"JWT={jwt_tok}", jwt_tok, "[JWT_REDACTED]"),
            (f"Encrypted {fernet_blob}", fernet_blob, "[FERNET_REDACTED]"),
            ("postgres://vault:SuperSecret99@db.internal:5432/vault", "SuperSecret99", "postgres://vault:[REDACTED]@db.internal:5432/vault"),
            ("redis://:RedisPass123@redis:6379/1", "RedisPass123", "redis://:[REDACTED]@redis:6379/1"),
            ("http://lokiuser:LokiPass99@loki.homelab:3100/loki/api/v1/push", "LokiPass99", "http://lokiuser:[REDACTED]@loki.homelab:3100/loki/api/v1/push"),
            ("https://proxyuser:ProxyPass88@proxy.homelab:8080", "ProxyPass88", "https://proxyuser:[REDACTED]@proxy.homelab:8080"),
            ("Authorization: Bearer abcdef1234567890xyz", "abcdef1234567890xyz", "Authorization: Bearer [REDACTED]"),
            ("Authorization: Basic dXNlcjpwYXNzMTIzNA==", "dXNlcjpwYXNzMTIzNA==", "Authorization: Basic [REDACTED]"),
            ("Authorization: raw_opaque_token_xyz99", "raw_opaque_token_xyz99", "Authorization: [REDACTED]"),
            ("Cookie: sessionid=sess_secret_999; csrftoken=csrf_secret_888", "sess_secret_999", "[REDACTED]"),
            ("GET /home Cookie: sessionid=midline_secret_123; theme=dark", "midline_secret_123", "Cookie: [REDACTED]"),
            ('{"password": "my-secret-password", "api_key": "k_12345", "code_verifier": "pkce_verifier_secret_99"}', "pkce_verifier_secret_99", '"code_verifier": "[REDACTED]"'),
            ("GET /cb?code=4/0AfJohXSecretCode&key=secret123&code_verifier=pkce_q_99&state=ok", "pkce_q_99", "?code=[REDACTED]&key=[REDACTED]&code_verifier=[REDACTED]&state=ok"),
            ("code_verifier=pkce_body_secret_777", "pkce_body_secret_777", "code_verifier=[REDACTED]"),
            ("PAN ABCDE1234F verified", "ABCDE1234F", "[PAN_REDACTED]"),
            ("Aadhaar 1234 5678 9012 found", "1234 5678 9012", "[AADHAAR_REDACTED]"),
            ("A/c no: 12345678901234 debited", "12345678901234", "[ACCOUNT_REDACTED]"),
            ("OTP is 482910 for login", "482910", "[OTP_REDACTED]"),
            ("Card 4111-2222-3333-4444 declined", "4111-2222-3333-4444", "[CARD_REDACTED]"),
            ("Contiguous Visa 4532015112830366 charged", "4532015112830366", "[CARD_REDACTED]"),
        ]
        for raw, secret, expected_marker in samples:
            cleaned = redact_log_text(raw)
            self.assertNotIn(secret, cleaned, f"Secret leaked in: {cleaned}")
            self.assertIn(expected_marker, cleaned, f"Expected marker missing in: {cleaned}")
            # Must be strictly idempotent across multi-handler filter passes
            self.assertEqual(redact_log_text(cleaned), cleaned, f"Not idempotent for: {cleaned}")

    def test_redact_log_text_preserves_timestamps_and_non_secret_ids(self):
        # 13-digit epoch ms, 19-digit Loki ns, non-Luhn 16-digit ID, and regular status_code
        msg = "ts_ms=1735353000123 ts_ns=1735353000123456789 status_code=200 ref=4111222233334444"
        self.assertEqual(redact_log_text(msg), msg)

    def test_secret_redaction_filter_scrubs_args_tracebacks_and_extras(self):
        filt = SecretRedactionFilter()
        secret = "AIza" + "SyZ111122223333444455556666777788889"
        exc_info = None
        try:
            raise RuntimeError(f"Upstream rejected key={secret} PAN ABCDE1234F")
        except RuntimeError:
            import sys
            exc_info = sys.exc_info()

        record = logging.LogRecord(
            name="portfolio.services",
            level=logging.ERROR,
            pathname=__file__,
            lineno=10,
            msg="Failed request with auth=%s",
            args=(f"Bearer {secret}",),
            exc_info=exc_info,
        )
        record.extra_payload = {"cookie": "sessionid=topsecretcookie", "card": "4532015112830366"}

        self.assertTrue(filt.filter(record))
        self.assertIsNone(record.args)
        self.assertNotIn(secret, str(record.msg))
        self.assertNotIn(secret, record.exc_text or "")
        self.assertNotIn("ABCDE1234F", record.exc_text or "")
        self.assertNotIn("topsecretcookie", json.dumps(record.extra_payload))
        self.assertNotIn("4532015112830366", json.dumps(record.extra_payload))

    def test_sensitive_extra_keys_deep_nesting_and_json_default_redaction(self):
        class _LeakyObj:
            def __str__(self):
                return "https://u:LeakyObjPass@example.com PAN ABCDE1234F"

        record = logging.LogRecord(
            name="pftracker.audit",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="Structured extra audit",
            args=(),
            exc_info=None,
        )
        record.password = "PlainVal99"
        record.api_key = "raw_val_99"
        record.code_verifier = "pkce_secret_val"
        record.headers = {
            "Authorization": "raw_auth_val",
            "Cookie": "raw_cookie_val",
            "X-API-Key": "raw_x_key",
            "X-Safe": "keep-me",
        }
        record.deep = {"a": {"b": {"c": {"val": "PAN ABCDE1234F"}}}}
        # Deeper than _MAX_SCRUB_DEPTH (12) must still scrub safely without leaking
        very_deep: dict = {"leaf": "PAN ABCDE1234F"}
        for _ in range(15):
            very_deep = {"nested": very_deep}
        record.very_deep = very_deep
        record.custom_obj = _LeakyObj()

        filt = SecretRedactionFilter()
        self.assertTrue(filt.filter(record))
        raw = JsonLogFormatter().format(record)
        for leaked in (
            "PlainVal99",
            "raw_val_99",
            "pkce_secret_val",
            "raw_auth_val",
            "raw_cookie_val",
            "raw_x_key",
            "ABCDE1234F",
            "LeakyObjPass",
        ):
            self.assertNotIn(leaked, raw, f"Leaked {leaked!r} in {raw}")

        data = json.loads(raw)
        self.assertEqual(data["password"], "[REDACTED]")
        self.assertEqual(data["api_key"], "[REDACTED]")
        self.assertEqual(data["code_verifier"], "[REDACTED]")
        self.assertEqual(data["headers"]["Authorization"], "[REDACTED]")
        self.assertEqual(data["headers"]["Cookie"], "[REDACTED]")
        self.assertEqual(data["headers"]["X-API-Key"], "[REDACTED]")
        self.assertEqual(data["headers"]["X-Safe"], "keep-me")
        self.assertEqual(data["deep"]["a"]["b"]["c"]["val"], "PAN [PAN_REDACTED]")
        self.assertIn("[PAN_REDACTED]", data["custom_obj"])
        self.assertIn("https://u:[REDACTED]@example.com", data["custom_obj"])

    def test_redact_log_text_is_linear_time_no_redos(self):
        import time

        adversarial_inputs = [
            "\n" * 6000,
            "account" + (" " * 6000) + "x",
            "otp" + (" " * 6000) + "x",
            "Cookie:" + (" " * 6000) + "x",
            "Authorization:" + (" " * 6000) + "x",
        ]
        for sample in adversarial_inputs:
            t0 = time.perf_counter()
            redact_log_text(sample)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(elapsed_ms, 100.0, f"Potential ReDoS ({elapsed_ms:.1f}ms) on len={len(sample)}")

    def test_json_and_text_formatters_include_context_and_traceback(self):
        _, token = start_request_context(request_id="req-abc-123", method="POST", path="/portfolio/")
        set_log_actor(user_id=7, group_id=3)
        try:
            try:
                raise ValueError("Bad token=supersecrettoken12345")
            except ValueError:
                import sys
                exc_info = sys.exc_info()

            record = logging.LogRecord(
                name="portfolio.views",
                level=logging.ERROR,
                pathname=__file__,
                lineno=42,
                msg="Sync failed for %s",
                args=("Zerodha",),
                exc_info=exc_info,
            )
            record.duration_ms = 123.45

            json_fmt = JsonLogFormatter(service="vault", env="prod", component="web", command=None)
            raw_json = json_fmt.format(record)
            self.assertNotIn("\n", raw_json)
            data = json.loads(raw_json)
            self.assertTrue(data["timestamp"].endswith("Z"))
            self.assertEqual(data["level"], "ERROR")
            self.assertEqual(data["logger"], "portfolio.views")
            self.assertEqual(data["message"], "Sync failed for Zerodha")
            self.assertEqual(data["service"], "vault")
            self.assertEqual(data["env"], "prod")
            self.assertEqual(data["component"], "web")
            self.assertEqual(data["request_id"], "req-abc-123")
            self.assertEqual(data["method"], "POST")
            self.assertEqual(data["path"], "/portfolio/")
            self.assertEqual(data["user_id"], 7)
            self.assertEqual(data["group_id"], 3)
            self.assertEqual(data["duration_ms"], 123.45)
            self.assertEqual(data["exc_type"], "ValueError")
            self.assertNotIn("supersecrettoken12345", data["traceback"])

            text_fmt = TextLogFormatter(service="vault", env="dev", component="web")
            text_out = text_fmt.format(record)
            self.assertIn("[rid=req-abc-123 u=7 g=3]", text_out)
            self.assertIn("Sync failed for Zerodha", text_out)
            self.assertNotIn("supersecrettoken12345", text_out)
        finally:
            reset_log_context(token)


class LokiUrlLabelsAndHandlerTests(SimpleTestCase):
    def test_normalize_loki_url_validation(self):
        self.assertEqual(
            normalize_loki_url("http://loki.monitoring.svc.cluster.local:3100"),
            "http://loki.monitoring.svc.cluster.local:3100/loki/api/v1/push",
        )
        self.assertEqual(
            normalize_loki_url("https://loki.homelab.local/loki/api/v1/push/"),
            "https://loki.homelab.local/loki/api/v1/push",
        )
        self.assertEqual(
            normalize_loki_url("https://logs.homelab.local/gateway"),
            "https://logs.homelab.local/gateway/loki/api/v1/push",
        )
        # Reject unsafe schemes, empty hosts, and control characters
        for bad in (
            "",
            "   ",
            "file:///etc/passwd",
            "ftp://loki:3100",
            "javascript:alert(1)",
            "http://",
            "http://loki:3100\r\nX-Injected: 1",
            "http://loki:3100/path with space",
        ):
            self.assertIsNone(normalize_loki_url(bad), f"Should reject {bad!r}")

    def test_parse_loki_labels_enforces_low_cardinality(self):
        parsed = parse_loki_labels(
            "cluster=homelab, namespace=vault, request_id=abc, user_id=42, bad-name=1, 123=x, valid_2=ok"
        )
        self.assertEqual(parsed, {"cluster": "homelab", "namespace": "vault", "valid_2": "ok"})

    def test_loki_push_handler_batches_auth_tenant_gzip_and_redacts(self):
        captured: list[tuple[str, dict[str, str], bytes]] = []

        def fake_urlopen(req, timeout=2.0):
            hdrs = {k.lower(): v for k, v in req.header_items()}
            captured.append((req.full_url, hdrs, req.data))
            return _FakeHTTPResponse(204)

        handler = LokiPushHandler(
            url="http://loki.local:3100",
            tenant_id="homelab-tenant",
            auth_token="my-loki-secret",
            service="vault",
            env="prod",
            component="cron",
            extra_labels="cluster=homelab,request_id=ignored",
            batch_size=5,
            flush_interval=10.0,
            compress=True,
        )
        handler.setFormatter(JsonLogFormatter(service="vault", env="prod", component="cron"))
        handler.addFilter(SecretRedactionFilter())

        try:
            with mock.patch("pftracker.logging_config._loki_urlopen", side_effect=fake_urlopen):
                for idx in range(3):
                    rec = logging.LogRecord(
                        name="expenses.sync",
                        level=logging.INFO,
                        pathname=__file__,
                        lineno=1,
                        msg="Synced inbox %d payload=%s",
                        args=(idx, "x" * 500 + " password=supersecret"),
                        exc_info=None,
                    )
                    rec.created = 1735353000.0  # identical timestamps must become monotonic
                    handler.handle(rec)
                handler.flush(timeout=2.0)
        finally:
            handler.close()

        self.assertEqual(len(captured), 1)
        url, hdrs, raw_body = captured[0]
        self.assertEqual(url, "http://loki.local:3100/loki/api/v1/push")
        self.assertEqual(hdrs.get("x-scope-orgid"), "homelab-tenant")
        self.assertEqual(hdrs.get("authorization"), "Bearer my-loki-secret")
        self.assertEqual(hdrs.get("content-encoding"), "gzip")

        payload = json.loads(gzip.decompress(raw_body).decode("utf-8"))
        self.assertEqual(len(payload["streams"]), 1)
        stream = payload["streams"][0]
        self.assertEqual(
            stream["stream"],
            {"cluster": "homelab", "component": "cron", "env": "prod", "level": "info", "service": "vault"},
        )
        values = stream["values"]
        self.assertEqual(len(values), 3)
        # Strictly increasing nanosecond timestamps
        ts_ints = [int(v[0]) for v in values]
        self.assertEqual(ts_ints, sorted(ts_ints))
        self.assertEqual(len(set(ts_ints)), 3)
        # Redacted JSON log line
        first_line = json.loads(values[0][1])
        self.assertNotIn("supersecret", first_line["message"])
        self.assertIn("password=[REDACTED]", first_line["message"])

    def test_loki_push_handler_fail_open_and_backoff_on_outage(self):
        handler = LokiPushHandler(
            url="http://loki.down.local:3100",
            auth_token="Basic dXNlcjpwYXNz",
            batch_size=1,
            flush_interval=0.2,
            compress=False,
        )
        handler.setFormatter(JsonLogFormatter())
        self.assertEqual(handler.auth_header, "Basic dXNlcjpwYXNz")

        stderr_buf = io.StringIO()
        try:
            with (
                mock.patch("pftracker.logging_config._loki_urlopen", side_effect=URLError("connection refused")) as m_open,
                mock.patch("sys.stderr", stderr_buf),
            ):
                rec1 = logging.LogRecord("portfolio", logging.ERROR, __file__, 1, "boom 1", (), None)
                rec2 = logging.LogRecord("portfolio", logging.ERROR, __file__, 2, "boom 2", (), None)
                handler.emit(rec1)
                handler.flush(timeout=2.0)
                # Second emit during active backoff must drop cleanly without hammering urlopen
                handler.emit(rec2)
                handler.flush(timeout=2.0)

                self.assertEqual(m_open.call_count, 1)
                self.assertEqual(handler.failed_batches, 1)
                self.assertGreaterEqual(handler.dropped_count, 1)
        finally:
            handler.close()

    def test_loki_push_handler_queue_overflow_never_blocks(self):
        handler = LokiPushHandler(
            url="http://loki.local:3100",
            queue_maxsize=10,
            batch_size=100,
            flush_interval=30.0,
        )
        handler.setFormatter(JsonLogFormatter())
        # Prevent worker from draining so we deterministically saturate queue
        handler._worker = mock.MagicMock(is_alive=lambda: True)
        try:
            for i in range(25):
                rec = logging.LogRecord("pftracker", logging.INFO, __file__, 1, f"msg {i}", (), None)
                handler.emit(rec)
            self.assertEqual(handler.dropped_count, 15)
        finally:
            handler._worker = None
            handler.close()

    def test_loki_push_handler_fork_safety_and_invalid_url_disabled(self):
        bad_stderr = io.StringIO()
        with mock.patch("sys.stderr", bad_stderr):
            disabled_h = LokiPushHandler(url="file:///etc/passwd")
        self.assertTrue(disabled_h.disabled)
        disabled_h.emit(logging.LogRecord("x", logging.INFO, __file__, 1, "noop", (), None))
        disabled_h.close()

        captured = []

        def fake_urlopen(req, timeout=2.0):
            captured.append(req.full_url)
            return _FakeHTTPResponse(204)

        handler = LokiPushHandler(url="http://loki.local:3100", batch_size=1, flush_interval=5.0)
        handler.setFormatter(JsonLogFormatter())
        try:
            # Simulate freshly forked child process
            handler._pid = os.getpid() - 999
            with mock.patch("pftracker.logging_config._loki_urlopen", side_effect=fake_urlopen):
                handler.emit(logging.LogRecord("pftracker", logging.INFO, __file__, 1, "after fork", (), None))
                handler.flush(timeout=2.0)
            # Concurrent / back-to-back flush calls must all complete cleanly without racing
            handler.emit(logging.LogRecord("pftracker", logging.INFO, __file__, 2, "flush-race", (), None))
            import threading
            threads = [threading.Thread(target=handler.flush, kwargs={"timeout": 2.0}) for _ in range(3)]
            with mock.patch("pftracker.logging_config._loki_urlopen", side_effect=fake_urlopen):
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=3.0)
                    self.assertFalse(t.is_alive())
            self.assertEqual(handler._pid, os.getpid())
            self.assertGreaterEqual(len(captured), 2)
        finally:
            handler.close()


class ConfigBuildersAndCorrelationTests(SimpleTestCase):
    def test_build_django_logging_formats_levels_and_mcp_stdio_stderr(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DJANGO_LOG_FORMAT", None)
            os.environ.pop("DJANGO_LOG_STREAM", None)
            os.environ.pop("LOKI_URL", None)
            os.environ.pop("GUNICORN_ACCESS_LOG", None)

            prod_cfg = build_django_logging(debug=False, argv=["gunicorn", "pftracker.asgi:application"])
            self.assertEqual(prod_cfg["handlers"]["console"]["formatter"], "json")
            self.assertEqual(prod_cfg["handlers"]["console"]["stream"], "ext://sys.stdout")
            self.assertEqual(prod_cfg["loggers"]["portfolio"]["level"], "INFO")
            self.assertEqual(prod_cfg["root"]["level"], "WARNING")
            self.assertEqual(prod_cfg["loggers"]["uvicorn.access"]["handlers"], [])
            self.assertNotIn("loki", prod_cfg["handlers"])

            dev_cfg = build_django_logging(debug=True, argv=["manage.py", "runserver"])
            self.assertEqual(dev_cfg["handlers"]["console"]["formatter"], "text")
            self.assertEqual(dev_cfg["formatters"]["json"]["component"], "web")

            stdio_cfg = build_django_logging(debug=False, argv=["manage.py", "run_mcp_server"])
            self.assertEqual(stdio_cfg["handlers"]["console"]["stream"], "ext://sys.stderr")
            self.assertEqual(stdio_cfg["formatters"]["json"]["component"], "mcp")

            # Even if DJANGO_LOG_STREAM=stdout is set in .env, stdio MCP MUST stay on stderr
            with mock.patch.dict(os.environ, {"DJANGO_LOG_STREAM": "stdout"}, clear=False):
                stdio_override_cfg = build_django_logging(debug=False, argv=["manage.py", "run_mcp_server"])
                self.assertEqual(stdio_override_cfg["handlers"]["console"]["stream"], "ext://sys.stderr")

            sse_cfg = build_django_logging(debug=False, argv=["manage.py", "run_mcp_server", "--sse"])
            self.assertEqual(sse_cfg["handlers"]["console"]["stream"], "ext://sys.stdout")

            cron_cfg = build_django_logging(debug=False, argv=["manage.py", "sync_expenses"])
            self.assertEqual(cron_cfg["formatters"]["json"]["component"], "cron")
            self.assertEqual(cron_cfg["formatters"]["json"]["command"], "sync_expenses")

        self.assertEqual(detect_component(["manage.py", "migrate"]), "migrate")

    def test_build_django_logging_enables_loki_when_configured_and_gunicorn_builder(self):
        with mock.patch.dict(
            os.environ,
            {
                "LOKI_URL": "http://loki.monitoring.svc.cluster.local:3100",
                "LOKI_TENANT_ID": "homelab",
                "DJANGO_LOG_FORMAT": "json",
            },
            clear=False,
        ):
            cfg = build_django_logging(debug=False, argv=["gunicorn"], allow_loki_in_tests=True)
            self.assertIn("loki", cfg["handlers"])
            self.assertIn("loki", cfg["loggers"]["portfolio"]["handlers"])
            self.assertEqual(cfg["handlers"]["loki"]["url"], "http://loki.monitoring.svc.cluster.local:3100/loki/api/v1/push")

            # Test runs skip Loki handler by default to prevent test noise hitting production Loki
            test_cfg = build_django_logging(debug=False, argv=["manage.py", "test"], allow_loki_in_tests=False)
            self.assertNotIn("loki", test_cfg["handlers"])

            gcfg = build_gunicorn_logconfig(debug=False)
            self.assertEqual(gcfg["loggers"]["uvicorn.access"]["handlers"], [])
            self.assertIn("console", gcfg["loggers"]["gunicorn.error"]["handlers"])
            self.assertIn("console", gcfg["loggers"]["uvicorn.error"]["handlers"])

            # Explicit file GUNICORN_ACCESS_LOG preserves file access logging & isn't clobbered by Django LOGGING
            gcfg_file = build_gunicorn_logconfig(debug=False, access_log_file="/tmp/vault-access.log")
            self.assertIn("gunicorn_access_file", gcfg_file["handlers"])
            self.assertEqual(gcfg_file["loggers"]["gunicorn.access"]["handlers"], ["gunicorn_access_file"])
            self.assertEqual(gcfg_file["loggers"]["uvicorn.access"]["handlers"], ["gunicorn_access_file"])
            with mock.patch.dict(os.environ, {"GUNICORN_ACCESS_LOG": "/tmp/vault-access.log"}, clear=False):
                dj_file_cfg = build_django_logging(debug=False, argv=["gunicorn"])
                self.assertNotIn("gunicorn.access", dj_file_cfg["loggers"])
                self.assertNotIn("uvicorn.access", dj_file_cfg["loggers"])

    def test_sanitize_request_id_prevents_header_injection(self):
        self.assertEqual(sanitize_request_id("trace-123_abc.9"), "trace-123_abc.9")
        minted = sanitize_request_id("bad\r\nX-Evil: 1")
        self.assertEqual(len(minted), 16)
        self.assertNotIn("\r", minted)
        self.assertNotIn("\n", minted)

    def test_asgi_middleware_correlates_request_suppresses_healthz_200_and_streams_sse(self):
        async def run_req(path: str, status: int = 200, headers=None, content_type: bytes = b"application/json"):
            chunks = []

            async def inner_app(scope, receive, send):
                # Verify context is bound inside downstream app
                self.assertTrue(get_log_context().get("request_id"))
                set_log_actor(user_id=11, group_id=2)
                await send({
                    "type": "http.response.start",
                    "status": status,
                    "headers": [(b"content-type", content_type)],
                })
                await send({"type": "http.response.body", "body": b"part1", "more_body": True})
                await send({"type": "http.response.body", "body": b"part2", "more_body": False})

            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(msg):
                chunks.append(msg)

            scope = {
                "type": "http",
                "method": "GET",
                "path": path,
                "query_string": b"code=supersecret_oauth_code",
                "headers": headers or [],
                "client": ("10.42.0.1", 50000),
            }
            await RequestObservabilityMiddleware(inner_app)(scope, receive, send)
            return chunks

        # 1. /healthz 200 is silenced by default
        with mock.patch("pftracker.logging_config.access_logger.log") as m_log:
            msgs = asyncio.run(run_req("/healthz", status=200))
            self.assertEqual(m_log.call_count, 0)
            resp_headers = dict(msgs[0]["headers"])
            self.assertIn(b"x-request-id", resp_headers)

        # 2. /healthz 503 IS logged at ERROR
        with mock.patch("pftracker.logging_config.access_logger.log") as m_log:
            asyncio.run(run_req("/healthz", status=503))
            self.assertEqual(m_log.call_count, 1)
            self.assertEqual(m_log.call_args[0][0], logging.ERROR)

        # 3. SSE /mcp/sse streams without buffering and logs request_id, user_id, group_id (no query secret)
        with mock.patch("pftracker.logging_config.access_logger.log") as m_log:
            msgs = asyncio.run(
                run_req(
                    "/mcp/sse",
                    status=200,
                    headers=[(b"x-request-id", b"sse-req-99")],
                    content_type=b"text/event-stream",
                )
            )
            self.assertEqual(len(msgs), 3)
            self.assertEqual(msgs[1]["body"], b"part1")
            self.assertEqual(msgs[2]["body"], b"part2")
            self.assertEqual(dict(msgs[0]["headers"])[b"x-request-id"], b"sse-req-99")
            self.assertEqual(m_log.call_count, 1)
            extra = m_log.call_args[1]["extra"]
            self.assertEqual(extra["path"], "/mcp/sse")
            self.assertNotIn("supersecret_oauth_code", str(m_log.call_args))

        # Context must be cleanly reset after request ends
        self.assertEqual(get_log_context(), {})

    def test_thread_pool_propagates_request_context(self):
        _, token = start_request_context(request_id="dag-trace-42", method="POST", path="/portfolio/insights/")
        set_log_actor(user_id=5, group_id=1)
        try:
            def _read_ctx():
                ctx = get_log_context()
                return ctx.get("request_id"), ctx.get("user_id"), ctx.get("group_id")

            with DjangoSafeThreadPoolExecutor(max_workers=2) as pool:
                res = pool.submit(_read_ctx).result(timeout=5)
            self.assertEqual(res, ("dag-trace-42", 5, 1))
        finally:
            reset_log_context(token)


class DjangoAndMCPMiddlewareLoggingTests(TestCase):
    def test_django_request_middleware_echoes_request_id_and_suppresses_healthz(self):
        from tracker.models import AccountGroup, User

        group = AccountGroup.objects.create(name="LogGroup")
        user = User.objects.create_user(username="log_user", password="pw", user_type="PRIMARY", group=group)
        self.client.force_login(user)

        with mock.patch("pftracker.logging_config.access_logger.log") as m_log:
            resp = self.client.get("/healthz", HTTP_X_REQUEST_ID="probe-123")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp["X-Request-ID"], "probe-123")
            self.assertEqual(m_log.call_count, 0)

        with mock.patch("pftracker.logging_config.access_logger.log") as m_log:
            resp = self.client.get("/", HTTP_X_REQUEST_ID="dash-456")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp["X-Request-ID"], "dash-456")
            self.assertEqual(m_log.call_count, 1)
            extra = m_log.call_args[1]["extra"]
            self.assertEqual(extra["method"], "GET")
            self.assertEqual(extra["path"], "/")
            self.assertEqual(extra["status"], 200)
            self.assertGreaterEqual(extra["duration_ms"], 0.0)

    def test_mcp_oauth_sets_actor_visible_to_outer_asgi_middleware(self):
        import datetime
        from django.utils import timezone
        from oauth2_provider.models import AccessToken, Application
        from mcp_server.middleware import OAuthBearerMiddleware, current_mcp_user
        from tracker.models import AccountGroup, User

        group = AccountGroup.objects.create(name="MCPLogGroup")
        user = User.objects.create_user(username="mcp_owner", password="pw", user_type="PRIMARY", group=group)
        app_model = Application.objects.create(
            name="mcp-log-test",
            client_type="public",
            authorization_grant_type="authorization-code",
            redirect_uris="https://example.com/cb",
        )
        tok = AccessToken.objects.create(
            user=user,
            application=app_model,
            token="mcp-log-token-12345",
            scope="read",
            expires=timezone.now() + datetime.timedelta(hours=1),
        )

        observed_ctx = {}

        async def stub_mcp(scope, receive, send):
            observed_ctx.update(get_log_context())
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        wrapped = RequestObservabilityMiddleware(OAuthBearerMiddleware(stub_mcp))
        sent = []

        async def send(msg):
            sent.append(msg)

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/mcp/sse",
            "query_string": b"",
            "headers": [
                (b"authorization", f"Bearer {tok.token}".encode()),
                (b"x-request-id", b"mcp-trace-77"),
            ],
            "scheme": "https",
        }
        try:
            from asgiref.sync import async_to_sync
            async_to_sync(wrapped)(scope, receive, send)
        finally:
            current_mcp_user.set(None)

        self.assertEqual(sent[0]["status"], 200)
        self.assertEqual(observed_ctx.get("request_id"), "mcp-trace-77")
        self.assertEqual(observed_ctx.get("user_id"), user.pk)
        self.assertEqual(observed_ctx.get("group_id"), group.pk)


class SecurityHardeningLoggingTests(SimpleTestCase):
    def test_normalize_loki_url_rejects_embedded_credentials(self):
        for bad in (
            "http://user:pass@loki.internal:3100",
            "https://user@loki.internal/loki/api/v1/push",
            "https://:secret@loki.internal:3100",
        ):
            self.assertIsNone(normalize_loki_url(bad), f"Should reject credentials in {bad!r}")

    def test_loki_opener_blocks_redirects_and_disallowed_schemes(self):
        handlers = list(_LOKI_OPENER.handlers)
        self.assertTrue(any(isinstance(h, _NoRedirectHandler) for h in handlers))
        self.assertFalse(any(isinstance(h, (FTPHandler, FileHandler)) for h in handlers))

        # Direct 3xx handling MUST raise HTTPError without following redirects or forwarding headers
        no_redir = _NoRedirectHandler()
        req = Request(
            "https://loki.internal/loki/api/v1/push",
            data=b"{}",
            headers={"Authorization": "Bearer topsecret", "X-Scope-OrgID": "tenant-1"},
            method="POST",
        )
        for code in (301, 302, 303, 307, 308):
            with self.assertRaises(HTTPError) as ctx:
                no_redir.http_error_302(req, io.BytesIO(b""), code, "Found", {"Location": "https://evil.example/steal"})
            self.assertEqual(ctx.exception.code, code)
            with self.assertRaises(HTTPError):
                no_redir.redirect_request(req, io.BytesIO(b""), code, "Found", {}, "https://evil.example/steal")

        # Non-HTTP schemes must fail closed
        for bad_scheme in ("ftp://loki.internal/x", "file:///etc/hosts"):
            with self.assertRaises(URLError):
                _LOKI_OPENER.open(Request(bad_scheme), timeout=0.5)

    def test_loki_send_batch_redacts_secrets_in_stderr_errors(self):
        secret_key = "AIza" + "SyA9876543210abcdefghijklmno12345"
        handler = LokiPushHandler(
            url="http://loki.down.local:3100",
            batch_size=1,
            flush_interval=0.2,
            compress=False,
        )
        handler.setFormatter(JsonLogFormatter())
        stderr_buf = io.StringIO()
        try:
            with (
                mock.patch(
                    "pftracker.logging_config._loki_urlopen",
                    side_effect=URLError(f"upstream rejected key={secret_key} password: MyRawPassword99"),
                ),
                mock.patch("sys.stderr", stderr_buf),
            ):
                handler.emit(logging.LogRecord("pftracker", logging.ERROR, __file__, 1, "test", (), None))
                handler.flush(timeout=2.0)
            out = stderr_buf.getvalue()
            self.assertNotIn(secret_key, out)
            self.assertNotIn("MyRawPassword99", out)
            self.assertIn("[GEMINI_KEY_REDACTED]", out)
            self.assertIn("password: [REDACTED]", out)
        finally:
            handler.close()

    def test_vault_specific_secret_keys_and_colon_unquoted_kv_redacted(self):
        # Unquoted colon KV pairs + Vault-specific secret keys
        raw_pairs = [
            ("password: UnquotedColonPass99", "UnquotedColonPass99", "password: [REDACTED]"),
            ("statement_password: HDFC0101PDF", "HDFC0101PDF", "statement_password: [REDACTED]"),
            ("portfolio_password=VaultMasterPwd!", "VaultMasterPwd!", "portfolio_password=[REDACTED]"),
            ("x-scope-orgid: homelab-secret-tenant", "homelab-secret-tenant", "x-scope-orgid: [REDACTED]"),
            ('{"google_credentials_json": "raw_sa_blob_xyz"}', "raw_sa_blob_xyz", '"google_credentials_json": "[REDACTED]"'),
        ]
        for raw, secret, expected in raw_pairs:
            cleaned = redact_log_text(raw)
            self.assertNotIn(secret, cleaned)
            self.assertIn(expected, cleaned)
            self.assertEqual(redact_log_text(cleaned), cleaned)

        # Structured extra keys + *_api_key / *_password suffixes
        record = logging.LogRecord("pftracker.sec", logging.INFO, __file__, 1, "extra test", (), None)
        record.statement_password = "StmtPass123"
        record.portfolio_password = "PortPass456"
        record.refresh_token_enc = "EncToken789"
        record.google_credentials_json = '{"private_key": "abc"}'
        record.custom_service_api_key = "CustomKey999"
        record.x_scope_orgid = "TenantSecret"
        record.safe_metric = 42

        filt = SecretRedactionFilter()
        self.assertTrue(filt.filter(record))
        formatted = JsonLogFormatter().format(record)
        for secret in ("StmtPass123", "PortPass456", "EncToken789", "CustomKey999", "TenantSecret"):
            self.assertNotIn(secret, formatted)
        data = json.loads(formatted)
        for key in (
            "statement_password",
            "portfolio_password",
            "refresh_token_enc",
            "google_credentials_json",
            "custom_service_api_key",
            "x_scope_orgid",
        ):
            self.assertEqual(data[key], "[REDACTED]")
        self.assertEqual(data["safe_metric"], 42)

    def test_forwarded_ip_headers_require_trusted_proxy(self):
        from pftracker.middleware import _extract_django_client_ip

        # Direct untrusted public peer attempting to spoof CF-Connecting-IP and X-Forwarded-For
        self.assertEqual(
            resolve_client_ip(
                "198.51.100.7",
                cf_connecting_ip="127.0.0.1",
                x_forwarded_for="10.0.0.1",
                trust_cf_header=False,
            ),
            "198.51.100.7",
        )
        # Trusted private/loopback proxy honours CF-Connecting-IP and X-Forwarded-For
        self.assertEqual(
            resolve_client_ip(
                "10.42.0.1",
                cf_connecting_ip="203.0.113.9",
                x_forwarded_for="198.51.100.1",
                trust_cf_header=False,
            ),
            "203.0.113.9",
        )
        self.assertEqual(
            resolve_client_ip("127.0.0.1", x_forwarded_for="203.0.113.5, 10.0.0.1", trust_cf_header=False),
            "203.0.113.5",
        )
        # Explicit TRUST_CF_CONNECTING_IP=True honours CF-Connecting-IP even from non-RFC1918 peer
        self.assertEqual(
            resolve_client_ip("198.51.100.7", cf_connecting_ip="203.0.113.42", trust_cf_header=True),
            "203.0.113.42",
        )

        # Django middleware helper enforces the same boundary
        rf = RequestFactory()
        untrusted_req = rf.get(
            "/",
            REMOTE_ADDR="198.51.100.7",
            HTTP_CF_CONNECTING_IP="127.0.0.1",
            HTTP_X_FORWARDED_FOR="10.0.0.5",
        )
        self.assertEqual(_extract_django_client_ip(untrusted_req), "198.51.100.7")

        trusted_req = rf.get(
            "/",
            REMOTE_ADDR="127.0.0.1",
            HTTP_CF_CONNECTING_IP="203.0.113.11",
        )
        self.assertEqual(_extract_django_client_ip(trusted_req), "203.0.113.11")

        with override_settings(TRUST_CF_CONNECTING_IP=True):
            self.assertEqual(_extract_django_client_ip(untrusted_req), "127.0.0.1")

    def test_multiworker_locmem_cache_check_warns_only_in_prod(self):
        from pftracker.settings import _check_multiworker_locmem_cache

        locmem = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
        filecache = {"default": {"BACKEND": "django.core.cache.backends.filebased.FileBasedCache"}}

        with override_settings(DEBUG=True, CACHES=locmem), mock.patch.dict(os.environ, {"GUNICORN_WORKERS": "3"}):
            self.assertEqual(_check_multiworker_locmem_cache(None), [])

        with override_settings(DEBUG=False, CACHES=locmem), mock.patch.dict(os.environ, {"GUNICORN_WORKERS": "3"}):
            warns = _check_multiworker_locmem_cache(None)
            self.assertEqual(len(warns), 1)
            self.assertEqual(warns[0].id, "pftracker.W001")

        with override_settings(DEBUG=False, CACHES=locmem), mock.patch.dict(os.environ, {"GUNICORN_WORKERS": "1"}):
            self.assertEqual(_check_multiworker_locmem_cache(None), [])

        with override_settings(DEBUG=False, CACHES=filecache), mock.patch.dict(os.environ, {"GUNICORN_WORKERS": "3"}):
            self.assertEqual(_check_multiworker_locmem_cache(None), [])
