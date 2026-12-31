# Prompt 02 database schema inventory and traceability

This inventory records the Prompt 02 schema implemented in `app/db/models/` and
its Alembic history. It follows `docs/prompts/PROMPT_02.md`, Part D (database),
Part E (state machines), and the binding V3 contracts in Part M. The owner
approved overrides and exact policy wording are in `docs/DECISIONS.md`.

## Migration chain

| Revision | Parent | Scope |
| --- | --- | --- |
| `0001_idempotency_keys` | base | Prompt 01-owned idempotency infrastructure; Prompt 02 does not recreate or alter it. |
| `0002_postgresql_extensions` | `0001_idempotency_keys` | `pgcrypto`, `btree_gist`, `pg_trgm`, `citext`. Downgrade intentionally retains shared extensions. |
| `e1c2efb7c74c` | `0002_postgresql_extensions` | Frozen DDL for the complete Prompt 02 table/index/constraint inventory. |
| `0003_runtime_permissions` | `e1c2efb7c74c` | Non-owner `mokama_app` grants and deferred append-only/balanced ledger protections. |
| `0004_schema_integrity` | `0003_runtime_permissions` | Immutable accepted-assignment and escrow-tranche terms; use persisted employment timezone rather than constraining every job to one timezone. |
| `0005` through `0012` | see per-prompt sections below | Prompt 03 to Prompt 19 attendance revisions, each documented in its own section. |
| `0013_ai_module` | `0012_hourly_attendance_findings` | Prompt 19 AI accounting: immutable price versions, database-enforced monthly budget counters, reservations and attempts. |

At the end of Prompt 02 the linear head was `0004_schema_integrity`; later
prompts advanced it through `0005_reference_data_contract`, `0006_auth_sessions`,
`0007_profiles_verification`, `0008_admin_security`, notification/Honour/scheduler
revisions, `a7c3f5e82b41`, `e91f4d0a72c3`, Prompt 12's `f1c8d3a65b92`,
Prompt 13's `0005_payment_integrity` (no new tables), and Prompt 14's
`0006_escrow_lifecycle`, `0007_work_execution` (Prompt 15),
`0008_hourly_work_execution` (Prompt 16) and `0009_dispute_adjudication`
(Prompt 17). The current sole head is `0009_dispute_adjudication`, extending
Prompt 16 with dispute decision/fault provenance, the append-only
`dispute_allocations` ledger, `payment_settled_at` anchors and the
`waived_paise` RECORD_ONLY waiver component —
72 ORM-registered tables including `idempotency_keys`. Both downgrades are
data-protective: they refuse while Prompt 15/16 work-execution facts (declared
no-shows, wage proposals, finish requests, site coordinates, hourly payable or
approved-minute provenance, additional-hours authorizations, attendance
corrections, hourly session events) exist, just as
`0005_payment_integrity` refuses while payment identity or
external-declaration data exists. Historical revisions contain literal DDL and do not import mutable
application models or enums. Downgrading Prompt 02 drops only Prompt 02 tables
and database-scoped objects; `0001` remains independently reversible. The
extension downgrade is a no-op by design because shared extensions may be used
by unrelated objects.

## Domain-to-table traceability

