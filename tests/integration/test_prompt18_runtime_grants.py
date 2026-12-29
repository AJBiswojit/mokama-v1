"""Prompt 18 corrective gate §17 + final closure §5: runtime-role evidence.

Migration ``0010_admin_ops`` altered ``auth_sessions`` (restricted marker),
``risk_flags`` (explicit ``escalated`` status) and ``reconciliation_items``
(operational dispositions). As amended by the final closure, 0010 also
narrows the runtime role on the two evidence tables to column-scoped
grants: append original evidence, record operational outcomes, never
rewrite evidence or delete rows. ``auth_sessions`` keeps table-level
grants (inherent runtime state). The owner-role suites cannot prove any
of this: a missing or excessive grant would only surface in production,
where the app connects as ``mokama_app``.

Everything here therefore runs over a real authenticated ``mokama_app``
connection (never ``SET ROLE``), mirroring ``test_jobs_grants``. Fixture rows
are created by the owner; every write under test is performed by the runtime
role:

1. the suspension cascade (``operations.suspend_user``: users UPDATE +
   auth_sessions revocation UPDATE + outbox/audit INSERT) executes and its
   effects are visible to the runtime role afterwards;
2. a restricted session can be minted (INSERT with ``restricted=true``) and
   read back by the runtime role;
3. a risk flag can be escalated (UPDATE status='escalated') by the runtime
   role, satisfying the 0010 CHECK;
4. a reconciliation disposition can be written (UPDATE disposition columns)
   by the runtime role;
5. evidence rewrites (risk score/details/user, reconciliation
   details/type) and deletes on both evidence tables are refused by
   PostgreSQL permission checks, and the rows survive untouched.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
import sqlalchemy as sa
from app.core.db import create_sessionmaker
from app.core.uow import UnitOfWork
from app.db.models.identity import AdminUser, AuthSession, User
from app.db.models.payments import ReconciliationItem, ReconciliationRun
from app.db.models.trust_ops import RiskFlag
from app.modules.admin_console import operations
from sqlalchemy import select, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.integration.test_honour_merge_gate import _runtime_engine

pytestmark = pytest.mark.integration

NOW = dt.datetime(2026, 12, 28, 9, 0, tzinfo=dt.UTC)


async def _owner_fixtures(sessionmaker: Any) -> dict[str, Any]:
    """Owner-created user/admin/risk/reconciliation/session rows."""
    user_id = uuid.uuid4()
    admin_id = uuid.uuid4()
    session_id = uuid.uuid4()
    flag_id = uuid.uuid4()
    run_id = uuid.uuid4()
    item_id = uuid.uuid4()
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(
            User(
                id=user_id,
                phone_e164=f"+919{(int.from_bytes(user_id.bytes[:4], 'big') % 10**9):09d}",
                phone_verified_at=NOW,
                language="en",
                status="active",
            )
        )
        await uow.session.flush()
        uow.session.raw.add(
            AdminUser(
                id=admin_id,
                email=f"{admin_id}@example.test",
                full_name="§17 Runtime Admin",
                role="super_admin",
                password_hash="not-used-by-this-suite",
                totp_enabled=True,
                totp_secret_encrypted="not-used-by-this-suite",
                review_identity_attested=True,
                status="active",
            )
        )
        uow.session.raw.add(
            AuthSession(
                id=session_id,
                user_id=user_id,
                family_id=uuid.uuid4(),
                token_hash=f"runtime-grants-session:{session_id}",
                auth_method="otp",
                issued_at=NOW,
                expires_at=NOW + dt.timedelta(days=1),
            )
        )
        uow.session.raw.add(
            RiskFlag(
                id=flag_id,
                user_id=user_id,
                flag_type="rapid_cancellations",
                score=40,
                status="open",
            )
        )
        uow.session.raw.add(
            ReconciliationRun(
                id=run_id,
                run_date=dt.date(2026, 12, 27),
                provider="mock",
                status="completed",
            )
        )
        await uow.session.flush()
        uow.session.raw.add(
            ReconciliationItem(
                id=item_id,
                run_id=run_id,
                item_type="amount_mismatch",
                details={"expected_paise": 1000, "actual_paise": 900},
            )
        )
    return {
        "user_id": user_id,
        "admin_id": admin_id,
        "session_id": session_id,
        "flag_id": flag_id,
        "item_id": item_id,
        "run_id": run_id,
    }


async def test_mokama_app_executes_prompt18_corrected_paths(
    sessionmaker: Any, truncate_tables: None, test_database_url: str
) -> None:
    """Suspension cascade, restricted mint, escalation, disposition — as mokama_app."""
    fx = await _owner_fixtures(sessionmaker)

    owner_engine, runtime_engine, password = await _runtime_engine(test_database_url)
    try:
        runtime_url = sa.engine.make_url(test_database_url).set(
            username="mokama_app", password=password
        )
        await runtime_engine.dispose()
        runtime_engine = create_async_engine(runtime_url, poolclass=sa.pool.NullPool)
        runtime_sessions = create_sessionmaker(runtime_engine)

        async with runtime_sessions() as session:
            assert await session.scalar(text("SELECT current_user")) == "mokama_app"

        # 1. Suspension cascade as the runtime role: users UPDATE +
        #    auth_sessions revocation UPDATE + outbox/audit INSERTs.
        async with UnitOfWork(runtime_sessions) as uow:
            result = await operations.suspend_user(
                uow.session,
                actor=fx["admin_id"],
                user_id=fx["user_id"],
                reason="runtime grants evidence",
                now=NOW,
            )
        assert result["status"] == "suspended"

        async with UnitOfWork(runtime_sessions) as uow:
            user = await uow.session.raw.get_one(User, fx["user_id"])
            assert user.status == "suspended"
            assert user.status_reason == "runtime grants evidence"
            revoked = await uow.session.scalar(
                select(AuthSession.revoked_at).where(AuthSession.id == fx["session_id"])
            )
            assert revoked is not None
        async with runtime_sessions() as session:
            outbox_type = await session.scalar(
                text("SELECT event_type FROM outbox_events WHERE aggregate_id = :u"),
                {"u": str(fx["user_id"])},
            )
            assert outbox_type == "account.suspended"

        # 2. Restricted session mint (INSERT restricted=true) as mokama_app.
        restricted_session_id = uuid.uuid4()
        async with UnitOfWork(runtime_sessions) as uow:
            uow.session.raw.add(
                AuthSession(
                    id=restricted_session_id,
                    user_id=fx["user_id"],
                    family_id=uuid.uuid4(),
                    token_hash=f"runtime-grants-restricted:{restricted_session_id}",
                    auth_method="otp",
                    issued_at=NOW,
                    expires_at=NOW + dt.timedelta(hours=2),
                    restricted=True,
                )
            )
        async with UnitOfWork(runtime_sessions) as uow:
            restricted = await uow.session.scalar(
                select(AuthSession.restricted).where(AuthSession.id == restricted_session_id)
            )
            assert restricted is True

        # 3. Risk escalation (UPDATE status='escalated', 0010 CHECK) as mokama_app.
        async with UnitOfWork(runtime_sessions) as uow:
            flag = await uow.session.raw.get_one(RiskFlag, fx["flag_id"])
            flag.status = "escalated"
            flag.reviewed_by = fx["admin_id"]
            flag.reviewed_at = NOW
        async with UnitOfWork(runtime_sessions) as uow:
            status = await uow.session.scalar(
                select(RiskFlag.status).where(RiskFlag.id == fx["flag_id"])
            )
            assert status == "escalated"

        # 4. Reconciliation disposition (UPDATE disposition columns) as mokama_app.
        async with UnitOfWork(runtime_sessions) as uow:
            item = await uow.session.raw.get_one(ReconciliationItem, fx["item_id"])
            item.disposition = "acknowledged"
            item.disposition_by = fx["admin_id"]
            item.disposition_at = NOW
        async with UnitOfWork(runtime_sessions) as uow:
            row = (
                await uow.session.execute(
                    select(
                        ReconciliationItem.disposition,
                        ReconciliationItem.disposition_by,
                        ReconciliationItem.disposition_at,
                    ).where(ReconciliationItem.id == fx["item_id"])
                )
            ).one()
            assert row[0] == "acknowledged"
            assert row[1] == fx["admin_id"]
            assert row[2] is not None

        # 4b. The append-only INSERT shapes production actually uses:
        #     files.py's duplicate-document flag and the reconciliation
        #     engine's item creation — both as the runtime role.
        runtime_flag_id = uuid.uuid4()
        runtime_item_id = uuid.uuid4()
        async with UnitOfWork(runtime_sessions) as uow:
            uow.session.raw.add(
                RiskFlag(
                    id=runtime_flag_id,
                    user_id=fx["user_id"],
                    flag_type="duplicate_document",
                    score=80,
                    status="open",
                    details={"reason": "matching_document_digest"},
                )
            )
            await uow.session.flush()
            uow.session.raw.add(
                ReconciliationItem(
                    id=runtime_item_id,
                    run_id=fx["run_id"],
                    tranche_id=None,
                    item_type="missing_in_ledger",
                    details={"provider_reference": "pay_runtime_grants_1"},
                )
            )
        async with UnitOfWork(runtime_sessions) as uow:
            assert (
                await uow.session.scalar(
                    select(RiskFlag.flag_type).where(RiskFlag.id == runtime_flag_id)
                )
                == "duplicate_document"
            )
            assert (
                await uow.session.scalar(
                    select(ReconciliationItem.item_type).where(
                        ReconciliationItem.id == runtime_item_id
                    )
                )
                == "missing_in_ledger"
            )

        # 5. Final-closure §5 narrowing: original evidence is append-only for
        #    the runtime role. Rewriting the risk score/details or the
        #    reconciliation details, and deleting either row kind, must be
        #    refused by PostgreSQL itself — not merely by application code.
        denied = [
            text("UPDATE risk_flags SET score = 0 WHERE id = :id"),
            text("UPDATE risk_flags SET details = '{}'::jsonb WHERE id = :id"),
            text("UPDATE risk_flags SET user_id = :id WHERE id = :id"),
            text("DELETE FROM risk_flags WHERE id = :id"),
            text("UPDATE reconciliation_items SET details = '{}'::jsonb WHERE id = :id"),
            text("UPDATE reconciliation_items SET item_type = 'status_mismatch' WHERE id = :id"),
            text("DELETE FROM reconciliation_items WHERE id = :id"),
        ]
        targets = [fx["flag_id"]] * 4 + [fx["item_id"]] * 3
        for statement, target in zip(denied, targets, strict=True):
            with pytest.raises(ProgrammingError, match="permission denied"):
                async with runtime_engine.begin() as connection:
                    await connection.execute(statement, {"id": target})

        # The evidence survived the denied writes untouched.
        async with UnitOfWork(runtime_sessions) as uow:
            score = await uow.session.scalar(
                select(RiskFlag.score).where(RiskFlag.id == fx["flag_id"])
            )
            assert score == 40
            details = await uow.session.scalar(
                select(ReconciliationItem.details).where(ReconciliationItem.id == fx["item_id"])
            )
            assert details == {"expected_paise": 1000, "actual_paise": 900}

        await runtime_engine.dispose()
    finally:
        await owner_engine.dispose()
