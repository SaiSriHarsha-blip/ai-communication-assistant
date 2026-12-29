"""
Offline tests for Phase 1C persistent PostgreSQL quota enforcement,
HMAC IP hashing, proxy trust, protected generate-message authorization,
and GET /api/v1/me/quota status endpoint.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import threading
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
from pydantic import SecretStr
import pytest
from starlette.requests import Request

from app.api.message import get_communication_agent
from app.config import Settings, settings
from app.core.auth import (
    GUEST_COOKIE_NAME,
    AuthPrincipal,
    create_guest_token,
    get_current_principal,
)
from app.main import app
from app.models.enums import Language, Platform, Relationship, Tone
from app.models.context import MessageContext
from app.models.message import MessageRequest, MessageResponse, MessageVariant
from app.services.quota_service import (
    QuotaExceededError,
    QuotaService,
    QuotaServiceUnavailableError,
    calculate_utc_reset,
    get_quota_service,
    hash_client_ip,
    resolve_client_ip,
)


@pytest.fixture(autouse=True)
def quota_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SUPABASE_URL", "https://demo.supabase.co")
    monkeypatch.setattr(
        settings,
        "SUPABASE_SECRET_KEY",
        SecretStr("sb_secret_test_service_key_123456"),
    )
    monkeypatch.setattr(
        settings,
        "SUPABASE_SERVICE_ROLE_KEY",
        SecretStr(""),
    )
    monkeypatch.setattr(
        settings,
        "GUEST_TOKEN_SECRET",
        SecretStr("test-guest-secret-at-least-32-bytes-long"),
    )
    monkeypatch.setattr(
        settings,
        "IP_HASH_SECRET",
        SecretStr("test-ip-hash-secret-at-least-32-bytes-long"),
    )
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "")
    monkeypatch.setattr(settings, "GUEST_DAILY_LIMIT", 5)
    monkeypatch.setattr(settings, "GUEST_IP_DAILY_LIMIT", 15)
    monkeypatch.setattr(settings, "REGISTERED_DAILY_LIMIT", 50)


class InMemoryAtomicPostgresSimulator:
    """
    Thread-safe in-memory simulator of the PostgreSQL atomic quota RPCs
    (`consume_registered_quota`, `consume_guest_quota`, `get_quota_status`)
    for offline concurrency and rollback testing.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.reservations: dict[str, dict[str, Any]] = {}
        self.registered: dict[tuple[str, str], int] = {}
        self.guest: dict[tuple[str, str], int] = {}
        self.guest_ip: dict[tuple[str, str], int] = {}
        self.current_utc_date: str = calculate_utc_reset()[0].isoformat()

    def rpc(self, fn_name: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        with self._lock:
            q_date = self.current_utc_date
            if fn_name == "reserve_message_quota":
                rid = params["p_reservation_id"]
                if rid in self.reservations:
                    raise AssertionError("Duplicate reservation")
                role = params["p_role"]
                principal = params["p_principal_id"]
                ip_hash = params["p_ip_hash"]
                if role == "registered":
                    result = self.rpc("consume_registered_quota", {
                        "p_user_id": principal, "p_limit": params["p_registered_limit"]
                    })
                else:
                    result = self.rpc("consume_guest_quota", {
                        "p_guest_id": principal, "p_ip_hash": ip_hash,
                        "p_guest_limit": params["p_guest_limit"], "p_ip_limit": params["p_ip_limit"],
                    })
                if result[0]["allowed"]:
                    self.reservations[rid] = {
                        "role": role, "principal": principal, "ip_hash": ip_hash,
                        "date": q_date, "state": "reserved",
                    }
                return result
            if fn_name == "finish_message_quota":
                res = self.reservations.get(params["p_reservation_id"])
                if not res:
                    return [{"state": "missing"}]
                if res["state"] == "reserved":
                    if params["p_refund"]:
                        key = (res["principal"], res["date"])
                        if res["role"] == "registered":
                            self.registered[key] -= 1
                        else:
                            self.guest[key] -= 1
                            self.guest_ip[(res["ip_hash"], res["date"])] -= 1
                        res["state"] = "refunded"
                    else:
                        res["state"] = "completed"
                return [{"state": res["state"]}]

            if fn_name == "consume_registered_quota":
                key = (params["p_user_id"], q_date)
                limit = int(params["p_limit"])
                current = self.registered.get(key, 0)
                if current < limit:
                    current += 1
                    self.registered[key] = current
                    return [
                        {
                            "allowed": True,
                            "used": current,
                            "remaining": max(limit - current, 0),
                            "limit_value": limit,
                        }
                    ]
                return [
                    {
                        "allowed": False,
                        "used": current,
                        "remaining": 0,
                        "limit_value": limit,
                    }
                ]

            if fn_name == "consume_guest_quota":
                g_key = (params["p_guest_id"], q_date)
                ip_key = (params["p_ip_hash"], q_date)
                g_limit = int(params["p_guest_limit"])
                ip_limit = int(params["p_ip_limit"])
                g_used = self.guest.get(g_key, 0)
                ip_used = self.guest_ip.get(ip_key, 0)

                if g_used >= g_limit:
                    return [
                        {
                            "allowed": False,
                            "blocked_by": "guest",
                            "guest_used": g_used,
                            "guest_remaining": 0,
                            "guest_limit": g_limit,
                            "ip_used": ip_used,
                            "ip_remaining": max(ip_limit - ip_used, 0),
                            "ip_limit": ip_limit,
                        }
                    ]
                if ip_used >= ip_limit:
                    return [
                        {
                            "allowed": False,
                            "blocked_by": "ip",
                            "guest_used": g_used,
                            "guest_remaining": max(g_limit - g_used, 0),
                            "guest_limit": g_limit,
                            "ip_used": ip_used,
                            "ip_remaining": 0,
                            "ip_limit": ip_limit,
                        }
                    ]

                g_used += 1
                ip_used += 1
                self.guest[g_key] = g_used
                self.guest_ip[ip_key] = ip_used
                return [
                    {
                        "allowed": True,
                        "blocked_by": None,
                        "guest_used": g_used,
                        "guest_remaining": max(g_limit - g_used, 0),
                        "guest_limit": g_limit,
                        "ip_used": ip_used,
                        "ip_remaining": max(ip_limit - ip_used, 0),
                        "ip_limit": ip_limit,
                    }
                ]

            if fn_name == "get_quota_status":
                role = params["p_role"]
                if role == "registered":
                    limit = int(params["p_registered_limit"])
                    used = self.registered.get((params["p_principal_id"], q_date), 0)
                    return [
                        {
                            "used": used,
                            "remaining": max(limit - used, 0),
                            "limit_value": limit,
                        }
                    ]
                g_limit = int(params["p_guest_limit"])
                ip_limit = int(params["p_ip_limit"])
                g_used = self.guest.get((params["p_principal_id"], q_date), 0)
                ip_used = self.guest_ip.get((params["p_ip_hash"], q_date), 0)
                return [
                    {
                        "used": g_used,
                        "remaining": min(
                            max(g_limit - g_used, 0), max(ip_limit - ip_used, 0)
                        ),
                        "limit_value": g_limit,
                    }
                ]

            raise AssertionError(f"Unexpected RPC: {fn_name}")


def _patch_httpx_rpc(
    mocker: Any, sim: InMemoryAtomicPostgresSimulator
) -> MagicMock:
    def _post(url: str, json: dict[str, Any], headers: dict[str, str]) -> MagicMock:
        fn_name = url.rsplit("/", 1)[-1]
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = sim.rpc(fn_name, json)
        return resp

    mock_client = MagicMock()
    mock_client.post.side_effect = _post
    mock_client.__enter__.return_value = mock_client
    mock_client.__exit__.return_value = None
    mocker.patch("app.services.quota_service.httpx.Client", return_value=mock_client)
    return mock_client


# ---------------------------------------------------------------------------
# A. Unit Tests: QuotaService, Atomic Rollback, UTC Reset & Concurrency
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestQuotaServiceUnit:
    def test_guest_quota_below_and_at_limit(self, mocker: Any) -> None:
        sim = InMemoryAtomicPostgresSimulator()
        _patch_httpx_rpc(mocker, sim)
        service = QuotaService()
        guest = AuthPrincipal(principal_id="guest-1", role="guest")

        for i in range(5):
            status = service.consume_quota(guest, "203.0.113.10")
            assert status.used == i + 1
            assert status.remaining == 5 - (i + 1)

        with pytest.raises(QuotaExceededError) as exc:
            service.consume_quota(guest, "203.0.113.10")

        assert exc.value.status.blocked_by == "guest"
        assert exc.value.status.remaining == 0
        # Atomic rollback: IP counter must NOT increment on rejected guest limit
        ip_hash = hash_client_ip("203.0.113.10")
        today = calculate_utc_reset()[0].isoformat()
        assert sim.guest_ip[(ip_hash, today)] == 5

    def test_guest_ip_limit_blocks_new_guest_session_without_incrementing_guest(
        self, mocker: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "GUEST_DAILY_LIMIT", 5)
        monkeypatch.setattr(settings, "GUEST_IP_DAILY_LIMIT", 2)
        sim = InMemoryAtomicPostgresSimulator()
        _patch_httpx_rpc(mocker, sim)
        service = QuotaService()

        g1 = AuthPrincipal(principal_id="guest-a", role="guest")
        g2 = AuthPrincipal(principal_id="guest-b", role="guest")

        service.consume_quota(g1, "203.0.113.55")
        service.consume_quota(g1, "203.0.113.55")

        # IP limit (2) is now exhausted even for a brand-new guest session
        with pytest.raises(QuotaExceededError) as exc:
            service.consume_quota(g2, "203.0.113.55")

        assert exc.value.status.blocked_by == "ip"
        today = calculate_utc_reset()[0].isoformat()
        assert sim.guest.get(("guest-b", today), 0) == 0

    def test_registered_quota_and_isolation(
        self, mocker: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "REGISTERED_DAILY_LIMIT", 2)
        sim = InMemoryAtomicPostgresSimulator()
        _patch_httpx_rpc(mocker, sim)
        service = QuotaService()

        u1 = AuthPrincipal(principal_id="user-1", role="registered")
        u2 = AuthPrincipal(principal_id="user-2", role="registered")

        assert service.consume_quota(u1, "1.1.1.1").remaining == 1
        assert service.consume_quota(u1, "1.1.1.1").remaining == 0

        with pytest.raises(QuotaExceededError):
            service.consume_quota(u1, "1.1.1.1")

        # Separate registered user still has full quota
        assert service.consume_quota(u2, "1.1.1.1").remaining == 1

    def test_utc_day_reset_resets_quota(self, mocker: Any) -> None:
        sim = InMemoryAtomicPostgresSimulator()
        _patch_httpx_rpc(mocker, sim)
        service = QuotaService()
        guest = AuthPrincipal(principal_id="guest-utc", role="guest")

        day1 = datetime(2026, 11, 29, 23, 59, 0, tzinfo=timezone.utc)
        day2 = datetime(2026, 11, 30, 0, 0, 5, tzinfo=timezone.utc)
        sim.current_utc_date = day1.date().isoformat()

        for _ in range(5):
            service.consume_quota(guest, "203.0.113.99", now=day1)

        with pytest.raises(QuotaExceededError) as exc:
            service.consume_quota(guest, "203.0.113.99", now=day1)
        assert exc.value.status.retry_after == 60
        assert exc.value.status.reset_at == "2026-11-30T00:00:00Z"

        # Next UTC day starts fresh on the DB clock
        sim.current_utc_date = day2.date().isoformat()
        status_day2 = service.consume_quota(guest, "203.0.113.99", now=day2)
        assert status_day2.used == 1
        assert status_day2.remaining == 4

    def test_concurrent_quota_reservation_respects_exact_limit(
        self, mocker: Any
    ) -> None:
        sim = InMemoryAtomicPostgresSimulator()
        _patch_httpx_rpc(mocker, sim)
        service = QuotaService()
        guest = AuthPrincipal(principal_id="guest-concurrent", role="guest")

        def _attempt(_: int) -> bool:
            try:
                service.consume_quota(guest, "203.0.113.77")
                return True
            except QuotaExceededError:
                return False

        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(_attempt, range(12)))

        assert results.count(True) == 5
        assert results.count(False) == 7

    def test_concurrent_different_guests_sharing_same_ip_respects_ip_limit(
        self, mocker: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "GUEST_DAILY_LIMIT", 5)
        monkeypatch.setattr(settings, "GUEST_IP_DAILY_LIMIT", 6)
        sim = InMemoryAtomicPostgresSimulator()
        _patch_httpx_rpc(mocker, sim)
        service = QuotaService()

        def _attempt(idx: int) -> bool:
            guest = AuthPrincipal(principal_id=f"guest-ip-race-{idx}", role="guest")
            try:
                service.consume_quota(guest, "198.51.100.88")
                return True
            except QuotaExceededError:
                return False

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(_attempt, range(12)))

        assert results.count(True) == 6
        assert results.count(False) == 6

    def test_concurrent_same_registered_user_respects_exact_limit(
        self, mocker: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "REGISTERED_DAILY_LIMIT", 4)
        sim = InMemoryAtomicPostgresSimulator()
        _patch_httpx_rpc(mocker, sim)
        service = QuotaService()
        user = AuthPrincipal(principal_id="user-concurrent", role="registered")

        def _attempt(_: int) -> bool:
            try:
                service.consume_quota(user, "198.51.100.1")
                return True
            except QuotaExceededError:
                return False

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_attempt, range(10)))

        assert results.count(True) == 4
        assert results.count(False) == 6

    def test_database_timeout_unavailable_and_invalid_responses(
        self, mocker: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service = QuotaService()
        user = AuthPrincipal(principal_id="user-db-err", role="registered")

        # 1. Timeout
        timeout_client = MagicMock()
        timeout_client.post.side_effect = httpx.ReadTimeout("DB timeout")
        timeout_client.__enter__.return_value = timeout_client
        timeout_client.__exit__.return_value = None
        mocker.patch(
            "app.services.quota_service.httpx.Client", return_value=timeout_client
        )
        with pytest.raises(QuotaServiceUnavailableError, match="timed out"):
            service.consume_quota(user, "1.1.1.1")

        # 2. HTTP error
        err_client = MagicMock()
        err_client.post.side_effect = httpx.ConnectError("DB down")
        err_client.__enter__.return_value = err_client
        err_client.__exit__.return_value = None
        mocker.patch(
            "app.services.quota_service.httpx.Client", return_value=err_client
        )
        with pytest.raises(QuotaServiceUnavailableError, match="unavailable"):
            service.consume_quota(user, "1.1.1.1")

        # 3. Invalid / empty response
        bad_resp = MagicMock()
        bad_resp.raise_for_status.return_value = None
        bad_resp.json.return_value = []
        bad_client = MagicMock()
        bad_client.post.return_value = bad_resp
        bad_client.__enter__.return_value = bad_client
        bad_client.__exit__.return_value = None
        mocker.patch(
            "app.services.quota_service.httpx.Client", return_value=bad_client
        )
        with pytest.raises(QuotaServiceUnavailableError):
            service.consume_quota(user, "1.1.1.1")

        # 4. Missing service credentials
        monkeypatch.setattr(settings, "SUPABASE_SECRET_KEY", SecretStr(""))
        monkeypatch.setattr(settings, "SUPABASE_SERVICE_ROLE_KEY", SecretStr(""))
        with pytest.raises(QuotaServiceUnavailableError, match="credentials"):
            service.consume_quota(user, "1.1.1.1")

    def test_modern_sb_secret_key_sends_apikey_without_authorization(
        self, mocker: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            settings,
            "SUPABASE_SECRET_KEY",
            SecretStr("sb_secret_modern_key_value_12345"),
        )
        monkeypatch.setattr(
            settings,
            "SUPABASE_SERVICE_ROLE_KEY",
            SecretStr("eyJhbGciOiJIUzI1NiJ9.legacy.sig"),
        )
        sim = InMemoryAtomicPostgresSimulator()
        mock_client = _patch_httpx_rpc(mocker, sim)
        service = QuotaService()
        user = AuthPrincipal(principal_id="user-modern-key", role="registered")

        service.consume_quota(user, "1.1.1.1")

        sent_headers = mock_client.post.call_args.kwargs["headers"]
        assert sent_headers["apikey"] == "sb_secret_modern_key_value_12345"
        assert "Authorization" not in sent_headers

    def test_legacy_jwt_service_role_key_sends_apikey_and_authorization(
        self, mocker: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        legacy_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig"
        monkeypatch.setattr(settings, "SUPABASE_SECRET_KEY", SecretStr(""))
        monkeypatch.setattr(
            settings, "SUPABASE_SERVICE_ROLE_KEY", SecretStr(legacy_jwt)
        )
        sim = InMemoryAtomicPostgresSimulator()
        mock_client = _patch_httpx_rpc(mocker, sim)
        service = QuotaService()
        user = AuthPrincipal(principal_id="user-legacy-key", role="registered")

        service.consume_quota(user, "1.1.1.1")

        sent_headers = mock_client.post.call_args.kwargs["headers"]
        assert sent_headers["apikey"] == legacy_jwt
        assert sent_headers["Authorization"] == f"Bearer {legacy_jwt}"

    def test_unrecognized_supabase_key_format_fails_safely(
        self, mocker: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            settings, "SUPABASE_SECRET_KEY", SecretStr("unrecognized-format-123")
        )
        mock_client = mocker.patch("app.services.quota_service.httpx.Client")
        service = QuotaService()
        user = AuthPrincipal(principal_id="user-bad-key", role="registered")

        with pytest.raises(
            QuotaServiceUnavailableError, match="Unrecognized Supabase service key"
        ):
            service.consume_quota(user, "1.1.1.1")

        mock_client.assert_not_called()

    def test_settings_prefers_supabase_secret_key_over_legacy(self) -> None:
        cfg_both = Settings(
            SUPABASE_SECRET_KEY=SecretStr("sb_secret_preferred_123456"),
            SUPABASE_SERVICE_ROLE_KEY=SecretStr("eyJhbGciOiJIUzI1NiJ9.legacy.sig"),
        )
        assert cfg_both.get_supabase_service_key() == "sb_secret_preferred_123456"

        cfg_legacy_only = Settings(
            SUPABASE_SECRET_KEY=SecretStr(""),
            SUPABASE_SERVICE_ROLE_KEY=SecretStr("eyJhbGciOiJIUzI1NiJ9.legacy.sig"),
        )
        assert (
            cfg_legacy_only.get_supabase_service_key()
            == "eyJhbGciOiJIUzI1NiJ9.legacy.sig"
        )


@pytest.mark.unit
class TestIPHashingAndProxyTrust:
    def test_hash_client_ip_is_deterministic_and_non_reversible(self) -> None:
        raw_ip = "198.51.100.42"
        digest = hash_client_ip(raw_ip)
        assert len(digest) == 64
        assert raw_ip not in digest
        assert digest == hash_client_ip(raw_ip)

    def test_ipv6_normalization_produces_consistent_hash(self) -> None:
        assert hash_client_ip("2001:0db8:0000:0000:0000:0000:0000:0001") == hash_client_ip(
            "2001:db8::1"
        )

    def test_production_requires_dedicated_ip_hash_secret(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "ENVIRONMENT", "production")
        monkeypatch.setattr(settings, "IP_HASH_SECRET", SecretStr(""))
        with pytest.raises(QuotaServiceUnavailableError, match="IP hashing"):
            hash_client_ip("198.51.100.42")

    def test_untrusted_x_forwarded_for_is_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "")
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/generate-message",
            "headers": [(b"x-forwarded-for", b"1.2.3.4")],
            "client": ("198.51.100.10", 12345),
        }
        req = Request(scope)
        assert resolve_client_ip(req) == "198.51.100.10"

    def test_trusted_proxy_resolves_forwarded_client_ip(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "10.0.0.1")
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/generate-message",
            "headers": [(b"x-forwarded-for", b"9.9.9.9, 198.51.100.25")],
            "client": ("10.0.0.1", 12345),
        }
        req = Request(scope)
        assert resolve_client_ip(req) == "198.51.100.25"

    def test_direct_client_request_without_proxy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "")
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/generate-message",
            "headers": [],
            "client": ("203.0.113.77", 54321),
        }
        req = Request(scope)
        assert resolve_client_ip(req) == "203.0.113.77"

    def test_untrusted_proxy_spoofed_headers_and_x_real_ip_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Wildcard '*' must never act as a trusted-proxy catch-all.
        monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "*, 10.0.0.1")
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/generate-message",
            "headers": [
                (b"x-forwarded-for", b"1.2.3.4"),
                (b"x-real-ip", b"5.6.7.8"),
            ],
            "client": ("198.51.100.99", 12345),
        }
        req = Request(scope)
        assert resolve_client_ip(req) == "198.51.100.99"

    def test_trusted_proxy_resolves_ipv6_forwarded_client_ip(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "10.0.0.1")
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/generate-message",
            "headers": [
                (
                    b"x-forwarded-for",
                    b"2001:0db8:0000:0000:0000:0000:0000:0042, 10.0.0.1",
                )
            ],
            "client": ("10.0.0.1", 12345),
        }
        req = Request(scope)
        assert resolve_client_ip(req) == "2001:db8::42"

    def test_rate_limiter_uses_trusted_client_ip_resolver(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.core.rate_limiter import limiter

        assert limiter._key_func is resolve_client_ip
        monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "10.0.0.1")
        req_a = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/v1/generate-message",
                "headers": [(b"x-forwarded-for", b"198.51.100.11")],
                "client": ("10.0.0.1", 12345),
            }
        )
        req_b = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/v1/generate-message",
                "headers": [(b"x-forwarded-for", b"198.51.100.22")],
                "client": ("10.0.0.1", 12345),
            }
        )
        assert limiter._key_func(req_a) == "198.51.100.11"
        assert limiter._key_func(req_b) == "198.51.100.22"


