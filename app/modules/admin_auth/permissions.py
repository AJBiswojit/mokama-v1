"""One server-side permission map. Unknown roles and permissions deny."""

from app.core.errors import Forbidden

SELF = "security.self"
REVIEW = "review.standard"
RECOVERY = "review.recovery"
ACCOUNTS = "admin.accounts"
SETTINGS = "admin.settings"

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "support": frozenset({SELF}),
    "moderator": frozenset({SELF, REVIEW}),
    "super_admin": frozenset({SELF, REVIEW, RECOVERY, ACCOUNTS, SETTINGS}),
}


def require(role: str, permission: str) -> None:
    if permission not in ROLE_PERMISSIONS.get(role, ()):
        raise Forbidden()