| Domain/model module | Tables | Principal schema responsibilities |
| --- | --- | --- |
| Identity (`identity.py`) | `users`, `user_roles`, `worker_profiles`, `employer_profiles`, `files`, `verification_documents`, `consents`, `auth_sessions`, `otp_events`, `admin_users`, `admin_sessions`, `approval_requests`, `profile_change_requests`, `admin_action_approvals`, `phone_change_requests`, `worker_trades` | Role/profile ownership FKs, Indian E.164 format, lifecycle CHECKs, file ownership, one primary trade, consent and session history, review/approval workflows. |
| Reference (`reference.py`) | `states`, `districts`, `blocks`, `trades`, `employer_categories`, `settings` | Localized lookup data, parent/child geographic keys, stable unique codes/slugs, controlled settings. No launch district is seeded or hard-coded. |
| Jobs (`jobs.py`) | `jobs`, `job_requests`, `job_interests`, `job_status_events`, `match_blasts`, `booking_assignments`, `booking_reservations` | Immutable accepted terms snapshot; assignment history; composite employer/job/worker ownership; partial uniqueness for pending requests and one active assignment; finite nonempty `[)` `tstzrange` reservation slots with GiST overlap exclusion; adjacency allowed and inactive history excluded. Prompt 15 adds allowlist-protected nullable `site_latitude`/`site_longitude` on `jobs` (pair and range CHECKs) used only transiently by the optional arrival location check. |
| Work (`work.py`) | `work_days`, `hourly_sessions`, `work_day_events`, `hourly_session_events`, `wage_proposals`, `work_finish_requests`, `arrival_checks`, `hourly_additional_work_authorizations`, `hourly_attendance_corrections`, `hourly_attendance_findings` (`0012`, append-only: immutable after insert, INSERT/SELECT only for `mokama_app`) | Assignment/job composite integrity, one daily record per assignment/date, explicit work dates and aware event timestamps, nonnegative minute/money checks, auditable events, actor/status CHECKs. Prompt 15 adds `work_days.no_show_declared_at`, nonnegative due/adjustment CHECKs, partial unique indexes limiting each work day/session to one pending wage proposal, the `work_finish_requests` mutual early-finish ledger (composite work-day FK, status/decision-coherence CHECKs, one pending per day, runtime SELECT/INSERT/UPDATE without DELETE), and distance-only `arrival_checks` (no raw coordinates). Prompt 16 adds `hourly_sessions.clock_in_confirmed_by`, `no_show_declared_at`, O3A `payable_minutes`, O7A `approved_additional_minutes` with `worked_requires_clock_out`/`payable_within_worked`/`approved_within_bounds` CHECKs, `hourly_session_events.evidence` (JSONB, strict allowlisted provenance) and two runtime-mutable, never-deletable ledgers: `hourly_additional_work_authorizations` (occurrence-specific extra minutes with their own top-up identity) and `hourly_attendance_corrections` (append-only worker reports, one pending per session/kind). V3 requires the future job/work services to reject overnight shifts using the job's employment timezone; the schema does not compare local start/end clock times. |
| Payments (`payments.py`) | `payment_accounts`, `escrow_tranches`, `funding_orders`, `payment_captures`, `payment_operations`, `ledger_groups`, `ledger_entries`, `payment_events`, `provider_calls`, `reconciliation_runs`, `reconciliation_items`, `external_payment_records`, `external_payment_declarations` | Integer paise, expected funding versus confirmed capture, provider and operation idempotency, durable event identities, composite ownership links, release/refund limits, canonical `payment_operations`, and RECORD_ONLY declarations without provider-confirmed claims. |
| Disputes (`disputes.py`) | `disputes`, `dispute_messages`, `dispute_evidence`, `dispute_allocations` | Typed scope and status/category/decision CHECKs, unique active scope/kind, settlement decisions, append-only discussion/evidence records. Prompt 17 (0009): nullable fault/responded/decision provenance with coherence CHECKs (fault targets a party, NEUTRAL never attributes fault, decision amounts nonnegative), immutability triggers on decision facts and append-only tables, per-tranche adjudication allocations (runtime SELECT/INSERT only), `payment_settled_at` authoritative-settlement anchors on `work_days`/`hourly_sessions`, and `waived_paise` on `external_payment_records` preserving `confirmed + balance + waived = agreed`. |
| Trust and operations (`trust_ops.py`) | `honour_events`, `honour_appeals`, `notifications`, `notification_deliveries`, `notification_preferences`, `scheduled_actions`, `outbox_events`, `audit_log`, `risk_flags`, `data_requests`, `user_reports`, `user_blocks`, `ai_suggestions` | Durable trust/audit history, delivery/event dedupe, leased scheduler/outbox work, privacy requests and safety reporting. |
| Prompt 01 infrastructure | `idempotency_keys` | Preserved as the existing `0001_idempotency_keys` contract; not modified by Prompt 02. |

The inventory has **69 ORM-registered tables**: 68 domain tables plus
Prompt 01's `idempotency_keys`. It does not count Alembic's own
`alembic_version` table. Prompt 15 added `work_finish_requests` (mutual
early-finish request ledger).

## Cross-table and special protections

- Composite foreign keys bind profiles and jobs to the same geographic parent,
  booking assignments to the employer on their job, work records and payment
  objects to their owning assignment, and every reservation to that assignment's
  worker.
- `booking_reservations` uses a partial GiST exclusion constraint on active
  worker/time ranges. The CHECK requires finite, nonempty, lower-inclusive and
  upper-exclusive intervals. No volatile wall-clock expression appears in a
  CHECK; the booking funding deadline is an immutable timestamp for service logic.
  It is distinct from worker availability expiry: availability is considered stale
  24 hours after `worker_profiles.available_updated_at` unless refreshed, while
  `booking_assignments.booking_deadline` starts at acceptance and controls funding.
  Neither elapsed-time rule is a volatile database CHECK; the later availability
  and booking services must enforce each policy separately.
- V3 excludes overnight shifts in the initial release. The schema stores local
  `start_time`/`shift_end_time` plus a job timezone but does not enforce
  `shift_end_time > start_time` or that hourly work remains within one local date.
  Job/work services must validate these rules using the persisted employment
  timezone; cross-date shifts remain unsupported until an explicit future decision.
- Money uses `BIGINT` paise; positive amounts and nonnegative fees/settlements are
  row checks. The tranche check caps released plus refunded money at the tranche
  amount. Cross-row ledger totals are enforced at posting by deferred constraint
  triggers, not represented as a normal CHECK.
