"""Daily provider comparison; discrepancies are durable evidence, never repairs."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.errors import ServiceUnavailable
from app.core.uow import UnitOfWork
from app.db.models.payments import (
    LedgerGroup,
    PaymentCapture,
    PaymentOperation,
    ReconciliationItem,
    ReconciliationRun,
)
from app.db.models.trust_ops import AuditLog
from app.modules.payments.funding import admin_alert
from app.modules.payments.providers.factory import provider_for
from app.modules.scheduler.contracts import HandlerResult, SelfManagedContext, StaleClaimError

IST = ZoneInfo("Asia/Kolkata")


async def reconcile(ctx: SelfManagedContext) -> HandlerResult:
    if not await ctx.renew():
        raise StaleClaimError("RECONCILE claim is no longer current")
    if ctx.settings is None:
        raise ServiceUnavailable(details={"reason": "payment_provider_config_missing"})
    now = ctx.clock.now()
    day = (
        (now.astimezone(IST).date() - dt.timedelta(days=1))
        if ctx.claim.action_type == "RECONCILE"
        else ctx.claim.original_run_at.astimezone(IST).date()
    )
    async with UnitOfWork(ctx.sessions) as uow:
        existing = await uow.session.scalar(
            select(ReconciliationRun).where(
                ReconciliationRun.run_date == day, ReconciliationRun.provider == "mock"
            )
        )
        if existing is not None and existing.status == "completed":
            return HandlerResult(
                result={
                    "run_id": str(existing.id),
                    "matched": existing.matched,
                    "mismatched": existing.mismatched,
                    "replayed": True,
                }
            )
    provider = provider_for(ctx.settings, ctx.clock)
    transactions = await provider.list_transactions(day)
    async with UnitOfWork(ctx.sessions) as uow:
        statement = (
            insert(ReconciliationRun)
            .values(run_date=day, provider="mock", status="running")
            .on_conflict_do_nothing(
                index_elements=[ReconciliationRun.run_date, ReconciliationRun.provider]
            )
        )
        await uow.session.execute(statement)
        run = await uow.session.scalar(
            select(ReconciliationRun)
            .where(ReconciliationRun.run_date == day, ReconciliationRun.provider == "mock")
            .with_for_update()
        )
        if run is None:
            raise ServiceUnavailable(details={"reason": "reconciliation_run_missing"})
        if run.status == "completed":
            return HandlerResult(
                result={
                    "run_id": str(run.id),
                    "matched": run.matched,
                    "mismatched": run.mismatched,
                    "replayed": True,
                }
            )
        start = dt.datetime.combine(day, dt.time(), tzinfo=IST).astimezone(dt.UTC)
        end = start + dt.timedelta(days=1)
        captures = (
            (
                await uow.session.execute(
                    select(PaymentCapture).where(
                        PaymentCapture.provider == "mock",
                        PaymentCapture.captured_at >= start,
                        PaymentCapture.captured_at < end,
                    )
                )
            )
            .scalars()
            .all()
        )
        operations = (
            (
                await uow.session.execute(
                    select(PaymentOperation).where(
                        PaymentOperation.provider == "mock",
                        PaymentOperation.status == "CONFIRMED",
                        PaymentOperation.confirmed_at >= start,
                        PaymentOperation.confirmed_at < end,
                    )
                )
            )
            .scalars()
            .all()
        )
        groups = (
            (
                await uow.session.execute(
                    select(LedgerGroup).where(
                        LedgerGroup.status == "posted",
                        LedgerGroup.phase.in_(("P1", "P3", "P4")),
                        LedgerGroup.capture_id.in_([row.id for row in captures])
                        | LedgerGroup.operation_id.in_([row.id for row in operations]),
                    )
                )
            )
            .scalars()
            .all()
        )
        capture_groups = {row.capture_id for row in groups if row.phase == "P1"}
        operation_groups = {row.operation_id for row in groups if row.phase in {"P3", "P4"}}
        expected: dict[str, dict[str, Any]] = {}
        for capture in captures:
            expected[capture.provider_payment_id] = {
                "amount_paise": capture.actual_paise,
                "kind": "capture",
                "status": "captured",
                "tranche_id": capture.tranche_id,
                "ledger": capture.id in capture_groups,
            }
        for operation in operations:
            if operation.provider_reference:
                expected[operation.provider_reference] = {
                    "amount_paise": operation.confirmed_amount_paise,
                    "kind": operation.kind.lower(),
                    "status": "confirmed",
                    "tranche_id": operation.tranche_id,
                    "ledger": operation.id in operation_groups,
                }
        observed = {
            str(row["provider_reference"]): row
            for row in transactions
            if row.get("provider_reference")
        }
        mismatches: list[tuple[str, str, uuid.UUID | None, dict[str, Any]]] = []
        matched = 0
        for reference, local in expected.items():
            remote = observed.get(reference)
            if not local["ledger"]:
                mismatches.append(
                    (
                        reference,
                        "missing_in_ledger",
                        local["tranche_id"],
                        {"provider_reference": reference, "kind": local["kind"]},
                    )
                )
            if remote is None:
                mismatches.append(
                    (
                        reference,
                        "missing_at_provider",
                        local["tranche_id"],
                        {"provider_reference": reference, "kind": local["kind"]},
                    )
                )
            elif not local["ledger"]:
                continue
            elif (
                type(remote.get("amount_paise")) is not int
                or remote["amount_paise"] != local["amount_paise"]
            ):
                mismatches.append(
                    (
                        reference,
                        "amount_mismatch",
                        local["tranche_id"],
                        {
                            "provider_reference": reference,
                            "local": local["amount_paise"],
                            "provider": remote.get("amount_paise"),
                        },
                    )
                )
            elif remote.get("kind") != local["kind"] or (
                remote.get("status")
                not in (
                    {"captured", "confirmed"}
                    if local["kind"] == "capture"
                    else {"confirmed", "settled", "processed"}
                )
            ):
                mismatches.append(
                    (
                        reference,
                        "status_mismatch",
                        local["tranche_id"],
                        {
                            "provider_reference": reference,
                            "local": local["status"],
                            "provider": remote.get("status"),
                        },
                    )
                )
            else:
                matched += 1
        for reference, remote in observed.items():
            if reference not in expected:
                mismatches.append(
                    (
                        reference,
                        "missing_in_ledger",
                        None,
                        {"provider_reference": reference, "kind": remote.get("kind")},
                    )
                )
        for reference, kind, tranche_id, details in mismatches:
            existing_item = await uow.session.scalar(
                select(ReconciliationItem).where(
                    ReconciliationItem.run_id == run.id,
                    ReconciliationItem.item_type == kind,
                    ReconciliationItem.details["provider_reference"].astext == reference,
                )
            )
            if existing_item is None:
                item_id = uuid.uuid4()
                uow.session.raw.add(
                    ReconciliationItem(
                        id=item_id,
                        run_id=run.id,
                        tranche_id=tranche_id,
                        item_type=kind,
                        details=details,
                    )
                )
                await admin_alert(
                    uow.session,
                    event="reconciliation_mismatch",
                    entity_id=item_id,
                    now=now,
                    details={
                        "run_id": str(run.id),
                        "item_type": kind,
                        "provider_reference": reference,
                    },
                )
                uow.session.raw.add(
                    AuditLog(
                        actor_type="system",
                        action="reconciliation_mismatch",
                        entity_type="reconciliation_run",
                        entity_id=run.id,
                        after={
                            "item_type": kind,
                            "provider_reference": reference,
                            "admin_alert": True,
                        },
                    )
                )
        run.matched = matched
        run.mismatched = len(mismatches)
        run.status = "completed"
        run.completed_at = now
        run.report = {
            "run_date": day.isoformat(),
            "provider": "mock",
            "matched": matched,
            "mismatched": len(mismatches),
        }
        result = {"run_id": str(run.id), "matched": matched, "mismatched": len(mismatches)}
    ctx.mark_done("reconciliation", **result)
    return HandlerResult(result=result)
