"""Cryptographic boundaries and route declarations for the administrator domain."""

from __future__ import annotations

import asyncio
import datetime as dt
import threading
from base64 import urlsafe_b64decode, urlsafe_b64encode
from typing import Any

import pyotp
import pytest
from app.core.config import ConfigurationError, Settings
from app.core.errors import Forbidden, ServiceUnavailable, ValidationFailed
from app.core.identity_crypto import IdentityCipher
from app.core.security import generate_token
from app.main import create_app
from app.modules.admin_auth.credentials import HashSlots, accepted_step, validate_password
from app.modules.admin_auth.permissions import ACCOUNTS, RECOVERY, REVIEW, SELF, SETTINGS, require


def key() -> str:
    return urlsafe_b64encode(bytes(range(32))).decode()


def test_encryption_context_rotation_and_invalid_envelope() -> None:
    primary = key()
    secondary = urlsafe_b64encode(bytes(reversed(range(32)))).decode()
    original = IdentityCipher([primary]).encrypt("synthetic", "scope:a")
    version, kid, encoded = original.split(".")
    new = IdentityCipher([secondary, primary]).encrypt("synthetic", "scope:a")
    assert version == "v1" and new.split(".")[1] != kid
    with pytest.raises(ServiceUnavailable):
        IdentityCipher([primary]).decrypt(new, "scope:a")
    raw = bytearray(urlsafe_b64decode(encoded))
    raw[-1] ^= 1
    tampered = f"{version}.{kid}.{urlsafe_b64encode(raw).decode()}"
    assert IdentityCipher([secondary, primary]).decrypt(original, "scope:a") == "synthetic"
    for keys, scope, ciphertext in [
        ([primary], "scope:b", original),
        ([secondary], "scope:a", original),
        ([primary], "scope:a", original.replace("v1", "v2", 1)),
        ([primary], "scope:a", "invalid"),
        ([primary], "scope:a", tampered),
    ]:
        with pytest.raises(ServiceUnavailable):
            IdentityCipher(keys).decrypt(ciphertext, scope)
    with pytest.raises(ServiceUnavailable):
        IdentityCipher([]).encrypt("synthetic", "scope:a")
    with pytest.raises(ConfigurationError):
        Settings(admin_jwt_secrets=[generate_token()])
    jwt = generate_token()
    with pytest.raises(ConfigurationError):
        Settings(admin_jwt_secrets=[jwt], jwt_secrets=[jwt], identity_encryption_keys=[primary])
    with pytest.raises(ConfigurationError):
        Settings(identity_encryption_keys=["invalid"])


@pytest.mark.parametrize("password", ["short", " " * 12, "a" * 257, "123456789012"])
def test_password_policy_rejects_invalid_and_common_passwords(password: str) -> None:
    with pytest.raises(ValidationFailed):
        validate_password(password)


def test_totp_exact_drift_and_durable_replay_marker() -> None:
    secret = pyotp.random_base32()
    otp = pyotp.TOTP(secret)
    now = dt.datetime(2026, 12, 9, tzinfo=dt.UTC)
    for offset in (-1, 0, 1):
        accepted = otp.timecode(now) + offset
        code = otp.at(now, counter_offset=offset)
        assert accepted_step(secret, code, now, None) == accepted
        assert accepted_step(secret, code, now, accepted) is None
    assert accepted_step(secret, "invalid", now, None) is None


async def test_cancelled_request_holds_hash_capacity_until_thread_finishes() -> None:
    policy = HashSlots()
    finishes = threading.Event()
    first_started = asyncio.Event()
    second_started = asyncio.Event()
    third_started = asyncio.Event()
    loop = asyncio.get_running_loop()

    def hash_call(name: str) -> str:
        event = {"first": first_started, "second": second_started, "third": third_started}[name]
        loop.call_soon_threadsafe(event.set)
        if name != "third":
            assert finishes.wait(5)
        return name

    first = asyncio.create_task(policy.run(hash_call, "first"))
    second = asyncio.create_task(policy.run(hash_call, "second"))
    try:
        await asyncio.wait_for(first_started.wait(), 3)
        await asyncio.wait_for(second_started.wait(), 3)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        third = asyncio.create_task(policy.run(hash_call, "third"))
        await asyncio.sleep(0)
        assert not third_started.is_set()
    finally:
        finishes.set()
    assert await asyncio.wait_for(second, 3) == "second"
    assert await asyncio.wait_for(third, 3) == "third"


@pytest.mark.parametrize(
    "role,allowed",
    [
        ("super_admin", {SELF, REVIEW, RECOVERY, ACCOUNTS, SETTINGS}),
        ("moderator", {SELF, REVIEW}),
        ("support", {SELF}),
        ("unknown", set()),
    ],
)
def test_denial_default_permission_matrix(role: str, allowed: set[str]) -> None:
    for permission in {SELF, REVIEW, RECOVERY, ACCOUNTS, SETTINGS, "unregistered"}:
        if permission in allowed:
            require(role, permission)
        else:
            with pytest.raises(Forbidden):
                require(role, permission)


def test_every_admin_openapi_operation_declares_bearer_or_known_challenge() -> None:
    paths: dict[str, Any] = create_app(Settings()).openapi()["paths"]
    public = {"login", "2fa", "2fa/setup", "2fa/confirm", "refresh"}
    prefix = "/api/v1/admin/"
    admin = {
        name.removeprefix(prefix): operations
        for name, operations in paths.items()
        if name.startswith(prefix)
    }
    expected = {f"auth/{name}" for name in public}
    assert expected <= admin.keys() and "settings/{key}" in admin
    assert "admin-users/{target}/mfa-reset" not in admin
    for name, operations in admin.items():
        for operation in operations.values():
            if name not in expected:
                assert {"AdminBearer": []} in operation.get("security", [])
