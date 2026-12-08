"""Redis-backed OTP challenges and the single SMS delivery boundary."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol, cast

import redis.asyncio as redis_asyncio

from app.core.errors import RateLimited, ServiceUnavailable
from app.core.logging import get_logger
from app.core.security import generate_numeric_code
from app.core.uow import assert_no_active_transaction


class OtpSettings(Protocol):
    async def get_fresh(self, key: str) -> int: ...


_PHONE = re.compile(r"^(?:(?:\+?91)|0)?([6-9][0-9]{9})$")
logger = get_logger(__name__)


def normalize_phone(value: str) -> str:
    """Accept Indian national or +91 notation and return canonical E.164."""
    compact = re.sub(r"[\s().-]", "", value)
    match = _PHONE.fullmatch(compact)
    if not match:
        raise ValueError("phone must be a valid Indian mobile number")
    return "+91" + match.group(1)


def _mac(secret: str, *parts: str) -> str:
    # Length-prefix each UTF-8 component: no ambiguous delimiter encoding.
    payload = b"".join(len(part.encode()).to_bytes(4, "big") + part.encode() for part in parts)
    return hmac.new(secret.encode(), b"mokama:otp:v1\0" + payload, hashlib.sha256).hexdigest()


@dataclass(frozen=True, slots=True)
class DeliveryReceipt:
    accepted: bool
    message_id: str | None = None
    ambiguous: bool = False


class OtpSender(Protocol):
    async def send(self, *, phone_e164: str, code: str, purpose: str) -> DeliveryReceipt: ...


# Redis 6.2-compatible Lua. Counters are intentionally never reset on challenge
# replacement; the only stored OTP material is its keyed HMAC.
_ISSUE = r"""
local t=redis.call('TIME'); local now=tonumber(t[1])
local now_ms=now*1000+math.floor(tonumber(t[2])/1000)
local cooldown=tonumber(ARGV[1]); local ttl=tonumber(ARGV[2])
local limits={tonumber(ARGV[3]),tonumber(ARGV[4]),tonumber(ARGV[5])}
local windows={3600000,3600000,86400000}
for i=1,3 do
  redis.call('ZREMRANGEBYSCORE',KEYS[i+2],'-inf',now_ms-windows[i])
  if redis.call('ZCARD',KEYS[i+2]) >= limits[i] then return {0,i} end
end
local last=tonumber(redis.call('GET',KEYS[2]) or '0')
if last>0 and now-last<cooldown then return {-1,cooldown-(now-last)} end
for i=1,3 do
  redis.call('ZADD',KEYS[i+2],now_ms,ARGV[6]..':'..i)
  redis.call('PEXPIRE',KEYS[i+2],windows[i]+1000)
end
redis.call('SET',KEYS[1],ARGV[6],'EX',ttl)
redis.call('SET',KEYS[2],now,'EX',ttl)
redis.call('SET',KEYS[6],ARGV[7],'EX',ttl)
return {1,ttl}
"""

_ACTIVATE = r"""
if redis.call('GET',KEYS[1]) ~= ARGV[1] then return 0 end
local raw=redis.call('GET',KEYS[2]); if not raw then return 0 end
local item=cjson.decode(raw); item.state=ARGV[2]
redis.call('SET',KEYS[2],cjson.encode(item),'KEEPTTL')
return 1
"""

_VERIFY = r"""
if redis.call('GET',KEYS[1]) ~= ARGV[1] then return -1 end
local raw=redis.call('GET',KEYS[2]); if not raw then return -1 end
local item=cjson.decode(raw)
if item.state ~= 'active' then return -1 end
-- Compare every fixed-length hex byte; do not use Lua's early-exit string equality.
local a=item.digest; local b=ARGV[2]
if #a ~= 64 or #b ~= 64 then return -1 end
local diff=0
for i=1,64 do diff=diff+math.abs(string.byte(a,i)-string.byte(b,i)) end
if diff==0 then
  redis.call('DEL',KEYS[1],KEYS[2]); return 1
