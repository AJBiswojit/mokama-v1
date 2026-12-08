<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_C_architecture.md`

---

## PROMPT 01: Core platform
**Depends on:** 00. **Read:** Part B rules, Part C3-C5.

```text
TASK: Build app/core/* and the shared test foundation.

BUILD
1. config.py: pydantic-settings class with every variable from C5. Add a startup validator: in APP_ENV=prod, fail to start if TEST_PHONE_NUMBERS is set, APP_SECRET is default/short, PAYMENT_MODE=MOCK, or CORS allows "*".
2. db.py: async engine/session factory, a UnitOfWork context manager (one transaction per use-case), helper for SELECT ... FOR UPDATE and SKIP LOCKED, statement timeout and lock timeout settings.
3. redis.py: async client + helper for sliding-window counters.
4. clock.py: Clock protocol, SystemClock, FrozenClock (mutable in tests). Provide FastAPI dependency get_clock().
5. errors.py: AppError base with code, http_status, message_code, details. Subclasses: ValidationFailed, NotFound, Forbidden, Unauthorized, Conflict, InvalidStateTransition, RateLimited, ProviderError, IdempotencyConflict. Exception handlers return the envelope from Part B rule 11 and include request_id.
6. logging.py: structlog JSON logging, request-id middleware (X-Request-ID in and out), masking processor for phone numbers, tokens, OTPs, authorization headers.
7. pagination.py: opaque cursor encode/decode (created_at + id), standard Page[T] schema.
8. idempotency.py: dependency that reads Idempotency-Key, stores key + request hash + response in idempotency_keys (24h), returns the stored response on replay, returns 409 if the same key is used with a different request body.
9. ratelimit.py: dependency factory rate_limit(key_fn, limit, window) using Redis; returns 429 with Retry-After.
10. security.py: sha256, hmac helper, secure random token and numeric code generators (secrets module), Argon2id hash/verify, constant-time compare.
11. i18n.py: message-code catalog loader (en/hi/or JSON files) and helper t(code, lang, **params).
12. Test foundation in tests/conftest.py: isolated test database (create schema from migrations once, truncate between tests), async client fixture, FrozenClock fixture, fake Redis (or real redis in docker), factories base, a helper to assert the error envelope.

TESTS: config validators, error envelope, idempotency replay and conflict, rate limiter window, masking, cursor round-trip.
```

**Done when:** all tests pass, `/readyz` reflects database and redis health, a deliberate error returns the standard envelope.


## V3 mandatory acceptance criteria
Atomic API idempotency, session boundaries, lock order and test DB guards per M7/M8. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
