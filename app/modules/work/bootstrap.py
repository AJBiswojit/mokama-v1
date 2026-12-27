"""Shared idempotent work-row bootstrap for both booking modes (M2)."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.errors import Conflict
from app.core.uow import TransactionSession
from app.db.models.jobs import BookingAssignment, Job
from app.db.models.work import HourlySession, WorkDay
from app.modules.payments.policy import hourly_amount
from app.modules.requests.offers import max_minutes, shift_slots


async def bootstrap(
    session: TransactionSession, *, job: Job, assignment: BookingAssignment, now: dt.datetime
) -> list[WorkDay | HourlySession]:
    """Insert once; historical assignments are never backfilled by this function."""
    rows: list[WorkDay | HourlySession] = []
    for index, (start, end) in enumerate(shift_slots(job)):
        date = (
            (job.start_date + dt.timedelta(days=index))
            if job.job_type == "per_day"
            else job.start_date
        )
        if job.job_type == "per_day":
            if job.wage_per_day_paise is None:
                raise Conflict(details={"reason": "daily_wage_missing"})
            row: WorkDay | HourlySession = WorkDay(
                id=uuid.uuid4(),
                assignment_id=assignment.id,
                job_id=job.id,
                work_date=date,
                scheduled_start_at=start,
                scheduled_end_at=end,
                agreed_wage_paise=job.wage_per_day_paise,
                status="SCHEDULED",
                payment_state="NOT_DUE",
                created_at=now,
                updated_at=now,
            )
            statement = (
                insert(WorkDay)
                .values(
                    {
                        column.name: getattr(row, column.name)
                        for column in WorkDay.__table__.columns
                        if column.name not in {"id"} and getattr(row, column.name) is not None
                    }
                )
                .on_conflict_do_nothing(index_elements=[WorkDay.assignment_id, WorkDay.work_date])
            )
            await session.execute(statement)
            existing = await session.scalar(
                select(WorkDay).where(
                    WorkDay.assignment_id == assignment.id, WorkDay.work_date == date
                )
            )
        else:
            minutes = max_minutes(job)
            if minutes is None or job.rate_per_hour_paise is None:
                raise Conflict(details={"reason": "hourly_terms_missing"})
            row = HourlySession(
                id=uuid.uuid4(),
                assignment_id=assignment.id,
                job_id=job.id,
                work_date=date,
                scheduled_start_at=start,
                scheduled_end_at=end,
                max_minutes=minutes,
                rate_per_hour_paise=job.rate_per_hour_paise,
                computed_amount_paise=hourly_amount(job.rate_per_hour_paise, minutes),
                status="SCHEDULED",
                payment_state="NOT_DUE",
                created_at=now,
                updated_at=now,
            )
            statement = (
                insert(HourlySession)
                .values(
                    {
                        column.name: getattr(row, column.name)
                        for column in HourlySession.__table__.columns
                        if column.name not in {"id"} and getattr(row, column.name) is not None
                    }
                )
                .on_conflict_do_nothing(index_elements=[HourlySession.assignment_id])
            )
            await session.execute(statement)
            existing = await session.scalar(
                select(HourlySession).where(HourlySession.assignment_id == assignment.id)
            )
        if existing is None:
            raise Conflict(details={"reason": "work_bootstrap_failed"})
        rows.append(existing)
    return rows


async def units(
    session: TransactionSession, assignment_id: uuid.UUID
) -> list[WorkDay | HourlySession]:
    days = (
        (
            await session.execute(
                select(WorkDay)
                .where(WorkDay.assignment_id == assignment_id)
                .order_by(WorkDay.work_date)
            )
        )
        .scalars()
        .all()
    )
    sessions = (
        (
            await session.execute(
                select(HourlySession).where(HourlySession.assignment_id == assignment_id)
            )
        )
        .scalars()
        .all()
    )
    return [*days, *sessions]


def amount(row: WorkDay | HourlySession) -> int:
    return row.agreed_wage_paise if isinstance(row, WorkDay) else row.computed_amount_paise


def work_date(row: WorkDay | HourlySession) -> dt.date:
    return row.work_date


def identity(row: WorkDay | HourlySession) -> dict[str, Any]:
    return {"work_day_id": row.id} if isinstance(row, WorkDay) else {"session_id": row.id}
