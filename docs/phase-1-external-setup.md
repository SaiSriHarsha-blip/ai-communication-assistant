# MessagePilot — Phase 1: External Services Setup Guide

This guide covers provisioning and configuring the external services required for MessagePilot's hybrid guest + registered-user authentication architecture (see [phase-1-authentication-architecture.md](./phase-1-authentication-architecture.md)).

---

## 1. Supabase Account and Project Setup

1. Sign in to [Supabase](https://supabase.com) and create a new project (e.g., `messagepilot-prod` or `messagepilot-dev`).
2. Choose a region geographically close to your FastAPI backend host and Vercel deployment.
3. Save the generated database password in a password manager (even if Phase 1A only uses Supabase Auth, the project provisions Postgres).
4. In **Project Settings → API / Data API / API Keys**, note:
   - **Project URL** (`https://<project-ref>.supabase.co`)
   - **Publishable / Anon Key** (safe for browser `NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY`)
   - **JWKS Endpoint:** `https://<project-ref>.supabase.co/auth/v1/.well-known/jwks.json`
   - **JWT Issuer:** `https://<project-ref>.supabase.co/auth/v1`
   - **JWT Audience:** `authenticated`

> **Security Note:** Never expose `service_role` / secret keys in `frontend/.env.local` or any `NEXT_PUBLIC_*` variable.

---

## 2. Supabase Auth Configuration

1. **Email/Password Provider:**
   - Go to **Authentication → Providers → Email**.
   - Enable **Email** provider.
   - Enable **Confirm email** so new signups must verify their email address before receiving a full session.
2. **Site URL & Redirect URLs:**
   - Go to **Authentication → URL Configuration**.
   - Set **Site URL** to your primary frontend origin (e.g., `http://localhost:3000` for dev, or `https://your-app.vercel.app` for production).
   - Add **Redirect URLs** for email confirmation, OAuth callbacks, and password reset:
     - `http://localhost:3000/auth/callback`
     - `http://localhost:3000/reset-password`
     - `https://your-app.vercel.app/auth/callback`
     - `https://your-app.vercel.app/reset-password`
3. **Password Reset & Email Templates:**
   - Review **Authentication → Emails** (Confirm Signup, Reset Password) and configure custom SMTP (e.g., Resend) before public launch to avoid Supabase's built-in low email rate limit.
4. **JWT Signing Keys:**
   - Prefer asymmetric JWT signing keys (`ES256` / `RS256`) in **Authentication → Sign In / Security** so FastAPI can verify tokens via `SUPABASE_JWKS_URL` with automatic key rotation.

---

## 3. Cloudflare Turnstile Setup

1. Sign in to the [Cloudflare Dashboard](https://dash.cloudflare.com) and navigate to **Turnstile**.
2. Click **Add widget**:
   - **Widget name:** `MessagePilot`
   - **Hostnames:**
     - `localhost` (development)
     - `127.0.0.1` (development)
     - Your production Vercel domain (e.g., `your-app.vercel.app`)
   - **Widget mode:** Managed (recommended)
3. Copy the two generated keys:
   - **Site Key** → `NEXT_PUBLIC_TURNSTILE_SITE_KEY` (public, frontend)
   - **Secret Key** → `TURNSTILE_SECRET_KEY` (private, backend only)
4. **Server-Side Verification Endpoint:**
   - FastAPI verifies guest tokens by `POST`ing `secret` (`TURNSTILE_SECRET_KEY`) and `response` (`turnstile_token`) to:
     `https://challenges.cloudflare.com/turnstile/v0/siteverify`
5. **Local Development Testing Keys:**
   - Cloudflare provides official test keys for local/CI testing if needed, or you can use a dedicated dev widget with `localhost` added to its hostname allowlist. Never use test keys in production.

---

## 4. Persistent Quotas & Rate Limiting (No Redis)

- **Persistent Quotas (Supabase PostgreSQL):**
  - Daily guest, IP, and registered-user usage quotas are stored in Supabase PostgreSQL using atomic SQL operations (`INSERT ... ON CONFLICT DO UPDATE` / transactional checks). No separate Redis server or paid cache service is required.
- **Burst Rate Limiting (In-Memory SlowAPI):**
  - The existing `SlowAPI` limiter (`app/core/rate_limiter.py`) remains in-memory per process for short-window burst protection.
  - **Known Limitation:** In-memory SlowAPI counters are not shared across multiple backend workers/replicas and reset on process restart; durable daily limits are enforced by Supabase PostgreSQL.

---

## 5. Local Development Environment Setup

1. **Backend (`.env` at repository root):**
   - Copy the backend variables from `.env.example` into `.env` (do **not** commit `.env`).
   - Generate a strong `GUEST_TOKEN_SECRET` (e.g., `python -c "import secrets; print(secrets.token_hex(32))"`).
2. **Frontend (`frontend/.env.local`):**
   - Copy the `NEXT_PUBLIC_*` variables from `.env.example` into `frontend/.env.local` (do **not** commit `.env.local`).
   - Keep `NEXT_PUBLIC_API_URL=http://127.0.0.1:8000` for local FastAPI development.

---

## 6. Production Environment Setup

- **Frontend (Vercel Project Settings → Environment Variables):**
  - `NEXT_PUBLIC_API_URL` → Production FastAPI URL (`https://api.yourdomain.com`)
  - `NEXT_PUBLIC_SUPABASE_URL`
  - `NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY`
  - `NEXT_PUBLIC_TURNSTILE_SITE_KEY`
- **Backend (Render / Railway / Fly.io / Cloud Run):**
  - `ENVIRONMENT=production`
  - `FRONTEND_URL` & `ALLOWED_ORIGINS` → Exact `https://` Vercel production domain(s)
  - `GEMINI_API_KEY`, `GEMINI_MODEL`
  - `SUPABASE_URL`, `SUPABASE_JWKS_URL`, `SUPABASE_JWT_ISSUER`, `SUPABASE_JWT_AUDIENCE`
  - `TURNSTILE_SECRET_KEY`
  - `GUEST_TOKEN_SECRET`, `GUEST_TOKEN_TTL_SECONDS`
  - `GUEST_DAILY_LIMIT`, `GUEST_IP_DAILY_LIMIT`, `REGISTERED_DAILY_LIMIT`

---

## 7. Verification Steps

1. **Supabase:** Fetch `https://<project-ref>.supabase.co/auth/v1/.well-known/jwks.json` and confirm HTTP `200` with a JSON `keys` array.
2. **Turnstile:** Confirm the widget renders on `http://localhost:3000` without domain-mismatch console errors.
3. **Redis:** Run `redis-cli -u "$REDIS_URL" PING` (or Python `redis.from_url(...).ping()`) and confirm `PONG`.

---

## 8. Frontend vs. Backend Variable Split

| Scope | Variables |
| :--- | :--- |
| **Frontend Public (`NEXT_PUBLIC_*`)** | `NEXT_PUBLIC_API_URL`, `NEXT_PUBLIC_SUPABASE_URL`, `NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY`, `NEXT_PUBLIC_TURNSTILE_SITE_KEY` |
| **Backend Secret / Server-Only** | `GEMINI_API_KEY`, `TURNSTILE_SECRET_KEY`, `GUEST_TOKEN_SECRET`, `SUPABASE_SECRET_KEY` (or legacy `SUPABASE_SERVICE_ROLE_KEY`), `IP_HASH_SECRET` |
| **Backend Non-Secret Config** | `GEMINI_MODEL`, `ENVIRONMENT`, `LOG_LEVEL`, `FRONTEND_URL`, `ALLOWED_ORIGINS`, `RATE_LIMIT`, `SUPABASE_URL`, `SUPABASE_JWKS_URL`, `SUPABASE_JWT_ISSUER`, `SUPABASE_JWT_AUDIENCE`, `GUEST_TOKEN_TTL_SECONDS`, `GUEST_DAILY_LIMIT`, `GUEST_IP_DAILY_LIMIT`, `REGISTERED_DAILY_LIMIT` |

---

## 9. Security Precautions

- Never put `GEMINI_API_KEY`, `TURNSTILE_SECRET_KEY`, `GUEST_TOKEN_SECRET`, or Supabase `service_role` keys in `NEXT_PUBLIC_*` variables.
- Never commit `.env` or `frontend/.env.local` (verify both remain matched by `.gitignore` and `frontend/.gitignore`).
- Use separate Supabase projects and Turnstile widgets for development vs. production.
- **Guest Token Revocation Limitation:** Guest session JWTs (`mp_guest`) are stateless until `GUEST_TOKEN_TTL_SECONDS` expires. Individual guest tokens cannot be revoked mid-TTL without a server-side revocation table; keep `GUEST_TOKEN_TTL_SECONDS` short (e.g., `86400` or less) and rely on PostgreSQL daily quotas to cap usage.
- **Cookie & CORS Deployment Topology:** Production frontend (`*.vercel.app`) and a separate backend host are **cross-site**. Keep `SameSite=lax` on `mp_guest` by proxying `/api/*` through Next.js rewrites or hosting frontend + backend under the same site (e.g., `app.yourdomain.com` + `api.yourdomain.com`). Do not switch to `SameSite=None` without explicit `Origin` checks and CSRF token protection.
- Rotate `GUEST_TOKEN_SECRET` and `GEMINI_API_KEY` if any developer machine or environment is suspected of compromise.

---

## 10. Common Configuration Errors

- **`Invalid issuer` / `Invalid audience` on JWT verification:** `SUPABASE_JWT_ISSUER` must end with `/auth/v1` (no trailing slash) and `SUPABASE_JWT_AUDIENCE` must be `authenticated`.
- **Turnstile `invalid-input-secret` or hostname error:** Mixing up `NEXT_PUBLIC_TURNSTILE_SITE_KEY` and `TURNSTILE_SECRET_KEY`, or forgetting to add `localhost` / preview domain to Turnstile's hostname list.
- **CORS blocked in production:** `ALLOWED_ORIGINS` missing the exact `https://` Vercel URL (with no trailing slash).
- **Redis TLS connection failure:** Using `redis://` instead of `rediss://` against a TLS-required managed Redis provider.

---

## Manual Dashboard Checklist

- [ ] Create Supabase project and copy Project URL + Publishable/Anon Key.
- [ ] Enable Supabase Email/Password provider and email confirmation.
- [ ] Configure Supabase Site URL and `/auth/callback` + `/reset-password` redirect URLs.
- [ ] Create Cloudflare Turnstile widget with `localhost`, `127.0.0.1`, and production domain; copy Site Key and Secret Key.
- [ ] Populate local `.env` (backend) and `frontend/.env.local` (frontend) without committing them.
- [ ] Add `NEXT_PUBLIC_*` variables to Vercel and backend secrets to the FastAPI hosting provider.
