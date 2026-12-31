"""Complete binding timer manifest (Part M2 ``timer_manifest`` code registry).

Every action type from Part E11 and the additional Part M8 registry appears
here exactly once, with its owner, entity, typed minimal payload, durable
identity scope, due rule, timezone, prerequisites, outcome, cancellation rule,
retry contract, notification/audit obligations and current readiness.

Implemented entries have a handler in the production registry
(:mod:`app.modules.scheduler.handlers`); all other entries are manifest-only
and can never be scheduled or executed until their owning prompt registers a
real handler. No placeholder ever returns success for an unavailable business
operation. Future prompts activate only their own timers.

Durable logical identity formats (Part M8 section 6):

* business actions: ``{ACTION_TYPE}:{entity_type}:{entity_id}:v{generation}``
* recurring maintenance: ``{ACTION_TYPE}:daily:{IST local date}:v{generation}``

The due-time rules below are the binding business deadlines: a retry moves the
execution ``run_at`` but never rewrites the original business deadline
(``original_run_at``).
"""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import BaseModel, Field


class EmptyPayload(BaseModel):
    """No payload: the durable identity and entity reference carry all context."""


class ApprovalSlaPayload(BaseModel):
    """Revalidation context for the approval queue SLA handlers."""

    submitted_at: str = Field(description="ISO timestamp of the original submission")


class JobExpiryPayload(BaseModel):
    """Deadline provenance for ``JOB_EXPIRE`` (Prompt 10).

    The start date alone is *not* sufficient provenance: an edit to the shift
    dates, or a qualifying activity that moves the idle deadline, can change the
    authoritative expiry instant while ``start_date`` stays identical. The
    payload therefore carries the deadline this generation was scheduled for, so
    the handler can prove it is acting on the current deadline rather than on a
    superseded one.
    """

    job_id: str = Field(description="Job UUID (must equal the action entity id)")
    start_date: str = Field(description="ISO local start date the deadline derives from")
    deadline: str = Field(description="ISO UTC authoritative expiry instant for this generation")
    activity_anchor: str = Field(
        description="ISO UTC timestamp the idle deadline derives from (activity or creation)"
    )


class MatchBlastPayload(BaseModel):
    """Creation provenance for the automatic ``MATCH_BLAST`` (Prompt 11).

    One automatic logical generation per job under the current no-rematch
    contract. The creation instant is the provenance anchor: the handler
    revalidates every live business fact (state, deadline, work start) from the
    authoritative rows and treats any anchor mismatch as an obsolete action.
    """

    job_id: str = Field(description="Job UUID (must equal the action entity id)")
    job_created_at: str = Field(description="ISO UTC job creation instant this blast belongs to")


class AvailabilityExpirePayload(BaseModel):
    """Refresh-generation provenance for ``AVAILABILITY_EXPIRE`` (Prompt 11).

    ``refresh_anchor`` is the ``available_updated_at`` value the generation was
    scheduled for. A refresh establishes a new generation (a new anchor and a
    superseding action), so an obsolete action can never clear refreshed
    availability: the handler expires the flag only when the current anchor
    still equals this payload's anchor and its approved 24-hour window has
    elapsed. Read-time effective availability stays authoritative regardless.
    """

    worker_user_id: str = Field(description="Worker user UUID (must match the profile owner)")
    worker_profile_id: str = Field(
        description="Worker profile UUID (must equal the action entity id)"
    )
    refresh_anchor: str = Field(
        description="ISO UTC available_updated_at this generation was scheduled for"
    )
    deadline: str = Field(description="ISO UTC anchor + the approved availability TTL")


class InterestBatchPayload(BaseModel):
    """Durable window provenance for ``INTEREST_BATCH_SUMMARY`` (Prompt 11).

    The half-open window ``[window_start, window_end)`` is anchored to the first
    qualifying interest occurrence of the window. The handler counts the actual
    additional occurrences from the durable ``job_interest_events`` history at
    window end, so replays never increase counts and a premature summary is
    never emitted at the fourth occurrence.
    """

    job_id: str = Field(description="Job UUID the window belongs to")
    window_start: str = Field(description="ISO UTC window anchor (first qualifying occurrence)")
    window_end: str = Field(description="ISO UTC exclusive end of the ten-minute window")


