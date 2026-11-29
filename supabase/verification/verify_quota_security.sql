-- ============================================================================
-- MessagePilot — Phase 1C.2: Live Supabase PostgreSQL Security Verification
-- ============================================================================
-- Run this script in the Supabase SQL Editor AFTER applying:
--   supabase/migrations/20261129000000_create_quota_tables.sql
--
-- Safety:
--   - Catalog checks are strictly read-only.
--   - Functional RPC checks run inside BEGIN ... ROLLBACK using synthetic
--     test identities and leave zero persisted rows.
-- ============================================================================

-- ----------------------------------------------------------------------------
-- 1. Table Existence, RLS Status, and Expected Privileges
-- ----------------------------------------------------------------------------
SELECT
    c.relname AS table_name,
    c.relrowsecurity AS rls_enabled,
    has_table_privilege('anon', c.oid, 'SELECT, INSERT, UPDATE, DELETE') AS anon_has_any_dml,
    has_table_privilege('authenticated', c.oid, 'SELECT, INSERT, UPDATE, DELETE') AS authenticated_has_any_dml,
    has_table_privilege('service_role', c.oid, 'SELECT, INSERT, UPDATE, DELETE') AS service_role_has_dml
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relkind = 'r'
  AND c.relname IN (
      'registered_daily_quotas',
      'guest_daily_quotas',
      'guest_ip_daily_quotas'
  )
ORDER BY c.relname;
-- Expected: 3 rows; rls_enabled = true; anon_has_any_dml = false;
--           authenticated_has_any_dml = false; service_role_has_dml = true.

-- ----------------------------------------------------------------------------
-- 2. Unique Constraints & Indexes Verification
-- ----------------------------------------------------------------------------
SELECT
    tc.table_name,
    tc.constraint_name,
    tc.constraint_type
FROM information_schema.table_constraints tc
WHERE tc.table_schema = 'public'
  AND tc.table_name IN (
      'registered_daily_quotas',
      'guest_daily_quotas',
      'guest_ip_daily_quotas'
  )
  AND tc.constraint_type = 'UNIQUE'
ORDER BY tc.table_name, tc.constraint_name;

SELECT
    tablename,
    indexname
FROM pg_catalog.pg_indexes
WHERE schemaname = 'public'
  AND tablename IN (
      'registered_daily_quotas',
      'guest_daily_quotas',
      'guest_ip_daily_quotas'
  )
ORDER BY tablename, indexname;

-- ----------------------------------------------------------------------------
-- 3. Sequence Privileges Verification
-- ----------------------------------------------------------------------------
SELECT
    c.relname AS sequence_name,
    has_sequence_privilege('anon', c.oid, 'USAGE, SELECT, UPDATE') AS anon_has_access,
    has_sequence_privilege('authenticated', c.oid, 'USAGE, SELECT, UPDATE') AS authenticated_has_access,
    has_sequence_privilege('service_role', c.oid, 'USAGE, SELECT') AS service_role_has_access
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public'
  AND c.relkind = 'S'
  AND c.relname IN (
      'registered_daily_quotas_id_seq',
      'guest_daily_quotas_id_seq',
      'guest_ip_daily_quotas_id_seq'
  )
ORDER BY c.relname;
-- Expected: 3 rows; anon_has_access = false; authenticated_has_access = false;
--           service_role_has_access = true.

-- ----------------------------------------------------------------------------
-- 4. RPC Signatures, SECURITY DEFINER, search_path, and Execute Permissions
-- ----------------------------------------------------------------------------
SELECT
    p.proname AS function_name,
    pg_catalog.pg_get_userbyid(p.proowner) AS owner,
    pg_catalog.pg_get_function_identity_arguments(p.oid) AS arguments,
    p.prosecdef AS is_security_definer,
    p.proconfig AS function_config,
    EXISTS (
        SELECT 1
        FROM pg_catalog.aclexplode(
            COALESCE(
                p.proacl,
                pg_catalog.acldefault('f', p.proowner)
            )
        ) AS acl
        WHERE acl.grantee = 0
          AND acl.privilege_type = 'EXECUTE'
    ) AS public_can_execute,
    has_function_privilege('anon', p.oid, 'EXECUTE') AS anon_can_execute,
    has_function_privilege('authenticated', p.oid, 'EXECUTE') AS authenticated_can_execute,
    has_function_privilege('service_role', p.oid, 'EXECUTE') AS service_role_can_execute
FROM pg_catalog.pg_proc p
JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = 'public'
  AND p.proname IN (
      'consume_registered_quota',
      'consume_guest_quota',
      'get_quota_status'
  )
