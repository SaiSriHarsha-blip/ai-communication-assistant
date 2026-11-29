# MessagePilot — Phase 1A: Hybrid Authentication Architecture

**Document Status:** Architecture Plan (Read-Only Analysis)  
**Repository:** `G:\Projects\MessagePilot`  
**Target:** Hybrid Guest + Registered-User Authentication & Authorization

---

## 1. Current Architecture Findings

Direct inspection of the repository confirms all prior audit observations:

- **Backend Entry Point & Routes:**
  - `app/main.py` mounts `message_router` at `/api/v1` and exposes `GET /health`.
  - `app/api/message.py` exposes `POST /api/v1/generate-message` with no `Depends(...)` authentication or user-identity check; only `get_communication_agent` and SlowAPI's `@limiter.limit(settings.RATE_LIMIT)` are applied.
- **Rate Limiting:**
  - `app/core/rate_limiter.py` initializes `Limiter(key_func=get_remote_address)` using in-memory storage (default `10/minute` in `app/config.py`).
  - No Redis or distributed quota store exists.
- **Database & Persistence:**
  - `requirements.txt` contains no database drivers, ORMs, or Supabase/Redis SDKs.
  - No database models, migrations, or user/quota tables exist.
- **Frontend Routing, Layout & Auth UI:**
  - `frontend/src/app/layout.tsx` wraps routes in `AppProviders` (`frontend/src/components/providers/app-providers.tsx`), which provides `ThemeProvider` and `Toaster` only.
  - `frontend/src/app/page.tsx` renders `Navbar`, `HeroSection` (containing `MessageInputForm`), `SupportedPlatformsSection`, `ArchitectureSection`, `RecruiterSection`, and `Footer`.
  - `frontend/src/components/site/navbar.tsx` has no login, signup, or user-account controls.
- **Frontend API Client:**
  - `frontend/src/lib/api-client.ts` creates an Axios instance with `baseURL: process.env.NEXT_PUBLIC_API_URL` and JSON headers, without any `Authorization` header interceptor or `withCredentials` setting.
  - `frontend/src/features/messages/api/generate-message.ts` posts directly to `/api/v1/generate-message`.
- **Tests & Coverage:**
  - `tests/conftest.py` and `tests/test_api_message.py` verify the 236-test backend suite (100% line coverage, 453/453 statements) with `MockLLM`; `e2e/example.spec.ts` and `e2e/message-generation.spec.ts` cover 21 cross-browser Playwright tests.

---

## 2. Authentication Provider Comparison

| Criterion | **1. Supabase Auth** | **2. Self-Managed JWT (FastAPI)** | **3. Managed IdP (Clerk / Auth0)** |
| :--- | :--- | :--- | :--- |
| **Next.js 15 / React 19 Compatibility** | First-party `@supabase/ssr` + `@supabase/supabase-js` for App Router SSR, middleware, and client components | Manual implementation of login/signup pages, token refresh, and cookie/session plumbing | Official Next.js SDKs (`@clerk/nextjs`, `@auth0/nextjs-auth0`) |
| **FastAPI Token Verification** | Standard JWT verification via Supabase JWKS endpoint (`ES256`/`RS256`) or HS256 JWT secret using `PyJWT` / `python-jose` | Local signing/verification using `PyJWT` + `passlib`/`argon2-cffi` | Standard OIDC JWKS verification in FastAPI |
| **JWT Signature & Key Rotation** | Automatic JWKS key rotation when using asymmetric signing keys (`ES256`/`RS256`) | Must build and operate key-rotation, `kid` lookup, and revocation lists manually | Automatic JWKS rotation |
| **Session Management** | Built-in short-lived access tokens + refresh-token rotation + server-side session revocation | Must implement refresh-token DB table, rotation, and reuse detection manually | Built-in |
| **Registration, Login & Password Reset** | Built-in email/password, email verification, password reset, and OAuth (Google/GitHub) | Must build email templates, SMTP/Resend integration, reset tokens, and brute-force lockouts | Built-in |
| **Guest-to-Registered Transition** | Supports anonymous sign-ins (`signInAnonymously()` + `updateUser()`) or clean separation with server-issued guest token + post-login state preservation | Must build custom guest-token issuance and account-linking logic | Clerk/Auth0 lack native Supabase-style Postgres RLS integration |
| **Security & Maintenance Overhead** | Low; password hashing, token rotation, and email flows are managed | High; ongoing responsibility for password hashing, reset flows, brute-force, and token security | Low, but adds a separate vendor outside the database |
| **Cost & Operational Complexity** | Generous free tier; pairs directly with Supabase PostgreSQL + RLS for user quotas & future message history | Zero vendor cost, but high engineering and security maintenance cost | Free tier with MAU limits; still requires a separate DB for quotas/history |