- `ledger_entries` are append-only; entries can be added only while their group
  is draft. A group cannot be deleted or edited after posting. Deferred checks at
  transaction commit reject empty, unbalanced or untimestamped posted groups.
  Financial corrections require compensating entries. The nightly verifier is
  deferred, as owner-approved; this schema does not claim it exists.
- `mokama_app` is a LOGIN role with `NOSUPERUSER`, `NOCREATEDB`, `NOCREATEROLE`,
  `NOREPLICATION`, `NOBYPASSRLS`, and `NOINHERIT`. It receives application DML
  on normal tables, select/insert only on protected history, no Alembic history
  access, no schema creation, and no update/delete/truncate on protected records.
  The migration/database owner retains DDL ownership. Passwords are supplied
  out-of-band; migrations never embed a credential. Docker first-init provisions
  `mokama_app` with `APP_DB_PASSWORD`; API/worker containers receive only the
  runtime URL. A trusted operator uses `MIGRATION_DATABASE_URL` for Alembic and
  never passes it to app containers. Existing Postgres volumes need role/password
  provisioning by an operator. Database-scoped downgrade revokes grants and
  leaves the cluster-wide role in place.
- `payment_operations` is the canonical operation table. No duplicate
  `escrow_release_operations` table is present. `booking_assignments` are
  canonical employment history; `booking_reservations` represent scheduling.

## Deliberately deferred contracts

Prompt 02 records durable state, constraints, and event identities; it does not
implement payment-provider calls, settlement orchestration, scheduling workers,
notifications delivery, business repositories, or application lifecycle
transitions. Service behavior stays outside this prompt. Schema-dependent payment
service activation requires a later dedicated service prompt, provider adapter
contract, idempotency/reconciliation behavior, and integration tests against a
provider sandbox or explicitly approved mock. The nightly ledger verifier is
also deferred. These are not implied to be complete by the presence of tables.

## Prompt 03 — reference data contract (migration `0005_reference_data_contract`)

Head after Prompt 03: **`0005_reference_data_contract`**, extending
`0004_schema_integrity`. The chain is still linear. The table count is unchanged
at **65 ORM tables** (excluding `alembic_version`); Prompt 03 adds columns,
constraints and indexes only. `alembic check` reports no drift.

| Table | Prompt 03 change |
| --- | --- |
| `states` | `name_hi`, `name_or` nullable; `name_hi_review` / `name_or_review` (`missing`, `unreviewed`, `reviewed`); `is_active`, `sort_order`; `lgd_code` (digits, unique); `census_2011_code` (digits, unique). Index `ix_states_active_sort`. |
| `districts` | Same translation and activity columns; `lgd_code`, `census_2011_code` (separate namespaces, digits, unique). Index `ix_districts_active_sort`. |
| `blocks` | Same translation and activity columns; `lgd_code` (digits, unique). `pincode_hint` exists from Part D only; no pincode behaviour (D3). Index `ix_blocks_active_sort`. Census sub-districts are never stored here. |
| `trades` | Translations nullable with review status. `is_active` and `sort_order` already existed (0004). Slug is unique and stable. |
| `employer_categories` | Translations nullable with review status. `is_active` and `sort_order` already existed (0004). Slug is unique and stable. |
| `settings` | `key` must match `^[A-Z][A-Z0-9_]*$` (`ck_settings_key_format`). `value` is nullable JSONB. `description` is nullable. `updated_by` references `admin_users`. |

Constraint names follow the existing naming convention: `ck_<table>_name_<lang>`
(translation rule), `ck_<table>_<column>_digits`, `uq_<table>_<column>`, and
`ix_<table>_active_sort`.

### Runtime permissions

`mokama_app` keeps SELECT only on `states`, `districts`, `blocks`, `trades`,
`employer_categories` and `settings`. INSERT, UPDATE, DELETE and TRUNCATE are
revoked. Writes go through the operator commands on the migration or seed
connection. Asserted in `tests/integration/test_migrations.py`.

### Downgrade

`0005` downgrade raises SQLSTATE 55000 (`downgrade 0005 refused`) when a row holds
data the 0004 shape cannot represent. Otherwise it restores the 0004 shape and
grants. It never invents a translation and never drops data silently.

### Pre-existing condition recorded, not changed

`districts.code` is nullable and `states.code` is not. This comes from the 0004
schema and is not altered by Prompt 03.

### Known inconsistency recorded, not refactored

Two `PaymentMode` enums exist: `app/core/config.py` (`ESCROW`, `RECORD_ONLY`,
`MOCK`) and `app/db/models/enums.py` (`ESCROW`, `RECORD_ONLY`). See D-03-15.

## Prompt 04 — authentication forward fields (migration `0006_auth_sessions`)

