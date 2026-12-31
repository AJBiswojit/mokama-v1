"""Operator refusal evidence for ``scripts/provision_ai_price.py`` (Prompt 19 closure §3).

Each refusal runs the real script in a subprocess against the real test PostgreSQL. The no-TTY
case uses a pipe. The typed-word cases use a pseudo-terminal, so the script's ``isatty`` check
passes and the refusal comes from the ``PROVISION`` confirmation itself.

Every refusal must create zero rows, change no active price, write no provisioning audit, and
disclose no secret (the database password never appears on stdout or stderr).
"""

from __future__ import annotations

import datetime as dt
import os
import pty
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from app.core.uow import UnitOfWork
from app.modules.ai.price_provisioning import provision_catalogue
from sqlalchemy import text
from sqlalchemy.engine import make_url

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "provision_ai_price.py"
CATALOGUE = "sarvam-saaras-v4-stt-payg"
PREDECESSOR_FROM = "2026-12-29T00:00:00+05:30"
SUCCESSOR_FROM = "2027-03-01T00:00:00+05:30"


# A synthetic secret in the operator URL. Every refusal below stops before any connection, so it
# is never used to authenticate. It exists so that "discloses no secret" is a real assertion.
OPERATOR_SECRET = "synthetic-operator-secret-7f3a"


def _secret_url(test_database_url: str) -> str:
    return (
        make_url(test_database_url)
        .set(password=OPERATOR_SECRET)
        .render_as_string(hide_password=False)
    )


def _env(test_database_url: str) -> dict[str, str]:
    env = dict(os.environ)
    # The operator URL is the owner URL. The script reads it only from settings.
    url = _secret_url(test_database_url)
    env["MIGRATION_DATABASE_URL"] = url
    env["DATABASE_URL"] = url
    return env


def _provision_args() -> list[str]:
    return [
        "--catalogue",
        CATALOGUE,
        "--verified-on",
        "2026-12-29",
        "--reason",
        "Operator refusal test",
        "--apply",
    ]


def _replace_args(predecessor: str) -> list[str]:
    return [
        "--action",
        "replace",
        "--predecessor-id",
        predecessor,
        "--catalogue",
        CATALOGUE,
        "--verified-on",
        "2027-02-01",
        "--effective-from",
        SUCCESSOR_FROM,
        "--reason",
        "Operator refusal test",
        "--apply",
    ]


def _run_piped(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """No interactive terminal: stdin is a pipe that is already at end of file."""
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        input="PROVISION\n",
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO,
        timeout=120,
        check=False,
    )


def _run_tty(args: list[str], env: dict[str, str], typed: str) -> tuple[int, str, str]:
    """Interactive terminal: the operator types ``typed`` at the PROVISION prompt."""
    master, slave = pty.openpty()
    try:
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPT), *args],
            stdin=slave,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=REPO,
            text=True,
        )
        os.close(slave)
        slave = -1
        os.write(master, (typed + "\n").encode())
        out, err = proc.communicate(timeout=120)
        return proc.returncode, out, err
    finally:
        if slave != -1:
            os.close(slave)
        os.close(master)


async def _snapshot(sessionmaker: Any) -> dict[str, Any]:
    async with UnitOfWork(sessionmaker) as uow:
        versions = (
            await uow.session.execute(
                text(
                    "SELECT id::text, effective_from, expires_at, rate_micro_inr "
                    "FROM ai_price_versions ORDER BY id"
                )
            )
        ).all()
        closures = await uow.session.scalar(text("SELECT count(*) FROM ai_price_closures"))
        price_audit = await uow.session.scalar(
            text("SELECT count(*) FROM audit_log WHERE action LIKE 'ai.price%'")
        )
    return {
        "versions": [tuple(row) for row in versions],
        "closures": int(closures or 0),
        "price_audit": int(price_audit or 0),
    }


def _assert_refused_without_disclosure(
    returncode: int, out: str, err: str, env: dict[str, str]
) -> None:
    assert returncode != 0
    assert "Price provisioning refused" in err
    assert "Traceback" not in err and "Traceback" not in out
    assert OPERATOR_SECRET not in out and OPERATOR_SECRET not in err
    assert env["DATABASE_URL"] not in out and env["DATABASE_URL"] not in err
    assert env["MIGRATION_DATABASE_URL"] not in out and env["MIGRATION_DATABASE_URL"] not in err