---

## 3. Recommended Provider and Rationale

**Recommendation:** **Supabase Auth** for registered users, paired with **Cloudflare Turnstile + Server-Issued Signed Guest JWTs** for guest users and **Supabase PostgreSQL** for persistent atomic quota tracking (no Redis required).

**Rationale:**
1. **Unified Identity + Persistence:** MessagePilot needs per-user and per-guest quota tracking now and saved message history/preferences later. Supabase provides Auth + PostgreSQL + Row-Level Security (RLS) in a single managed platform without introducing paid Redis infrastructure.
2. **Zero Custom Auth Cryptography Burden:** Supabase handles password hashing, email verification, password reset, OAuth providers, and refresh-token rotation out of the box.
3. **Clean FastAPI Integration:** FastAPI remains the authoritative API layer and verifies Supabase JWTs locally using Supabase's JWKS endpoint (`iss`, `aud`, `exp`, signature) without calling Supabase Auth on every request.
4. **Clear Guest Boundary:** Rather than creating noisy anonymous rows in `auth.users` for every drive-by visitor or bot, guests are gated by **Cloudflare Turnstile** and issued a **short-lived, server-signed guest JWT** stored in an `HttpOnly` cookie, with quotas enforced via atomic Supabase PostgreSQL operations.

---

## 4. Hybrid Guest and Registered-User Architecture

### Principal Model

Backend dependencies resolve every request to an explicit server-derived `AuthPrincipal` (never from client-supplied `user_id`, `role`, or `quota` fields):

- **Registered User (`role = "registered"`):**
  - Authenticated via Supabase Auth access JWT (`Authorization: Bearer <access_token>`).
  - `principal_id = sub` (verified UUID from JWT).
  - Quota tier: Registered-user quota (e.g., 50 requests/day + burst rate limit), tracked per `user_id` in PostgreSQL/Redis.
  - Access: Can access `/api/v1/generate-message`, `/api/v1/me/quota`, and future `/api/v1/history` endpoints.
- **Guest User (`role = "guest"`):**
  - Completes Cloudflare Turnstile challenge via `POST /api/v1/auth/guest-session`.
  - Backend verifies Turnstile token server-side with Cloudflare, mints a short-lived HS256-signed guest JWT (`sub=guest_id`, `exp`, `aud="messagepilot:guest"`, `token_type="guest"`), and sets it in an `HttpOnly` cookie (`mp_guest`).
  - Quota tier: Strict guest quota (e.g., 5 generations/day + IP daily cap), enforced via atomic Supabase PostgreSQL operations keyed by `guest_id` **and** client IP, alongside existing single-process SlowAPI burst rate limiting.
  - Access: Restricted to `POST /api/v1/generate-message` and `GET /api/v1/me/quota` (read-only remaining guest quota). Blocked from all registered-user endpoints (HTTP 401/403).

---

## 5. Authentication and Authorization Flow Diagrams

### 5.1 Guest Access Flow

