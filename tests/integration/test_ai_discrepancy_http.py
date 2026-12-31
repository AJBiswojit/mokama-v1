"""Authenticated ASGI tests for the AI discrepancy routes (Prompt 19 section 2).

The two-person flow uses real admin sessions and real recent TOTP. Money uses the same exact example
as the service suite: prior committed ₹1,990, reservation ₹10, verified actual ₹15, budget ₹2,000.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from app.core.uow import UnitOfWork
from app.db.models.identity import AdminSession
from sqlalchemy import update

from tests.integration.test_ai_discrepancy_resolution import (
    BILLING,
    INR,
    _admit_unknown,
    _global,
    _report,
    _seed_global_committed,
)
from tests.integration.test_work_attendance_http import env, http_settings  # noqa: F401

# ruff: noqa: F811  (pytest fixtures imported by name)
pytestmark = pytest.mark.integration

PROPOSE = "/api/v1/admin/ai-accounting/reservations/{}/discrepancy-proposals"
DECIDE = "/api/v1/admin/ai-accounting/discrepancy-proposals/{}/decision"
NOW = dt.datetime(2026, 12, 29, 10, 0, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30)))


async def _setup(env: Any) -> tuple[Any, Any, uuid.UUID]:
    client, e = env["client"], env["env"]
    e.clock.at = NOW  # AI prices are effective from 2026-12-29 IST
    rid = await _admit_unknown(e.sessionmaker, key=f"http-{uuid.uuid4()}")
    await _seed_global_committed(e.sessionmaker, 1990 * INR)
    maker_actor = await e.admin("super_admin")
    await _report(e.sessionmaker, rid, 15 * INR, maker_actor)
    return client, e, rid


def _propose_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "outcome": "VERIFIED_ACTUAL_CHARGE",
        "evidence_kind": BILLING,
        "evidence_ref": "billing-verified-0001",
        "verified_micro_inr": 15 * INR,
        "reason": "independent verification of billing record",
    }
    body.update(overrides)
    return body


async def _propose(
    client: Any, headers: dict[str, str], rid: uuid.UUID, key: str, **kw: Any
) -> Any:
    return await client.post(
        PROPOSE.format(rid),
        headers={**headers, "Idempotency-Key": key},
        json=_propose_body(**kw),
    )


async def test_maker_proposes_and_a_different_checker_executes_over_http(env: Any) -> None:
    client, e, rid = await _setup(env)
    maker = await e.admin("super_admin")
    checker = await e.admin("super_admin")
    maker_h = await e.headers(maker, recent_at=e.clock.now())
    checker_h = await e.headers(checker, recent_at=e.clock.now())

    before = await _global(e.sessionmaker)
    proposed = await _propose(client, maker_h, rid, "discrepancy-propose-01")
    assert proposed.status_code == 200, proposed.text
    assert proposed.headers["cache-control"] == "no-store"
    assert await _global(e.sessionmaker) == before  # a pending proposal moves no money
    approval_id = proposed.json()["approval_id"]

    decided = await client.post(
        DECIDE.format(approval_id),
        headers={**checker_h, "Idempotency-Key": "discrepancy-decide-01"},
        json={"accept": True},
    )
    assert decided.status_code == 200, decided.text
    assert decided.json()["state"] == "executed"

    g = await _global(e.sessionmaker)
    assert g["committed"] == 2000 * INR and g["overrun"] == 5 * INR
    assert g["committed"] + g["overrun"] == 2005 * INR


async def test_same_key_replay_does_not_execute_twice(env: Any) -> None:
    client, e, rid = await _setup(env)
    maker_h = await e.headers(await e.admin("super_admin"), recent_at=e.clock.now())
    checker_h = await e.headers(await e.admin("super_admin"), recent_at=e.clock.now())
    approval_id = (await _propose(client, maker_h, rid, "discrepancy-propose-02")).json()[
        "approval_id"
    ]
    headers = {**checker_h, "Idempotency-Key": "discrepancy-decide-02"}
    first = await client.post(DECIDE.format(approval_id), headers=headers, json={"accept": True})
    second = await client.post(DECIDE.format(approval_id), headers=headers, json={"accept": True})
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    g = await _global(e.sessionmaker)
    assert g["committed"] == 2000 * INR and g["overrun"] == 5 * INR


async def test_the_maker_cannot_check_and_a_moderator_cannot_propose(env: Any) -> None:
    client, e, rid = await _setup(env)
    maker_h = await e.headers(await e.admin("super_admin"), recent_at=e.clock.now())
    approval_id = (await _propose(client, maker_h, rid, "discrepancy-propose-03")).json()[
        "approval_id"
    ]
    own = await client.post(
        DECIDE.format(approval_id),
        headers={**maker_h, "Idempotency-Key": "discrepancy-decide-03"},
        json={"accept": True},
    )
    assert own.status_code == 403, own.text

    moderator_h = await e.headers(await e.admin("moderator"), recent_at=e.clock.now())
    refused = await _propose(client, moderator_h, rid, "discrepancy-propose-04")
    assert refused.status_code == 403, refused.text
    assert (await _global(e.sessionmaker))["overrun"] == 0


async def test_missing_or_stale_totp_and_anonymous_callers_are_refused(env: Any) -> None:
    client, e, rid = await _setup(env)
    anonymous = await client.post(
        PROPOSE.format(rid),
        headers={"Idempotency-Key": "discrepancy-anon-01"},
        json=_propose_body(),
    )
    assert anonymous.status_code == 401
    stale_h = await e.headers(await e.admin("super_admin"), recent_at=None)
    no_recent = await _propose(client, stale_h, rid, "discrepancy-stale-01")
    assert no_recent.status_code == 403, no_recent.text


async def test_opaque_reference_and_mismatched_amount_are_refused(env: Any) -> None:
    client, e, rid = await _setup(env)
    maker_h = await e.headers(await e.admin("super_admin"), recent_at=e.clock.now())
    url = await _propose(
        client, maker_h, rid, "discrepancy-url-01", evidence_ref="https://billing.example/i?s=1"
    )
    assert url.status_code == 422, url.text
    wrong = await _propose(
        client, maker_h, rid, "discrepancy-amount-01", verified_micro_inr=14 * INR
    )
    assert wrong.status_code == 422, wrong.text
    assert (await _global(e.sessionmaker))["overrun"] == 0


async def test_revoked_between_authorization_and_transaction_writes_nothing(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core import idempotency as idem_module

    client, e, rid = await _setup(env)
    maker_h = await e.headers(await e.admin("super_admin"), recent_at=e.clock.now())
    approval_id = (await _propose(client, maker_h, rid, "discrepancy-propose-05")).json()[
        "approval_id"
    ]
    checker = await e.admin("super_admin")
    checker_h = await e.headers(checker, recent_at=e.clock.now())
    token_session = e.service.parse(checker_h["Authorization"].split(" ", 1)[1]).session
    before = await _global(e.sessionmaker)

    original_execute = idem_module.IdempotencyContext.execute

    async def revoking_execute(self: Any, **kwargs: Any) -> Any:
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
        DECIDE.format(approval_id),
        headers={**checker_h, "Idempotency-Key": "discrepancy-revoked-01"},
        json={"accept": True},
    )
    assert response.status_code == 401, response.text
    assert await _global(e.sessionmaker) == before
    async with UnitOfWork(e.sessionmaker) as uow:
        from app.db.models.ai import AIReservation

        row = await uow.session.raw.get_one(AIReservation, rid)
        assert row.state == "unknown"
