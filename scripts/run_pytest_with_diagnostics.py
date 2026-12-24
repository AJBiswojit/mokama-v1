#!/usr/bin/env python3
"""Run one pytest gate with an independent, bounded diagnostics watchdog."""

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

ROOT = Path(__file__).resolve().parent.parent
WATCHDOG = ROOT / "scripts/pytest_diagnostics_watchdog.py"


def _event(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        os.write(fd, (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode())
    finally:
        os.close(fd)


def _signal_group(process: subprocess.Popen[bytes] | None, signum: int) -> None:
    if process is None or process.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signum)


def _stop_process(process: subprocess.Popen[bytes] | None, *, wait_seconds: float = 10.0) -> None:
    if process is None or process.poll() is not None:
        return
    _signal_group(process, signal.SIGTERM)
    try:
        process.wait(timeout=wait_seconds)
    except subprocess.TimeoutExpired:
        _signal_group(process, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=2)


def _capture_final_snapshot(args: argparse.Namespace, pid: int, env: dict[str, str]) -> None:
    command = [
        sys.executable,
        str(WATCHDOG),
        "--phase",
        args.phase,
        "--pid",
        str(pid),
        "--output-dir",
        str(args.output_dir),
        "--once",
    ]
    try:
        subprocess.run(command, env=env, timeout=12, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"CI_DIAGNOSTIC final_snapshot_unavailable={type(exc).__name__}", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", required=True, choices=("integration", "unit", "full"))
    parser.add_argument("--output-dir", type=Path, default=Path("ci-diagnostics"))
    parser.add_argument("--interval-seconds", type=float, default=120.0)
    parser.add_argument("--timeout-seconds", type=int, default=0)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("a pytest command is required after --")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    events_path = args.output_dir / f"{args.phase}-tests.jsonl"
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["MOKAMA_CI_DIAGNOSTICS_PATH"] = str(events_path)
    env["MOKAMA_CI_DIAGNOSTICS_PHASE"] = args.phase
    env["MOKAMA_PYTEST_TASK_DIAGNOSTICS"] = "1"
    started_at = time.time()
    _event(
        events_path,
        {
            "event": "gate_started",
            "phase": args.phase,
            "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started_at)),
            "command": command,
        },
    )
    print(
        f"CI_DIAGNOSTIC gate_started phase={args.phase} pid=starting "
        f"timeout_seconds={args.timeout_seconds or 'none'}",
        flush=True,
    )

    pytest_process: subprocess.Popen[bytes] | None = None
    watchdog_process: subprocess.Popen[bytes] | None = None
    interrupted: int | None = None

    def on_signal(signum: int, _frame: Any) -> None:
        nonlocal interrupted
        interrupted = signum
        _signal_group(pytest_process, signal.SIGTERM)
        _signal_group(watchdog_process, signal.SIGTERM)

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    try:
        pytest_process = subprocess.Popen(command, env=env, start_new_session=True)
        print(f"CI_DIAGNOSTIC pytest_pid={pytest_process.pid}", flush=True)
        watchdog_command = [
            sys.executable,
            str(WATCHDOG),
            "--phase",
            args.phase,
            "--pid",
            str(pytest_process.pid),
            "--output-dir",
            str(args.output_dir),
            "--interval-seconds",
            str(max(1.0, args.interval_seconds)),
        ]
        watchdog_process = subprocess.Popen(watchdog_command, env=env, start_new_session=True)
        timed_out = False
        try:
            if args.timeout_seconds:
                pytest_returncode = pytest_process.wait(timeout=args.timeout_seconds)
            else:
                pytest_returncode = pytest_process.wait()
        except subprocess.TimeoutExpired:
            timed_out = True
            print(
                f"CI_DIAGNOSTIC gate_timeout phase={args.phase} "
                f"timeout_seconds={args.timeout_seconds}",
                flush=True,
            )
            _capture_final_snapshot(args, pytest_process.pid, env)
            _signal_group(pytest_process, signal.SIGTERM)
            try:
                pytest_returncode = pytest_process.wait(timeout=12)
            except subprocess.TimeoutExpired:
                _signal_group(pytest_process, signal.SIGKILL)
                pytest_returncode = pytest_process.wait()
        finally:
            _stop_process(watchdog_process)

        if timed_out:
            exit_code = 124
            result = "timeout"
        elif interrupted is not None:
            exit_code = 128 + interrupted
            result = "interrupted"
        else:
            exit_code = (
                pytest_returncode if pytest_returncode >= 0 else 128 + abs(pytest_returncode)
            )
            result = "passed" if exit_code == 0 else "failed"
        _event(
            events_path,
            {
                "event": "gate_finished",
                "phase": args.phase,
                "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "elapsed_seconds": round(time.time() - started_at, 1),
                "result": result,
                "pytest_returncode": pytest_returncode,
                "exit_code": exit_code,
            },
        )
        print(
            f"CI_DIAGNOSTIC gate_finished phase={args.phase} result={result} "
            f"elapsed_seconds={time.time() - started_at:.1f} exit_code={exit_code}",
            flush=True,
        )
        return exit_code
    finally:
        _stop_process(pytest_process)
        _stop_process(watchdog_process)


if __name__ == "__main__":
    raise SystemExit(main())
