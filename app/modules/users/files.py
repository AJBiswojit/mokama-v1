"""Owner-bound private upload intent, staging verification and immutable finalization."""

from __future__ import annotations

import hashlib
import uuid
from typing import Any, Protocol, cast

from sqlalchemy import select

from app.core.config import StorageBackend
from app.core.errors import Conflict, Forbidden, NotFound, ServiceUnavailable, ValidationFailed
from app.core.uow import UnitOfWork, assert_no_active_transaction
from app.db.models.identity import File, User
from app.db.models.trust_ops import RiskFlag
from app.modules.users import repository as repo
from app.modules.users.storage import LocalStorage, Storage, new_key, validate_content


class Scanner(Protocol):
    async def scan(self, content: bytes) -> tuple[str, str]:
        """Return (clean|rejected, scanner identity); errors must fail closed."""
        ...


async def _account(session: Any, user_id: uuid.UUID, *, lock: bool = False) -> User:
    """Account load for the upload paths.

    Mirrors ``users.repository.account`` but admits an account-level
    ``suspended`` status so the OD-8 restricted dispute-evidence path works;
    deleted/rejected accounts and soft-deleted rows still fail. Callers must
    additionally confine suspended users to the ``dispute_evidence`` purpose.
    """
    stmt = select(User).where(User.id == user_id)
    row = (await session.execute(stmt.with_for_update() if lock else stmt)).scalar_one_or_none()
    if row is None or row.deleted_at is not None or row.status in {"deleted", "rejected"}:
        raise Forbidden(details={"reason": "account_unavailable"})
    return cast(User, row)