- `auth_sessions.auth_method` is non-null (`otp` or `pin`) and distinguishes
  recent OTP authentication from PIN login. Existing rows migrate as `otp`.
- `users.pin_recovery_required` persists the OTP-required state after the fifth
  failed PIN attempt; only purpose-bound OTP reset clears it.
- `employer_profiles.employer_type` is nullable only for a minimal incomplete
  registration placeholder. No employer type or profile data is inferred.
- `consents.granted_at` is nullable only for `granted=false`, version `pending`
  placeholders scoped to role, type and request language. A placeholder is not
  acceptance; actual consent requires a separate explicit versioned action.
- `phone_change_requests.not_before` records the lost-phone 24-hour cooldown;
  `new_phone_verified_at` records verified target control and `notice_sent_at`
  remains null until the owning notification workflow fulfills the old-number
  notice. Pending requests expire after seven days and are never auto-approved.
- No new table is added. `users`, `user_roles`, `worker_profiles`,
  `employer_profiles`, `auth_sessions`, `otp_events`, `consents`, and
  `phone_change_requests` remain the authentication records.
- Migration chain remains linear: `0006_auth_sessions` follows
  `0005_reference_data_contract`. Runtime role uses existing table grants; the
  migration owner remains responsible for schema changes.

## Prompt 05 — profiles and verification (migration `0007_profiles_verification`)

`0007_profiles_verification` follows `0006_auth_sessions`.
There are **66 ORM-registered tables** (one new narrow `recovery_evidence`
association; 65 baseline tables preserved). Users gain `adult_eligibility_status`
and update timestamp to distinguish unknown, self-declared and independently
verified (existing non-null `adult_verified_at` rows migrate to independently
verified). Consent gains `content_sha256` for immutable notice provenance.
Files gain `recovery_request_id` bound to the owning phone-change request,
random staging/sanitized key fields, upload expiry, scan completion/engine/digest,
and `storage_version_id` for version-bound S3 access. File purpose adds
`recovery_evidence`; scan state adds honest dev/test `skipped` (not `clean`).
`verification_documents` also gains a composite file/owner FK, enforcing the
same ownership invariant even for privileged SQL writes.
`phone_change_requests` gains a composite unique `(id,user_id)` target for
owner-enforced FKs. The new `recovery_evidence` table has composite FKs to the
same owner's request and file, plus uniqueness per request/file. Downgrade
refuses to discard any new evidence or incompatible status, instead of silently
losing it; empty-schema round trips remain supported. `mokama_app` receives
DML only on the new association table; no reference/settings, financial or
audit privilege broadening, and migration credentials remain separate.

The historical Prompt 02/03/04 counts/head statements in their sections above
refer to their own revision, not current head. See `docs/PROFILE_FILE_VERIFICATION.md`
for runtime boundaries and production integration dependencies.


## Prompt 06 — administrator security (`0008_admin_security`)

The sole head extends `0007_profiles_verification`; no new tables (66 ORM
metadata tables, plus Alembic metadata when deployed). Admin accounts gain
bootstrap/challenge state, a credential generation and persistent TOTP replay
marker plus optional, uniquely associated marketplace identity. Existing admin
sessions gain nullable recent proof; approvals gain execution actor/time and an
immutability/forward-transition trigger. Phone recovery gains explicitly bound
old identity/path, encrypted explanations and assessed evidence; profile change
gains a persisted proposal-baseline digest. Legacy authority/evidence/proofs are
not inferred or backfilled. Downgrade refuses to discard populated protected
security state. Audit and outbox reuse existing tables. `mokama_settings_writer`
is non-login and owns only the narrow writer; `mokama_app` keeps no direct
settings DML and cannot attest a reviewer link or rewrite audit rows.

## Prompt 07 — notifications, delivery and transactional outbox (`1bd7c0ba45f3`)

The sole head extends `0008_admin_security`; the 66-table inventory is
unchanged. The migration adds `users.notification_stream_seq` and
`notifications.stream_seq` with existing notification rows assigned a stable
per-user ordering, plus notification language/template version/role and nullable
frozen render fields. It backfills delivery operation keys (`legacy:<uuid>`)
without treating legacy status as trusted receipt evidence. Delivery rows gain
provider/outcome, recipient-binding hash, lease/fence, accepted/delivered time
and retry scheduling fields. Outbox rows gain status/fence/claim metadata, with
existing published rows marked processed. Unique stream position, delivery
operation and notification/channel constraints plus readiness indexes support
idempotent processing. The guarded downgrade refuses to remove notification,
delivery or outbox evidence. No tables, grants or protected runtime permissions
are broadened by this revision.

`NotificationDelivery.status='delivered'` with `outcome='confirmed'`, a provider
identity/message ID and a verified receipt time is the only provider-delivery
state consumed by Prompt 06's database evidence reader. Provider acceptance,
`sent_at`, outbox status and recovery `notice_sent_at` remain insufficient.

