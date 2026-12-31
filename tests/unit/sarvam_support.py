"""Synthetic fixtures for offline Sarvam adapter tests. No real key, audio or network is used."""

from __future__ import annotations

import base64
import io
import wave
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

SYNTHETIC_KEY = "sk_test_synthetic_not_a_credential"


def wav_bytes(
    *, seconds: float = 1.0, rate: int = 16_000, channels: int = 1, width: int = 2
) -> bytes:
    """A deterministic silent PCM WAV built with the standard library."""
    frames = int(seconds * rate)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(width)
        handle.setframerate(rate)
        handle.writeframes(b"\x00" * frames * channels * width)
    return buffer.getvalue()


def audio_b64(data: bytes | None = None) -> str:
    return base64.b64encode(data if data is not None else wav_bytes()).decode("ascii")


@dataclass
class Recorder:
    """Records every request the transport would have put on the wire, and events in order."""

    responses: list[Callable[[httpx.Request], httpx.Response]] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)
    events: list[str] = field(default_factory=list)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.events.append("sent")
        index = min(len(self.requests) - 1, len(self.responses) - 1)
        return self.responses[index](request)


def ok_json(body: dict[str, object]) -> Callable[[httpx.Request], httpx.Response]:
    import json

    payload = json.dumps(body).encode()

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=payload, headers={"Content-Type": "application/json"})

    return respond


def raise_(exc: BaseException) -> Callable[[httpx.Request], httpx.Response]:
    def respond(_request: httpx.Request) -> httpx.Response:
        raise exc

    return respond


def status(
    code: int, headers: dict[str, str] | None = None
) -> Callable[[httpx.Request], httpx.Response]:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(code, content=b'{"error":"synthetic"}', headers=headers or {})

    return respond


class Clock:
    """Injected monotonic clock. ``sleep`` advances it instead of waiting."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
