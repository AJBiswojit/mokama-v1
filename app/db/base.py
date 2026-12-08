"""Declarative base for the database schema.

Prompt 02 owns the *business* schema. This base exists in Prompt 01 for one
reason: the ``idempotency_keys`` infrastructure table has to be created here
(PROMPT_01 item 8 says the dependency "stores key + request hash + response in
idempotency_keys"), and a table that is only written as raw SQL in a migration
would drift from the models Prompt 02 adds.

Two conventions are fixed now, before there is anything to migrate:

* an explicit naming convention, so constraints and indexes have predictable
  names and a Postgres-generated name can never collide across environments;
* ``type_annotation_map`` for ``datetime`` -> ``timestamptz``, because a naive
  timestamp column is a latent correctness bug in a product whose business
  deadlines are measured in hours.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, ClassVar

from sqlalchemy import DateTime, MetaData, Uuid
from sqlalchemy.orm import DeclarativeBase

#: Deterministic constraint naming (Alembic's recommended convention).
NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Base class for every ORM model in the project."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)

    type_annotation_map: ClassVar[dict[Any, Any]] = {
        # Every timestamp in this project is ``timestamptz`` (Part C4).
        dt.datetime: DateTime(timezone=True),
        uuid.UUID: Uuid(as_uuid=True),
    }
