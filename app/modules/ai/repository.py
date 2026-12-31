"""SQL for AI accounting. Every statement is parameterised; money is integer micro-INR."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import func, select, text, update

from app.core.uow import TransactionSession
from app.db.models.ai import (
    AIAttempt,
    AIBudgetCounter,
    AIPriceClosure,
    AIPriceVersion,
    AIReservation,
)
from app.modules.ai.pricing import BillingUnit, Feature, PriceVersion


def to_price(row: AIPriceVersion, effective_until: dt.datetime | None = None) -> PriceVersion:
    return PriceVersion(
        version_id=str(row.id),
        provider=row.provider,
        model=row.model,
        feature=Feature(row.feature),
        billing_unit=BillingUnit(row.billing_unit),
        currency=row.currency,
        effective_from=row.effective_from,
        expires_at=row.expires_at,
        verified_on=row.verified_on,
        source_url=row.source_url,
        input_rate_micro_inr=row.input_rate_micro_inr,
        cached_input_rate_micro_inr=row.cached_input_rate_micro_inr,
        output_rate_micro_inr=row.output_rate_micro_inr,
        rate_micro_inr=row.rate_micro_inr,
        effective_until=effective_until,
    )


async def insert_price_version(session: TransactionSession, version: PriceVersion) -> uuid.UUID:
    row = AIPriceVersion(
        provider=version.provider,
        model=version.model,
        feature=version.feature.value,
        billing_unit=version.billing_unit.value,
        currency=version.currency,
        effective_from=version.effective_from,
        expires_at=version.expires_at,
        verified_on=version.verified_on,
        source_url=version.source_url,
        input_rate_micro_inr=version.input_rate_micro_inr,
        cached_input_rate_micro_inr=version.cached_input_rate_micro_inr,
        output_rate_micro_inr=version.output_rate_micro_inr,
        rate_micro_inr=version.rate_micro_inr,
    )
    session.raw.add(row)
    await session.flush()
    return row.id


async def price_versions_for(
    session: TransactionSession, *, provider: str, model: str, feature: str
) -> list[PriceVersion]:
    result = await session.execute(
        select(AIPriceVersion, AIPriceClosure.effective_until)
        .outerjoin(AIPriceClosure, AIPriceClosure.price_version_id == AIPriceVersion.id)
        .where(
            AIPriceVersion.provider == provider,
            AIPriceVersion.model == model,
            AIPriceVersion.feature == feature,
        )
    )
    return [to_price(row, until) for row, until in result.all()]


async def price_row(session: TransactionSession, price_id: uuid.UUID) -> PriceVersion:
    row: AIPriceVersion = await session.raw.get_one(AIPriceVersion, price_id)
    until = await session.scalar(
        select(AIPriceClosure.effective_until).where(AIPriceClosure.price_version_id == price_id)
    )
    return to_price(row, until)


async def insert_price_closure(
    session: TransactionSession,
    *,
    price_version_id: uuid.UUID,
    effective_until: dt.datetime,
    reason: str,
) -> None:
    session.raw.add(
        AIPriceClosure(
            price_version_id=price_version_id,
            effective_until=effective_until,
            reason=reason,
        )
    )
    await session.flush()


async def ensure_counters(
    session: TransactionSession, period: str, scopes_limits: dict[str, int]
) -> None:
    for scope, limit in scopes_limits.items():
        await session.execute(
            text(
                "INSERT INTO ai_budget_counters (period_key, scope, limit_micro_inr) "
                "VALUES (:p, :s, :l) ON CONFLICT (period_key, scope) DO NOTHING"
            ),
            {"p": period, "s": scope, "l": limit},
        )


async def lock_counters(
    session: TransactionSession, period: str, scopes: list[str]
) -> dict[str, AIBudgetCounter]:
    """Lock the counters in a fixed order (scope name) to avoid deadlocks between admissions."""
    rows = (
        (
            await session.execute(
                select(AIBudgetCounter)
                .where(AIBudgetCounter.period_key == period, AIBudgetCounter.scope.in_(scopes))
                .order_by(AIBudgetCounter.scope)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    return {row.scope: row for row in rows}


async def adjust_counters(
    session: TransactionSession,
    period: str,
    scopes: list[str],
    *,
    now: dt.datetime,
    reserved: int = 0,
    committed: int = 0,
    unknown: int = 0,
) -> None:
    """Apply a delta to the counters. The database CHECK constraints refuse any overspend."""
    for scope in sorted(scopes):
        await session.execute(
            update(AIBudgetCounter)
            .where(AIBudgetCounter.period_key == period, AIBudgetCounter.scope == scope)
            .values(
                reserved_micro_inr=AIBudgetCounter.reserved_micro_inr + reserved,
                committed_micro_inr=AIBudgetCounter.committed_micro_inr + committed,
                unknown_micro_inr=AIBudgetCounter.unknown_micro_inr + unknown,
                updated_at=now,
            )
        )


async def reservation_by_key(session: TransactionSession, key: str) -> AIReservation | None:
    row: AIReservation | None = (
        await session.execute(select(AIReservation).where(AIReservation.reservation_key == key))
    ).scalar_one_or_none()
    return row


async def reservation_for_update(
    session: TransactionSession, reservation_id: uuid.UUID
) -> AIReservation:
    row: AIReservation = (
        await session.execute(
            select(AIReservation).where(AIReservation.id == reservation_id).with_for_update()
        )
    ).scalar_one()
    return row


async def attempts_for(session: TransactionSession, reservation_id: uuid.UUID) -> list[AIAttempt]:
    return list(
        (
            await session.execute(
                select(AIAttempt)
                .where(AIAttempt.reservation_id == reservation_id)
                .order_by(AIAttempt.attempt_no)
            )
        )
        .scalars()
        .all()
    )


async def counters_snapshot(
    session: TransactionSession, period: str, scope: str
) -> dict[str, Any] | None:
    row = (
        await session.execute(
            select(AIBudgetCounter).where(
                AIBudgetCounter.period_key == period, AIBudgetCounter.scope == scope
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    return {
        "limit": int(row.limit_micro_inr),
        "committed": int(row.committed_micro_inr),
        "reserved": int(row.reserved_micro_inr),
        "unknown": int(row.unknown_micro_inr),
        "overrun": int(row.overrun_micro_inr),
    }


async def open_discrepancy_count(session: TransactionSession) -> int:
    """Discrepancies whose reservation is still UNKNOWN (authoritative charge above reservation)."""
    from app.db.models.trust_ops import AuditLog

    count = await session.execute(
        select(func.count())
        .select_from(AuditLog)
        .join(AIReservation, AIReservation.id == AuditLog.entity_id)
        .where(
            AuditLog.action == "ai.reconcile_discrepancy",
            AIReservation.state == "unknown",
        )
    )
    return int(count.scalar_one())
