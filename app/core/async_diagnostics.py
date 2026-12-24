"""Opt-in, payload-free async lifecycle diagnostics for CI investigations.

Diagnostics are disabled unless explicitly requested by the environment. The
emitter accepts only static component/stage labels and a constrained task
snapshot; it never accepts frame locals, request data, or exception messages.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

_ENABLED = "MOKAMA_ASYNC_DIAGNOSTICS"
_OUTPUT_PATH = "MOKAMA_ASYNC_DIAGNOSTICS_PATH"
_LABEL = re.compile(r"[^A-Za-z0-9_.-]")
_TASK_NAME = re.compile(r"(?:Task-[0-9]+|settings-invalidation-listener|<filtered>)\Z")


def _label(value: str, *, limit: int = 96) -> str:
    return _LABEL.sub("?", value)[:limit]


def _safe_snapshot(snapshot: dict[str, Any] | None) -> dict[str, Any] | None:
    if snapshot is None:
        return None
    tasks: list[dict[str, Any]] = []
    for task in snapshot.get("tasks", [])[:64]:
        raw_name = str(task.get("name", ""))
        name = raw_name if _TASK_NAME.fullmatch(raw_name) else "<filtered>"
        chain: list[dict[str, Any]] = []
        for frame in task.get("await_chain", [])[:24]:
            chain.append(
                {
                    "file": _label(str(frame.get("file", "")), limit=96),
                    "function": _label(str(frame.get("function", "")), limit=96),
                    "line": max(0, int(frame.get("line", 0))),
                }
            )
        tasks.append(
            {
                "name": name,
                "state": _label(str(task.get("state", "unknown")), limit=24),
                "await_chain": chain,
            }
        )
    return {"task_count": max(0, int(snapshot.get("task_count", len(tasks)))), "tasks": tasks}


def emit_async_diagnostic(
    component: str,
    stage: str,
    *,
    task_snapshot: dict[str, Any] | None = None,
) -> None:
    """Write a sanitized checkpoint directly to stdout and an optional JSONL file."""
    if os.environ.get(_ENABLED) != "1":
        return
    record: dict[str, Any] = {
        "event": "async_diagnostic",
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "component": _label(component),
        "stage": _label(stage),
    }
    safe_snapshot = _safe_snapshot(task_snapshot)
    if safe_snapshot is not None:
        record["task_snapshot"] = safe_snapshot
    line = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
    with contextlib.suppress(OSError):
        os.write(1, line)
    output_path = os.environ.get(_OUTPUT_PATH)
    if output_path:
        with contextlib.suppress(OSError):
            path = Path(output_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            try:
                os.write(fd, line)
            finally:
                os.close(fd)
