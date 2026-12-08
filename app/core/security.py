"""Cryptographic primitives shared by auth, OTP, tokens and webhooks.

Prompt 01 item 10. Everything here is a thin, audited wrapper over CPython's
``hashlib``/``hmac``/``secrets`` and ``argon2-cffi``; no custom cryptography.

Rules encoded here:

* **Constant-time comparison** for every secret, token, HMAC and OTP. ``==``
  on a ``str`` leaks length and prefix information through timing.
* **Argon2id** for anything user-chosen. The parameters come from
  ``argon2.PasswordHasher`` defaults, which are maintained upstream; tuning
  them here would silently weaken the hash on the next library upgrade.
* **Malformed hashes never raise out of :func:`verify_password`** - a corrupted
  database row must produce ``False``, not a 500 that tells an attacker the
  stored hash is interesting. The reason is logged at warning level without the
  hash itself.
* **Cryptographically secure randomness only** (``secrets``). Numeric codes are
  uniformly distributed, not ``random.randint``.
* Secrets are never included in ``repr`` or log output; callers pass
  :class:`pydantic.SecretStr` or plain ``str`` and get opaque digests back.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import string
from typing import Final

from argon2 import PasswordHasher
from argon2.exceptions import (
    InvalidHashError,
    VerificationError,
    VerifyMismatchError,
)

from app.core.logging import get_logger

logger = get_logger(__name__)

#: Argon2id parameters are the library defaults (RFC 9106 second option).
#: ``PasswordHasher`` defaults to Argon2id, time_cost=3, memory_cost=65536 KiB
#: and parallelism=4, which is the OWASP-recommended baseline.
_hasher: Final[PasswordHasher] = PasswordHasher()

#: Digits used for OTPs. ``string.digits`` is uniform; no modulo bias.
_DIGITS: Final[str] = string.digits

#: Token alphabets: URL-safe for anything placed in a link, digits for OTPs.
URLSAFE_ALPHABET: Final[str] = string.ascii_letters + string.digits + "-_"

#: Default byte length for opaque tokens (256 bits of entropy).
DEFAULT_TOKEN_BYTES: Final[int] = 32


def sha256_hex(data: str | bytes) -> str:
    """Hex-encoded SHA-256 of ``data``.

    Used for non-secret identity hashing (for example ``ip_hash`` in the audit
    log) where a plain digest is enough and a slow KDF would be wasteful.
    """
    payload = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(payload).hexdigest()


def sha256_bytes(data: str | bytes) -> bytes:
    payload = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(payload).digest()


def hmac_sha256(key: str | bytes, message: str | bytes) -> str:
    """Hex-encoded HMAC-SHA256. Used for signed cursors and webhook digests."""
    key_bytes = key.encode("utf-8") if isinstance(key, str) else key
    message_bytes = message.encode("utf-8") if isinstance(message, str) else message
    return hmac.new(key_bytes, message_bytes, hashlib.sha256).hexdigest()


def hmac_sha256_b64(key: str | bytes, message: str | bytes) -> str:
    """URL-safe base64 HMAC-SHA256 (compact form for opaque cursors)."""
    key_bytes = key.encode("utf-8") if isinstance(key, str) else key
    message_bytes = message.encode("utf-8") if isinstance(message, str) else message
    digest = hmac.new(key_bytes, message_bytes, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def constant_time_compare(candidate: str | bytes, expected: str | bytes) -> bool:
    """Compare two secrets without early exit.

    Returns ``False`` for mismatched types instead of raising, because it is
    called on the authentication path where an exception would be a crash, not
    a denial. ``hmac.compare_digest`` is documented as constant-time for
    same-length inputs; the length mismatch is handled by encoding both to bytes
    of arbitrary length (compare_digest is still constant-time w.r.t. content).
    """
    candidate_bytes = candidate.encode("utf-8") if isinstance(candidate, str) else candidate
    expected_bytes = expected.encode("utf-8") if isinstance(expected, str) else expected
    return hmac.compare_digest(candidate_bytes, expected_bytes)


def generate_token(nbytes: int = DEFAULT_TOKEN_BYTES) -> str:
    """URL-safe opaque token with ``nbytes`` of entropy (default 256 bits)."""
    if nbytes < 16:
        raise ValueError("refusing to generate a token with less than 128 bits of entropy")
    return secrets.token_urlsafe(nbytes)


def generate_numeric_code(digits: int = 6) -> str:
    """Uniformly random numeric code, zero-padded (for OTPs).

    ``secrets.randbelow`` avoids the modulo bias of ``randint(0, 999999)``
    patterns and keeps leading zeros intact.
    """
    if not 4 <= digits <= 10:
        raise ValueError("numeric codes must be between 4 and 10 digits")
    upper = 10**digits
    value = secrets.randbelow(upper)
    return str(value).zfill(digits)


def generate_url_token(length: int = 43) -> str:
    """A single-use link token (email verification, password reset)."""
    return "".join(secrets.choice(URLSAFE_ALPHABET) for _ in range(length))


def hash_password(password: str) -> str:
    """Argon2id hash of ``password``.

    An empty password is rejected rather than hashed: a blank hash in the
    database is indistinguishable from "no password set" and would let a blank
    credential authenticate if a later code path compared naively.
    """
    if not password:
        raise ValueError("refusing to hash an empty password")
    return _hasher.hash(password)


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify ``password`` against ``stored_hash``; ``False`` on any failure.

    Malformed or truncated hashes are a data-integrity problem, not a client
    error: they return ``False`` and log a warning with no hash material, so the
    login path cannot be turned into an oracle by corrupting a row.
    """
    if not password or not stored_hash:
        return False
    try:
        return _hasher.verify(stored_hash, password)
    except VerifyMismatchError:
        return False
    except (VerificationError, InvalidHashError):
        logger.warning("password_hash_unusable", reason="malformed_or_unsupported_hash")
        return False
    except Exception:  # pragma: no cover - argon2 low-level failure
        logger.warning("password_hash_unusable", reason="unexpected_error")
        return False


def needs_rehash(stored_hash: str) -> bool:
    """Whether ``stored_hash`` was produced with weaker parameters than current.

    Called after a successful login so parameters can be upgraded without a
    migration; malformed hashes report ``True`` (they will be replaced).
    """
    try:
        return _hasher.check_needs_rehash(stored_hash)
    except (InvalidHashError, VerificationError):
        return True


def otp_hmac(secret: str, *, phone: str, code: str, purpose: str) -> str:
    """HMAC binding an OTP to its phone and purpose.

    Part M7 requires OTPs to be stored hashed and scoped: binding the digest to
    the phone number and purpose means a stolen digest cannot be replayed for a
    different number or a different flow (login vs password reset).
    """
    return hmac_sha256(secret, f"{purpose}:{phone}:{code}")


def verify_otp_hmac(secret: str, *, phone: str, code: str, purpose: str, digest: str) -> bool:
    """Constant-time verification of :func:`otp_hmac`."""
    return constant_time_compare(otp_hmac(secret, phone=phone, code=code, purpose=purpose), digest)


def mask_phone(phone: str) -> str:
    """Mask a phone number for logs and audit views.

    Keeps the country code and the final two digits (enough for a support agent
    to confirm which number a user means) and masks the middle:
    ``+919876543210`` -> ``+91******10``.
    """
    cleaned = phone.strip()
    if len(cleaned) <= 5:
        return "*" * len(cleaned)
    keep_start = 3 if cleaned.startswith("+") else 1
    return f"{cleaned[:keep_start]}{'*' * (len(cleaned) - keep_start - 2)}{cleaned[-2:]}"
