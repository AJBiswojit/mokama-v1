"""One server-side permission map. Unknown roles and permissions deny."""

from app.core.errors import Forbidden

SELF = "security.self"
REVIEW = "review.standard"
RECOVERY = "review.recovery"
ACCOUNTS = "admin.accounts"
SETTINGS = "admin.settings"
PAYMENTS_READ = "payments.read"
PAYMENTS = "payments.manage"
# Prompt 17 disputes (OD-9): support is read-only and masked (no adjudication,
# evidence or payment access); moderators adjudicate below the financial
# threshold; super_admins additionally check at/above it. The service layer
# enforces the threshold/maker-checker split on top of these permissions.
DISPUTES_READ = "disputes.read"
DISPUTES = "disputes.manage"
# Prompt 18 admin console, operations and safety (D-18-A).
JOBS_READ = "jobs.read"
JOBS_FORCE_CLOSE = "jobs.force_close"
USERS_READ = "users.read"
USERS_MODERATE = "users.moderate"
DASHBOARD_READ = "dashboard.read"
RISK_READ = "risk.read"
RISK_MANAGE = "risk.manage"
DATA_REQUESTS_READ = "data_requests.read"
DATA_REQUESTS_MANAGE = "data_requests.manage"
# Prompt 18 completion (D-18-G): user deletion and the audit viewer are
# super_admin-only surfaces (G8), kept as distinct permissions so neither can
# ride on a broader grant.
USERS_DELETE = "users.delete"
AUDIT_READ = "audit.read"
# Prompt 19 §5D: resolving an UNKNOWN AI reservation is an accounting decision, super_admin only.
AI_RECONCILE = "ai.reconcile"

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "support": frozenset(
        {
            SELF,
            PAYMENTS_READ,
            DISPUTES_READ,
            JOBS_READ,
            USERS_READ,
            DASHBOARD_READ,
            RISK_READ,
            DATA_REQUESTS_READ,
        }
    ),
    "moderator": frozenset(
        {
            SELF,
            REVIEW,
            PAYMENTS_READ,
            DISPUTES_READ,
            DISPUTES,
            JOBS_READ,
            JOBS_FORCE_CLOSE,
            USERS_READ,
            USERS_MODERATE,
            DASHBOARD_READ,
            RISK_READ,
            RISK_MANAGE,
            DATA_REQUESTS_READ,
        }
    ),
    "super_admin": frozenset(
        {
            SELF,
            REVIEW,
            RECOVERY,
            ACCOUNTS,
            SETTINGS,
            PAYMENTS_READ,
            PAYMENTS,
            DISPUTES_READ,
            DISPUTES,
            JOBS_READ,
            JOBS_FORCE_CLOSE,
            USERS_READ,
            USERS_MODERATE,
            DASHBOARD_READ,
            RISK_READ,
            RISK_MANAGE,
            DATA_REQUESTS_READ,
            DATA_REQUESTS_MANAGE,
            USERS_DELETE,
            AUDIT_READ,
            AI_RECONCILE,
        }
    ),
}


def require(role: str, permission: str) -> None:
    if permission not in ROLE_PERMISSIONS.get(role, ()):
        raise Forbidden()
