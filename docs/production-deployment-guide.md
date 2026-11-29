# MessagePilot — Production Deployment Guide

This guide covers deploying **MessagePilot** (Next.js 15 frontend + FastAPI backend + Supabase Auth/PostgreSQL + Cloudflare Turnstile + Google Gemini) using zero-cost/free-tier compatible infrastructure with no Redis required.

---

## 1. Frontend Deployment Requirements

- **Runtime:** Node.js LTS
- **Framework:** Next.js 15 (`frontend/`)
- **Same-origin API client:** The browser sends requests to relative `/api/v1/*` paths via [api-client.ts](../frontend/src/lib/api-client.ts) (`baseURL: ""`, `withCredentials: true`).
- **Rewrite enforcement:** [next.config.ts](../frontend/next.config.ts) reads `BACKEND_API_URL` at build and server runtime:
  - In production (`NODE_ENV=production`), `BACKEND_API_URL` **must** be set to a valid `https://` URL and cannot point to `localhost`, `127.0.0.1`, or `::1`.
  - In local development, `BACKEND_API_URL` is optional and falls back to `NEXT_PUBLIC_API_URL` or `http://127.0.0.1:8000`.

## 2. Backend Deployment Requirements

- **Runtime:** Python 3.14 (dependencies in [requirements.txt](../requirements.txt))
- **Startup command:** Defined in [Procfile](../Procfile):
  ```text
  web: uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1
  ```
- **Single-worker rationale:** SlowAPI uses in-memory rate-limit counters (`memory://`) to avoid Redis. Running `--workers 1` ensures consistent per-IP rate limiting within a single instance.
- **Fail-closed startup:** When `ENVIRONMENT=production`, `settings.validate_production_security()` in [config.py](../app/config.py) aborts startup if any required secret is missing, too short, or uses a placeholder value, or if `IP_HASH_SECRET == GUEST_TOKEN_SECRET`.

## 3. Required Environment Variables

### Backend Runtime (Secret — Server-Only)
| Variable | Purpose |
| --- | --- |
| `GEMINI_API_KEY` | Google Gemini API key (`>= 20` chars, non-placeholder) |
| `SUPABASE_SECRET_KEY` | Modern `sb_secret_...` key for server-side quota RPCs (or legacy `SUPABASE_SERVICE_ROLE_KEY`) |
| `TURNSTILE_SECRET_KEY` | Cloudflare Turnstile server-side verification key |
| `GUEST_TOKEN_SECRET` | 64-char hex HMAC secret for signing `mp_guest` JWTs |
| `IP_HASH_SECRET` | Separate 64-char hex HMAC secret for hashing client IPs |

### Backend Runtime (Non-Secret)
| Variable | Default / Example |
| --- | --- |
| `ENVIRONMENT` | `production` |
| `LOG_LEVEL` | `INFO` |
| `GEMINI_MODEL` | `gemini-2.5-flash` |
| `GEMINI_TIMEOUT_SECONDS` | `30` |
| `FRONTEND_URL` | `https://your-frontend-domain.example.com` |
| `ALLOWED_ORIGINS` | `https://your-frontend-domain.example.com` |
| `RATE_LIMIT` | `10/minute` |
| `QUOTA_RATE_LIMIT` | `30/minute` |
| `SUPABASE_URL` | `https://<project-ref>.supabase.co` |
| `SUPABASE_JWKS_URL` | `https://<project-ref>.supabase.co/auth/v1/.well-known/jwks.json` |
| `SUPABASE_JWT_ISSUER` | `https://<project-ref>.supabase.co/auth/v1` |
| `SUPABASE_JWT_AUDIENCE` | `authenticated` |
| `TRUSTED_PROXY_IPS` | Exact reverse-proxy IPs from your host (see Section 7) |
| `TURNSTILE_ALLOWED_HOSTNAMES` | `your-frontend-domain.example.com` |
| `TURNSTILE_EXPECTED_ACTION` | `guest_session` |
| `GUEST_TOKEN_TTL_SECONDS` | `86400` |
| `GUEST_DAILY_LIMIT` | `5` |
| `GUEST_IP_DAILY_LIMIT` | `15` |
| `REGISTERED_DAILY_LIMIT` | `50` |

