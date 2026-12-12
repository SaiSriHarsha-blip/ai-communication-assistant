"""Tests for production deployment configuration, Next.js rewrites, and startup docs."""

import json
from pathlib import Path
import subprocess

import pytest


def _run_next_config_eval(env_overrides: dict[str, str | None]) -> subprocess.CompletedProcess[str]:
    """Evaluate frontend/next.config.ts in Node.js with controlled env vars."""
    script = """
import { resolveBackendOrigin } from './frontend/next.config.ts';
import nextConfig from './frontend/next.config.ts';

const origin = resolveBackendOrigin(process.env);
const rewrites = await nextConfig.rewrites();
console.log(JSON.stringify({ origin, rewrites }));
"""
    clean_env = {
        "PATH": "",
        "SystemRoot": r"C:\Windows",
    }
    # Preserve PATH from current process so node can locate shared libs if needed
    import os

    clean_env = os.environ.copy()
    for key in ("NODE_ENV", "BACKEND_API_URL", "NEXT_PUBLIC_API_URL"):
        clean_env.pop(key, None)
    for key, val in env_overrides.items():
        if val is not None:
            clean_env[key] = val

    return subprocess.run(
        [
            "node",
            "--experimental-strip-types",
            "--input-type=module",
            "-e",
            script,
        ],
        capture_output=True,
        text=True,
        env=clean_env,
        check=False,
    )


@pytest.mark.unit
class TestNextJsBackendRewriteConfig:
    def test_development_defaults_to_localhost(self) -> None:
        proc = _run_next_config_eval({"NODE_ENV": "development"})
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout.strip())
        assert data["origin"] == "http://127.0.0.1:8000"
        assert data["rewrites"] == [
            {
                "source": "/api/v1/:path*",
                "destination": "http://127.0.0.1:8000/api/v1/:path*",
            }
        ]

    def test_production_rejects_missing_backend_api_url(self) -> None:
        proc = _run_next_config_eval({"NODE_ENV": "production"})
        assert proc.returncode != 0
        assert "BACKEND_API_URL must be configured" in proc.stderr

    def test_production_rejects_http_backend_api_url(self) -> None:
        proc = _run_next_config_eval(
            {
                "NODE_ENV": "production",
                "BACKEND_API_URL": "http://api.example.com",
            }
        )
        assert proc.returncode != 0
        assert "https://" in proc.stderr

    def test_production_rejects_localhost_https_backend_api_url(self) -> None:
        proc = _run_next_config_eval(
            {
                "NODE_ENV": "production",
                "BACKEND_API_URL": "https://127.0.0.1:8000",
            }
        )
        assert proc.returncode != 0
        assert "localhost or loopback" in proc.stderr

    def test_production_accepts_valid_https_backend_api_url(self) -> None:
        proc = _run_next_config_eval(
            {
                "NODE_ENV": "production",
                "BACKEND_API_URL": "https://api.messagepilot.example.com/",
            }
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout.strip())
        assert data["origin"] == "https://api.messagepilot.example.com"
        assert data["rewrites"] == [
            {
                "source": "/api/v1/:path*",
                "destination": "https://api.messagepilot.example.com/api/v1/:path*",
            }
        ]


@pytest.mark.unit
class TestDeploymentStartupAndDocs:
    def test_procfile_contains_single_worker_uvicorn_command(self) -> None:
        procfile = Path("Procfile").read_text(encoding="utf-8").strip()
        assert (
            procfile
            == "web: uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"
        )

    def test_env_example_documents_required_production_variables(self) -> None:
        env_example = Path(".env.example").read_text(encoding="utf-8")
        for var_name in (
            "BACKEND_API_URL",
            "GEMINI_TIMEOUT_SECONDS",
            "TRUSTED_PROXY_IPS",
            "TURNSTILE_ALLOWED_HOSTNAMES",
            "SUPABASE_SECRET_KEY",
            "QUOTA_RATE_LIMIT",
        ):
            assert var_name in env_example

    def test_production_deployment_guide_exists_with_required_sections(self) -> None:
        guide = Path("docs/production-deployment-guide.md").read_text(encoding="utf-8")
        for heading in (
            "Frontend Deployment Requirements",
            "Backend Deployment Requirements",
            "Required Environment Variables",
            "Build and Startup Commands",
            "Supabase Migration Status",
            "Cloudflare Turnstile Production Hostname",
            "Trusted Proxy Configuration",
            "CORS and Same-Origin Rewrite",
            "Health Endpoint Verification",
            "Rollback and Secret-Management Precautions",
        ):
            assert heading in guide

    def test_cleanup_old_quotas_sql_safety_invariants(self) -> None:
        sql = Path("supabase/maintenance/cleanup_old_quotas.sql").read_text(
            encoding="utf-8"
        )
        executable_sql = "\n".join(
            line for line in sql.splitlines() if not line.lstrip().startswith("--")
        )
        upper = executable_sql.upper()
        assert "TRUNCATE" not in upper
        assert "BEGIN;" in upper
        assert "COMMIT;" in upper
        assert "(NOW() AT TIME ZONE 'UTC')::DATE - 30" in upper
        for table_name in (
            "public.registered_daily_quotas",
            "public.guest_daily_quotas",
            "public.guest_ip_daily_quotas",
        ):
            assert f"DELETE FROM {table_name}" in sql
            assert (
                f"DELETE FROM {table_name}\nWHERE quota_date < (NOW() AT TIME ZONE 'UTC')::DATE - 30;"
                in sql
            )

    def test_ci_workflow_includes_backend_frontend_build_and_playwright(self) -> None:
        workflow = Path(".github/workflows/playwright.yml").read_text(
            encoding="utf-8"
        )
        assert "npm ci" in workflow
        assert "npm run lint --prefix frontend" in workflow
        assert "npm run build --prefix frontend" in workflow
        assert "BACKEND_API_URL: https://api.example.com" in workflow
        assert "pytest --cov=app" in workflow
        assert "npx playwright test" in workflow
