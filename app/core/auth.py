import logging
import threading
import time
from typing import Literal
from uuid import uuid4

# pyrefly: ignore [missing-import]
from fastapi import Depends, HTTPException, Request, status
# pyrefly: ignore [missing-import]
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import httpx
import jwt
from jwt import InvalidTokenError, PyJWKSet
from pydantic import BaseModel

from app.config import settings

logger = logging.getLogger(__name__)

GUEST_COOKIE_NAME = "mp_guest"
GUEST_TOKEN_AUDIENCE = "messagepilot:guest"
GUEST_TOKEN_ALGORITHM = "HS256"
SUPABASE_ALLOWED_ALGORITHMS = ("ES256", "RS256")
JWKS_CACHE_TTL_SECONDS = 3600

bearer_scheme = HTTPBearer(auto_error=False)


class AuthPrincipal(BaseModel):
    """
    Verified caller identity derived exclusively from server-validated tokens.
    """

    principal_id: str
    role: Literal["guest", "registered"]


def _unauthorized(detail: str = "Authentication required.") -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


class JWKSProvider:
    """
    Fetches and caches Supabase JWKS public keys with automatic key-rotation refresh.
    """

    def __init__(self, cache_ttl_seconds: int = JWKS_CACHE_TTL_SECONDS) -> None:
        self._cache_ttl_seconds = cache_ttl_seconds
        self._jwk_set: PyJWKSet | None = None
        self._fetched_at: float = 0.0
        self._lock = threading.Lock()

    def clear_cache(self) -> None:
        with self._lock:
            self._jwk_set = None
            self._fetched_at = 0.0

    def _resolve_jwks_url(self) -> str:
        if settings.SUPABASE_JWKS_URL:
            return settings.SUPABASE_JWKS_URL
        if settings.SUPABASE_URL:
            return f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/.well-known/jwks.json"
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service is not configured.",
        )

    def _fetch_jwks(self) -> PyJWKSet:
        jwks_url = self._resolve_jwks_url()
        try:
            with httpx.Client(timeout=5.0) as client:
                response = client.get(jwks_url)
                response.raise_for_status()
                data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.error("Failed to fetch Supabase JWKS: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Authentication service unavailable.",
            ) from exc

        keys = data.get("keys") if isinstance(data, dict) else None
        if not isinstance(keys, list) or not keys:
            logger.error("Supabase JWKS response contained no signing keys.")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Authentication service unavailable.",
            )

        self._jwk_set = PyJWKSet.from_dict(data)
        self._fetched_at = time.monotonic()
        return self._jwk_set

    @staticmethod
    def _find_key(jwk_set: PyJWKSet | None, kid: str) -> jwt.PyJWK | None:
        if jwk_set is None:
            return None
        for key in jwk_set.keys:
            if key.key_id == kid:
                return key
        return None

    def get_signing_key(self, kid: str) -> jwt.PyJWK:
        now = time.monotonic()
        jwk_set = self._jwk_set
        is_fresh = jwk_set is not None and (now - self._fetched_at) < self._cache_ttl_seconds

        # Lock-free fast path for valid cached keys
        if is_fresh:
            cached_key = self._find_key(jwk_set, kid)
            if cached_key is not None:
                return cached_key

        with self._lock:
            # Re-check after acquiring lock in case another thread already refreshed
            now = time.monotonic()
            jwk_set = self._jwk_set
            is_fresh = (
                jwk_set is not None
                and (now - self._fetched_at) < self._cache_ttl_seconds
            )
            if is_fresh:
                cached_key = self._find_key(jwk_set, kid)
                if cached_key is not None:
                    return cached_key

            # Either cache is missing/expired or kid rotated; fetch once under lock
            jwk_set = self._fetch_jwks()
            refreshed_key = self._find_key(jwk_set, kid)
            if refreshed_key is not None:
                return refreshed_key

        raise _unauthorized("Invalid authentication token.")


jwks_provider = JWKSProvider()


