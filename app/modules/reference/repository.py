"""Read queries for the public reference endpoints (repository layer).

Every public list is restricted to active rows and to active parents, in the
order ``(sort_order, name_en, id)``. ``id`` breaks any tie, so the order is total.
"""

from __future__ import annotations

import uuid
from typing import cast

from sqlalchemy import select

from app.core.uow import TransactionSession
from app.db.models.reference import Block, District, EmployerCategory, State, Trade


async def active_states(session: TransactionSession) -> list[State]:
    statement = (
        select(State)
        .where(State.is_active.is_(True))
        .order_by(State.sort_order, State.name_en, State.id)
    )
    return cast("list[State]", list((await session.execute(statement)).scalars()))


async def active_state(session: TransactionSession, state_id: uuid.UUID) -> State | None:
    statement = select(State).where(State.id == state_id, State.is_active.is_(True))
    return cast(State | None, (await session.execute(statement)).scalar_one_or_none())


async def active_districts(session: TransactionSession, state_id: uuid.UUID) -> list[District]:
    statement = (
        select(District)
        .where(District.state_id == state_id, District.is_active.is_(True))
        .order_by(District.sort_order, District.name_en, District.id)
    )
    return cast("list[District]", list((await session.execute(statement)).scalars()))


async def active_district(session: TransactionSession, district_id: uuid.UUID) -> District | None:
    """An active district whose state is also active (an inactive parent hides the child)."""
    statement = (
        select(District)
        .join(State, State.id == District.state_id)
        .where(
            District.id == district_id,
            District.is_active.is_(True),
            State.is_active.is_(True),
        )
    )
    return cast(District | None, (await session.execute(statement)).scalar_one_or_none())


async def active_blocks(session: TransactionSession, district_id: uuid.UUID) -> list[Block]:
    statement = (
        select(Block)
        .where(Block.district_id == district_id, Block.is_active.is_(True))
        .order_by(Block.sort_order, Block.name_en, Block.id)
    )
    return cast("list[Block]", list((await session.execute(statement)).scalars()))


async def active_trades(session: TransactionSession) -> list[Trade]:
    statement = (
        select(Trade)
        .where(Trade.is_active.is_(True))
        .order_by(Trade.sort_order, Trade.name_en, Trade.id)
    )
    return cast("list[Trade]", list((await session.execute(statement)).scalars()))


async def active_employer_categories(session: TransactionSession) -> list[EmployerCategory]:
    statement = (
        select(EmployerCategory)
        .where(EmployerCategory.is_active.is_(True))
        .order_by(EmployerCategory.sort_order, EmployerCategory.name_en, EmployerCategory.id)
    )
    return cast("list[EmployerCategory]", list((await session.execute(statement)).scalars()))


__all__ = [
    "active_blocks",
    "active_district",
    "active_districts",
    "active_employer_categories",
    "active_state",
    "active_states",
    "active_trades",
]
