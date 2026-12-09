"""Administrator credential policy, backed by the shared security primitives."""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import Callable
from functools import lru_cache
from importlib.resources import files
from typing import TypeVar

import pyotp

from app.core.errors import ValidationFailed
from app.core.security import constant_time_compare, sha256_hex

T = TypeVar("T")
DUMMY_HASH = (
    "$argon2id$v=19$m=65536,t=3,p=4$eaq0sFW7jDZ5Yd6qwtMQ6g"
    "$uZGO6yAymM0vp//M2EgBtUloqjeXYwMe7c2nU6JKo1s"
)


class HashSlots:
    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(2)
        self._running: set[asyncio.Task[object]] = set()

    async def run(self, operation: Callable[..., T], *args: str) -> T:
        await self._slots.acquire()

        async def bounded() -> T:
            try:
                return await asyncio.to_thread(operation, *args)
            finally:
                self._slots.release()

        def finish(future: asyncio.Task[T]) -> None:
            self._running.discard(future)
            if not future.cancelled():
                future.exception()

        job = asyncio.create_task(bounded())
        self._running.add(job)
        job.add_done_callback(finish)
        return await asyncio.shield(job)


@lru_cache(maxsize=1)
def _common() -> frozenset[str]:
    return frozenset(
        files(__package__ or "app.modules.admin_auth")
        .joinpath("common_passwords.sha256")
        .read_text()
        .split()
    )


def validate_password(password: str) -> None:
    if (
        not 12 <= len(password) <= 256
        or not password.strip()
        or sha256_hex(password.casefold()) in _common()
    ):
        raise ValidationFailed(details={"reason": "administrator_password_policy"})


def accepted_step(secret: str, code: str, now: dt.datetime, last: int | None) -> int | None:
    totp = pyotp.TOTP(secret)
    step = totp.timecode(now)
    matches = [
        candidate
        for candidate in (step - 1, step, step + 1)
        if candidate >= 0 and constant_time_compare(totp.generate_otp(candidate), code)
    ]
    # Never return an older step after a later one was accepted, even within the drift window.
    return max(matches) if matches and (last is None or max(matches) > last) else None