## Prompt 08 — honour provenance, corrections and appeal binding (`e4a17c92d5b8`)

The sole head extends `1bd7c0ba45f3`; the 66-table inventory is unchanged. The
migration widens `honour_events` with three nullable columns — `assignment_id`
(FK `booking_assignments`), `reverses_event_id` and `appeal_id` — plus the
`fk_honour_events_assignment_id_booking_assignments`,
`fk_honour_events_reverses_event_id_honour_events` and
`fk_honour_events_appeal_id_honour_appeals` foreign keys, all ON DELETE
RESTRICT. Corrections bind to their original subject and role through the
composite FK `reversal_same_subject (reverses_event_id, user_id, role) →
honour_events (id, user_id, role)` backed by the new UNIQUE
`uq_honour_events_id_user_id_role`, and appeal-bound corrections bind to the
appeal record through `appeal_for_reversed_event (appeal_id, reverses_event_id)
→ honour_appeals (id, honour_event_id)`. The partial unique index
`uq_honour_events_reverses_once (reverses_event_id) WHERE reverses_event_id IS
NOT NULL` enforces one reversal per original event. The one-optional-scope
CHECK is widened to `num_nonnulls(job_id, dispute_id, assignment_id) <= 1`, so
each event stores exactly one typed business reference. New indexes
`ix_honour_events_assignment` and `ix_honour_events_appeal` support provenance
lookups.

A deferred INSERT trigger (`honour_event_assignment_party`) validates at
commit that an assignment-scoped event's subject is the assignment's worker or
employer per role, so a producer may insert its assignment and its honour event
in one transaction. The downgrade drops only the Prompt 08 columns, FKs,
indexes and trigger and refuses while any populated provenance/correction row
would be lost. Runtime grants remain SELECT/INSERT-only; the application role
still cannot UPDATE/DELETE/TRUNCATE business rows. No tables, grants or
protected runtime permissions are broadened by this revision. The models keep
one `Base` and the migration is literal DDL: `alembic check` reports zero drift
against the single head.

## Prompt 09 — scheduled actions and outbox column grants (`a7c3f5e82b41`)

The sole head extends `e4a17c92d5b8`. The table inventory is unchanged at
66: `scheduled_actions` (created by Prompt 02) is extended in place with the
durable scheduler identity and outcome columns, plus the
`ix_otp_events_created_at` purge index. Columns: `logical_key` VARCHAR(200) UNIQUE NOT NULL (backfilled
`'legacy:'||id` for pre-existing rows — no fabricated history),
`action_type`/`entity_type`/`entity_id`/`generation` (CHECK ≥ 1),
`run_at` + `original_run_at` due provenance (backfilled from `run_at`),
`status`, `attempts`, `lease_token`/`lease_expires_at`/`fencing_token`/
`claimed_at`/`last_attempt_at`, `payload`/`result` JSONB, `completed_at`,
`last_error`, `error_class`, `cancelled_at`/`cancel_reason`, and
`superseded_by` (self FK ON DELETE RESTRICT). CHECKs pin coherent states:
`cancelled_state_coherent`, `failed_has_error_class`, `done_has_completed_at`,
`superseded_not_self`; `uq_scheduled_actions_logical_key` gives the durable
all-state identity and `uq_scheduled_actions_active_entity` (partial, on
`status IN ('pending','running')`) bounds the active generation per
`(action_type, entity_id)`. Indexes: `status/run_at` claim, `status/
lease_expires_at` recovery.

The migration also fixes the outbox privilege defect (§24), reproduced first
with the real `mokama_app` role: `UPDATE outbox_events` failed with
InsufficientPrivilegeError under the previous INSERT/SELECT-only grants. The
fix grants column-level UPDATE on exactly
`status, published_at, attempts, next_attempt_at, lease_token, lease_expires_at,
fencing_token, claimed_at, last_attempt_at, last_error` (ten columns), keeping
table-level INSERT/SELECT only; DELETE, TRUNCATE, and UPDATE of `payload`/
`event_key` remain denied (verified after on `mokama_outbox_repro`). Workers
never run as the migration owner. Downgrade revokes the ten column grants and
drops only the Prompt 09 table and index (guarded). One `Base`, literal DDL,
`alembic check` clean against the single head.

## Prompt 10 — job identity, durable transition identity and expiry provenance
(`b4d19c73ae62`)

The sole head extends `a7c3f5e82b41`. The table inventory is unchanged at 66:
Prompt 10 reuses the Prompt 02 `jobs` and `job_status_events` tables and adds
only what the binding contracts require.