def _assert_branch(mode: str, out: str) -> None:
    """The typed-word modes must reach the PROVISION prompt, so the refusal is the word itself.

    The no-TTY mode must be refused before the prompt is ever shown.
    """
    if mode == "no_tty":
        assert "Type PROVISION" not in out
    else:
        assert "Type PROVISION" in out


async def _seed_active_price(sessionmaker: Any) -> str:
    async with UnitOfWork(sessionmaker) as uow:
        [result] = await provision_catalogue(
            uow.session,
            catalogue=CATALOGUE,
            verified_on=dt.date(2026, 12, 29),
            now=dt.datetime(
                2026, 12, 29, 10, 0, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30))
            ),
            reason="Seed the active price for the refusal test",
        )
    return str(result["price_version_id"])


@pytest.mark.parametrize("mode", ["no_tty", "wrong_word", "empty_word"])
async def test_refused_provisioning_on_empty_database_writes_nothing(
    mode: str, sessionmaker: Any, truncate_tables: None, test_database_url: str
) -> None:
    env = _env(test_database_url)
    before = await _snapshot(sessionmaker)
    assert before == {"versions": [], "closures": 0, "price_audit": 0}

    if mode == "no_tty":
        result = _run_piped(_provision_args(), env)
        returncode, out, err = result.returncode, result.stdout, result.stderr
    else:
        typed = "NOPE" if mode == "wrong_word" else ""
        returncode, out, err = _run_tty(_provision_args(), env, typed)

    _assert_refused_without_disclosure(returncode, out, err, env)
    _assert_branch(mode, out)
    assert await _snapshot(sessionmaker) == before


@pytest.mark.parametrize("mode", ["no_tty", "wrong_word", "empty_word"])
async def test_refused_replacement_leaves_the_active_price_unchanged(
    mode: str, sessionmaker: Any, truncate_tables: None, test_database_url: str
) -> None:
    env = _env(test_database_url)
    predecessor = await _seed_active_price(sessionmaker)
    before = await _snapshot(sessionmaker)
    assert len(before["versions"]) == 1 and before["closures"] == 0

    args = _replace_args(predecessor)
    if mode == "no_tty":
        result = _run_piped(args, env)
        returncode, out, err = result.returncode, result.stdout, result.stderr
    else:
        typed = "NOPE" if mode == "wrong_word" else ""
        returncode, out, err = _run_tty(args, env, typed)

    _assert_refused_without_disclosure(returncode, out, err, env)
    _assert_branch(mode, out)
    after = await _snapshot(sessionmaker)
    # The predecessor is neither closed nor replaced, and no successor row or audit was written.
    assert after == before
    assert after["closures"] == 0
    assert [row[0] for row in after["versions"]] == [predecessor]


async def test_dry_run_without_apply_writes_nothing(
    sessionmaker: Any, truncate_tables: None, test_database_url: str
) -> None:
    env = _env(test_database_url)
    before = await _snapshot(sessionmaker)
    args = [a for a in _provision_args() if a != "--apply"]
    result = _run_piped(args, env)
    assert result.returncode == 0
    assert "Dry run. Nothing written." in result.stdout
    assert await _snapshot(sessionmaker) == before


async def test_missing_migration_url_refuses_without_disclosing_the_runtime_url(
    sessionmaker: Any, truncate_tables: None, test_database_url: str
) -> None:
    env = _env(test_database_url)
    env.pop("MIGRATION_DATABASE_URL")
    env["DATABASE_URL"] = _secret_url(test_database_url)
    before = await _snapshot(sessionmaker)
    result = _run_piped(_provision_args(), env)
    assert result.returncode != 0
    assert "Price provisioning refused" in result.stderr
    assert "Traceback" not in result.stderr
    assert OPERATOR_SECRET not in result.stdout and OPERATOR_SECRET not in result.stderr
    assert await _snapshot(sessionmaker) == before
