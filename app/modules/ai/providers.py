"""Provider interfaces with deterministic fakes. No live inference is performed here.

A real Sarvam adapter is out of scope until the owner supplies credentials and approves spend.
Every adapter must raise ``NotSentError`` only when it can prove the request never left the
process; any other failure is treated as UNKNOWN by the caller.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol


class NotSentError(Exception):
    """The request was provably not transmitted (for example, a local validation failure)."""


@dataclass(frozen=True, slots=True)
class LLMUsage:
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int


@dataclass(frozen=True, slots=True)
class LLMResult:
    text: str
    usage: LLMUsage


class LLMProvider(Protocol):
    """Sends one completion. Implementations must never be called inside an open transaction."""

    def complete(self, *, prompt: str, max_output_tokens: int) -> LLMResult: ...


class FakeLLMProvider:
    """Scripted, deterministic provider. Records every call so tests can prove what was sent."""

    def __init__(self, respond: Callable[[str], LLMResult] | LLMResult | Exception) -> None:
        self._respond = respond
        self.calls: list[str] = []

    def complete(self, *, prompt: str, max_output_tokens: int) -> LLMResult:
        self.calls.append(prompt)
        if isinstance(self._respond, Exception):
            raise self._respond
        if isinstance(self._respond, LLMResult):
            return self._respond
        return self._respond(prompt)