```mermaid
sequenceDiagram
    actor User
    participant FE as Next.js Frontend
    participant CF as Cloudflare Turnstile
    participant API as FastAPI Backend
    participant Redis as Redis Quota Store
    participant LLM as Gemini API

    User->>FE: Open MessagePilot (Continue as Guest)
    FE->>CF: Render & complete Turnstile widget
    CF-->>FE: turnstile_token
    FE->>API: POST /api/v1/auth/guest-session { turnstile_token }
    API->>CF: Verify token via siteverify API
    CF-->>API: success=true
    API->>Redis: Initialize guest_id quota bucket (TTL)
    API-->>FE: 200 OK (Set-Cookie: mp_guest=<signed_jwt>, quota_remaining)

    User->>FE: Submit message form
    FE->>API: POST /api/v1/generate-message (with guest cookie/token)
    API->>API: Verify guest token signature & expiry
    API->>Redis: Atomic check & decrement guest + IP quota
    alt Quota available
        API->>LLM: Generate variants
        LLM-->>API: Structured variants
        API-->>FE: 200 OK + variants + remaining quota header/meta
    else Quota exhausted
        API-->>FE: 429 Too Many Requests (code: GUEST_QUOTA_EXCEEDED)
        FE-->>User: Prompt to sign up / log in for higher quota
    end
```

### 5.2 Registered-User Flow

```mermaid
sequenceDiagram
    actor User
    participant FE as Next.js Frontend
    participant Supa as Supabase Auth
    participant API as FastAPI Backend
    participant DB as Redis / Postgres
    participant LLM as Gemini API

    User->>FE: Sign up or Log in
    FE->>Supa: signUp / signInWithPassword / OAuth
    Supa-->>FE: Session (access_token JWT + refresh_token)
    User->>FE: Submit message form
    FE->>API: POST /api/v1/generate-message (Authorization: Bearer <access_token>)
    API->>Supa: Fetch/cache JWKS public keys
    API->>API: Verify JWT signature, iss, aud, exp; extract sub
    API->>DB: Atomic check & increment user_id quota
    alt Quota available
        API->>LLM: Generate variants
        LLM-->>API: Structured variants
        API-->>FE: 200 OK + variants
    else Quota exceeded
        API-->>FE: 429 Too Many Requests (code: USER_QUOTA_EXCEEDED)
    end
```

### 5.3 Guest-to-Registered Transition

1. Guest exhausts quota (or clicks **Sign up** in the navbar / quota banner).
2. Frontend preserves the **current unsaved draft** (`rawMessage`, `platform`, `relationship`, `tone`, `language`, and last generated variants) in React state / `sessionStorage` draft buffer (non-sensitive UI draft only; **never** quota or role).
3. User completes registration/login via Supabase Auth modal or `/login` / `/signup` route.
4. Once authenticated, the frontend attaches `Authorization: Bearer <access_token>`, clears the guest cookie/token, and restores the draft in `MessageInputForm` so the user can immediately click **Generate** under their registered-user quota.
5. Backend ignores any leftover guest cookie when a valid `Bearer` token is present and evaluates quota strictly against the verified `sub` user ID.

---

## 6. API Endpoint Changes

| Method & Path | Auth Policy | Purpose | Notes |
| :--- | :--- | :--- | :--- |
| `GET /health` | Public | Liveness/readiness check | Existing (`app/main.py`); keep public |
| `POST /api/v1/auth/guest-session` | Public + Turnstile | Verify bot challenge & issue signed guest token | New; rate-limited by IP |
| `POST /api/v1/generate-message` | `get_current_principal` (Registered JWT **or** Valid Guest Token) | Generate AI message variants | Existing (`app/api/message.py`); rejects unverified/unauthenticated requests with `401` |
| `GET /api/v1/me/quota` | `get_current_principal` | Return server-side `role`, `limit`, `used`, `remaining`, `reset_at` | New; never trusts client-supplied values |
| `GET /api/v1/history` *(future)* | `require_registered_user` | List/save user message history | New; returns `401`/`403` for guests; filters strictly by `user_id == principal.user_id` |

*(Registration, login, email verification, and password reset are handled directly by Supabase Auth from the Next.js frontend.)*

---

## 7. Required Environment Variables (Names Only)

### Backend (`app/`)
- `SUPABASE_URL`
- `SUPABASE_JWKS_URL` (or derived from `SUPABASE_URL`)
- `SUPABASE_JWT_AUDIENCE`
- `SUPABASE_JWT_ISSUER`
- `SUPABASE_SERVICE_ROLE_KEY` *(only if backend writes quota/history directly to Supabase Postgres via REST/SDK; alternatively use `DATABASE_URL`)*
- `DATABASE_URL` *(if connecting directly to PostgreSQL)*
- `REDIS_URL`
- `TURNSTILE_SECRET_KEY`
- `GUEST_TOKEN_SECRET`
- `GUEST_QUOTA_LIMIT`
- `USER_QUOTA_LIMIT`

