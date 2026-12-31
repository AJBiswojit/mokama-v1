"""Bounded multipart reader for POST /ai/stt (pure, no database, no Redis)."""

from __future__ import annotations

import tempfile
from collections.abc import AsyncIterator
from typing import Any

import pytest
from app.core.errors import ValidationFailed
from app.modules.ai.sarvam.contract import AppLocale
from app.modules.ai.speech_upload import read_speech_upload

from tests.unit.speech_fixtures import multipart, wav_bytes


async def _chunks(data: bytes, size: int = 4096) -> AsyncIterator[bytes]:
    for start in range(0, len(data), size):
        yield data[start : start + size]


def _reason(error: ValidationFailed) -> str:
    return str(error.details["errors"][0]["reason"])


async def _read(body: bytes, content_type: str) -> Any:
    return await read_speech_upload(_chunks(body), content_type)


@pytest.fixture(autouse=True)
def _no_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Evidence that nothing is spooled: any temporary-file creation fails the test."""

    def refuse(*_a: object, **_k: object) -> None:
        raise AssertionError("speech upload must never create a temporary file")

    monkeypatch.setattr(tempfile, "SpooledTemporaryFile", refuse)
    monkeypatch.setattr(tempfile, "TemporaryFile", refuse)
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", refuse)


@pytest.mark.parametrize(
    ("code", "locale"),
    [("en", AppLocale.EN), ("hi", AppLocale.HI), ("or", AppLocale.OR)],
)
async def test_valid_upload_yields_audio_and_application_locale(
    code: str, locale: AppLocale
) -> None:
    audio = wav_bytes(16_000)
    body, ctype = multipart(audio, language=code)
    upload = await _read(body, ctype)
    assert upload.audio == audio
    assert upload.language is locale
    assert upload.part_media_type == "audio/wav"


async def test_filename_and_declared_type_are_passed_on_not_trusted_here() -> None:
    body, ctype = multipart(wav_bytes(100), filename="../../evil.exe", file_type="audio/mpeg")
    upload = await _read(body, ctype)
    assert upload.part_media_type == "audio/mpeg"  # refused later by inspect_wav, not here


@pytest.mark.parametrize("language", ["fr", "OR", "od-IN", "", "en-IN"])
async def test_unsupported_language_is_refused(language: str) -> None:
    body, ctype = multipart(wav_bytes(100), language=language)
    with pytest.raises(ValidationFailed) as caught:
        await _read(body, ctype)
    assert _reason(caught.value) == "unsupported_language"


async def test_non_multipart_content_type_is_refused() -> None:
    with pytest.raises(ValidationFailed):
        await _read(b"{}", "application/json")


async def test_missing_boundary_is_refused() -> None:
    with pytest.raises(ValidationFailed):
        await _read(b"", "multipart/form-data")


async def test_unexpected_extra_field_is_refused() -> None:
    body, ctype = multipart(wav_bytes(100), extra=(("note", "x"),))
    with pytest.raises(ValidationFailed) as caught:
        await _read(body, ctype)
    assert _reason(caught.value) == "too_many_parts"  # a third part is refused on arrival


async def test_duplicate_language_part_is_refused() -> None:
    body, ctype = multipart(wav_bytes(100), language="en", extra=(("language", "hi"),))
    with pytest.raises(ValidationFailed):
        await _read(body, ctype)


async def test_missing_language_part_is_refused() -> None:
    audio = wav_bytes(100)
    _, ctype = multipart(audio)
    body = (
        b"--mokamaSTTboundary\r\n"
        b'Content-Disposition: form-data; name="file"; filename="a.wav"\r\n'
        b"Content-Type: audio/wav\r\n\r\n" + audio + b"\r\n--mokamaSTTboundary--\r\n"
    )
    with pytest.raises(ValidationFailed) as caught:
        await _read(body, ctype)
    assert _reason(caught.value) == "missing_part"


async def test_truncated_body_is_refused_not_repaired() -> None:
    body, ctype = multipart(wav_bytes(1_000))
    with pytest.raises(ValidationFailed) as caught:
        await _read(body[: len(body) // 2], ctype)
    assert _reason(caught.value) == "truncated"


async def test_oversized_body_is_refused_before_the_whole_body_is_read() -> None:
    """The reader stops at the first chunk past the limit. It never buffers the rest."""
    prefix = (
        b"--mokamaSTTboundary\r\n"
        b'Content-Disposition: form-data; name="file"; filename="a.wav"\r\n'
        b"Content-Type: audio/wav\r\n\r\n"
    )
    chunk = b"\x00" * (256 * 1024)
    consumed = 0

    async def endless() -> AsyncIterator[bytes]:
        nonlocal consumed
        yield prefix
        # 40 chunks = 10 MiB: well past the 6 MiB + overhead limit.
        for _ in range(40):
            consumed += 1
            yield chunk

    with pytest.raises(ValidationFailed) as caught:
        await read_speech_upload(endless(), "multipart/form-data; boundary=mokamaSTTboundary")
    assert _reason(caught.value) == "too_large"
    assert consumed < 40  # stopped early: memory stayed bounded


async def test_audio_part_over_the_audio_limit_is_refused() -> None:
    from app.modules.ai.sarvam.contract import STT_MAX_UPLOAD_BYTES

    body, ctype = multipart(b"\x00" * (STT_MAX_UPLOAD_BYTES + 1))
    with pytest.raises(ValidationFailed) as caught:
        await _read(body, ctype)
    assert _reason(caught.value) in {"too_large"}


async def test_bytes_arrive_intact_in_small_chunks() -> None:
    audio = wav_bytes(3_333)
    body, ctype = multipart(audio, language="hi")
    upload = await read_speech_upload(_chunks(body, size=7), ctype)
    assert upload.audio == audio


async def test_oversized_filename_is_refused_by_the_header_bound() -> None:
    """A filename far beyond the part-header bound is refused. The filename is never trusted."""
    body, ctype = multipart(wav_bytes(1_000), filename="a" * 12_000 + ".wav")
    with pytest.raises(ValidationFailed):
        await _read(body, ctype)


async def test_oversized_part_header_is_refused() -> None:
    boundary = "mokamaSTTboundary"
    header = b"X-Padding: " + b"p" * 9_000 + b"\r\n"
    body = (
        f"--{boundary}\r\n".encode()
        + b'Content-Disposition: form-data; name="file"; filename="a.wav"\r\n'
        + header
        + b"Content-Type: audio/wav\r\n\r\n"
        + wav_bytes(1_000)
        + f"\r\n--{boundary}\r\n".encode()
        + b'Content-Disposition: form-data; name="language"\r\n\r\nen\r\n'
        + f"--{boundary}--\r\n".encode()
    )
    with pytest.raises(ValidationFailed):
        await _read(body, f"multipart/form-data; boundary={boundary}")


async def test_truncated_final_boundary_is_refused_not_completed() -> None:
    body, ctype = multipart(wav_bytes(1_000))
    closing = b"--mokamaSTTboundary--\r\n"
    assert body.endswith(closing)
    with pytest.raises(ValidationFailed):
        await _read(body[: -len(closing)], ctype)


async def test_duplicate_audio_part_is_refused() -> None:
    body, ctype = multipart(wav_bytes(1_000), extra=(("file", "second"),))
    with pytest.raises(ValidationFailed):
        await _read(body, ctype)


def test_reader_takes_no_content_length_input() -> None:
    """Declared sizes are never an input. Only the byte stream and the content type are read."""
    import inspect

    parameters = list(inspect.signature(read_speech_upload).parameters)
    assert parameters == ["stream", "content_type"]
