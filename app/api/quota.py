from typing import Literal

# pyrefly: ignore [missing-import]
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from app.config import settings
from app.core.auth import AuthPrincipal, get_current_principal
from app.core.rate_limiter import limiter
from app.services.quota_service import (
    QuotaService,
    QuotaServiceUnavailableError,
    get_quota_service,
    resolve_client_ip,
)

router = APIRouter(tags=["Quota"])


class QuotaStatusResponse(BaseModel):
    """Current quota status for the authenticated guest or registered user."""

    role: Literal["guest", "registered"]
    limit: int
    used: int
    remaining: int
    reset_at: str


@router.get(
    "/me/quota",
    response_model=QuotaStatusResponse,
    summary="Get Current User Quota Status",
)
@limiter.limit(settings.QUOTA_RATE_LIMIT)
def read_my_quota(
    request: Request,
    principal: AuthPrincipal = Depends(get_current_principal),
    quota_service: QuotaService = Depends(get_quota_service),
) -> QuotaStatusResponse:
    """
    Return the current daily usage, limit, remaining requests, and UTC reset time
    for the verified caller without consuming a quota unit.
    """
    client_ip = resolve_client_ip(request)
    try:
        quota_status = quota_service.get_quota_status(principal, client_ip)
    except QuotaServiceUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc

    return QuotaStatusResponse(
        role=quota_status.role,
        limit=quota_status.limit,
        used=quota_status.used,
        remaining=quota_status.remaining,
        reset_at=quota_status.reset_at,
    )
