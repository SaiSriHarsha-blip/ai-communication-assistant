-- ============================================================================
-- MessagePilot — 30-Day Quota Retention Maintenance Script
-- ============================================================================
-- Purpose:
--   Safely purge daily quota records older than 30 UTC days without affecting
--   today's or recent (last 30 days) active quota enforcement.
--
-- Covered Tables:
--   - public.message_quota_reservations (requires reservation migration)
--   - public.registered_daily_quotas
--   - public.guest_daily_quotas
--   - public.guest_ip_daily_quotas
--
-- Safety Guarantees:
--   - Never truncates tables.
--   - Uses database UTC date: (NOW() AT TIME ZONE 'UTC')::DATE - 30.
--   - Wrapped in an explicit transaction (BEGIN ... COMMIT).
--
-- How to Verify & Execute Safely (Manual / Scheduled):
--   1. Preview candidate row counts before deleting (read-only):
--      SELECT 'message_quota_reservations' AS tbl, COUNT(*) AS rows_to_delete
--        FROM public.message_quota_reservations
--       WHERE quota_date < (NOW() AT TIME ZONE 'UTC')::DATE - 30
--      UNION ALL
--      SELECT 'registered_daily_quotas' AS tbl, COUNT(*) AS rows_to_delete
--        FROM public.registered_daily_quotas
--       WHERE quota_date < (NOW() AT TIME ZONE 'UTC')::DATE - 30
--      UNION ALL
--      SELECT 'guest_daily_quotas', COUNT(*)
--        FROM public.guest_daily_quotas
--       WHERE quota_date < (NOW() AT TIME ZONE 'UTC')::DATE - 30
--      UNION ALL
--      SELECT 'guest_ip_daily_quotas', COUNT(*)
--        FROM public.guest_ip_daily_quotas
--       WHERE quota_date < (NOW() AT TIME ZONE 'UTC')::DATE - 30;
--
--   2. Run this script in the Supabase SQL Editor (using a privileged role) or
--      schedule it only if pg_cron is confirmed enabled on your project.
-- ============================================================================

BEGIN;

-- Delete old reservations first, then their counters, in one transaction.
DELETE FROM public.message_quota_reservations
WHERE quota_date < (NOW() AT TIME ZONE 'UTC')::DATE - 30;

DELETE FROM public.registered_daily_quotas
WHERE quota_date < (NOW() AT TIME ZONE 'UTC')::DATE - 30;

DELETE FROM public.guest_daily_quotas
WHERE quota_date < (NOW() AT TIME ZONE 'UTC')::DATE - 30;

DELETE FROM public.guest_ip_daily_quotas
WHERE quota_date < (NOW() AT TIME ZONE 'UTC')::DATE - 30;

COMMIT;

