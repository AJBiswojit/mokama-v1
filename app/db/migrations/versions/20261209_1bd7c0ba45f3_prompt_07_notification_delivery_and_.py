"""Prompt 07 notification delivery and outbox

Revision ID: 1bd7c0ba45f3
Revises: 0008_admin_security
Create Date: 2026-12-09
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "1bd7c0ba45f3"
down_revision: str | None = "0008_admin_security"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Serialize per-user stream positions by locking/updating this counter in the
    # same transaction that creates each notification. This makes sequence order
    # agree with commit order for one user's stream (unlike a global PG sequence).
    op.add_column(
        "users",
        sa.Column("notification_stream_seq", sa.BigInteger(), server_default="0", nullable=False),
    )
    op.add_column("notifications", sa.Column("stream_seq", sa.BigInteger(), nullable=True))
    op.execute(
        """WITH ordered AS (
             SELECT id, user_id,
                    row_number() OVER (PARTITION BY user_id ORDER BY created_at, id) AS seq
             FROM public.notifications
           )
           UPDATE public.notifications n SET stream_seq=o.seq
           FROM ordered o WHERE n.id=o.id"""
    )
    op.execute(
        """UPDATE public.users u SET notification_stream_seq=counts.max_seq
           FROM (SELECT user_id, max(stream_seq) AS max_seq
                 FROM public.notifications GROUP BY user_id) counts
           WHERE counts.user_id=u.id"""
    )
    op.alter_column("notifications", "stream_seq", existing_type=sa.BigInteger(), nullable=False)

    op.add_column("notifications", sa.Column("language", sa.String(length=2), server_default="en", nullable=False))
    op.add_column("notifications", sa.Column("template_version", sa.SmallInteger(), server_default="1", nullable=False))
    op.add_column("notifications", sa.Column("role_context", sa.String(length=16), nullable=True))
    op.add_column("notifications", sa.Column("rendered_title", sa.String(length=240), nullable=True))
    op.add_column("notifications", sa.Column("rendered_body", sa.Text(), nullable=True))

    op.add_column("notification_deliveries", sa.Column("operation_key", sa.String(length=255), nullable=True))
    op.execute(
        "UPDATE public.notification_deliveries SET operation_key='legacy:' || id::text "
        "WHERE operation_key IS NULL"
    )
    op.alter_column("notification_deliveries", "operation_key", existing_type=sa.String(length=255), nullable=False)
    op.add_column("notification_deliveries", sa.Column("provider_name", sa.String(length=64), nullable=True))
    op.add_column("notification_deliveries", sa.Column("outcome", sa.String(length=32), nullable=True))
    op.add_column("notification_deliveries", sa.Column("lease_token", sa.Uuid(), nullable=True))
    op.add_column("notification_deliveries", sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("notification_deliveries", sa.Column("fencing_token", sa.BigInteger(), server_default="0", nullable=False))
    op.add_column("notification_deliveries", sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("notification_deliveries", sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("notification_deliveries", sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("notification_deliveries", sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("notification_deliveries", sa.Column("recipient_binding_hash", sa.String(length=64), nullable=True))

    op.add_column("outbox_events", sa.Column("status", sa.String(length=16), server_default="pending", nullable=False))
    op.execute(
        "UPDATE public.outbox_events SET status='processed' WHERE published_at IS NOT NULL"
    )
    op.add_column("outbox_events", sa.Column("fencing_token", sa.BigInteger(), server_default="0", nullable=False))
    op.add_column("outbox_events", sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True))

    op.create_check_constraint("ck_notifications_stream_seq_positive", "notifications", "stream_seq > 0")
    op.create_check_constraint("ck_notifications_template_version_positive", "notifications", "template_version > 0")
    op.create_check_constraint("ck_notifications_language_valid", "notifications", "language IN ('en', 'hi', 'or')")
    op.create_check_constraint(
        "ck_notifications_role_context_valid", "notifications",
        "role_context IS NULL OR role_context IN ('worker', 'employer')",
    )
    op.create_check_constraint("ck_notification_deliveries_fencing_token_nonnegative", "notification_deliveries", "fencing_token >= 0")
    op.create_check_constraint(
        "ck_notification_deliveries_outcome_valid", "notification_deliveries",
        "outcome IS NULL OR outcome IN ('accepted', 'retryable_failure', 'definitive_failure', "
        "'uncertain', 'confirmed', 'exhausted', 'deferred', 'blocked')",
    )
    op.create_check_constraint("ck_outbox_events_fencing_token_nonnegative", "outbox_events", "fencing_token >= 0")
    op.create_check_constraint("ck_outbox_events_status_valid", "outbox_events", "status IN ('pending', 'processed', 'failed')")

    op.create_unique_constraint("uq_notifications_user_id_stream_seq", "notifications", ["user_id", "stream_seq"])
    op.execute(
        """DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM public.notification_deliveries
            GROUP BY notification_id, channel HAVING count(*) > 1
          ) THEN
            RAISE EXCEPTION 'migration 1bd7c0ba45f3 found duplicate notification/channel deliveries; resolve them without deleting history before retry'
              USING ERRCODE='23505';
          END IF;
        END $$"""
    )
    op.create_unique_constraint("uq_notification_deliveries_notification_id_channel", "notification_deliveries", ["notification_id", "channel"])
    op.create_unique_constraint("uq_notification_deliveries_operation_key", "notification_deliveries", ["operation_key"])
    op.create_index("ix_notifications_user_stream_seq", "notifications", ["user_id", "stream_seq"])
    op.create_index("ix_notification_deliveries_ready", "notification_deliveries", ["status", "next_attempt_at", "lease_expires_at"])
    op.drop_index("ix_outbox_events_unpublished", table_name="outbox_events")
    op.create_index("ix_outbox_events_unpublished", "outbox_events", ["status", "next_attempt_at"])


def downgrade() -> None:
    # New durable notification bodies/stream positions and delivery operation
    # evidence cannot be represented by the legacy schema. Never discard them.
    op.execute(
        """DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM public.notifications)
             OR EXISTS (SELECT 1 FROM public.notification_deliveries)
             OR EXISTS (SELECT 1 FROM public.users WHERE notification_stream_seq <> 0)
             OR EXISTS (SELECT 1 FROM public.outbox_events
                        WHERE status='failed' OR fencing_token <> 0 OR claimed_at IS NOT NULL)
          THEN RAISE EXCEPTION 'downgrade 1bd7c0ba45f3 would lose notification/outbox evidence'
               USING ERRCODE='55000'; END IF;
        END $$"""
    )
    op.drop_index("ix_outbox_events_unpublished", table_name="outbox_events")
    op.create_index("ix_outbox_events_unpublished", "outbox_events", ["published_at", "next_attempt_at"])
    op.drop_index("ix_notification_deliveries_ready", table_name="notification_deliveries")
    op.drop_index("ix_notifications_user_stream_seq", table_name="notifications")
    op.drop_constraint("uq_notification_deliveries_operation_key", "notification_deliveries", type_="unique")
    op.drop_constraint("uq_notification_deliveries_notification_id_channel", "notification_deliveries", type_="unique")
    op.drop_constraint("uq_notifications_user_id_stream_seq", "notifications", type_="unique")
    for name, table in (
        ("ck_outbox_events_status_valid", "outbox_events"),
        ("ck_outbox_events_fencing_token_nonnegative", "outbox_events"),
        ("ck_notification_deliveries_outcome_valid", "notification_deliveries"),
        ("ck_notification_deliveries_fencing_token_nonnegative", "notification_deliveries"),
        ("ck_notifications_role_context_valid", "notifications"),
        ("ck_notifications_language_valid", "notifications"),
        ("ck_notifications_template_version_positive", "notifications"),
        ("ck_notifications_stream_seq_positive", "notifications"),
    ):
        op.drop_constraint(name, table, type_="check")
    for column in ("claimed_at", "fencing_token", "status"):
        op.drop_column("outbox_events", column)
    for column in (
        "recipient_binding_hash", "delivered_at", "accepted_at", "last_attempt_at",
        "next_attempt_at", "fencing_token", "lease_expires_at", "lease_token",
        "outcome", "provider_name", "operation_key",
    ):
        op.drop_column("notification_deliveries", column)
    for column in ("rendered_body", "rendered_title", "role_context", "template_version", "language", "stream_seq"):
        op.drop_column("notifications", column)
    op.drop_column("users", "notification_stream_seq")