# ---------------------------------------------------------------------------
# B. Integration Tests: Protected /generate-message & GET /api/v1/me/quota
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestProtectedGenerateMessageAndQuotaAPI:
    def test_unauthenticated_generate_message_returns_401(self) -> None:
        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/generate-message",
                json={
                    "message": "Please review the attached project plan.",
                    "platform": "gmail",
                    "relationship": "colleague",
                },
            )
        assert resp.status_code == 401

    def test_invalid_bearer_generate_message_returns_401(self) -> None:
        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/generate-message",
                headers={"Authorization": "Bearer invalid.jwt.token"},
                json={
                    "message": "Please review the attached project plan.",
                    "platform": "gmail",
                    "relationship": "colleague",
                },
            )
        assert resp.status_code == 401

    def test_guest_generate_message_enforces_429_and_retry_after(
        self,
        mocker: Any,
        monkeypatch: pytest.MonkeyPatch,
        mock_communication_agent: Any,
    ) -> None:
        monkeypatch.setattr(settings, "GUEST_DAILY_LIMIT", 2)
        sim = InMemoryAtomicPostgresSimulator()
        _patch_httpx_rpc(mocker, sim)
        guest_token, _, _ = create_guest_token("guest-api-test")

        app.dependency_overrides[get_communication_agent] = (
            lambda: mock_communication_agent
        )
        try:
            with TestClient(app) as client:
                client.cookies.set(GUEST_COOKIE_NAME, guest_token)
                payload = {
                    "message": "Running 15 minutes late due to traffic.",
                    "platform": "whatsapp",
                    "relationship": "manager",
                }
                assert client.post("/api/v1/generate-message", json=payload).status_code == 200
                assert client.post("/api/v1/generate-message", json=payload).status_code == 200

                blocked = client.post("/api/v1/generate-message", json=payload)
                assert blocked.status_code == 429
                assert int(blocked.headers.get("retry-after", "0")) > 0
                assert "Daily guest quota exceeded" in blocked.json()["error"]
        finally:
            app.dependency_overrides.pop(get_communication_agent, None)

    def test_database_unavailable_returns_503_on_generate_message(
        self, mocker: Any, mock_communication_agent: Any
    ) -> None:
        err_client = MagicMock()
        err_client.post.side_effect = httpx.ConnectError("DB down")
        err_client.__enter__.return_value = err_client
        err_client.__exit__.return_value = None
        mocker.patch(
            "app.services.quota_service.httpx.Client", return_value=err_client
        )

        guest_token, _, _ = create_guest_token("guest-503")
        app.dependency_overrides[get_communication_agent] = (
            lambda: mock_communication_agent
        )
        try:
            with TestClient(app) as client:
                client.cookies.set(GUEST_COOKIE_NAME, guest_token)
                resp = client.post(
                    "/api/v1/generate-message",
                    json={
                        "message": "Running 15 minutes late due to traffic.",
                        "platform": "whatsapp",
                        "relationship": "manager",
                    },
                )
            assert resp.status_code == 503
        finally:
            app.dependency_overrides.pop(get_communication_agent, None)

    def test_get_me_quota_returns_status_without_consuming_unit(
        self, mocker: Any
    ) -> None:
        sim = InMemoryAtomicPostgresSimulator()
        _patch_httpx_rpc(mocker, sim)
        guest_token, guest_id, _ = create_guest_token("guest-status-check")

        with TestClient(app) as client:
            client.cookies.set(GUEST_COOKIE_NAME, guest_token)
            r1 = client.get("/api/v1/me/quota")
            r2 = client.get("/api/v1/me/quota")

        assert r1.status_code == 200
        assert r1.json()["role"] == "guest"
        assert r1.json()["limit"] == 5
        assert r1.json()["used"] == 0
        assert r1.json()["remaining"] == 5
        assert r1.json()["reset_at"].endswith("Z")
        assert r2.json() == r1.json()
        today = calculate_utc_reset()[0].isoformat()
        assert sim.guest.get((guest_id, today), 0) == 0

    def test_get_me_quota_cross_user_isolation_ignores_query_user_id(
        self, mocker: Any
    ) -> None:
        sim = InMemoryAtomicPostgresSimulator()
        _patch_httpx_rpc(mocker, sim)
        today = calculate_utc_reset()[0].isoformat()
        sim.registered[("user-alpha", today)] = 1
        sim.registered[("user-beta", today)] = 42

        app.dependency_overrides[get_current_principal] = lambda: AuthPrincipal(
            principal_id="user-alpha", role="registered"
        )
        try:
            with TestClient(app) as client:
                resp = client.get("/api/v1/me/quota?user_id=user-beta")
            assert resp.status_code == 200
            assert resp.json()["role"] == "registered"
            assert resp.json()["used"] == 1
            assert resp.json()["remaining"] == 49
        finally:
            app.dependency_overrides.pop(get_current_principal, None)

    def test_guest_message_generation_with_mocked_agent_and_quota(
        self,
        mocker: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(settings, "GUEST_DAILY_LIMIT", 1)
        sim = InMemoryAtomicPostgresSimulator()
        _patch_httpx_rpc(mocker, sim)
        guest_token, guest_id, _ = create_guest_token("guest-e2e-safe")

        mock_agent = MagicMock()
        mock_agent.prepare_context.return_value = MessageContext(
            platform=Platform.LINKEDIN, relationship=Relationship.MANAGER,
            language=Language.ENGLISH, tone=Tone.RESPECTFUL,
        )
        mock_agent.generate_from_context.return_value = MessageResponse(
            original_message="Could we reschedule our 1:1 to tomorrow?",
            messages=[
                MessageVariant(
                    style="Professional",
                    text="Hi, could we reschedule our 1:1 to tomorrow?",
                ),
                MessageVariant(
                    style="Friendly",
                    text="Hey! Any chance we can move our 1:1 to tomorrow?",
                ),
                MessageVariant(
                    style="Short",
                    text="Move 1:1 to tomorrow?",
                ),
            ],
            detected_platform=Platform.LINKEDIN,
            detected_relationship=Relationship.MANAGER,
            detected_language=Language.ENGLISH,
            detected_tone=Tone.RESPECTFUL,
        )

        app.dependency_overrides[get_communication_agent] = lambda: mock_agent
        try:
            with TestClient(app) as client:
                payload = {
                    "message": "Could we reschedule our 1:1 to tomorrow?",
                    "platform": "linkedin",
                    "relationship": "manager",
                    "tone": "respectful",
                    "language": "english",
                }

                # 1. Invalid guest cookie is rejected with 401
                client.cookies.set(GUEST_COOKIE_NAME, "invalid.guest.jwt")
                invalid_resp = client.post("/api/v1/generate-message", json=payload)
                assert invalid_resp.status_code == 401
                mock_agent.generate_from_context.assert_not_called()

                # 2. Valid guest JWT passes auth, reserves mocked quota, and calls mocked agent
                client.cookies.set(GUEST_COOKIE_NAME, guest_token)
                ok_resp = client.post("/api/v1/generate-message", json=payload)
                assert ok_resp.status_code == 200
                data = ok_resp.json()
                assert len(data["messages"]) == 3
                assert data["detected_platform"] == "linkedin"
                assert data["detected_relationship"] == "manager"

                mock_agent.generate_from_context.assert_called_once()
                passed_request = mock_agent.generate_from_context.call_args.args[0]
                assert isinstance(passed_request, MessageRequest)
                assert passed_request.message == payload["message"]
                assert passed_request.platform == Platform.LINKEDIN
                assert passed_request.relationship == Relationship.MANAGER
                assert passed_request.tone == Tone.RESPECTFUL
                assert passed_request.language == Language.ENGLISH

                today = calculate_utc_reset()[0].isoformat()
                assert sim.guest[(guest_id, today)] == 1

                # 3. Exhausted quota returns 429 and does not call agent again
                blocked_resp = client.post("/api/v1/generate-message", json=payload)
                assert blocked_resp.status_code == 429
                assert int(blocked_resp.headers.get("retry-after", "0")) > 0
                assert mock_agent.generate_from_context.call_count == 1
        finally:
            app.dependency_overrides.pop(get_communication_agent, None)

    def test_get_me_quota_unauthenticated_returns_401(self) -> None:
        with TestClient(app) as client:
            resp = client.get("/api/v1/me/quota")
        assert resp.status_code == 401

    def test_get_me_quota_enforces_rate_limit_with_standard_429_and_retry_after(
        self, mocker: Any
    ) -> None:
        from app.core.rate_limiter import limiter

        sim = InMemoryAtomicPostgresSimulator()
        _patch_httpx_rpc(mocker, sim)
        guest_token, _guest_id, _ttl = create_guest_token("guest-quota-rl-1")
        if (
            hasattr(limiter, "_route_limits")
            and "app.api.quota.read_my_quota" in limiter._route_limits
        ):
            configured_amount = limiter._route_limits[
                "app.api.quota.read_my_quota"
            ][0].limit.amount
        else:
            import limits

            configured_amount = limits.parse(settings.QUOTA_RATE_LIMIT).amount

        with TestClient(app) as client:
            client.cookies.set(GUEST_COOKIE_NAME, guest_token)
            for _ in range(configured_amount):
                resp = client.get("/api/v1/me/quota")
                assert resp.status_code == 200

            blocked_resp = client.get("/api/v1/me/quota")

        assert blocked_resp.status_code == 429
        assert blocked_resp.json() == {
            "success": False,
            "error": "Rate limit exceeded. Please try again later.",
        }
        retry_after = blocked_resp.headers.get("retry-after")
        assert retry_after is not None
        assert int(retry_after) >= 1

    def test_get_me_quota_rate_limit_uses_trusted_proxy_ip(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mocker: Any,
    ) -> None:
        from app.core.rate_limiter import limiter

        sim = InMemoryAtomicPostgresSimulator()
        _patch_httpx_rpc(mocker, sim)
        monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "testclient")
        guest_token, _guest_id, _ttl = create_guest_token("guest-quota-rl-proxy")
        configured_amount = limiter._route_limits[
            "app.api.quota.read_my_quota"
        ][0].limit.amount

        with TestClient(app) as client:
            client.cookies.set(GUEST_COOKIE_NAME, guest_token)
            for _ in range(configured_amount):
                resp = client.get(
                    "/api/v1/me/quota",
                    headers={"X-Forwarded-For": "198.51.100.10, testclient"},
                )
                assert resp.status_code == 200

            # Client A is now rate-limited
            blocked_a = client.get(
                "/api/v1/me/quota",
                headers={"X-Forwarded-For": "198.51.100.10, testclient"},
            )
            assert blocked_a.status_code == 429

            # Client B behind the same trusted proxy still succeeds
            ok_b = client.get(
                "/api/v1/me/quota",
                headers={"X-Forwarded-For": "198.51.100.20, testclient"},
            )
            assert ok_b.status_code == 200


