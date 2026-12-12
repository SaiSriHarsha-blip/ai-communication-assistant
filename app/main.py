# pyrefly: ignore [missing-import]
from fastapi import FastAPI
# pyrefly: ignore [missing-import]
from fastapi.responses import JSONResponse
import logging

# pyrefly: ignore [missing-import]
from fastapi.middleware.cors import CORSMiddleware

# pyrefly: ignore [missing-import]
from slowapi.errors import RateLimitExceeded

# pyrefly: ignore [missing-import]
from slowapi.middleware import SlowAPIMiddleware

from app.api.auth import router as auth_router
from app.api.message import router as message_router
from app.api.quota import router as quota_router
from app.config import settings

from app.core.exception_handler import (
    rate_limit_exceeded_handler,
    register_exception_handlers,
)
from app.core.logging_middleware import LoggingMiddleware
from app.core.security_headers import SecurityHeadersMiddleware
from app.core.rate_limiter import limiter

app = FastAPI(
    title="AI Communication Agent",
    description="An AI agent that generates platform-specific messages.",
    version="0.1.0",
)

# Fail fast in production if required security secrets are missing/placeholder
settings.validate_production_security()

# Register exception handlers
register_exception_handlers(app)

# Middlewares
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(LoggingMiddleware)

# Rate Limiter
app.state.limiter = limiter

app.add_exception_handler(
    RateLimitExceeded,
    rate_limit_exceeded_handler,
)

app.add_middleware(SlowAPIMiddleware)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.get_all_allowed_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)

# Routes
app.include_router(
    auth_router,
    prefix="/api/v1/auth",
)
app.include_router(
    quota_router,
    prefix="/api/v1",
)
app.include_router(
    message_router,
    prefix="/api/v1",
)


@app.get("/health")
async def health_check():
    """
    Lightweight liveness check endpoint.
    """
    return {
        "status": "ok",
        "project": "AI Communication Agent",
        "version": "0.1.0",
        "environment": settings.ENVIRONMENT,
    }


@app.get("/ready")
async def readiness_check():
    """
    Offline readiness check validating required production configuration
    without contacting external APIs or exposing secret values.
    """
    try:
        settings.validate_production_security()
    except ValueError:
        logging.getLogger(__name__).warning(
            "Readiness check failed due to incomplete production configuration."
        )
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready"},
        )

    return {
        "status": "ready",
        "environment": settings.ENVIRONMENT,
    }