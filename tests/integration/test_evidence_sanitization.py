"""Prompt 17 final correction §2 (OD-7): dispute-evidence image metadata
sanitization. The original upload must never be served cross-party; only a
bounds-checked, metadata-free re-encode (EXIF/GPS/XMP/IPTC/ICC stripped,
orientation baked into pixels) may be signed. Failures close, never fall
back. Tests verify the actual derivative bytes stored/served."""

from __future__ import annotations

import io
import struct
import uuid
import zlib
from typing import Any

import pytest
from app.core.errors import ServiceUnavailable
from app.core.images import MAX_INPUT_BYTES, ImageRejectedError, sanitize_evidence_image
from app.core.security import sha256_hex
from app.core.uow import UnitOfWork
from app.db.models.disputes import DisputeEvidence
from app.db.models.identity import File
from app.modules.disputes import service as disputes
from PIL import Image, PngImagePlugin
from PIL.TiffImagePlugin import IFDRational
from sqlalchemy import select

from tests.integration.test_disputes import _raise, daily_booking

pytestmark = pytest.mark.integration


def _jpeg_with_metadata() -> bytes:
    """40x20 red JPEG: orientation 6, GPS IFD, XMP, comment, ICC, thumbnail."""
    image = Image.new("RGB", (40, 20), (200, 30, 30))
    exif = Image.Exif()
    exif[274] = 6  # rotate 90 CW when displayed
    exif.get_ifd(0x8825).update(
        {
            1: b"N",
            2: (IFDRational(37), IFDRational(46), IFDRational(0)),
            3: b"E",
            4: (IFDRational(122), IFDRational(2), IFDRational(0)),
        }
    )
    buffer = io.BytesIO()
    image.save(
        buffer,
        format="JPEG",
        quality=90,
        exif=exif,
        comment=b"device-comment-secret",
        icc_profile=b"icc-secret-profile",
        xmp=b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF/></x:xmpmeta>',
    )
    return buffer.getvalue()


def _png_with_text() -> bytes:
    image = Image.new("RGB", (30, 30), (10, 10, 200))
    info = PngImagePlugin.PngInfo()
    info.add_text("GPS", "37.462,-122.02")
    info.add_text("Author", "worker-device-serial")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", pnginfo=info)
    return buffer.getvalue()


