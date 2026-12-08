"""Reference data and operator-controlled settings (Prompt 03, schema revision 0005).

Design rules fixed by the Prompt 03 owner decisions (D1-D4):

* ``name_en`` is required. ``name_hi`` and ``name_or`` are nullable, and every
  nullable translation has a sibling ``*_review`` column whose value is
  ``missing`` (no text), ``unreviewed`` (machine or unverified text) or
  ``reviewed`` (checked by a native speaker). A missing translation can never be
  marked reviewed; the CHECK constraints enforce that in the database.
* External identities are stored in separate, explicitly namespaced columns:
  ``lgd_code`` (Local Government Directory) and ``census_2011_code``. LGD and
  Census values are never mixed in one column, and Census sub-districts are not
  blocks.
* ``is_active`` and ``sort_order`` make inactive rows invisible to the public
  reference endpoints without deleting them. Rows are never deleted by seeds or
  imports.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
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

#: Allowed values of every ``*_review`` column.
REVIEW_MISSING = "missing"
REVIEW_UNREVIEWED = "unreviewed"
REVIEW_REVIEWED = "reviewed"


def _translation_checks() -> tuple[CheckConstraint, ...]:
    """A translation is NULL exactly when its review status is ``missing``."""
    checks: list[CheckConstraint] = []
    for lang in ("hi", "or"):
        checks.append(
            CheckConstraint(
                f"(name_{lang} IS NULL AND name_{lang}_review = 'missing') "
                f"OR (name_{lang} IS NOT NULL AND name_{lang}_review IN ('unreviewed', 'reviewed') "
                f"AND btrim(name_{lang}) <> '')",
                name=f"name_{lang}_review",
            )
        )
    return tuple(checks)


class _LocalisedName:
    """Mixin: English required; Hindi and Odia nullable with review status."""

    name_en: Mapped[str] = mapped_column(String(120), nullable=False)
    name_hi: Mapped[str | None] = mapped_column(String(120), nullable=True)
    name_or: Mapped[str | None] = mapped_column(String(120), nullable=True)
    name_hi_review: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=REVIEW_MISSING
    )
    name_or_review: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=REVIEW_MISSING
    )


class _Catalogue:
    """Mixin: active flag and display order for public reference lists."""

    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")


class State(UUIDPrimaryKey, Timestamped, _LocalisedName, _Catalogue, Base):
    __tablename__ = "states"
    __table_args__ = (
        UniqueConstraint("code"),
        UniqueConstraint("lgd_code"),
        UniqueConstraint("census_2011_code"),
        CheckConstraint("lgd_code ~ '^[0-9]+$'", name="lgd_code_digits"),
        CheckConstraint("census_2011_code ~ '^[0-9]+$'", name="census_2011_code_digits"),
        Index("ix_states_active_sort", "is_active", "sort_order"),
        *_translation_checks(),
    )

    #: Operator/internal state code (unique). Not an external identity.
    code: Mapped[str] = mapped_column(String(4), nullable=False)
    lgd_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    census_2011_code: Mapped[str | None] = mapped_column(String(16), nullable=True)


class District(UUIDPrimaryKey, Timestamped, _LocalisedName, _Catalogue, Base):
    __tablename__ = "districts"
    __table_args__ = (
        UniqueConstraint("state_id", "name_en"),
        UniqueConstraint("id", "state_id"),
        UniqueConstraint("id", "state_id", "name_en"),
        UniqueConstraint("lgd_code"),
        UniqueConstraint("census_2011_code"),
        CheckConstraint("lgd_code ~ '^[0-9]+$'", name="lgd_code_digits"),
        CheckConstraint("census_2011_code ~ '^[0-9]+$'", name="census_2011_code_digits"),
        Index("ix_districts_state_id", "state_id"),
        Index("ix_districts_active_sort", "is_active", "sort_order"),
        *_translation_checks(),
    )

    state_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("states.id", ondelete="RESTRICT"), nullable=False
    )
    #: Legacy, unnamespaced code from Prompt 02. Not an external identity and not
    #: written by the importer; use ``lgd_code`` / ``census_2011_code`` instead.
    code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    lgd_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    census_2011_code: Mapped[str | None] = mapped_column(String(16), nullable=True)


class Block(UUIDPrimaryKey, Timestamped, _LocalisedName, _Catalogue, Base):
    __tablename__ = "blocks"
    __table_args__ = (
        UniqueConstraint("district_id", "name_en"),
        UniqueConstraint("id", "district_id"),
        UniqueConstraint("lgd_code"),
        CheckConstraint("lgd_code ~ '^[0-9]+$'", name="lgd_code_digits"),
        Index("ix_blocks_district_id", "district_id"),
        Index("ix_blocks_active_sort", "is_active", "sort_order"),
        *_translation_checks(),
    )

    district_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("districts.id", ondelete="RESTRICT"), nullable=False
    )
    #: LGD block code only. Census 2011 sub-districts are a different entity.
    lgd_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    pincode_hint: Mapped[str | None] = mapped_column(String(6), nullable=True)


class Trade(UUIDPrimaryKey, Timestamped, _LocalisedName, _Catalogue, Base):
    __tablename__ = "trades"
    __table_args__ = (
        UniqueConstraint("slug"),
        Index("ix_trades_active_sort", "is_active", "sort_order"),
        *_translation_checks(),
    )

    slug: Mapped[str] = mapped_column(String(80), nullable=False)


class EmployerCategory(UUIDPrimaryKey, Timestamped, _LocalisedName, _Catalogue, Base):
    __tablename__ = "employer_categories"
    __table_args__ = (
        UniqueConstraint("slug"),
        Index("ix_employer_categories_active_sort", "is_active", "sort_order"),
        *_translation_checks(),
    )

    slug: Mapped[str] = mapped_column(String(80), nullable=False)


class Setting(UUIDPrimaryKey, Timestamped, Base):
    __tablename__ = "settings"
    __table_args__ = (
        UniqueConstraint("key"),
        CheckConstraint("key ~ '^[A-Z][A-Z0-9_]*$'", name="key_format"),
        ForeignKeyConstraint(
            ["updated_by"], ["admin_users.id"], name="updated_by", ondelete="RESTRICT"
        ),
        Index("ix_settings_updated_at", "updated_at"),
    )

    key: Mapped[str] = mapped_column(String(160), nullable=False)
    #: JSON ``null`` is a real, explicit value (for example ``PROVIDER_MAX_HOLD_DAYS``).
    #: A missing row is a different state and is reported as an error.
    value: Mapped[Any] = mapped_column(JSONB, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(nullable=True)


__all__ = [
    "REVIEW_MISSING",
    "REVIEW_REVIEWED",
    "REVIEW_UNREVIEWED",
    "Block",
    "District",
    "EmployerCategory",
    "Setting",
    "State",
    "Trade",
]
