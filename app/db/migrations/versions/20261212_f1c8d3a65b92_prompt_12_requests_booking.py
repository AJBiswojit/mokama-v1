"""Prompt 12: offered request terms, offered payment mode and response support.

Revision ID: f1c8d3a65b92
Revises: e91f4d0a72c3

Why this migration exists (D-12-01, D-12-04)
--------------------------------------------
A job request is the *offer* a worker accepts. Until now ``job_requests``
recorded only who was asked and by when, so acceptance would have had to
re-derive the terms from mutable ``jobs`` row state and from current deployment
configuration. Both are unsound:

* an employer may not edit Job while a request is pending (Prompt 10 already
  refuses), but a *later settings or environment change* would still have been
  able to change the payment mode a worker accepts under; and
* a stale request could establish different terms from the offer the worker
  actually saw.

The migration therefore adds the durable offered-terms provenance and the
offered payment mode, captured at request creation. Accepted terms are then
copied from that snapshot — never recomputed — and the existing
``trg_booking_assignment_terms_immutable`` trigger keeps them immutable.

Additive only: existing rows are preserved. Legacy ``PENDING`` rows (there are
none in a migrated application, but a restored or hand-seeded database may have
them) keep ``offer_snapshot IS NULL`` and ``payment_mode IS NULL``; the service
refuses to accept them rather than inventing terms they never carried.

Downgrade guard
---------------
Dropping these columns would discard the only authoritative record of the terms
offered to a worker, so the downgrade refuses when any request was ACCEPTED or
when any request carries an offer snapshot. Losing that provenance is not a safe
reversible schema operation.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f1c8d3a65b92"
down_revision: str | None = "e91f4d0a72c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Payment modes a request may offer. ``MOCK`` is never persisted as an offer:
#: Part M forbids it for real users, and Prompt 12 fails closed instead.
_OFFERED_MODES = ("ESCROW", "RECORD_ONLY")


def upgrade() -> None:
    """Add offered-terms provenance, offered payment mode and the stats index."""
    op.add_column(
        "job_requests",
        sa.Column("offer_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "job_requests",
        sa.Column("payment_mode", sa.String(length=16), nullable=True),
    )
    op.add_column(
        "job_requests",
        sa.Column("offer_version", sa.Integer(), nullable=True),
    )
    op.create_check_constraint(
        "offer_snapshot_object",
        "job_requests",
        "offer_snapshot IS NULL OR jsonb_typeof(offer_snapshot) = 'object'",
    )
    op.create_check_constraint(
        "payment_mode_valid",
        "job_requests",
        "payment_mode IS NULL OR payment_mode IN ('ESCROW', 'RECORD_ONLY')",
    )
    op.create_check_constraint(
        "offer_version_positive",
        "job_requests",
        "offer_version IS NULL OR offer_version > 0",
    )
    #: An offer and its payment mode are captured together. One without the
    #: other would be a half-recorded contract that acceptance could not verify.
    op.create_check_constraint(
        "offer_provenance_complete",
        "job_requests",
        "(offer_snapshot IS NULL AND payment_mode IS NULL AND offer_version IS NULL) OR "
        "(offer_snapshot IS NOT NULL AND payment_mode IS NOT NULL AND offer_version IS NOT NULL)",
    )
    #: Qualifying answered-response aggregation (D-12-09): the lifetime average
    #: reads only rows that were actually answered, so the partial index keeps
    #: the walk proportional to answered history, not to every solicitation.
    op.create_index(
        "ix_job_requests_worker_responded_at",
        "job_requests",
        ["worker_id", "responded_at"],
        postgresql_where=sa.text("responded_at IS NOT NULL"),
    )


def downgrade() -> None:
    """Refuse to discard offered/accepted provenance; otherwise drop cleanly."""
    conn = op.get_bind()
    guarded = conn.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM public.job_requests "
            "WHERE status = 'ACCEPTED' OR offer_snapshot IS NOT NULL)"
        )
    ).scalar()
    if guarded:
        raise RuntimeError(
            "downgrade f1c8d3a65b92 would discard durable offered or accepted request "
            "terms; archive or migrate them before downgrading"
        )
    op.drop_index("ix_job_requests_worker_responded_at", table_name="job_requests")
    op.drop_constraint("offer_provenance_complete", "job_requests", type_="check")
    op.drop_constraint("offer_version_positive", "job_requests", type_="check")
    op.drop_constraint("payment_mode_valid", "job_requests", type_="check")
    op.drop_constraint("offer_snapshot_object", "job_requests", type_="check")
    op.drop_column("job_requests", "offer_version")
    op.drop_column("job_requests", "payment_mode")
    op.drop_column("job_requests", "offer_snapshot")