def _header_bomb_png() -> bytes:
    """Minimal PNG whose IHDR claims 9000x9000 (81MP) with no pixel data."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", 9000, 9000, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


class _DictStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.put_count = 0

    async def download_url(
        self, file_id: uuid.UUID, key: str, until: int, version: str | None
    ) -> str:
        return f"https://files.example.test/{key}?exp={until}"

    async def read(self, key: str, limit: int, version: str | None = None) -> bytes:
        return self.objects[key][:limit]

    async def put_final(self, key: str, content: bytes) -> None:
        if key in self.objects:
            raise FileExistsError(key)
        self.put_count += 1
        self.objects[key] = content
        return None


# ---------------------------------------------------------------------------
# Sanitizer unit behaviour (actual bytes in/out)
# ---------------------------------------------------------------------------


def test_sanitizer_strips_jpeg_metadata_and_bakes_orientation() -> None:
    raw = _jpeg_with_metadata()
    source = Image.open(io.BytesIO(raw))
    assert source.getexif().get_ifd(0x8825), "fixture must carry GPS"
    assert source.size == (40, 20)

    clean, content_type = sanitize_evidence_image(raw)

    assert content_type == "image/jpeg"
    reopened = Image.open(io.BytesIO(clean))
    assert reopened.size == (20, 40), "orientation 6 rotates 40x20 -> 20x40"
    assert len(reopened.getexif()) == 0
    assert reopened.getexif().get_ifd(0x8825) == {}
    for secret in (b"device-comment-secret", b"icc-secret-profile", b"xmpmeta", b"Exif\x00\x00"):
        assert secret not in clean
    assert "icc_profile" not in reopened.info
    # Pixel content survives: the rotated frame is still the red source.
    pixel = reopened.convert("RGB").getpixel((2, 2))
    assert isinstance(pixel, tuple) and pixel[0] > 150


def test_sanitizer_strips_png_text_chunks() -> None:
    clean, content_type = sanitize_evidence_image(_png_with_text())
    assert content_type == "image/png"
    reopened = Image.open(io.BytesIO(clean))
    assert reopened.info.get("GPS") is None
    assert reopened.info.get("Author") is None
    assert b"37.462" not in clean
    assert b"worker-device-serial" not in clean
    assert reopened.convert("RGB").getpixel((5, 5)) == (10, 10, 200)


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"", "empty_image"),
        (b"this is not an image", "undecodable_image"),
    ],
)
def test_sanitizer_rejects_empty_and_junk(data: bytes, reason: str) -> None:
    with pytest.raises(ImageRejectedError) as exc:
        sanitize_evidence_image(data)
    assert exc.value.reason == reason


def test_sanitizer_rejects_animated_gif() -> None:
    buffer = io.BytesIO()
    Image.new("RGB", (10, 10)).save(
        buffer,
        format="GIF",
        save_all=True,
        append_images=[Image.new("RGB", (10, 10), (0, 0, 255))],
        duration=100,
        loop=0,
    )
    with pytest.raises(ImageRejectedError):
        sanitize_evidence_image(buffer.getvalue())


def test_sanitizer_rejects_tiff_at_format_allowlist() -> None:
    """TIFF is outside the approved evidence formats and is refused from the
    header alone (unsupported_format), before any pixel decoding."""
    buffer = io.BytesIO()
    Image.new("RGB", (10, 10), (1, 2, 3)).save(buffer, format="TIFF")
    with pytest.raises(ImageRejectedError) as exc:
        sanitize_evidence_image(buffer.getvalue())
    assert exc.value.reason == "unsupported_format"


def test_sanitizer_rejects_animated_webp_before_decode() -> None:
    """WEBP is allowlisted, but animation is not: frame count is checked from
    the header and multi-frame input never reaches pixel decoding."""
    buffer = io.BytesIO()
    Image.new("RGB", (10, 10), (255, 0, 0)).save(
        buffer,
        format="WEBP",
        save_all=True,
        append_images=[Image.new("RGB", (10, 10), (0, 0, 255))],
        duration=100,
        loop=0,
    )
    probe = Image.open(io.BytesIO(buffer.getvalue()))
    assert getattr(probe, "n_frames", 1) == 2  # fixture really is animated
    with pytest.raises(ImageRejectedError) as exc:
        sanitize_evidence_image(buffer.getvalue())
    assert exc.value.reason == "animated_image_rejected"


def test_sanitizer_rejects_dimension_bomb_before_decode() -> None:
    with pytest.raises(ImageRejectedError) as exc:
        sanitize_evidence_image(_header_bomb_png())
    assert exc.value.reason == "image_too_large"


def test_sanitizer_rejects_oversize_input() -> None:
    with pytest.raises(ImageRejectedError) as exc:
        sanitize_evidence_image(b"\x89PNG" + b"\x00" * MAX_INPUT_BYTES)
    assert exc.value.reason == "image_too_large"


# ---------------------------------------------------------------------------
# Service behaviour: only the derivative is ever signed (OD-7)
# ---------------------------------------------------------------------------


async def _evidence_with_bytes(
    sessionmaker: Any, frozen_clock: Any, raw: bytes, *, key: str
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, dict[str, Any]]:
    ids = await daily_booking(sessionmaker, frozen_clock)
    view = await _raise(sessionmaker, frozen_clock, actor=ids["worker"], unit_id=ids["days"][0])
    dispute_id = uuid.UUID(view["id"])
    file_row = File(
        id=uuid.uuid4(),
        owner_user_id=ids["worker"],
        purpose="dispute_evidence",
        storage_key=key,
        content_type="image/jpeg",
        size_bytes=len(raw),
        sha256="e" * 64,
        scanned_status="clean",
        scan_sha256="e" * 64,
        is_private=True,
    )
    async with UnitOfWork(sessionmaker) as uow:
        uow.session.raw.add(file_row)
        await uow.session.flush()
        await disputes.attach_evidence(
            uow.session,
            dispute_id,
            actor_id=ids["worker"],
            file_id=file_row.id,
            note="withheld wages photo",
            now=frozen_clock.now(),
            production=False,
        )
    async with UnitOfWork(sessionmaker) as uow:
        evidence_id = (
            await uow.session.execute(
                select(DisputeEvidence.id).where(DisputeEvidence.dispute_id == dispute_id)
            )
        ).scalar_one()
    return dispute_id, evidence_id, ids["employer"], {"file_id": file_row.id}


async def test_counterparty_receives_only_sanitized_derivative(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    raw = _jpeg_with_metadata()
    key = "final/evidence-jpeg-1"
    dispute_id, evidence_id, employer_id, extra = await _evidence_with_bytes(
        sessionmaker, frozen_clock, raw, key=key
    )
    storage = _DictStorage()
    storage.objects[key] = raw

    granted = await disputes.evidence_url(
        sessionmaker,
        dispute_id,
        evidence_id,
        actor_id=employer_id,
        admin_role=None,
        now=frozen_clock.now(),
        storage=storage,
        production=False,
        storage_backend="memory",
    )

    derivative_key = "final/" + sha256_hex(str(extra["file_id"]))
    assert granted["download_url"] == (
        f"https://files.example.test/{derivative_key}"
        f"?exp={int(frozen_clock.now().timestamp()) + 60}"
    )
    assert key not in granted["download_url"]
    # The bytes behind the signed URL are metadata-free.
    served = storage.objects[derivative_key]
    reopened = Image.open(io.BytesIO(served))
    assert reopened.size == (20, 40)
    assert len(reopened.getexif()) == 0
    assert b"device-comment-secret" not in served
    assert b"Exif\x00\x00" not in served
    # Original preserved privately, pointer recorded on the File row.
    assert storage.objects[key] == raw
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.scalar(select(File).where(File.id == extra["file_id"]))
        assert row is not None and row.sanitized_storage_key == derivative_key

    # Idempotent: a second display reuses the derivative (no rewrite).
    again = await disputes.evidence_url(
        sessionmaker,
        dispute_id,
        evidence_id,
        actor_id=employer_id,
        admin_role=None,
        now=frozen_clock.now(),
        storage=storage,
        production=False,
        storage_backend="memory",
    )
    assert again["download_url"] == granted["download_url"]
    assert storage.put_count == 1


async def test_evidence_url_fails_closed_on_unsanitizable_bytes(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    dispute_id, evidence_id, employer_id, extra = await _evidence_with_bytes(
        sessionmaker, frozen_clock, b"junk-not-an-image", key="final/evidence-junk-1"
    )
    storage = _DictStorage()
    storage.objects["final/evidence-junk-1"] = b"junk-not-an-image"

    with pytest.raises(ServiceUnavailable) as exc:
        await disputes.evidence_url(
            sessionmaker,
            dispute_id,
            evidence_id,
            actor_id=employer_id,
            admin_role=None,
            now=frozen_clock.now(),
            storage=storage,
            production=False,
            storage_backend="memory",
        )
    assert exc.value.details["reason"] == "evidence_sanitization_failed"
    # No silent fallback: nothing derivative-shaped was written or signed.
    assert storage.put_count == 0
    assert list(storage.objects) == ["final/evidence-junk-1"]
    async with UnitOfWork(sessionmaker) as uow:
        row = await uow.session.scalar(select(File).where(File.id == extra["file_id"]))
        assert row is not None and row.sanitized_storage_key is None


async def test_evidence_url_fails_closed_on_processing_error(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any, monkeypatch: Any
) -> None:
    raw = _jpeg_with_metadata()
    dispute_id, evidence_id, employer_id, _extra = await _evidence_with_bytes(
        sessionmaker, frozen_clock, raw, key="final/evidence-boom-1"
    )
    storage = _DictStorage()
    storage.objects["final/evidence-boom-1"] = raw

    def _boom(_data: bytes) -> tuple[bytes, str]:
        raise RuntimeError("decoder exploded")

    monkeypatch.setattr(disputes, "sanitize_evidence_image", _boom)
    with pytest.raises(ServiceUnavailable) as exc:
        await disputes.evidence_url(
            sessionmaker,
            dispute_id,
            evidence_id,
            actor_id=employer_id,
            admin_role=None,
            now=frozen_clock.now(),
            storage=storage,
            production=False,
            storage_backend="memory",
        )
    assert exc.value.details["reason"] == "evidence_sanitization_failed"
    assert storage.put_count == 0


async def test_evidence_url_fails_closed_when_original_missing(
    sessionmaker: Any, truncate_tables: None, frozen_clock: Any
) -> None:
    raw = _jpeg_with_metadata()
    dispute_id, evidence_id, employer_id, _extra = await _evidence_with_bytes(
        sessionmaker, frozen_clock, raw, key="final/evidence-missing-1"
    )
    storage = _DictStorage()  # original object absent from the store

    with pytest.raises(ServiceUnavailable) as exc:
        await disputes.evidence_url(
            sessionmaker,
            dispute_id,
            evidence_id,
            actor_id=employer_id,
            admin_role=None,
            now=frozen_clock.now(),
            storage=storage,
            production=False,
            storage_backend="memory",
        )
    assert exc.value.details["reason"] == "evidence_sanitization_failed"
