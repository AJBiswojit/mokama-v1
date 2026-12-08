from __future__ import annotations

import datetime as dt
import uuid

import jwt
import pytest
from app.core.config import AppEnv, Settings
from app.core.errors import Unauthorized
from app.modules.auth.otp import normalize_phone
from app.modules.auth.tokens import decode_access, issue_access


def test_phone_normalization_only_accepts_indian_mobile_numbers() -> None:
    assert normalize_phone("98765 43210") == "+919876543210"
    assert normalize_phone("+91-9876543210") == "+919876543210"
    assert normalize_phone("09876543210") == "+919876543210"
    for invalid in ("1234567890", "+12025550123", "+9198765432100", "+910876543210"):
        with pytest.raises(ValueError):
            normalize_phone(invalid)


def test_access_claims_and_rotating_signing_keys_are_validated() -> None:
    now = dt.datetime(2026, 12, 8, tzinfo=dt.UTC)
    old_key = "o" * 40
    settings = Settings(_env_file=None, app_env=AppEnv.TEST, jwt_secrets=[old_key])
    token = issue_access(
        settings, user_id=uuid.uuid4(), session_id=uuid.uuid4(), roles=["worker"], now=now
    )
    claims = decode_access(settings, token, now=now)
    assert claims["typ"] == "access"
    rotated = Settings(_env_file=None, app_env=AppEnv.TEST, jwt_secrets=["n" * 40, old_key])
    assert decode_access(rotated, token, now=now)["sub"] == claims["sub"]
    with pytest.raises(Unauthorized):
        decode_access(settings, token + "x", now=now)


def test_token_validation_rejects_unknown_key_id_and_wrong_type() -> None:
    now = dt.datetime(2026, 12, 8, tzinfo=dt.UTC)
    settings = Settings(_env_file=None, app_env=AppEnv.TEST, jwt_secrets=["a" * 40])
    claims = {
        "sub": str(uuid.uuid4()),
        "sid": str(uuid.uuid4()),
        "typ": "refresh",
        "iss": "mokama",
        "aud": "mokama-user",
        "iat": int(now.timestamp()),
        "nbf": int(now.timestamp()),
        "exp": int((now + dt.timedelta(minutes=5)).timestamp()),
    }
    unknown = jwt.encode(claims, "a" * 40, algorithm="HS256", headers={"kid": "unknown"})
    with pytest.raises(Unauthorized):
        decode_access(settings, unknown, now=now)
    wrong_type = issue_access(
        settings, user_id=uuid.uuid4(), session_id=uuid.uuid4(), roles=[], now=now
    )
    malformed = jwt.decode(
        wrong_type,
        "a" * 40,
        algorithms=["HS256"],
        audience="mokama-user",
        issuer="mokama",
        options={"verify_exp": False},
    )
    malformed["typ"] = "refresh"
    bad_type = jwt.encode(
        malformed,
        "a" * 40,
        algorithm="HS256",
        headers={"kid": jwt.get_unverified_header(wrong_type)["kid"]},
    )
    with pytest.raises(Unauthorized):
        decode_access(settings, bad_type, now=now)
