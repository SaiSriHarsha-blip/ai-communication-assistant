"""
Offline unit and integration tests for MessagePilot hybrid authentication
(Supabase JWKS JWT verification, signed guest tokens, Turnstile verification,
and unified principal resolution).
"""

import json
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
import httpx
import jwt
from jwt.algorithms import RSAAlgorithm
from pydantic import SecretStr
import pytest

from app.api.auth import TURNSTILE_SITEVERIFY_URL
from app.config import Settings, settings
from app.core.auth import (
    GUEST_COOKIE_NAME,
    GUEST_TOKEN_AUDIENCE,
    AuthPrincipal,
    create_guest_token,
    get_current_principal,
    jwks_provider,
    require_registered_user,
    verify_guest_token,
    verify_supabase_jwt,
)
from app.main import app


# ---------------------------------------------------------------------------
# Ephemeral Test RSA Keypair & JWKS Fixtures (Offline)
# ---------------------------------------------------------------------------


def _generate_rsa_jwk(kid: str) -> tuple[Any, dict[str, Any]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    public_jwk["kid"] = kid
    public_jwk["use"] = "sig"
    public_jwk["alg"] = "RS256"
    return private_key, public_jwk


@pytest.fixture
def rsa_keys() -> dict[str, Any]:
    priv1, pub1 = _generate_rsa_jwk("key-1")
    priv2, pub2 = _generate_rsa_jwk("key-2")
    return {
        "key-1": {"private": priv1, "jwk": pub1},
        "key-2": {"private": priv2, "jwk": pub2},
    }


@pytest.fixture(autouse=True)
def auth_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    jwks_provider.clear_cache()
    monkeypatch.setattr(settings, "SUPABASE_URL", "https://demo.supabase.co")
    monkeypatch.setattr(
        settings,
        "SUPABASE_JWKS_URL",
        "https://demo.supabase.co/auth/v1/.well-known/jwks.json",
    )
    monkeypatch.setattr(
        settings, "SUPABASE_JWT_ISSUER", "https://demo.supabase.co/auth/v1"
    )
    monkeypatch.setattr(settings, "SUPABASE_JWT_AUDIENCE", "authenticated")
    monkeypatch.setattr(
        settings, "TURNSTILE_SECRET_KEY", SecretStr("test-turnstile-secret")
    )
    monkeypatch.setattr(
        settings,
        "GUEST_TOKEN_SECRET",
        SecretStr("test-guest-secret-at-least-32-bytes-long"),
    )
    monkeypatch.setattr(settings, "GUEST_TOKEN_TTL_SECONDS", 3600)
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")


def _build_supabase_token(
    private_key: Any,
    kid: str = "key-1",
    sub: str = "user-uuid-123",
    iss: str = "https://demo.supabase.co/auth/v1",
    aud: str = "authenticated",
    exp_offset: int = 300,
    extra_claims: dict[str, Any] | None = None,
) -> str:
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": sub,
        "iss": iss,
        "aud": aud,
        "iat": now,
        "exp": now + exp_offset,
    }
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(
        payload,
        private_key,
        algorithm="RS256",
        headers={"kid": kid},
    )


def _mock_jwks_http(mocker: Any, keys: list[dict[str, Any]]) -> MagicMock:
    mock_response = MagicMock()
    mock_response.raise_for_status.return_value = None
    mock_response.json.return_value = {"keys": keys}

    mock_client = MagicMock()
    mock_client.get.return_value = mock_response
    mock_client.__enter__.return_value = mock_client
    mock_client.__exit__.return_value = None

    return mocker.patch("app.core.auth.httpx.Client", return_value=mock_client)


