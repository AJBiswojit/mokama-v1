"""WAV validation for speech-to-text and TTS output. Synthetic bytes only; no audio dependency.

Every fixture is built here from documented RIFF fields, so each refusal is tied to one defect.
"""

from __future__ import annotations

import struct
from typing import Any

import pytest
from app.modules.ai.sarvam.failures import FailureKind, ProviderFailureError
from app.modules.ai.sarvam.stt import (
    WavError,
    inspect_wav,
    validate_wav_structure,
)


def _chunk(chunk_id: bytes, body: bytes, *, declared: int | None = None) -> bytes:
    size = len(body) if declared is None else declared
    pad = b"\x00" if len(body) % 2 else b""
    return chunk_id + struct.pack("<I", size) + body + pad


def _fmt(
    *,
    channels: int = 1,
    rate: int = 16_000,
    bits: int = 16,
    tag: int = 1,
    block_align: int | None = None,
    byte_rate: int | None = None,
) -> bytes:
    align = channels * bits // 8 if block_align is None else block_align
    rate_bytes = rate * align if byte_rate is None else byte_rate
    body = struct.pack("<HHIIHH", tag, channels, rate, rate_bytes, align, bits)
    return _chunk(b"fmt ", body)


def _wav(
    *,
    frames: int = 16_000,
    channels: int = 1,
    rate: int = 16_000,
    bits: int = 16,
    tag: int = 1,
    data_declared: int | None = None,
    riff_declared: int | None = None,
    fmt: bytes | None = None,
    data_bytes: bytes | None = None,
    byte_rate: int | None = None,
    block_align: int | None = None,
) -> bytes:
    align = channels * bits // 8 if block_align is None else block_align
    payload = b"\x00" * (frames * align) if data_bytes is None else data_bytes
    body = (
        fmt
        if fmt is not None
        else _fmt(
            channels=channels,
            rate=rate,
            bits=bits,
            tag=tag,
            block_align=block_align,
            byte_rate=byte_rate,
        )
    )
    body += _chunk(b"data", payload, declared=data_declared)
    riff_size = len(b"WAVE") + len(body) if riff_declared is None else riff_declared
    return b"RIFF" + struct.pack("<I", riff_size) + b"WAVE" + body


def _refused(data: bytes, media: str = "audio/wav") -> None:
    with pytest.raises(ProviderFailureError) as caught:
        inspect_wav(data, media)
    assert caught.value.kind is FailureKind.INPUT_REFUSED
    assert caught.value.proven_not_sent is True  # a local refusal never reaches the provider


def test_valid_mono_and_stereo_wav_are_accepted_with_exact_structure() -> None:
    info = inspect_wav(_wav(frames=16_000), "audio/wav")
    assert (info.sample_rate, info.channels, info.frames) == (16_000, 1, 16_000)
    stereo = inspect_wav(_wav(frames=8_000, channels=2, rate=48_000), "audio/x-wav")
    assert (stereo.channels, stereo.sample_rate) == (2, 48_000)


def test_exact_thirty_second_boundary_is_accepted_and_one_frame_over_is_refused() -> None:
    assert inspect_wav(_wav(frames=30 * 8_000, rate=8_000), "audio/wav").frames == 240_000
    _refused(_wav(frames=30 * 8_000 + 1, rate=8_000))


def test_extensible_pcm_is_accepted_and_non_pcm_subformat_is_refused() -> None:
    body = struct.pack("<HHIIHH", 0xFFFE, 1, 16_000, 32_000, 2, 16)
    extension = struct.pack("<HHI", 22, 16, 4) + b"\x01\x00" + b"\x00" * 14
    accepted = _wav(fmt=_chunk(b"fmt ", body + extension))
    assert inspect_wav(accepted, "audio/wav").frames == 16_000
    float_ext = struct.pack("<HHI", 22, 16, 4) + b"\x03\x00" + b"\x00" * 14
    _refused(_wav(fmt=_chunk(b"fmt ", body + float_ext)))


@pytest.mark.parametrize(
    ("kwargs", "label"),
    [
        ({"rate": 7_999}, "rate_below_minimum"),
        ({"rate": 48_001}, "rate_above_maximum"),
        ({"channels": 3}, "three_channels"),
        ({"bits": 8}, "eight_bit"),
        ({"bits": 24}, "twenty_four_bit"),
        ({"tag": 3}, "ieee_float"),
        ({"frames": 0}, "zero_frames"),
        ({"data_bytes": b"\x00" * 3}, "partial_frame"),
        ({"byte_rate": 1}, "byte_rate_mismatch"),
        ({"block_align": 3}, "wrong_block_align"),
        ({"frames": 30 * 16_000 + 1}, "over_thirty_seconds"),
    ],
    ids=lambda v: v if isinstance(v, str) else "",
)
def test_unsupported_or_contradictory_headers_are_refused(
    kwargs: dict[str, Any], label: str
) -> None:
    _refused(_wav(**kwargs))


def test_declared_data_larger_than_the_bytes_present_is_truncation() -> None:
    truncated = _wav(frames=16_000)[:-1_000]
    _refused(truncated)


def test_riff_size_beyond_the_bytes_present_is_refused() -> None:
    data = _wav(frames=100)
    _refused(data[:10] + struct.pack("<I", len(data) + 500) + data[14:])


def test_trailing_bytes_beyond_one_pad_byte_are_refused_but_one_pad_is_accepted() -> None:
    base = _wav(frames=100)
    assert inspect_wav(base + b"\x00", "audio/wav").frames == 100
    _refused(base + b"junk-after-the-riff")


def test_data_chunk_declaring_more_than_the_riff_holds_is_refused() -> None:
    _refused(_wav(frames=100, data_declared=100 * 2 + 4_000))


def test_missing_fmt_or_data_and_fmt_after_data_are_refused() -> None:
    data_only = b"RIFF" + struct.pack("<I", 4 + 8 + 4) + b"WAVE" + _chunk(b"data", b"\x00\x00")
    _refused(data_only)
    fmt = _fmt()
    body = _chunk(b"data", b"\x00\x00") + fmt
    _refused(b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WAVE" + body)
    _refused(b"RIFF" + struct.pack("<I", 4) + b"WAVE")


def test_non_riff_empty_and_oversized_inputs_are_refused() -> None:
    _refused(b"")
    _refused(b"ID3" + b"\x00" * 100, "audio/wav")  # an MP3 with a misleading name is still refused
    _refused(_wav(), "audio/mpeg")  # contradictory media type
    _refused(_wav(), "application/octet-stream")
    oversized = _wav(frames=16_000) + b"\x00" * (6 * 1024 * 1024)
    _refused(oversized)


def test_structural_walker_reports_a_typed_error_not_a_crash() -> None:
    with pytest.raises(WavError):
        validate_wav_structure(b"RIFF\x04\x00\x00\x00WAVEjunk")