@pytest.mark.unit
class TestMigrationSQLSecurityInvariants:
    def test_migration_enforces_rls_privileges_utc_and_advisory_locks(self) -> None:
        from pathlib import Path

        sql = Path(
            "supabase/migrations/20261129000000_create_quota_tables.sql"
        ).read_text(encoding="utf-8")

        assert "ENABLE ROW LEVEL SECURITY" in sql
        assert "REVOKE ALL ON TABLE public.registered_daily_quotas FROM PUBLIC, anon, authenticated" in sql
        assert "REVOKE ALL ON TABLE public.guest_daily_quotas FROM PUBLIC, anon, authenticated" in sql
        assert "REVOKE ALL ON TABLE public.guest_ip_daily_quotas FROM PUBLIC, anon, authenticated" in sql
        assert "REVOKE ALL ON FUNCTION public.consume_guest_quota" in sql
        assert "GRANT EXECUTE ON FUNCTION public.consume_guest_quota(TEXT, TEXT, INTEGER, INTEGER) TO service_role" in sql
        assert "SET search_path = pg_catalog, public" in sql
        assert "hashtextextended(" in sql
        assert "'guest:' || p_guest_id" in sql
        assert "'ip:' || p_ip_hash" in sql
        assert "IF v_guest_lock_key < v_ip_lock_key THEN" in sql
        assert "ELSIF v_ip_lock_key < v_guest_lock_key THEN" in sql
        assert "(NOW() AT TIME ZONE 'UTC')::DATE" in sql




