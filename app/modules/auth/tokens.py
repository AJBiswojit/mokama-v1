"""Access JWT and refresh-token primitives built on the existing security module."""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from typing import Any

import jwt
from jwt import InvalidTokenError

from app.core.config import Settings
from app.core.errors import ServiceUnavailable, Unauthorized
from app.core.security import generate_token

ALGORITHM = "HS256"
ISSUER = "mokama"
AUDIENCE = "mokama-user"


def _key_id(secret: str) -> str:
    """Stable non-secret key identifier so configured key rotation keeps old tokens verifiable."""
    return hashlib.sha256(secret.encode()).hexdigest()[:16]


def issue_access(
    settings: Settings,
    *,
    user_id: uuid.UUID,
    session_id: uuid.UUID,
    roles: list[str],
    now: dt.datetime,
) -> str:
    return issue_domain_access(
        settings.jwt_secrets,
        user_id,
        session_id,
        now,
        ISSUER,
        AUDIENCE,
        "access",
        settings.access_ttl_seconds,
        roles,
    )


def issue_domain_access(
    keys: list[str],
    subject: uuid.UUID,
    session_id: uuid.UUID,
    now: dt.datetime,
    issuer: str,
    audience: str,
    purpose: str,
    ttl: int,
    roles: list[str] | None = None,
) -> str:
    if not keys:
        raise ServiceUnavailable(details={"reason": "jwt_signing_keys_unavailable"})
    kid = _key_id(keys[0])
    return jwt.encode(
        {
            "sub": str(subject),
            "sid": str(session_id),
            **({"roles": roles} if roles is not None else {}),
            "typ": purpose,
            "iss": issuer,
            "aud": audience,
            "iat": int(now.timestamp()),
            "nbf": int(now.timestamp()),
            "exp": int((now + dt.timedelta(seconds=ttl)).timestamp()),
        },
        keys[0],
        algorithm=ALGORITHM,
        headers={"kid": kid, "typ": "JWT"},
    )


def decode_access(settings: Settings, token: str, *, now: dt.datetime) -> dict[str, Any]:
    return decode_domain_access(settings.jwt_secrets, token, now, ISSUER, AUDIENCE, "access")


def decode_domain_access(
    keys: list[str],
    token: str,
    now: dt.datetime,
    issuer: str,
    audience: str,
    purpose: str,
) -> dict[str, Any]:
    try:
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if header.get("alg") != ALGORITHM or not isinstance(kid, str):
            raise InvalidTokenError("invalid key metadata")
        if not keys:
            raise InvalidTokenError("missing keys")
        matched_keys = [key for key in keys if _key_id(key) == kid]
        if len(matched_keys) != 1:
            raise InvalidTokenError("unknown or ambiguous key id")
        claims = jwt.decode(
            token,
            matched_keys[0],
            algorithms=[ALGORITHM],
            issuer=issuer,
            audience=audience,
            options={
                "require": ["sub", "sid", "typ", "iss", "aud", "iat", "nbf", "exp"],
                # The injected Clock is the authoritative time source for this service.
                "verify_exp": False,
                "verify_iat": False,
                "verify_nbf": False,
            },
            leeway=0,
        )
        if claims.get("typ") != purpose or claims.get("aud") != audience:
            raise InvalidTokenError("wrong token type")
        # Explicitly reject future issued-at and not-before even if library options change.
        if any(type(claims[name]) is not int for name in ("iat", "nbf", "exp")):
            raise InvalidTokenError("invalid time claims")
        current = int(now.timestamp())
        if int(claims["iat"]) > current or int(claims["nbf"]) > current:
            raise InvalidTokenError("token is not yet valid")
        if int(claims["exp"]) <= current:
            raise InvalidTokenError("token has expired")
        uuid.UUID(str(claims["sub"]))
        uuid.UUID(str(claims["sid"]))
        return claims
    except (InvalidTokenError, KeyError, TypeError, ValueError) as exc:
        raise Unauthorized(details={"reason": "invalid_access_token"}) from exc


def new_refresh_token() -> str:
    return generate_token(32)


__all__ = ["AUDIENCE", "ISSUER", "decode_access", "issue_access", "new_refresh_token"]