class FileService:
    def __init__(
        self,
        sessions: Any,
        clock: Any,
        settings: Any,
        storage: Storage,
        scanner: Scanner | None = None,
    ):
        self.sessions, self.clock, self.settings, self.storage, self.scanner = (
            sessions,
            clock,
            settings,
            storage,
            scanner,
        )

    async def intent(
        self,
        user_id: uuid.UUID,
        purpose: str,
        content_type: str,
        size: int,
        checksum: str,
        recovery_request_id: uuid.UUID | None = None,
    ) -> dict[str, str]:
        import datetime as dt

        allowed = {
            "profile_photo",
            "id_document",
            "labour_card",
            "gst_doc",
            "recovery_evidence",
            "dispute_evidence",
        }
        if (purpose == "recovery_evidence") != (recovery_request_id is not None):
            raise ValidationFailed(details={"reason": "recovery_scope_required"})
        if self.settings.app_env.value == "prod" and self.scanner is None:
            raise ServiceUnavailable(details={"reason": "scanner_unavailable"})
        if purpose not in allowed or content_type not in {
            "image/jpeg",
            "image/png",
            "image/webp",
            "application/pdf",
        }:
            raise ValidationFailed(details={"reason": "unsupported_file_purpose_or_type"})
        if (
            size <= 0
            or size > self.settings.max_upload_mb * 1024 * 1024
            or len(checksum) != 64
            or any(c not in "0123456789abcdef" for c in checksum)
        ):
            raise ValidationFailed(details={"reason": "invalid_file_metadata"})
        if purpose in {"profile_photo", "dispute_evidence"} and content_type == "application/pdf":
            raise ValidationFailed(details={"reason": "invalid_photo_type"})
        now = self.clock.now()
        staging, final = new_key("staging"), new_key("final")
        async with UnitOfWork(self.sessions) as uow:
            account_row = await _account(uow.session, user_id, lock=True)
            if account_row.status == "suspended" and purpose != "dispute_evidence":
                raise Forbidden(details={"reason": "restricted_access_purpose"})
            row = File(
                owner_user_id=user_id,
                purpose=purpose,
                recovery_request_id=recovery_request_id,
                storage_key=final,
                staging_storage_key=staging,
                content_type=content_type,
                size_bytes=size,
                sha256=checksum,
                scanned_status="pending",
                upload_expires_at=now + dt.timedelta(minutes=5),
                is_private=True,
            )
            uow.session.raw.add(row)
            await uow.session.flush()
            file_id = row.id
        url = await self.storage.upload_url(
            file_id, staging, int((now + dt.timedelta(minutes=5)).timestamp()), size, content_type
        )
        return {
            "id": str(file_id),
            "upload_url": url,
            "expires_at": (now + dt.timedelta(minutes=5)).isoformat(),
        }

    async def staging_limit(self, file_id: uuid.UUID, token: str) -> int:
        """Authorize a local PUT before streaming any bytes into memory."""
        from app.modules.users.storage import check_signature

        if not isinstance(self.storage, LocalStorage) or self.settings.app_env.value == "prod":
            raise NotFound()
        check_signature(
            self.storage.secret, "upload", file_id, token, int(self.clock.now().timestamp())
        )
        async with UnitOfWork(self.sessions) as uow:
            row = (
                await uow.session.execute(select(File).where(File.id == file_id))
            ).scalar_one_or_none()
            if (
                row is None
                or row.scanned_status != "pending"
                or row.upload_expires_at is None
                or row.upload_expires_at <= self.clock.now()
                or row.staging_storage_key is None
            ):
                raise NotFound()
            return cast(int, row.size_bytes)
        raise AssertionError("unit of work suppressed a return")

    async def staging(self, file_id: uuid.UUID, token: str, content: bytes) -> None:
        from app.modules.users.storage import check_signature

        if not isinstance(self.storage, LocalStorage) or self.settings.app_env.value == "prod":
            raise NotFound()
        check_signature(
            self.storage.secret, "upload", file_id, token, int(self.clock.now().timestamp())
        )
        async with UnitOfWork(self.sessions) as uow:
            row = (
                await uow.session.execute(select(File).where(File.id == file_id))
            ).scalar_one_or_none()
            if (
                row is None
                or row.scanned_status != "pending"
                or row.upload_expires_at is None
                or row.upload_expires_at <= self.clock.now()
                or row.staging_storage_key is None
                or len(content) != row.size_bytes
            ):
                raise NotFound()
            staging_key = row.staging_storage_key
        await self.storage.write_staging(staging_key, content)

    async def complete(
        self,
        user_id: uuid.UUID,
        file_id: uuid.UUID,
        purpose: str | None = None,
        recovery_request_id: uuid.UUID | None = None,
    ) -> dict[str, str]:
        # Read and scan outside the DB transaction; an upload can be replaced
        # until the immutable final object is created. Only that final copy is trusted.
        async with UnitOfWork(self.sessions) as uow:
            account_row = await _account(uow.session, user_id)
            row = (
                await uow.session.execute(
                    select(File).where(File.id == file_id, File.owner_user_id == user_id)
                )
            ).scalar_one_or_none()
            if (
                account_row.status == "suspended"
                and row is not None
                and row.purpose != "dispute_evidence"
            ):
                raise Forbidden(details={"reason": "restricted_access_purpose"})
            if (
                row is None
                or row.purpose != (purpose or row.purpose)
                or row.recovery_request_id != recovery_request_id
                or (purpose is None and row.purpose == "recovery_evidence")
            ):
                raise NotFound()
            if row.scanned_status in {"clean", "skipped"}:
                return {"id": str(file_id), "status": row.scanned_status}
            if (
                row.scanned_status != "pending"
                or row.upload_expires_at is None
                or row.upload_expires_at <= self.clock.now()
                or row.staging_storage_key is None
            ):
                raise Conflict(details={"reason": "upload_expired_or_invalid"})
            staging, final, size, digest, content_type = (
                row.staging_storage_key,
                row.storage_key,
                row.size_bytes,
                row.sha256,
                row.content_type,
            )
        try:
            content = await self.storage.read(staging, size)
        except FileNotFoundError as exc:
            raise Conflict(details={"reason": "upload_missing"}) from exc
        if len(content) != size or hashlib.sha256(content).hexdigest() != digest:
            raise ValidationFailed(details={"reason": "upload_checksum_or_size_mismatch"})
        validate_content(content, content_type)
        status, engine = "skipped", "development-only-no-scanner"
        if self.scanner is not None:
            assert_no_active_transaction("malware scan")
            status, engine = await self.scanner.scan(content)
            if status not in {"clean", "rejected"}:
                raise ServiceUnavailable(details={"reason": "scanner_invalid_response"})
        elif self.settings.app_env.value == "prod":
            raise ServiceUnavailable(details={"reason": "scanner_unavailable"})
        if status == "rejected":
            async with UnitOfWork(self.sessions) as uow:
                await _account(uow.session, user_id, lock=True)
                row = (
                    await uow.session.execute(
                        select(File)
                        .where(File.id == file_id, File.owner_user_id == user_id)
                        .with_for_update()
                    )
                ).scalar_one()
                if row.scanned_status == "pending":
                    row.scanned_status, row.scan_engine, row.scan_completed_at = (
                        "rejected",
                        engine,
                        self.clock.now(),
                    )
            return {"id": str(file_id), "status": "rejected"}
        # A new final key, never presigned for PUT. Failed DB commit leaves an
        # unreachable orphan, not a clean scan attached to a mutable staging key.
        try:
            version = await self.storage.put_final(final, content)
        except FileExistsError:
            if self.settings.storage_backend == StorageBackend.S3:
                raise Conflict(details={"reason": "final_object_conflict"}) from None
            version = None
            prior = await self.storage.read(final, size)
            if prior != content:
                raise Conflict(details={"reason": "final_object_conflict"}) from None
        async with UnitOfWork(self.sessions) as uow:
            await _account(uow.session, user_id, lock=True)
            row = (
                await uow.session.execute(
                    select(File)
                    .where(File.id == file_id, File.owner_user_id == user_id)
                    .with_for_update()
                )
            ).scalar_one()
            if row.recovery_request_id != recovery_request_id or row.purpose != (
                purpose or row.purpose
            ):
                raise NotFound()
            if row.scanned_status in {"clean", "skipped"}:
                return {"id": str(file_id), "status": row.scanned_status}
            if (
                row.scanned_status != "pending"
                or row.upload_expires_at is None
                or row.upload_expires_at <= self.clock.now()
            ):
                raise Conflict(details={"reason": "upload_expired_or_invalid"})
            row.scanned_status, row.scan_engine, row.scan_completed_at = (
                status,
                engine,
                self.clock.now(),
            )
            row.scan_sha256 = digest
            row.storage_version_id = version
            if status == "clean":
                duplicate = (
                    await uow.session.execute(
                        select(File.id)
                        .where(
                            File.sha256 == digest,
                            File.owner_user_id != user_id,
                            File.scanned_status == "clean",
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if duplicate:
                    uow.session.raw.add(
                        RiskFlag(
                            user_id=user_id,
                            flag_type="duplicate_document",
                            score=80,
                            status="open",
                            details={"reason": "matching_document_digest"},
                        )
                    )
        return {"id": str(file_id), "status": status}

    async def url(self, user_id: uuid.UUID, file_id: uuid.UUID) -> dict[str, str]:
        async with UnitOfWork(self.sessions) as uow:
            await repo.account(uow.session, user_id)
            row = (
                await uow.session.execute(
                    select(File).where(
                        File.id == file_id,
                        File.owner_user_id == user_id,
                        File.scanned_status == "clean",
                        File.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if row is None or row.scan_sha256 != row.sha256:
                raise NotFound()
            if self.settings.storage_backend == StorageBackend.S3 and not row.storage_version_id:
                raise ServiceUnavailable(details={"reason": "s3_versioning_required"})
            key, version = row.storage_key, row.storage_version_id
        until = int(self.clock.now().timestamp()) + 60
        url = await self.storage.download_url(file_id, key, until, version)
        return {"download_url": url, "expires_at": str(until)}

    async def download(self, file_id: uuid.UUID, token: str) -> tuple[bytes, str]:
        from app.modules.users.storage import check_signature

        if not isinstance(self.storage, LocalStorage) or self.settings.app_env.value == "prod":
            raise NotFound()
        check_signature(
            self.storage.secret, "download", file_id, token, int(self.clock.now().timestamp())
        )
        async with UnitOfWork(self.sessions) as uow:
            row = (
                await uow.session.execute(
                    select(File).where(
                        File.id == file_id,
                        File.scanned_status == "clean",
                        File.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if row is None or row.scan_sha256 != row.sha256:
                raise NotFound()
            key, size, content_type, digest = (
                row.storage_key,
                row.size_bytes,
                row.content_type,
                row.sha256,
            )
        content = await self.storage.read(key, size)
        if len(content) != size or hashlib.sha256(content).hexdigest() != digest:
            raise ServiceUnavailable(details={"reason": "private_file_integrity_failure"})
        return content, content_type
