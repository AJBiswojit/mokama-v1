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

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "support": frozenset({SELF, PAYMENTS_READ, DISPUTES_READ}),
    "moderator": frozenset({SELF, REVIEW, PAYMENTS_READ, DISPUTES_READ, DISPUTES}),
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
        }
    ),
}


def require(role: str, permission: str) -> None:
    if permission not in ROLE_PERMISSIONS.get(role, ()):
        raise Forbidden()
