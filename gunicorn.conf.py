import os

from pftracker.dotenv import load_dotenv
from pftracker.logging_config import build_gunicorn_logconfig, flush_loki_handlers

load_dotenv()

bind = os.environ.get('GUNICORN_BIND', '127.0.0.1:8000')
# Single worker on ~1GB shared VMs — each worker is ~100MB+ RSS; concurrency comes from nginx/async.
workers = int(os.environ.get('GUNICORN_WORKERS', '3'))
timeout = int(os.environ.get('GUNICORN_TIMEOUT', '120'))
keepalive = int(os.environ.get('GUNICORN_KEEPALIVE', '5'))

max_requests = int(os.environ.get('GUNICORN_MAX_REQUESTS', '1000'))
max_requests_jitter = int(os.environ.get('GUNICORN_MAX_REQUESTS_JITTER', '50'))

# Structured HTTP access logs are emitted to stdout by RequestObservabilityMiddleware
# (`vault.access`, with request_id & /healthz suppression). Keep accesslog=None for '-' / unset
# so uvicorn.access does not duplicate plain-text lines; preserve explicit file paths if configured.
_raw_access_log = os.environ.get('GUNICORN_ACCESS_LOG', '-').strip()
accesslog = None if _raw_access_log in ('', '-') else _raw_access_log
errorlog = os.environ.get('GUNICORN_ERROR_LOG', '-')
loglevel = os.environ.get('GUNICORN_LOG_LEVEL', 'info')

logconfig_dict = build_gunicorn_logconfig(access_log_file=accesslog)

worker_class = 'uvicorn.workers.UvicornWorker'


def worker_exit(server, worker):
    """Drain queued Loki log batches cleanly before a worker exits or recycles."""
    flush_loki_handlers(timeout=2.0)
