# MessagePilot — Phase 1C.2: Live Supabase PostgreSQL Verification Guide

This runbook explains how to safely apply and verify MessagePilot's persistent quota migration ([20261129000000_create_quota_tables.sql](file:///g:/Projects/MessagePilot/supabase/migrations/20261129000000_create_quota_tables.sql)) on your Supabase PostgreSQL project.

> **Verification Layers:**
> 1. **Catalog Verification** (read-only metadata checks in `verify_quota_security.sql` Sections 1–4)
> 2. **Transactional Functional Tests** (single-session `BEGIN ... ROLLBACK` RPC tests in `verify_quota_security.sql` Section 5)
> 3. **Real Concurrent Integration Tests** (multi-session tests requiring 2+ simultaneous connections; cannot be simulated in a single SQL Editor tab)

---

## 1. Access the Supabase SQL Editor

1. Open your project in the [Supabase Dashboard](https://supabase.com/dashboard).
2. In the left sidebar, select **SQL Editor**.
3. Click **New query**.

---

## 2. Inspect the Current Schema Before Applying

Run a read-only check to confirm the quota tables and RPCs do not already exist (or inspect their current state):

```sql
SELECT table_name
FROM information_schema.tables
WHERE table_schema = 'public'
  AND table_name IN (
    'registered_daily_quotas',
    'guest_daily_quotas',
    'guest_ip_daily_quotas'
  );
```

---

## 3. Apply the Reviewed Migration

1. Open [supabase/migrations/20261129000000_create_quota_tables.sql](file:///g:/Projects/MessagePilot/supabase/migrations/20261129000000_create_quota_tables.sql) locally and copy its full contents.
2. Paste into a new Supabase SQL Editor query and click **Run** (or apply via Supabase CLI `supabase db push` if linked).
3. Confirm the query completes with no errors.

---

## 4. Run the Verification SQL

1. Open [supabase/verification/verify_quota_security.sql](file:///g:/Projects/MessagePilot/supabase/verification/verify_quota_security.sql) and copy its full contents.
2. Paste into a new Supabase SQL Editor query and click **Run**.
3. **Execution Identity & Rollback Behavior:**
   - Supabase SQL Editor runs as `postgres` (admin), not as `service_role`, `anon`, or `authenticated`.
   - Section 5 uses `SET LOCAL ROLE anon` / `SET LOCAL ROLE authenticated` inside a `BEGIN ... ROLLBACK` block to verify runtime denial of direct table access and RPC execution.
   - Section 6 uses `SET LOCAL ROLE service_role` inside `BEGIN ... ROLLBACK` using synthetic identities (`00000000-0000-0000-0000-000000000001`, `__verify_guest_a__`, `__verify_ip_hash__`) so `service_role` execution is genuinely verified.
   - **Sequence Note:** All test quota rows are rolled back and existing user quota records are untouched, **but `BIGSERIAL` `nextval()` increments are non-transactional**—sequence values may advance slightly, leaving harmless gaps.

---

## 5. Expected Results for Each Check

| Section | Check | Expected Output |
| :--- | :--- | :--- |
| **1** | Tables & RLS | 3 tables (`registered_daily_quotas`, `guest_daily_quotas`, `guest_ip_daily_quotas`), `rls_enabled = true`, `anon_has_any_dml = false`, `authenticated_has_any_dml = false`, `service_role_has_dml = true` |
| **2** | Constraints & Indexes | 3 `UNIQUE` constraints (`uq_*_date`) and 3 `idx_*_date` indexes |
| **3** | Sequences | 3 `*_id_seq` sequences; `anon` & `authenticated` = `false`, `service_role` = `true` |
| **4** | RPC Functions | 3 functions (`consume_registered_quota`, `consume_guest_quota`, `get_quota_status`), `owner = postgres`, `is_security_definer = true`, `function_config = {"search_path=pg_catalog, public"}`, `public`/`anon`/`authenticated` `EXECUTE` = `false`, `service_role` `EXECUTE` = `true` |
| **5** | Role Switching | `NOTICE: PASS` messages confirming `anon` and `authenticated` receive `insufficient_privilege` on both direct table `SELECT` and `consume_*` RPCs |
| **6a** | Registered RPC (`service_role`) | `registered_allow` returns `allowed=true, used=1, remaining=0`; `registered_reject` returns `allowed=false, used=1, remaining=0` |
| **6b** | Guest Limit Rejection (`service_role`) | `guest_reject_guest_limit` returns `allowed=false, blocked_by='guest', guest_used=1, ip_used=1` (IP count did not increment) |
| **6c** | IP Limit Rejection (`service_role`) | `guest_reject_ip_limit` returns `allowed=false, blocked_by='ip', guest_used=0, ip_used=1` (new guest count remained 0) |
| **6d** | Read-Only Status (`service_role`) | `status_registered` (`used=1, remaining=0`) and `status_guest` (`used=1, remaining=0`) without mutating counts |

---

## 6. How to Identify Missing or Over-Permissive Privileges

- If `anon_can_execute` or `authenticated_can_execute` or `public_can_execute` is `true` in Section 4, re-run the `REVOKE ALL ON FUNCTION ... FROM PUBLIC, anon, authenticated;` statements from the migration.
- If `service_role_can_execute` is `false` or `service_role_has_dml` is `false`, re-run the `GRANT ... TO service_role;` statements.
- You can also verify from the browser/REST perspective by calling `POST /rest/v1/rpc/consume_guest_quota` with your **anon** key (not `service_role`): Supabase must return `401`/`403` (`permission denied for function consume_guest_quota`).

---

## 7. Multi-Session Concurrency Tests (Cannot Run in Single SQL Editor Tab)

Single-session `BEGIN ... ROLLBACK` tests in Section 6 **do not** prove concurrency safety, because `pg_advisory_xact_lock` and `SELECT ... FOR UPDATE` only contend across **separate database sessions/transactions**.

To verify real concurrency against live Supabase using synthetic identities:

1. Configure local `.env` with `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, `GUEST_TOKEN_SECRET`, `IP_HASH_SECRET`, and `TURNSTILE_SECRET_KEY`.
2. Start FastAPI (`uvicorn app.main:app`) and send 10+ parallel requests using distinct synthetic guest tokens from the same IP (or parallel requests for a synthetic registered user) with `GUEST_IP_DAILY_LIMIT=5`.
3. Confirm at most 5 requests return `200` and the rest return `429` with `Retry-After` headers, and verify `guest_ip_daily_quotas.request_count = 5`.
4. Clean up only the synthetic test rows afterward (e.g., `DELETE FROM public.guest_daily_quotas WHERE guest_id LIKE '__concurrency_%';`).

---

## 8. Safe Recovery from a Failed Migration

Because the tables, indexes, and functions are created with `CREATE ... IF NOT EXISTS` and `CREATE OR REPLACE FUNCTION`, the migration is idempotent and can be re-run after fixing an error. If you need to cleanly roll back the Phase 1C schema (only when no production user data exists):

```sql
BEGIN;
DROP FUNCTION IF EXISTS public.get_quota_status(TEXT, TEXT, TEXT, INTEGER, INTEGER, INTEGER);
DROP FUNCTION IF EXISTS public.consume_guest_quota(TEXT, TEXT, INTEGER, INTEGER);
DROP FUNCTION IF EXISTS public.consume_registered_quota(UUID, INTEGER);
DROP TABLE IF EXISTS public.guest_ip_daily_quotas;
DROP TABLE IF EXISTS public.guest_daily_quotas;
DROP TABLE IF EXISTS public.registered_daily_quotas;
COMMIT;
```
