"""Tests for production hardening features: request ID, rate limit, metrics, storage, JSON logs."""
import json
import logging

from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app
from app.observability import JsonFormatter, request_id_ctx
from app.storage import LocalStorage


def test_request_id_generated_and_propagated():
    with TestClient(app) as client:
        r1 = client.get("/health")
        assert r1.status_code == 200
        assert r1.headers.get("X-Request-ID")

        r2 = client.get("/health", headers={"X-Request-ID": "trace-abc-123"})
        assert r2.status_code == 200
        assert r2.headers.get("X-Request-ID") == "trace-abc-123"


def test_rate_limit_returns_429_with_retry_after(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "rate_limit_per_minute", 2)
    monkeypatch.setattr(s, "celery_eager", True)
    # Create a fresh app instance middleware check by calling TestClient on /api/stats.
    from fastapi import FastAPI
    from app.security import RateLimitMiddleware

    mini = FastAPI()
    mini.add_middleware(RateLimitMiddleware)

    @mini.get("/api/ping")
    def ping():
        return {"ok": True}

    with TestClient(mini) as client:
        assert client.get("/api/ping").status_code == 200
        assert client.get("/api/ping").status_code == 200
        r3 = client.get("/api/ping")
        assert r3.status_code == 429
        assert r3.headers.get("Retry-After") == "60"


def test_metrics_endpoint_exposes_prometheus_format():
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        r = client.get("/metrics")
        assert r.status_code == 200
        assert "text/plain" in r.headers["content-type"]
        assert "http_requests_total" in r.text
        assert "http_request_duration_seconds_sum" in r.text
        assert "documents_by_status" in r.text


def test_local_storage_roundtrip(tmp_path):
    store = LocalStorage(tmp_path / "objs")
    ref = store.save("sample.txt", b"hello world")
    assert store.exists(ref) is True
    assert store.read_bytes(ref) == b"hello world"
    with store.local_path(ref) as p:
        assert p.exists()
        assert p.read_bytes() == b"hello world"
    assert store.exists(str(tmp_path / "objs" / "missing.txt")) is False


def test_json_formatter_outputs_valid_json_with_request_id():
    formatter = JsonFormatter()
    token = request_id_ctx.set("req-999")
    try:
        record = logging.LogRecord(
            name="app.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="hello %s",
            args=("world",),
            exc_info=None,
        )
        parsed = json.loads(formatter.format(record))
        assert parsed["level"] == "INFO"
        assert parsed["logger"] == "app.test"
        assert parsed["message"] == "hello world"
        assert parsed["request_id"] == "req-999"
        assert "timestamp" in parsed
    finally:
        request_id_ctx.reset(token)