### Frontend (`frontend/`)
- `NEXT_PUBLIC_API_URL` *(existing)*
- `NEXT_PUBLIC_SUPABASE_URL`
- `NEXT_PUBLIC_SUPABASE_ANON_KEY`
- `NEXT_PUBLIC_TURNSTILE_SITE_KEY`

---

## 8. Dependencies to Add or Modify

### Backend (`requirements.txt`)
- `PyJWT[crypto]>=2.9.0` — JWT signature & JWKS (`RS256`/`ES256`) verification + `HS256` guest JWT signing.
- `httpx>=0.28.0` — Async/sync HTTP client for Turnstile `siteverify` and JWKS fetching (promoted from `requirements-dev.txt` to `requirements.txt`).
- *(Next step for persistent Postgres quotas)* `psycopg[binary]>=3.2.0` or `supabase>=2.10.0`.
- *(No Redis dependency is used; SlowAPI remains in-memory for single-process burst limiting while persistent quotas use atomic Supabase PostgreSQL operations.)*

### Frontend (`frontend/package.json`)
- `@supabase/supabase-js` — Supabase Auth client.
- `@supabase/ssr` — Next.js 15 App Router cookie/session helpers.
- `@marsidev/react-turnstile` *(or native Cloudflare Turnstile script wrapper)* — Bot verification widget for guest access.

---

## 9. Frontend Changes Required

1. **Supabase Client & Auth Context (`frontend/src/lib/supabase/`, `frontend/src/components/providers/`):**
   - Add browser & server Supabase clients using `NEXT_PUBLIC_SUPABASE_URL` and `NEXT_PUBLIC_SUPABASE_ANON_KEY`.
   - Add `AuthProvider` tracking `user`, `session`, `isGuest`, `quota`, and `signOut`.
2. **Auth Routes & UI (`frontend/src/app/login/`, `frontend/src/app/signup/`, `frontend/src/app/auth/callback/`, `frontend/src/components/site/navbar.tsx`):**
   - Add Sign In / Sign Up / Reset Password flows and OAuth callback handler.
   - Update `Navbar` to show **Sign In / Sign Up** for guests and user email + **Sign Out** + remaining quota badge for authenticated users.
3. **Guest Gate & Draft Preservation (`frontend/src/features/messages/components/message-input-form.tsx`):**
   - Prompt guest users to complete Turnstile verification before their first generation (or automatically on submit if no guest session exists).
   - Display remaining quota and a clear upgrade/sign-up prompt when `429 GUEST_QUOTA_EXCEEDED` is returned, preserving the current draft in `sessionStorage` across login/signup.
4. **API Client Interceptor (`frontend/src/lib/api-client.ts`):**
   - Attach `Authorization: Bearer <access_token>` when a Supabase session is active, and set `withCredentials: true` (if using `HttpOnly` guest cookie) or `X-Guest-Token` header.
   - Handle `401` by refreshing the Supabase session once or clearing stale guest state.

---

## 10. Backend Changes Required

1. **Settings (`app/config.py`):**
   - Add Supabase JWT, Turnstile, Redis, and guest/user quota settings (`SecretStr` for secrets).
2. **Security & Auth Dependencies (`app/core/auth.py` — new):**
   - `JWKSClient` with in-memory TTL cache + key refresh on unknown `kid`.
   - `verify_supabase_jwt(token)` checking signature, `exp`, `iss`, `aud`, and `sub`.
   - `verify_guest_token(token)` checking HMAC/EdDSA signature, `exp`, and `scope == "guest"`.
   - `get_current_principal` (returns `AuthPrincipal(id, role="registered" | "guest")`; raises `401` if neither is valid) and `require_registered_user` (raises `403` if `role == "guest"`).
3. **Auth / Guest Endpoint (`app/api/auth.py` — new):**
   - `POST /api/v1/auth/guest-session` verifying `turnstile_token` against Cloudflare `siteverify` and issuing a signed guest token/cookie.