# ---------------------------------------------------------------------------
# A. Supabase JWT Verification Tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestSupabaseJWTVerification:
    def test_valid_supabase_jwt_returns_registered_principal(
        self, rsa_keys: dict[str, Any], mocker: Any
    ) -> None:
        _mock_jwks_http(mocker, [rsa_keys["key-1"]["jwk"]])
        token = _build_supabase_token(rsa_keys["key-1"]["private"])

        principal = verify_supabase_jwt(token)

        assert principal == AuthPrincipal(
            principal_id="user-uuid-123", role="registered"
        )

    def test_expired_supabase_jwt_rejected(
        self, rsa_keys: dict[str, Any], mocker: Any
    ) -> None:
        _mock_jwks_http(mocker, [rsa_keys["key-1"]["jwk"]])
        token = _build_supabase_token(rsa_keys["key-1"]["private"], exp_offset=-60)

        with pytest.raises(HTTPException) as exc:
            verify_supabase_jwt(token)

        assert exc.value.status_code == 401

    def test_invalid_signature_rejected(
        self, rsa_keys: dict[str, Any], mocker: Any
    ) -> None:
        _mock_jwks_http(mocker, [rsa_keys["key-1"]["jwk"]])
        # Signed with key-2 private key, but claims kid=key-1
        token = _build_supabase_token(rsa_keys["key-2"]["private"], kid="key-1")

        with pytest.raises(HTTPException) as exc:
            verify_supabase_jwt(token)

        assert exc.value.status_code == 401

    def test_invalid_issuer_rejected(
        self, rsa_keys: dict[str, Any], mocker: Any
    ) -> None:
        _mock_jwks_http(mocker, [rsa_keys["key-1"]["jwk"]])
        token = _build_supabase_token(
            rsa_keys["key-1"]["private"], iss="https://evil.example.com/auth/v1"
        )

        with pytest.raises(HTTPException) as exc:
            verify_supabase_jwt(token)

        assert exc.value.status_code == 401

    def test_invalid_audience_rejected(
        self, rsa_keys: dict[str, Any], mocker: Any
    ) -> None:
        _mock_jwks_http(mocker, [rsa_keys["key-1"]["jwk"]])
        token = _build_supabase_token(
            rsa_keys["key-1"]["private"], aud="wrong-audience"
        )

        with pytest.raises(HTTPException) as exc:
            verify_supabase_jwt(token)

        assert exc.value.status_code == 401

    def test_unknown_signing_key_rejected_after_refresh(
        self, rsa_keys: dict[str, Any], mocker: Any
    ) -> None:
        _mock_jwks_http(mocker, [rsa_keys["key-1"]["jwk"]])
        token = _build_supabase_token(rsa_keys["key-2"]["private"], kid="unknown-kid")

        with pytest.raises(HTTPException) as exc:
            verify_supabase_jwt(token)

        assert exc.value.status_code == 401

    def test_key_rotation_refreshes_jwks_and_succeeds(
        self, rsa_keys: dict[str, Any], mocker: Any
    ) -> None:
        first_resp = MagicMock()
        first_resp.raise_for_status.return_value = None
        first_resp.json.return_value = {"keys": [rsa_keys["key-1"]["jwk"]]}

        second_resp = MagicMock()
        second_resp.raise_for_status.return_value = None
        second_resp.json.return_value = {"keys": [rsa_keys["key-2"]["jwk"]]}

        mock_client = MagicMock()
        mock_client.get.side_effect = [first_resp, second_resp]
        mock_client.__enter__.return_value = mock_client
        mock_client.__exit__.return_value = None
        mocker.patch("app.core.auth.httpx.Client", return_value=mock_client)

        # Warm cache with key-1, then verify token signed with rotated key-2
        token1 = _build_supabase_token(rsa_keys["key-1"]["private"], kid="key-1")
        assert verify_supabase_jwt(token1).principal_id == "user-uuid-123"

        token2 = _build_supabase_token(rsa_keys["key-2"]["private"], kid="key-2")
        assert verify_supabase_jwt(token2).principal_id == "user-uuid-123"
        assert mock_client.get.call_count == 2

    def test_jwks_retrieval_failure_returns_503(
        self, rsa_keys: dict[str, Any], mocker: Any
    ) -> None:
        mock_client = MagicMock()
        mock_client.get.side_effect = httpx.ConnectError("JWKS unreachable")
        mock_client.__enter__.return_value = mock_client
        mock_client.__exit__.return_value = None
        mocker.patch("app.core.auth.httpx.Client", return_value=mock_client)

        token = _build_supabase_token(rsa_keys["key-1"]["private"])

        with pytest.raises(HTTPException) as exc:
            verify_supabase_jwt(token)

        assert exc.value.status_code == 503

    def test_concurrent_key_rotation_fetches_jwks_once(
        self, rsa_keys: dict[str, Any], mocker: Any
    ) -> None:
        from concurrent.futures import ThreadPoolExecutor
        import threading
        import time

        from app.core.auth import jwks_provider

        first_resp = MagicMock()
        first_resp.raise_for_status.return_value = None
        first_resp.json.return_value = {"keys": [rsa_keys["key-1"]["jwk"]]}

        second_resp = MagicMock()
        second_resp.raise_for_status.return_value = None
        second_resp.json.return_value = {"keys": [rsa_keys["key-2"]["jwk"]]}

        fetch_calls = 0

        def slow_get(_url: str) -> MagicMock:
            nonlocal fetch_calls
            fetch_calls += 1
            if fetch_calls == 1:
                return first_resp
            time.sleep(0.05)
            return second_resp

        mock_client = MagicMock()
        mock_client.get.side_effect = slow_get
        mock_client.__enter__.return_value = mock_client
        mock_client.__exit__.return_value = None
        mocker.patch("app.core.auth.httpx.Client", return_value=mock_client)

        # Warm cache with key-1
        token1 = _build_supabase_token(rsa_keys["key-1"]["private"], kid="key-1")
        assert verify_supabase_jwt(token1).principal_id == "user-uuid-123"

        # 6 concurrent threads see rotated key-2 simultaneously; only 1 HTTP fetch occurs
        token2 = _build_supabase_token(rsa_keys["key-2"]["private"], kid="key-2")
        barrier = threading.Barrier(6)

        def _verify() -> str:
            barrier.wait(timeout=5)
            return verify_supabase_jwt(token2).principal_id

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: _verify(), range(6)))

        assert results == ["user-uuid-123"] * 6
        assert fetch_calls == 2
        assert jwks_provider.get_signing_key("key-2").key_id == "key-2"
        # Subsequent cached lookup does not trigger another fetch
        assert fetch_calls == 2

    def test_jwks_empty_keys_returns_503(
        self, rsa_keys: dict[str, Any], mocker: Any
    ) -> None:
        _mock_jwks_http(mocker, [])
        token = _build_supabase_token(rsa_keys["key-1"]["private"])

        with pytest.raises(HTTPException) as exc:
            verify_supabase_jwt(token)

        assert exc.value.status_code == 503

    def test_guest_token_rejected_as_registered_user_token(self) -> None:
        guest_token, _, _ = create_guest_token("guest-123")

        with pytest.raises(HTTPException) as exc:
            verify_supabase_jwt(guest_token)

        assert exc.value.status_code == 401

    def test_supabase_anonymous_user_rejected(
        self, rsa_keys: dict[str, Any], mocker: Any
    ) -> None:
        _mock_jwks_http(mocker, [rsa_keys["key-1"]["jwk"]])
        token = _build_supabase_token(
            rsa_keys["key-1"]["private"],
            extra_claims={"is_anonymous": True},
        )

        with pytest.raises(HTTPException) as exc:
            verify_supabase_jwt(token)

        assert exc.value.status_code == 401

    def test_empty_supabase_token_rejected(self) -> None:
        with pytest.raises(HTTPException) as exc:
            verify_supabase_jwt("   ")

        assert exc.value.status_code == 401