class ExternalDeclarationExpirePayload(BaseModel):
    """Immutable response deadline provenance for one RECORD_ONLY declaration."""

    declaration_id: str = Field(description="Declaration UUID matching the action entity")
    expires_at: str = Field(description="Original declaration deadline; retries never extend it")


class RequestExpirePayload(BaseModel):
    """Deadline provenance for ``REQUEST_EXPIRE`` (Prompt 12).

    The deadline is ``min(sent_at + REQUEST_TTL_SECONDS, first_shift_start)`` and
    is captured once at request creation. The handler revalidates it against the
    persisted row rather than trusting either the payload or current settings, so
    a superseded or re-timed generation is an explicit safe no-op.
    """

    request_id: str = Field(description="Job request UUID (must equal the entity id)")
    job_id: str = Field(description="Owning job UUID")
    sent_at: str = Field(description="ISO UTC request creation instant this generation belongs to")
    deadline: str = Field(description="ISO UTC authoritative expiry instant for this generation")


@dataclass(frozen=True, slots=True)
class RecurrenceSpec:
    """Recurrence with bounded catch-up (decision a).

    Daily by default (``ist_time`` in Asia/Kolkata). ``hourly=True`` runs at the top of every
    IST hour and ignores ``ist_time``; it exists for the TTS cache sweep (D-19-M, target physical
    deletion within 24 hours). Catch-up is still the latest due occurrence only.
    """

    ist_time: str = "00:00"
    catch_up: str = "latest_due_occurrence_only"
    hourly: bool = False


@dataclass(frozen=True, slots=True)
class TimerSpec:
    action_type: str
    owner_prompt: str
    entity_type: str
    payload_model: type[BaseModel]
    identity_scope: str
    due_rule: str
    timezone: str
    prerequisites: str
    outcome: str
    cancellation: str
    retry_contract: str
    notifications_audit: str
    readiness: str
    recurrence: RecurrenceSpec | None = None


DEFAULT_RETRY = "6 durable claims; backoff 30s/2m/10m/1h/1h after failures 1-5 (E11)"
BUSINESS_CANCEL = "cancelled by the superseding business transition while pending"
UTC_TIME = "UTC (timestamptz); business-local times in Asia/Kolkata"


def _business(
    action_type: str,
    owner: str,
    entity: str,
    due: str,
    prerequisites: str,
    outcome: str,
    notifications: str,
    *,
    payload: type[BaseModel] = EmptyPayload,
    cancellation: str = BUSINESS_CANCEL,
    readiness: str = "future",
) -> TimerSpec:
    return TimerSpec(
        action_type=action_type,
        owner_prompt=owner,
        entity_type=entity,
        payload_model=payload,
        identity_scope=f"{action_type}:<entity>:<entity_id>:v<generation>",
        due_rule=due,
        timezone=UTC_TIME,
        prerequisites=prerequisites,
        outcome=outcome,
        cancellation=cancellation,
        retry_contract=DEFAULT_RETRY,
        notifications_audit=notifications,
        readiness=readiness,
    )


def _recurring(
    action_type: str,
    owner: str,
    ist_time: str,
    outcome: str,
    notifications: str,
    *,
    readiness: str = "future",
    prerequisites: str = "occurrence not already materialized in any lifecycle state",
) -> TimerSpec:
    return TimerSpec(
        action_type=action_type,
        owner_prompt=owner,
        entity_type="recurring_occurrence",
        payload_model=EmptyPayload,
        identity_scope=f"{action_type}:daily:<IST local date>:v<generation>",
        due_rule=f"daily {ist_time} Asia/Kolkata; catch-up: latest due occurrence only",
        timezone="Asia/Kolkata business date; stored UTC",
        prerequisites=prerequisites,
        outcome=outcome,
        cancellation="cancelled when the owning maintenance feature is withdrawn",
        retry_contract=DEFAULT_RETRY,
        notifications_audit=notifications,
        readiness=readiness,
        recurrence=RecurrenceSpec(ist_time=ist_time),
    )


