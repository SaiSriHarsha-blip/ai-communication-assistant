-- ============================================================================
-- MessagePilot — Phase 1C: Persistent Daily Quota Tables & Atomic RPCs
-- ============================================================================
-- Retention Policy:
--   Rows older than 30 days (quota_date < (NOW() AT TIME ZONE 'UTC')::DATE - 30)
--   contain only daily aggregate counts and HMAC-hashed IP identifiers and can
--   be purged periodically via scheduled SQL / pg_cron without affecting active
--   daily limits.
-- ============================================================================

-- 1. Registered-User Daily Quotas
CREATE TABLE IF NOT EXISTS public.registered_daily_quotas (
    id BIGSERIAL PRIMARY KEY,
    user_id UUID NOT NULL,
    quota_date DATE NOT NULL,
    request_count INTEGER NOT NULL DEFAULT 0 CHECK (request_count >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_registered_daily_quotas_user_date UNIQUE (user_id, quota_date)
);

CREATE INDEX IF NOT EXISTS idx_registered_daily_quotas_date
    ON public.registered_daily_quotas (quota_date);

-- 2. Guest-Session Daily Quotas
CREATE TABLE IF NOT EXISTS public.guest_daily_quotas (
    id BIGSERIAL PRIMARY KEY,
    guest_id TEXT NOT NULL,
    quota_date DATE NOT NULL,
    request_count INTEGER NOT NULL DEFAULT 0 CHECK (request_count >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_guest_daily_quotas_guest_date UNIQUE (guest_id, quota_date)
);

CREATE INDEX IF NOT EXISTS idx_guest_daily_quotas_date
    ON public.guest_daily_quotas (quota_date);

-- 3. Guest IP Daily Quotas (HMAC-SHA256 derived ip_hash only; never raw IP)
CREATE TABLE IF NOT EXISTS public.guest_ip_daily_quotas (
    id BIGSERIAL PRIMARY KEY,
    ip_hash TEXT NOT NULL,
    quota_date DATE NOT NULL,
    request_count INTEGER NOT NULL DEFAULT 0 CHECK (request_count >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_guest_ip_daily_quotas_ip_date UNIQUE (ip_hash, quota_date)
);

CREATE INDEX IF NOT EXISTS idx_guest_ip_daily_quotas_date
    ON public.guest_ip_daily_quotas (quota_date);

-- 4. Row-Level Security & Least-Privilege Table/Sequence Grants
ALTER TABLE public.registered_daily_quotas ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.guest_daily_quotas ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.guest_ip_daily_quotas ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.registered_daily_quotas FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.guest_daily_quotas FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.guest_ip_daily_quotas FROM PUBLIC, anon, authenticated;

REVOKE ALL ON SEQUENCE public.registered_daily_quotas_id_seq FROM PUBLIC, anon, authenticated;
REVOKE ALL ON SEQUENCE public.guest_daily_quotas_id_seq FROM PUBLIC, anon, authenticated;
REVOKE ALL ON SEQUENCE public.guest_ip_daily_quotas_id_seq FROM PUBLIC, anon, authenticated;

GRANT ALL ON TABLE public.registered_daily_quotas TO service_role;
GRANT ALL ON TABLE public.guest_daily_quotas TO service_role;
GRANT ALL ON TABLE public.guest_ip_daily_quotas TO service_role;

GRANT USAGE, SELECT ON SEQUENCE public.registered_daily_quotas_id_seq TO service_role;
GRANT USAGE, SELECT ON SEQUENCE public.guest_daily_quotas_id_seq TO service_role;
GRANT USAGE, SELECT ON SEQUENCE public.guest_ip_daily_quotas_id_seq TO service_role;

-- 5. Atomic Quota Consumption: Registered User (Database UTC Date)
CREATE OR REPLACE FUNCTION public.consume_registered_quota(
    p_user_id UUID,
    p_limit INTEGER
)
RETURNS TABLE (
    allowed BOOLEAN,
    used INTEGER,
    remaining INTEGER,
    limit_value INTEGER
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
DECLARE
    v_quota_date DATE := (NOW() AT TIME ZONE 'UTC')::DATE;
    v_count INTEGER;
BEGIN
    IF p_limit <= 0 THEN
        RETURN QUERY SELECT FALSE, 0, 0, p_limit;
        RETURN;
    END IF;

    INSERT INTO public.registered_daily_quotas (user_id, quota_date, request_count)
    VALUES (p_user_id, v_quota_date, 1)
    ON CONFLICT (user_id, quota_date) DO UPDATE
        SET request_count = public.registered_daily_quotas.request_count + 1,
            updated_at = NOW()
        WHERE public.registered_daily_quotas.request_count < p_limit
    RETURNING request_count INTO v_count;

    IF FOUND THEN
        RETURN QUERY SELECT TRUE, v_count, GREATEST(p_limit - v_count, 0), p_limit;
        RETURN;
    END IF;

    SELECT request_count INTO v_count
    FROM public.registered_daily_quotas
    WHERE user_id = p_user_id AND quota_date = v_quota_date;

    RETURN QUERY SELECT FALSE, COALESCE(v_count, p_limit), 0, p_limit;
END;
$$;

-- 6. Atomic Quota Consumption: Guest Session + Guest IP (All-or-Nothing, Database UTC Date)
CREATE OR REPLACE FUNCTION public.consume_guest_quota(
    p_guest_id TEXT,
    p_ip_hash TEXT,
    p_guest_limit INTEGER,
    p_ip_limit INTEGER
)
RETURNS TABLE (
    allowed BOOLEAN,
    blocked_by TEXT,
    guest_used INTEGER,
    guest_remaining INTEGER,
    guest_limit INTEGER,
    ip_used INTEGER,
    ip_remaining INTEGER,
    ip_limit INTEGER
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
DECLARE
    v_quota_date DATE := (NOW() AT TIME ZONE 'UTC')::DATE;
    v_guest_lock_key BIGINT;
    v_ip_lock_key BIGINT;
    v_guest_count INTEGER;
    v_ip_count INTEGER;
BEGIN
    v_guest_lock_key := hashtextextended(
        'guest:' || p_guest_id || ':' || v_quota_date::TEXT,
        0
    );
    v_ip_lock_key := hashtextextended(
        'ip:' || p_ip_hash || ':' || v_quota_date::TEXT,
        0
    );

    -- Global ascending numeric lock ordering prevents deadlocks regardless of
    -- lock acquisition order across concurrent transactions. If both 64-bit
    -- keys are equal, acquire the lock once without redundant re-acquisition.
    IF v_guest_lock_key < v_ip_lock_key THEN
        PERFORM pg_advisory_xact_lock(v_guest_lock_key);
        PERFORM pg_advisory_xact_lock(v_ip_lock_key);
    ELSIF v_ip_lock_key < v_guest_lock_key THEN
        PERFORM pg_advisory_xact_lock(v_ip_lock_key);
        PERFORM pg_advisory_xact_lock(v_guest_lock_key);
    ELSE
        PERFORM pg_advisory_xact_lock(v_guest_lock_key);
    END IF;

    INSERT INTO public.guest_daily_quotas (guest_id, quota_date, request_count)
    VALUES (p_guest_id, v_quota_date, 0)
    ON CONFLICT (guest_id, quota_date) DO NOTHING;

    INSERT INTO public.guest_ip_daily_quotas (ip_hash, quota_date, request_count)
    VALUES (p_ip_hash, v_quota_date, 0)
    ON CONFLICT (ip_hash, quota_date) DO NOTHING;

    SELECT request_count INTO v_guest_count
    FROM public.guest_daily_quotas
    WHERE guest_id = p_guest_id AND quota_date = v_quota_date
    FOR UPDATE;

    SELECT request_count INTO v_ip_count
    FROM public.guest_ip_daily_quotas
    WHERE ip_hash = p_ip_hash AND quota_date = v_quota_date
    FOR UPDATE;

    IF v_guest_count >= p_guest_limit THEN
        RETURN QUERY SELECT
            FALSE,
            'guest'::TEXT,
            v_guest_count,
            0,
            p_guest_limit,
            v_ip_count,
            GREATEST(p_ip_limit - v_ip_count, 0),
            p_ip_limit;
        RETURN;
    END IF;

    IF v_ip_count >= p_ip_limit THEN
        RETURN QUERY SELECT
            FALSE,
            'ip'::TEXT,
            v_guest_count,
            GREATEST(p_guest_limit - v_guest_count, 0),
            p_guest_limit,
            v_ip_count,
            0,
            p_ip_limit;
        RETURN;
    END IF;

    UPDATE public.guest_daily_quotas
    SET request_count = request_count + 1, updated_at = NOW()
    WHERE guest_id = p_guest_id AND quota_date = v_quota_date
    RETURNING request_count INTO v_guest_count;

    UPDATE public.guest_ip_daily_quotas
    SET request_count = request_count + 1, updated_at = NOW()
    WHERE ip_hash = p_ip_hash AND quota_date = v_quota_date
    RETURNING request_count INTO v_ip_count;

    RETURN QUERY SELECT
        TRUE,
        NULL::TEXT,
        v_guest_count,
        GREATEST(p_guest_limit - v_guest_count, 0),
        p_guest_limit,
        v_ip_count,
        GREATEST(p_ip_limit - v_ip_count, 0),
        p_ip_limit;
END;
$$;

-- 7. Read-Only Quota Status Check (Database UTC Date, Does NOT increment counters)
CREATE OR REPLACE FUNCTION public.get_quota_status(
    p_role TEXT,
    p_principal_id TEXT,
    p_ip_hash TEXT,
    p_registered_limit INTEGER,
    p_guest_limit INTEGER,
    p_ip_limit INTEGER
)
RETURNS TABLE (
    used INTEGER,
    remaining INTEGER,
    limit_value INTEGER
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
DECLARE
    v_quota_date DATE := (NOW() AT TIME ZONE 'UTC')::DATE;
    v_used INTEGER := 0;
    v_ip_used INTEGER := 0;
    v_effective_remaining INTEGER := 0;
BEGIN
    IF p_role = 'registered' THEN
        SELECT COALESCE(request_count, 0) INTO v_used
        FROM public.registered_daily_quotas
        WHERE user_id = p_principal_id::UUID AND quota_date = v_quota_date;

        v_used := COALESCE(v_used, 0);
        RETURN QUERY SELECT v_used, GREATEST(p_registered_limit - v_used, 0), p_registered_limit;
        RETURN;
    END IF;

    SELECT COALESCE(request_count, 0) INTO v_used
    FROM public.guest_daily_quotas
    WHERE guest_id = p_principal_id AND quota_date = v_quota_date;

    SELECT COALESCE(request_count, 0) INTO v_ip_used
    FROM public.guest_ip_daily_quotas
    WHERE ip_hash = p_ip_hash AND quota_date = v_quota_date;

    v_used := COALESCE(v_used, 0);
    v_ip_used := COALESCE(v_ip_used, 0);
    v_effective_remaining := LEAST(
        GREATEST(p_guest_limit - v_used, 0),
        GREATEST(p_ip_limit - v_ip_used, 0)
    );

    RETURN QUERY SELECT v_used, v_effective_remaining, p_guest_limit;
END;
$$;

REVOKE ALL ON FUNCTION public.consume_registered_quota(UUID, INTEGER) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.consume_guest_quota(TEXT, TEXT, INTEGER, INTEGER) FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.get_quota_status(TEXT, TEXT, TEXT, INTEGER, INTEGER, INTEGER) FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.consume_registered_quota(UUID, INTEGER) TO service_role;
GRANT EXECUTE ON FUNCTION public.consume_guest_quota(TEXT, TEXT, INTEGER, INTEGER) TO service_role;
GRANT EXECUTE ON FUNCTION public.get_quota_status(TEXT, TEXT, TEXT, INTEGER, INTEGER, INTEGER) TO service_role;
