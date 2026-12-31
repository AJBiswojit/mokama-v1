"""Prompt 19 §5D: the UNKNOWN reservation reconciliation route over the authenticated ASGI app.

Real access tokens, real AdminSession rows, recent TOTP at the boundary, in-transaction
reauthorization, durable idempotency and mandatory audit. No provider is called. Refused
requests leave the reservation, counters and audit log exactly as they were.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.uow import UnitOfWork
from app.db.models.identity import AdminSession
from app.db.models.trust_ops import AuditLog
from app.modules.ai import budget
from sqlalchemy import func, select, update

from tests.integration.test_ai_budget import (
    FP,
    NOW,
    PER_ATTEMPT,
    _counter,
    _reserve,
    _seed_prices,
)

# The ``env`` fixture is imported on purpose (pytest discovers fixtures by name); F811 is expected.
# ruff: noqa: F811
from tests.integration.test_work_attendance_http import env, http_settings  # noqa: F401

pytestmark = pytest.mark.integration

ROUTE = "/api/v1/admin/ai-accounting/reservations/{}/reconcile"
AUDIT_ACTION = "ai.reconcile_unknown"


async def _unknown_reservation(sessionmaker: Any) -> uuid.UUID:
    await _seed_prices(sessionmaker)
    res = await _reserve(sessionmaker, key=f"unknown-{uuid.uuid4()}")
    async with UnitOfWork(sessionmaker) as uow:
        attempt = await budget.begin_attempt(
            uow.session, reservation_id=res["id"], fingerprint=FP, now=NOW
        )
    async with UnitOfWork(sessionmaker) as uow:
        await budget.record_unknown(uow.session, attempt_id=attempt["attempt_id"], now=NOW)
    rid: uuid.UUID = res["id"]
    return rid


async def _state(sessionmaker: Any, reservation_id: uuid.UUID) -> dict[str, Any]:
    from app.db.models.ai import AIReservation

    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.raw.get_one(AIReservation, reservation_id)
        return {"state": row.state, "actual": row.actual_micro_inr}


async def _audit_count(sessionmaker: Any) -> int:
    async with UnitOfWork(sessionmaker) as uow:
        count = await uow.session.raw.scalar(
            select(func.count()).select_from(AuditLog).where(AuditLog.action == AUDIT_ACTION)
        )
    return int(count or 0)


def _body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "decision": "committed",
        "evidence_kind": "PROVIDER_BILLING_RECORD",
        "evidence_ref": "billing-ref-0001",
        "actual_micro_inr": 9_000,
        "reason": "Provider billing record matches the attempt",
    }
    body.update(overrides)
    return body


async def _setup(env: Any) -> tuple[Any, Any, uuid.UUID]:
    client, e = env["client"], env["env"]
    e.clock.at = NOW  # AI prices are effective from 2026-12-29 IST, not the attendance timeline.
    reservation_id = await _unknown_reservation(e.sessionmaker)
    return client, e, reservation_id


async def test_super_admin_alone_cannot_commit_unknown_exposure(env: Any) -> None:
    """Superseded: a single super_admin can no longer commit uncertain exposure on opaque evidence.

    The approved path is the two-person discrepancy route. Refusal is before any write.
    """
    client, e, reservation_id = await _setup(env)
    admin = await e.admin("super_admin")
    headers = await e.headers(admin, recent_at=e.clock.now())
    response = await client.post(
        ROUTE.format(reservation_id),
        headers={**headers, "Idempotency-Key": "reconcile-commit-0001"},
        json=_body(),
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["details"]["reason"] == "two_person_approval_required"
    assert response.headers["cache-control"] == "no-store"
    assert await _state(e.sessionmaker, reservation_id) == {"state": "unknown", "actual": None}
    counter = await _counter(e.sessionmaker, "global")
    assert counter["committed"] == 0
    assert counter["unknown"] == PER_ATTEMPT
    assert await _audit_count(e.sessionmaker) == 0


async def test_refused_replay_stays_refused_and_writes_nothing(env: Any) -> None:
    """Superseded replay test: a refused decision replays as the same refusal, never as a commit."""
    client, e, reservation_id = await _setup(env)
    admin = await e.admin("super_admin")
    headers = {
        **await e.headers(admin, recent_at=e.clock.now()),
        "Idempotency-Key": "reconcile-replay-0001",
    }
    first = await client.post(ROUTE.format(reservation_id), headers=headers, json=_body())
    second = await client.post(ROUTE.format(reservation_id), headers=headers, json=_body())
    assert first.status_code == second.status_code == 409
    assert await _audit_count(e.sessionmaker) == 0
    assert (await _counter(e.sessionmaker, "global"))["committed"] == 0


async def test_same_key_with_different_decision_is_refused(env: Any) -> None:
    """A reused key with a different body is refused; both calls refuse and nothing is written."""
    client, e, reservation_id = await _setup(env)
    admin = await e.admin("super_admin")
    headers = {
        **await e.headers(admin, recent_at=e.clock.now()),
        "Idempotency-Key": "reconcile-conflict-0001",
    }
    first = await client.post(ROUTE.format(reservation_id), headers=headers, json=_body())
    assert first.status_code == 409, first.text
    other = await client.post(
        ROUTE.format(reservation_id),
        headers=headers,
        json=_body(decision="released", evidence_kind="PROVEN_NOT_BILLED", actual_micro_inr=None),
    )
    assert other.status_code == 409, other.text
    assert await _state(e.sessionmaker, reservation_id) == {"state": "unknown", "actual": None}
    assert await _audit_count(e.sessionmaker) == 0


async def test_released_requires_proven_not_billed_and_no_amount(env: Any) -> None:
    client, e, reservation_id = await _setup(env)
    admin = await e.admin("super_admin")
    headers = await e.headers(admin, recent_at=e.clock.now())
    mismatched = await client.post(
        ROUTE.format(reservation_id),
        headers={**headers, "Idempotency-Key": "reconcile-mismatch-0001"},
        json=_body(decision="released", actual_micro_inr=None),
    )
    assert mismatched.status_code == 422, mismatched.text
    with_amount = await client.post(
        ROUTE.format(reservation_id),
        headers={**headers, "Idempotency-Key": "reconcile-amount-0001"},
        json=_body(decision="released", evidence_kind="PROVEN_NOT_BILLED", actual_micro_inr=5),
    )
    assert with_amount.status_code == 422, with_amount.text
    assert await _state(e.sessionmaker, reservation_id) == {"state": "unknown", "actual": None}
    counter = await _counter(e.sessionmaker, "global")
    assert counter["unknown"] == PER_ATTEMPT
    assert counter["reserved"] == PER_ATTEMPT
    assert await _audit_count(e.sessionmaker) == 0


async def test_committed_without_billing_amount_is_refused(env: Any) -> None:
    client, e, reservation_id = await _setup(env)
    admin = await e.admin("super_admin")
    headers = await e.headers(admin, recent_at=e.clock.now())
    response = await client.post(
        ROUTE.format(reservation_id),
        headers={**headers, "Idempotency-Key": "reconcile-noamount-0001"},
        json=_body(actual_micro_inr=None),
    )
    assert response.status_code == 422, response.text
    assert await _state(e.sessionmaker, reservation_id) == {"state": "unknown", "actual": None}


async def test_single_admin_cannot_release_capacity_on_opaque_evidence(env: Any) -> None:
    """Superseded: one administrator cannot release capacity. Non-billing uses the approval path."""
    client, e, reservation_id = await _setup(env)
    admin = await e.admin("super_admin")
    headers = {
        **await e.headers(admin, recent_at=e.clock.now()),
        "Idempotency-Key": "reconcile-release-0001",
    }
    response = await client.post(
        ROUTE.format(reservation_id),
        headers=headers,
        json=_body(decision="released", evidence_kind="PROVEN_NOT_BILLED", actual_micro_inr=None),
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["details"]["reason"] == "two_person_approval_required"
    assert await _state(e.sessionmaker, reservation_id) == {"state": "unknown", "actual": None}
    counter = await _counter(e.sessionmaker, "global")
    assert counter["unknown"] == PER_ATTEMPT
    assert counter["reserved"] == PER_ATTEMPT
    assert counter["committed"] == 0
    assert await _audit_count(e.sessionmaker) == 0


@pytest.mark.parametrize("role", ["moderator", "support"])
async def test_non_super_admin_is_refused_and_nothing_changes(env: Any, role: str) -> None:
    client, e, reservation_id = await _setup(env)
    actor = await e.admin(role)
    headers = await e.headers(actor, recent_at=e.clock.now())
    response = await client.post(
        ROUTE.format(reservation_id),
        headers={**headers, "Idempotency-Key": f"reconcile-{role}-0001"},
        json=_body(),
    )
    assert response.status_code == 403
    assert await _state(e.sessionmaker, reservation_id) == {"state": "unknown", "actual": None}
    assert await _audit_count(e.sessionmaker) == 0


async def test_missing_or_stale_totp_is_refused(env: Any) -> None:
    client, e, reservation_id = await _setup(env)
    admin = await e.admin("super_admin")
    stale = e.clock.now() - dt.timedelta(days=1)
    for label, recent in (("none", None), ("stale", stale)):
        headers = await e.headers(admin, recent_at=recent)
        response = await client.post(
            ROUTE.format(reservation_id),
            headers={**headers, "Idempotency-Key": f"reconcile-totp-{label}"},
            json=_body(),
        )
        assert response.status_code == 403, (label, response.text)
    assert await _state(e.sessionmaker, reservation_id) == {"state": "unknown", "actual": None}
    assert await _audit_count(e.sessionmaker) == 0


async def test_revoked_between_authorization_and_transaction_writes_nothing(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The authorization race at its real window, as in the attendance HTTP suite."""
    from app.core import idempotency as idem_module

    client, e, reservation_id = await _setup(env)
    admin = await e.admin("super_admin")
    headers = await e.headers(admin, recent_at=e.clock.now())
    token_session = e.service.parse(headers["Authorization"].split(" ", 1)[1]).session

    original_execute = idem_module.IdempotencyContext.execute

    async def revoking_execute(self: Any, **kwargs: Any) -> Any:
        # After the dependency's transaction committed, before the mutation transaction.
        async with e.sessionmaker() as other:
            await other.execute(
                update(AdminSession)
                .where(AdminSession.id == token_session)
                .values(revoked_at=e.clock.now())
            )
            await other.commit()
        return await original_execute(self, **kwargs)

    monkeypatch.setattr(idem_module.IdempotencyContext, "execute", revoking_execute)
    response = await client.post(
        ROUTE.format(reservation_id),
        headers={**headers, "Idempotency-Key": "reconcile-revoked-0001"},
        json=_body(),
    )
    assert response.status_code == 401, response.text
    assert await _state(e.sessionmaker, reservation_id) == {"state": "unknown", "actual": None}
    counter = await _counter(e.sessionmaker, "global")
    assert counter["committed"] == 0
    assert counter["unknown"] == PER_ATTEMPT
    assert await _audit_count(e.sessionmaker) == 0


async def test_refusal_with_ai_disabled_still_writes_nothing(env: Any) -> None:
    """Superseded: the kill switch never gates accounting. With AI disabled the single-admin path
    is still refused, and the approved path (test_ai_discrepancy_http) remains available."""
    client, e, reservation_id = await _setup(env)
    assert e.settings.ai_enabled is False
    admin = await e.admin("super_admin")
    headers = await e.headers(admin, recent_at=e.clock.now())
    response = await client.post(
        ROUTE.format(reservation_id),
        headers={**headers, "Idempotency-Key": "reconcile-disabled-0001"},
        json=_body(),
    )
    assert response.status_code == 409, response.text
    assert await _state(e.sessionmaker, reservation_id) == {"state": "unknown", "actual": None}