| Object | Kind | Purpose |
| --- | --- | --- |
| `jobs_code_seq` | sequence (bigint, start 1) | Global monotonic `JOB-YYYY-NNNNNN` allocator, seeded past any pre-existing `JOB-...` code. No yearly reset, no truncation, gaps acceptable. `GRANT USAGE` to `mokama_app` only. |
| `job_status_events.occurrence_key` | column `VARCHAR(200) NULL` | Durable occurrence identity of one authorized business transition (`job:{id}:{transition}:v{version}`). |
| `uq_job_status_events_occurrence_key` | partial unique index (`occurrence_key IS NOT NULL`) | Rejects a second history row for the same logical operation; replay cannot manufacture history. |
| `jobs.last_activity_at` | column `timestamptz NULL` | Qualifying-activity provenance for the Part E2 idle rule. Legacy rows stay `NULL`; the rule falls back to `created_at`. |
| `ix_jobs_employer_created` | index `(employer_id, created_at, id)` | Keyset support for `GET /me/jobs` ordered `(created_at DESC, id DESC)` within one employer. |
| `ck_jobs_days_count_matches_span` | CHECK | `job_type <> 'per_day' OR days_count = (end_date - start_date + 1)`. Existing rows are inspected first; the migration refuses (naming the count) rather than rewriting historical terms. The literal is unprefixed because the shared naming convention adds `ck_jobs_`. |

Downgrade revokes the sequence grant, drops the CHECK, the index, the two
columns and the sequence, and refuses while any Prompt 10 durable information
would be discarded (generated codes, occurrence keys, activity provenance). No
table-level grant changes; append-only protection for `job_status_events`
remains `SELECT, INSERT` for `mokama_app` (UPDATE/DELETE/TRUNCATE denied, proven
by `tests/integration/test_jobs_grants.py`). One `Base`, one head, `alembic check`
clean.

## Prompt 11 — interest accounting and reliability-window index (`e91f4d0a72c3`)

The sole head extends `b4d19c73ae62`. Table inventory 66 → **67**; index
inventory +4 (plus the uniqueness below). Downgrade drops the new table and
index but **refuses while `job_interest_events` is populated** — history is
never silently destroyed.

| Object | Kind | Purpose |
| --- | --- | --- |
| `job_interest_events` | table | Append-only interest occurrence history (`job_id`, `worker_id`, `from_status NULL\|WITHDRAWN`, `to_status`, `created_at`). The activation occurrences (`NULL→ACTIVE`, `WITHDRAWN→ACTIVE`) are the daily-quota accounting authority; withdrawals never refund and replay never consumes. |
| `ck_job_interest_events_transition_valid` | CHECK | `to_status='ACTIVE'` implies `from_status IS NULL OR from_status='WITHDRAWN'`; `to_status='WITHDRAWN'` implies `from_status='ACTIVE'`. |
| `uq_job_interest_events_identity` | unique index `(job_id, worker_id, created_at, from_status, to_status)` | One occurrence per transition per timestamp; duplicated posts cannot manufacture history. |
| `ix_job_interest_events_worker_created` | index `(worker_id, created_at)` | IST-day activation quota counts and window walks. |
| `ix_job_interest_events_job_created` | index `(job_id, created_at)` | Per-job interest history reads. |
| `ix_honour_events_reliability_window` | index `(created_at)` on `honour_events` | The E12/M6 rolling 90-day reliability window scan (EXPLAIN-proven in the deployment suite). |

Grants: `SELECT` to `mokama_app` and the app services; `INSERT` (append-only)
to `mokama_app`; **no** `UPDATE`/`DELETE` — exactly the existing ten outbox
lifecycle `UPDATE` grants are preserved and none are added here.

New settings rows (registry `app/modules/reference/settings_registry.py`):
`WORKER_BROWSE_ENABLED` (bool, default `false`), `AVAILABILITY_TTL_SECONDS`
(86400), `MATCH_BLAST_SIZE` (5), `MATCH_BLASTS_PER_WORKER_PER_DAY` (5),
`INTERESTS_PER_WORKER_PER_DAY` (20).

## Prompt 12 — offered request terms and answered-response statistics (`f1c8d3a65b92`)

The sole head extends `e91f4d0a72c3`. Additive only: no table is created or
dropped, so the table inventory stays **67**; index inventory **+1**. Existing
rows survive with `NULL` provenance and the service refuses to accept them
(D-12-01). Downgrade drops the columns but **refuses** while any request is
`ACCEPTED` or carries an offer snapshot.

