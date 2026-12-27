"""Prompt 09 scheduler loop: claim, execute, recover, heartbeat (Part E11).

The engine runs inside the existing ARQ worker as a 15-second tick alongside
the untouched Prompt 07 notification poller. PostgreSQL is the authoritative
pending-work store: a lost Redis message never loses committed work because
every tick re-claims from ``scheduled_actions``.

The heartbeat key ``mokama:scheduler:heartbeat`` is refreshed only after a
successful tick (real claim-query execution, not a bare timer), so a
nonfunctional scheduler cannot hide behind a heartbeat task. Multiple
instances write the same key; a failing instance never deletes a healthy
instance's heartbeat, and shutdown leaves the key to expire on its TTL.
"""

from __future__ import annotations

import datetime as dt
import json
import socket
import uuid
from typing import Any, Final

import redis.asyncio as redis_asyncio
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.uow import UnitOfWork
from app.db.models.trust_ops import AuditLog, ScheduledAction
from app.modules.scheduler import recurrence, repository, service
from app.modules.scheduler.contracts import (
    FailureClass,
    HandlerMode,
    HandlerRegistry,
    RetryableInfraError,
    SelfManagedContext,
    StaleClaimError,
    TerminalFailureError,
    failure_class_for,
)
from app.modules.scheduler.manifest import BY_TYPE

logger = get_logger(__name__)

#: Flipped to True now that the deadline engine and its heartbeat exist.
SCHEDULER_IMPLEMENTED: Final[bool] = True

#: Binding Part E11 poll cadence.
PLANNED_TICK_SECONDS: Final[int] = 15

#: Redis key the scheduler writes; the readiness check uses the same name.
PLANNED_HEARTBEAT_KEY: Final[str] = "mokama:scheduler:heartbeat"


def heartbeat_key(*, namespace: str | None = None) -> str:
    """Return the heartbeat key for a namespace (defaults to the shared key)."""
    return f"{namespace}:heartbeat" if namespace else PLANNED_HEARTBEAT_KEY


