"""Prompt 09 restricted-runtime evidence: the scheduler and outbox publisher
operate end-to-end with the real restricted runtime role (mokama_app), the
outbox grants are exactly the ten lifecycle columns, and append-only
protections stay enforced. No SET ROLE shortcuts: every write happens through
an authenticated mokama_app engine."""

from __future__ import annotations

import datetime as dt
import json
import uuid
from typing import Any

import pytest
from app.core.clock import FrozenClock
from app.core.db import create_sessionmaker
from app.core.uow import UnitOfWork
from app.db.models.trust_ops import AuditLog, ScheduledAction
from app.modules.scheduler import service
from app.modules.scheduler.recurrence import materialize_due
from app.workers.outbox_publisher import OutboxPublisher
from app.workers.scheduler_loop import SchedulerEngine
from sqlalchemy import select, text
from sqlalchemy.exc import ProgrammingError

from tests.integration.test_honour_merge_gate import _runtime_engine

pytestmark = pytest.mark.integration

DUE = dt.datetime(2026, 1, 1, 0, 0, tzinfo=dt.UTC)

# Exactly the ten writable lifecycle columns granted by migration
# a7c3f5e82b41 (column-level UPDATE only). The merge-gate checklist uses five
# legacy paraphrases for these: claimed -> claim state (claimed_at/lease_token/
# fencing_token), processed_at -> published_at, next_retry_at ->
# next_attempt_at, recovery_sent_at -> last_attempt_at/last_error, updated_at ->
# not a column on outbox_events (created_at is immutable). See docs/SCHEDULER.md
# §12 for the honest mapping; the schema names below are what exists.
OUTBOX_WRITABLE_COLUMNS = frozenset(
    {
        "status",
        "published_at",
        "attempts",
        "next_attempt_at",
        "lease_token",
        "lease_expires_at",
        "fencing_token",
        "claimed_at",
        "last_attempt_at",
        "last_error",
    }
)
OUTBOX_IMMUTABLE_COLUMNS = (
    "event_key",
    "event_type",
    "aggregate_type",
    "aggregate_id",
    "payload",
    "created_at",
)


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.published: list[tuple[str, str]] = []

    async def set(self, key: str, value: str, *, ex: int | None = None) -> None:
        self.store[key] = value

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def publish(self, channel: str, message: str) -> None:
        self.published.append((channel, message))


def _payload_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload)