4. **Quota & Rate Limiting (`app/core/rate_limiter.py`, `app/services/quota_service.py` — new):**
   - Configure SlowAPI with Redis `storage_uri` and proxy-safe IP key function.
   - Implement atomic Redis Lua/pipeline quota check-and-increment keyed by `user:{sub}` or `guest:{guest_id}` + `ip:{client_ip}`.
5. **Route Protection (`app/api/message.py`, `app/main.py`):**
   - Inject `principal: AuthPrincipal = Depends(get_current_principal)` and quota enforcement into `POST /api/v1/generate-message`.
   - Add `GET /api/v1/me/quota`.
   - Update CORS in `app/main.py` to explicitly allow `Authorization` and `X-Guest-Token` headers and `GET, POST, OPTIONS` methods.

---

## 11. Persistence and Quota Requirements

- **Persistent Quotas (Supabase PostgreSQL):**
  - Atomic PostgreSQL `INSERT ... ON CONFLICT DO UPDATE` (or RPC/transaction with `WHERE count < limit`) stores daily usage counters for `guest:{guest_id}`, `ip:{client_ip}`, and `user:{user_id}` keyed by UTC date.
  - Because no Redis is provisioned, persistent daily quotas are durable across restarts and multiple workers via PostgreSQL.
- **Burst Rate Limiting (In-Memory SlowAPI Limitations):**
  - Existing `SlowAPI` (`app/core/rate_limiter.py`) remains in-memory and per-process: counters reset on restart, are not shared across multiple workers/replicas, and depend on proxy-aware IP extraction when deployed behind reverse proxies.
- **Future Multi-User Features:**
  - **Supabase PostgreSQL** stores `user_profiles` and `message_history` with **Row-Level Security (RLS)** enabled (`auth.uid() = user_id`), ensuring strict cross-user isolation at the DB layer.

---

## 12. Threat Model and Mitigation Strategy

| Threat | Vector | Mitigation |
| :--- | :--- | :--- |
| **Unauthenticated LLM Spend** | Direct `POST /api/v1/generate-message` scripts | Require verified Supabase JWT or Turnstile-backed guest token on every request (`401` otherwise) |
| **Guest Quota Bypass (Cookie/Storage Clearing)** | Clearing cookies or incognito windows to mint new guest tokens | Enforce **both** per-`guest_id` quota **and** per-IP daily cap in Redis + Turnstile verification on every new guest session |
| **User ID / Role / Quota Spoofing** | Client sends `user_id`, `role: "registered"`, or `quota` in JSON body | Ignore all client-supplied identity/quota fields; derive `principal` solely from verified JWT `sub` or server-signed guest token |
| **Forged or Expired JWT** | Tampered payload, `alg=none`, wrong `iss`/`aud`, expired token | Enforce explicit allowed algorithms (`ES256`/`RS256`), verify signature via JWKS, validate `iss`, `aud`, and `exp` |
| **XSS Token Theft** | Malicious script reading tokens from `localStorage` | Use `@supabase/ssr` `HttpOnly` cookies (or short-lived tokens + strict CSP & `X-Content-Type-Options: nosniff`); keep guest token in `HttpOnly` cookie |
| **CSRF on Cookie-Backed Endpoints** | Cross-site form/fetch submitting with cookies | Set `SameSite=Lax; Secure; HttpOnly`, restrict CORS origins, and require custom header or JSON `Content-Type` |
| **Brute-Force Login / Signup Spam** | Automated credential stuffing against auth endpoints | Delegate to Supabase Auth (built-in rate limits & email verification) + Turnstile on guest/auth forms |
| **Session Revocation / Compromised Account** | Stolen refresh token or user logout | Use short-lived access JWTs (e.g., 5–15 min) + Supabase refresh-token rotation and server-side `signOut(scope='global')` |
| **Cross-User Data Access (IDOR)** | User A requests User B's quota or history ID | Never accept `user_id` path/query params for user resources; always scope queries by `principal.user_id` + Postgres RLS |

---

## 13. Detailed Implementation Sequence

