from datetime import date, datetime, time as dt_time, timedelta, timezone
import hashlib
import hmac
import ipaddress
import logging
from typing import Any, Literal

# pyrefly: ignore [missing-import]
from fastapi import Request
import httpx
from pydantic import BaseModel

from app.config import settings
from app.core.auth import AuthPrincipal

logger = logging.getLogger(__name__)


class QuotaServiceUnavailableError(Exception):
    """Raised when persistent quota storage cannot be reached or is misconfigured."""


class QuotaExceededError(Exception):
    """Raised when a guest or registered user exceeds their daily quota."""

    def __init__(self, status: "QuotaStatus") -> None:
        self.status = status
        if status.role == "guest":
            message = (
                "Daily guest quota exceeded. Sign up for a free account to continue."
            )
        else:
            message = "Daily usage quota exceeded. Please try again after UTC reset."
        super().__init__(message)


class QuotaStatus(BaseModel):
    """Frontend-compatible quota metadata contract."""

    role: Literal["guest", "registered"]
    limit: int
    used: int
    remaining: int
    reset_at: str
    retry_after: int
    blocked_by: Literal["guest", "ip", "registered"] | None = None


def calculate_utc_reset(
    now: datetime | None = None,
) -> tuple[date, datetime, int]:
    """Return (current_utc_date, next_utc_midnight, retry_after_seconds)."""
    current = (
        now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    )
    today = current.date()
    next_reset = datetime.combine(
        today + timedelta(days=1), dt_time.min, tzinfo=timezone.utc
    )
    retry_after = max(1, int((next_reset - current).total_seconds()))
    return today, next_reset, retry_after


def resolve_client_ip(request: Request) -> str:
    """
    Resolve client IP safely. X-Forwarded-For is only consulted when the direct
    peer IP is in TRUSTED_PROXY_IPS.
    """
    direct_ip = request.client.host if request.client and request.client.host else ""
    trusted_proxies = {
        ip for ip in settings.get_trusted_proxy_ips() if ip != "*"
    }

    if direct_ip and direct_ip in trusted_proxies:
        forwarded_for = request.headers.get("x-forwarded-for", "")
        if forwarded_for:
            candidates = [
                part.strip() for part in forwarded_for.split(",") if part.strip()
            ]
            for candidate in reversed(candidates):
                if candidate in trusted_proxies:
                    continue
                try:
                    return str(ipaddress.ip_address(candidate))
                except ValueError:
                    continue

    return direct_ip or "unknown"


def normalize_client_ip(ip_address: str) -> str:
    """
    Normalize IPv4/IPv6 addresses consistently (e.g. canonical IPv6 compression).
    """
    cleaned = ip_address.strip()
    if not cleaned:
        return "unknown"
    try:
        return str(ipaddress.ip_address(cleaned))
    except ValueError:
        return cleaned.lower()