@pytest.mark.integration
@pytest.mark.parametrize("role", ["registered", "guest"])
@pytest.mark.parametrize("timeout", [True, False])
def test_failed_generation_refunds_daily_quota(
    role, timeout, mocker, mock_communication_agent, mock_llm
):
    from app.services.gemini_service import GeminiTimeoutError

    sim = InMemoryAtomicPostgresSimulator()
    _patch_httpx_rpc(mocker, sim)
    principal = AuthPrincipal(principal_id="test-refund-user", role=role)
    app.dependency_overrides[get_current_principal] = lambda: principal
    app.dependency_overrides[get_communication_agent] = lambda: mock_communication_agent
    mock_llm.set_failure(GeminiTimeoutError("Timed out") if timeout else RuntimeError("AI failure"))
    payload = {"message": "Please review the meeting agenda.", "platform": "gmail",
               "relationship": "manager"}
    try:
        with TestClient(app) as client:
            failed = client.post("/api/v1/generate-message", json=payload)
            assert failed.status_code == (504 if timeout else 500)
            assert client.get("/api/v1/me/quota").json()["used"] == 0
            assert len(sim.reservations) == 1
            assert next(iter(sim.reservations.values()))["state"] == "refunded"
            if role == "guest":
                assert list(sim.guest_ip.values()) == [0]
            mock_llm.reset_state()
            assert client.post("/api/v1/generate-message", json=payload).status_code == 200
            assert client.get("/api/v1/me/quota").json()["used"] == 1
            assert sorted(r["state"] for r in sim.reservations.values()) == ["completed", "refunded"]
    finally:
        app.dependency_overrides.pop(get_current_principal, None)
        app.dependency_overrides.pop(get_communication_agent, None)


