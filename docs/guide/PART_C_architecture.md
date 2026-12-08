> V3: read [Part M](PART_M_v3_contracts.md) alongside this part. It supersedes conflicting legacy wording.

# PART C: ARCHITECTURE AND CONVENTIONS

## C1. Components

```text
Clients (web app, later mobile)
        |
   [ FastAPI API ]  x N instances (stateless)
     |      |      |
 PostgreSQL Redis  Object storage (private, S3 compatible)
     |      |
 [ Worker process(es) ]
   - ARQ job queue (send SMS, call AI, call payment provider, email)
   - Scheduler loop (every 15-30 s): runs due rows from scheduled_actions
   - Outbox publisher (sends outbox_events reliably)
        |
 External: SMS/WhatsApp provider, Payment provider, STT/TTS provider, LLM provider
```

- **API process** answers requests. It never waits on slow external calls inside a transaction.
- **Worker process** runs queued jobs, the scheduler loop, and the outbox publisher. Run at least one. Running two is safe because every action is claimed with `FOR UPDATE SKIP LOCKED`.
- **Redis** holds OTP hashes, rate-limit counters, short-lived caches, and pub/sub for realtime.

## C2. Repository structure

```text
mokama-backend/
  docs/
    BUILD_GUIDE.md          (this file)
    DECISIONS.md            (assumptions the AI or you made)
    CHANGELOG.md
  app/
    main.py                 (create_app, routers, middleware, lifespan)
    core/
      config.py             (pydantic-settings, all env vars)
      db.py                 (engine, session, unit-of-work)
      redis.py
      security.py           (hashing, tokens, HMAC helpers)
      errors.py             (exception classes + handlers)
      logging.py            (structlog setup, masking)
      clock.py              (Clock interface, SystemClock, FrozenClock)
      pagination.py
      idempotency.py
      ratelimit.py
      ids.py                (UUID helpers)
      i18n.py               (message codes, default texts en/hi/or)
    modules/
      auth/                 (router, service, repo, schemas, otp, sessions, pin)
      users/                (users, roles, profiles, documents, consents)
      admin_auth/
      reference/            (locations, trades, categories)
      notifications/
      honour/
      scheduler/
      jobs/
      discovery/            (search + ranking)
      requests/             (job requests + booking)
      payments/             (ledger, provider interface, escrow, webhooks, reconciliation)
        providers/          (base.py, mock.py, cashfree.py, razorpay.py)
      work/                 (per_day.py, hourly.py)
      disputes/
      admin_console/
      ai/                   (stt, tts, job_parse, summaries, flags)
      privacy/              (data requests, retention)
    workers/
      arq_app.py
      scheduler_loop.py
      outbox_publisher.py
    db/
      models/               (SQLAlchemy models by area)
      migrations/           (Alembic)
      seeds/
  tests/
    unit/ integration/ concurrency/ e2e/ factories/
  scripts/
    import_locations.py  seed_reference.py  create_super_admin.py
  docker/  Dockerfile  docker-compose.yml  docker-compose.test.yml
  pyproject.toml  .env.example  Makefile  .github/workflows/ci.yml
```

## C3. Layering and transaction rules
- A **router** parses input, calls one service method, returns a schema.
- A **service** owns one database transaction per use-case (unit of work). It checks permissions, loads rows with locks where needed, applies a state transition, writes event rows, writes outbox events, then commits.
- A **repository** holds SQL only.
- **Domain events** (for example `JobAccepted`) are written to `outbox_events` in the same transaction. The outbox publisher delivers notifications, realtime messages, and provider calls afterwards.
- **Row locking order** to prevent deadlocks: always lock in this order: `jobs` → `job_requests` → `work_days`/`hourly_sessions` → `escrow_tranches` → `disputes`.

## C4. Conventions
- **IDs:** UUID primary keys (`gen_random_uuid()`). Human-friendly job codes like `JOB-2026-000123` stored separately.
- **Money:** `BIGINT` paise. Field names end in `_paise`. API also uses paise (integers).
- **Time:** `timestamptz`. Dates for work days are `date` in Asia/Kolkata. Store the job time zone as `Asia/Kolkata` constant.
- **Soft delete:** `deleted_at timestamptz NULL` on users and profiles. Financial and audit tables are never deleted.
- **Enums:** use PostgreSQL enum types or `text` with `CHECK`. Pick one and keep it consistent. This guide writes them as text with allowed values.
- **API:** prefix `/api/v1`. JSON only. snake_case. Cursor pagination (`?limit=20&cursor=...`).
- **Auth header:** `Authorization: Bearer <access_token>`.
- **Error envelope:** see Part B rule 11. Machine-readable `code` (for example `JOB_ALREADY_TAKEN`) and the frontend picks the translated text.
- **Request ID:** accept `X-Request-ID` or generate one, return it in every response, include it in every log line.
- **Idempotency:** header `Idempotency-Key` on payment and state-changing endpoints. Store key + request hash + response in `idempotency_keys` for 24 hours.
- **Language:** `Accept-Language` header or the user's saved language. Notification templates exist for `en`, `hi`, `or`.

## C5. Environment variables (put every one in `.env.example`)

| Group | Variables |
|---|---|
| App | `APP_ENV` (dev/test/prod), `APP_SECRET`, `ALLOWED_ORIGINS`, `LOG_LEVEL` |
| Database | `DATABASE_URL`, `DB_POOL_SIZE` |
| Redis | `REDIS_URL` |
| Auth | `JWT_SECRETS` (comma list, first signs, all verify), `ACCESS_TTL_SECONDS`, `REFRESH_TTL_DAYS`, `OTP_HMAC_SECRET`, `TEST_PHONE_NUMBERS` (dev/test only, forbidden in prod) |
| OTP delivery | `SMS_PROVIDER` (console/real), `SMS_API_KEY`, `WHATSAPP_PROVIDER`, `OTP_SENDER_ID`, `OTP_TEMPLATE_ID` |
| Bot check | `CAPTCHA_PROVIDER`, `CAPTCHA_SECRET` |
| Storage | `S3_ENDPOINT`, `S3_BUCKET`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `MAX_UPLOAD_MB` |
| Payments | `PAYMENT_MODE` (MOCK/ESCROW/RECORD_ONLY), `PAYMENT_PROVIDER`, `PAYMENT_KEY_ID`, `PAYMENT_KEY_SECRET`, `PAYMENT_WEBHOOK_SECRET`, `FUNDING_MODE`, `GATEWAY_FEE_PAYER` |
| AI | `STT_PROVIDER`, `TTS_PROVIDER`, `LLM_PROVIDER`, keys, `AI_ENABLED` |
| Observability | `SENTRY_DSN`, `METRICS_ENABLED` |
| Safety | `ENFORCE_NO_TEST_NUMBERS_IN_PROD=true` (app refuses to start if violated) |

The app must **refuse to start** in `prod` if `TEST_PHONE_NUMBERS` is set, or if `APP_SECRET` is a default value.
