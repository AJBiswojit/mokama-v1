#!/usr/bin/env python3
"""Summarize incremental sanitized pytest/watchdog evidence for CI artifacts."""

from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path
from typing import Any

SAFE_NAME = re.compile(r"[A-Za-z0-9_.?-]{1,160}\Z")


def _parse_event(line: str) -> dict[str, Any] | None:
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None
    return event if isinstance(event, dict) else None


def _load_events(path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    if not path.is_file():
        return events
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                event = _parse_event(line)
                if event is not None:
                    events.append(event)
    except OSError:
        return []
    return events


def _test_name(event: dict[str, Any] | None) -> str | None:
    if event is None:
        return None
    filename, test = event.get("file"), event.get("test")
    if not isinstance(filename, str) or not SAFE_NAME.fullmatch(filename):
        return None
    if not isinstance(test, str) or not SAFE_NAME.fullmatch(test):
        return None
    return f"{filename}::{test}"


def summarize(phase: str, output_dir: Path) -> dict[str, Any]:
    events_path = output_dir / f"{phase}-tests.jsonl"
    events = _load_events(events_path)
    started = [event for event in events if event.get("event") == "test_started"]
    finished = [event for event in events if event.get("event") == "test_finished"]
    phase_started = [event for event in events if event.get("event") == "test_phase_started"]
    phase_finished = [event for event in events if event.get("event") == "test_phase_finished"]
    last_started = started[-1] if started else None
    last_finished = finished[-1] if finished else None
    active_phase = phase_started[-1] if len(phase_started) > len(phase_finished) else None
    collection = next(
        (event for event in reversed(events) if event.get("event") == "collection_finished"),
        None,
    )
    report: dict[str, Any] = {
        "phase": phase,
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "incremental_event_file": events_path.name,
        "event_count": len(events),
        "selected_test_count": collection.get("selected_count") if collection else None,
        "started_test_count": len(started),
        "finished_test_count": len(finished),
        "last_started_test": _test_name(last_started),
        "last_completed_test": _test_name(last_finished),
        "active_test_phase": active_phase.get("test_phase") if active_phase else None,
        "active_phase_test": _test_name(active_phase) if active_phase else None,
        "watchdog_file": f"{phase}-watchdog.jsonl",
        "watchdog_snapshot_count": len(_load_events(output_dir / f"{phase}-watchdog.jsonl")),
    }
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", required=True, choices=("integration", "unit", "full"))
    parser.add_argument("--output-dir", type=Path, default=Path("ci-diagnostics"))
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    report = summarize(args.phase, args.output_dir)
    target = args.output_dir / f"{args.phase}-summary.json"
    target.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for key in (
        "selected_test_count",
        "started_test_count",
        "finished_test_count",
        "last_completed_test",
        "last_started_test",
        "active_test_phase",
        "active_phase_test",
        "watchdog_snapshot_count",
    ):
        print(f"CI_TEST_SUMMARY phase={args.phase} {key}={report[key]}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