| Object | Kind | Purpose |
| --- | --- | --- |
| `job_requests.offer_snapshot` | column (JSONB, nullable) | The immutable offered terms captured at creation: job identity/version, trade and geography ids, dates, shift times/slots, wage or rate, funding plan, payment mode, policy version and `offered_at`. Never recomputed; acceptance copies it. |
| `job_requests.payment_mode` | column (`varchar(16)`, nullable) | The **offered** payment mode (`ESCROW` \| `RECORD_ONLY`), disclosed when the offer is made. Acceptance reads this column, never deployment configuration. |
| `job_requests.offer_version` | column (`integer`, nullable) | Snapshot format version (currently `1`), so a stored offer stays interpretable if the shape ever changes. |
| `offer_snapshot_object` | CHECK | `offer_snapshot IS NULL OR jsonb_typeof(offer_snapshot) = 'object'` — a JSON scalar or array is not a contract. |
| `payment_mode_valid` | CHECK | `payment_mode IS NULL OR payment_mode IN ('ESCROW','RECORD_ONLY')`. `MOCK` can never be persisted as an offer. |
| `offer_version_positive` | CHECK | `offer_version IS NULL OR offer_version > 0`. |
| `offer_provenance_complete` | CHECK | The three columns are all `NULL` or all `NOT NULL`. A half-recorded contract — an offer with no disclosed mode, or a mode with no terms — cannot be stored. |
| `ix_job_requests_worker_responded_at` | partial index `(worker_id, responded_at)` `WHERE responded_at IS NOT NULL` | Answered-response statistics (D-12-09). The lifetime mean walks answered history only, so expiries and withdrawals cost nothing and can never influence the average. |
| `trg_job_request_offer_immutable` → `guard_job_request_offer()` | `BEFORE UPDATE OR DELETE` row trigger | Makes the offer actually immutable (D-12-13). `mokama_app` holds column-level `UPDATE` on all fifteen columns, so the CHECK constraints alone could not stop a rewrite of `offer_snapshot`/`payment_mode`/`offer_version`. Refuses every `DELETE` of a request row, permits one attach from all-`NULL` (genuine legacy repair), and refuses any later change to the three columns - alone, cleared, or all together. Lifecycle columns stay writable. |

No new tables, no new grants (the guard is the trigger, not a withdrawn
privilege), no new sequence. `booking_assignments` and
`booking_reservations` are reused unchanged: the accepted snapshot is written to
`booking_assignments.terms_snapshot` and protected by the existing
`trg_booking_assignment_terms_immutable` trigger, and the GiST constraint
`worker_active_slot_no_overlap` remains the double-booking guarantee (D-12-03).

New setting rows: none. Prompt 12 reads two existing keys —
`REQUEST_TTL_SECONDS` and `JOB_IDLE_EXPIRY_DAYS` — and persists the offered mode
rather than a configuration value, so no mode key was added (and
`jobs.payment_mode` remains forbidden).

Verified at the Prompt 12 head: `alembic heads` → single head
`f1c8d3a65b92`; `alembic check` → "No new upgrade operations detected";
`information_schema` → 67 application tables, 306 indexes across 67 tables.

## Prompt 13 — payment identity and lifecycle integrity (`0005_payment_integrity`)

This additive migration extends `f1c8d3a65b92`; it creates no table or index.
The existing payment schema and RECORD_ONLY declaration tables remain the source
of truth. Before downgrading, it checks every payment identity table and refuses
if finance/declaration records exist, preserving the guards and runtime grants.

| Protection | Contract |
| --- | --- |
| `guard_payment_identity()` triggers on payment accounts, funding orders, captures, payment operations/events, provider calls, external-payment records and declarations | Immutable identities cannot be rewritten; terminal provider/payment states cannot be edited; lifecycle transitions are allowlisted; verified payout state cannot regress; external declared totals/version cannot regress. |
| Runtime `mokama_app` grants | DELETE is revoked on all payment identity tables. Table-level UPDATE is revoked; only named lifecycle columns are granted back. Event inbox and provider-call tables retain their pre-existing stricter baseline. |
| Downgrade | Refuses while payment accounts, funding orders, captures, operations, events, provider calls, external-payment records or declarations contain rows. |

Exact additive schema delta: **zero application tables, columns, CHECK constraints,
foreign keys, or indexes**. The migration installs one function,
`public.guard_payment_identity()`, and eight `BEFORE UPDATE` triggers:
`guard_payment_accounts_identity`, `guard_funding_orders_identity`,
`guard_payment_captures_identity`, `guard_payment_operations_identity`,
`guard_payment_events_identity`, `guard_provider_calls_identity`,
`guard_external_payment_records_identity`, and
`guard_external_payment_declarations_identity`. The verified sandbox contains
67 public application tables (excluding `alembic_version`).

Exact lifecycle UPDATE grant columns from `mokama_app`:

- `payment_events`: `status`, `processed_at`, `error`, `lease_token`,
  `lease_expires_at`, `attempts`, `next_attempt_at`, `updated_at`.
- `provider_calls`: `status`, `attempts`, `next_retry_at`, `response`, `updated_at`.
- `payment_operations`: `confirmed_amount_paise`, `status`, `provider_reference`,
  `attempts`, `last_error`, `next_retry_at`, `confirmed_at`, `updated_at`.
