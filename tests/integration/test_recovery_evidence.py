"""Recovery capability can only attach validated, request-bound identity evidence."""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from base64 import urlsafe_b64encode
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.db import create_sessionmaker
from app.core.errors import Conflict, Unauthorized, ValidationFailed
from app.core.identity_crypto import IdentityCipher
from app.core.uow import UnitOfWork
from app.db.models.identity import PhoneChangeRequest, RecoveryEvidence, User
from app.main import create_app
from app.modules.auth.recovery import PhoneChangeService
from app.modules.auth.service import AuthService
from app.modules.users.files import FileService
from app.modules.users.storage import LocalStorage
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.integration


class Scanner:
    async def scan(self, content: bytes) -> tuple[str, str]:
        return "clean", "synthetic-test-scanner"


class UnusedOTP:
    pass


async def test_recovery_evidence_is_bound_to_one_request_and_one_owner(
    test_database_url: str,
    truncate_tables: None,
    test_settings: Settings,
    tmp_path: Path,
) -> None:
    engine = create_async_engine(test_database_url)
    sessions = create_sessionmaker(engine)
    clock = FrozenClock(dt.datetime(2026, 12, 9, 18, tzinfo=dt.UTC))
    secret = "synthetic-recovery-secret" * 3
    cipher = IdentityCipher([urlsafe_b64encode(bytes(range(32))).decode()])
    recovery = PhoneChangeService(
        sessions,
        UnusedOTP(),  # type: ignore[arg-type]
        secret,
        clock,
        None,
        cipher,
    )
    storage = LocalStorage(secret, tmp_path)
    files = FileService(sessions, clock, test_settings, storage, Scanner())
    user_id, other_id, first_id, second_id = (uuid.uuid4() for _ in range(4))
    pdf = b"%PDF-1.4\n1 0 obj <<>> endobj\n%%EOF"
    digest = hashlib.sha256(pdf).hexdigest()
    try:
        with pytest.raises(ValidationFailed):
            await recovery.start_lost_public(
                account_phone="+916000000011",
                target="+916000000013",
                evidence="My old OTP was 000000",
                ip="198.51.100.10",
                device="test",
            )
        async with UnitOfWork(sessions) as uow:
            uow.session.raw.add_all(
                [
                    User(id=user_id, phone_e164="+916000000011", phone_verified_at=clock.now()),
                    User(id=other_id, phone_e164="+916000000012", phone_verified_at=clock.now()),
                ]
            )
            await uow.session.flush()
            for request_id, owner in ((first_id, user_id), (second_id, user_id)):
                uow.session.raw.add(
                    PhoneChangeRequest(
                        id=request_id,
                        user_id=owner,
                        masked_target="+91******0013",
                        target_phone_hmac="a" * 64,
                        state="under_review",
                        expires_at=clock.now() + dt.timedelta(days=7),
                        new_phone_verified_at=clock.now(),
                        reason="lost_phone_evidence:awaiting_documents",
                    )
                )
        async with UnitOfWork(sessions) as uow:
            one = (
                await uow.session.execute(
                    select(PhoneChangeRequest).where(PhoneChangeRequest.id == first_id)
                )
            ).scalar_one()
            two = (
                await uow.session.execute(
                    select(PhoneChangeRequest).where(PhoneChangeRequest.id == second_id)
                )
            ).scalar_one()
            cap_one, cap_two = (
                recovery._recovery_capability(one),
                recovery._recovery_capability(two),
            )
        first = await files.intent(
            user_id, "recovery_evidence", "application/pdf", len(pdf), digest, first_id
        )
        file_id = uuid.UUID(first["id"])
        await files.staging(file_id, first["upload_url"].split("token=")[1], pdf)
        assert (await files.complete(user_id, file_id, "recovery_evidence", first_id))[
            "status"
        ] == "clean"
        with pytest.raises(Unauthorized):
            await recovery.attach_recovery_evidence(second_id, cap_two, file_id, "other_id")
        with pytest.raises(Unauthorized):
            await recovery.attach_recovery_evidence(first_id, cap_two, file_id, "other_id")
        with pytest.raises(Unauthorized):
            await recovery.attach_recovery_evidence(first_id, cap_one, uuid.uuid4(), "other_id")
        linked = await recovery.attach_recovery_evidence(first_id, cap_one, file_id, "other_id")
        assert linked["status"] == "pending_review"
        assert (await recovery.attach_recovery_evidence(first_id, cap_one, file_id, "other_id"))[
            "id"
        ] == linked["id"]
        with pytest.raises(ValidationFailed):
            await recovery.explain_recovery(first_id, cap_one, "My old OTP was 000000")
        await recovery.explain_recovery(
            first_id, cap_one, "The old handset is no longer available."
        )
        with pytest.raises(Conflict):
            await recovery.explain_recovery(first_id, cap_one, "I lost the old handset and SIM.")
        async with UnitOfWork(sessions) as uow:
            row = (
                await uow.session.execute(
                    select(PhoneChangeRequest).where(PhoneChangeRequest.id == first_id)
                )
            ).scalar_one()
            owner = (await uow.session.execute(select(User).where(User.id == user_id))).scalar_one()
            link = (
                await uow.session.execute(
                    select(RecoveryEvidence).where(RecoveryEvidence.request_id == first_id)
                )
            ).scalar_one()
            assert link.user_id == user_id and link.file_id == file_id
            assert row.state == "under_review" and row.new_phone_verified_at is not None
            assert owner.phone_e164 == "+916000000011"
            assert row.encrypted_explanation is not None
            assert "old handset" not in row.encrypted_explanation
            assert cipher.decrypt(
                row.encrypted_explanation, f"recovery-explanation:{first_id}"
            ) == ("The old handset is no longer available.")
        app = create_app(test_settings)
        app.state.auth_service = AuthService(
            sessionmaker=sessions,
            settings=test_settings,
            clock=clock,
            otp=UnusedOTP(),  # type: ignore[arg-type]
            settings_service=None,
        )

        class Limit:
            async def enforce(self, *_: Any, **__: Any) -> None:
                pass

        app.state.rate_limiter = Limit()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            denied = await client.get("/api/v1/me", headers={"Authorization": "Bearer " + cap_one})
            assert denied.status_code == 401
            assert "phone" not in denied.text
        clock.advance(days=1)
        with pytest.raises(Unauthorized):
            await recovery.recovery_request(first_id, cap_one)
    finally:
        await engine.dispose()