# ---------------------------------------------------------------------------
# B. Guest Token Security Tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestGuestTokenSecurity:
    def test_valid_guest_token_verified(self) -> None:
        token, guest_id, ttl = create_guest_token()
        assert ttl == 3600

        principal = verify_guest_token(token)
        assert principal == AuthPrincipal(principal_id=guest_id, role="guest")

    def test_expired_guest_token_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "GUEST_TOKEN_TTL_SECONDS", -10)
        token, _, _ = create_guest_token("guest-expired")

        with pytest.raises(HTTPException) as exc:
            verify_guest_token(token)

        assert exc.value.status_code == 401

    def test_invalid_guest_token_signature_rejected(self) -> None:
        now = int(time.time())
        tampered = jwt.encode(
            {
                "sub": "guest-1",
                "iat": now,
                "exp": now + 300,
                "aud": GUEST_TOKEN_AUDIENCE,
                "token_type": "guest",
            },
            "wrong-secret-key-at-least-32-bytes-long",
            algorithm="HS256",
        )

        with pytest.raises(HTTPException) as exc:
            verify_guest_token(tampered)

        assert exc.value.status_code == 401

    def test_guest_token_missing_token_type_rejected(self) -> None:
        now = int(time.time())
        token = jwt.encode(
            {
                "sub": "guest-1",
                "iat": now,
                "exp": now + 300,
                "aud": GUEST_TOKEN_AUDIENCE,
            },
            settings.GUEST_TOKEN_SECRET.get_secret_value(),
            algorithm="HS256",
        )

        with pytest.raises(HTTPException) as exc:
            verify_guest_token(token)

        assert exc.value.status_code == 401


