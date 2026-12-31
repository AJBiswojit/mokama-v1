"""Typed async provider contract for AI features, with a deterministic fake.

Production adapters (``app.modules.ai.sarvam``) and the fake implement the same ``LLMProvider``
protocol. Selection is dependency-injected through ``app.state``; nothing falls back silently from a
failed real provider to the fake.

Contract:

* ``complete`` is awaited outside every database transaction.
* ``before_attempt(n)`` is awaited before each wire attempt ``n``. Attempt 1 is already authorised
  by the caller; the hook is called for later attempts only. The caller can refuse the retry by
  raising, and the transport then stops without sending.
* An implementation may retry internally only for failures it can prove were never sent, and only
  up to ``max_attempts``. The caller reserves capacity for exactly that many attempts.
* A failure is ``NotSentError`` (or a ``ProviderFailureError`` with ``proven_not_sent``) only when
  the request provably never left the process. Anything else is UNKNOWN to the caller.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final, Protocol

BeforeAttempt = Callable[[int], Awaitable[None]]

#: Input overhead the fake assumes, mirroring the prompt prefix used by job parsing.
FAKE_INPUT_OVERHEAD_CHARS: Final = 600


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


@dataclass(frozen=True, slots=True)
class LLMRequest:
    """One logical completion. ``user_text`` is already sanitised by the caller."""

    feature: str
    user_text: str
    max_output_tokens: int
    timeout_seconds: float


class LLMProvider(Protocol):
    max_attempts: int
    input_overhead_chars: int

    async def complete(
        self, request: LLMRequest, *, before_attempt: BeforeAttempt | None = None
    ) -> LLMResult: ...


class FakeLLMProvider:
    """Scripted, deterministic provider. Records each wire attempt so tests can prove what was sent.

    It honours the same retry contract as the Sarvam transport: it retries only ``NotSentError``, up
    to ``max_attempts``, and it calls ``before_attempt`` before every attempt after the first.
    """

    def __init__(
        self,
        respond: Callable[[str], LLMResult] | LLMResult | BaseException,
        *,
        max_attempts: int = 1,
    ) -> None:
        if not 1 <= max_attempts <= 3:
            raise ValueError("max_attempts must be between 1 and 3")
        self._respond = respond
        self.max_attempts = max_attempts
        self.input_overhead_chars = FAKE_INPUT_OVERHEAD_CHARS
        self.calls: list[str] = []

    def _outcome(self, text: str) -> LLMResult:
        if isinstance(self._respond, BaseException):
            raise self._respond
        if isinstance(self._respond, LLMResult):
            return self._respond
        return self._respond(text)

    async def complete(
        self, request: LLMRequest, *, before_attempt: BeforeAttempt | None = None
    ) -> LLMResult:
        last: NotSentError | None = None
        for attempt in range(1, self.max_attempts + 1):
            if attempt > 1 and before_attempt is not None:
                await before_attempt(attempt)
            self.calls.append(request.user_text)
            try:
                return self._outcome(request.user_text)
            except NotSentError as exc:
                last = exc
        assert last is not None  # the loop always runs at least once
        raise last
