"""Structured logging and request correlation.

Scope for Prompt 00: JSON output outside dev, human-readable output for local
work, and a request-id correlation slot on every line. The *masking*
processors and the full middleware set belong to Prompt 01 (Part B rule 10);
they are deliberately not faked here.
"""

from __future__ import annotations

import logging
import sys

import structlog
from structlog.types import EventDict, Processor

from app.core.config import AppEnv, Settings


def _add_app_env(settings: Settings) -> Processor:
    def processor(_logger: object, _name: str, event_dict: EventDict) -> EventDict:
        event_dict.setdefault("app_env", settings.app_env.value)
        return event_dict

    return processor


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
        foreign_pre_chain=[structlog.stdlib.ExtraAdder(), timestamper],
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