# ---------------------------------------------------------------------------
# C. Turnstile Guest Session Endpoint Tests
# ---------------------------------------------------------------------------


def _mock_async_turnstile(mocker: Any, side_effect_or_json: Any) -> MagicMock:
    mock_client = AsyncMock()
    if isinstance(side_effect_or_json, Exception):
        mock_client.post.side_effect = side_effect_or_json
    else:
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = side_effect_or_json
        mock_client.post.return_value = mock_resp

    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = None
    mocker.patch("app.api.auth.httpx.AsyncClient", return_value=mock_client)
    return mock_client


@pytest.mark.integration
class TestGuestSessionEndpoint:
    def test_successful_turnstile_issues_httponly_cookie(
        self, mocker: Any
    ) -> None:
        mock_client = _mock_async_turnstile(
            mocker,
            {
                "success": True,
                "hostname": "localhost",
                "action": "guest_session",
            },
        )

        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/auth/guest-session",
                json={"turnstile_token": "valid-cf-token"},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["authenticated"] is True
        assert data["role"] == "guest"
        assert data["guest_id"]
        assert data["expires_in"] == 3600

        set_cookie = resp.headers.get("set-cookie", "")
        assert f"{GUEST_COOKIE_NAME}=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=lax" in set_cookie
        assert "Path=/" in set_cookie
        assert "Secure" not in set_cookie

        mock_client.post.assert_called_once()
        assert mock_client.post.call_args.args[0] == TURNSTILE_SITEVERIFY_URL

    def test_production_environment_sets_secure_cookie(
        self, monkeypatch: pytest.MonkeyPatch, mocker: Any
    ) -> None:
        monkeypatch.setattr(settings, "ENVIRONMENT", "production")
        _mock_async_turnstile(
            mocker,
            {
                "success": True,
                "hostname": "localhost",
                "action": "guest_session",
            },
        )

        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/auth/guest-session",
                json={"turnstile_token": "valid-cf-token"},
            )

        assert resp.status_code == 200
        set_cookie = resp.headers.get("set-cookie", "")
        assert "HttpOnly" in set_cookie
        assert "Secure" in set_cookie
        assert "SameSite=lax" in set_cookie

    def test_rejected_turnstile_returns_403_and_no_cookie(
        self, mocker: Any
    ) -> None:
        _mock_async_turnstile(
            mocker, {"success": False, "error-codes": ["invalid-input-response"]}
        )

        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/auth/guest-session",
                json={"turnstile_token": "bad-cf-token"},
            )

        assert resp.status_code == 403
        assert GUEST_COOKIE_NAME not in resp.headers.get("set-cookie", "")

    def test_turnstile_timeout_returns_503(self, mocker: Any) -> None:
        _mock_async_turnstile(
            mocker, httpx.ReadTimeout("Turnstile timed out")
        )

        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/auth/guest-session",
                json={"turnstile_token": "valid-cf-token"},
            )

        assert resp.status_code == 503
        assert GUEST_COOKIE_NAME not in resp.headers.get("set-cookie", "")

    def test_turnstile_hostname_mismatch_returns_403(self, mocker: Any) -> None:
        _mock_async_turnstile(
            mocker,
            {
                "success": True,
                "hostname": "evil.example.com",
                "action": "guest_session",
            },
        )

        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/auth/guest-session",
                json={"turnstile_token": "valid-cf-token"},
            )

        assert resp.status_code == 403
        assert GUEST_COOKIE_NAME not in resp.headers.get("set-cookie", "")

    def test_turnstile_action_mismatch_returns_403(self, mocker: Any) -> None:
        _mock_async_turnstile(
            mocker,
            {
                "success": True,
                "hostname": "localhost",
                "action": "other_action",
            },
        )

        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/auth/guest-session",
                json={"turnstile_token": "valid-cf-token"},
            )

        assert resp.status_code == 403
        assert GUEST_COOKIE_NAME not in resp.headers.get("set-cookie", "")

    def test_turnstile_http_error_returns_503(self, mocker: Any) -> None:
        _mock_async_turnstile(
            mocker, httpx.ConnectError("Cloudflare unreachable")
        )

        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/auth/guest-session",
                json={"turnstile_token": "valid-cf-token"},
            )

        assert resp.status_code == 503

    def test_turnstile_unconfigured_returns_503(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "TURNSTILE_SECRET_KEY", SecretStr(""))

        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/auth/guest-session",
                json={"turnstile_token": "valid-cf-token"},
            )

        assert resp.status_code == 503

    def test_turnstile_receives_trusted_forwarded_remote_ip(
        self, monkeypatch: pytest.MonkeyPatch, mocker: Any
    ) -> None:
        # TestClient uses client host "testclient" by default; trust it for this test
        monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "testclient")
        mock_client = _mock_async_turnstile(
            mocker,
            {
                "success": True,
                "hostname": "localhost",
                "action": "guest_session",
            },
        )

        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/auth/guest-session",
                headers={"X-Forwarded-For": "203.0.113.88, testclient"},
                json={"turnstile_token": "valid-cf-token"},
            )

        assert resp.status_code == 200
        sent_data = mock_client.post.call_args.kwargs["data"]
        assert sent_data["remoteip"] == "203.0.113.88"

    def test_turnstile_ignores_spoofed_forwarded_ip_from_untrusted_proxy(
        self, monkeypatch: pytest.MonkeyPatch, mocker: Any
    ) -> None:
        monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "10.0.0.1")
        mock_client = _mock_async_turnstile(
            mocker,
            {
                "success": True,
                "hostname": "localhost",
                "action": "guest_session",
            },
        )

        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/auth/guest-session",
                headers={
                    "X-Forwarded-For": "1.2.3.4",
                    "X-Real-IP": "5.6.7.8",
                },
                json={"turnstile_token": "valid-cf-token"},
            )

        assert resp.status_code == 200
        sent_data = mock_client.post.call_args.kwargs["data"]
        assert sent_data["remoteip"] == "testclient"

    def test_turnstile_omits_remoteip_when_client_ip_unknown(
        self, monkeypatch: pytest.MonkeyPatch, mocker: Any
    ) -> None:
        monkeypatch.setattr("app.api.auth.resolve_client_ip", lambda _req: "unknown")
        mock_client = _mock_async_turnstile(
            mocker,
            {
                "success": True,
                "hostname": "localhost",
                "action": "guest_session",
            },
        )

        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/auth/guest-session",
                json={"turnstile_token": "valid-cf-token"},
            )

        assert resp.status_code == 200
        sent_data = mock_client.post.call_args.kwargs["data"]
        assert "remoteip" not in sent_data