def verify_supabase_jwt(token: str) -> AuthPrincipal:
    """
    Verify a Supabase access JWT using JWKS signature, algorithm, issuer, audience, and expiry.
    """
    if not token or not token.strip():
        raise _unauthorized("Invalid authentication token.")

    try:
        header = jwt.get_unverified_header(token)
    except InvalidTokenError as exc:
        raise _unauthorized("Invalid authentication token.") from exc

    alg = header.get("alg")
    kid = header.get("kid")
    if alg not in SUPABASE_ALLOWED_ALGORITHMS or not kid:
        raise _unauthorized("Invalid authentication token.")

    signing_key = jwks_provider.get_signing_key(kid)

    issuer = settings.SUPABASE_JWT_ISSUER or (
        f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1"
        if settings.SUPABASE_URL
        else ""
    )
    if not issuer:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service is not configured.",
        )

    try:
        claims = jwt.decode(
            token,
            key=signing_key.key,
            algorithms=list(SUPABASE_ALLOWED_ALGORITHMS),
            audience=settings.SUPABASE_JWT_AUDIENCE,
            issuer=issuer,
            options={"require": ["exp", "sub"]},
        )
    except InvalidTokenError as exc:
        raise _unauthorized("Invalid or expired authentication token.") from exc

    if claims.get("token_type") == "guest":
        raise _unauthorized("Invalid authentication token.")

    if claims.get("is_anonymous") is True:
        raise _unauthorized("Anonymous accounts are not permitted.")

    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject.strip():
        raise _unauthorized("Invalid authentication token.")

    return AuthPrincipal(principal_id=subject, role="registered")


def _get_guest_secret() -> str:
    secret = (
        settings.GUEST_TOKEN_SECRET.get_secret_value()
        if settings.GUEST_TOKEN_SECRET
        else ""
    )
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Guest authentication is not configured.",
        )
    return secret


def create_guest_token(guest_id: str | None = None) -> tuple[str, str, int]:
    """
    Issue a short-lived HS256-signed guest session JWT.
    Returns (token, guest_id, ttl_seconds).
    """
    secret = _get_guest_secret()
    resolved_guest_id = guest_id or str(uuid4())
    now = int(time.time())
    ttl = settings.GUEST_TOKEN_TTL_SECONDS

    payload = {
        "sub": resolved_guest_id,
        "iat": now,
        "exp": now + ttl,
        "aud": GUEST_TOKEN_AUDIENCE,
        "token_type": "guest",
    }
    token = jwt.encode(payload, secret, algorithm=GUEST_TOKEN_ALGORITHM)
    return token, resolved_guest_id, ttl


def verify_guest_token(token: str) -> AuthPrincipal:
    """
    Verify a signed guest session JWT.
    """
    if not token or not token.strip():
        raise _unauthorized("Invalid guest session.")

    secret = _get_guest_secret()
    try:
        claims = jwt.decode(
            token,
            key=secret,
            algorithms=[GUEST_TOKEN_ALGORITHM],
            audience=GUEST_TOKEN_AUDIENCE,
            options={"require": ["exp", "iat", "sub"]},
        )
    except InvalidTokenError as exc:
        raise _unauthorized("Invalid or expired guest session.") from exc

    if claims.get("token_type") != "guest":
        raise _unauthorized("Invalid guest session.")

    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject.strip():
        raise _unauthorized("Invalid guest session.")

    return AuthPrincipal(principal_id=subject, role="guest")


def get_current_principal(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> AuthPrincipal:
    """
    Resolve the caller to a verified registered-user or guest principal.
    Bearer token takes precedence over guest cookie when provided.
    """
    if credentials is not None:
        if credentials.scheme.lower() != "bearer" or not credentials.credentials:
            raise _unauthorized("Invalid authentication scheme.")
        return verify_supabase_jwt(credentials.credentials)

    auth_header = request.headers.get("authorization")
    if auth_header is not None:
        raise _unauthorized("Invalid authorization header.")

    guest_token = request.cookies.get(GUEST_COOKIE_NAME)
    if guest_token:
        return verify_guest_token(guest_token)

    raise _unauthorized("Authentication required.")


def require_registered_user(
    principal: AuthPrincipal = Depends(get_current_principal),
) -> AuthPrincipal:
    """
    Restrict an endpoint to verified registered users only.
    """
    if principal.role != "registered":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Registered user account required.",
        )
    return principal
