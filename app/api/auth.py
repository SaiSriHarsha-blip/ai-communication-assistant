import logging
from typing import Literal

# pyrefly: ignore [missing-import]
from fastapi import APIRouter, HTTPException, Request, Response, status
import httpx
from pydantic import BaseModel, Field

from app.config import settings
from app.core.auth import GUEST_COOKIE_NAME, create_guest_token
from app.core.rate_limiter import limiter
from app.services.quota_service import resolve_client_ip

logger = logging.getLogger(__name__)

TURNSTILE_SITEVERIFY_URL = (
    "https://challenges.cloudflare.com/turnstile/v0/siteverify"
)

router = APIRouter(tags=["Authentication"])


class GuestSessionRequest(BaseModel):
    """Request payload containing the Cloudflare Turnstile client token."""

    turnstile_token: str = Field(
        ...,
        min_length=1,
        max_length=4096,
        description="Cloudflare Turnstile verification token.",
    )


class GuestSessionResponse(BaseModel):
    """Safe guest session response (never exposes raw JWT or secrets)."""

    authenticated: bool
    role: Literal["guest"]
    guest_id: str
    expires_in: int


async def verify_turnstile_token(
    token: str,
    remote_ip: str | None = None,
) -> None:
    """
    Verify a Turnstile challenge token server-side with Cloudflare Siteverify.
    """
    secret = (
        settings.TURNSTILE_SECRET_KEY.get_secret_value()
        if settings.TURNSTILE_SECRET_KEY
        else ""
    )
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Bot verification is not configured.",
        )

    form_data: dict[str, str] = {
        "secret": secret,
        "response": token,
    }
    if remote_ip:
        form_data["remoteip"] = remote_ip

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            verify_response = await client.post(
                TURNSTILE_SITEVERIFY_URL,
                data=form_data,
            )
            verify_response.raise_for_status()
            result = verify_response.json()
    except httpx.TimeoutException as exc:
        logger.warning("Turnstile verification timed out.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Bot verification service timed out.",
        ) from exc
    except (httpx.HTTPError, ValueError) as exc:
        logger.error("Turnstile verification request failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Bot verification service unavailable.",
        ) from exc

    if not isinstance(result, dict) or result.get("success") is not True:
        logger.warning(
            "Turnstile challenge rejected (codes=%s).",
            result.get("error-codes") if isinstance(result, dict) else "invalid",
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Bot verification failed.",
        )

    allowed_hostnames = settings.get_turnstile_allowed_hostnames()
    returned_hostname = result.get("hostname")
    if allowed_hostnames:
        if (
            not isinstance(returned_hostname, str)
            or returned_hostname.strip().lower() not in allowed_hostnames
        ):
            logger.warning("Turnstile hostname mismatch.")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Bot verification failed.",
            )

    expected_action = settings.TURNSTILE_EXPECTED_ACTION.strip()
    if expected_action:
        returned_action = result.get("action")
        if returned_action != expected_action:
            logger.warning("Turnstile action mismatch.")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Bot verification failed.",
            )


@router.post(
    "/guest-session",
    response_model=GuestSessionResponse,
    summary="Create Verified Guest Session",
)
@limiter.limit(settings.RATE_LIMIT)
async def create_guest_session(
    request: Request,
    response: Response,
    payload: GuestSessionRequest,
) -> GuestSessionResponse:
    """
    Verify Cloudflare Turnstile challenge and issue an HttpOnly guest session cookie.
    """
    resolved_ip = resolve_client_ip(request)
    remote_ip = resolved_ip if resolved_ip != "unknown" else None
    await verify_turnstile_token(payload.turnstile_token, remote_ip=remote_ip)

    token, guest_id, ttl = create_guest_token()
    is_production = settings.ENVIRONMENT.lower() == "production"

    response.set_cookie(
        key=GUEST_COOKIE_NAME,
        value=token,
        max_age=ttl,
        httponly=True,
        secure=is_production,
        samesite="lax",
        path="/",
    )

    return GuestSessionResponse(
        authenticated=True,
        role="guest",
        guest_id=guest_id,
        expires_in=ttl,
    )