end
item.attempts=item.attempts+1
if item.attempts >= tonumber(ARGV[3]) then redis.call('DEL',KEYS[1],KEYS[2])
else redis.call('SET',KEYS[2],cjson.encode(item),'KEEPTTL') end
return 0
"""

_CANCEL = r"""
if redis.call('GET',KEYS[1]) == ARGV[1] then redis.call('DEL',KEYS[1],KEYS[2]); return 1 end
return 0
"""


class OtpService:
    def __init__(
        self,
        redis: redis_asyncio.Redis,
        settings_service: OtpSettings,
        sender: OtpSender,
        secret: str,
        namespace: str = "mokama:auth:otp",
        event_recorder: Callable[..., Awaitable[None]] | None = None,
    ):
        self.redis = redis
        self.settings = settings_service
        self.sender = sender
        self.secret = secret
        self.namespace = namespace
        self.event_recorder = event_recorder

    def _key(self, category: str, value: str) -> str:
        opaque = _mac(self.secret, "redis-key", category, value)
        return f"{self.namespace}:{category}:{opaque}"

    async def issue(
        self, *, phone: str, purpose: str, ip: str, device: str, context: str = ""
    ) -> str:
        try:
            phone = normalize_phone(phone)
        except ValueError as exc:
            raise ValueError("invalid_phone") from exc
        purpose = purpose.strip().lower()
        if purpose not in {
            "login",
            "register",
            "pin_reset",
            "phone_change_old",
            "phone_change_new",
        }:
            raise ValueError("invalid_purpose")
        ttl = await self.settings.get_fresh("OTP_TTL_SECONDS")
        cooldown = await self.settings.get_fresh("OTP_RESEND_COOLDOWN_SECONDS")
        phone_cap = await self.settings.get_fresh("OTP_SENDS_PER_HOUR_PER_PHONE")
        ip_cap = await self.settings.get_fresh("OTP_SENDS_PER_HOUR_PER_IP")
        device_cap = await self.settings.get_fresh("OTP_SENDS_PER_DAY_PER_DEVICE")
        challenge = str(uuid.uuid4())
        code = generate_numeric_code(6)
        digest = _mac(self.secret, "challenge", phone, purpose, context, challenge, code)
        pointer = self._key("current", phone + "\0" + purpose + "\0" + context)
        challenge_key = self._key("challenge", challenge)
        cooldown_key = self._key("cooldown", phone + "\0" + purpose)
        keys = [
            pointer,
            cooldown_key,
            self._key("phone-hour", phone),
            self._key("ip-hour", ip),
            self._key("device-day", device),
            challenge_key,
        ]
        try:
            outcome = await cast(Any, self.redis).eval(
                _ISSUE,
                len(keys),
                *keys,
                cooldown,
                ttl,
                phone_cap,
                ip_cap,
                device_cap,
                challenge,
                json.dumps(
                    {"digest": digest, "attempts": 0, "state": "pending", "purpose": purpose}
                ),
            )
        except Exception as exc:
            raise ServiceUnavailable(details={"reason": "otp_state_unavailable"}) from exc
        if int(outcome[0]) == -1:
            raise RateLimited(retry_after=int(outcome[1]), details={"policy": "otp_resend"})
        if int(outcome[0]) == 0:
            raise RateLimited(
                retry_after=3600 if int(outcome[1]) < 3 else 86400,
                details={"policy": "otp_issuance"},
            )
        assert_no_active_transaction("OTP provider call")
        try:
            receipt = await self.sender.send(phone_e164=phone, code=code, purpose=purpose)
        except Exception as exc:
            await self._cancel(pointer, challenge_key, challenge)
            if self.event_recorder is not None:
                try:
                    status = (
                        "delivery_ambiguous" if isinstance(exc, TimeoutError) else "provider_failed"
                    )
                    await self.event_recorder(phone, purpose, status, None, ip)
                except Exception as audit_exc:
                    logger.error("otp_event_persist_failed", error_type=type(audit_exc).__name__)
            raise ServiceUnavailable(details={"reason": "otp_delivery_unavailable"}) from exc
        if not receipt.accepted or receipt.ambiguous:
            # Ambiguous acceptance is not treated as delivery; kill this challenge.
            await self._cancel(pointer, challenge_key, challenge)
            if self.event_recorder is not None:
                try:
                    status = "delivery_ambiguous" if receipt.ambiguous else "provider_failed"
                    await self.event_recorder(phone, purpose, status, receipt.message_id, ip)
                except Exception as audit_exc:
                    logger.error("otp_event_persist_failed", error_type=type(audit_exc).__name__)
            raise ServiceUnavailable(details={"reason": "otp_delivery_unavailable"})
        if self.event_recorder is not None:
            try:
                await self.event_recorder(
                    phone, purpose, "provider_accepted", receipt.message_id, ip
                )
            except Exception as exc:
                await self._cancel(pointer, challenge_key, challenge)
                raise ServiceUnavailable(details={"reason": "otp_audit_unavailable"}) from exc
        try:
            activated = await cast(Any, self.redis).eval(
                _ACTIVATE, 2, pointer, challenge_key, challenge, "active"
            )
        except Exception as exc:
            raise ServiceUnavailable(details={"reason": "otp_state_unavailable"}) from exc
        if not activated:
            raise ServiceUnavailable(details={"reason": "otp_challenge_replaced"})
        return challenge

    async def invalidate(
        self, *, phone: str, purpose: str, challenge: str, context: str = ""
    ) -> None:
        normalized = normalize_phone(phone)
        pointer = self._key("current", normalized + "\0" + purpose + "\0" + context)
        challenge_key = self._key("challenge", challenge)
        await self._cancel(pointer, challenge_key, challenge)

    async def _cancel(self, pointer: str, challenge_key: str, challenge: str) -> None:
        try:
            await cast(Any, self.redis).eval(_CANCEL, 2, pointer, challenge_key, challenge)
        except Exception:
            # Leave pending challenges unusable; never restore an older challenge.
            return

    async def verify(
        self,
        *,
        phone: str,
        purpose: str,
        challenge: str,
        code: str,
        max_attempts: int,
        context: str = "",
    ) -> bool:
        phone = normalize_phone(phone)
        pointer = self._key("current", phone + "\0" + purpose + "\0" + context)
        challenge_key = self._key("challenge", challenge)
        digest = _mac(self.secret, "challenge", phone, purpose, context, challenge, code)
        try:
            result = await cast(Any, self.redis).eval(
                _VERIFY, 2, pointer, challenge_key, challenge, digest, max_attempts
            )
        except Exception as exc:
            raise ServiceUnavailable(details={"reason": "otp_state_unavailable"}) from exc
        return int(result) == 1


__all__ = ["DeliveryReceipt", "OtpSender", "OtpService", "normalize_phone"]
