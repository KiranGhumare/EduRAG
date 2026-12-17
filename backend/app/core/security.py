"""Small guards for a public demo deployment: an optional admin key for destructive
endpoints, and a per-client sliding-window rate limiter for the endpoints that spend
OpenAI credits (chat, uploads)."""
import secrets
import threading
import time
from collections import defaultdict, deque

from fastapi import Header, HTTPException, Request

from app.core.config import settings


def require_admin(x_admin_key: str | None = Header(default=None)) -> None:
    """DELETE endpoints are open when no ADMIN_API_KEY is configured (local dev)."""
    if not settings.admin_api_key:
        return
    if not x_admin_key or not secrets.compare_digest(x_admin_key, settings.admin_api_key):
        raise HTTPException(status_code=403, detail="Admin key required")


def client_ip(request: Request) -> str:
    # Railway and Vercel sit behind a proxy, so request.client is the proxy; the original
    # client is the first address in X-Forwarded-For.
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


class RateLimiter:
    """In-memory sliding window per client IP. Good enough for a single-instance demo;
    use Redis or the platform's rate limiting if the API is scaled horizontally."""

    def __init__(self, limit_per_minute: int):
        self.limit = limit_per_minute
        self.hits: dict[str, deque[float]] = defaultdict(deque)
        self.lock = threading.Lock()

    def __call__(self, request: Request) -> None:
        if self.limit <= 0:
            return
        client = client_ip(request)
        now = time.monotonic()
        with self.lock:
            window = self.hits[client]
            while window and now - window[0] > 60:
                window.popleft()
            if len(window) >= self.limit:
                raise HTTPException(status_code=429,
                                    detail="Too many requests, please wait a minute")
            window.append(now)


chat_limiter = RateLimiter(settings.chat_rate_limit_per_minute)
upload_limiter = RateLimiter(settings.upload_rate_limit_per_minute)
