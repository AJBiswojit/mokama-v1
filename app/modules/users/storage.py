"""Private object boundary; no network or filesystem side effect inside a UoW.

Only staging keys receive upload grants. Final keys are new random identities and
never receive write grants, so an old presigned PUT cannot replace a scan result.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import os
import pathlib
import secrets
import uuid
from typing import Protocol

from app.core.config import Settings, StorageBackend
from app.core.errors import Conflict, ServiceUnavailable, Unauthorized, ValidationFailed
from app.core.uow import assert_no_active_transaction


class Storage(Protocol):
    async def upload_url(
        self, file_id: uuid.UUID, key: str, expires: int, size: int, content_type: str
    ) -> str: ...
    async def read(self, key: str, limit: int, version: str | None = None) -> bytes: ...
    async def put_final(self, key: str, content: bytes) -> str | None: ...
    async def delete_final(self, key: str) -> None: ...
    async def download_url(
        self, file_id: uuid.UUID, key: str, expires: int, version: str | None = None
    ) -> str: ...


def signed(secret: str, scope: str, file_id: uuid.UUID, deadline: int) -> str:
    message = f"{scope}:{file_id}:{deadline}".encode()
    return f"{deadline}.{hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()}"


def check_signature(secret: str, scope: str, file_id: uuid.UUID, token: str, now: int) -> None:
    try:
        timestamp, _ = token.split(".", 1)
        deadline = int(timestamp)
        if now > deadline or not hmac.compare_digest(
            signed(secret, scope, file_id, deadline), token
        ):
            raise ValueError("invalid")
    except (ValueError, TypeError) as exc:
        raise Unauthorized(details={"reason": "invalid_file_capability"}) from exc


class LocalStorage:
    """Private dev/test filesystem: fixed root, random basename, no symlink traversal."""

    def __init__(self, secret: str, root: pathlib.Path):
        self.secret, self.root = secret, root
        # Open every ancestor without following links, including an existing
        # .local parent. mkdir(parents=True) and chmod(path) would follow links.
        fd = self._directory_fd()
        try:
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)

    def _directory_fd(self, category: str | None = None) -> int:
        parts = self.root.parts
        fd = os.open("/" if self.root.is_absolute() else ".", os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in (*parts, *((category,) if category else ())):
                if part in {"", ".", "/"}:
                    continue
                if part == "..":
                    raise ValidationFailed(details={"reason": "invalid_storage_root"})
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=fd)
                following = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = following
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _path(self, key: str) -> pathlib.Path:
        if not (key.startswith("staging/") or key.startswith("final/")):
            raise ValidationFailed(details={"reason": "invalid_storage_identity"})
        category, _, name = key.partition("/")
        if (
            category not in {"staging", "final"}
            or len(name) != 64
            or any(c not in "0123456789abcdef" for c in name)
        ):
            raise ValidationFailed(details={"reason": "invalid_storage_identity"})
        return self.root / category / name

    async def upload_url(
        self, file_id: uuid.UUID, key: str, expires: int, size: int, content_type: str
    ) -> str:
        assert_no_active_transaction("storage upload authorization")
        self._path(key)
        token = signed(self.secret, "upload", file_id, expires)
        return f"/api/v1/me/files/{file_id}/upload?token={token}"

    async def download_url(
        self, file_id: uuid.UUID, key: str, expires: int, version: str | None = None
    ) -> str:
        assert_no_active_transaction("storage download authorization")
        self._path(key)
        token = signed(self.secret, "download", file_id, expires)
        return f"/api/v1/me/files/{file_id}/download?token={token}"

    async def write_staging(self, key: str, content: bytes) -> None:
        assert_no_active_transaction("storage write")
        if not key.startswith("staging/"):
            raise ValidationFailed(details={"reason": "invalid_storage_identity"})
        path = self._path(key)

        def write() -> None:
            directory = self._directory_fd("staging")
            try:
                try:
                    fd = os.open(
                        path.name,
                        os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                        0o600,
                        dir_fd=directory,
                    )
                except FileExistsError as exc:
                    raise Conflict(details={"reason": "upload_already_present"}) from exc
                with os.fdopen(fd, "wb") as stream:
                    stream.write(content)
            finally:
                os.close(directory)

        await asyncio.to_thread(write)

    async def read(self, key: str, limit: int, version: str | None = None) -> bytes:
        assert_no_active_transaction("storage read")
        path = self._path(key)

        def load() -> bytes:
            directory = self._directory_fd(key.split("/", 1)[0])
            try:
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
                with os.fdopen(fd, "rb") as stream:
                    return stream.read(limit + 1)
            finally:
                os.close(directory)

        return await asyncio.to_thread(load)

    async def put_final(self, key: str, content: bytes) -> str | None:
        assert_no_active_transaction("storage finalization")
        path = self._path(key)
        if not key.startswith("final/"):
            raise ValidationFailed(details={"reason": "invalid_storage_identity"})

        def write() -> None:
            directory = self._directory_fd("final")
            try:
                fd = os.open(
                    path.name,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=directory,
                )
                with os.fdopen(fd, "wb") as stream:
                    stream.write(content)
            finally:
                os.close(directory)

        await asyncio.to_thread(write)
        return None

    async def delete_final(self, key: str) -> None:
        """Remove one final object. Idempotent: a missing object is success.

        Only keys under ``final/`` with a validated random basename are reachable. The unlink is
        relative to the opened category directory, so a symlink at the name is removed as a link
        and never followed, and nothing outside the category can be named.
        """
        assert_no_active_transaction("storage deletion")
        if not key.startswith("final/"):
            raise ValidationFailed(details={"reason": "invalid_storage_identity"})
        path = self._path(key)

        def remove() -> None:
            directory = self._directory_fd("final")
            try:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(path.name, dir_fd=directory)
            finally:
                os.close(directory)

        await asyncio.to_thread(remove)


class S3Storage:
    """S3-compatible private storage; boto3 is always run off the event loop."""

    def __init__(self, settings: Settings):
        import boto3

        if not settings.s3_bucket or not settings.s3_access_key or not settings.s3_secret_key:
            raise ServiceUnavailable(details={"reason": "storage_unconfigured"})
        self.bucket = settings.s3_bucket
        self.client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint,
            aws_access_key_id=settings.s3_access_key.get_secret_value(),
            aws_secret_access_key=settings.s3_secret_key.get_secret_value(),
        )

    async def upload_url(
        self, file_id: uuid.UUID, key: str, expires: int, size: int, content_type: str
    ) -> str:
        assert_no_active_transaction("s3 upload grant")
        return str(
            await asyncio.to_thread(
                self.client.generate_presigned_url,
                "put_object",
                Params={
                    "Bucket": self.bucket,
                    "Key": key,
                    "ContentLength": size,
                    "ContentType": content_type,
                },
                ExpiresIn=300,
                HttpMethod="PUT",
            )
        )

    async def download_url(
        self, file_id: uuid.UUID, key: str, expires: int, version: str | None = None
    ) -> str:
        assert_no_active_transaction("s3 download grant")
        return str(
            await asyncio.to_thread(
                self.client.generate_presigned_url,
                "get_object",
                Params={"Bucket": self.bucket, "Key": key, "VersionId": version},
                ExpiresIn=60,
                HttpMethod="GET",
            )
        )

    async def read(self, key: str, limit: int, version: str | None = None) -> bytes:
        assert_no_active_transaction("s3 read")

        def load() -> bytes:
            params = {"Bucket": self.bucket, "Key": key}
            if version is not None:
                params["VersionId"] = version
            response = self.client.get_object(**params)
            try:
                return bytes(response["Body"].read(limit + 1))
            finally:
                response["Body"].close()

        return await asyncio.to_thread(load)

    async def put_final(self, key: str, content: bytes) -> str | None:
        assert_no_active_transaction("s3 finalization")
        from botocore.exceptions import ClientError

        try:
            result = await asyncio.to_thread(
                self.client.put_object,
                Bucket=self.bucket,
                Key=key,
                Body=content,
                IfNoneMatch="*",
                ContentType="application/octet-stream",
            )
            version = result.get("VersionId")
            if not isinstance(version, str) or not version:
                raise ServiceUnavailable(details={"reason": "s3_versioning_required"})
            return version
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"PreconditionFailed", "412"}:
                raise FileExistsError("immutable object already present") from exc
            raise

    async def delete_final(self, key: str) -> None:
        """Delete one final object. Idempotent: S3 reports success for an absent key.

        Only a ``final/`` key with the random 64-hex basename that the local backend also requires
        is accepted, so a malformed key can never name any other object in the bucket.
        """
        assert_no_active_transaction("s3 deletion")
        category, _, name = key.partition("/")
        if category != "final" or len(name) != 64 or any(c not in "0123456789abcdef" for c in name):
            raise ValidationFailed(details={"reason": "invalid_storage_identity"})

        def remove() -> None:
            self.client.delete_object(Bucket=self.bucket, Key=key)

        await asyncio.to_thread(remove)


def make_storage(settings: Settings) -> Storage:
    if settings.storage_backend == StorageBackend.S3:
        return S3Storage(settings)
    if settings.app_env.value == "prod":
        raise ServiceUnavailable(details={"reason": "private_storage_required"})
    return LocalStorage(
        settings.otp_hmac_secret.get_secret_value(), pathlib.Path(".local/private-uploads")
    )


def validate_content(content: bytes, content_type: str) -> None:
    """Strict signatures and bounded structural checks, not an antivirus scan."""
    if content_type == "image/png":
        if (
            len(content) < 45
            or not content.startswith(b"\x89PNG\r\n\x1a\n")
            or content[12:16] != b"IHDR"
            or b"IEND" not in content[-32:]
        ):
            raise ValidationFailed(details={"reason": "invalid_content"})
        width, height = int.from_bytes(content[16:20], "big"), int.from_bytes(content[20:24], "big")
    elif content_type == "image/jpeg":
        if (
            len(content) < 100
            or not content.startswith(b"\xff\xd8\xff")
            or not content.endswith(b"\xff\xd9")
        ):
            raise ValidationFailed(details={"reason": "invalid_content"})
        width, height = 1, 1  # Full image decoding is a production scanner dependency.
    elif content_type == "image/webp":
        if (
            len(content) < 30
            or content[:4] != b"RIFF"
            or content[8:12] != b"WEBP"
            or int.from_bytes(content[4:8], "little") + 8 != len(content)
        ):
            raise ValidationFailed(details={"reason": "invalid_content"})
        width, height = 1, 1
    elif content_type == "application/pdf":
        if len(content) < 15 or not content.startswith(b"%PDF-") or b"%%EOF" not in content[-1024:]:
            raise ValidationFailed(details={"reason": "invalid_content"})
        return
    else:
        raise ValidationFailed(details={"reason": "unsupported_content_type"})
    if not 0 < width <= 10000 or not 0 < height <= 10000 or width * height > 30_000_000:
        raise ValidationFailed(details={"reason": "image_dimensions_exceeded"})


def new_key(prefix: str) -> str:
    return prefix + "/" + secrets.token_hex(32)