def _hourly(
    action_type: str,
    owner: str,
    outcome: str,
    notifications: str,
    *,
    readiness: str = "future",
) -> TimerSpec:
    return TimerSpec(
        action_type=action_type,
        owner_prompt=owner,
        entity_type="recurring_occurrence",
        payload_model=EmptyPayload,
        identity_scope=f"{action_type}:hourly:<IST hour>:v<generation>",
        due_rule=(
            "hourly at the top of each hour, Asia/Kolkata; catch-up: latest due occurrence only"
        ),
        timezone="Asia/Kolkata business hour; stored UTC",
        prerequisites="occurrence not already materialized in any lifecycle state",
        outcome=outcome,
        cancellation="cancelled when the owning maintenance feature is withdrawn",
        retry_contract=DEFAULT_RETRY,
        notifications_audit=notifications,
        readiness=readiness,
        recurrence=RecurrenceSpec(hourly=True),
    )


MANIFEST: tuple[TimerSpec, ...] = (
    # ---- Part E11 timers -------------------------------------------------
    _business(
        "REQUEST_EXPIRE",
        "12",
        "job_request",
        "min(sent_at + REQUEST_TTL_SECONDS, first shift start) (Part M1)",
        "request still PENDING; now >= expires_at means expired even if the handler is late",
        (
            "expire request, honour unchanged, reopen job or expire it once the first "
            "shift has begun"
        ),
        "request.expired plus job.reopened intents via outbox; job_status audit event",
        payload=RequestExpirePayload,
        readiness="implemented",
    ),
    _business(
        "FUNDING_WINDOW_EXPIRE",
        "14",
        "funding_obligation",
        "min(accepted_at + 2 hours, job start - 15 minutes) (Part M1)",
        "ESCROW payment mode only (never RECORD_ONLY); funding predicate still unmet",
        "release worker reservation, employer funding_missed (-2), reopen job",
        "funding_expired notification; honour event via engine; audit",
        readiness="implemented",
    ),
    _business(
        "FUNDING_REMINDER",
        "14",
        "funding_obligation",
        "accepted_at + 1 hour",
        "ESCROW mode; obligation still unfunded",
        "remind employer",
        "funding_reminder notification via outbox",
        readiness="implemented",
    ),
    _business(
        "ARRIVAL_AUTO_CONFIRM",
        "15",
        "work_unit",
        "arrival_marked_at + 30 minutes",
        "arrival recorded, employer confirmation still pending; arrival protections apply",
        "auto-confirm arrival",
        "arrival_auto_confirmed notification; work event audit",
        readiness="implemented",
    ),
    _business(
        "NO_SHOW_REMINDER",
        "15",
        "work_unit",
        "shift_start + 2 hours",
        "shift started, neither arrival nor no-fault exception recorded",
        "remind both parties",
        "no_show_reminder notification via outbox",
        readiness="implemented",
    ),
    _business(
        "NO_SHOW_DECLARE",
        "15",
        "work_unit",
        "min(shift_start + 4 hours, shift_end) (binding cutoff)",
        "no arrival by cutoff; no-fault exceptions (emergency, connectivity, unsafe "
        "workplace) and arrival protections block declaration; evidence/eligibility "
        "required before honour effect",
        "mark no-show, refund day",
        "no_show_declared notification; honour event only with eligible evidence; audit",
        readiness="implemented",
    ),
    _business(
        "APPROVAL_REMINDER_12H",
        "15",
        "work_unit",
        "work_finished_at + 12 hours",
        "work submitted for review, employer not yet decided",
        "remind employer",
        "approval_reminder notification via outbox",
        readiness="implemented",
    ),
    _business(
        "APPROVAL_REMINDER_22H",
        "15",
        "work_unit",
        "work_finished_at + 22 hours",
        "work submitted for review, employer not yet decided",
        "remind employer",
        "approval_reminder notification via outbox",
        readiness="implemented",
    ),
    _business(
        "AUTO_APPROVE",
        "15",
        "work_unit",
        "work_finished_at + 24 hours",
        "work submitted for review, employer still silent; uses the module state machine",
        "approve and release",
        "work_auto_approved notification; employer_silent_review honour event; audit",
        readiness="implemented",
    ),
    _business(
        "WAGE_PROPOSAL_EXPIRE",
        "15/16",
        "wage_proposal",
        "proposal_sent_at + 24 hours",
        "proposal still pending decision",
        "expire proposal",
        "wage_proposal_decided notification (expired)",
        readiness="implemented",
    ),
    _business(
        "DISPUTE_RESPONSE_DUE",
        "17",
        "dispute",
        "raised_at + 24 hours",
        "dispute open, response not yet filed",
        "mark response overdue",
        "dispute_response_due notification; dispute audit",
        readiness="implemented",
    ),
    _business(
        "DISPUTE_SLA_24H",
        "17",
        "dispute",
        "raised_at + 24 hours",
        "dispute unresolved",
        "admin reminder",
        "dispute_sla_24h admin alert; audit",
        readiness="implemented",
    ),
    _business(
        "DISPUTE_SLA_48H",
        "17",
        "dispute",
        "raised_at + 48 hours",
        "dispute unresolved",
        "overdue flag, admin reminder",
        "dispute_sla_48h admin alert; audit",
        readiness="implemented",
    ),
    _business(
        "DISPUTE_SLA_72H",
        "17",
        "dispute",
        "raised_at + 72 hours",
        "dispute unresolved",
        "escalate",
        "dispute_overdue admin alert; audit",
        readiness="implemented",
    ),
    _business(
        "HOLD_EXPIRY_WARNING",
        "14",
        "escrow_tranche",
        "hold_until - 24 hours",
        "tranche still held; hold_until set",
        "warn admin and employer",
        "hold_expiry_warning notification; admin alert; audit",
        readiness="implemented",
    ),
    _business(
        "TRANCHE_FUNDING_EXPIRE",
        "14",
        "funding_order",
        "order_created_at + 30 minutes",
        "payment order still unpaid",
        "expire unpaid payment order",
        "payment_failed_needs_action notification; payment event audit",
        readiness="implemented",
    ),
    _business(
        "TRANCHE_STUCK_CHECK",
        "14",
        "escrow_tranche",
        "release/refund started + 30 minutes",
        "tranche still in RELEASING/REFUNDING",
        "alert and retry via the payment module state machine",
        "stuck_payment admin alert; audit",
        readiness="implemented",
    ),
    _business(
        "JOB_EXPIRE",
        "10",
        "job",
        "earlier of (following local midnight after start_date, "
        "last qualifying activity + JOB_IDLE_EXPIRY_DAYS)",
        "job still OPEN; authoritative deadline unchanged; handler revalidates both "
        "the state and the current deadline under the action fence",
        "expire open job (OPEN -> EXPIRED)",
        "job_expired notification to the employer via outbox; job_status history row",
        payload=JobExpiryPayload,
        readiness="implemented",
    ),
    _business(
        "APPROVAL_QUEUE_SLA_20H",
        "05/06",
        "approval_request",
        "submitted_at + 20 hours",
        "approval request still in 'submitted'; original submission deadline verified",
        "authorized administrative reminder (approval_overdue class)",
        "admin-only alert + mandatory audit (approval_sla.reminder)",
        payload=ApprovalSlaPayload,
        readiness="implemented",
    ),
    _business(
        "APPROVAL_QUEUE_SLA_24H",
        "05/06",
        "approval_request",
        "submitted_at + 24 hours (= due_at)",
        "approval request still in 'submitted'; read-time overdue computation preserved",
        "authorized administrative overdue alert",
        "admin-only alert + mandatory audit (approval_sla.overdue)",
        payload=ApprovalSlaPayload,
        readiness="implemented",
    ),
    # ---- Recurring maintenance (Prompt 09 owns engine and current handlers) --
    _recurring(
        "OTP_LOG_PURGE",
        "09",
        "02:00",
        "delete otp_events older than 30 days (Part J4); bounded batches; "
        "authentication state untouched",
        "audit summary; no plaintext OTP material",
        readiness="implemented",
    ),
    _recurring(
        "RETENTION_JOBS",
        "09",
        "02:00",
        "12-month notification retention (Part J4) excluding security/receipt "
        "evidence; broader deletion remains Prompt 20",
        "audit summary of purged and preserved counts",
        readiness="implemented",
    ),
    _recurring(
        "LEDGER_VERIFY",
        "09",
        "03:00",
        "read-only F7 items 4-6: ledger invariant check, stuck-tranche detection, "
        "hold-expiry warnings; never repairs",
        "deduplicated audit alerts (ledger.verify_mismatch)",
        readiness="implemented",
    ),
    _recurring(
        "HONOUR_VERIFY",
        "08",
        "03:00",
        "read-only Honour chain verification (Prompt 08 handler); never repairs or mutates scores",
        "deduplicated audit alerts (honour.verify_mismatch)",
        readiness="implemented",
    ),
    _hourly(
        "TTS_CACHE_SWEEP",
        "19",
        "expire, invalidate and physically delete private TTS audio (D-19-M); bounded batches; "
        "resumable; retries transient storage failures; never touches AI accounting",
        "structured error log for persistent deletion failures "
        "(ai_tts_deletion_persistent_failure); rows stay pending",
        readiness="implemented",
    ),
    _recurring(
        "RECONCILE",
        "14",
        "03:00",
        "provider-side F7 items 1-3 (reconciliation_runs/items); requires the "
        "payment provider interface",
        "reconciliation_mismatch admin alert; audit",
        readiness="implemented",
    ),
    # ---- Part M8 additional mandatory timers -----------------------------
    _business(
        "WORK_FINISH_REMINDER",
        "15",
        "work_unit",
        "shift_end",
        "shift ended without a completion submission",
        "support queue reminder",
        "admin alert + audit (support queue)",
        readiness="implemented",
    ),
    _business(
        "WORK_COMPLETION_OVERDUE",
        "15",
        "work_unit",
        "shift_end + 24 hours",
        "completion still missing after reminder",
        "support queue escalation",
        "admin alert + audit",
        readiness="implemented",
    ),
    _business(
        "HOURLY_CLOCK_OUT_REMINDER",
        "16",
        "hourly_session",
        "shift_end",
        "hourly session still open at shift end",
        "support queue reminder",
        "notification via outbox; audit",
    ),
    _business(
        "HOURLY_CLOCK_OUT_OVERDUE",
        "16",
        "hourly_session",
        "shift_end + 24 hours",
        "hourly session still open after reminder",
        "support queue escalation",
        "admin alert + audit",
        readiness="implemented",
    ),
    _business(
        "NEXT_DAY_FUNDING_REMINDER_18",
        "14",
        "escrow_tranche",
        "previous day 18:00 Asia/Kolkata, only if unfunded",
        "next-day assignment exists and is unfunded; ESCROW mode only",
        "remind employer",
        "funding_reminder notification via outbox",
        readiness="implemented",
    ),
    _business(
        "NEXT_DAY_FUNDING_REMINDER_1930",
        "14",
        "escrow_tranche",
        "previous day 19:30 Asia/Kolkata, only if unfunded",
        "next-day assignment exists and is unfunded; ESCROW mode only",
        "remind employer",
        "funding_reminder notification via outbox",
        readiness="implemented",
    ),
    _business(
        "NEXT_DAY_FUNDING_EXPIRE",
        "14",
        "escrow_tranche",
        "shift_start - 1 hour",
        "assignment still unfunded at cutoff; ESCROW mode only",
        "expire funding window",
        "funding_expired notification; honour event; audit",
        readiness="implemented",
    ),
    _business(
        "UNFUNDED_JOB_CANCEL",
        "14",
        "escrow_tranche",
        "funding cutoff + 24 hours",
        "assignment still unfunded after expiry",
        "cancel unfunded booking and reopen",
        "job_cancelled notification; audit",
        readiness="implemented",
    ),
    _business(
        "NO_SHOW_DECISION_EXPIRE",
        "15",
        "work_unit",
        "no_show_declared_at + 24 hours",
        "no-show decision window elapsed; future-only reopening; no-fault "
        "exceptions and appeal rights preserved",
        "expire no-show decision window",
        "audit; dispute/appeal paths unchanged",
        readiness="implemented",
    ),
    _recurring(
        "DISPUTE_OVERDUE_DIGEST",
        "17",
        "17:30",
        "overdue digest to admins; truncates only after durable digest proof",
        "dispute_overdue admin alert; audit",
        prerequisites="dispute overdue and unresolved",
        readiness="implemented",
    ),
    _business(
        "EXTERNAL_PAYMENT_REMINDER",
        "15",
        "external_payment_record",
        "agreed due + 24 hours",
        "external payment still outstanding",
        "remind responsible party",
        "notification via outbox; audit",
        readiness="implemented",
    ),
    _business(
        "EXTERNAL_PAYMENT_ESCALATE",
        "15/16",
        "external_payment_record",
        "agreed due + 72 hours",
        "external payment still outstanding after reminder",
        "escalate to support",
        "admin alert + audit",
        readiness="implemented",
    ),
    _business(
        "EXTERNAL_DECLARATION_EXPIRE",
        "13",
        "external_payment_declaration",
        "declared_at + 24 hours",
        "declaration still PENDING; expiry never deems payment",
        "expire declaration with no deemed payment",
        "notification via outbox; audit",
        payload=ExternalDeclarationExpirePayload,
        readiness="implemented",
    ),
    _business(
        "AVAILABILITY_EXPIRE",
        "11",
        "worker_availability",
        "available_updated_at + 24 hours (the fixed approved AVAILABILITY_TTL_SECONDS)",
        "availability generation not refreshed (payload refresh anchor still equals "
        "the live available_updated_at) and the approved window has elapsed; "
        "read-time expiry checks stay authoritative",
        "expire only the stale availability flag; preserve unrelated profile fields",
        "no honour penalty while unavailable; audit",
        payload=AvailabilityExpirePayload,
        readiness="implemented",
    ),
    _business(
        "HONOUR_APPEAL_OVERDUE",
        "18",
        "honour_appeal",
        "appeal_submitted_at + 72 hours",
        "appeal still open after the documented SLA",
        "support alert only",
        "admin alert + audit; never an automatic decision",
        # Prompt 18 implements the handler (scheduler.handlers) and schedules
        # it atomically on appeal submission; deciding the appeal cancels it.
        readiness="implemented",
    ),
    # ---- Prompt 09 §28 canonical inventory (binding action-type names) ----
    # Future workflow types from the owned action-type inventory. They are
    # governed by this manifest now (identity, cancellation, due rules and
    # preconditions are pinned); the owning prompts implement the handlers.
    # Where Part M8 narrative tables use a different descriptive name for the
    # same timer, the §28 canonical name below is the one future handlers must
    # use; the narrative entries above remain declared coverage.
    _business(
        "SESSION_REMINDER",
        "12",
        "hourly_session",
        "before every hourly session's scheduled clock-out, at its planned time",
        "session still active",
        "reminder for the planned clock-out",
        "notification; audit",
        # Owner decision O5' (Prompt 16): this canonical name is the ONLY
        # hourly clock-out reminder. It is implemented by Prompt 16's hourly
        # handler; the Part M8 narrative alias HOURLY_CLOCK_OUT_REMINDER above
        # stays permanently `future` and must never be registered or executed.
        readiness="implemented",
    ),
    _business(
        "MATCH_AUTOEXPIRE",
        "11",
        "job_match",
        "match response deadline",
        "match unresolved (no worker response)",
        "expire the match",
        "match_expired notification; audit",
    ),
    # ---- Prompt 11 automatic matching (owner-approved canonical identity) ----
    _business(
        "MATCH_BLAST",
        "11",
        "job",
        "immediate at job publication (scheduled inside the creation transaction)",
        "job still OPEN, visible and unexpired at execution; current employer "
        "eligibility; current candidate eligibility and daily blast quotas",
        "select the top eligible workers by tier precedence and within-tier score, "
        "record durable match_blasts recipients and enqueue per-recipient intents",
        "match_blast_new_job notifications via outbox; no provider call in-transaction",
        payload=MatchBlastPayload,
        readiness="implemented",
    ),
    _business(
        "INTEREST_BATCH_SUMMARY",
        "11",
        "interest_window",
        "window_start + 10 minutes (half-open window end)",
        "the durable window recorded additional qualifying interest occurrences "
        "beyond the first three; the job is still eligible for new-interest alerts",
        "emit one batch summary covering the additional occurrences",
        "interest_batch_summary notification via outbox; audit",
        payload=InterestBatchPayload,
        readiness="implemented",
    ),
    _business(
        "DAILY_SUMMARY",
        "12",
        "user_daily_summary",
        "daily at configured local time",
        "user preference enabled; withdrawable before generation",
        "create the daily summary notification",
        "daily_summary notification; audit",
    ),
    _business(
        "PAYMENT_ESCALATION",
        "13",
        "payment",
        "after unresolved payment threshold",
        "payment unresolved",
        "admin escalation",
        "admin alert + audit",
    ),
    _business(
        # RETIRED (Prompt 17, OD-11): DISPUTE_DUE_REMINDER was a legacy
        # duplicate identity for the Prompt 17 response-due timer. It is now
        # a manifest-only ALIAS of DISPUTE_RESPONSE_DUE (see
        # ALIAS_TO_CANONICAL): it can never be scheduled or registered, so no
        # duplicate timers can exist. Any pre-existing rows keep their stored
        # action type untouched (compatible history, never executed).
        "DISPUTE_DUE_REMINDER",
        "17",
        "dispute",
        "before response SLA deadline",
        "dispute open",
        "reminder",
        "notification; audit",
    ),
    _business(
        # Verification/profile review expiry belongs to the admin review queue
        # (Prompts 05/06), not to requests and booking.
        "REVIEW_EXPIRE",
        "05/06",
        "document_review",
        "review deadline",
        "review still pending",
        "expire the review",
        "notification; audit",
    ),
    _business(
        # Legacy name only; FUNDING_WINDOW_EXPIRE is the single canonical P14
        # obligation. This entry stays manifest-only and must never be scheduled.
        "BOOKING_EXPIRE",
        "14",
        "booking",
        "legacy booking deadline; distinct from canonical funding obligation, not activated",
        "booking still pending",
        "no handler: superseded by the Prompt 14 funding obligation",
        "none until resolved",
    ),
    _business(
        "FUNDING_DEADLINE",
        "11",
        "escrow_tranche",
        "funding_deadline_at",
        "tranche still unfunded",
        "mark funding expired",
        "notification; audit",
    ),
    _business(
        "SCHEDULE_RELEASE",
        "13",
        "payment_schedule",
        "release time",
        "schedule active",
        "release the schedule",
        "audit",
    ),
    _business(
        "JOB_STATUS_REMINDER",
        "13",
        "job",
        "planned transition time + N",
        "status unchanged",
        "reminder",
        "notification; audit",
    ),
    _business(
        "WORKER_RESPONSE_SLA",
        "13",
        "job_offer",
        "offer time + 1 hour",
        "response still pending",
        "escalate",
        "admin alert + audit",
    ),
    _business(
        "CLAIM_REVIEW_SLA",
        "13",
        "payment_claim",
        "claim opened + 3 days",
        "claim still pending review",
        "escalate",
        "admin alert + audit",
    ),
    _business(
        "RECONCILIATION_MISMATCH",
        "13",
        "payment",
        "mismatch found + 24 hours",
        "mismatch unresolved",
        "admin alert",
        "reconciliation_mismatch admin alert + audit",
    ),
    _business(
        "STUCK_PAYMENT",
        "13",
        "payment",
        "provider pending + 4 hours",
        "payment still pending",
        "admin alert",
        "stuck_payment admin alert + audit",
    ),
    _business(
        "REFUND_SLA",
        "13",
        "refund",
        "refund approved + 3 days",
        "refund still pending",
        "escalate",
        "admin alert + audit",
    ),
    _business(
        "WORKER_REVIEW_SLA",
        "13",
        "worker_review",
        "review requested + 24 hours",
        "review still pending",
        "reminder",
        "notification; audit",
    ),
    _business(
        "EMPLOYER_REVIEW_SLA",
        "13",
        "employer_review",
        "review requested + 24 hours",
        "review still pending",
        "reminder",
        "notification; audit",
    ),
    _business(
        "LEDGER_CLOSE",
        "13",
        "accounting_period",
        "month end + 2 days",
        "period still open",
        "close the accounting period; truncates only after durable close proof",
        "audit",
    ),
    # Period-based recurring types (monthly/per-settlement): their occurrence
    # identity is per accrual/accounting period and generation, not per IST day,
    # so they carry business identities until their owning prompt defines the
    # period materializer.
    _business(
        "PROVIDER_RECONCILE",
        "14",
        "provider_settlement",
        "per settlement period (per prompt 14 cadence)",
        "settlement data exists for the period; requires the payment provider "
        "interface (never a fake reconciliation handler)",
        "creates ledger verification actions; durable reconcile proof",
        "reconciliation_mismatch admin alert only on proof",
        readiness="implemented",
    ),
    _business(
        "INTEREST_PAYOUT",
        "11",
        "interest_accrual_run",
        "monthly, per accrual period and generation",
        "eligible accruals exist for the period",
        "create payment actions for eligible accruals",
        "interest_received notification; audit",
    ),
    _business(
        "INTEREST_RECONCILE",
        "13",
        "interest_period",
        "monthly, after period close",
        "interest period closed",
        "reconcile interest accruals",
        "reconciliation_mismatch admin alert on mismatch; audit",
    ),
)

