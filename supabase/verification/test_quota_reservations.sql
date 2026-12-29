-- Run against a disposable PostgreSQL database after applying both migrations.
-- All synthetic checks are rolled back.
BEGIN;

DO $$
BEGIN
    IF has_function_privilege('anon',
        'public.reserve_message_quota(uuid,text,text,text,integer,integer,integer)', 'EXECUTE')
       OR has_function_privilege('authenticated',
        'public.reserve_message_quota(uuid,text,text,text,integer,integer,integer)', 'EXECUTE')
       OR has_function_privilege('anon',
        'public.finish_message_quota(uuid,boolean)', 'EXECUTE')
       OR has_function_privilege('authenticated',
        'public.finish_message_quota(uuid,boolean)', 'EXECUTE')
       OR NOT has_function_privilege('service_role',
        'public.reserve_message_quota(uuid,text,text,text,integer,integer,integer)', 'EXECUTE')
       OR NOT has_function_privilege('service_role',
        'public.finish_message_quota(uuid,boolean)', 'EXECUTE')
       OR has_table_privilege('anon', 'public.message_quota_reservations', 'SELECT')
       OR has_table_privilege('service_role', 'public.message_quota_reservations', 'UPDATE') THEN
        RAISE EXCEPTION 'Reservation privilege check failed';
    END IF;
END;
$$;

SET LOCAL ROLE service_role;
DO $$
DECLARE
    r JSONB;
    v_used INTEGER;
    a UUID := gen_random_uuid();
    b UUID := gen_random_uuid();
    c UUID := gen_random_uuid();
    u UUID := gen_random_uuid();
BEGIN
    r := public.reserve_message_quota(a, 'registered', u::TEXT, '', 2, 5, 15);
    IF r->>'allowed' IS DISTINCT FROM 'true' THEN RAISE EXCEPTION 'Reserve A failed'; END IF;
    r := public.reserve_message_quota(b, 'registered', u::TEXT, '', 2, 5, 15);
    IF r->>'allowed' IS DISTINCT FROM 'true' THEN RAISE EXCEPTION 'Reserve B failed'; END IF;
    r := public.reserve_message_quota(c, 'registered', u::TEXT, '', 2, 5, 15);
    IF r->>'allowed' IS DISTINCT FROM 'false' THEN RAISE EXCEPTION 'Quota overrun'; END IF;
    IF public.finish_message_quota(c, TRUE)->>'state' IS DISTINCT FROM 'missing' THEN
        RAISE EXCEPTION 'Uncharged request was refundable';
    END IF;

    BEGIN
        PERFORM public.reserve_message_quota(a, 'registered', u::TEXT, '', 2, 5, 15);
        RAISE EXCEPTION 'Duplicate reservation accepted';
    EXCEPTION WHEN unique_violation THEN NULL;
    END;
    IF public.finish_message_quota(b, FALSE)->>'state' IS DISTINCT FROM 'completed' THEN
        RAISE EXCEPTION 'Completion failed';
    END IF;
    IF public.finish_message_quota(a, TRUE)->>'state' IS DISTINCT FROM 'refunded' THEN
        RAISE EXCEPTION 'Initial refund failed';
    END IF;
    IF public.finish_message_quota(a, TRUE)->>'state' IS DISTINCT FROM 'refunded' THEN
        RAISE EXCEPTION 'Duplicate refund was not idempotent';
    END IF;
    IF public.finish_message_quota(b, TRUE)->>'state' IS DISTINCT FROM 'completed' THEN
        RAISE EXCEPTION 'Completed reservation state changed';
    END IF;
    SELECT used INTO v_used FROM public.get_quota_status('registered', u::TEXT, '', 2, 5, 15);
    IF v_used IS DISTINCT FROM 1 THEN RAISE EXCEPTION 'Refund changed another charge'; END IF;
END;
$$;
RESET ROLE;

-- Simulate crossing UTC midnight by shifting a reservation and both associated
-- aggregate rows to yesterday. Then consume today's quota for the same guest.
DO $$
DECLARE
    a UUID := gen_random_uuid();
    b UUID := gen_random_uuid();
    g TEXT := gen_random_uuid()::TEXT;
    ip TEXT := gen_random_uuid()::TEXT;
    v_today DATE := (NOW() AT TIME ZONE 'UTC')::DATE;
    v_count INTEGER;
BEGIN
    PERFORM public.reserve_message_quota(a, 'guest', g, ip, 50, 5, 15);
    UPDATE public.message_quota_reservations SET quota_date = v_today - 1 WHERE reservation_id = a;
    UPDATE public.guest_daily_quotas SET quota_date = v_today - 1 WHERE guest_id = g AND quota_date = v_today;
    UPDATE public.guest_ip_daily_quotas SET quota_date = v_today - 1 WHERE ip_hash = ip AND quota_date = v_today;
    PERFORM public.reserve_message_quota(b, 'guest', g, ip, 50, 5, 15);
    IF public.finish_message_quota(a, TRUE)->>'state' IS DISTINCT FROM 'refunded' THEN
        RAISE EXCEPTION 'Midnight refund failed';
    END IF;
    SELECT request_count INTO v_count FROM public.guest_daily_quotas WHERE guest_id = g AND quota_date = v_today - 1;
    IF v_count IS DISTINCT FROM 0 THEN RAISE EXCEPTION 'Original guest date not refunded'; END IF;
    SELECT request_count INTO v_count FROM public.guest_ip_daily_quotas WHERE ip_hash = ip AND quota_date = v_today - 1;
    IF v_count IS DISTINCT FROM 0 THEN RAISE EXCEPTION 'Original IP date not refunded'; END IF;
    SELECT request_count INTO v_count FROM public.guest_daily_quotas WHERE guest_id = g AND quota_date = v_today;
    IF v_count IS DISTINCT FROM 1 THEN RAISE EXCEPTION 'Current day guest charge changed'; END IF;
    SELECT request_count INTO v_count FROM public.guest_ip_daily_quotas WHERE ip_hash = ip AND quota_date = v_today;
    IF v_count IS DISTINCT FROM 1 THEN RAISE EXCEPTION 'Current day IP charge changed'; END IF;

    -- If one counter is missing, neither counter nor the ledger may be changed.
    DELETE FROM public.guest_ip_daily_quotas WHERE ip_hash = ip AND quota_date = v_today;
    BEGIN
        PERFORM public.finish_message_quota(b, TRUE);
        RAISE EXCEPTION 'Invalid guest refund succeeded';
    EXCEPTION WHEN raise_exception THEN
        IF SQLERRM <> 'Guest IP quota reservation counter missing' THEN RAISE; END IF;
    END;
    SELECT request_count INTO v_count FROM public.guest_daily_quotas WHERE guest_id = g AND quota_date = v_today;
    IF v_count IS DISTINCT FROM 1 THEN RAISE EXCEPTION 'Partial guest refund occurred'; END IF;
    IF (SELECT state FROM public.message_quota_reservations WHERE reservation_id = b) IS DISTINCT FROM 'reserved' THEN
        RAISE EXCEPTION 'Failed refund changed ledger';
    END IF;
END;
$$;
ROLLBACK;