ORDER BY p.proname;
-- Expected:
--   consume_guest_quota(p_guest_id text, p_ip_hash text, p_guest_limit integer, p_ip_limit integer)
--   consume_registered_quota(p_user_id uuid, p_limit integer)
--   get_quota_status(p_role text, p_principal_id text, p_ip_hash text, p_registered_limit integer, p_guest_limit integer, p_ip_limit integer)
--   All 3: is_security_definer = true, function_config = {"search_path=pg_catalog, public"},
--          public_can_execute = false, anon_can_execute = false,
--          authenticated_can_execute = false, service_role_can_execute = true.

-- ----------------------------------------------------------------------------
-- 5. Transaction-Scoped Role Switching Checks (anon / authenticated Denied)
-- ----------------------------------------------------------------------------
-- Note: Supabase SQL Editor runs as `postgres` (admin), not application roles.
-- These blocks temporarily assume `anon` and `authenticated` inside a rolled-back
-- transaction to verify runtime denial on both tables and RPCs.
BEGIN;
DO $$
BEGIN
    SET LOCAL ROLE anon;
    BEGIN
        PERFORM 1 FROM public.guest_daily_quotas LIMIT 1;
        RAISE EXCEPTION 'SECURITY FAILURE: anon was able to SELECT from guest_daily_quotas';
    EXCEPTION WHEN insufficient_privilege THEN
        RAISE NOTICE 'PASS: anon denied direct SELECT on guest_daily_quotas';
    END;

    BEGIN
        PERFORM * FROM public.consume_guest_quota('__role_check__', '__role_ip__', 1, 1);
        RAISE EXCEPTION 'SECURITY FAILURE: anon was able to EXECUTE consume_guest_quota';
    EXCEPTION WHEN insufficient_privilege THEN
        RAISE NOTICE 'PASS: anon denied EXECUTE on consume_guest_quota';
    END;

    RESET ROLE;
    SET LOCAL ROLE authenticated;
    BEGIN
        PERFORM 1 FROM public.registered_daily_quotas LIMIT 1;
        RAISE EXCEPTION 'SECURITY FAILURE: authenticated was able to SELECT from registered_daily_quotas';
    EXCEPTION WHEN insufficient_privilege THEN
        RAISE NOTICE 'PASS: authenticated denied direct SELECT on registered_daily_quotas';
    END;

    BEGIN
        PERFORM * FROM public.consume_registered_quota('00000000-0000-0000-0000-000000000001'::UUID, 1);
        RAISE EXCEPTION 'SECURITY FAILURE: authenticated was able to EXECUTE consume_registered_quota';
    EXCEPTION WHEN insufficient_privilege THEN
        RAISE NOTICE 'PASS: authenticated denied EXECUTE on consume_registered_quota';
    END;

    RESET ROLE;
END;
$$;
ROLLBACK;

-- ----------------------------------------------------------------------------
-- 6. Transactional Functional RPC Verification as service_role (Rolled Back)
-- ----------------------------------------------------------------------------
-- Note: Test rows are rolled back, while BIGSERIAL sequence values (nextval)
--       may advance (harmless gaps). Real user quota records are untouched.
BEGIN;
SET LOCAL ROLE service_role;

-- 6a. Registered user quota: allow 1, reject 2nd when limit=1
SELECT 'registered_allow' AS check_name, *
FROM public.consume_registered_quota('00000000-0000-0000-0000-000000000001'::UUID, 1);

SELECT 'registered_reject' AS check_name, *
FROM public.consume_registered_quota('00000000-0000-0000-0000-000000000001'::UUID, 1);

-- 6b. Guest quota: allow 1, reject 2nd on guest limit without incrementing IP
SELECT 'guest_allow' AS check_name, *
FROM public.consume_guest_quota('__verify_guest_a__', '__verify_ip_hash__', 1, 5);

SELECT 'guest_reject_guest_limit' AS check_name, *
FROM public.consume_guest_quota('__verify_guest_a__', '__verify_ip_hash__', 1, 5);
-- Expected: allowed=false, blocked_by='guest', guest_used=1, ip_used=1 (unchanged!)

-- 6c. Guest IP limit: reject new guest when IP limit=1 without incrementing new guest
SELECT 'guest_reject_ip_limit' AS check_name, *
FROM public.consume_guest_quota('__verify_guest_b__', '__verify_ip_hash__', 5, 1);
-- Expected: allowed=false, blocked_by='ip', guest_used=0 (unchanged!), ip_used=1

-- 6d. Read-only status check does not increment counters
SELECT 'status_registered' AS check_name, *
FROM public.get_quota_status('registered', '00000000-0000-0000-0000-000000000001', '', 1, 5, 15);

SELECT 'status_guest' AS check_name, *
FROM public.get_quota_status('guest', '__verify_guest_a__', '__verify_ip_hash__', 50, 1, 5);

RESET ROLE;
ROLLBACK;