- `external_payment_records`: `confirmed_total_paise`, `balance_paise`, `waived_paise` (Prompt 17), `state`,
  `version`, `updated_at`.
- `external_payment_declarations`: `status`, `responded_at`, `responded_by`,
  `updated_at`.
- `payment_accounts`: `kyc_status`, `kyc_reason`, `verified_at`, `updated_at`.
- `funding_orders`: `provider_order_id`, `status`, `last_attempt_at`, `updated_at`.
- `payment_captures`: `captured_at`, `disposition`.

These permissions do not grant UPDATE of immutable amount/identity/payload/request
columns or DELETE on those eight payment identity tables. The separate existing
`outbox_events` runtime lifecycle grant remains exactly ten columns:
`attempts`, `claimed_at`, `fencing_token`, `last_attempt_at`, `last_error`,
`lease_expires_at`, `lease_token`, `next_attempt_at`, `published_at`, `status`.
The registry currently reports 12 production scheduler handlers; only
`EXTERNAL_DECLARATION_EXPIRE` is Prompt 13-owned. The other 11 existing handlers
remain unchanged; future funding/reminder/reconciliation handlers are not enabled.

No ledger posting occurs from a provider acknowledgement or from the mock adapter.
RECORD_ONLY declarations record external statements and worker responses;
expiry never implies a payment, and a contest freezes further declarations until
an authorized resolution flow exists. Partial confirmations update only the
RECORD_ONLY acknowledgment totals; they are not provider settlement evidence.
Prompt 13 does not activate live ESCROW or authorize real-money movement.

Verified locally: migration upgrade and drift check pass; migration tests prove
empty-data downgrade/grant restoration and populated-finance downgrade refusal.


## Prompt 19 — attendance findings (`0012_hourly_attendance_findings`)

The sole head extends `0011_safety_report_urgency`. Table inventory 72 → **73** with
`hourly_attendance_findings`. Columns constrain `determination` to
`QUALIFYING_ARRIVAL` / `NOT_ESTABLISHED`, require `qualifying_arrival_at` iff qualifying,
restrict `money_effect` to `none_negative`, `none_not_cancelled`, `held_protected_floor`,
`record_only_topup`, `none_settled_review`, and require non-empty JSONB `evidence_refs`.
Unique keys: `session_id`, `approval_id`, `idempotency_key`. Trigger
`guard_attendance_finding_immutability` rejects UPDATE and DELETE (SQLSTATE 55000).
Grants: SELECT and INSERT only, for `mokama_app`.

## Prompt 19 — AI accounting (`0013_ai_module`)

Four tables. 77 application tables in total after this revision (73 at `0012`).

| Table | Purpose | Database protections |
| --- | --- | --- |
| `ai_price_versions` | Verified provider price per provider, model, feature and billing unit, in integer micro-INR. | Immutable (UPDATE and DELETE refused, SQLSTATE 55000). Overlap refused per provider, model and feature under an advisory lock (SQLSTATE 23514). The effective window ends at the earliest of the explicit expiry, the staleness instant (00:00 IST, 90 calendar days after `verified_on`), and any closure. Expiry exclusive. Currency `INR` only. Source must be `https`. |
| `ai_price_closures` | Append-only end of one price version's window, written by an audited operator action (replace, reverify or suspend). | One closure per version (primary key). Foreign key `RESTRICT`. Closure must end after the version starts. Immutable (SQLSTATE 55000). |
| `ai_budget_counters` | Monthly `committed`, `reserved` and `unknown` micro-INR per IST period and scope (`global` or a feature). | `committed + reserved <= limit` and `unknown <= reserved` as CHECK constraints. Non-negative. Period format `YYYY-MM`. |
| `ai_reservations` | One admitted request, holding its price version, IST period and reserved amount until committed, released or UNKNOWN. | Unique `reservation_key`. State check. Downgrade refused while any row exists. |
| `ai_attempts` | Durable attempt identity, committed before any provider call. | Single in-flight attempt per reservation (partial unique index). Unique attempt number per reservation. |

Runtime grants for `mokama_app`: `ai_price_versions` and `ai_price_closures` SELECT only. `ai_budget_counters`,
`ai_reservations` and `ai_attempts` SELECT and INSERT, with UPDATE granted per column only (never table-wide;
see `test_ai_accounting_update_is_column_scoped`). No DELETE. No TRUNCATE.

Downgrade: guarded. Refuses with "refusing to discard AI accounting history" when any
reservation or nonzero counter exists. Verified on the migration database: guard refusal with a live
reservation, clean downgrade after a reset, and re-upgrade.


## Batch 19B note (no schema change)

Batch 19B added no table, column, index, constraint, grant or migration. The Redis keys it introduces
(`ai:circuit:{provider}:{feature}`, and rolling-quota sorted sets `ai:rquota:*`) are not database objects.
The application table count is unchanged from the consent batch. Head remains `0013_ai_module`.
