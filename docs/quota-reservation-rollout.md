# Message generation quota reservations

A successful generation costs one daily quota unit. A clarification, rejected request, or failed generation with a confirmed refund costs zero. Rate limiting still applies to every HTTP request: refunds do not undo rate-limit counters.

## Flow

1. Authenticate, validate input, and resolve clarification.
2. Generate a unique reservation UUID on the backend, never accepting a client-supplied refund identifier.
3. Reserve quota and record the charge in a single database transaction. The existing daily counter RPCs retain their concurrency and cap protections.
4. Generate the message. On failure, refund the reservation; on success, mark it completed.
5. A repeated settlement returns the original terminal state and cannot decrement a different charge. Guest refunds reverse both the guest and IP counters using the reservation's original UTC date.

Only backend service credentials may execute the reservation/settlement RPCs. The ledger stores no raw messages, raw IP addresses, or API credentials.

## Rollout order

- Test the new migration against disposable/staging PostgreSQL, and verify privileges and quota behavior.
- Apply `supabase/migrations/20261229000000_add_message_quota_reservations.sql` using an authorized database migration process **before** deploying the updated backend. Old backend versions can continue using the existing consume RPCs.
- Deploy the backend and perform end-to-end tests against staging Gemini and Supabase, including guest/registered accounts and forced generation failure.
- Deploy the updated retention script only after the migration. Scheduling is separate work.

If the backend is rolled back, leave the additive migration and ledger in place; do not drop the ledger while newer backend instances might still settle reservations.

## Failure handling and limitations

Settlement retries once using the same reservation UUID. A generation failure still returns its original error if the refund cannot be confirmed; a successful generation is returned even if completion marking fails. In a database outage, ambiguous reservation response, or process crash, a reservation may remain charged until the daily reset. This deliberately fails closed, rather than allowing unrestricted generation or refunding a different request. Pending reservations must not be blindly refunded based on age: the provider could have succeeded. Reliable reconciliation across process crashes or prolonged outages is a separate enhancement. A daily quota counts successful user-visible generations, not necessarily billed provider calls, so the request rate limiter must remain active.

The database test job uses disposable PostgreSQL, not a production Supabase project. The mock backend tests exercise PostgREST payloads but do not establish live hosted integration.

## Test entry points

- Backend tests: `python -m pytest -q --no-cov`
- Transaction and privilege checks: `supabase/verification/test_quota_reservations.sql`
- Concurrent real database checks: `supabase/verification/test_quota_concurrency.py` (disposable CI container only)
