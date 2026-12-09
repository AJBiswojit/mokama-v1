"""Boundaries that must fail before any DB/storage side effects."""

from __future__ import annotations

import datetime as dt
import uuid
from pathlib import Path

import pytest
from app.core.config import AppEnv, ConfigurationError, Settings, StorageBackend
from app.core.errors import ServiceUnavailable, Unauthorized, ValidationFailed
from app.modules.users.service import adult_eligible, notice_catalogue
from app.modules.users.storage import (
    LocalStorage,
    check_signature,
    new_key,
    signed,
    validate_content,
)


@pytest.mark.parametrize(
    "dob,today,expected",
    [
        (dt.date(2008, 12, 9), dt.date(2026, 12, 9), True),
        (dt.date(2008, 12, 10), dt.date(2026, 12, 9), False),
        (dt.date(2008, 12, 8), dt.date(2026, 12, 9), True),
        (dt.date(2008, 2, 29), dt.date(2026, 2, 28), False),
        (dt.date(2008, 2, 29), dt.date(2026, 3, 1), True),
    ],
)
def test_calendar_adult_threshold(dob: dt.date, today: dt.date, expected: bool) -> None:
    assert adult_eligible(dob, today) is expected


@pytest.mark.parametrize("dob", [dt.date(2026, 12, 10), dt.date(1899, 12, 9)])
def test_invalid_dob_rejected(dob: dt.date) -> None:
    with pytest.raises(ValidationFailed):
        adult_eligible(dob, dt.date(2026, 12, 9))


def test_synthetic_notices_never_enable_production() -> None:
    assert {n["version"] for n in notice_catalogue("test")} == {"terms-test-v1", "privacy-test-v1"}
    assert notice_catalogue("prod") == []


def test_local_storage_rejects_traversal_and_signature_mismatch(tmp_path: object) -> None:
    from pathlib import Path

    store = LocalStorage("secret-" * 10, Path(str(tmp_path)))
    for key in ("../other", "staging/../other", "final/x", "staging/" + "f" * 63 + "x"):
        with pytest.raises(ValidationFailed):
            store._path(key)
    file_id = uuid.uuid4()
    token = signed("secret-" * 10, "upload", file_id, 300)
    check_signature("secret-" * 10, "upload", file_id, token, 300)
    for wrong_id, scope, now in [
        (uuid.uuid4(), "upload", 300),
        (file_id, "download", 300),
        (file_id, "upload", 301),
    ]:
        with pytest.raises(Unauthorized):
            check_signature("secret-" * 10, scope, wrong_id, token, now)
    assert store._path(new_key("staging")).parent.name == "staging"


@pytest.mark.parametrize(
    "content,typ",
    [
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"%PDF-1.7\n", "application/pdf"),
        (b"\xff\xd8bad", "image/jpeg"),
        (b"RIFF" + b"x" * 20, "image/webp"),
        (b"malware", "application/octet-stream"),
    ],
)
def test_actual_content_rejects_mismatch(content: bytes, typ: str) -> None:
    with pytest.raises(ValidationFailed):
        validate_content(content, typ)


def test_production_storage_no_local_fallback() -> None:
    from app.modules.users.storage import make_storage

    settings = Settings(_env_file=None, app_env=AppEnv.TEST, storage_backend=StorageBackend.LOCAL)
    assert isinstance(make_storage(settings), LocalStorage)
    # Configuration itself refuses production local storage, before any request.
    with pytest.raises(ConfigurationError):
        Settings(_env_file=None, app_env=AppEnv.PROD, storage_backend=StorageBackend.LOCAL)


async def test_s3_adapter_requires_object_version_and_binds_download() -> None:
    from app.modules.users.storage import S3Storage

    class S3Fake:
        def __init__(self) -> None:
            self.version: str | None = "v1"
            self.calls: list[tuple[str, dict[str, object]]] = []

        def put_object(self, **kwargs: object) -> dict[str, str]:
            self.calls.append(("put", kwargs))
            return {"VersionId": self.version} if self.version else {}

        def generate_presigned_url(self, operation: str, **kwargs: object) -> str:
            self.calls.append((operation, kwargs))
            return "https://synthetic.invalid/versioned"

    adapter = object.__new__(S3Storage)
    fake = S3Fake()
    adapter.client = fake
    adapter.bucket = "synthetic-test-bucket"
    upload_url = await adapter.upload_url(
        uuid.uuid4(), "staging/" + "a" * 64, 300, 7, "application/pdf"
    )
    assert upload_url == "https://synthetic.invalid/versioned"
    assert fake.calls[-1][1]["Params"]["ContentLength"] == 7  # type: ignore[index]
    assert fake.calls[-1][1]["Params"]["ContentType"] == "application/pdf"  # type: ignore[index]
    assert await adapter.put_final("final/" + "a" * 64, b"checked") == "v1"
    assert fake.calls[-1][1]["IfNoneMatch"] == "*"
    assert (
        await adapter.download_url(uuid.uuid4(), "final/" + "a" * 64, 0, "v1")
        == "https://synthetic.invalid/versioned"
    )
    assert fake.calls[-1][1]["Params"]["VersionId"] == "v1"  # type: ignore[index]
    fake.version = None
    with pytest.raises(ServiceUnavailable):
        await adapter.put_final("final/" + "b" * 64, b"checked")


async def test_local_storage_rejects_symlinked_ancestors_and_objects(tmp_path: Path) -> None:
    root = tmp_path / "private"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    store = LocalStorage("secret-" * 10, root)
    staging_key = "staging/" + "a" * 64
    (root / "staging").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(OSError):
        await store.write_staging(staging_key, b"private")
    assert list(elsewhere.iterdir()) == []
    (root / "staging").unlink()
    final_key = "final/" + "b" * 64
    (root / "final").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(OSError):
        await store.put_final(final_key, b"private")
    assert list(elsewhere.iterdir()) == []
    (root / "final").unlink()
    (root / "final").mkdir()
    (root / "final" / ("b" * 64)).symlink_to(elsewhere / "target")
    with pytest.raises(OSError):
        await store.read(final_key, 100)
    (tmp_path / "alias").symlink_to(root, target_is_directory=True)
    with pytest.raises(OSError):
        LocalStorage("secret-" * 10, tmp_path / "alias")
