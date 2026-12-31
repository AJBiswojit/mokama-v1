"""Implemented scheduler handlers and the production registry (Prompt 09).

Only genuinely implementable handlers are registered: every entry performs its
required operation and is atomic with its action completion. Manifest types
without a registered handler can never be scheduled or executed, and no
placeholder returns success for an unavailable business operation. Synthetic
test handlers live in test registries and never reach this module.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, cast

from sqlalchemy import delete, exists, func, not_, select, text
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.uow import UnitOfWork
from app.db.models.enums import LedgerAccount
from app.db.models.identity import ApprovalRequest, OTPEvent
from app.db.models.jobs import BookingAssignment
from app.db.models.payments import (
    EscrowTranche,
    ExternalPaymentDeclaration,
    ExternalPaymentRecord,
    LedgerEntry,
)
from app.db.models.trust_ops import AuditLog, Notification, NotificationDelivery, OutboxEvent
from app.modules.notifications.channels import MANDATORY_SECURITY_TYPES
from app.modules.scheduler.contracts import (
    Handler,
    HandlerContext,
    HandlerMode,
    HandlerRegistry,
    HandlerResult,
    RetryableInfraError,
    SchedulerError,
    SelfManagedContext,
    StaleClaimError,
)

OTP_RETENTION_DAYS = 30
NOTIFICATION_RETENTION_DAYS = 365
PURGE_BATCH = 500
PURGE_MAX_BATCHES = 100  # bounded per run: leftovers purge on the next occurrence
LEDGER_STUCK_MINUTES = 30
LEDGER_HOLD_WARNING_HOURS = 24
VERIFY_CHAIN_LIMIT = 500
FINDING_LIMIT = 100

#: Recovery/security evidence is preserved by notification retention until the
#: Prompt 20 evidence policy decides otherwise (approved decision d).
PROTECTED_NOTIFICATION_TYPES: frozenset[str] = MANDATORY_SECURITY_TYPES | frozenset(
    {"recovery_old_phone_notice", "recovery_review_rejected", "recovery_completed"}
)

#: Deliveries in these states carry no provider evidence and are terminal.
CLEAN_DELIVERY_STATES: tuple[str, ...] = ("sent", "delivered", "failed")


@dataclass(frozen=True, slots=True)
class Finding:
    kind: str
    detail: str
    subject: str

    @property
    def content_key(self) -> str:
        raw = f"{self.kind}|{self.subject}|{self.detail}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


#: F7 items 4-6: the fixed LEDGER_VERIFY finding kinds (read-only checks).
LEDGER_FINDING_KINDS: tuple[str, ...] = (
    "unbalanced_group",
    "tranche_total_mismatch",
    "stuck_tranche",
    "hold_expiring",
)


# --------------------------------------------------------------------------
# Mode B: HONOUR_VERIFY (Prompt 08 handler, replay-safe, deduplicated alerts)
# --------------------------------------------------------------------------
async def honour_verify(ctx: SelfManagedContext) -> HandlerResult:
    """Nightly Honour chain verification; never mutates scores or events.

    ``run_verification`` is self-idempotent, so replay after a crash cannot
    double-apply; the completion is also recorded in the replay-stable state
    map for auditability of the run.
    """
    if not await ctx.renew():
        raise StaleClaimError("HONOUR_VERIFY claim is no longer current")
    from app.modules.honour import verify as honour_verify_module

    report = await honour_verify_module.run_verification(
        ctx.sessions, now=ctx.clock.now(), limit=VERIFY_CHAIN_LIMIT
    )
    ctx.mark_done("run_verification", **report.as_dict())
    return HandlerResult(result=report.as_dict())


# --------------------------------------------------------------------------
# Mode B: LEDGER_VERIFY (read-only F7 items 4-6; never repairs)
# --------------------------------------------------------------------------
async def _ledger_findings(
    sessions: async_sessionmaker[AsyncSession], now: dt.datetime
) -> list[Finding]:
    findings: list[Finding] = []
    async with UnitOfWork(sessions) as uow:
        await uow.session.raw.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        # F5 invariant: each ledger group balances (debits = credits).
        unbalanced = (
            await uow.session.raw.execute(
                select(
                    LedgerEntry.entry_group_id,
                    func.coalesce(
                        func.sum(LedgerEntry.amount_paise).filter(LedgerEntry.direction == "debit"),
                        0,
                    ),
                    func.coalesce(
                        func.sum(LedgerEntry.amount_paise).filter(
                            LedgerEntry.direction == "credit"
                        ),
                        0,
                    ),
                )
                .group_by(LedgerEntry.entry_group_id)
                .having(
                    func.coalesce(
                        func.sum(LedgerEntry.amount_paise).filter(LedgerEntry.direction == "debit"),
                        0,
                    )
                    != func.coalesce(
                        func.sum(LedgerEntry.amount_paise).filter(
                            LedgerEntry.direction == "credit"
                        ),
                        0,
                    )
                )
                .limit(FINDING_LIMIT)
            )
        ).all()
        for group_id, debit_sum, credit_sum in unbalanced:
            findings.append(
                Finding(
                    "unbalanced_group",
                    f"debit={debit_sum}:credit={credit_sum}",
                    str(group_id),
                )
            )

        # F5 invariant: amount = released + refunded + still_held, still_held >= 0,
        # for funded tranches (still_held is the ESCROW_HELD ledger balance).
        held_sub = (
            select(
                LedgerEntry.tranche_id.label("tranche_id"),
                (
                    func.coalesce(
                        func.sum(LedgerEntry.amount_paise).filter(
                            LedgerEntry.direction == "credit"
                        ),
                        0,
                    )
                    - func.coalesce(
                        func.sum(LedgerEntry.amount_paise).filter(LedgerEntry.direction == "debit"),
                        0,
                    )
                ).label("held"),
            )
            .where(LedgerEntry.account == LedgerAccount.ESCROW_HELD.value)
            .group_by(LedgerEntry.tranche_id)
            .subquery()
        )
        mismatched = (
            await uow.session.raw.execute(
                select(
                    EscrowTranche.id,
                    EscrowTranche.amount_paise,
                    EscrowTranche.released_to_worker_paise,
                    EscrowTranche.refunded_to_employer_paise,
                    held_sub.c.held,
                )
                .select_from(
                    EscrowTranche.__table__.join(
                        held_sub, EscrowTranche.id == held_sub.c.tranche_id
                    )
                )
                .where(
                    (held_sub.c.held < 0)
                    | (
                        EscrowTranche.amount_paise
                        != EscrowTranche.released_to_worker_paise
                        + EscrowTranche.refunded_to_employer_paise
                        + held_sub.c.held
                    )
                )
                .limit(FINDING_LIMIT)
            )
        ).all()
        for tranche_id, amount, released, refunded, held in mismatched:
            findings.append(
                Finding(
                    "tranche_total_mismatch",
                    f"amount={amount}:released={released}:refunded={refunded}:held={held}",
                    str(tranche_id),
                )
            )

        # D8: no tranche stuck in a transient state beyond its deadline.
        stuck_cutoff = now - dt.timedelta(minutes=LEDGER_STUCK_MINUTES)
        stuck = (
            await uow.session.raw.execute(
                select(EscrowTranche.id, EscrowTranche.status, EscrowTranche.updated_at)
                .where(
                    (
                        (EscrowTranche.status.in_(("RELEASING", "REFUNDING")))
                        & (EscrowTranche.updated_at <= stuck_cutoff)
                    )
                    | (
                        (EscrowTranche.status == "PENDING_FUNDING")
                        & (EscrowTranche.funding_deadline.is_not(None))
                        & (EscrowTranche.funding_deadline < now)
                    )
                )
                .order_by(EscrowTranche.id)
                .limit(FINDING_LIMIT)
            )
        ).all()
        for tranche_id, status, updated_at in stuck:
            findings.append(
                Finding(
                    "stuck_tranche",
                    f"status={status}:updated_at={updated_at.isoformat()}",
                    str(tranche_id),
                )
            )

        # F7 item 6: detect upcoming hold_until within 24 hours.
        holds = (
            await uow.session.raw.execute(
                select(EscrowTranche.id, EscrowTranche.hold_until, EscrowTranche.status)
                .where(
                    EscrowTranche.hold_until.is_not(None),
                    EscrowTranche.hold_until > now,
                    EscrowTranche.hold_until <= now + dt.timedelta(hours=LEDGER_HOLD_WARNING_HOURS),
                    EscrowTranche.status.in_(("FUNDED", "ON_HOLD_DISPUTE", "PARTIALLY_RELEASED")),
                )
                .order_by(EscrowTranche.hold_until, EscrowTranche.id)
                .limit(FINDING_LIMIT)
            )
        ).all()
        for tranche_id, hold_until, status in holds:
            findings.append(
                Finding(
                    "hold_expiring",
                    f"hold_until={hold_until.isoformat()}:status={status}",
                    str(tranche_id),
                )
            )
    return findings


async def ledger_verify(ctx: SelfManagedContext) -> HandlerResult:
    """Read-only database-side ledger/tranche integrity checks (F7 items 4-6).

    Never modifies ledger entries, tranche state or provider outcomes. Each
    finding is one business operation in the replay-stable state map: a crashed
    run resumes without re-alerting already-recorded discrepancies, and
    repeated verification of an unchanged discrepancy is content-deduplicated
    exactly like ``HONOUR_VERIFY``.
    """
    if not await ctx.renew():
        raise StaleClaimError("LEDGER_VERIFY claim is no longer current")
    findings = await _ledger_findings(ctx.sessions, ctx.clock.now())
    new_alerts = 0
    suppressed_alerts = 0
    for finding in findings:
        # One business operation per finding: written, then recorded in the
        # replay-stable state map, so a crash resumes at the first unwritten.
        if ctx.is_done(f"finding:{finding.content_key}"):
            continue
        alerts = await write_deduped_alerts(
            ctx.sessions,
            [finding],
            action="ledger.verify_mismatch",
            entity_type="ledger_verification",
            entity_id=ctx.claim.entity_id,
            extra={"action_type": ctx.claim.action_type},
        )
        ctx.mark_done(f"finding:{finding.content_key}", kind=finding.kind)
        new_alerts += alerts["new"]
        suppressed_alerts += alerts["suppressed"]
    return HandlerResult(
        result={
            "findings": len(findings),
            "new_alerts": new_alerts,
            "suppressed_alerts": suppressed_alerts,
        }
    )


async def write_deduped_alerts(
    sessions: async_sessionmaker[AsyncSession],
    findings: list[Finding],
    *,
    action: str,
    entity_type: str,
    entity_id: Any,
    extra: dict[str, Any],
) -> dict[str, int]:
    new = 0
    suppressed = 0
    async with UnitOfWork(sessions) as uow:
        for finding in findings:
            reason = f"verify:{finding.content_key}"
            already = await uow.session.raw.scalar(
                select(AuditLog.id).where(
                    AuditLog.action == action,
                    AuditLog.entity_type == entity_type,
                    AuditLog.reason == reason,
                )
            )
            if already is not None:
                suppressed += 1
                continue
            uow.session.raw.add(
                AuditLog(
                    actor_type="system",
                    actor_id=None,
                    action=action,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    reason=reason,
                    before=None,
                    after={"kind": finding.kind, "detail": finding.detail, **extra},
                )
            )
            new += 1
    return {"new": new, "suppressed": suppressed}


# --------------------------------------------------------------------------
# Mode A: APPROVAL_QUEUE_SLA_20H / _24H (Prompt 05/06 submission lifecycle)
# --------------------------------------------------------------------------
async def approval_sla_20h(ctx: HandlerContext) -> HandlerResult:
    return await _approval_sla(ctx, reminder=True)


async def approval_sla_24h(ctx: HandlerContext) -> HandlerResult:
    return await _approval_sla(ctx, reminder=False)


async def _approval_sla(ctx: HandlerContext, *, reminder: bool) -> HandlerResult:
    row = (
        await ctx.session.raw.execute(
            select(ApprovalRequest)
            .where(ApprovalRequest.id == ctx.claim.entity_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    await ctx.fence()
    if row is None:
        return ctx.noop("approval_missing")
    if row.state != "submitted":
        return ctx.noop("state_moved_on")
    expected = ctx.claim.payload.get("submitted_at")
    if (
        expected
        and row.submitted_at is not None
        and dt.datetime.fromisoformat(str(expected)) != row.submitted_at
    ):
        return ctx.noop("submission_identity_mismatch")
    alert = "approval_reminder" if reminder else "approval_overdue"
    ctx.session.raw.add(
        AuditLog(
            actor_type="system",
            actor_id=None,
            action=f"scheduler.approval_sla_{'reminder' if reminder else 'overdue'}",
            entity_type="approval_request",
            entity_id=row.id,
            reason=f"approval_sla:{ctx.claim.logical_key}",
            before={"state": row.state},
            after={
                "alert": alert,
                "catalogue_type": "approval_overdue",
                "action_type": ctx.claim.action_type,
                "submitted_at": row.submitted_at.isoformat() if row.submitted_at else None,
            },
        )
    )
    return ctx.done(alert=alert)


async def honour_appeal_overdue(ctx: HandlerContext) -> HandlerResult:
    """Prompt 18 appeal SLA: alert support at submission + 72h, never decide.

    Mirrors the approval-SLA shape (business row lock, fence, support alert
    audit row). A decided appeal is a no-op — deciding cancels the action,
    and a late tick after decision changes nothing.
    """
    from app.db.models.trust_ops import HonourAppeal

    row = (
        await ctx.session.raw.execute(
            select(HonourAppeal).where(HonourAppeal.id == ctx.claim.entity_id).with_for_update()
        )
    ).scalar_one_or_none()
    await ctx.fence()
    if row is None:
        return ctx.noop("appeal_missing")
    if row.state not in {"open", "under_review"}:
        return ctx.noop("state_moved_on")
    ctx.session.raw.add(
        AuditLog(
            actor_type="system",
            actor_id=None,
            action="scheduler.honour_appeal_overdue",
            entity_type="honour_appeal",
            entity_id=row.id,
            reason=f"honour_appeal_overdue:{ctx.claim.logical_key}",
            before={"state": row.state},
            after={
                "alert": "honour_appeal_overdue",
                "action_type": ctx.claim.action_type,
                "appellant_id": str(row.appellant_id),
                "submitted_at": row.created_at.isoformat(),
            },
        )
    )
    return ctx.done(alert="honour_appeal_overdue")


# --------------------------------------------------------------------------
# Mode A: OTP_LOG_PURGE (Part J4, 30-day OTP event retention)
# --------------------------------------------------------------------------
async def otp_log_purge(ctx: HandlerContext) -> HandlerResult:
    await ctx.fence()
    now = ctx.clock.now()
    cutoff = now - dt.timedelta(days=OTP_RETENTION_DAYS)
    deleted = 0
    for _ in range(PURGE_MAX_BATCHES):
        batch_ids = select(OTPEvent.id).where(OTPEvent.created_at < cutoff).limit(PURGE_BATCH)
        result = await ctx.session.raw.execute(
            delete(OTPEvent)
            .where(OTPEvent.id.in_(batch_ids))
            .execution_options(synchronize_session=False)
        )
        count = int(cast("CursorResult[Any]", result).rowcount or 0)
        deleted += count
        if count < PURGE_BATCH:
            break
    return ctx.done(deleted=deleted, cutoff=cutoff.isoformat())


# --------------------------------------------------------------------------
# Mode A: RETENTION_JOBS (Part J4, 12-month notification retention only)
# --------------------------------------------------------------------------
def _evidence_alias() -> Any:
    return NotificationDelivery.__table__.alias("retention_delivery")


async def retention_jobs(ctx: HandlerContext) -> HandlerResult:
    await ctx.fence()
    now = ctx.clock.now()
    cutoff = now - dt.timedelta(days=NOTIFICATION_RETENTION_DAYS)
    protected = sorted(PROTECTED_NOTIFICATION_TYPES)

    deliveries = _evidence_alias()
    unsafe = exists().where(
        (deliveries.c.notification_id == Notification.id)
        & (
            (deliveries.c.provider_message_id.is_not(None))
            | (deliveries.c.outcome.is_not(None))
            | (deliveries.c.status.notin_(CLEAN_DELIVERY_STATES))
        )
    )

    purged_notifications = 0
    purged_deliveries = 0
    for _ in range(PURGE_MAX_BATCHES):
        batch_ids = list(
            (
                await ctx.session.raw.execute(
                    select(Notification.id)
                    .where(
                        (Notification.created_at < cutoff)
                        & (Notification.notification_type.notin_(protected))
                        & not_(unsafe)
                    )
                    .limit(PURGE_BATCH)
                )
            )
            .scalars()
            .all()
        )
        if not batch_ids:
            break
        removed_deliveries = await ctx.session.raw.execute(
            delete(NotificationDelivery)
            .where(NotificationDelivery.notification_id.in_(batch_ids))
            .execution_options(synchronize_session=False)
        )
        removed_notifications = await ctx.session.raw.execute(
            delete(Notification)
            .where(Notification.id.in_(batch_ids))
            .execution_options(synchronize_session=False)
        )
        purged_notifications += int(cast("CursorResult[Any]", removed_notifications).rowcount or 0)
        purged_deliveries += int(cast("CursorResult[Any]", removed_deliveries).rowcount or 0)
        if len(batch_ids) < PURGE_BATCH:
            break

    preserved_protected = int(
        await ctx.session.raw.scalar(
            select(func.count())
            .select_from(Notification)
            .where(
                Notification.created_at < cutoff,
                Notification.notification_type.in_(protected),
            )
        )
        or 0
    )
    preserved_evidence = int(
        await ctx.session.raw.scalar(
            select(func.count())
            .select_from(Notification)
            .where(
                Notification.created_at < cutoff,
                Notification.notification_type.notin_(protected),
                unsafe,
            )
        )
        or 0
    )
    return ctx.done(
        purged_notifications=purged_notifications,
        purged_deliveries=purged_deliveries,
        preserved_protected=preserved_protected,
        preserved_evidence=preserved_evidence,
        cutoff=cutoff.isoformat(),
    )


async def external_declaration_expire(ctx: HandlerContext) -> HandlerResult:
    """Expire one pending declaration at its immutable 24-hour deadline."""
    try:
        declaration_id = uuid.UUID(str(ctx.claim.payload["declaration_id"]))
        expires_at = dt.datetime.fromisoformat(ctx.claim.payload["expires_at"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("invalid external declaration expiry payload") from exc
    if declaration_id != ctx.claim.entity_id or expires_at.tzinfo is None:
        raise ValueError("external declaration expiry identity mismatch")

    # Read the foreign identity first, then acquire business locks in the stable
    # assignment -> record -> declaration order before the action fence.
    declaration_ref = await ctx.session.scalar(
        select(ExternalPaymentDeclaration).where(ExternalPaymentDeclaration.id == declaration_id)
    )
    if declaration_ref is None:
        await ctx.fence()
        return ctx.noop("declaration_missing")
    record_ref = await ctx.session.scalar(
        select(ExternalPaymentRecord).where(ExternalPaymentRecord.id == declaration_ref.record_id)
    )
    if record_ref is None:
        raise ValueError("external payment record missing")
    assignment_result = await ctx.session.lock_row(
        select(BookingAssignment).where(BookingAssignment.id == record_ref.assignment_id)
    )
    assignment = assignment_result.scalar_one_or_none()
    if assignment is None:
        raise ValueError("external payment assignment missing")
    record_result = await ctx.session.lock_row(
        select(ExternalPaymentRecord).where(ExternalPaymentRecord.id == declaration_ref.record_id)
    )
    record = record_result.scalar_one_or_none()
    if record is None or record.assignment_id != assignment.id:
        raise ValueError("external payment record changed")
    declaration_result = await ctx.session.lock_row(
        select(ExternalPaymentDeclaration).where(ExternalPaymentDeclaration.id == declaration_id)
    )
    declaration = declaration_result.scalar_one_or_none()
    await ctx.fence()
    if declaration is None or declaration.status != "PENDING":
        return ctx.noop("declaration_not_pending")
    if declaration.expires_at != expires_at:
        return ctx.noop("declaration_deadline_superseded")
    now = ctx.clock.now()
    if now < expires_at:
        raise RetryableInfraError("external declaration expiry was claimed before its deadline")

    declaration.status = "EXPIRED"
    declaration.responded_at = now
    ctx.session.raw.add(
        AuditLog(
            actor_type="system",
            actor_id=None,
            action="payment.external_declaration_expired",
            entity_type="external_payment_declaration",
            entity_id=declaration.id,
            before={"status": "PENDING"},
            after={"status": "EXPIRED"},
        )
    )
    for user_id in (assignment.employer_id, assignment.worker_id):
        ctx.session.raw.add(
            OutboxEvent(
                event_key=f"external-declaration:{declaration.id}:expired:{user_id}",
                event_type="external_payment.expired",
                aggregate_type="external_payment_declaration",
                aggregate_id=declaration.id,
                payload={"user_id": str(user_id), "update_kind": "expired"},
            )
        )
    return ctx.done(status="EXPIRED")


# --------------------------------------------------------------------------
# Production registry
# --------------------------------------------------------------------------
async def tts_cache_sweep(ctx: SelfManagedContext) -> HandlerResult:
    """Hourly private TTS audio sweep (Prompt 19, D-19-M).

    Invalidates expired, orphaned and source-revoked audio, then physically deletes it in bounded,
    lease-protected batches. Storage is built from settings exactly as the request path does. The
    sweep never touches AI accounting, provider attempts or reservations.
    """
    if not await ctx.renew():
        raise StaleClaimError("TTS_CACHE_SWEEP claim is no longer current")
    from app.modules.ai import tts_cache
    from app.modules.users.storage import make_storage

    storage = make_storage(ctx.settings)
    counts = await tts_cache.sweep_once(ctx.sessions, storage, now=ctx.clock.now())
    return HandlerResult(result=counts)


@lru_cache(maxsize=1)
def production_registry() -> HandlerRegistry:
    registry = HandlerRegistry("production")
    registry.register(
        Handler(
            action_type="HONOUR_VERIFY",
            mode=HandlerMode.SELF_MANAGED,
            run=honour_verify,
            description="Prompt 08 Honour chain verification (replay-safe)",
        )
    )
    registry.register(
        Handler(
            action_type="LEDGER_VERIFY",
            mode=HandlerMode.SELF_MANAGED,
            run=ledger_verify,
            description="read-only F7 items 4-6 integrity checks (replay-safe)",
        )
    )
    registry.register(
        Handler(
            action_type="APPROVAL_QUEUE_SLA_20H",
            mode=HandlerMode.TRANSACTIONAL,
            run=approval_sla_20h,
            description="administrative reminder at submission + 20h",
        )
    )
    registry.register(
        Handler(
            action_type="APPROVAL_QUEUE_SLA_24H",
            mode=HandlerMode.TRANSACTIONAL,
            run=approval_sla_24h,
            description="administrative overdue alert at submission + 24h",
        )
    )
    registry.register(
        Handler(
            action_type="HONOUR_APPEAL_OVERDUE",
            mode=HandlerMode.TRANSACTIONAL,
            run=honour_appeal_overdue,
            description="Prompt 18: support alert when an honour appeal stays open past 72h",
        )
    )
    registry.register(
        Handler(
            action_type="OTP_LOG_PURGE",
            mode=HandlerMode.TRANSACTIONAL,
            run=otp_log_purge,
            description="Part J4 30-day OTP event retention",
        )
    )
    from app.modules.jobs.expiry import job_expire

    registry.register(
        Handler(
            action_type="JOB_EXPIRE",
            mode=HandlerMode.TRANSACTIONAL,
            run=job_expire,
            description=(
                "Prompt 10: expire an OPEN job at the earlier of the following local "
                "midnight after its start date and last qualifying activity + idle days"
            ),
        )
    )
    from app.modules.discovery.handlers import (
        availability_expire,
        interest_batch_summary,
        match_blast,
    )

    registry.register(
        Handler(
            action_type="MATCH_BLAST",
            mode=HandlerMode.TRANSACTIONAL,
            run=match_blast,
            description=(
                "Prompt 11: notify one generation of eligible candidates for a "
                "newly published job (tier precedence, then binding score order)"
            ),
        )
    )
    registry.register(
        Handler(
            action_type="INTEREST_BATCH_SUMMARY",
            mode=HandlerMode.TRANSACTIONAL,
            run=interest_batch_summary,
            description=(
                "Prompt 11: one batched employer summary per closed ten-minute "
                "interest window (beyond the individually alerted first three)"
            ),
        )
    )
    registry.register(
        Handler(
            action_type="AVAILABILITY_EXPIRE",
            mode=HandlerMode.TRANSACTIONAL,
            run=availability_expire,
            description=(
                "Prompt 11: clear one stale worker-availability generation at its "
                "TTL deadline (anchor-validated, never a Honour penalty)"
            ),
        )
    )
    from app.modules.requests.handlers import request_expire

    registry.register(
        Handler(
            action_type="REQUEST_EXPIRE",
            mode=HandlerMode.TRANSACTIONAL,
            run=request_expire,
            description=(
                "Prompt 12: expire an unanswered job request at "
                "min(sent_at + REQUEST_TTL_SECONDS, first shift start), reopening the "
                "listing only while reopening remains valid"
            ),
        )
    )
    registry.register(
        Handler(
            action_type="TTS_CACHE_SWEEP",
            mode=HandlerMode.SELF_MANAGED,
            run=tts_cache_sweep,
            description=(
                "Hourly private TTS audio expiry, invalidation and physical deletion (D-19-M)"
            ),
        )
    )
    registry.register(
        Handler(
            action_type="RETENTION_JOBS",
            mode=HandlerMode.TRANSACTIONAL,
            run=retention_jobs,
            description="12-month (fixed 365-day) notification retention (evidence preserved)",
        )
    )
    registry.register(
        Handler(
            action_type="EXTERNAL_DECLARATION_EXPIRE",
            mode=HandlerMode.TRANSACTIONAL,
            run=external_declaration_expire,
            description="Expire a pending RECORD_ONLY declaration at its immutable deadline",
        )
    )
    from app.modules.payments.handlers import (
        funding_reminder,
        funding_window_expire,
        hold_warning,
        order_expire,
        rolling,
        stuck,
    )
    from app.modules.payments.reconciliation import reconcile

    for action_type, handler in {
        "FUNDING_WINDOW_EXPIRE": funding_window_expire,
        "FUNDING_REMINDER": funding_reminder,
        "TRANCHE_FUNDING_EXPIRE": order_expire,
        "HOLD_EXPIRY_WARNING": hold_warning,
        "TRANCHE_STUCK_CHECK": stuck,
        "NEXT_DAY_FUNDING_REMINDER_18": rolling,
        "NEXT_DAY_FUNDING_REMINDER_1930": rolling,
        "NEXT_DAY_FUNDING_EXPIRE": rolling,
        "UNFUNDED_JOB_CANCEL": rolling,
    }.items():
        registry.register(
            Handler(
                action_type=action_type,
                mode=HandlerMode.TRANSACTIONAL,
                run=handler,
                description="Prompt 14 fenced escrow lifecycle",
            )
        )
    for action_type in ("RECONCILE", "PROVIDER_RECONCILE"):
        registry.register(
            Handler(
                action_type=action_type,
                mode=HandlerMode.SELF_MANAGED,
                run=reconcile,
                description="Prompt 14 provider transaction reconciliation",
            )
        )

    from app.modules.work.handlers import (
        approval_reminder,
        arrival_auto_confirm,
        auto_approve,
        external_payment_escalate,
        external_payment_reminder,
        hourly_clock_out_overdue,
        hourly_clock_out_reminder,
        no_show_decision_expire,
        no_show_declare,
        no_show_reminder,
        wage_proposal_expire,
        work_completion_overdue,
        work_finish_reminder,
    )

    for action_type, handler in {
        "ARRIVAL_AUTO_CONFIRM": arrival_auto_confirm,
        "NO_SHOW_REMINDER": no_show_reminder,
        "NO_SHOW_DECLARE": no_show_declare,
        "APPROVAL_REMINDER_12H": approval_reminder,
        "APPROVAL_REMINDER_22H": approval_reminder,
        "AUTO_APPROVE": auto_approve,
        "WAGE_PROPOSAL_EXPIRE": wage_proposal_expire,
        "WORK_FINISH_REMINDER": work_finish_reminder,
        "WORK_COMPLETION_OVERDUE": work_completion_overdue,
        "HOURLY_CLOCK_OUT_OVERDUE": hourly_clock_out_overdue,
        # O5': the canonical hourly clock-out reminder. The Part M8 alias
        # HOURLY_CLOCK_OUT_REMINDER stays unregistered (alias guard below).
        "SESSION_REMINDER": hourly_clock_out_reminder,
        "NO_SHOW_DECISION_EXPIRE": no_show_decision_expire,
        "EXTERNAL_PAYMENT_REMINDER": external_payment_reminder,
        "EXTERNAL_PAYMENT_ESCALATE": external_payment_escalate,
    }.items():
        registry.register(
            Handler(
                action_type=action_type,
                mode=HandlerMode.TRANSACTIONAL,
                run=handler,
                description="Prompt 15/16 fenced per-work-unit execution",
            )
        )

    from app.modules.disputes.handlers import (
        dispute_overdue_digest,
        dispute_response_due,
        dispute_sla_24h,
        dispute_sla_48h,
        dispute_sla_72h,
    )

    for action_type, handler in {
        "DISPUTE_RESPONSE_DUE": dispute_response_due,
        "DISPUTE_SLA_24H": dispute_sla_24h,
        "DISPUTE_SLA_48H": dispute_sla_48h,
        "DISPUTE_SLA_72H": dispute_sla_72h,
        "DISPUTE_OVERDUE_DIGEST": dispute_overdue_digest,
    }.items():
        registry.register(
            Handler(
                action_type=action_type,
                mode=HandlerMode.TRANSACTIONAL,
                run=handler,
                description="Prompt 17 dispute SLA timers",
            )
        )

    from app.modules.scheduler.manifest import ALIAS_TO_CANONICAL

    registered = registry.action_types()
    for alias, canonical in ALIAS_TO_CANONICAL.items():
        if alias in registered:
            raise SchedulerError(
                f"alias {alias} must never be registered; {canonical} is the "
                f"single authoritative action identity"
            )
    return registry


def production_action_types() -> frozenset[str]:
    return production_registry().action_types()
