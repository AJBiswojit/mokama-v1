> V3: read [Part M](PART_M_v3_contracts.md) alongside this part. It supersedes conflicting legacy wording.

# PART D: DATABASE DESIGN

Notation: `col type [rules]`. All tables have `id uuid PK default gen_random_uuid()`, `created_at timestamptz default now()` and `updated_at timestamptz` unless stated otherwise. `FK` means foreign key. Add indexes on every FK and on the filters named below.

## D1. Identity and accounts

**users**
- `phone_e164 text UNIQUE NOT NULL` (+91 only for now)
- `phone_verified_at timestamptz`
- `email text NULL UNIQUE` (optional, verified separately), `email_verified_at`
- `language text default 'en'` CHECK in (en, hi, or)
- `status text` CHECK in (phone_verified, profile_incomplete, under_review, active, rejected, suspended, deleted) default phone_verified
- `status_reason text`, `status_changed_at`, `status_changed_by uuid NULL`
- `pin_hash text NULL`, `pin_failed_count int default 0`, `pin_locked_until timestamptz`
- `last_login_at`, `deleted_at`
- Index: `(status)`, `(deleted_at)`

**user_roles**
- `user_id FK`, `role text` CHECK in (worker, employer), UNIQUE `(user_id, role)`
- `role_status text` CHECK in (incomplete, under_review, active, rejected, suspended) (each role has its own approval)

**worker_profiles** (one per user who has the worker role)
- `user_id UNIQUE FK`
- `full_name text NULL until submission`, `date_of_birth date NULL` (needed before hireable), `gender text NULL` (optional)
- `photo_file_id FK files NULL`
- `primary_trade_id FK trades`, `experience_years smallint`
- `state_id, district_id, block_id FK`, `locality_text text NULL`, `pincode char(6) NULL`
- `is_available boolean default false`, `available_updated_at`
- `honour_score smallint default 50` CHECK 0..100
- `honour_label text` (derived, stored for sorting)
- `jobs_completed int default 0`, `no_shows int default 0`, `no_responses int default 0`
- `avg_response_seconds int NULL`
- `verification_level smallint default 0` CHECK 0..2
- `profile_completeness smallint` (0-100)
- Indexes: `(district_id, is_available)`, `(block_id, is_available)`, `(honour_score DESC)`, `(pincode)`

**worker_trades** (up to 3 trades per worker)
- `worker_id FK`, `trade_id FK`, `is_primary boolean`, UNIQUE `(worker_id, trade_id)`, index `(trade_id)`

**employer_profiles**
- `user_id UNIQUE FK`, `employer_type text` CHECK in (individual, organisation)
- `display_name text NULL until submission` (person name or org name)
- `contact_person_name text NULL`, `contact_person_role text NULL` (organisations)
- `category_id FK employer_categories NULL`
- `state_id, district_id, block_id FK`, `pincode char(6) NULL`, `address_text text NULL`
- `gst_number text NULL`, `gst_verified boolean default false`, `labour_licence_number text NULL`
- `honour_score smallint default 50`, `honour_label text`
- `jobs_posted int`, `jobs_completed int`, `late_fundings int`, `avg_approval_seconds int NULL`
- `verification_level smallint default 0`

**files**
- `owner_user_id FK`, `purpose text` (profile_photo, id_document, labour_card, dispute_evidence, gst_doc)
- `storage_key text UNIQUE`, `content_type text`, `size_bytes int`, `sha256 text`
- `is_private boolean default true`, `scanned_status text default 'pending'`, `deleted_at`

**verification_documents**
- `user_id FK`, `role text`, `doc_type text` (labour_card, e_shram, gst, other_id), `doc_number_masked text NULL`, `file_id FK`
- `status text` (pending, accepted, rejected), `reviewed_by FK admin_users`, `reviewed_at`, `reject_reason`
- Rule: **never store Aadhaar numbers**. Reject uploads of that type unless legal review approves.

**consents**
- `user_id FK`, `consent_type text` (terms, privacy_notice, data_processing, marketing, location)
- `version text`, `language text`, `granted boolean`, `granted_at`, `withdrawn_at NULL`, `ip_hash text`, `user_agent text`
- Index `(user_id, consent_type)`

**auth_sessions** (refresh tokens)
- `user_id FK`, `family_id uuid`, `token_hash text UNIQUE` (SHA-256 of random 256-bit token)
- `device_label text`, `ip_hash`, `user_agent`, `issued_at`, `expires_at`, `rotated_at NULL`, `revoked_at NULL`, `revoke_reason text`
- Index `(user_id)`, `(family_id)`

