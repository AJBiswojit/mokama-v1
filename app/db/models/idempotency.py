"""The ``idempotency_keys`` infrastructure table.

Part D line 235 specifies exactly this shape::

    key, user_id, route, request_hash, response_status, response_body jsonb,
    expires_at, UNIQUE (user_id, route, key)

Prompt 01 owns this table because the idempotency dependency cannot "store the
response" without it. It is **infrastructure, not a business table**: it holds no
domain state, no money and no user profile, and Prompt 02 must not create it
again (see ``docs/DECISIONS.md`` D-01-03 and the migration's own header).

Fields beyond Part D, all required by the owner's Prompt 01 corrections
(atomic reservation with fencing and lease):

* ``state`` - ``in_progress`` or ``completed``. The row is the mutex.
* ``owner_token`` - fencing token. Only the owner that holds the current token
  may transition the row, so a request that was reclaimed after a stall cannot
  commit its response or delete the row afterwards.
* ``lease_expires_at`` - when the reservation becomes reclaimable.
* ``attempt`` - incremented on each reclamation; makes stale owners visible.
* ``scope`` - the actor/operation identity the key is bound to, so a key minted
  for one operation cannot replay a different one.
* ``response_headers`` - replayable headers (never ``Set-Cookie``).
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

#: Reservation states. A CHECK constraint pins these in the database, so a bug
#: cannot write a state the sweep and the completion path do not understand.
STATE_IN_PROGRESS = "in_progress"
STATE_COMPLETED = "completed"

#: Longest accepted idempotency key. AWS/Stripe-style clients use 36-64 chars;
#: 255 leaves room while bounding the index size.
MAX_KEY_LENGTH = 255
#: Longest accepted scope/route string.
MAX_SCOPE_LENGTH = 200


class IdempotencyKey(Base):
    """One reservation or completed replay record."""

    __tablename__ = "idempotency_keys"

    # Composite primary key part 1: the caller's key.
    key: Mapped[str] = mapped_column(String(MAX_KEY_LENGTH), primary_key=True)
    # Part D calls this ``user_id``; it is the *scope* the key is bound to. For
    # an authenticated caller it is the user id. A pre-authentication endpoint
    # (login, OTP request) has no user yet, so it supplies a deterministic
    # uuid5 derived from a hash of the caller identity - see
    # ``app.core.idempotency.anonymous_scope``. NOT NULL, deliberately: a nullable
    # column would make Postgres treat two anonymous rows as distinct and quietly
    # stop enforcing uniqueness exactly where replay protection matters most.
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    # The operation identity the key is bound to: method + canonical template
    # path (for example ``POST /api/v1/jobs/{job_id}/requests``). Storing the
    # template rather than the concrete path stops a key from being replayed
    # against a different resource id.
    route: Mapped[str] = mapped_column(String(MAX_SCOPE_LENGTH), primary_key=True)

    #: SHA-256 of the canonical request fingerprint (actor, method, route, path
    #: params, body, relevant query). Never contains the body itself.
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    #: Replay payload. NULL while the reservation is in flight.
    response_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    response_body: Mapped[dict[str, Any] | list[Any] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    response_headers: Mapped[dict[str, str] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )

    state: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=STATE_IN_PROGRESS, default=STATE_IN_PROGRESS
    )

    #: Fencing token. A reclaimer rotates it, so the previous owner's writes
    #: match zero rows instead of corrupting the new owner's record.
    owner_token: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, default=uuid.uuid4
    )
    #: How many times this reservation has changed hands. Diagnostic only.
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0", default=0)

    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default="now()"
    )
    #: When the reservation stops being exclusive and may be reclaimed.
    lease_expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: When the *replay window* closes (24 h by default). Distinct from the
    #: lease: the lease protects concurrency, this bounds storage.
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        # Part D's ``UNIQUE (user_id, route, key)`` *is* the composite primary
        # key below; declaring a second unique index over the same columns would
        # duplicate storage and write cost for no added guarantee.
        CheckConstraint(
            "state IN ('in_progress', 'completed')",
            name="idempotency_state_valid",
        ),
        CheckConstraint(
            "(state = 'completed') = (response_status IS NOT NULL)",
            name="idempotency_completed_has_response",
        ),
        CheckConstraint("expires_at > created_at", name="idempotency_expiry_after_creation"),
        CheckConstraint("lease_expires_at <= expires_at", name="idempotency_lease_within_expiry"),
        # Sweeping expired rows: partial index keeps it cheap as the table grows.
        Index("ix_idempotency_keys_expires_at", "expires_at"),
        # Reclaiming stale reservations: only in-progress rows matter.
        Index(
            "ix_idempotency_keys_lease",
            "lease_expires_at",
            postgresql_where=text("state = 'in_progress'"),
        ),
    )

    def __repr__(self) -> str:
        # The key itself is user-supplied and may be sensitive; omit it.
        return f"IdempotencyKey(route={self.route!r}, state={self.state!r})"
