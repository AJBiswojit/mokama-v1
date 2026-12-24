#!/usr/bin/env python3
"""Run three bounded webhook-test scopes with task-await diagnostics enabled.

Every scope executes once, even if an earlier scope times out or fails. Any
failure (including a timeout) makes the command fail after all diagnostics and
the job summary have been persisted.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

TARGET = (
    "tests/integration/test_payments_api.py::"
    "test_mock_webhook_route_authenticates_exact_body_and_is_not_production_api"
)
PREDECESSOR = (
    "tests/integration/test_payments_api.py::test_payout_routes_are_private_masked_and_idempotent"
)
SCOPES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("target-alone", (TARGET,)),
    ("predecessor-then-target", (PREDECESSOR, TARGET)),
    ("payment-api-module", ("tests/integration/test_payments_api.py",)),
)


def write_record(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode()
    fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        os.write(fd, encoded)
    finally:
        os.close(fd)


def read_records(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"malformed diagnostic record in {path.name}") from exc
        if isinstance(record, dict):
            records.append(record)
    return records


def run_scope(name: str, selectors: tuple[str, ...], outdir: Path, timeout: int) -> dict[str, Any]:
    scope_dir = outdir / name
    scope_dir.mkdir(parents=True, exist_ok=True)
    events = scope_dir / "pytest-events.jsonl"
    async_events = scope_dir / "async-events.jsonl"
    junit = scope_dir / "junit.xml"
    env = os.environ.copy()
    env.update(
        {
            "PYTHONUNBUFFERED": "1",
            "MOKAMA_CI_DIAGNOSTICS_PATH": str(events),
            "MOKAMA_CI_DIAGNOSTICS_PHASE": name,
            "MOKAMA_PYTEST_TASK_DIAGNOSTICS": "1",
            "MOKAMA_ASYNC_DIAGNOSTICS": "1",
            "MOKAMA_ASYNC_DIAGNOSTICS_PATH": str(async_events),
            "MOKAMA_ASYNC_TASK_SNAPSHOT_SECONDS": "5",
        }
    )
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-s",
        "-vv",
        "--durations=5",
        "-o",
        "faulthandler_timeout=12",
        f"--junitxml={junit}",
        *selectors,
    ]
    print(f"WEBHOOK_DIAGNOSTIC scope={name} timeout_seconds={timeout}", flush=True)
    print("WEBHOOK_DIAGNOSTIC command=python -m pytest <fixed-selected-tests> -s -vv", flush=True)
    started = time.monotonic()
    timed_out = False
    process = subprocess.Popen(command, env=env, start_new_session=True)
    try:
        return_code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        print(f"WEBHOOK_DIAGNOSTIC scope={name} result=timeout", flush=True)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            return_code = process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            return_code = process.wait()
    async_records = read_records(async_events)
    test_records = read_records(events)
    checkpoints = [record for record in async_records if record.get("event") == "async_diagnostic"]
    last_checkpoint = checkpoints[-1] if checkpoints else None
    last_snapshot = next(
        (
            record.get("task_snapshot")
            for record in reversed(checkpoints)
            if record.get("task_snapshot")
        ),
        None,
    )
    task_chains: list[str] = []
    if isinstance(last_snapshot, dict):
        for task in last_snapshot.get("tasks", []):
            chain = task.get("await_chain", [])
            rendered = " -> ".join(
                f"{frame.get('file')}:{frame.get('function')}:{frame.get('line')}"
                for frame in chain
            )
            task_chains.append(
                f"{task.get('name')}[{task.get('state')}]: {rendered or 'no Python frame'}"
            )
    markers = [
        record.get("stage")
        for record in test_records
        if record.get("event") == "test_operation_marker"
    ]
    result = {
        "scope": name,
        "result": "timeout" if timed_out else ("passed" if return_code == 0 else "failed"),
        "exit_code": 124 if timed_out else return_code,
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "last_checkpoint": (
            f"{last_checkpoint.get('component')}.{last_checkpoint.get('stage')}"
            if last_checkpoint
            else "none"
        ),
        "last_test_marker": str(markers[-1]) if markers else "none",
        "task_await_chains": task_chains,
        "pytest_events": str(events),
        "async_events": str(async_events),
        "junit": str(junit),
    }
    write_record(outdir / "attempts.jsonl", result)
    print(
        "WEBHOOK_DIAGNOSTIC_RESULT "
        f"scope={name} result={result['result']} exit_code={result['exit_code']} "
        f"elapsed_seconds={result['elapsed_seconds']:.2f}",
        flush=True,
    )
    evidence = (
        f"scope={name}; result={result['result']}; exit={result['exit_code']}; "
        f"last_app_checkpoint={result['last_checkpoint']}; "
        f"last_test_checkpoint={result['last_test_marker']}; "
        f"task_await_chains={' | '.join(task_chains[:8]) if task_chains else 'none captured'}"
    )
    evidence = evidence[:3000].replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    level = "notice" if result["result"] == "passed" else "error"
    print(
        f"::{level} title=Webhook async diagnostic {name}::{evidence}",
        flush=True,
    )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("webhook-async-diagnostics"))
    parser.add_argument("--timeout-seconds", type=int, default=35)
    args = parser.parse_args(argv)
    if not 10 <= args.timeout_seconds <= 90:
        parser.error("--timeout-seconds must be between 10 and 90")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    results = [
        run_scope(name, selectors, args.output_dir, args.timeout_seconds)
        for name, selectors in SCOPES
    ]
    failed = any(result["result"] != "passed" for result in results)
    markdown = [
        "## Targeted async webhook diagnostics",
        "",
        (
            f"Python: `{sys.version.split()[0]}`; attempts are bounded to "
            f"{args.timeout_seconds}s each."
        ),
        (
            "A timeout is a failure. Each fixed scope runs once; later scopes still execute "
            "for comparison."
        ),
        "",
        "| Scope | Result | Exit | Elapsed |",
        "|---|---:|---:|---:|",
    ]
    markdown.extend(
        (
            f"| `{result['scope']}` | **{result['result']}** | {result['exit_code']} | "
            f"{result['elapsed_seconds']:.2f}s |"
        )
        for result in results
    )
    markdown.append("")
    for result in results:
        markdown.append(
            f"- `{result['scope']}` last app checkpoint: `{result['last_checkpoint']}`; "
            f"last test checkpoint: `{result['last_test_marker']}`."
        )
        for task_chain in result["task_await_chains"][:12]:
            markdown.append(f"  - Suspended await chain: `{task_chain}`.")
        if not result["task_await_chains"]:
            markdown.append("  - No threshold task snapshot was recorded for this scope.")
    markdown.extend(
        [
            "",
            f"Total diagnostic wall time: {time.monotonic() - started:.2f}s.",
            (
                "Sanitized JSONL checkpoints and JUnit files are in the uploaded "
                "`webhook-async-diagnostics` artifact."
            ),
            "",
        ]
    )
    summary = "\n".join(markdown)
    summary_path = args.output_dir / "summary.md"
    summary_path.write_text(summary, encoding="utf-8")
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as stream:
            stream.write(summary)
    print(summary, flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