**otp_events** (log only; the real code lives in Redis)
- `phone_hash text` (HMAC), `purpose text`, `channel text`, `provider_message_id text`, `status text`, `ip_hash`, `created_at`
- Used for fraud analysis and cost control. Delete after 30 days.

**admin_users**
- `email citext UNIQUE`, `full_name`, `password_hash` (Argon2id), `role text` CHECK in (super_admin, moderator, support)
- `totp_secret_encrypted text`, `totp_enabled boolean`, `backup_codes_hash text[]`
- `status text` (active, disabled), `failed_login_count`, `locked_until`, `last_login_at`

**admin_sessions**: same shape as `auth_sessions`, with `admin_id`, idle timeout 30 minutes.

## D2. Reference data

- **states**: `code text UNIQUE` (OD), `name_en`, `name_hi`, `name_or`
- **districts**: `state_id FK`, `code`, `name_en/hi/or`, UNIQUE `(state_id, name_en)`
- **blocks**: `district_id FK`, `name_en/hi/or`, `pincode_hint char(6) NULL`
- **pincodes** (optional): `pincode char(6) PK`, `district_id FK`, `block_id FK NULL`
- **trades**: `slug text UNIQUE`, `name_en/hi/or`, `is_active`, `sort_order`
- **employer_categories**: `slug`, `name_en/hi/or`, `is_active`
- **settings**: `key text UNIQUE`, `value jsonb`, `description`, `updated_by`, `updated_at` (all tunable numbers in Appendix A live here, loaded with a 60-second cache)

## D3. Jobs and requests

**jobs**
- `code text UNIQUE` (JOB-2026-000123), `employer_id FK users`, `employer_profile_id FK`
- `title text`, `description text`, `trade_id FK`
- `job_type text` CHECK in (per_day, per_hour)
- `start_date date`, `end_date date` (equals start for one day), `start_time time`, `shift_end_time time NULL`
- Per-day: `wage_per_day_paise bigint`, `days_count smallint` (derived)
- Per-hour: `rate_per_hour_paise bigint`, `max_hours numeric(4,1)` (funded cap)
- `state_id, district_id, block_id FK`, `address_text`, `pincode`
- `workers_needed smallint default 1` (**fixed at 1 in version 1**; column exists for later)
- `status text` CHECK in (OPEN, REQUEST_PENDING, ACCEPTED_AWAITING_FUNDING, BOOKED, IN_PROGRESS, COMPLETED, CANCELLED, EXPIRED, DISPUTED)
- `assigned_worker_id FK users NULL`, `assigned_at`
- `cancelled_by text NULL`, `cancel_reason text`, `cancelled_at`
- `funding_mode text` (per_day_tranche, full_upfront)
- `is_hidden boolean default false` (moderation), `visibility_expires_at`
- `version int` (optimistic check in addition to row locks)
- **Constraint** (no double-booking of a worker, using `btree_gist`):
  Use booking_reservations exclusion constraint in Part M; do not use the former date-only constraint on jobs.
- **Check:** `employer_id <> assigned_worker_id`
- Indexes: `(status, district_id, trade_id)`, `(employer_id, status)`, `(assigned_worker_id, status)`, `(start_date)`

**job_status_events** (append-only history)
- `job_id FK`, `from_status`, `to_status`, `actor_type` (system, worker, employer, admin), `actor_id`, `reason`, `meta jsonb`, `created_at`

**job_requests**
- `job_id FK`, `worker_id FK users`, `employer_id FK users`
- `status text` CHECK in (PENDING, ACCEPTED, REJECTED, EXPIRED, WITHDRAWN)
- `sent_at`, `expires_at`, `responded_at`, `response_seconds int`
- `source text` (employer_search, match_blast)
- **Unique partial index:** `UNIQUE (job_id) WHERE status = 'PENDING'` (one live request per job)
- **Unique partial index:** `UNIQUE (job_id, worker_id)` (a worker can be asked once per job; retry needs an admin or a new job)
- Index `(worker_id, status, expires_at)`

**match_blasts** (record of automatic match messages)
- `job_id FK`, `worker_id FK`, `tier text` (block, district, pincode), `channel`, `sent_at`, UNIQUE `(job_id, worker_id)`

**job_interests** (worker taps "I am interested"; this is not an assignment)
- `job_id FK`, `worker_id FK users`, `status text` (ACTIVE, WITHDRAWN, REQUESTED), UNIQUE `(job_id, worker_id)`
- Rate limit: 20 new interests per worker per day. Employer must still send a request. Index `(job_id, status)`.

## D4. Work execution

