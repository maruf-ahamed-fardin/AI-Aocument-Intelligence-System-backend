"""Outbound HMAC-SHA256 signed webhook delivery service."""
import hashlib
import hmac
import json
import logging
import secrets
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import urlparse

from sqlalchemy import select

from app.models import WebhookDelivery, WebhookEndpoint

log = logging.getLogger(__name__)

WEBHOOK_EVENTS = ("invoice.processed", "invoice.approved", "invoice.paid")
_METADATA_HOSTS = {"169.254.169.254", "metadata.google.internal", "100.100.100.200"}


def validate_webhook_url(url: str) -> str:
    """Validate scheme and host, blocking cloud metadata SSRF targets."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Webhook URL must start with http:// or https://")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("Webhook URL must include a valid hostname")
    if host in _METADATA_HOSTS:
        raise ValueError("Webhook URL hostname is not allowed")
    return cleaned


def generate_webhook_secret() -> str:
    return f"whsec_{secrets.token_hex(24)}"


def mask_secret(secret: str) -> str:
    if len(secret) <= 12:
        return "****"
    return f"{secret[:6]}...{secret[-4:]}"


def sign_payload(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _default_http_post(url: str, content: bytes, headers: dict[str, str], timeout: float = 5.0):
    req = urllib.request.Request(url, data=content, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return SimpleNamespace(status_code=resp.status)
    except urllib.error.HTTPError as err:
        return SimpleNamespace(status_code=err.code)


def _deliver_one(
    db,
    endpoint: WebhookEndpoint,
    event: str,
    envelope: dict,
    http_post=None,
) -> WebhookDelivery:
    body = json.dumps(envelope, separators=(",", ":"), default=str).encode("utf-8")
    ts = str(int(time.time()))
    sig = sign_payload(endpoint.secret, body)
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "DocDesk-Webhooks/1.0",
        "X-DocDesk-Event": event,
        "X-DocDesk-Timestamp": ts,
        "X-DocDesk-Signature": sig,
    }
    sender = http_post if http_post is not None else _default_http_post
    t0 = time.perf_counter()
    status_code: int | None = None
    ok = False
    error: str | None = None
    try:
        resp = sender(endpoint.url, content=body, headers=headers, timeout=5.0)
        status_code = int(resp.status_code)
        ok = 200 <= status_code < 300
        if not ok:
            error = f"HTTP {status_code}"
    except Exception as exc:
        error = str(exc)[:300]
        log.warning("Webhook delivery failed for %s (%s): %s", endpoint.id, event, error)
    duration_ms = int((time.perf_counter() - t0) * 1000)
    delivery = WebhookDelivery(
        endpoint_id=endpoint.id,
        event=event,
        payload=envelope,
        status_code=status_code,
        ok=ok,
        error=error,
        duration_ms=duration_ms,
    )
    db.add(delivery)
    db.flush()
    return delivery


def dispatch_webhook_event(db, event: str, data: dict, http_post=None) -> list[WebhookDelivery]:
    """Send event payload to all enabled endpoints subscribed to ``event`` (or ``*``)."""
    endpoints = db.scalars(
        select(WebhookEndpoint).where(WebhookEndpoint.enabled.is_(True))
    ).all()
    matching = [
        ep for ep in endpoints
        if isinstance(ep.events, list) and (event in ep.events or "*" in ep.events)
    ]
    if not matching:
        return []
    envelope = {
        "event": event,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "data": data,
    }
    results: list[WebhookDelivery] = []
    for ep in matching:
        results.append(_deliver_one(db, ep, event, envelope, http_post=http_post))
    return results


def send_test_webhook(db, endpoint: WebhookEndpoint, http_post=None) -> WebhookDelivery:
    envelope = {
        "event": "webhook.test",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "data": {
            "message": "DocDesk webhook test ping",
            "endpoint_id": endpoint.id,
            "endpoint_name": endpoint.name,
        },
    }
    return _deliver_one(db, endpoint, "webhook.test", envelope, http_post=http_post)