class SchedulerEngine:
    """One scheduler instance: tick() claims and executes due actions."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        settings: Settings,
        clock: Clock,
        redis: redis_asyncio.Redis,
        registry: HandlerRegistry,
        settings_reader: Any = None,
    ) -> None:
        self.sessions = sessions
        self.settings = settings
        self.clock = clock
        self.redis = redis
        self.registry = registry
        #: Typed business settings for handlers whose policy bounds are
        #: operator-tunable (Prompt 10 ``JOB_EXPIRE``). ``None`` keeps every
        #: pre-existing handler working from registry defaults.
        self.settings_reader = settings_reader
        self.instance_id = f"{socket.gethostname()}:{uuid.uuid4().hex[:12]}"
        self._stopping = False

    def request_stop(self) -> None:
        """Graceful shutdown signal: finish the current action, claim no more."""
        self._stopping = True

    async def tick(self) -> dict[str, Any]:
        """One full scheduler cycle. Returns bounded operational counters."""
        now = self.clock.now()
        batch = self.settings.scheduler_batch_size
        max_attempts = self.settings.scheduler_max_attempts

        # 1. Recover abandoned claims within the attempt budget (E11 step 5).
        async with UnitOfWork(self.sessions) as uow:
            requeued, exhausted = await service.recover_expired(
                uow.session, now=now, limit=batch, max_attempts=max_attempts
            )
        for row in exhausted:
            await self._alert_terminal(
                action_id=row.id,
                action_type=row.action_type,
                error_class=FailureClass.EXHAUSTED,
                detail="lease_expired_attempts_exhausted",
                now=now,
            )

        # 2. Materialize the latest due recurring maintenance occurrences and
        #    reconcile any pre-Prompt 09 approval submissions (bounded).
        async with UnitOfWork(self.sessions) as uow:
            created = await recurrence.materialize_due(uow.session, registry=self.registry, now=now)
            reconciled = await service.reconcile_approval_sla(
                uow.session, now=now, registry=self.registry
            )

        # 3. Claim one bounded batch of due rows and commit the claims (E11
        #    steps 1-2) before executing anything. The session factory keeps
        #    ``expire_on_commit=False``, so the detached rows carry their new
        #    claim values into execution.
        async with UnitOfWork(self.sessions) as uow:
            claimed = await repository.claim_due(
                uow.session,
                now=now,
                limit=batch,
                max_attempts=max_attempts,
                lease_seconds=self.settings.scheduler_lease_seconds,
            )

        # 4. Execute sequentially: never claim more work than can run inside
        #    its lease, and stop claiming after a shutdown request.
        executed = 0
        for row in claimed:
            if self._stopping:
                break
            await self._execute(row)
            executed += 1

        # 5. Observability: lag of the oldest due row, then the heartbeat.
        async with UnitOfWork(self.sessions) as uow:
            lag = await repository.oldest_due_lag(uow.session, now=self.clock.now())
        stats: dict[str, Any] = {
            "recovered": requeued,
            "exhausted": len(exhausted),
            "materialized": len(created),
            "reconciled": reconciled,
            "claimed": len(claimed),
            "executed": executed,
            "lag_seconds": lag,
            "instance": self.instance_id,
        }
        await self._heartbeat(stats)
        logger.info("scheduler_tick", **{k: v for k, v in stats.items() if v is not None})
        return stats

    def _claim_of(self, row: ScheduledAction) -> Any:
        from app.modules.scheduler.contracts import Claim

        return Claim(
            action_id=row.id,
            action_type=row.action_type,
            entity_type=row.entity_type,
            entity_id=row.entity_id,
            logical_key=row.logical_key,
            payload=dict(row.payload or {}),
            lease_token=row.lease_token,
            fencing_token=row.fencing_token,
            attempts=row.attempts,
            original_run_at=row.original_run_at,
            state=dict((row.result or {}).get("state", {})),
        )

    async def _execute(self, row: ScheduledAction) -> None:
        claim = self._claim_of(row)
        handler = self.registry.get(claim.action_type)
        if handler is None:
            await self._record_failure(
                claim,
                failure_class=FailureClass.UNSUPPORTED_HANDLER,
                detail="no registered handler for action type",
            )
            return
        spec = BY_TYPE.get(claim.action_type)
        if spec is not None:
            try:
                spec.payload_model.model_validate(claim.payload)
            except ValidationError as exc:
                await self._record_failure(
                    claim,
                    failure_class=FailureClass.INVALID_PAYLOAD,
                    detail=f"payload:{exc.error_count()}",
                )
                return
        try:
            if handler.mode is HandlerMode.TRANSACTIONAL:
                await self._execute_mode_a(claim, handler)
            else:
                await self._execute_mode_b(claim, handler)
        except StaleClaimError as exc:
            logger.info("scheduler_stale_claim", action_type=claim.action_type, detail=str(exc))
        except TerminalFailureError as exc:
            await self._record_failure(claim, failure_class=exc.failure_class, detail=exc.detail)
        except RetryableInfraError as exc:
            await self._record_failure(
                claim, failure_class=FailureClass.RETRYABLE_INFRA, detail=str(exc)
            )
        except Exception as exc:  # classified per section 14, bounded by attempts
            await self._record_failure(
                claim,
                failure_class=failure_class_for(exc),
                detail=f"{type(exc).__name__}",
            )
            logger.warning(
                "scheduler_handler_error",
                action_type=claim.action_type,
                error_type=type(exc).__name__,
            )

    async def _execute_mode_a(self, claim: Any, handler: Any) -> None:
        from app.modules.scheduler.contracts import HandlerContext

        async with UnitOfWork(self.sessions) as uow:
            ctx = HandlerContext(
                session=uow.session,
                claim=claim,
                clock=self.clock,
                settings=self.settings_reader,
            )
            result = await handler.run(ctx)
            if not ctx.fenced or ctx.fenced_row is None:
                raise RetryableInfraError("handler returned without fence validation")
            await service.complete_locked(ctx.fenced_row, result=result, now=self.clock.now())

    async def _execute_mode_b(self, claim: Any, handler: Any) -> None:
        async def renew() -> bool:
            async with UnitOfWork(self.sessions) as uow:
                renewed = await repository.renew_lease(
                    uow.session,
                    action_id=claim.action_id,
                    lease_token=claim.lease_token,
                    fencing_token=claim.fencing_token,
                    now=self.clock.now(),
                    lease_seconds=self.settings.scheduler_lease_seconds,
                )
            return renewed

        ctx = SelfManagedContext(
            claim=claim,
            clock=self.clock,
            sessions=self.sessions,
            renew=renew,
            settings=self.settings,
        )
        result = await handler.run(ctx)
        async with UnitOfWork(self.sessions) as uow:
            accepted = await service.complete_claim(
                uow.session, claim, result=result, now=self.clock.now()
            )
        if not accepted:
            # The self-managed handler may have committed replay-safe effects;
            # losing the claim can never duplicate them, but it is reported.
            logger.warning(
                "scheduler_completion_rejected",
                action_type=claim.action_type,
                logical_key=claim.logical_key,
            )

    async def _record_failure(
        self,
        claim: Any,
        *,
        failure_class: FailureClass,
        detail: str,
    ) -> None:
        now = self.clock.now()
        async with UnitOfWork(self.sessions) as uow:
            outcome = await service.record_failure(
                uow.session,
                claim,
                failure_class=failure_class,
                detail=detail,
                now=now,
                max_attempts=self.settings.scheduler_max_attempts,
            )
        if outcome == "failed":
            await self._alert_terminal(
                action_id=claim.action_id,
                action_type=claim.action_type,
                error_class=failure_class,
                detail=detail,
                now=now,
            )
        elif outcome == "stale":
            logger.info(
                "scheduler_failure_not_recorded_stale",
                action_type=claim.action_type,
                failure_class=failure_class.value,
            )

    async def _alert_terminal(
        self,
        *,
        action_id: uuid.UUID,
        action_type: str,
        error_class: FailureClass,
        detail: str,
        now: dt.datetime,
    ) -> None:
        """One administrative alert per failure lifecycle (section 15).

        The catalogue type ``scheduler_action_failed`` is administrative-only
        and cannot reach user inboxes; the mandatory audit row and structured
        operational log are the observable alert until an administrative
        delivery channel exists (documented gap).
        """
        async with UnitOfWork(self.sessions) as uow:
            uow.session.raw.add(
                AuditLog(
                    actor_type="system",
                    actor_id=None,
                    action="scheduler.action_failed",
                    entity_type="scheduled_action",
                    entity_id=action_id,
                    reason=f"scheduler_failed:{action_type}",
                    before=None,
                    after={
                        "action_type": action_type,
                        "error_class": error_class.value,
                        "detail": detail[:200],
                        "catalogue_type": "scheduler_action_failed",
                        "alerted_at": now.isoformat(),
                    },
                )
            )
        logger.warning(
            "scheduler_action_failed_alert",
            action_type=action_type,
            error_class=error_class.value,
        )

    async def _heartbeat(self, stats: dict[str, Any]) -> None:
        payload = {
            "tick_at": self.clock.now().isoformat(),
            "instance": self.instance_id,
            "lag_seconds": stats.get("lag_seconds"),
            "claimed": stats.get("claimed", 0),
            "status": "ok",
        }
        try:
            await self.redis.set(
                heartbeat_key(),
                json.dumps(payload),
                ex=self.settings.scheduler_heartbeat_ttl_seconds,
            )
        except Exception as exc:  # Redis outage: readiness degrades, work continues
            logger.warning("scheduler_heartbeat_write_failed", error_type=type(exc).__name__)


async def run_tick(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    clock: Clock,
    redis: redis_asyncio.Redis,
    registry: HandlerRegistry,
) -> dict[str, Any]:
    """Convenience entry point used by the ARQ cron job and tests."""
    engine = SchedulerEngine(sessions, settings, clock, redis, registry)
    return await engine.tick()


def describe() -> dict[str, Any]:
    """Machine-readable description used by docs, tests and /readyz."""
    from app.modules.scheduler.handlers import production_registry

    return {
        "implemented": SCHEDULER_IMPLEMENTED,
        "tick_seconds": PLANNED_TICK_SECONDS,
        "heartbeat_key": PLANNED_HEARTBEAT_KEY,
        "handlers": production_registry().describe(),
        "detail": "Prompt 09 deadline engine with leases, fencing and timer manifest",
    }


__all__ = [
    "PLANNED_HEARTBEAT_KEY",
    "PLANNED_TICK_SECONDS",
    "SCHEDULER_IMPLEMENTED",
    "SchedulerEngine",
    "describe",
    "heartbeat_key",
    "run_tick",
]
