"""Reference data and operator-controlled settings."""

from __future__ import annotations

import uuid

from sqlalchemy import (
    Boolean,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.models.common import Timestamped, UUIDPrimaryKey


class State(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "states"
    __table_args__ = (UniqueConstraint("code"),)

    code: Mapped[str] = mapped_column(String(4), nullable=False)
    name_en: Mapped[str] = mapped_column(String(120), nullable=False)
    name_hi: Mapped[str] = mapped_column(String(120), nullable=False)
    name_or: Mapped[str] = mapped_column(String(120), nullable=False)


class District(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "districts"
    __table_args__ = (
        UniqueConstraint("state_id", "name_en"),
        UniqueConstraint("id", "state_id"),
        UniqueConstraint("id", "state_id", "name_en"),
        Index("ix_districts_state_id", "state_id"),
    )

    state_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("states.id", ondelete="RESTRICT"), nullable=False
    )
    code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    name_en: Mapped[str] = mapped_column(String(120), nullable=False)
    name_hi: Mapped[str] = mapped_column(String(120), nullable=False)
    name_or: Mapped[str] = mapped_column(String(120), nullable=False)


class Block(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "blocks"
    __table_args__ = (
        UniqueConstraint("district_id", "name_en"),
        UniqueConstraint("id", "district_id"),
        Index("ix_blocks_district_id", "district_id"),
    )

    district_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("districts.id", ondelete="RESTRICT"), nullable=False
    )
    name_en: Mapped[str] = mapped_column(String(120), nullable=False)
    name_hi: Mapped[str] = mapped_column(String(120), nullable=False)
    name_or: Mapped[str] = mapped_column(String(120), nullable=False)
    pincode_hint: Mapped[str | None] = mapped_column(String(6), nullable=True)


class Trade(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "trades"
    __table_args__ = (
        UniqueConstraint("slug"),
        Index("ix_trades_active_sort", "is_active", "sort_order"),
    )

    slug: Mapped[str] = mapped_column(String(80), nullable=False)
    name_en: Mapped[str] = mapped_column(String(120), nullable=False)
    name_hi: Mapped[str] = mapped_column(String(120), nullable=False)
    name_or: Mapped[str] = mapped_column(String(120), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")


class EmployerCategory(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "employer_categories"
    __table_args__ = (
        UniqueConstraint("slug"),
        Index("ix_employer_categories_active_sort", "is_active", "sort_order"),
    )

    slug: Mapped[str] = mapped_column(String(80), nullable=False)
    name_en: Mapped[str] = mapped_column(String(120), nullable=False)
    name_hi: Mapped[str] = mapped_column(String(120), nullable=False)
    name_or: Mapped[str] = mapped_column(String(120), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")


class Setting(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "settings"
    __table_args__ = (
        UniqueConstraint("key"),
        ForeignKeyConstraint(
            ["updated_by"], ["admin_users.id"], name="updated_by", ondelete="RESTRICT"
        ),
        Index("ix_settings_updated_at", "updated_at"),
    )

    key: Mapped[str] = mapped_column(String(160), nullable=False)
    value: Mapped[dict[str, object] | list[object] | str | int | bool | None] = mapped_column(
        JSONB, nullable=True
    )
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(nullable=True)


__all__ = ["Block", "District", "EmployerCategory", "Setting", "State", "Trade"]