def hash_client_ip(ip_address: str) -> str:
    """
    Compute a non-reversible HMAC-SHA256 digest of the normalized client IP.
    Raw IP addresses are never persisted or logged.
    In production, a dedicated IP_HASH_SECRET is strictly required.
    """
    secret = (
        settings.IP_HASH_SECRET.get_secret_value().strip()
        if settings.IP_HASH_SECRET
        else ""
    )
    if not secret and settings.ENVIRONMENT.lower() != "production":
        secret = (
            settings.GUEST_TOKEN_SECRET.get_secret_value().strip()
            if settings.GUEST_TOKEN_SECRET
            else ""
        )
    if not secret:
        raise QuotaServiceUnavailableError("IP hashing secret is not configured.")

    normalized_ip = normalize_client_ip(ip_address)
    return hmac.new(
        secret.encode("utf-8"),
        normalized_ip.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


class QuotaService:
    """
    Persistent daily quota service backed by Supabase PostgreSQL atomic RPCs.
    """

    def __init__(self, timeout_seconds: float = 5.0) -> None:
        self._timeout_seconds = timeout_seconds

    def _get_supabase_credentials(self) -> tuple[str, str]:
        supabase_url = settings.SUPABASE_URL.strip().rstrip("/")
        service_key = settings.get_supabase_service_key()
        if not supabase_url or not service_key:
            raise QuotaServiceUnavailableError(
                "Quota database credentials are not configured."
            )
        return supabase_url, service_key

    @staticmethod
    def _build_supabase_headers(service_key: str) -> dict[str, str]:
        headers = {
            "apikey": service_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if service_key.startswith("sb_secret_"):
            return headers
        if service_key.startswith("eyJ"):
            headers["Authorization"] = f"Bearer {service_key}"
            return headers
        raise QuotaServiceUnavailableError(
            "Unrecognized Supabase service key format."
        )

    def _call_rpc(self, fn_name: str, params: dict[str, Any]) -> dict[str, Any]:
        supabase_url, service_key = self._get_supabase_credentials()
        rpc_url = f"{supabase_url}/rest/v1/rpc/{fn_name}"
        headers = self._build_supabase_headers(service_key)

        try:
            with httpx.Client(timeout=self._timeout_seconds) as client:
                response = client.post(rpc_url, json=params, headers=headers)
                response.raise_for_status()
                payload = response.json()
        except httpx.TimeoutException as exc:
            logger.error("Quota database RPC '%s' timed out.", fn_name)
            raise QuotaServiceUnavailableError(
                "Quota service timed out."
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            logger.error("Quota database RPC '%s' failed: %s", fn_name, exc)
            raise QuotaServiceUnavailableError(
                "Quota service unavailable."
            ) from exc

        if isinstance(payload, list):
            if not payload or not isinstance(payload[0], dict):
                raise QuotaServiceUnavailableError(
                    "Invalid quota response from database."
                )
            return payload[0]

        if isinstance(payload, dict):
            return payload

        raise QuotaServiceUnavailableError("Invalid quota response from database.")

    def consume_quota(
        self,
        principal: AuthPrincipal,
        client_ip: str,
        now: datetime | None = None,
        *,
        reservation_id: str | None = None,
    ) -> QuotaStatus:
        """
        Atomically reserve 1 quota unit before calling Gemini.
        Pass a server-generated reservation ID for refundable message requests.
        Raises QuotaExceededError (HTTP 429) if any applicable limit is reached.
        """
        today, next_reset, retry_after = calculate_utc_reset(now)
        reset_at = next_reset.strftime("%Y-%m-%dT%H:%M:%SZ")

        reserved_row = None
        if reservation_id is not None:
            reserved_row = self._call_rpc(
                "reserve_message_quota",
                {
                    "p_reservation_id": reservation_id,
                    "p_role": principal.role,
                    "p_principal_id": principal.principal_id,
                    "p_ip_hash": hash_client_ip(client_ip) if principal.role == "guest" else "",
                    "p_registered_limit": settings.REGISTERED_DAILY_LIMIT,
                    "p_guest_limit": settings.GUEST_DAILY_LIMIT,
                    "p_ip_limit": settings.GUEST_IP_DAILY_LIMIT,
                },
            )

        if principal.role == "registered":
            row = reserved_row if reserved_row is not None else self._call_rpc(
                "consume_registered_quota",
                {
                    "p_user_id": principal.principal_id,
                    "p_limit": settings.REGISTERED_DAILY_LIMIT,
                },
            )
            try:
                allowed = row["allowed"]
                if not isinstance(allowed, bool):
                    raise ValueError("Invalid quota decision")
                used = int(row["used"])
                remaining = int(row["remaining"])
                limit_val = int(row["limit_value"])
            except (KeyError, TypeError, ValueError) as exc:
                raise QuotaServiceUnavailableError(
                    "Malformed registered quota response."
                ) from exc

            status = QuotaStatus(
                role="registered",
                limit=limit_val,
                used=used,
                remaining=remaining,
                reset_at=reset_at,
                retry_after=retry_after,
                blocked_by=None if allowed else "registered",
            )
            if not allowed:
                raise QuotaExceededError(status)
            return status

        row = reserved_row if reserved_row is not None else self._call_rpc(
            "consume_guest_quota",
            {
                "p_guest_id": principal.principal_id,
                "p_ip_hash": hash_client_ip(client_ip),
                "p_guest_limit": settings.GUEST_DAILY_LIMIT,
                "p_ip_limit": settings.GUEST_IP_DAILY_LIMIT,
            },
        )
        try:
            allowed = row["allowed"]
            if not isinstance(allowed, bool):
                raise ValueError("Invalid quota decision")
            blocked_by = row.get("blocked_by")
            guest_used = int(row["guest_used"])
            guest_remaining = int(row["guest_remaining"])
            guest_limit = int(row["guest_limit"])
            ip_remaining = int(row["ip_remaining"])
        except (KeyError, TypeError, ValueError) as exc:
            raise QuotaServiceUnavailableError(
                "Malformed guest quota response."
            ) from exc

        effective_remaining = (
            min(guest_remaining, ip_remaining) if allowed else 0
        )
        status = QuotaStatus(
            role="guest",
            limit=guest_limit,
            used=guest_used,
            remaining=effective_remaining,
            reset_at=reset_at,
            retry_after=retry_after,
            blocked_by=blocked_by if not allowed else None,
        )
        if not allowed:
            raise QuotaExceededError(status)
        return status

    def finish_quota(self, reservation_id: str, *, refund: bool) -> None:
        """Settle a server-created reservation; retry once on RPC failure."""
        expected = "refunded" if refund else "completed"
        for attempt in range(2):
            try:
                row = self._call_rpc(
                    "finish_message_quota",
                    {"p_reservation_id": reservation_id, "p_refund": refund},
                )
                if row.get("state") != expected:
                    raise QuotaServiceUnavailableError(
                        "Quota reservation could not be settled."
                    )
                return
            except QuotaServiceUnavailableError:
                if attempt == 1:
                    raise

    def get_quota_status(
        self,
        principal: AuthPrincipal,
        client_ip: str,
        now: datetime | None = None,
    ) -> QuotaStatus:
        """
        Retrieve current daily quota usage without consuming a unit.
        """
        today, next_reset, retry_after = calculate_utc_reset(now)
        reset_at = next_reset.strftime("%Y-%m-%dT%H:%M:%SZ")
        ip_hash = hash_client_ip(client_ip) if principal.role == "guest" else ""

        row = self._call_rpc(
            "get_quota_status",
            {
                "p_role": principal.role,
                "p_principal_id": principal.principal_id,
                "p_ip_hash": ip_hash,
                "p_registered_limit": settings.REGISTERED_DAILY_LIMIT,
                "p_guest_limit": settings.GUEST_DAILY_LIMIT,
                "p_ip_limit": settings.GUEST_IP_DAILY_LIMIT,
            },
        )
        try:
            used = int(row["used"])
            remaining = int(row["remaining"])
            limit_val = int(row["limit_value"])
        except (KeyError, TypeError, ValueError) as exc:
            raise QuotaServiceUnavailableError(
                "Malformed quota status response."
            ) from exc

        return QuotaStatus(
            role=principal.role,
            limit=limit_val,
            used=used,
            remaining=remaining,
            reset_at=reset_at,
            retry_after=retry_after,
            blocked_by=None,
        )


def get_quota_service() -> QuotaService:
    """FastAPI dependency provider for QuotaService."""
    return QuotaService()