# ---------------------------------------------------------------------------
# D. Principal Resolution & Authorization Dependency Tests
# ---------------------------------------------------------------------------


def _create_principal_test_app() -> FastAPI:
    test_app = FastAPI()

    @test_app.get("/principal")
    def read_principal(
        principal: AuthPrincipal = Depends(get_current_principal),
    ) -> dict[str, str]:
        return {"principal_id": principal.principal_id, "role": principal.role}

    @test_app.get("/registered-only")
    def read_registered(
        principal: AuthPrincipal = Depends(require_registered_user),
    ) -> dict[str, str]:
        return {"principal_id": principal.principal_id, "role": principal.role}

    return test_app


@pytest.mark.integration
class TestPrincipalResolution:
    def test_missing_credentials_returns_401(self) -> None:
        with TestClient(_create_principal_test_app()) as client:
            resp = client.get("/principal")

        assert resp.status_code == 401
        assert resp.headers.get("www-authenticate") == "Bearer"

    def test_malformed_authorization_header_returns_401(self) -> None:
        with TestClient(_create_principal_test_app()) as client:
            resp = client.get(
                "/principal", headers={"Authorization": "Basic dXNlcjpwYXNz"}
            )
            assert resp.status_code == 401

            resp2 = client.get(
                "/principal", headers={"Authorization": "Bearer not-a-jwt"}
            )
            assert resp2.status_code == 401

    def test_guest_cookie_resolves_guest_principal_and_blocked_from_registered(
        self,
    ) -> None:
        guest_token, guest_id, _ = create_guest_token("guest-abc")

        with TestClient(_create_principal_test_app()) as client:
            client.cookies.set(GUEST_COOKIE_NAME, guest_token)
            resp = client.get("/principal")
            assert resp.status_code == 200
            assert resp.json() == {"principal_id": guest_id, "role": "guest"}

            reg_resp = client.get("/registered-only")
            assert reg_resp.status_code == 403

    def test_registered_bearer_resolves_registered_principal(
        self, rsa_keys: dict[str, Any], mocker: Any
    ) -> None:
        _mock_jwks_http(mocker, [rsa_keys["key-1"]["jwk"]])
        token = _build_supabase_token(
            rsa_keys["key-1"]["private"], sub="registered-user-42"
        )

        with TestClient(_create_principal_test_app()) as client:
            resp = client.get(
                "/registered-only",
                headers={"Authorization": f"Bearer {token}"},
            )

        assert resp.status_code == 200
        assert resp.json() == {
            "principal_id": "registered-user-42",
            "role": "registered",
        }

    def test_invalid_bearer_does_not_fall_back_to_guest_cookie(self) -> None:
        guest_token, _, _ = create_guest_token("guest-fallback-test")

        with TestClient(_create_principal_test_app()) as client:
            client.cookies.set(GUEST_COOKIE_NAME, guest_token)
            resp = client.get(
                "/principal",
                headers={"Authorization": "Bearer invalid-token"},
            )

        assert resp.status_code == 401