### Frontend Build & Runtime (Server-Only — NOT `NEXT_PUBLIC_`)
| Variable | Purpose |
| --- | --- |
| `BACKEND_API_URL` | Production `https://` URL of the deployed FastAPI service |

### Frontend Public (Browser-Visible — `NEXT_PUBLIC_*`)
| Variable | Purpose |
| --- | --- |
| `NEXT_PUBLIC_SUPABASE_URL` | Supabase project URL |
| `NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY` | Supabase publishable/anon key (never `service_role` or `sb_secret_`) |
| `NEXT_PUBLIC_TURNSTILE_SITE_KEY` | Cloudflare Turnstile public site key |

## 4. Build and Startup Commands

**Frontend:**
```bash
npm ci --prefix frontend
npm run build --prefix frontend
npm run start --prefix frontend
```

**Backend:**
```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1
```

## 5. Supabase Migration Status and Considerations

- Apply [20261129000000_create_quota_tables.sql](../supabase/migrations/20261129000000_create_quota_tables.sql) to the production Supabase PostgreSQL database before routing traffic.
- Verify RLS and grants using [verify_quota_security.sql](../supabase/verification/verify_quota_security.sql) so `PUBLIC`, `anon`, and `authenticated` have zero direct access to quota tables or RPCs.
- Schedule periodic cleanup (e.g., via Supabase `pg_cron`) for rows older than 30 days (`quota_date < (NOW() AT TIME ZONE 'UTC')::DATE - 30`).

## 6. Cloudflare Turnstile Production Hostname Configuration

1. In the Cloudflare Turnstile dashboard, add your production frontend domain (e.g., `your-frontend-domain.example.com`) to the widget's allowed hostnames.
2. Set `TURNSTILE_ALLOWED_HOSTNAMES` on the backend to the exact comma-separated hostnames (no `https://`, paths, or ports).

## 7. Trusted Proxy Configuration Requirements

- `resolve_client_ip()` in [quota_service.py](../app/services/quota_service.py) only reads `X-Forwarded-For` when `request.client.host` is in `TRUSTED_PROXY_IPS`.
- **Never** use `*` or guess proxy IP addresses. Obtain the exact outbound/proxy IP addresses from your chosen hosting provider's official documentation and set `TRUSTED_PROXY_IPS` accordingly.

## 8. CORS and Same-Origin Rewrite Requirements

- Set `BACKEND_API_URL` on the frontend host to the backend's `https://` URL so `/api/v1/*` rewrites stay same-origin for browser requests and `HttpOnly` `mp_guest` cookies.
- Set `FRONTEND_URL` and `ALLOWED_ORIGINS` on the backend to the exact production frontend `https://` origin(s).

## 9. Health Endpoint Verification

After deploying the backend, verify:
```bash
curl -sS https://your-backend-service.example.com/health
```
Expected response (`200 OK`):
```json
{"status":"ok","project":"AI Communication Agent","version":"0.1.0","environment":"production"}
```

## 10. Rollback and Secret-Management Precautions

- **Never** commit `.env` or `frontend/.env.local`, and never place backend secrets in `NEXT_PUBLIC_*` variables.
- Keep `GUEST_TOKEN_SECRET` and `IP_HASH_SECRET` as distinct 64-character hex secrets (`python -c "import secrets; print(secrets.token_hex(32))"`).
- If any secret is exposed, rotate it immediately in the provider dashboard and redeploy.
- To roll back a release safely, revert to the previous immutable deployment/build artifact in your frontend and backend hosting dashboards while keeping database schema forward-compatible.