1. **Step 1 — External Setup & Config:** Provision Supabase project + Cloudflare Turnstile keys + Redis instance; add env var names to `.env.example` and deployment hosts.
2. **Step 2 — Backend Auth & Principal Layer:** Add `PyJWT[crypto]`/`httpx`/`redis`, implement `app/core/auth.py` (JWKS + guest token verification) and `app/api/auth.py` (`POST /api/v1/auth/guest-session`).
3. **Step 3 — Distributed Rate Limiting & Quota Service:** Migrate SlowAPI to Redis and implement `QuotaService` (`guest` + `registered` limits).
4. **Step 4 — Protect Backend Endpoints:** Wire `get_current_principal` and quota checks into `POST /api/v1/generate-message` and add `GET /api/v1/me/quota`.
5. **Step 5 — Backend Auth & Quota Test Suite:** Add unit/integration tests with mocked JWKS, mocked Turnstile, and fakeredis/mocked Redis while keeping all 236 existing tests passing.
6. **Step 6 — Frontend Auth & Turnstile Integration:** Install `@supabase/supabase-js`, `@supabase/ssr`, and Turnstile component; add `AuthProvider`, `/login`, `/signup`, `Navbar` auth controls, and `apiClient` token attachment.
7. **Step 7 — Guest-to-Registered Draft Preservation & E2E Tests:** Add `sessionStorage` draft preservation on quota exhaustion/login and extend Playwright E2E tests with mocked auth/Turnstile routes.

---

## 14. Testing Strategy

All new tests must run offline with mocked external services (mocked JWKS/JWTs, mocked Cloudflare `siteverify`, in-memory/mocked Redis), preserving the **236 existing backend tests** and **100% backend coverage** plus the **21 Playwright tests**:

- **Backend (`pytest`):**
  1. `test_guest_session_with_valid_turnstile`: `POST /api/v1/auth/guest-session` returns signed guest token/cookie.
  2. `test_guest_session_without_or_invalid_turnstile`: Returns `400`/`403` and issues no token.
  3. `test_generate_message_unauthenticated_rejected`: Missing both Bearer JWT and guest token returns `401`.
  4. `test_generate_message_invalid_or_expired_jwt_rejected`: Expired, tampered, wrong-issuer, or `alg=none` JWT returns `401`.
  5. `test_generate_message_valid_registered_jwt_succeeds`: Extracts `sub` from verified claims and enforces registered quota.
  6. `test_user_identity_spoofing_ignored`: Supplying `user_id` or `role` in request body/headers does not override verified JWT `sub`.
  7. `test_guest_cannot_access_registered_endpoints`: `require_registered_user` returns `403` for guest principal.
  8. `test_cross_user_isolation`: User A's principal cannot read User B's quota/history.
  9. `test_guest_quota_enforcement` & `test_registered_quota_enforcement`: Exhausting limit returns `429` with clear quota-exceeded code.
  10. `test_session_expiration_and_revocation`: Expired/revoked token is rejected with `401`.
- **Frontend (`Playwright`):**
  1. Guest completes mocked Turnstile, generates messages, and sees upgrade prompt upon `429` quota exhaustion.
  2. Registered user logs in, generates messages with `Authorization` header, and logs out.
  3. Guest-to-registered transition preserves unsaved message draft across login.

---

## 15. External Account Setup or Credentials Required

1. **Supabase Project:** Enable Email/Password (and optional OAuth providers), configure Site URL + Redirect URLs (`http://localhost:3000/auth/callback` and production Vercel URL), and note Project URL, Anon Key, and JWKS URL.
2. **Cloudflare Turnstile:** Create a site widget for `localhost` + production domain; obtain Site Key (`NEXT_PUBLIC_TURNSTILE_SITE_KEY`) and Secret Key (`TURNSTILE_SECRET_KEY`).
3. **Redis Instance:** Provision managed Redis (e.g., Upstash) for `REDIS_URL` to back SlowAPI and atomic guest/user quota counters.
4. **Hosting Secrets:** Add backend secrets to the FastAPI host (Render/Railway/Fly) and `NEXT_PUBLIC_*` variables to Vercel and GitHub Actions (as needed).