@pytest.mark.unit
class TestProductionConfigurationValidation:
    def test_production_rejects_missing_gemini_api_key(self) -> None:
        cfg = Settings(
            ENVIRONMENT="production",
            GEMINI_API_KEY=SecretStr(""),
            GUEST_TOKEN_SECRET=SecretStr("9f86d081884c7d659a2feaa0c55ad015" * 2),
            IP_HASH_SECRET=SecretStr("4b227777d4dd1fc61c6f884f48641d02" * 2),
            TURNSTILE_SECRET_KEY=SecretStr("0x4AAAAAArealTurnstileSecret"),
            SUPABASE_URL="https://demo.supabase.co",
            SUPABASE_SECRET_KEY=SecretStr("sb_secret_test_prod_key_1234567890"),
            TURNSTILE_ALLOWED_HOSTNAMES="app.example.com",
        )
        with pytest.raises(ValueError, match="GEMINI_API_KEY"):
            cfg.validate_production_security()

    def test_production_rejects_placeholder_gemini_api_key(self) -> None:
        placeholder_val = "your_gemini_api_key_here_placeholder"
        cfg = Settings(
            ENVIRONMENT="production",
            GEMINI_API_KEY=SecretStr(placeholder_val),
            GUEST_TOKEN_SECRET=SecretStr("9f86d081884c7d659a2feaa0c55ad015" * 2),
            IP_HASH_SECRET=SecretStr("4b227777d4dd1fc61c6f884f48641d02" * 2),
            TURNSTILE_SECRET_KEY=SecretStr("0x4AAAAAArealTurnstileSecret"),
            SUPABASE_URL="https://demo.supabase.co",
            SUPABASE_SECRET_KEY=SecretStr("sb_secret_test_prod_key_1234567890"),
            TURNSTILE_ALLOWED_HOSTNAMES="app.example.com",
        )
        with pytest.raises(ValueError, match="GEMINI_API_KEY") as exc_info:
            cfg.validate_production_security()
        assert placeholder_val not in str(exc_info.value)

    def test_production_rejects_short_gemini_api_key(self) -> None:
        short_val = "AIzaShortKey123"
        cfg = Settings(
            ENVIRONMENT="production",
            GEMINI_API_KEY=SecretStr(short_val),
            GUEST_TOKEN_SECRET=SecretStr("9f86d081884c7d659a2feaa0c55ad015" * 2),
            IP_HASH_SECRET=SecretStr("4b227777d4dd1fc61c6f884f48641d02" * 2),
            TURNSTILE_SECRET_KEY=SecretStr("0x4AAAAAArealTurnstileSecret"),
            SUPABASE_URL="https://demo.supabase.co",
            SUPABASE_SECRET_KEY=SecretStr("sb_secret_test_prod_key_1234567890"),
            TURNSTILE_ALLOWED_HOSTNAMES="app.example.com",
        )
        with pytest.raises(ValueError, match="GEMINI_API_KEY") as exc_info:
            cfg.validate_production_security()
        assert short_val not in str(exc_info.value)

    def test_development_allows_missing_gemini_api_key(self) -> None:
        cfg = Settings(
            ENVIRONMENT="development",
            GEMINI_API_KEY=SecretStr(""),
        )
        cfg.validate_production_security()

    def test_production_rejects_placeholder_guest_secret(self) -> None:
        cfg = Settings(
            ENVIRONMENT="production",
            GEMINI_API_KEY=SecretStr("AIzaSyDummyProductionTestKey1234567890"),
            GUEST_TOKEN_SECRET=SecretStr("replace_with_64_char_random_hex_secret"),
            TURNSTILE_SECRET_KEY=SecretStr("real-turnstile-secret-123"),
            SUPABASE_URL="https://demo.supabase.co",
        )
        with pytest.raises(ValueError, match="GUEST_TOKEN_SECRET"):
            cfg.validate_production_security()

    def test_production_rejects_missing_turnstile_secret(self) -> None:
        cfg = Settings(
            ENVIRONMENT="production",
            GEMINI_API_KEY=SecretStr("AIzaSyDummyProductionTestKey1234567890"),
            GUEST_TOKEN_SECRET=SecretStr("a" * 64),
            TURNSTILE_SECRET_KEY=SecretStr(""),
            SUPABASE_URL="https://demo.supabase.co",
        )
        with pytest.raises(ValueError, match="TURNSTILE_SECRET_KEY"):
            cfg.validate_production_security()

    def test_production_rejects_missing_supabase_url(self) -> None:
        cfg = Settings(
            ENVIRONMENT="production",
            GEMINI_API_KEY=SecretStr("AIzaSyDummyProductionTestKey1234567890"),
            GUEST_TOKEN_SECRET=SecretStr("a" * 64),
            TURNSTILE_SECRET_KEY=SecretStr("real-turnstile-secret-123"),
            SUPABASE_URL="",
            SUPABASE_JWKS_URL="",
        )
        with pytest.raises(ValueError, match="SUPABASE_URL"):
            cfg.validate_production_security()

    def test_production_passes_with_valid_configuration(self) -> None:
        cfg = Settings(
            ENVIRONMENT="production",
            GEMINI_API_KEY=SecretStr("AIzaSyDummyProductionTestKey1234567890"),
            GUEST_TOKEN_SECRET=SecretStr("9f86d081884c7d659a2feaa0c55ad015" * 2),
            IP_HASH_SECRET=SecretStr("4b227777d4dd1fc61c6f884f48641d02" * 2),
            TURNSTILE_SECRET_KEY=SecretStr("0x4AAAAAArealTurnstileSecret"),
            SUPABASE_URL="https://demo.supabase.co",
            SUPABASE_SECRET_KEY=SecretStr("sb_secret_test_prod_key_1234567890"),
            TURNSTILE_ALLOWED_HOSTNAMES="app.example.com",
        )
        cfg.validate_production_security()