@pytest.mark.unit
def test_same_refund_repeated_and_concurrent_does_not_decrement_other_charge(mocker):
    sim = InMemoryAtomicPostgresSimulator()
    _patch_httpx_rpc(mocker, sim)
    service = QuotaService()
    principal = AuthPrincipal(principal_id="guest-refund", role="guest")
    first, second = str(uuid4()), str(uuid4())
    service.consume_quota(principal, "192.0.2.10", reservation_id=first)
    service.consume_quota(principal, "192.0.2.10", reservation_id=second)
    service.finish_quota(second, refund=False)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: service.finish_quota(first, refund=True), range(16)))
    assert service.get_quota_status(principal, "192.0.2.10").used == 1
    assert list(sim.guest_ip.values()) == [1]
    with pytest.raises(QuotaServiceUnavailableError):
        service.finish_quota(second, refund=True)
    assert service.get_quota_status(principal, "192.0.2.10").used == 1


@pytest.mark.unit
def test_refund_uses_original_utc_date_and_ip(mocker):
    sim = InMemoryAtomicPostgresSimulator()
    _patch_httpx_rpc(mocker, sim)
    service = QuotaService()
    principal = AuthPrincipal(principal_id="guest-midnight", role="guest")
    reservation_id = str(uuid4())
    sim.current_utc_date = "2026-12-28"
    service.consume_quota(principal, "192.0.2.10", reservation_id=reservation_id)
    sim.current_utc_date = "2026-12-29"
    service.consume_quota(principal, "192.0.2.11", reservation_id=str(uuid4()))
    service.finish_quota(reservation_id, refund=True)
    assert sim.guest[("guest-midnight", "2026-12-28")] == 0
    assert sim.guest[("guest-midnight", "2026-12-29")] == 1
    assert sim.guest_ip[(hash_client_ip("192.0.2.10"), "2026-12-28")] == 0
    assert sim.guest_ip[(hash_client_ip("192.0.2.11"), "2026-12-29")] == 1


@pytest.mark.unit
def test_settlement_retry_is_safe_after_response_loss(mocker):
    service = QuotaService()
    mocked_rpc = mocker.patch.object(service, "_call_rpc", side_effect=[
        QuotaServiceUnavailableError("Timed out"), {"state": "refunded"}
    ])
    reservation_id = str(uuid4())
    service.finish_quota(reservation_id, refund=True)
    assert mocked_rpc.call_count == 2
    assert mocked_rpc.call_args_list[0] == mocked_rpc.call_args_list[1]
