"""Prompt 06: administrator credentials, review bindings, and narrow settings writer."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0008_admin_security"
down_revision = "0007_profiles_verification"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table, columns in {
        "admin_users": [
            sa.Column("last_totp_step", sa.Integer),
            sa.Column("challenges", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
            sa.Column("bootstrap_hash", sa.String(64)),
            sa.Column("bootstrap_expires_at", sa.DateTime(timezone=True)),
            sa.Column("linked_user_id", sa.Uuid),
            sa.Column("review_identity_attested", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("credential_generation", sa.Integer, nullable=False, server_default="0"),
        ],
        "admin_sessions": [sa.Column("recent_totp_at", sa.DateTime(timezone=True))],
        "admin_action_approvals": [
            sa.Column("executed_by", sa.Uuid), sa.Column("executed_at", sa.DateTime(timezone=True))
        ],
        "profile_change_requests": [sa.Column("baseline_hash", sa.String(64))],
        "phone_change_requests": [
            sa.Column("recovery_path", sa.String(24)), sa.Column("old_identity_hash", sa.String(64)),
            sa.Column("encrypted_explanation", sa.Text), sa.Column("encrypted_decision_reason", sa.Text),
            sa.Column("decision_code", sa.String(48)), sa.Column("review_evidence_ids", JSONB),
        ],
    }.items():
        for column in columns:
            op.add_column(table, column)
    op.create_foreign_key(op.f("fk_admin_users_linked_user_id_users"), "admin_users", "users",
                          ["linked_user_id"], ["id"], ondelete="RESTRICT")
    op.create_unique_constraint(op.f("uq_admin_users_linked_user_id"), "admin_users", ["linked_user_id"])
    op.create_foreign_key(op.f("fk_admin_action_approvals_executed_by_admin_users"),
                          "admin_action_approvals", "admin_users", ["executed_by"], ["id"],
                          ondelete="RESTRICT")
    op.execute("REVOKE INSERT, UPDATE, DELETE ON public.admin_users FROM mokama_app")
    op.execute("""GRANT INSERT (id,email,full_name,password_hash,role,bootstrap_hash,bootstrap_expires_at),
        UPDATE (full_name,password_hash,role,status,totp_secret_encrypted,totp_enabled,backup_codes_hash,
                failed_login_count,locked_until,last_login_at,last_totp_step,challenges,bootstrap_hash,
                bootstrap_expires_at,credential_generation,updated_at)
        ON public.admin_users TO mokama_app""")
    op.execute("REVOKE DELETE ON public.admin_action_approvals FROM mokama_app")
    op.execute("""CREATE FUNCTION public.guard_admin_approval() RETURNS trigger LANGUAGE plpgsql
        SET search_path = pg_catalog AS $$ BEGIN
        IF (NEW.operation_type,NEW.target_type,NEW.target_id,NEW.amount_paise,NEW.maker_admin_id,
            NEW.expires_at,NEW.reason,NEW.request_hash,NEW.approved_payload)
           IS DISTINCT FROM
           (OLD.operation_type,OLD.target_type,OLD.target_id,OLD.amount_paise,OLD.maker_admin_id,
            OLD.expires_at,OLD.reason,OLD.request_hash,OLD.approved_payload)
           OR NOT ((OLD.state='pending' AND NEW.state IN ('approved','rejected','expired'))
                   OR (OLD.state='approved' AND NEW.state IN ('executed','expired')))
           OR (OLD.checker_admin_id IS NOT NULL AND OLD.checker_admin_id IS DISTINCT FROM NEW.checker_admin_id)
           OR (NEW.state IN ('approved','executed') AND NEW.checker_admin_id IS NULL)
           OR (NEW.state='executed' AND (NEW.executed_by IS NULL OR NEW.executed_at IS NULL)) THEN
            RAISE EXCEPTION 'invalid administrator approval transition' USING ERRCODE='23514';
        END IF;
        RETURN NEW; END $$""")
    op.execute("CREATE TRIGGER guard_admin_approval BEFORE UPDATE ON public.admin_action_approvals "
               "FOR EACH ROW EXECUTE FUNCTION public.guard_admin_approval()")

    op.execute("""DO $$ BEGIN
        IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='mokama_settings_writer') THEN
          CREATE ROLE mokama_settings_writer NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB
            NOCREATEROLE NOREPLICATION NOBYPASSRLS;
        END IF;
        IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='mokama_settings_writer' AND
              (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolinherit OR rolreplication OR rolbypassrls))
           OR EXISTS (SELECT FROM pg_catalog.pg_auth_members m
              JOIN pg_catalog.pg_roles r ON r.oid=m.member WHERE r.rolname='mokama_settings_writer')
        THEN RAISE EXCEPTION 'invalid settings function owner'; END IF;
        END $$""")
    op.execute("GRANT USAGE ON SCHEMA public TO mokama_settings_writer")
    op.execute("""GRANT SELECT(id, role, status, totp_enabled) ON public.admin_users
                  TO mokama_settings_writer""")
    op.execute("""GRANT SELECT(id,admin_id,revoked_at,rotated_at,expires_at,last_activity_at,recent_totp_at)
                  ON public.admin_sessions TO mokama_settings_writer""")
    op.execute("""GRANT SELECT(id,key,value), UPDATE(value,updated_by,updated_at)
                  ON public.settings TO mokama_settings_writer""")
    op.execute("""GRANT INSERT(actor_type,actor_id,action,entity_type,entity_id,before,after,reason,
                               request_id,created_at) ON public.audit_log TO mokama_settings_writer""")
    op.execute("""CREATE FUNCTION public.admin_write_setting(p_session uuid, p_key text,
                   p_value jsonb, p_reason text, p_request_id text)
        RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE actor uuid; target uuid; old_value jsonb; ts timestamptz := statement_timestamp();
        BEGIN
          SELECT a.id INTO actor FROM public.admin_users a JOIN public.admin_sessions s ON s.admin_id=a.id
          WHERE s.id=p_session AND s.revoked_at IS NULL AND s.rotated_at IS NULL AND s.expires_at > ts
            AND s.last_activity_at > ts - interval '30 minutes'
            AND s.recent_totp_at <= ts AND s.recent_totp_at > ts - interval '5 minutes'
            AND a.role='super_admin' AND a.status='active' AND a.totp_enabled;
          IF actor IS NULL THEN RAISE EXCEPTION 'unauthorized settings write' USING ERRCODE='42501'; END IF;
          IF p_key IS DISTINCT FROM 'REQUEST_TTL_SECONDS' OR p_value IS NULL
             OR jsonb_typeof(p_value) <> 'number' OR p_value::text !~ '^[0-9]{1,6}$'
             OR p_reason IS NULL OR p_reason !~ '^[a-z][a-z0-9_]{2,47}$'
             OR (p_request_id IS NOT NULL AND length(p_request_id) > 128) THEN
             RAISE EXCEPTION 'setting not editable or invalid value' USING ERRCODE='22023';
          END IF;
          IF p_value::text::integer NOT BETWEEN 60 AND 604800 THEN
             RAISE EXCEPTION 'setting outside allowed range' USING ERRCODE='22023'; END IF;
          SELECT id,value INTO target,old_value FROM public.settings WHERE key=p_key FOR UPDATE;
          IF target IS NULL THEN RETURN false; END IF;
          UPDATE public.settings SET value=p_value, updated_by=actor, updated_at=ts WHERE id=target;
          INSERT INTO public.audit_log(actor_type,actor_id,action,entity_type,entity_id,before,after,
                                        reason,request_id,created_at)
          VALUES ('admin',actor,'admin.settings_update','setting',target,
                  jsonb_build_object('key',p_key,'value',old_value),
                  jsonb_build_object('key',p_key,'value',p_value),p_reason,p_request_id,ts);
          RETURN true;
        END $$""")
    op.execute("REVOKE ALL ON FUNCTION public.admin_write_setting(uuid,text,jsonb,text,text) FROM PUBLIC")
    op.execute("ALTER FUNCTION public.admin_write_setting(uuid,text,jsonb,text,text) OWNER TO mokama_settings_writer")
    op.execute("GRANT EXECUTE ON FUNCTION public.admin_write_setting(uuid,text,jsonb,text,text) TO mokama_app")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
       IF EXISTS (SELECT 1 FROM public.admin_users WHERE totp_enabled OR bootstrap_hash IS NOT NULL
                   OR linked_user_id IS NOT NULL OR review_identity_attested OR challenges <> '{}'::jsonb)
          OR EXISTS (SELECT 1 FROM public.profile_change_requests WHERE baseline_hash IS NOT NULL)
          OR EXISTS (SELECT 1 FROM public.admin_action_approvals)
          OR EXISTS (SELECT 1 FROM public.phone_change_requests WHERE recovery_path IS NOT NULL)
       THEN RAISE EXCEPTION 'downgrade 0008 would lose security state' USING ERRCODE='55000'; END IF;
       END $$""")
    op.execute("DROP FUNCTION public.admin_write_setting(uuid,text,jsonb,text,text)")
    op.execute("REVOKE ALL PRIVILEGES ON public.admin_users, public.admin_sessions, public.settings, public.audit_log FROM mokama_settings_writer")
    op.execute("""REVOKE SELECT(id, role, status, totp_enabled) ON public.admin_users FROM mokama_settings_writer""")
    op.execute("""REVOKE SELECT(id,admin_id,revoked_at,rotated_at,expires_at,last_activity_at,recent_totp_at)
                  ON public.admin_sessions FROM mokama_settings_writer""")
    op.execute("REVOKE SELECT(id,key,value), UPDATE(value,updated_by,updated_at) ON public.settings FROM mokama_settings_writer")
    op.execute("""REVOKE INSERT(actor_type,actor_id,action,entity_type,entity_id,before,after,reason,
                               request_id,created_at) ON public.audit_log FROM mokama_settings_writer""")
    op.execute("REVOKE USAGE ON SCHEMA public FROM mokama_settings_writer")
    op.execute("DROP TRIGGER guard_admin_approval ON public.admin_action_approvals")
    op.execute("DROP FUNCTION public.guard_admin_approval()")
    op.execute("GRANT INSERT, UPDATE, DELETE ON public.admin_users, public.admin_action_approvals TO mokama_app")
    op.drop_constraint(op.f("fk_admin_action_approvals_executed_by_admin_users"), "admin_action_approvals", type_="foreignkey")
    op.drop_constraint(op.f("uq_admin_users_linked_user_id"), "admin_users", type_="unique")
    op.drop_constraint(op.f("fk_admin_users_linked_user_id_users"), "admin_users", type_="foreignkey")
    for table, columns in {
        "admin_users": ("last_totp_step", "challenges", "bootstrap_hash", "bootstrap_expires_at",
                        "linked_user_id", "review_identity_attested", "credential_generation"),
        "admin_sessions": ("recent_totp_at",),
        "admin_action_approvals": ("executed_by", "executed_at"),
        "profile_change_requests": ("baseline_hash",),
        "phone_change_requests": ("recovery_path", "old_identity_hash", "decision_code", "review_evidence_ids",
                                  "encrypted_explanation", "encrypted_decision_reason"),
    }.items():
        for column in columns:
            op.drop_column(table, column)
