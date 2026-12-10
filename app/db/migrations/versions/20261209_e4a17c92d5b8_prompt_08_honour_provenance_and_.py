"""Prompt 08 honour provenance and reversal identity

Adds the approved forward columns to ``honour_events``: ``assignment_id`` for
assignment-scoped business identity (Part M M2 "assignment_id to relevant
events"), ``reverses_event_id`` for forward-compensation corrections and
``appeal_id`` for the authorised appeal behind a correction. All columns are
nullable: no historical Honour event is fabricated or rewritten.

Integrity added with them:

* ``reversal_same_subject`` — a correction may only reverse an event of the
  same user and role (composite FK on ``(id, user_id, role)``).
* ``appeal_for_reversed_event`` — a correction carrying an appeal must reverse
  the very event that appeal is about (composite FK on
  ``(id, honour_event_id)``).
* ``uq_honour_events_reverses_once`` — at most one reversal per original event.
* ``ck_honour_events_one_optional_scope`` widened to include ``assignment_id``.
* A deferred constraint trigger keeps assignment references aligned with the
  event role (worker events reference the assignment's worker, employer events
  its employer). This is the "equivalent justified integrity protection" for a
  polymorphic party link that a plain foreign key cannot express.

Downgrade refuses while any populated provenance or correction data would be
lost (Prompt 03 D-03-04 convention).

Revision ID: e4a17c92d5b8
Revises: 1bd7c0ba45f3
Create Date: 2026-12-09
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e4a17c92d5b8"
down_revision: str | None = "1bd7c0ba45f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "honour_events",
        sa.Column("assignment_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "honour_events",
        sa.Column("reverses_event_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "honour_events",
        sa.Column("appeal_id", sa.Uuid(), nullable=True),
    )

    op.create_foreign_key(
        op.f("fk_honour_events_assignment_id_booking_assignments"),
        "honour_events",
        "booking_assignments",
        ["assignment_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        op.f("fk_honour_events_reverses_event_id_honour_events"),
        "honour_events",
        "honour_events",
        ["reverses_event_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        op.f("fk_honour_events_appeal_id_honour_appeals"),
        "honour_events",
        "honour_appeals",
        ["appeal_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    # Composite FK targets and subject/role binding for corrections.
    op.create_unique_constraint(
        op.f("uq_honour_events_id_user_id_role"),
        "honour_events",
        ["id", "user_id", "role"],
    )
    op.create_foreign_key(
        op.f("reversal_same_subject"),
        "honour_events",
        "honour_events",
        ["reverses_event_id", "user_id", "role"],
        ["id", "user_id", "role"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        op.f("appeal_for_reversed_event"),
        "honour_events",
        "honour_appeals",
        ["appeal_id", "reverses_event_id"],
        ["id", "honour_event_id"],
        ondelete="RESTRICT",
    )

    op.create_index(
        "uq_honour_events_reverses_once",
        "honour_events",
        ["reverses_event_id"],
        unique=True,
        postgresql_where=sa.text("reverses_event_id IS NOT NULL"),
    )
    op.create_index("ix_honour_events_assignment", "honour_events", ["assignment_id"])
    op.create_index("ix_honour_events_appeal", "honour_events", ["appeal_id"])

    # One scope axis per event: job, dispute or assignment reference.
    op.drop_constraint(
        op.f("ck_honour_events_one_optional_scope"), "honour_events", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_honour_events_one_optional_scope"),
        "honour_events",
        "num_nonnulls(job_id, dispute_id, assignment_id) <= 1",
    )

    # Assignment party consistency for the polymorphic worker/employer link.
    # Deferred until commit so a producer may insert its assignment and its
    # honour event in the same transaction.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.honour_event_assignment_party() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.assignment_id IS NOT NULL THEN
            IF NEW.role = 'worker' THEN
              IF NOT EXISTS (
                SELECT 1 FROM public.booking_assignments b
                WHERE b.id = NEW.assignment_id AND b.worker_id = NEW.user_id
              ) THEN
                RAISE EXCEPTION 'honour event assignment does not match worker subject';
              END IF;
            ELSIF NEW.role = 'employer' THEN
              IF NOT EXISTS (
                SELECT 1 FROM public.booking_assignments b
                WHERE b.id = NEW.assignment_id AND b.employer_id = NEW.user_id
              ) THEN
                RAISE EXCEPTION 'honour event assignment does not match employer subject';
              END IF;
            ELSE
              RAISE EXCEPTION 'honour event role is not valid for an assignment scope';
            END IF;
          END IF;
          RETURN NEW;
        END $$"""
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER trg_honour_events_assignment_party
        AFTER INSERT ON public.honour_events
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION public.honour_event_assignment_party()"""
    )


def downgrade() -> None:
    # Refuse rather than discard populated provenance or correction data.
    populated = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT count(*) FROM public.honour_events "
                "WHERE assignment_id IS NOT NULL OR reverses_event_id IS NOT NULL "
                "OR appeal_id IS NOT NULL"
            )
        )
        .scalar()
    )
    if populated:
        raise RuntimeError(
            "downgrade refused: honour_events carries "
            f"{populated} populated provenance/correction rows that would be lost"
        )

    op.execute("DROP TRIGGER IF EXISTS trg_honour_events_assignment_party ON public.honour_events")
    op.execute("DROP FUNCTION IF EXISTS public.honour_event_assignment_party()")

    op.drop_constraint(
        op.f("ck_honour_events_one_optional_scope"), "honour_events", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_honour_events_one_optional_scope"),
        "honour_events",
        "num_nonnulls(job_id, dispute_id) <= 1",
    )

    op.drop_index("ix_honour_events_appeal", table_name="honour_events")
    op.drop_index("ix_honour_events_assignment", table_name="honour_events")
    op.drop_index("uq_honour_events_reverses_once", table_name="honour_events")

    op.drop_constraint(op.f("appeal_for_reversed_event"), "honour_events", type_="foreignkey")
    op.drop_constraint(op.f("reversal_same_subject"), "honour_events", type_="foreignkey")
    op.drop_constraint(op.f("uq_honour_events_id_user_id_role"), "honour_events", type_="unique")

    op.drop_constraint(
        op.f("fk_honour_events_appeal_id_honour_appeals"), "honour_events", type_="foreignkey"
    )
    op.drop_constraint(
        op.f("fk_honour_events_reverses_event_id_honour_events"),
        "honour_events",
        type_="foreignkey",
    )
    op.drop_constraint(
        op.f("fk_honour_events_assignment_id_booking_assignments"),
        "honour_events",
        type_="foreignkey",
    )

    op.drop_column("honour_events", "appeal_id")
    op.drop_column("honour_events", "reverses_event_id")
    op.drop_column("honour_events", "assignment_id")
