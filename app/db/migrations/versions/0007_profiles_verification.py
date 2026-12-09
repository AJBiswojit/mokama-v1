"""Prompt 05: provenance, immutable file lifecycle and owner-scoped recovery evidence.

Revision ID: 0007_profiles_verification
Revises: 0006_auth_sessions
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_profiles_verification"
down_revision: str | None = "0006_auth_sessions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "adult_eligibility_status", sa.String(32), nullable=False, server_default="unknown"
        ),
    )
    op.add_column("users", sa.Column("adult_eligibility_updated_at", sa.DateTime(timezone=True)))
    op.execute(
        "UPDATE users SET adult_eligibility_status = 'independently_verified', "
        "adult_eligibility_updated_at = adult_verified_at "
        "WHERE adult_verified_at IS NOT NULL"
    )
    op.create_check_constraint(
        op.f("ck_users_adult_eligibility_status_valid"),
        "users",
        "adult_eligibility_status IN ('unknown', 'self_declared', 'independently_verified')",
    )
    op.add_column("consents", sa.Column("content_sha256", sa.String(64)))
    for name, column in (
        ("staging_storage_key", sa.String(512)),
        ("sanitized_storage_key", sa.String(512)),
        ("upload_expires_at", sa.DateTime(timezone=True)),
        ("scan_completed_at", sa.DateTime(timezone=True)),
        ("scan_engine", sa.String(64)),
        ("scan_sha256", sa.String(64)),
        ("storage_version_id", sa.String(256)),
    ):
        op.add_column("files", sa.Column(name, column))
    op.create_unique_constraint(
        op.f("uq_files_staging_storage_key"), "files", ["staging_storage_key"]
    )
    op.create_unique_constraint(
        op.f("uq_files_sanitized_storage_key"), "files", ["sanitized_storage_key"]
    )
    op.drop_constraint(op.f("ck_files_scanned_status_valid"), "files", type_="check")
    op.create_check_constraint(
        op.f("ck_files_scanned_status_valid"),
        "files",
        "scanned_status IN ('pending', 'quarantined', 'clean', 'rejected', 'skipped')",
    )
    op.drop_constraint(op.f("ck_files_purpose_valid"), "files", type_="check")
    op.create_check_constraint(
        op.f("ck_files_purpose_valid"),
        "files",
        "purpose IN ('profile_photo', 'id_document', 'labour_card', "
        "'dispute_evidence', 'gst_doc', 'recovery_evidence')",
    )
    op.create_unique_constraint(
        op.f("uq_phone_change_requests_id_user_id"), "phone_change_requests", ["id", "user_id"]
    )
    op.add_column("files", sa.Column("recovery_request_id", sa.UUID(), nullable=True))
    op.create_foreign_key(
        op.f("fk_files_recovery_request_owner"),
        "files",
        "phone_change_requests",
        ["recovery_request_id", "owner_user_id"],
        ["id", "user_id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        op.f("fk_verification_documents_file_owner"),
        "verification_documents",
        "files",
        ["file_id", "user_id"],
        ["id", "owner_user_id"],
        ondelete="RESTRICT",
    )
    op.create_table(
        "recovery_evidence",
        sa.Column("id", sa.UUID(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("request_id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("file_id", sa.UUID(), nullable=False),
        sa.Column("doc_type", sa.String(32), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["request_id", "user_id"],
            ["phone_change_requests.id", "phone_change_requests.user_id"],
            name=op.f("fk_recovery_evidence_request_owner"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["file_id", "user_id"],
            ["files.id", "files.owner_user_id"],
            name=op.f("fk_recovery_evidence_file_owner"),
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "request_id", "file_id", name=op.f("uq_recovery_evidence_request_id_file_id")
        ),
    )
    # The runtime role does not own migrations; grant only CRUD on the narrow new table.
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.recovery_evidence TO mokama_app"
    )


def downgrade() -> None:
    # Refuse destructive downgrade when newer rows hold incompatible evidence.
    op.execute(
        "DO $guard$ BEGIN IF EXISTS (SELECT 1 FROM recovery_evidence) "
        "OR EXISTS (SELECT 1 FROM users WHERE adult_eligibility_status <> 'unknown' "
        "AND adult_verified_at IS NULL) "
        "OR EXISTS (SELECT 1 FROM consents WHERE content_sha256 IS NOT NULL) "
        "OR EXISTS (SELECT 1 FROM files WHERE staging_storage_key IS NOT NULL "
        "OR recovery_request_id IS NOT NULL OR sanitized_storage_key IS NOT NULL "
        "OR upload_expires_at IS NOT NULL OR scan_completed_at IS NOT NULL "
        "OR scan_engine IS NOT NULL OR scan_sha256 IS NOT NULL "
        "OR storage_version_id IS NOT NULL "
        "OR scanned_status = 'skipped' OR purpose = 'recovery_evidence') "
        "THEN RAISE EXCEPTION '0007 downgrade would discard evidence' "
        "USING ERRCODE = '55000'; END IF; END $guard$;"
    )
    op.drop_table("recovery_evidence")
    op.drop_constraint(
        op.f("fk_verification_documents_file_owner"), "verification_documents", type_="foreignkey"
    )
    op.drop_constraint(op.f("fk_files_recovery_request_owner"), "files", type_="foreignkey")
    op.drop_column("files", "recovery_request_id")
    op.drop_constraint(
        op.f("uq_phone_change_requests_id_user_id"), "phone_change_requests", type_="unique"
    )
    op.drop_constraint(op.f("ck_files_purpose_valid"), "files", type_="check")
    op.create_check_constraint(
        op.f("ck_files_purpose_valid"),
        "files",
        "purpose IN ('profile_photo', 'id_document', 'labour_card', 'dispute_evidence', 'gst_doc')",
    )
    op.drop_constraint(op.f("ck_files_scanned_status_valid"), "files", type_="check")
    op.create_check_constraint(
        op.f("ck_files_scanned_status_valid"),
        "files",
        "scanned_status IN ('pending', 'quarantined', 'clean', 'rejected')",
    )
    op.drop_constraint(op.f("uq_files_sanitized_storage_key"), "files", type_="unique")
    op.drop_constraint(op.f("uq_files_staging_storage_key"), "files", type_="unique")
    for name in (
        "storage_version_id",
        "scan_sha256",
        "scan_engine",
        "scan_completed_at",
        "upload_expires_at",
        "sanitized_storage_key",
        "staging_storage_key",
    ):
        op.drop_column("files", name)
    op.drop_column("consents", "content_sha256")
    op.drop_constraint(op.f("ck_users_adult_eligibility_status_valid"), "users", type_="check")
    op.drop_column("users", "adult_eligibility_updated_at")
    op.drop_column("users", "adult_eligibility_status")
