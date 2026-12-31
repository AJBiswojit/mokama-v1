"""Synthetic speech fixtures. Silence only: no recorded audio, no real voice, no personal data."""

from __future__ import annotations

import struct


def wav_bytes(frames: int, *, rate: int = 16_000, channels: int = 1) -> bytes:
    """A valid 16-bit PCM WAV of ``frames`` frames of silence."""
    block = channels * 2
    data = b"\x00" * (frames * block)
    fmt = struct.pack("<HHIIHH", 1, channels, rate, rate * block, block, 16)
    body = b"WAVE" + b"fmt " + struct.pack("<I", 16) + fmt
    body += b"data" + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", len(body)) + body


def multipart(
    audio: bytes,
    *,
    language: str = "en",
    file_type: str = "audio/wav",
    filename: str = "clip.wav",
    boundary: str = "mokamaSTTboundary",
    extra: tuple[tuple[str, str], ...] = (),
) -> tuple[bytes, str]:
    """Build a multipart body and its Content-Type. The filename is never trusted by the app."""
    parts = [
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {file_type}\r\n\r\n"
    ]
    body = bytearray(parts[0].encode("latin-1") + audio + b"\r\n")
    fields = [("language", language), *extra]
    for name, value in fields:
        body += (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
        ).encode("latin-1")
    body += f"--{boundary}--\r\n".encode("latin-1")
    return bytes(body), f"multipart/form-data; boundary={boundary}"
