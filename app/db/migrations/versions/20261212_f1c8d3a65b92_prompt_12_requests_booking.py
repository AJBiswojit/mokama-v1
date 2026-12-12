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

Offer immutability
------------------
``offer_provenance_complete`` establishes *completeness*, not immutability: the
three provenance columns are ``NULL`` together or ``NOT NULL`` together, which
says nothing about whether they may later be rewritten. ``mokama_app`` holds
ordinary ``UPDATE`` on ``job_requests`` (Prompt 02 grants it on every non-append
table), so without a guard an offered wage, date, shift, maximum payable hours or
payment mode could be silently rewritten after the worker saw the offer — the
exact defect the offer snapshot exists to prevent. The offer is one row, so the
guard is one row's guard: ``guard_job_request_offer()`` refuses any change to the
three provenance columns and any ``DELETE`` of a request row, mirroring the
established ``guard_booking_assignment_terms()`` pattern rather than adding a
second offer table. Legitimate lifecycle writes (``status``, ``responded_at``,
``response_seconds``, ``updated_at``, ``expires_at``) stay allowed.

An offered row is immutable from the instant it is written, and there is **no**
runtime path from "no offer" to "an offer": the three provenance columns can only
ever be set by the ``INSERT`` that creates the request. The earlier shape allowed
an update from all-``NULL`` to all-populated "just once" as a legacy repair path;
a final gate probe showed that this was a contract-forgery hole rather than a
repair. As ``mokama_app`` it was possible to attach an arbitrary snapshot,
payment mode and version to an existing legacy ``PENDING`` request and then have
it *accepted* into a booked assignment - a reconstructed employment agreement the
worker was never demonstrably offered. That allowance is removed: an ``UPDATE``
may never populate provenance (not from ``NULL``, not partially, not at all), so a
legacy row without authoritative provenance stays permanently unacceptable.

Additive only: existing rows are preserved. Legacy ``PENDING`` rows (there are
none in a migrated application, but a restored or hand-seeded database may have
them) keep ``offer_snapshot IS NULL`` and ``payment_mode IS NULL`` for ever, and
the service refuses to accept them rather than inventing terms they never
carried. A legitimate new offer is unaffected: it arrives through ``INSERT``,
which this guard (being ``BEFORE UPDATE OR DELETE``) never sees.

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
    # Offered terms are the contract the worker accepts. They are written once
    # and can never move afterwards (see the module docstring).
    op.execute(
        """
        CREATE FUNCTION public.guard_job_request_offer()
        RETURNS trigger LANGUAGE plpgsql AS $offer$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'job requests are permanent solicitation history'
                    USING ERRCODE = '55000';
            END IF;
            IF ROW(OLD.offer_snapshot, OLD.payment_mode, OLD.offer_version)
               IS NOT DISTINCT FROM
               ROW(NEW.offer_snapshot, NEW.payment_mode, NEW.offer_version) THEN
                RETURN NEW;
            END IF;
            -- No runtime path from "no offer" to "an offer". An offered contract
            -- is created only by the INSERT that solicits the worker; attaching
            -- terms to a row that never carried them would fabricate an
            -- employment agreement nobody was offered.
            IF OLD.offer_snapshot IS NULL
               AND OLD.payment_mode IS NULL
               AND OLD.offer_version IS NULL THEN
                RAISE EXCEPTION
                    'a request without offered terms can never acquire them; '
                    'its provenance is permanently incomplete'
                    USING ERRCODE = '55000';
            END IF;
            RAISE EXCEPTION
                'offered request terms and payment mode are immutable once captured'
                USING ERRCODE = '55000';
        END
        $offer$;
        """
    )
    op.execute(
        "CREATE TRIGGER trg_job_request_offer_immutable "
        "BEFORE UPDATE OR DELETE ON public.job_requests FOR EACH ROW "
        "EXECUTE FUNCTION public.guard_job_request_offer()"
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
    op.execute(
        "DROP TRIGGER IF EXISTS trg_job_request_offer_immutable ON public.job_requests"
    )
    op.execute("DROP FUNCTION IF EXISTS public.guard_job_request_offer()")
    op.drop_index("ix_job_requests_worker_responded_at", table_name="job_requests")
    op.drop_constraint("offer_provenance_complete", "job_requests", type_="check")
    op.drop_constraint("offer_version_positive", "job_requests", type_="check")
    op.drop_constraint("payment_mode_valid", "job_requests", type_="check")
    op.drop_constraint("offer_snapshot_object", "job_requests", type_="check")
    op.drop_column("job_requests", "offer_version")
    op.drop_column("job_requests", "payment_mode")
    op.drop_column("job_requests", "offer_snapshot")
