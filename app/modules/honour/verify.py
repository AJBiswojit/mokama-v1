"""Unscheduled ``HONOUR_VERIFY`` integrity handler (Prompt 08).

Recomputes every Honour chain from its persisted events and compares the
result with the authoritative profile score. On mismatch it logs safe
structured diagnostics and records a deduplicated system alert; it never
repairs a score and never modifies historical events (binding: "alert on
mismatch, never auto-fix silently").

Scheduling ownership: this handler is Prompt 08; the general scheduler and its
scheduled execution are Prompt 09 (nightly 03:00 IST per Part E11). The
``HONOUR_APPEAL_OVERDUE`` review alert (``HONOUR_APPEAL_SLA_SECONDS`` =
259200 s) belongs to its documented later prompt. No decay, inactivity or
parallel periodic scoring engine exists.

Verification boundary: a profile with an existing score and no historical
events carries no replayable chain — the persisted baseline is accepted
honestly and nothing is fabricated for it. Chains are read from one consistent
snapshot so normal concurrent writes cannot raise false integrity alerts.
Repeated verification of an unchanged discrepancy is content-deduplicated and
does not create uncontrolled duplicate alerts.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.logging import get_logger
from app.core.uow import TransactionSession, UnitOfWork
from app.db.models.trust_ops import AuditLog
from app.modules.honour import repository as repo
from app.modules.honour.events import clamp, label_for

logger = get_logger(__name__)

VERIFY_ACTION = "honour.verify_mismatch"


@dataclass(frozen=True, slots=True)
class Discrepancy:
    user_id: str
    role: str
    kind: str
    detail: str

    @property
    def content_key(self) -> str:
        raw = f"{self.user_id}|{self.role}|{self.kind}|{self.detail}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


@dataclass
class VerificationReport:
    chains_checked: int = 0
    eventless_profiles: int = 0
    discrepancies: list[Discrepancy] = field(default_factory=list)
    new_alerts: int = 0
    suppressed_alerts: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "chains_checked": self.chains_checked,
            "eventless_profiles": self.eventless_profiles,
            "discrepancy_count": len(self.discrepancies),
            "new_alerts": self.new_alerts,
            "suppressed_alerts": self.suppressed_alerts,
        }


def _check_chain(
    user_id: str, role: str, rows: list[Any], profile_score: int, profile_label: str
) -> list[Discrepancy]:
    findings: list[Discrepancy] = []
    for index, row in enumerate(rows):
        position = index + 1
        if row.sequence_no != position:
            findings.append(
                Discrepancy(user_id, role, "sequence_gap", f"sequence_no={row.sequence_no}")
            )
            break
        expected_after = clamp(row.score_before + row.delta)
        if row.score_after != expected_after:
            findings.append(
                Discrepancy(
                    user_id,
                    role,
                    "clamp_violation",
                    f"seq={position}:clamp({row.score_before}+{row.delta})!={row.score_after}",
                )
            )
        if row.effective_delta != row.score_after - row.score_before:
            findings.append(
                Discrepancy(
                    user_id,
                    role,
                    "effective_delta_mismatch",
                    f"seq={position}:{row.effective_delta}",
                )
            )
        if index > 0 and row.score_before != rows[index - 1].score_after:
            findings.append(Discrepancy(user_id, role, "score_discontinuity", f"seq={position}"))
    if rows and profile_score != rows[-1].score_after:
        findings.append(
            Discrepancy(
                user_id,
                role,
                "profile_mismatch",
                f"profile={profile_score}:chain={rows[-1].score_after}",
            )
        )
    if profile_label != label_for(profile_score):
        findings.append(
            Discrepancy(
                user_id, role, "label_mismatch", f"label={profile_label}:score={profile_score}"
            )
        )
    return findings


async def _read_chains(
    session: TransactionSession, *, limit: int
) -> tuple[int, int, list[Discrepancy]]:
    targets = await repo.verification_targets(session, limit=limit)
    checked = 0
    eventless = 0
    findings: list[Discrepancy] = []
    for user_id, role in targets:
        rows = await repo.chain_rows(session, user_id, role)
        summaries = await repo.profile_summaries(session, user_id)
        summary = summaries.get(role)
        if summary is None:
            findings.append(
                Discrepancy(str(user_id), role, "profile_missing", "no authoritative profile")
            )
            continue
        if not rows:
            # Honest verification boundary: no events, no replayable chain.
            checked += 1
            eventless += 1
            continue
        findings.extend(
            _check_chain(
                str(user_id),
                role,
                rows,
                int(summary["score"]),
                str(summary["label"]),
            )
        )
        checked += 1
    for reversed_id, count in await repo.duplicate_reversals(session):
        findings.append(
            Discrepancy(
                str(reversed_id),
                "n/a",
                "duplicate_reversal",
                f"reverses_event_id={reversed_id}:count={count}",
            )
        )
    return checked, eventless, findings


async def run_verification(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    now: dt.datetime,
    limit: int = 500,
) -> VerificationReport:
    """Run one verification pass. Safe to schedule; idempotent on an unchanged state."""
    report = VerificationReport()

    # Phase 1: one consistent snapshot. Repeatable read keeps concurrent
    # committed writes from mixing generations inside a single check.
    async with UnitOfWork(sessionmaker) as uow:
        await uow.session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        checked, eventless, findings = await _read_chains(uow.session, limit=limit)
    report.chains_checked = checked
    report.eventless_profiles = eventless
    report.discrepancies = findings

    # Phase 2: durable, content-deduplicated alerts. Never repair anything.
    seen: set[str] = set()
    async with UnitOfWork(sessionmaker) as uow:
        for finding in findings:
            if finding.content_key in seen:
                continue
            seen.add(finding.content_key)
            try:
                subject = uuid.UUID(finding.user_id)
            except ValueError:
                logger.debug("verify_alert_subject_not_uuid", extra={"user_id": finding.user_id})
                continue
            already = await uow.session.scalar(
                select(AuditLog.id).where(
                    AuditLog.action == VERIFY_ACTION,
                    AuditLog.entity_type == "honour_verification",
                    AuditLog.reason == f"verify:{finding.content_key}",
                )
            )
            if already is not None:
                report.suppressed_alerts += 1
                continue
            uow.session.raw.add(
                AuditLog(
                    actor_type="system",
                    actor_id=None,
                    action=VERIFY_ACTION,
                    entity_type="honour_verification",
                    entity_id=subject,
                    reason=f"verify:{finding.content_key}",
                    before=None,
                    after={
                        "role": finding.role,
                        "kind": finding.kind,
                        "detail": finding.detail,
                    },
                    created_at=now,
                )
            )
            report.new_alerts += 1
            logger.error(
                "honour_verification_mismatch",
                user_id=finding.user_id,
                role=finding.role,
                kind=finding.kind,
                detail=finding.detail,
            )

    logger.info(
        "honour_verification_complete",
        chains_checked=report.chains_checked,
        discrepancies=len(report.discrepancies),
        new_alerts=report.new_alerts,
    )
    return report
