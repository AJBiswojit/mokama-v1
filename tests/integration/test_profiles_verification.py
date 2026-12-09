"""Prompt 05 real PostgreSQL role, consent, file and recovery ownership contracts."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import uuid
from pathlib import Path
from typing import Any

import pytest
from app.core.clock import FrozenClock
from app.core.config import Settings
from app.core.db import create_sessionmaker
from app.core.errors import (
    Conflict,
    Forbidden,
    NotFound,
    ServiceUnavailable,
    Unauthorized,
    ValidationFailed,
)
from app.core.uow import UnitOfWork
from app.db.models.identity import (
    PhoneChangeRequest,
    User,
    WorkerProfile,
)
from app.db.models.reference import Block, District, EmployerCategory, State, Trade
from app.modules.auth.recovery import PhoneChangeService
from app.modules.users.files import FileService
from app.modules.users.service import ProfileService
from app.modules.users.storage import LocalStorage
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.integration
CLOCK = FrozenClock(dt.datetime(2026, 12, 9, 18, tzinfo=dt.UTC))


class Registry:
    async def get_fresh(self, key: str) -> int | bool:
        return {"MIN_AGE_YEARS": 18, "MAX_TRADES_PER_WORKER": 3, "AUTO_APPROVE_ENABLED": True}[key]


class Scanner:
    async def scan(self, content: bytes) -> tuple[str, str]:
        return "clean", "synthetic-test-scanner"


async def setup(
    sessions: Any, clock: FrozenClock
) -> tuple[uuid.UUID, uuid.UUID, dict[str, uuid.UUID]]:
    state, district, block, trade, category = (uuid.uuid4() for _ in range(5))
    one, two = uuid.uuid4(), uuid.uuid4()
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add_all(
            [
                State(id=state, code="SX", name_en="Synthetic State"),
                Trade(id=trade, slug="synthetic_trade", name_en="Synthetic Trade"),
                EmployerCategory(
                    id=category, slug="synthetic_category", name_en="Synthetic Category"
                ),
                User(id=one, phone_e164="+916000000001", phone_verified_at=clock.now()),
                User(id=two, phone_e164="+916000000002", phone_verified_at=clock.now()),
            ]
        )
        await uow.session.flush()
        uow.session.raw.add(District(id=district, state_id=state, name_en="Synthetic District"))
        await uow.session.flush()
        uow.session.raw.add(Block(id=block, district_id=district, name_en="Synthetic Block"))
    return (
        one,
        two,
        {
            "state_id": state,
            "district_id": district,
            "block_id": block,
            "trade": trade,
            "category": category,
        },
    )


async def grant(service: ProfileService, user: uuid.UUID, role: str) -> None:
    for notice, version in (("terms", "terms-test-v1"), ("privacy_notice", "privacy-test-v1")):
        await service.consent(user, role, notice, version, True, "e" * 64, "synthetic-test-client")


async def test_dual_role_completion_consent_review_and_public_minimization(
    test_database_url: str,
    truncate_tables: None,
    test_settings: Settings,
) -> None:
    engine = create_async_engine(test_database_url)
    sessions = create_sessionmaker(engine)
    clock = FrozenClock(CLOCK.now())
    svc = ProfileService(sessions, clock, test_settings, Registry())
    try:
        one, two, refs = await setup(sessions, clock)
        assert await svc.add_role(one, "worker") == {"role": "worker", "status": "incomplete"}
        assert await svc.add_role(one, "worker") == {"role": "worker", "status": "incomplete"}
        assert await svc.add_role(one, "employer") == {"role": "employer", "status": "incomplete"}
        assert len(await svc.consents(one)) == 4
        assert all(
            not row["granted"] and row["version"] == "pending" for row in await svc.consents(one)
        )
        with pytest.raises(Forbidden):
            await svc.get_profile(two, "worker")
        with pytest.raises(ValidationFailed):
            await svc.submit(one, "worker")  # unknown age, missing fields
        with pytest.raises(ValidationFailed):
            await svc.declare_adult(one, dt.date(2008, 12, 11))
        assert (await svc.me(one))["adult_eligibility"] == "unknown"
        await svc.declare_adult(one, dt.date(2008, 12, 9))
        assert (await svc.me(one))["adult_eligibility"] == "self_declared"
        async with UnitOfWork(sessions) as uow:
            user = (await uow.session.execute(select(User).where(User.id == one))).scalar_one()
            assert user.date_of_birth is None and user.adult_verified_at is None
        await svc.update_profile(
            one,
            "worker",
            {
                "full_name": "Synthetic Worker",
                "state_id": refs["state_id"],
                "district_id": refs["district_id"],
                "block_id": refs["block_id"],
                "experience_years": 2,
            },
        )
        await svc.set_trades(one, [refs["trade"]], refs["trade"])
        with pytest.raises(Forbidden):
            await svc.submit(one, "worker")  # pending consent placeholders are not grants
        with pytest.raises(ServiceUnavailable):
            await svc.consent(one, "worker", "terms", "attacker-v99", True, "x" * 64, None)
        await svc.update_me(one, "hi", None, {"language"})
        with pytest.raises(ServiceUnavailable):
            await svc.consent(one, "worker", "terms", "terms-test-v1", True, "x" * 64, None)
        await svc.update_me(one, "en", None, {"language"})
        await grant(svc, one, "worker")
        assert (await svc.submit(one, "worker"))["status"] == "active"
        with pytest.raises(Conflict):
            await svc.declare_adult(one, dt.date(2001, 1, 1))
        with pytest.raises(Conflict):
            await svc.update_profile(one, "worker", {"full_name": "Altered Name"})
        change = await svc.change(one, "worker", {"full_name": "Proposed Name"})
        assert change["status"] == "submitted"
        assert (await svc.get_profile(one, "worker"))["full_name"] == "Synthetic Worker"
        await svc.withdraw_change(one, uuid.UUID(change["id"]))
        assert (await svc.change(one, "worker", {"full_name": "New Proposal"}))[
            "status"
        ] == "submitted"
        await svc.update_profile(
            one,
            "employer",
            {
                "employer_type": "individual",
                "display_name": "Synthetic Employer",
                "state_id": refs["state_id"],
                "district_id": refs["district_id"],
                "block_id": refs["block_id"],
                "category_id": refs["category"],
            },
        )
        await grant(svc, one, "employer")
        assert (await svc.submit(one, "employer"))["status"] == "active"
        view = await svc.public(one, "worker")
        assert view["name"] == "Synthetic Worker"
        assert view["is_available"] is False
        public_base = {
            "id",
            "user_id",
            "name",
            "district_id",
            "block_id",
            "honour_score",
            "honour_label",
            "jobs_completed",
            "verification_level",
        }
        assert set(view) == public_base | {"trades", "is_available"}
        employer_view = await svc.public(one, "employer")
        assert employer_view["name"] == "Synthetic Employer"
        assert set(employer_view) == public_base
        with pytest.raises(NotFound):
            await svc.public(two, "worker")
        await svc.availability(one, True)
        assert (await svc.public(one, "worker"))["is_available"] is True
        clock.advance(seconds=24 * 60 * 60 - 1)
        assert (await svc.public(one, "worker"))["is_available"] is True
        clock.advance(seconds=1)
        assert (await svc.public(one, "worker"))["is_available"] is False
        await svc.availability(one, True)
        assert (await svc.public(one, "worker"))["is_available"] is True
        await svc.consent(one, "worker", "terms", "terms-test-v1", False, "x" * 64, None)
        assert (await svc.me(one))["status"] == "active"  # employer remains eligible
        with pytest.raises(NotFound):
            await svc.public(one, "worker")
        assert (await svc.public(one, "employer"))["name"] == "Synthetic Employer"
        history = await svc.consents(one)
        assert any(c["withdrawn_at"] for c in history)
        assert any(c["content_sha256"] for c in history)
        async with UnitOfWork(sessions) as uow:
            count = list(
                (
                    await uow.session.execute(
                        select(WorkerProfile).where(WorkerProfile.user_id == one)
                    )
                ).scalars()
            )
            assert len(count) == 1
    finally:
        await engine.dispose()


async def test_invalid_reference_and_concurrent_role_addition(
    test_database_url: str,
    truncate_tables: None,
    test_settings: Settings,
) -> None:
    engine = create_async_engine(test_database_url, pool_size=5)
    sessions = create_sessionmaker(engine)
    svc = ProfileService(sessions, FrozenClock(CLOCK.now()), test_settings, Registry())
    try:
        one, two, refs = await setup(sessions, FrozenClock(CLOCK.now()))
        assert (await asyncio.gather(svc.add_role(one, "worker"), svc.add_role(one, "worker")))[0][
            "role"
        ] == "worker"
        with pytest.raises(ValidationFailed):
            await svc.update_profile(
                one,
                "worker",
                {
                    "state_id": refs["state_id"],
                    "district_id": refs["district_id"],
                    "block_id": uuid.uuid4(),
                },
            )
        with pytest.raises(ValidationFailed):
            await svc.set_trades(one, [uuid.uuid4()], uuid.uuid4())
        async with UnitOfWork(sessions) as uow:
            trade = (
                await uow.session.execute(select(Trade).where(Trade.id == refs["trade"]))
            ).scalar_one()
            trade.is_active = False
        with pytest.raises(ValidationFailed):
            await svc.set_trades(one, [refs["trade"]], refs["trade"])
        with pytest.raises(Forbidden):
            await svc.update_profile(two, "worker", {"full_name": "Bad Person"})
    finally:
        await engine.dispose()


async def test_file_lifecycle_owner_scan_and_recovery_scope(
    test_database_url: str,
    truncate_tables: None,
    test_settings: Settings,
    tmp_path: Path,
) -> None:
    engine = create_async_engine(test_database_url)
    sessions = create_sessionmaker(engine)
    clock = FrozenClock(CLOCK.now())
    one, two, _ = await setup(sessions, clock)
    storage = LocalStorage("fixture-secret" * 5, tmp_path)
    files = FileService(sessions, clock, test_settings, storage, Scanner())
    pdf = b"%PDF-1.4\n1 0 obj <<>> endobj\n%%EOF"
    digest = hashlib.sha256(pdf).hexdigest()
    try:
        intent = await files.intent(one, "id_document", "application/pdf", len(pdf), digest)
        file_id = uuid.UUID(intent["id"])
        with pytest.raises(NotFound):
            await files.url(one, file_id)
        with pytest.raises(NotFound):
            await files.complete(two, file_id)
        await files.staging(file_id, intent["upload_url"].split("token=")[1], pdf)
        with pytest.raises(Conflict):
            await files.staging(file_id, intent["upload_url"].split("token=")[1], pdf)
        result = await files.complete(one, file_id)
        assert result["status"] == "clean"
        assert (await files.complete(one, file_id))["status"] == "clean"
        url = await files.url(one, file_id)
        assert (await files.download(file_id, url["download_url"].split("token=")[1]))[0] == pdf
        with pytest.raises(NotFound):
            await files.url(two, file_id)
        svc = ProfileService(sessions, clock, test_settings, Registry())
        await svc.add_role(one, "worker")
        assert (await svc.document(one, "worker", "other_id", file_id))["status"] == "pending"
        assert (await svc.document(one, "worker", "other_id", file_id))["status"] == "pending"
        await svc.add_role(two, "worker")
        with pytest.raises(NotFound):
            await svc.document(two, "worker", "other_id", file_id)
        # The composite FK rejects even an owner-bypassing SQL insert.
        with pytest.raises(IntegrityError):
            async with UnitOfWork(sessions) as uow:
                await uow.session.execute(
                    text(
                        "INSERT INTO verification_documents (user_id, role, doc_type, file_id) "
                        "VALUES (:owner, 'worker', 'other_id', :file)"
                    ),
                    {"owner": two, "file": file_id},
                )
        with pytest.raises(ValidationFailed):
            await svc.document(one, "worker", "aadhaar", file_id)
        # Production-style missing scanner never yields a clean document; dev skip is honest.
        skipped = FileService(sessions, clock, test_settings, storage)
        other = await skipped.intent(one, "labour_card", "application/pdf", len(pdf), digest)
        other_id = uuid.UUID(other["id"])
        await skipped.staging(other_id, other["upload_url"].split("token=")[1], pdf)
        assert (await skipped.complete(one, other_id))["status"] == "skipped"
        with pytest.raises(NotFound):
            await skipped.url(one, other_id)
        with pytest.raises(NotFound):
            await svc.document(one, "worker", "labour_card", other_id)
        expired = await files.intent(one, "labour_card", "application/pdf", len(pdf), digest)
        clock.advance(seconds=301)
        with pytest.raises(Unauthorized):
            await files.staging(
                uuid.UUID(expired["id"]), expired["upload_url"].split("token=")[1], pdf
            )
        with pytest.raises(Conflict):
            await files.complete(one, uuid.UUID(expired["id"]))
        assert (await svc.documents(one))[0]["status"] == "pending"
    finally:
        await engine.dispose()


async def test_recovery_capability_never_becomes_account_access(
    test_database_url: str,
    truncate_tables: None,
    test_settings: Settings,
) -> None:
    engine = create_async_engine(test_database_url)
    sessions = create_sessionmaker(engine)
    clock = FrozenClock(CLOCK.now())
    one, _two, _ = await setup(sessions, clock)

    class OTP:
        pass

    recovery = PhoneChangeService(sessions, OTP(), "fixture-secret" * 5, clock, Registry())  # type: ignore[arg-type]
    request_id = uuid.uuid4()
    async with UnitOfWork(sessions) as uow:
        uow.session.raw.add(
            PhoneChangeRequest(
                id=request_id,
                user_id=one,
                masked_target="+91******0003",
                target_phone_hmac="x" * 64,
                state="under_review",
                expires_at=clock.now() + dt.timedelta(days=7),
                new_phone_verified_at=clock.now(),
                reason="lost_phone_evidence:awaiting_documents",
            )
        )
    try:
        async with UnitOfWork(sessions) as uow:
            row = (
                await uow.session.execute(
                    select(PhoneChangeRequest).where(PhoneChangeRequest.id == request_id)
                )
            ).scalar_one()
            token = recovery._recovery_capability(row)
        assert (await recovery.recovery_request(request_id, token))["state"] == "under_review"
        with pytest.raises(Unauthorized):
            await recovery.recovery_request(uuid.uuid4(), token)
        with pytest.raises(Unauthorized):
            await recovery.recovery_request(request_id, token + "x")
        with pytest.raises(Unauthorized):
            await recovery.attach_recovery_evidence(request_id, token, uuid.uuid4(), "other_id")
        with pytest.raises(ValidationFailed):
            await recovery.attach_recovery_evidence(
                request_id, token, uuid.uuid4(), "bank_statement"
            )
        clock.advance(days=1)
        with pytest.raises(Unauthorized):
            await recovery.recovery_request(request_id, token)
        async with UnitOfWork(sessions) as uow:
            user = (await uow.session.execute(select(User).where(User.id == one))).scalar_one()
            row = (
                await uow.session.execute(
                    select(PhoneChangeRequest).where(PhoneChangeRequest.id == request_id)
                )
            ).scalar_one()
            assert row.state == "under_review" and user.phone_e164 == "+916000000001"
    finally:
        await engine.dispose()


async def test_invalid_checksum_and_unavailable_scanner_never_expose_file(
    test_database_url: str,
    truncate_tables: None,
    test_settings: Settings,
    tmp_path: Path,
) -> None:
    engine = create_async_engine(test_database_url)
    sessions = create_sessionmaker(engine)
    clock = FrozenClock(CLOCK.now())
    one, _, _ = await setup(sessions, clock)
    storage = LocalStorage("synthetic-secret" * 5, tmp_path)
    pdf = b"%PDF-1.4\n1 0 obj <<>> endobj\n%%EOF"

    class ScannerDown:
        async def scan(self, content: bytes) -> tuple[str, str]:
            raise ServiceUnavailable(details={"reason": "scanner_unavailable"})

    try:
        files = FileService(sessions, clock, test_settings, storage, ScannerDown())
        for expected, failure in (
            ("f" * 64, ValidationFailed),
            (hashlib.sha256(pdf).hexdigest(), ServiceUnavailable),
        ):
            intent = await files.intent(one, "id_document", "application/pdf", len(pdf), expected)
            file_id = uuid.UUID(intent["id"])
            await files.staging(file_id, intent["upload_url"].split("token=")[1], pdf)
            with pytest.raises(failure):
                await files.complete(one, file_id)
            with pytest.raises(NotFound):
                await files.url(one, file_id)
            async with UnitOfWork(sessions) as uow:
                from app.db.models.identity import File

                row = (
                    await uow.session.execute(select(File).where(File.id == file_id))
                ).scalar_one()
                assert row.scanned_status == "pending" and row.scan_sha256 is None
    finally:
        await engine.dispose()


async def test_file_finalization_failure_and_retry_preserve_immutable_bytes(
    test_database_url: str,
    truncate_tables: None,
    test_settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real DB rollback after a local write leaves only an orphan, never clean metadata."""
    from app.db.models.identity import File
    from sqlalchemy.exc import DBAPIError

    engine = create_async_engine(test_database_url, pool_size=5)
    sessions = create_sessionmaker(engine)
    clock = FrozenClock(CLOCK.now())
    storage = LocalStorage("synthetic-private-secret" * 3, tmp_path)
    files = FileService(sessions, clock, test_settings, storage, Scanner())
    content = b"%PDF-1.4\n1 0 obj <<>> endobj\n%%EOF"
    digest = hashlib.sha256(content).hexdigest()
    original_put = storage.put_final
    try:
        one, _two, _refs = await setup(sessions, clock)
        # A DB intent survives upload authorization failure; no object is exposed.
        original_url = storage.upload_url

        async def url_unavailable(*_args: Any, **_kwargs: Any) -> str:
            raise OSError("synthetic storage unavailable")

        monkeypatch.setattr(storage, "upload_url", url_unavailable)
        with pytest.raises(OSError):
            await files.intent(one, "id_document", "application/pdf", len(content), digest)
        monkeypatch.setattr(storage, "upload_url", original_url)
        async with UnitOfWork(sessions) as uow:
            abandoned = (
                await uow.session.execute(select(File).where(File.owner_user_id == one))
            ).scalar_one()
            assert abandoned.scanned_status == "pending" and abandoned.scan_sha256 is None

        intent = await files.intent(one, "id_document", "application/pdf", len(content), digest)
        file_id = uuid.UUID(intent["id"])
        token = intent["upload_url"].split("token=")[1]
        await files.staging(file_id, token, content)

        async def storage_unavailable(*_args: Any, **_kwargs: Any) -> None:
            raise OSError("synthetic storage write failure")

        monkeypatch.setattr(storage, "put_final", storage_unavailable)
        with pytest.raises(OSError):
            await files.complete(one, file_id)
        monkeypatch.setattr(storage, "put_final", original_put)
        async with UnitOfWork(sessions) as uow:
            pending = (
                await uow.session.execute(select(File).where(File.id == file_id))
            ).scalar_one()
            final_key = pending.storage_key
            assert pending.scanned_status == "pending" and pending.scan_sha256 is None
        assert not storage._path(final_key).exists()

        # Interrupted local final write: a truncated immutable object cannot be
        # accepted on retry, and its pending DB row remains unexposed for manual
        # reconciliation rather than being marked clean.
        partial = await files.intent(one, "id_document", "application/pdf", len(content), digest)
        partial_id = uuid.UUID(partial["id"])
        await files.staging(partial_id, partial["upload_url"].split("token=")[1], content)
        async with UnitOfWork(sessions) as uow:
            partial_row = (
                await uow.session.execute(select(File).where(File.id == partial_id))
            ).scalar_one()
            partial_key = partial_row.storage_key
        await storage.put_final(partial_key, content[:8])
        with pytest.raises(Conflict):
            await files.complete(one, partial_id)
        with pytest.raises(NotFound):
            await files.url(one, partial_id)
        async with UnitOfWork(sessions) as uow:
            partial_row = (
                await uow.session.execute(select(File).where(File.id == partial_id))
            ).scalar_one()
            assert partial_row.scanned_status == "pending" and partial_row.scan_sha256 is None
        assert storage._path(partial_key).read_bytes() == content[:8]

        async with engine.begin() as connection:
            await connection.execute(
                text("""
                CREATE FUNCTION test_block_file_clean() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'synthetic commit failure'; END $$
            """)
            )
            await connection.execute(
                text("""
                CREATE TRIGGER test_block_file_clean BEFORE UPDATE ON files
                FOR EACH ROW WHEN (NEW.scanned_status = 'clean')
                EXECUTE FUNCTION test_block_file_clean()
            """)
            )
        with pytest.raises(DBAPIError):
            await files.complete(one, file_id)
        assert storage._path(final_key).read_bytes() == content  # unreferenced final object
        async with UnitOfWork(sessions) as uow:
            pending = (
                await uow.session.execute(select(File).where(File.id == file_id))
            ).scalar_one()
            assert pending.scanned_status == "pending" and pending.scan_sha256 is None
        with pytest.raises(NotFound):
            await files.url(one, file_id)
        async with engine.begin() as connection:
            await connection.execute(text("DROP TRIGGER test_block_file_clean ON files"))
            await connection.execute(text("DROP FUNCTION test_block_file_clean()"))
        # Retrying compares the existing immutable final object with the staged
        # content, then commits the formerly pending row. No second final is created.
        outcomes = await asyncio.gather(files.complete(one, file_id), files.complete(one, file_id))
        assert all(result == {"id": str(file_id), "status": "clean"} for result in outcomes)
        assert {path.name for path in (tmp_path / "final").iterdir()} == {
            storage._path(final_key).name,
            storage._path(partial_key).name,
        }
        with pytest.raises(NotFound):
            await files.staging(file_id, token, b"%PDF-1.4\nDIFFERENT\n%%EOF")
        assert storage._path(final_key).read_bytes() == content
        link = await files.url(one, file_id)
        assert (await files.download(file_id, link["download_url"].split("token=")[1]))[
            0
        ] == content
    finally:
        async with engine.begin() as connection:
            await connection.execute(text("DROP TRIGGER IF EXISTS test_block_file_clean ON files"))
            await connection.execute(text("DROP FUNCTION IF EXISTS test_block_file_clean()"))
        await engine.dispose()