BY_TYPE: dict[str, TimerSpec] = {spec.action_type: spec for spec in MANIFEST}
RECURRING: tuple[TimerSpec, ...] = tuple(s for s in MANIFEST if s.recurrence is not None)
IMPLEMENTED: frozenset[str] = frozenset(
    spec.action_type for spec in MANIFEST if spec.readiness == "implemented"
)

#: Established name equivalences between §28 canonical action types and Part M8
#: narrative timer names (see docs/SCHEDULER.md §14 traceability). The canonical
#: name is the ONLY authoritative future action identity: an alias must never
#: receive its own handler, its own schedule() calls, or independent business
#: deduplication. Equivalences not listed here are UNRESOLVED and must be
#: re-confirmed by the owning prompt before either name is activated.
ALIAS_TO_CANONICAL: dict[str, str] = {
    "HOURLY_CLOCK_OUT_REMINDER": "SESSION_REMINDER",
    # Prompt 17 OD-11: the retired duplicate dispute reminder identity. The
    # single canonical timer is DISPUTE_RESPONSE_DUE.
    "DISPUTE_DUE_REMINDER": "DISPUTE_RESPONSE_DUE",
}


def _assert_manifest_is_consistent() -> None:
    keys = [spec.action_type for spec in MANIFEST]
    if len(keys) != len(set(keys)):
        raise RuntimeError("timer manifest contains duplicate action types")
    for spec in MANIFEST:
        if not spec.action_type.isupper() or " " in spec.action_type:
            raise RuntimeError(f"action type {spec.action_type!r} violates the naming rule")
        if spec.readiness not in {"implemented", "future"}:
            raise RuntimeError(f"unknown readiness for {spec.action_type}")
        if (
            spec.recurrence is not None
            and spec.readiness == "future"
            and spec.action_type not in {"RECONCILE", "DISPUTE_OVERDUE_DIGEST"}
        ):
            raise RuntimeError(f"unowned recurrence for {spec.action_type}")
    for alias, canonical in ALIAS_TO_CANONICAL.items():
        if alias not in BY_TYPE or canonical not in BY_TYPE:
            raise RuntimeError(f"alias mapping {alias}->{canonical} references unknown types")
        if BY_TYPE[alias].entity_type != BY_TYPE[canonical].entity_type:
            raise RuntimeError(f"alias {alias} must share the entity of {canonical}")
        if BY_TYPE[alias].readiness != "future":
            raise RuntimeError(
                f"alias {alias} must never be executable; register {canonical} instead"
            )


_assert_manifest_is_consistent()