**work_days** (per-day jobs: one row per working day, created when the job is booked)
- `job_id FK`, `work_date date`, `agreed_wage_paise bigint`
- `status text` CHECK in (SCHEDULED, UNFUNDED, WORKER_ARRIVED, ARRIVAL_CONFIRMED, WORK_FINISHED, APPROVED, AUTO_APPROVED, ABSENT, NO_SHOW, CANCELLED, DISPUTED, PAID)
- `worker_arrived_at`, `arrival_confirmed_at`, `arrival_confirmed_by text` (employer, system)
- `work_finished_at`, `approved_at`, `approved_by text` (employer, system, admin)
- `wage_adjustment_paise bigint default 0` (bonus positive; reductions only through an accepted proposal)
- `tranche_id FK escrow_tranches NULL`
- UNIQUE `(job_id, work_date)`

**wage_proposals** (employer asks to pay less or add a bonus for a day or session)
- `job_id`, `work_day_id NULL`, `session_id NULL`, `proposed_by`, `kind` (reduce, bonus), `amount_paise`, `reason`
- `status` (PENDING, ACCEPTED, REJECTED, EXPIRED), `expires_at`, `responded_at`

**hourly_sessions**
- `job_id FK`, `status` CHECK in (SCHEDULED, ON_THE_WAY, CLOCKED_IN, CLOCKED_OUT, APPROVED, AUTO_APPROVED, NO_SHOW, DISPUTED, PAID, CANCELLED)
- `on_the_way_at`, `clock_in_at`, `clock_in_confirmed_at`, `clock_out_at`
- `worked_minutes int`, `rate_per_hour_paise`, `computed_amount_paise`, `approved_minutes int NULL`, `final_amount_paise`
- `approved_at`, `approved_by`, `tranche_id FK NULL`

**arrival_checks** (optional location check, config `LOCATION_CHECK_ENABLED` default false)
- `work_day_id or session_id`, `distance_m int`, `within_radius boolean`, `captured_at`
- Store only the result and rounded distance. Never store raw coordinates after the check.

## D5. Payments and escrow (full detail in Part F)

