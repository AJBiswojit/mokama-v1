"""Structured logging, request correlation and recursive masking.

Prompt 00 shipped JSON output outside dev, human-readable output for local work,
and a request-id correlation slot on every line. Prompt 01 adds the masking
processor (Part B rule 10) and binds the correlation slot for non-HTTP callers.

The masking processor runs **before** rendering, on the event dict, so it
applies identically to JSON and console output and to ``extra=`` fields added by
stdlib loggers. It removes credentials, authorization headers, OTPs, tokens,
DSNs and phone numbers from arbitrarily nested structures - see
:func:`app.core.redaction.redact_event_dict`.
"""

from __future__ import annotations

import logging
import re
import sys

import structlog
from structlog.types import EventDict, Processor

from app.core.config import AppEnv, Settings
from app.core.redaction import REDACTED, redact_event_dict


def _add_app_env(settings: Settings) -> Processor:
    def processor(_logger: object, _name: str, event_dict: EventDict) -> EventDict:
        event_dict.setdefault("app_env", settings.app_env.value)
        return event_dict

    return processor


#: Secrets written *into* a formatted message: ``... with password hunter2``.
#: Field-based masking cannot see these because the credential is part of a
#: single string, and structured loggers lose the field boundary the moment a
#: stdlib caller uses ``%s`` substitution.
_INLINE_SECRET = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|otp|pin|authorization)\b"
    r"(\s*[=:]\s*|\s+(?=[^\s,;]+))"
    r"[^\s,;&\"']+"
)


def _mask_inline_secrets(text: str) -> str:
    return _INLINE_SECRET.sub(lambda m: f"{m.group(1)}={REDACTED}", text)


def _scrub_exception_payload(payload: dict[str, object]) -> dict[str, object]:
    """Strip frame *locals* from a ``dict_tracebacks`` payload and scrub messages.

    ``structlog.processors.dict_tracebacks`` serialises each frame's local
    variables. Those locals routinely hold the exact plaintext secret a request
    was handling - a password variable, an OTP, a raw request body - and because
    they are values of a key named after the *variable* (``pw``, ``otp_code``,
    ``body``) no key-based allowlist can catch them reliably. The safe move is to
    drop them: a traceback with file, line and function is what an engineer
    needs, and locals can be reproduced locally with a debugger.
    """
    frames = payload.get("frames")
    if isinstance(frames, list):
        for frame in frames:
            if isinstance(frame, dict):
                frame.pop("locals", None)
                frame.pop("pre_context", None)
                frame.pop("post_context", None)
    for key in ("exc_value", "exc_message", "message"):
        value = payload.get(key)
        if isinstance(value, str):
            payload[key] = _mask_inline_secrets(value)
    nested = payload.get("exceptions")
    if isinstance(nested, list):
        for item in nested:
            if isinstance(item, dict):
                _scrub_exception_payload(item)
    return payload


def _mask_sensitive(_logger: object, _name: str, event_dict: EventDict) -> EventDict:
    """structlog processor: redact every value in the event dict.

    Placed last before rendering so it also sees fields contributed by earlier
    processors (timestamps, log level, exception info). It must never raise: a
    logging failure inside a failure path is how incidents get worse.
    """
    try:
        redacted = redact_event_dict(dict(event_dict))
        event_value = redacted.get("event")
        if isinstance(event_value, str):
            redacted["event"] = _mask_inline_secrets(event_value)
        exception_value = redacted.get("exception")
        if isinstance(exception_value, list):
            for payload in exception_value:
                if isinstance(payload, dict):
                    _scrub_exception_payload(payload)
        elif isinstance(exception_value, dict):
            _scrub_exception_payload(exception_value)
        return redacted
    except Exception:  # pragma: no cover - defensive
        return {"event": "log_redaction_failed", "original_keys": len(event_dict)}


def configure_logging(settings: Settings, *, stream: object | None = None) -> None:
    """Configure structlog and the stdlib root logger once per process."""
    level = getattr(logging, settings.log_level, logging.INFO)
    timestamper = structlog.processors.TimeStamper(fmt="iso", utc=True)

    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        timestamper,
        _add_app_env(settings),
        structlog.processors.StackInfoRenderer(),
    ]

    if settings.app_env is AppEnv.DEV:
        # Human-readable for local work.
        structlog_io_chain: list[Processor] = [structlog.processors.format_exc_info]
    else:
        # JSON for test/prod: machine-readable, one line per event.
        structlog_io_chain = [structlog.processors.dict_tracebacks]
    shared.extend(structlog_io_chain)
    # Masking must run after exception rendering (so tracebacks are present and
    # can be scrubbed) and before the formatter receives the dict.
    shared.append(_mask_sensitive)

    structlog.configure(
        processors=[*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )

    renderer: Processor = (
        structlog.dev.ConsoleRenderer(colors=False)
        if settings.app_env is AppEnv.DEV
        else structlog.processors.JSONRenderer(sort_keys=True)
    )
    formatter = structlog.stdlib.ProcessorFormatter(
        # Foreign (stdlib) records never see the structlog chain, so masking
        # has to be registered here too - otherwise a log from a third-party
        # library would bypass redaction entirely.
        foreign_pre_chain=[
            structlog.stdlib.ExtraAdder(),
            timestamper,
            _mask_sensitive,
        ],
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            renderer,
        ],
    )
    handler = logging.StreamHandler(sys.stdout if stream is None else stream)  # type: ignore[arg-type]
    handler.setFormatter(formatter)

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level)

    # uvicorn installs its own handlers; route them through ours instead.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """Return a bound structlog logger."""
    return structlog.stdlib.get_logger(name) if name else structlog.stdlib.get_logger()
