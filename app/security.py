"""API key auth, request ID/metrics middleware, Redis-backed rate limiting, and security headers."""
import hmac
import logging
import time
import uuid
from collections import defaultdict, deque

from fastapi import Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.config import get_settings
from app.observability import record_request, request_id_ctx

log = logging.getLogger(__name__)


def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    expected = get_settings().api_key
    if not expected:
        return  # auth disabled (local development)
    if not x_api_key or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or missing X-API-Key")


class RequestIdMiddleware(BaseHTTPMiddleware):
    """Binds a correlation ID to each request and records lightweight Prometheus HTTP metrics."""

    async def dispatch(self, request: Request, call_next):
        req_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:16]
        token = request_id_ctx.set(req_id)
        t0 = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            response.headers.setdefault("X-Request-ID", req_id)
            return response
        finally:
            record_request(request.method, request.url.path, status_code, time.perf_counter() - t0)
            request_id_ctx.reset(token)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Sliding-window limit per client IP for /api routes.

    Uses Redis ZSETs when Celery/Redis mode is active so limits are shared across API replicas,
    and falls back to an in-memory sliding window in local/eager mode or if Redis is unreachable.
    """

    def __init__(self, app):
        super().__init__(app)
        self.hits: dict[str, deque] = defaultdict(deque)
        self._redis = None
        self._redis_url: str | None = None
        self._redis_failed_at: float = 0.0

    def _get_redis(self, redis_url: str):
        now = time.monotonic()
        if self._redis is not None and self._redis_url == redis_url:
            return self._redis
        if self._redis_failed_at and now - self._redis_failed_at < 30:
            return None
        try:
            import redis

            client = redis.Redis.from_url(redis_url, socket_connect_timeout=0.5, socket_timeout=0.5)
            self._redis = client
            self._redis_url = redis_url
            return client
        except Exception as exc:
            self._redis_failed_at = now
            log.warning("Redis rate limiter unavailable, using in-memory fallback: %s", exc)
            return None

    def _check_redis(self, client, key: str, limit: int) -> bool:
        now = time.time()
        window_start = now - 60.0
        redis_key = f"ratelimit:{key}"
        member = f"{now}:{uuid.uuid4().hex[:8]}"
        pipe = client.pipeline(transaction=True)
        pipe.zremrangebyscore(redis_key, 0, window_start)
        pipe.zcard(redis_key)
        pipe.zadd(redis_key, {member: now})
        pipe.expire(redis_key, 61)
        _, current_count, _, _ = pipe.execute()
        if current_count >= limit:
            client.zrem(redis_key, member)
            return False
        return True

    def _check_memory(self, key: str, limit: int) -> bool:
        now = time.monotonic()
        q = self.hits[key]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True

    async def dispatch(self, request: Request, call_next):
        settings = get_settings()
        limit = settings.rate_limit_per_minute
        if limit and request.url.path.startswith("/api"):
            key = request.client.host if request.client else "unknown"
            allowed: bool | None = None
            if not settings.celery_eager:
                client = self._get_redis(settings.redis_url)
                if client is not None:
                    try:
                        allowed = self._check_redis(client, key, limit)
                    except Exception as exc:
                        self._redis = None
                        self._redis_failed_at = time.monotonic()
                        log.warning("Redis rate limit check failed, falling back to memory: %s", exc)
            if allowed is None:
                allowed = self._check_memory(key, limit)
            if not allowed:
                return JSONResponse(
                    {"detail": "Rate limit exceeded"},
                    status_code=429,
                    headers={"Retry-After": "60"},
                )
        return await call_next(request)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if not request.url.path.endswith("/file"):  # the UI embeds original files in a viewer
            response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        return response
