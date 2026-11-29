# pyrefly: ignore [missing-import]
from fastapi import FastAPI, HTTPException, Request
# pyrefly: ignore [missing-import]
from fastapi.responses import JSONResponse
# pyrefly: ignore [missing-import]
from slowapi.errors import RateLimitExceeded
import logging
import time

logger = logging.getLogger(__name__)


async def rate_limit_exceeded_handler(
    request: Request,
    exc: RateLimitExceeded,
) -> JSONResponse:
    """Return a standardized HTTP 429 envelope with a valid Retry-After header."""
    logger.warning("%s %s -> 429 Rate limit exceeded", request.method, request.url.path)

    response = JSONResponse(
        status_code=429,
        content={
            "success": False,
            "error": "Rate limit exceeded. Please try again later.",
        },
    )

    limiter = getattr(request.app.state, "limiter", None)
    view_rate_limit = getattr(request.state, "view_rate_limit", None)
    if limiter is not None and view_rate_limit is not None:
        response = limiter._inject_headers(response, view_rate_limit)
        if "retry-after" not in response.headers:
            try:
                window_stats = limiter.limiter.get_window_stats(
                    view_rate_limit[0], *view_rate_limit[1]
                )
                retry_after = max(1, int(window_stats[0] - time.time()) + 1)
            except Exception:
                retry_after = 60
            response.headers["Retry-After"] = str(retry_after)
    elif "retry-after" not in response.headers:
        response.headers["Retry-After"] = "60"

    return response


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(HTTPException)
    async def http_exception_handler(
        request: Request,
        exc: HTTPException,
    ):
        logger.warning(f"{request.method} {request.url} -> {exc.detail}")

        return JSONResponse(
            status_code=exc.status_code,
            content={
                "success": False,
                "error": exc.detail,
            },
            headers=exc.headers,
        )

    @app.exception_handler(Exception)
    async def general_exception_handler(
        request: Request,
        exc: Exception,
    ):
        logger.exception(exc)

        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "error": "Internal Server Error",
            },
        )