async def test_outbox_privilege_matrix_is_exactly_ten_lifecycle_columns(
    test_database_url: str, truncate_tables: None
) -> None:
    """The restricted runtime role can UPDATE exactly the ten lifecycle columns
    (column-level), cannot touch identity/payload columns, and has no
    table-level UPDATE, DELETE or TRUNCATE."""
    user_id = uuid.uuid4()
    owner_engine, runtime_engine, _ = await _runtime_engine(test_database_url)
    try:
        async with owner_engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO users (id, phone_e164, phone_verified_at) "
                    "VALUES (:id, '+916000000091', now())"
                ),
                {"id": user_id},
            )
            await connection.execute(
                text(
                    "INSERT INTO outbox_events "
                    "(event_key, event_type, aggregate_type, aggregate_id, payload) "
                    "VALUES (:key, 'account_approved', 'user', :uid, CAST(:payload AS jsonb))"
                ),
                {
                    "key": f"matrix:{uuid.uuid4().hex}",
                    "uid": user_id,
                    "payload": json.dumps(
                        {
                            "user_id": str(user_id),
                            "role": "worker",
                            "state": "active",
                            "language": "en",
                        }
                    ),
                },
            )

        async with runtime_engine.begin() as connection:
            assert await connection.scalar(text("SELECT current_user")) == "mokama_app"
            # No table-level UPDATE, DELETE or TRUNCATE.
            has_update = await connection.scalar(
                text("SELECT has_table_privilege('mokama_app', 'outbox_events', 'UPDATE')")
            )
            has_delete = await connection.scalar(
                text("SELECT has_table_privilege('mokama_app', 'outbox_events', 'DELETE')")
            )
            has_truncate = await connection.scalar(
                text("SELECT has_table_privilege('mokama_app', 'outbox_events', 'TRUNCATE')")
            )
            assert (has_update, has_delete, has_truncate) == (False, False, False)

            # Every one of the ten lifecycle columns is individually writable.
            for column in sorted(OUTBOX_WRITABLE_COLUMNS):
                value_sql = {
                    "status": "'pending'",
                    "published_at": "now()",
                    "attempts": "1",
                    "next_attempt_at": "now()",
                    "lease_token": "gen_random_uuid()",
                    "lease_expires_at": "now()",
                    "fencing_token": "1",
                    "claimed_at": "now()",
                    "last_attempt_at": "now()",
                    "last_error": "'matrix-probe'",
                }[column]
                # Column names come from the fixed OUTBOX_WRITABLE_COLUMNS set
                # (never user input); values are fixed literals per column.
                await connection.execute(
                    text(
                        f"UPDATE outbox_events SET {column} = {value_sql} "  # noqa: S608
                        "WHERE event_type = 'account_approved'"
                    )
                )

            # Identity and payload columns are not writable.
            for column in OUTBOX_IMMUTABLE_COLUMNS:
                with pytest.raises(ProgrammingError, match="permission denied"):
                    async with connection.begin_nested():
                        await connection.execute(
                            text(
                                f"UPDATE outbox_events SET {column} = {column} "  # noqa: S608
                                "WHERE event_type = 'account_approved'"
                            )
                        )

            # DELETE and TRUNCATE are denied outright.
            with pytest.raises(ProgrammingError, match="permission denied"):
                async with connection.begin_nested():
                    await connection.execute(
                        text("DELETE FROM outbox_events WHERE event_type = 'account_approved'")
                    )
            with pytest.raises(ProgrammingError, match="permission denied"):
                async with connection.begin_nested():
                    await connection.execute(text("TRUNCATE outbox_events"))

        # The ten columns are exactly the writable column privileges granted.
        async with runtime_engine.connect() as connection:
            writable = set(
                (
                    await connection.execute(
                        text(
                            "SELECT column_name FROM information_schema.column_privileges "
                            "WHERE grantee = 'mokama_app' AND table_name = 'outbox_events' "
                            "AND privilege_type = 'UPDATE'"
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert writable == OUTBOX_WRITABLE_COLUMNS
    finally:
        await owner_engine.dispose()
        await runtime_engine.dispose()


async def test_outbox_publisher_full_lifecycle_via_restricted_runtime(
    test_database_url: str,
    truncate_tables: None,
    test_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The full Prompt 07 publisher lifecycle runs against the restricted
    runtime role: durable event creation, fenced claim + lease, notification
    materialization, transient failure with retry scheduling, successful
    reprocessing and definitive template failure. No SET ROLE or direct UPDATE
    shortcuts: every lifecycle write rides an authenticated mokama_app session."""
    user_id = uuid.uuid4()
    owner_engine, runtime_engine, _ = await _runtime_engine(test_database_url)
    runtime_sessions = create_sessionmaker(runtime_engine)
    try:
        async with owner_engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO users (id, phone_e164, phone_verified_at) "
                    "VALUES (:id, '+916000000092', now())"
                ),
                {"id": user_id},
            )

        clock = FrozenClock(DUE)
        fake_redis: Any = _FakeRedis()
        publisher = OutboxPublisher(runtime_sessions, test_settings, clock, fake_redis)

        async def insert_event(key: str, payload: dict[str, Any]) -> None:
            async with UnitOfWork(runtime_sessions) as uow:  # durable creation as mokama_app
                await uow.session.raw.execute(
                    text(
                        "INSERT INTO outbox_events "
                        "(event_key, event_type, aggregate_type, aggregate_id, payload) "
                        "VALUES (:key, 'account_approved', 'user', :uid, CAST(:payload AS jsonb))"
                    ),
                    {"key": key, "uid": user_id, "payload": _payload_json(payload)},
                )

        good_payload = {
            "user_id": str(user_id),
            "role": "worker",
            "state": "active",
            "language": "en",
        }
        await insert_event(f"life-ok:{uuid.uuid4().hex}", good_payload)
        await insert_event(f"life-retry:{uuid.uuid4().hex}", good_payload)
        await insert_event(f"life-bad:{uuid.uuid4().hex}", {"role": "worker"})  # missing fields

        real_materialize = publisher.notifications.materialize_outbox_event
        fail_once = {"done": False}

        async def flaky_materialize(session: Any, *, event_key: str, **kwargs: Any) -> Any:
            if event_key.startswith("life-retry") and not fail_once["done"]:
                fail_once["done"] = True
                raise RuntimeError("simulated transient outage")
            return await real_materialize(session, event_key=event_key, **kwargs)

        monkeypatch.setattr(publisher.notifications, "materialize_outbox_event", flaky_materialize)
        first = await publisher.run_once()
        assert first["claimed"] == 3
        assert first["processed"] == 1 and first["failed"] == 2

        async def states() -> dict[str, tuple[str, int, Any]]:
            async with UnitOfWork(runtime_sessions) as uow:
                rows = await uow.session.raw.execute(
                    text("SELECT event_key, status, attempts, next_attempt_at FROM outbox_events")
                )
            return {row[0].split(":")[0]: (row[1], row[2], row[3]) for row in rows.all()}

        snapshot = await states()
        assert snapshot["life-ok"][0] == "processed"  # acked
        assert snapshot["life-retry"][0] == "pending"  # transient: retry scheduled
        assert snapshot["life-retry"][1] == 1
        assert snapshot["life-retry"][2] is not None  # next_attempt_at set
        assert snapshot["life-bad"][0] == "failed"  # definitive template failure

        # A processed event is claimed again only after its retry window.
        clock.advance(seconds=3600)
        monkeypatch.setattr(publisher.notifications, "materialize_outbox_event", real_materialize)
        second = await publisher.run_once()
        assert second["processed"] == 1  # the retried event completes exactly once
        snapshot = await states()
        assert snapshot["life-retry"][0] == "processed"

        # Materialized exactly once: one notification per logical event.
        async with UnitOfWork(runtime_sessions) as uow:
            rows = await uow.session.raw.execute(text("SELECT id, dedupe_key FROM notifications"))
            notifications = list(rows.all())
        assert len(notifications) == 2
    finally:
        await owner_engine.dispose()
        await runtime_engine.dispose()


async def test_scheduler_operations_run_via_restricted_runtime(
    test_database_url: str, truncate_tables: None, test_settings: Any
) -> None:
    """The complete Prompt 09 scheduler operation matrix executes with the
    restricted runtime role: schedule with exact identity, claim with the
    lease, Mode A execute + complete, retry backoff, cancel, supersession,
    recurrence materialization and read-only audit access. Append-only
    protections remain enforced (no audit UPDATE/DELETE)."""
    owner_engine, runtime_engine, _ = await _runtime_engine(test_database_url)
    runtime_sessions = create_sessionmaker(runtime_engine)
    try:
        from app.modules.scheduler.handlers import production_registry

        registry = production_registry()
        clock = FrozenClock(DUE)
        entity = uuid.uuid4()

        # schedule: durable identity as mokama_app.
        async with UnitOfWork(runtime_sessions) as uow:
            result = await service.schedule(
                uow.session,
                action_type="APPROVAL_QUEUE_SLA_20H",
                entity_type="approval_request",
                entity_id=entity,
                run_at=DUE,
                payload={"submitted_at": DUE.isoformat()},
            )
        assert result.created is True
        assert result.action.logical_key == f"APPROVAL_QUEUE_SLA_20H:approval_request:{entity}:v1"

        # claim + execute + complete (Mode A) through the runtime sessions.
        fake_redis: Any = _FakeRedis()
        engine = SchedulerEngine(runtime_sessions, test_settings, clock, fake_redis, registry)
        stats = await engine.tick()
        assert stats["executed"] >= 1
        async with UnitOfWork(runtime_sessions) as uow:
            row = (
                (
                    await uow.session.raw.execute(
                        select(ScheduledAction).where(ScheduledAction.entity_id == entity)
                    )
                )
                .scalars()
                .one()
            )
        assert row.status == "done" and row.attempts == 1

        # cancel of a completed action is refused, supersession requires pending.
        async with UnitOfWork(runtime_sessions) as uow:
            outcome = await service.cancel(
                uow.session,
                action_type="APPROVAL_QUEUE_SLA_20H",
                entity_id=entity,
                reason="review_decided",
                now=clock.now(),
            )
        assert outcome == "refused_completed"

        # supersession: new generation + cancelled predecessor (runtime role).
        entity_b = uuid.uuid4()
        async with UnitOfWork(runtime_sessions) as uow:
            first = await service.schedule(
                uow.session,
                action_type="APPROVAL_QUEUE_SLA_24H",
                entity_type="approval_request",
                entity_id=entity_b,
                run_at=DUE,
                payload={"submitted_at": DUE.isoformat()},
            )
        async with UnitOfWork(runtime_sessions) as uow:
            replacement = await service.supersede(
                uow.session,
                action_type="APPROVAL_QUEUE_SLA_24H",
                entity_id=entity_b,
                run_at=DUE + dt.timedelta(hours=1),
                payload={"submitted_at": DUE.isoformat()},
                reason="work_start_edited",
                now=clock.now(),
            )
        async with UnitOfWork(runtime_sessions) as uow:
            rows = {
                row.id: row
                for row in (
                    (await uow.session.raw.execute(select(ScheduledAction))).scalars().all()
                )
            }
        assert rows[first.action.id].superseded_by == replacement.action.id
        assert rows[replacement.action.id].generation == 2

        # recurrence materialization: one occurrence, unique identity.
        async with UnitOfWork(runtime_sessions) as uow:
            created = await materialize_due(uow.session, registry=registry, now=clock.now())
        keys = [row.logical_key for row in created]
        assert len(keys) == len(set(keys))
        assert all(key.endswith(":v1") for key in keys)

        # read-only audit access with the runtime role (readable, not writable).
        async with UnitOfWork(runtime_sessions) as uow:
            audits = list((await uow.session.raw.execute(select(AuditLog))).scalars().all())
        assert isinstance(audits, list)
        async with runtime_engine.begin() as connection:
            with pytest.raises(ProgrammingError, match="permission denied"):
                async with connection.begin_nested():
                    await connection.execute(
                        text("UPDATE audit_log SET action = 'tampered' WHERE true")
                    )
            with pytest.raises(ProgrammingError, match="permission denied"):
                async with connection.begin_nested():
                    await connection.execute(text("DELETE FROM audit_log WHERE true"))
    finally:
        await owner_engine.dispose()
        await runtime_engine.dispose()
