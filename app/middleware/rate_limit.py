import time
from fastapi import Request, status
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from app.config import settings
from app.redis_client import get_redis


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Redis-backed fixed-window rate limiter (Bonus feature)."""

    async def dispatch(self, request: Request, call_next):
        if (
            not settings.RATE_LIMIT_ENABLED
            or request.url.path in ("/docs", "/openapi.json", "/health")
            or request.url.path.startswith("/api/eval/")
            or request.url.path.startswith("/api/payments/")
        ):
            return await call_next(request)

        # Key by bearer token hash when authenticated so 100+ simulated actors from one IP don't share a bucket
        auth_header = request.headers.get("authorization", "")
        if auth_header.startswith("Bearer "):
            actor_key = f"tok:{hash(auth_header)}"
        else:
            actor_key = f"ip:{request.client.host if request.client else 'unknown'}"

        window = int(time.time() // 60)
        key = f"ratelimit:{actor_key}:{window}"

        try:
            redis = await get_redis()
            count = await redis.incr(key)
            if count == 1:
                await redis.expire(key, 65)
            if count > settings.RATE_LIMIT_RPM:
                retry_after = 60 - int(time.time() % 60)
                return JSONResponse(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    headers={"Retry-After": str(retry_after)},
                    content={
                        "error": {
                            "code": "RATE_LIMITED",
                            "message": "Too many requests, please slow down.",
                            "details": {"retry_after_seconds": retry_after},
                        }
                    },
                )
        except Exception:
            # Never fail requests if rate limiter has transient error
            pass

        return await call_next(request)
