"""Versioned, purpose-bound authenticated encryption for recoverable identity values."""

from __future__ import annotations

import os
from base64 import urlsafe_b64decode, urlsafe_b64encode

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.errors import ServiceUnavailable
from app.core.security import sha256_hex


class IdentityCipher:
    def __init__(self, keys: list[str]) -> None:
        self._keys = {sha256_hex(key)[:16]: AESGCM(urlsafe_b64decode(key)) for key in keys}

    def encrypt(self, value: str, context: str) -> str:
        if not self._keys:
            raise ServiceUnavailable()
        kid, cipher = next(iter(self._keys.items()))
        nonce = os.urandom(12)
        data = nonce + cipher.encrypt(nonce, value.encode(), context.encode())
        return f"v1.{kid}.{urlsafe_b64encode(data).decode()}"

    def decrypt(self, envelope: str, context: str) -> str:
        try:
            version, kid, payload = envelope.split(".", 2)
            if version != "v1":
                raise ValueError
            data = urlsafe_b64decode(payload)
            return self._keys[kid].decrypt(data[:12], data[12:], context.encode()).decode()
        except (ValueError, KeyError, InvalidTag) as exc:
            raise ServiceUnavailable() from exc
