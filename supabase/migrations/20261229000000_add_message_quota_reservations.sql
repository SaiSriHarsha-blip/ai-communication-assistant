-- Atomic, server-only reservation and settlement for message generation.
-- Apply AFTER 20261129000000_create_quota_tables.sql, BEFORE the new backend.
-- Existing quota counters and RPC signatures remain unchanged.
BEGIN;

CREATE TABLE public.message_quota_reservations (
    reservation_id UUID PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('registered', 'guest')),
    principal_id TEXT NOT NULL,
    ip_hash TEXT,
    quota_date DATE NOT NULL,
    state TEXT NOT NULL DEFAULT 'reserved'
        CHECK (state IN ('reserved', 'completed', 'refunded')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    settled_at TIMESTAMPTZ,
    CHECK ((role = 'registered' AND ip_hash IS NULL)
        OR (role = 'guest' AND ip_hash IS NOT NULL AND ip_hash <> ''))
);

CREATE INDEX idx_message_quota_reservations_date
    ON public.message_quota_reservations (quota_date);
ALTER TABLE public.message_quota_reservations ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.message_quota_reservations
    FROM PUBLIC, anon, authenticated, service_role;

CREATE FUNCTION public.reserve_message_quota(
    p_reservation_id UUID,
    p_role TEXT,
    p_principal_id TEXT,
    p_ip_hash TEXT,
    p_registered_limit INTEGER,
    p_guest_limit INTEGER,
    p_ip_limit INTEGER
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
DECLARE
    v_date DATE := (NOW() AT TIME ZONE 'UTC')::DATE;
    v_result JSONB;
BEGIN
    IF p_role IS NULL OR p_role NOT IN ('registered', 'guest')
        OR p_reservation_id IS NULL OR p_principal_id IS NULL
        OR btrim(p_principal_id) = ''
        OR (p_role = 'guest' AND (p_ip_hash IS NULL OR btrim(p_ip_hash) = ''))
        OR p_registered_limit IS NULL OR p_registered_limit <= 0
        OR p_guest_limit IS NULL OR p_guest_limit <= 0
        OR p_ip_limit IS NULL OR p_ip_limit <= 0 THEN
        RAISE EXCEPTION 'Invalid quota reservation parameters' USING ERRCODE = '22023';
    END IF;

    -- The primary key rejects duplicate reservations before any counter changes.
    -- The ledger insert and existing consume RPC execute in the same transaction.
    INSERT INTO public.message_quota_reservations
        (reservation_id, role, principal_id, ip_hash, quota_date)
    VALUES (p_reservation_id, p_role, p_principal_id,
        CASE WHEN p_role = 'guest' THEN p_ip_hash ELSE NULL END, v_date)
    ON CONFLICT (reservation_id) DO NOTHING;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Quota reservation already exists' USING ERRCODE = '23505';
    END IF;

    IF p_role = 'registered' THEN
        SELECT to_jsonb(r) INTO STRICT v_result
        FROM public.consume_registered_quota(p_principal_id::UUID, p_registered_limit) AS r;
    ELSE
        SELECT to_jsonb(r) INTO STRICT v_result
        FROM public.consume_guest_quota(
            p_principal_id, p_ip_hash, p_guest_limit, p_ip_limit
        ) AS r;
    END IF;

    IF NOT (v_result->>'allowed')::BOOLEAN THEN
        -- A rejected request has no refundable charge.
        DELETE FROM public.message_quota_reservations
        WHERE reservation_id = p_reservation_id;
    END IF;
    RETURN v_result;
END;
$$;

CREATE FUNCTION public.finish_message_quota(
    p_reservation_id UUID,
    p_refund BOOLEAN
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
DECLARE
    v_res public.message_quota_reservations%ROWTYPE;
    v_guest_key BIGINT;
    v_ip_key BIGINT;
    v_state TEXT;
BEGIN
    IF p_reservation_id IS NULL OR p_refund IS NULL THEN
        RAISE EXCEPTION 'Invalid quota settlement parameters' USING ERRCODE = '22023';
    END IF;

    -- Serialize settlement attempts for the same reservation. Returning the
    -- already-settled state makes retries idempotent, even after response loss.
    SELECT * INTO v_res FROM public.message_quota_reservations
    WHERE reservation_id = p_reservation_id
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('state', 'missing');
    END IF;
    IF v_res.state <> 'reserved' THEN
        RETURN jsonb_build_object('state', v_res.state);
    END IF;

    IF p_refund THEN
        IF v_res.role = 'registered' THEN
            UPDATE public.registered_daily_quotas
            SET request_count = request_count - 1, updated_at = NOW()
            WHERE user_id = v_res.principal_id::UUID
                AND quota_date = v_res.quota_date AND request_count > 0;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Registered quota reservation counter missing';
            END IF;
        ELSE
            -- Use the same advisory locks and ascending order as consume_guest_quota.
            -- Always use the saved UTC date and IP hash, not the current request.
            v_guest_key := hashtextextended(
                'guest:' || v_res.principal_id || ':' || v_res.quota_date::TEXT, 0);
            v_ip_key := hashtextextended(
                'ip:' || v_res.ip_hash || ':' || v_res.quota_date::TEXT, 0);
            PERFORM pg_advisory_xact_lock(LEAST(v_guest_key, v_ip_key));
            IF v_guest_key <> v_ip_key THEN
                PERFORM pg_advisory_xact_lock(GREATEST(v_guest_key, v_ip_key));
            END IF;

            UPDATE public.guest_daily_quotas
            SET request_count = request_count - 1, updated_at = NOW()
            WHERE guest_id = v_res.principal_id
                AND quota_date = v_res.quota_date AND request_count > 0;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Guest quota reservation counter missing';
            END IF;

            UPDATE public.guest_ip_daily_quotas
            SET request_count = request_count - 1, updated_at = NOW()
            WHERE ip_hash = v_res.ip_hash
                AND quota_date = v_res.quota_date AND request_count > 0;
            IF NOT FOUND THEN
                -- Raising rolls back the guest decrement as well.
                RAISE EXCEPTION 'Guest IP quota reservation counter missing';
            END IF;
        END IF;
        v_state := 'refunded';
    ELSE
        v_state := 'completed';
    END IF;

    UPDATE public.message_quota_reservations
    SET state = v_state, settled_at = NOW()
    WHERE reservation_id = p_reservation_id;
    RETURN jsonb_build_object('state', v_state);
END;
$$;

REVOKE ALL ON FUNCTION public.reserve_message_quota(UUID, TEXT, TEXT, TEXT, INTEGER, INTEGER, INTEGER)
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.finish_message_quota(UUID, BOOLEAN)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.reserve_message_quota(UUID, TEXT, TEXT, TEXT, INTEGER, INTEGER, INTEGER)
    TO service_role;
GRANT EXECUTE ON FUNCTION public.finish_message_quota(UUID, BOOLEAN)
    TO service_role;

COMMIT;
