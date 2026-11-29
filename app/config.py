from functools import lru_cache
from typing import List, Union
# pyrefly: ignore [missing-import]
from pydantic import Field, SecretStr, field_validator
# pyrefly: ignore [missing-import]
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    Centralized application configuration managed via pydantic-settings.
    """
    GEMINI_API_KEY: SecretStr = Field(
        default=SecretStr(""),
        description="Google Gemini API Key",
    )
    GEMINI_MODEL: str = Field(
        default="gemini-2.5-flash",
        description="Gemini model name to use for generation",
    )
    GEMINI_TIMEOUT_SECONDS: float = Field(
        default=30.0,
        gt=0.0,
        le=120.0,
        description="HTTP timeout in seconds for Gemini API requests",
    )
    FRONTEND_URL: str = Field(
        default="http://localhost:3000",
        description="Primary frontend URL",
    )
    ALLOWED_ORIGINS: List[str] = Field(
        default=[
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "https://ai-communication-assistant-sri-harsha.vercel.app",
        ],
        description="Allowed CORS origins",
    )
    ENVIRONMENT: str = Field(
        default="development",
        description="Deployment environment (development, staging, production)",
    )
    LOG_LEVEL: str = Field(
        default="INFO",
        description="Logging level",
    )
    RATE_LIMIT: str = Field(
        default="10/minute",
        description="Default endpoint rate limit",
    )
    QUOTA_RATE_LIMIT: str = Field(
        default="30/minute",
        description="Rate limit for quota status endpoint",
    )

    # Supabase Auth (JWT Verification)
    SUPABASE_URL: str = Field(
        default="",
        description="Supabase project URL",
    )
    SUPABASE_JWKS_URL: str = Field(
        default="",
        description="Supabase JWKS endpoint URL",
    )
    SUPABASE_JWT_ISSUER: str = Field(
        default="",
        description="Expected Supabase JWT issuer",
    )
    SUPABASE_JWT_AUDIENCE: str = Field(
        default="authenticated",
        description="Expected Supabase JWT audience",
    )
    SUPABASE_SECRET_KEY: SecretStr = Field(
        default=SecretStr(""),
        description="Supabase secret API key (sb_secret_...) for server-side quota RPCs",
    )
    SUPABASE_SERVICE_ROLE_KEY: SecretStr = Field(
        default=SecretStr(""),
        description="Legacy Supabase service_role JWT key (fallback if SUPABASE_SECRET_KEY is unset)",
    )

    # IP Hashing & Proxy Trust
    IP_HASH_SECRET: SecretStr = Field(
        default=SecretStr(""),
        description="Dedicated HMAC-SHA256 secret for hashing client IP addresses",
    )
    TRUSTED_PROXY_IPS: str = Field(
        default="",
        description="Comma-separated trusted reverse-proxy IPs allowed to forward client IP",
    )

    # Cloudflare Turnstile
    TURNSTILE_SECRET_KEY: SecretStr = Field(
        default=SecretStr(""),
        description="Cloudflare Turnstile server-side secret key",
    )
    TURNSTILE_ALLOWED_HOSTNAMES: str = Field(
        default="localhost,127.0.0.1",
        description="Comma-separated hostnames accepted from Turnstile Siteverify",
    )
    TURNSTILE_EXPECTED_ACTION: str = Field(
        default="guest_session",
        description="Expected Turnstile widget action for guest sessions",
    )

    # Guest Session Signing
    GUEST_TOKEN_SECRET: SecretStr = Field(
        default=SecretStr(""),
        description="Dedicated HMAC secret for signing guest session JWTs",
    )
    GUEST_TOKEN_TTL_SECONDS: int = Field(
        default=86400,
        description="Guest session token lifetime in seconds",
    )

    # Daily Usage Quotas (for upcoming PostgreSQL quota enforcement)
    GUEST_DAILY_LIMIT: int = Field(
        default=5,
        description="Daily generation limit per guest session",
    )
    GUEST_IP_DAILY_LIMIT: int = Field(
        default=15,
        description="Daily guest generation limit per IP",
    )
    REGISTERED_DAILY_LIMIT: int = Field(
        default=50,
        description="Daily generation limit per registered user",
    )

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @field_validator("ALLOWED_ORIGINS", mode="before")
    @classmethod
    def parse_allowed_origins(cls, value: Union[str, List[str]]) -> List[str]:
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return []
            if value.startswith("[") and value.endswith("]"):
                import json
                try:
                    return json.loads(value)
                except Exception:
                    pass
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return value

    def get_all_allowed_origins(self) -> List[str]:
        """
        Merge ALLOWED_ORIGINS and FRONTEND_URL without duplicates.
        """
        origins = list(self.ALLOWED_ORIGINS)
        if self.FRONTEND_URL and self.FRONTEND_URL not in origins:
            origins.append(self.FRONTEND_URL)
        return origins

    def get_turnstile_allowed_hostnames(self) -> List[str]:
        """
        Parse allowed Turnstile hostnames from comma-separated configuration.
        """
        return [
            host.strip().lower()
            for host in self.TURNSTILE_ALLOWED_HOSTNAMES.split(",")
            if host.strip()
        ]

    def get_trusted_proxy_ips(self) -> List[str]:
        """
        Parse trusted reverse-proxy IP addresses from comma-separated configuration.
        """
        return [
            ip.strip()
            for ip in self.TRUSTED_PROXY_IPS.split(",")
            if ip.strip()
        ]

    def get_supabase_service_key(self) -> str:
        """
        Resolve server-side Supabase secret key with priority:
        1. SUPABASE_SECRET_KEY (modern sb_secret_... format)
        2. SUPABASE_SERVICE_ROLE_KEY (legacy JWT service_role fallback)
        """
        modern_key = (
            self.SUPABASE_SECRET_KEY.get_secret_value().strip()
            if self.SUPABASE_SECRET_KEY
            else ""
        )
        if modern_key:
            return modern_key

        legacy_key = (
            self.SUPABASE_SERVICE_ROLE_KEY.get_secret_value().strip()
            if self.SUPABASE_SERVICE_ROLE_KEY
            else ""
        )
        return legacy_key

    def validate_production_security(self) -> None:
        """
        Fail closed if required secrets are missing or use placeholders in production.
        """
        if self.ENVIRONMENT.lower() != "production":
            return

        placeholder_markers = (
            "your_",
            "replace_with",
            "change_me",
            "placeholder",
            "example",
        )

        def _is_missing_or_placeholder(secret: SecretStr, min_len: int = 1) -> bool:
            val = secret.get_secret_value().strip() if secret else ""
            if len(val) < min_len:
                return True
            lower = val.lower()
            return any(marker in lower for marker in placeholder_markers)

        if _is_missing_or_placeholder(self.GEMINI_API_KEY, min_len=20):
            raise ValueError(
                "GEMINI_API_KEY must be at least 20 characters and non-placeholder in production."
            )
        if _is_missing_or_placeholder(self.GUEST_TOKEN_SECRET, min_len=32):
            raise ValueError(
                "GUEST_TOKEN_SECRET must be at least 32 characters and non-placeholder in production."
            )
        if _is_missing_or_placeholder(self.TURNSTILE_SECRET_KEY, min_len=10):
            raise ValueError(
                "TURNSTILE_SECRET_KEY must be configured with a non-placeholder value in production."
            )
        if not self.SUPABASE_URL.strip() and not self.SUPABASE_JWKS_URL.strip():
            raise ValueError(
                "SUPABASE_URL or SUPABASE_JWKS_URL must be configured in production."
            )
        resolved_supabase_key = self.get_supabase_service_key()
        if _is_missing_or_placeholder(SecretStr(resolved_supabase_key), min_len=20) or not (
            resolved_supabase_key.startswith("sb_secret_")
            or resolved_supabase_key.startswith("eyJ")
        ):
            raise ValueError(
                "SUPABASE_SECRET_KEY (sb_secret_...) or legacy SUPABASE_SERVICE_ROLE_KEY must be configured with a valid non-placeholder value in production."
            )
        if _is_missing_or_placeholder(self.IP_HASH_SECRET, min_len=32):
            raise ValueError(
                "IP_HASH_SECRET must be at least 32 characters and non-placeholder in production."
            )
        if (
            self.IP_HASH_SECRET.get_secret_value().strip()
            == self.GUEST_TOKEN_SECRET.get_secret_value().strip()
        ):
            raise ValueError(
                "IP_HASH_SECRET must be distinct from GUEST_TOKEN_SECRET in production."
            )
        if not self.get_turnstile_allowed_hostnames():
            raise ValueError(
                "TURNSTILE_ALLOWED_HOSTNAMES must not be empty in production."
            )


@lru_cache()
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