**payment_accounts** (the worker's payout destination, at the provider)
- `user_id FK`, `provider text`, `provider_account_id text` (vendor / linked account id)
- `payout_type text` (upi, bank), `masked_identifier text` (e.g. `xxxx@upi`, `XXXX1234`)
- `kyc_status text` (not_started, pending, verified, failed, on_hold), `kyc_reason`, `verified_at`
- UNIQUE `(user_id, provider)`
- Do not store full bank account numbers. If you must, encrypt at application level.

**escrow_tranches** (one funding unit: a day, an hourly job, or a top-up)
- `job_id FK`, `work_day_id NULL`, `session_id NULL`, `kind` (day, hourly, topup, compensation)
- `employer_id`, `worker_id`
- `amount_paise` (funded), `platform_fee_paise`, `gateway_fee_paise`
- `status` CHECK in (PENDING_FUNDING, FUNDED, RELEASING, RELEASED, REFUNDING, REFUNDED, PARTIALLY_RELEASED, ON_HOLD_DISPUTE, FAILED, EXPIRED)
- `released_to_worker_paise bigint default 0`, `refunded_to_employer_paise bigint default 0`
- `hold_until timestamptz` (provider settlement eligibility date)
- `funding_deadline timestamptz`
- Provider refs: `provider_order_id`, `provider_payment_id`, `provider_transfer_id`, `provider_refund_id`
- `funded_at`, `released_at`, `refunded_at`
- **Check:** `released_to_worker_paise + refunded_to_employer_paise <= amount_paise`
- Indexes: `(job_id)`, `(status, hold_until)`, UNIQUE `(provider_order_id)`

**ledger_entries** (append-only, double entry)
- `entry_group_id uuid`, `tranche_id FK`, `account text` CHECK in (EMPLOYER_PAID_IN, ESCROW_HELD, WORKER_PAYABLE, WORKER_PAID_OUT, EMPLOYER_REFUNDED, PLATFORM_FEE, GATEWAY_FEE)
- `direction text` (debit, credit), `amount_paise bigint > 0`
- `reason text`, `line_no int`, UNIQUE `(entry_group_id, line_no)`, `created_at`
- Rule: for every `entry_group_id`, sum of debits = sum of credits. Enforce with a deferred constraint trigger and nightly verification.
- **No UPDATE or DELETE ever.** Revoke these privileges from the app role on this table.

**payment_events** (webhook inbox)
- `provider text`, `provider_event_id text`, `event_type text`, `payload jsonb`, `signature_valid boolean`
- `status` (received, processed, failed, ignored), `processed_at`, `error`, UNIQUE `(provider, provider_event_id)`

**provider_calls** (outbound call log for retries and audit)
- `tranche_id`, `operation` (create_order, create_transfer, hold, release, refund, onboard_vendor), `idempotency_ref text UNIQUE`
- `request jsonb` (redacted), `response jsonb`, `status`, `attempts int`, `next_retry_at`

**reconciliation_runs**: `run_date`, `provider`, `matched int`, `mismatched int`, `report jsonb`, `status`
**reconciliation_items**: `run_id`, `tranche_id`, `type` (missing_at_provider, missing_in_ledger, amount_mismatch, status_mismatch), `details jsonb`, `resolved_by`, `resolved_at`

## D6. Disputes

**disputes**
- `job_id FK`, `work_day_id NULL`, `session_id NULL`, `raised_by FK users`, `raised_by_role text`, `against_user_id FK`
- `category text` (non_payment, wrong_amount, no_show_claim, work_quality, conduct, other)
- `description text`, `status text` CHECK in (OPEN, AWAITING_RESPONSE, UNDER_REVIEW, RESOLVED, ESCALATED, CLOSED)
- `response_due_at`, `sla_due_at` (raised_at + 72h), `overdue_flagged_at`
- `assigned_admin_id FK NULL`
- `decision text NULL` CHECK in (FAVOUR_WORKER, FAVOUR_EMPLOYER, SPLIT, NEUTRAL)
- `split_worker_pct smallint NULL` 0..100, `decision_note text`, `decided_by FK`, `decided_at`
- `frivolous_flag boolean default false`
- **Unique partial index:** one open dispute per work day/session: Use normalized scope_type/scope_id unique partial index in Part M.

**dispute_messages**: `dispute_id`, `author_type` (worker, employer, admin, system), `author_id`, `body text`, `created_at`
**dispute_evidence**: `dispute_id`, `file_id FK`, `submitted_by`, `note`

## D7. Trust, notifications, operations

**honour_events** (append-only)
- `user_id`, `role`, `event_type text`, `delta smallint`, `score_before`, `score_after`, `job_id NULL`, `dispute_id NULL`, `reason text`, `actor_type`, `actor_id`, `idempotency_key UNIQUE`
- `idempotency_key` pattern: `<event_type>:<scope_type>:<scope_id>:<user_id>:<role>` so retries never double-apply.

**notifications**
- `user_id`, `type text`, `title_code text`, `body_code text`, `params jsonb`, `entity_type`, `entity_id`
- `read_at NULL`, `created_at`. Index `(user_id, read_at, created_at DESC)`

**notification_deliveries**
- `notification_id FK`, `channel` (in_app, sms, whatsapp, push, email), `status` (queued, sent, delivered, failed), `provider_message_id`, `attempts`, `last_error`, `sent_at`

**scheduled_actions** (the deadline engine)
- `action_type text`, `entity_type text`, `entity_id uuid`, `run_at timestamptz`, `status` (pending, running, done, cancelled, failed), `attempts int`, `locked_until`, `payload jsonb`, `last_error`
- **Unique key:** `UNIQUE (action_type, entity_id) WHERE status IN ('pending','running')` so a deadline is never duplicated
- Index `(status, run_at)`

**outbox_events**: `event_type`, `aggregate_type`, `aggregate_id`, `payload jsonb`, `published_at NULL`, `attempts`, `next_attempt_at`
**idempotency_keys**: `key`, `user_id`, `route`, `request_hash`, `response_status`, `response_body jsonb`, `expires_at`, UNIQUE `(user_id, route, key)`
**audit_log**: `actor_type` (admin, system, user), `actor_id`, `action text`, `entity_type`, `entity_id`, `before jsonb`, `after jsonb`, `reason text`, `ip_hash`, `request_id`, `created_at` (append-only)
**ai_suggestions**: `feature` (job_parse, dispute_summary, duplicate_flag, stt, tts), `user_id`, `input_ref`, `output jsonb`, `model text`, `latency_ms`, `cost_estimate`, `accepted boolean NULL`, `user_correction jsonb NULL`, `created_at` (this becomes your evaluation and training data)
**risk_flags**: `user_id`, `flag_type` (duplicate_phone_device, duplicate_document, suspicious_otp_pattern, rapid_cancellations), `score`, `details jsonb`, `status` (open, reviewed, dismissed), `reviewed_by`
**data_requests**: `user_id`, `type` (export, delete, correct), `status`, `requested_at`, `completed_at`, `notes`

## D8. Required database safety checks
- `CHECK (amount_paise > 0)` on money fields that must be positive.
- Extensions: `pgcrypto`, `btree_gist`, `pg_trgm`, `citext`.
- App database role has **no** UPDATE/DELETE on `ledger_entries`, `audit_log`, `honour_events`, `job_status_events`.
- Nightly job verifies: ledger groups balance; `escrow_tranches` totals match ledger; no tranche is stuck in a transient state for more than 30 minutes.
