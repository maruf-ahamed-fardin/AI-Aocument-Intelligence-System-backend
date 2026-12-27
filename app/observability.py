"""Structured logging, request correlation IDs, optional Sentry, and Prometheus text metrics."""
import json
import logging
import re
import threading
from collections import defaultdict
from contextvars import ContextVar
from datetime import datetime, timezone

request_id_ctx: ContextVar[str] = ContextVar("request_id", default="-")

_UUID_RE = re.compile(r"/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_metrics_lock = threading.Lock()
_req_counts: dict[tuple[str, str, int], int] = defaultdict(int)
_req_duration_sum: dict[tuple[str, str], float] = defaultdict(float)
_req_duration_count: dict[tuple[str, str], int] = defaultdict(int)


class RequestIdFilter(logging.Filter):
    """Attach the current request_id ContextVar to every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_ctx.get()
        return True


class JsonFormatter(logging.Formatter):
    """Compact structured JSON log formatter suitable for production log aggregators."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", request_id_ctx.get()),
        }
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(log_format: str = "text") -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    handler = logging.StreamHandler()
    handler.addFilter(RequestIdFilter())
    if log_format.lower() == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s [%(request_id)s] %(name)s: %(message)s")
        )
    root.handlers = [handler]


def init_sentry(dsn: str | None) -> None:
    if not dsn:
        return
    try:
        import sentry_sdk  # type: ignore[import-not-found]
    except ImportError:
        logging.getLogger(__name__).warning("SENTRY_DSN is set, but sentry-sdk is not installed.")
        return
    sentry_sdk.init(dsn=dsn, traces_sample_rate=0.1, send_default_pii=False)


def _normalize_path(path: str) -> str:
    return _UUID_RE.sub("/{id}", path)


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def record_request(method: str, path: str, status_code: int, duration_s: float) -> None:
    norm_path = _normalize_path(path)
    with _metrics_lock:
        _req_counts[(method, norm_path, status_code)] += 1
        _req_duration_sum[(method, norm_path)] += duration_s
        _req_duration_count[(method, norm_path)] += 1


def render_metrics(db_status_counts: dict[str, int] | None = None) -> str:
    lines: list[str] = [
        "# HELP http_requests_total Total number of HTTP requests.",
        "# TYPE http_requests_total counter",
    ]
    with _metrics_lock:
        counts = dict(_req_counts)
        dur_sum = dict(_req_duration_sum)
        dur_count = dict(_req_duration_count)

    for (method, path, status_code), count in sorted(counts.items()):
        lines.append(
            f'http_requests_total{{method="{_escape_label(method)}",path="{_escape_label(path)}",'
            f'status="{status_code}"}} {count}'
        )

    lines.extend([
        "# HELP http_request_duration_seconds_sum Total HTTP request duration in seconds.",
        "# TYPE http_request_duration_seconds_sum counter",
    ])
    for (method, path), total in sorted(dur_sum.items()):
        lines.append(
            f'http_request_duration_seconds_sum{{method="{_escape_label(method)}",'
            f'path="{_escape_label(path)}"}} {total:.6f}'
        )

    lines.extend([
        "# HELP http_request_duration_seconds_count Number of timed HTTP requests.",
        "# TYPE http_request_duration_seconds_count counter",
    ])
    for (method, path), count in sorted(dur_count.items()):
        lines.append(
            f'http_request_duration_seconds_count{{method="{_escape_label(method)}",'
            f'path="{_escape_label(path)}"}} {count}'
        )

    if db_status_counts is not None:
        lines.extend([
            "# HELP documents_by_status Number of documents grouped by status.",
            "# TYPE documents_by_status gauge",
        ])
        for st, count in sorted(db_status_counts.items()):
            lines.append(f'documents_by_status{{status="{_escape_label(st)}"}} {count}')

    return "\n".join(lines) + "\n"
