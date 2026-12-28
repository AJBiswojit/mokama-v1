"""Prompt 17 dispute timers (TRANSACTIONAL scheduler handlers).

Every handler re-reads and locks the dispute, fences the claim, then acts
only if the dispute is still in the state the timer was armed for — late or
duplicate runs are harmless noops. Silence (a missing counterparty response)
never decides anything by itself.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import select

from app.db.models.disputes import Dispute
from app.db.models.identity import AdminUser
from app.modules.disputes.service import (
    OPEN_STATUSES,
    _audit,
    _notify,
    _sla_alert_targets,
    alert_admins,
)
from app.modules.scheduler.contracts import HandlerContext, HandlerResult
from app.modules.scheduler.recurrence import BUSINESS_TZ


async def _locked_dispute(ctx: HandlerContext) -> Dispute | None:
    dispute: Dispute | None = await ctx.session.scalar(
        select(Dispute).where(Dispute.id == ctx.claim.entity_id).with_for_update()
    )
    if dispute is None:
        await ctx.fence()
        return None
    await ctx.fence()
    return dispute


def _is_open(dispute: Dispute) -> bool:
    return dispute.status in OPEN_STATUSES


async def dispute_response_due(ctx: HandlerContext) -> HandlerResult:
    dispute = await _locked_dispute(ctx)
    if dispute is None:
        return ctx.noop("dispute_missing")
    now = ctx.clock.now()
    if not _is_open(dispute):
        return ctx.noop("state_moved_on")
    if dispute.responded_at is not None:
        return ctx.noop("already_responded")
    if dispute.response_due_at is None or now < dispute.response_due_at:
        return ctx.noop("deadline_not_reached")
    if dispute.status == "OPEN":
        dispute.status = "AWAITING_RESPONSE"
    await _notify(ctx.session, "dispute.response_due", dispute.id, dispute.against_user_id, now=now)
    _audit(
        ctx.session,
        "dispute.response_overdue",
        dispute.id,
        actor_type="system",
        after={"against_user_id": str(dispute.against_user_id)},
    )
    return ctx.done(response_overdue=True)


async def _sla_reminder(ctx: HandlerContext, *, kind: str, hours: int) -> HandlerResult:
    dispute = await _locked_dispute(ctx)
    if dispute is None:
        return ctx.noop("dispute_missing")
    now = ctx.clock.now()
    if not _is_open(dispute):
        return ctx.noop("state_moved_on")
    if now < dispute.created_at + dt.timedelta(hours=hours):
        return ctx.noop("deadline_not_reached")
    targets = await _sla_alert_targets(ctx.session, dispute)
    await alert_admins(ctx.session, dispute=dispute, kind=kind, now=now, admin_ids=targets)
    _audit(
        ctx.session,
        f"dispute.{kind}",
        dispute.id,
        actor_type="system",
        after={"alert_admins": [str(t) for t in targets]},
    )
    return ctx.done(alerted=len(targets))


async def dispute_sla_24h(ctx: HandlerContext) -> HandlerResult:
    return await _sla_reminder(ctx, kind="sla_24h", hours=24)


async def dispute_sla_48h(ctx: HandlerContext) -> HandlerResult:
    return await _sla_reminder(ctx, kind="sla_48h", hours=48)


async def dispute_sla_72h(ctx: HandlerContext) -> HandlerResult:
    dispute = await _locked_dispute(ctx)
    if dispute is None:
        return ctx.noop("dispute_missing")
    now = ctx.clock.now()
    if not _is_open(dispute):
        return ctx.noop("state_moved_on")
    if now < dispute.created_at + dt.timedelta(hours=72):
        return ctx.noop("deadline_not_reached")
    if dispute.overdue_flagged_at is None:
        dispute.overdue_flagged_at = now
    dispute.status = "ESCALATED"
    super_admins = list(
        (
            await ctx.session.execute(
                select(AdminUser.id).where(
                    AdminUser.role == "super_admin", AdminUser.status == "active"
                )
            )
        )
        .scalars()
        .all()
    )
    targets = list(
        dict.fromkeys(
            [*super_admins, *([dispute.assigned_admin_id] if dispute.assigned_admin_id else [])]
        )
    )
    await alert_admins(
        ctx.session, dispute=dispute, kind="sla_72h_overdue", now=now, admin_ids=targets
    )
    _audit(
        ctx.session,
        "dispute.sla_72h_overdue",
        dispute.id,
        actor_type="system",
        after={"alert_admins": [str(t) for t in targets]},
    )
    return ctx.done(escalated=True)


async def dispute_overdue_digest(ctx: HandlerContext) -> HandlerResult:
    """Daily 17:30 IST digest (OD-11/D): one durable alert identity per
    business date per admin; stops naturally once nothing is overdue."""
    now = ctx.clock.now()
    business_date = now.astimezone(BUSINESS_TZ).date().isoformat()
    overdue = list(
        (
            await ctx.session.execute(
                select(Dispute)
                .where(
                    Dispute.status.in_(OPEN_STATUSES),
                    Dispute.sla_due_at.is_not(None),
                    Dispute.sla_due_at <= now,
                )
                .order_by(Dispute.sla_due_at)
                .limit(200)
            )
        )
        .scalars()
        .all()
    )
    await ctx.fence()
    if not overdue:
        return ctx.noop("no_overdue_disputes")
    for dispute in overdue:
        # Lock each included dispute so a concurrent resolution is honoured.
        locked = await ctx.session.scalar(
            select(Dispute.status).where(Dispute.id == dispute.id).with_for_update()
        )
        if locked not in OPEN_STATUSES:
            continue
        await alert_admins(
            ctx.session,
            dispute=dispute,
            kind="overdue_digest",
            now=now,
            details={"date": business_date, "dedupe": business_date},
        )
        _audit(
            ctx.session,
            "dispute.overdue_digest_included",
            dispute.id,
            actor_type="system",
            after={"business_date": business_date},
        )
    return ctx.done(business_date=business_date, disputes=len(overdue))
