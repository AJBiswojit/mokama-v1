#!/usr/bin/env python3
"""Independent, bounded pytest process/service diagnostics for CI gates."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parent.parent


def _proc_metrics(pid: int) -> dict[str, Any]:
    proc = Path(f"/proc/{pid}")
    try:
        fields = (proc / "stat").read_text(encoding="ascii").rsplit(")", 1)[1].split()
        status_lines = (proc / "status").read_text(encoding="ascii").splitlines()
        status = {
            line.split(":", 1)[0]: line.split(":", 1)[1].strip()
            for line in status_lines
            if ":" in line
        }
        ticks = os.sysconf("SC_CLK_TCK")
        page_size = os.sysconf("SC_PAGE_SIZE")
        process_start_ticks = int(fields[19])
        uptime_seconds = float(Path("/proc/uptime").read_text(encoding="ascii").split()[0])
        return {
            "pid": pid,
            "identity": "pytest",
            "alive": True,
            "state": fields[0],
            "elapsed_seconds": round(max(0.0, uptime_seconds - process_start_ticks / ticks), 1),
            "cpu_user_seconds": round(int(fields[11]) / ticks, 1),
            "cpu_system_seconds": round(int(fields[12]) / ticks, 1),
            "rss_kib": int(status.get("VmRSS", "0 kB").split()[0]),
            "virtual_kib": int(status.get("VmSize", "0 kB").split()[0]),
            "threads": int(status.get("Threads", "0")),
            "resident_pages_kib": round(int(fields[21]) * page_size / 1024),
        }
    except (OSError, ValueError, IndexError):
        return {"pid": pid, "identity": "pytest", "alive": False}


def _runner_metrics() -> dict[str, Any]:
    memory: dict[str, int] = {}
    with contextlib.suppress(OSError, ValueError):
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            key, value = line.split(":", 1)
            if key in {"MemTotal", "MemAvailable"}:
                memory[key] = int(value.strip().split()[0])
    try:
        load: list[float] | None = list(os.getloadavg())
    except OSError:
        load = None
    return {"cpu_count": os.cpu_count(), "memory_kib": memory, "load_average": load}


def _decode_marker(line: bytes) -> dict[str, Any] | None:
    try:
        event = json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return event if isinstance(event, dict) else None


def _last_test_marker(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"available": False}
    try:
        lines = path.read_bytes()[-65536:].splitlines()
        latest_started: dict[str, Any] | None = None
        latest_finished: dict[str, Any] | None = None
        collection_count: int | None = None
        for line in lines:
            event = _decode_marker(line)
            if event is None:
                continue
            if event.get("event") == "test_started":
                latest_started = event
            elif event.get("event") == "test_finished":
                latest_finished = event
            elif event.get("event") == "collection_finished":
                collection_count = event.get("selected_count")
        return {
            "available": True,
            "last_started": latest_started,
            "last_finished": latest_finished,
            "selected_count": collection_count,
        }
    except OSError:
        return {"available": False}


def _postgres_snapshot() -> dict[str, Any]:
    command = [
        sys.executable,
        str(ROOT / "scripts/report_postgres_activity.py"),
        "--json",
        "--timeout-seconds",
        "5",
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=8, check=False)
        report = json.loads(result.stdout)
        if isinstance(report, dict):
            return report
        return {"available": False, "reason": "invalid_report"}
    except subprocess.TimeoutExpired:
        return {"available": False, "reason": "diagnostic_timeout"}
    except (OSError, json.JSONDecodeError):
        return {"available": False, "reason": "diagnostic_unavailable"}


def _redis_snapshot() -> dict[str, Any]:
    url = os.environ.get("REDIS_URL", "")
    if not url:
        return {"available": False, "reason": "REDIS_URL_unset"}
    client = None
    try:
        import redis

        client = redis.Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
        clients = cast(dict[str, Any], client.info(section="clients"))
        stats = cast(dict[str, Any], client.info(section="stats"))
        memory = cast(dict[str, Any], client.info(section="memory"))
        server = cast(dict[str, Any], client.info(section="server"))
        return {
            "available": True,
            "version": str(server.get("redis_version", "unknown")),
            "connected_clients": int(clients.get("connected_clients", 0)),
            "blocked_clients": int(clients.get("blocked_clients", 0)),
            "total_connections_received": int(stats.get("total_connections_received", 0)),
            "instantaneous_ops_per_sec": int(stats.get("instantaneous_ops_per_sec", 0)),
            "used_memory_bytes": int(memory.get("used_memory", 0)),
            "uptime_seconds": int(server.get("uptime_in_seconds", 0)),
        }
    except Exception as exc:
        return {"available": False, "error_type": type(exc).__name__}
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                client.close()


def _write_snapshot(
    *, phase: str, pid: int, started: float, output_dir: Path, test_events: Path
) -> None:
    report = {
        "event": "pytest_diagnostic_snapshot",
        "phase": phase,
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "phase_elapsed_seconds": round(time.monotonic() - started, 1),
        "pytest_process": _proc_metrics(pid),
        "runner": _runner_metrics(),
        "tests": _last_test_marker(test_events),
        "postgres": _postgres_snapshot(),
        "redis": _redis_snapshot(),
    }
    line = json.dumps(report, sort_keys=True, separators=(",", ":"))
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"{phase}-watchdog.jsonl"
    fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    try:
        os.write(fd, (line + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    print(f"CI_DIAGNOSTIC {line}", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", required=True, choices=("integration", "unit", "full"))
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--interval-seconds", type=float, default=120.0)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    events = args.output_dir / f"{args.phase}-tests.jsonl"
    started = time.monotonic()
    stop_requested = threading.Event()

    def request_stop(_signum: int, _frame: Any) -> None:
        stop_requested.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    _write_snapshot(
        phase=args.phase,
        pid=args.pid,
        started=started,
        output_dir=args.output_dir,
        test_events=events,
    )
    if args.once:
        return 0
    while not stop_requested.wait(max(1.0, args.interval_seconds)):
        _write_snapshot(
            phase=args.phase,
            pid=args.pid,
            started=started,
            output_dir=args.output_dir,
            test_events=events,
        )
    _write_snapshot(
        phase=args.phase,
        pid=args.pid,
        started=started,
        output_dir=args.output_dir,
        test_events=events,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
