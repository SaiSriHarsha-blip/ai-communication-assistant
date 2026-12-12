# pyrefly: ignore [missing-import]
from fastapi import Request
# pyrefly: ignore [missing-import]
from starlette.middleware.base import BaseHTTPMiddleware

from app.config import settings


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)

        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"

        if (
            settings.ENVIRONMENT.lower() == "production"
            and "strict-transport-security" not in response.headers
        ):
            response.headers["Strict-Transport-Security"] = "max-age=31536000"

        return response