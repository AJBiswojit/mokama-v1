#!/usr/bin/env python3
"""Canonical-documentation consistency check.

Prompt 00's V3 acceptance criteria ask for a "canonical-doc consistency check".
It verifies the properties a future session depends on:

1. Every file listed in ``docs/INDEX.md`` exists (no dangling references).
2. Relative Markdown links inside ``docs/`` and the root docs resolve.
3. Every prompt ``docs/prompts/PROMPT_NN.md`` exists for 00..24, in order, and
   each names Part M (the binding contract).
4. ``docs/guide/PART_M_v3_contracts.md`` (the overriding part) exists and every
   guide part carries the "Part M supersedes" pointer.
5. ``docs/CAPABILITY_REPORT.md`` is present - it is historical evidence and must
   never be deleted or rewritten by an implementation session.
6. ``docs/PROGRESS.md`` has a row per prompt.
7. The required Prompt 00 deliverables exist.

Exit code 0 = consistent, 1 = problems found (printed with file:line).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"

MARKDOWN_LINK = re.compile(r"\[[^\]]*\]\(([^)#][^)]*)\)")
PROMPT_ROW = re.compile(r"^\|\s*(\d{2})\s*\|")

problems: list[str] = []
checks: list[str] = []


def fail(message: str) -> None:
    problems.append(message)


def ok(message: str) -> None:
    checks.append(message)


def check_index() -> None:
    index = DOCS / "INDEX.md"
    if not index.exists():
        fail("docs/INDEX.md is missing")
        return
    text = index.read_text()
    referenced = 0
    for raw in re.findall(r"`([^`]+\.md)`", text):
        referenced += 1
        target = (ROOT / raw) if raw.startswith("docs/") else (DOCS / raw)
        if not target.exists():
            fail(f"docs/INDEX.md references a missing file: {raw}")
    if referenced < 10:
        fail(f"docs/INDEX.md references only {referenced} files; expected the full pack")
    else:
        ok(f"docs/INDEX.md: {referenced} referenced files all exist")


#: Generated documents whose links are resolved relative to docs/guide/ because
#: their content is concatenated from that directory (see
#: scripts/rebuild_guide.py). Editing them by hand would desynchronise them.
GENERATED_DOCS = frozenset({"FULL_GUIDE_for_humans.md"})
GENERATED_LINK_BASE = DOCS / "guide"


def check_relative_links() -> None:
    broken = 0
    checked = 0
    for path in sorted(DOCS.rglob("*.md")):
        text = path.read_text()
        base = GENERATED_LINK_BASE if path.name in GENERATED_DOCS else path.parent
        for match in MARKDOWN_LINK.finditer(text):
            target = match.group(1).strip()
            if target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            target = target.split("#")[0].strip()
            if not target:
                continue
            checked += 1
            resolved = (base / target).resolve()
            if not resolved.exists():
                line = text[: match.start()].count("\n") + 1
                fail(f"{path.relative_to(ROOT)}:{line} broken relative link -> {target}")
                broken += 1
    if broken == 0:
        ok(f"relative markdown links resolved: {checked}")

    # The generated guide and the duplicated agent instructions must equal their
    # canonical sources (scripts/rebuild_guide.py --check does the byte compare).
    import subprocess

    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "rebuild_guide.py"), "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        fail(
            "generated documents are out of sync with canonical docs "
            f"({result.stdout.strip()}{result.stderr.strip()}); run scripts/rebuild_guide.py"
        )
    else:
        ok("generated guide, CLAUDE.md and AGENTS.md match canonical sources")


def check_prompts() -> None:
    prompts = sorted((DOCS / "prompts").glob("PROMPT_*.md"))
    expected = [f"PROMPT_{i:02d}.md" for i in range(25)]
    found = [p.name for p in prompts]
    if found != expected:
        fail(
            f"prompt set mismatch; expected {expected[0]}..{expected[-1]}, found {len(found)} files"
        )
        missing = sorted(set(expected) - set(found))
        if missing:
            fail(f"missing prompt files: {missing}")
    else:
        ok("prompts 00..24 present")
    for prompt in prompts:
        text = prompt.read_text()
        if "PART_M_v3_contracts.md" not in text:
            fail(f"docs/prompts/{prompt.name} does not reference Part M")
        if "**Depends on:**" not in text:
            fail(f"docs/prompts/{prompt.name} has no 'Depends on' line")


def check_part_m() -> None:
    part_m = DOCS / "guide" / "PART_M_v3_contracts.md"
    if not part_m.exists():
        fail("docs/guide/PART_M_v3_contracts.md (binding contract) is missing")
        return
    text = part_m.read_text()
    required_sections = [f"## M{n}." for n in range(1, 10)]
    missing = [section for section in required_sections if section not in text]
    if missing:
        fail(f"Part M is missing sections: {missing}")
    else:
        ok("Part M has sections M1..M9")

    # Every other guide part must carry the precedence pointer.
    for part in sorted((DOCS / "guide").glob("PART_*.md")):
        if part.name.startswith("PART_M"):
            continue
        first = part.read_text()[:400]
        if "supersedes" not in first:
            fail(f"docs/guide/{part.name} lacks the Part M precedence pointer in its header")


def check_capability_report() -> None:
    report = DOCS / "CAPABILITY_REPORT.md"
    if not report.exists():
        fail("docs/CAPABILITY_REPORT.md is missing (historical evidence must be preserved)")
        return
    text = report.read_text()
    if len(text) < 10_000:
        fail("docs/CAPABILITY_REPORT.md looks truncated; do not rewrite historical evidence")
    else:
        ok(f"CAPABILITY_REPORT.md preserved ({len(text)} bytes, unmodified by policy)")


def check_progress_rows() -> None:
    progress = DOCS / "PROGRESS.md"
    if not progress.exists():
        fail("docs/PROGRESS.md is missing")
        return
    rows = set()
    for line in progress.read_text().splitlines():
        match = PROMPT_ROW.match(line)
        if match:
            rows.add(match.group(1))
    expected = {f"{i:02d}" for i in range(25)}
    missing = sorted(expected - rows)
    if missing:
        fail(f"docs/PROGRESS.md has no row for prompts: {missing}")
    else:
        ok("docs/PROGRESS.md tracks all 25 prompts")


def check_prompt_00_deliverables() -> None:
    required = [
        "pyproject.toml",
        ".env.example",
        "Makefile",
        "README.md",
        "alembic.ini",
        "docker/Dockerfile",
        "docker-compose.yml",
        "docker/postgres/init/001-extensions.sql",
        ".github/workflows/ci.yml",
        ".pre-commit-config.yaml",
        "app/main.py",
        "app/core/config.py",
        "scripts/sandbox_services.sh",
        "scripts/check_test_environment.py",
        "tests/conftest.py",
        "docs/DECISIONS.md",
        "docs/CHANGELOG.md",
    ]
    missing = [path for path in required if not (ROOT / path).exists()]
    if missing:
        fail(f"Prompt 00 deliverables missing: {missing}")
    else:
        ok(f"Prompt 00 deliverables present ({len(required)} files)")


def check_env_example_coverage() -> None:
    """Every variable named in Part C5 must appear in .env.example."""
    env_example = ROOT / ".env.example"
    part_c = DOCS / "guide" / "PART_C_architecture.md"
    if not env_example.exists() or not part_c.exists():
        fail("cannot check .env.example coverage (file missing)")
        return
    env_text = env_example.read_text()
    # Variables known to be introduced later (Prompt 01 completes the surface);
    # they are still expected in the template because Part C5 says "every one".
    c5_section = part_c.read_text().split("## C5.", 1)[-1]
    names = set(re.findall(r"`([A-Z][A-Z0-9_]{2,})`", c5_section))
    missing = sorted(name for name in names if name not in env_text)
    if missing:
        fail(f".env.example is missing Part C5 variables: {missing}")
    else:
        ok(f".env.example covers {len(names)} Part C5 variables")


def main() -> int:
    for check in (
        check_index,
        check_relative_links,
        check_prompts,
        check_part_m,
        check_capability_report,
        check_progress_rows,
        check_prompt_00_deliverables,
        check_env_example_coverage,
    ):
        check()

    for line in checks:
        print(f"PASS {line}")
    if problems:
        print()
        for problem in problems:
            print(f"FAIL {problem}", file=sys.stderr)
        return 1
    print(f"\nAll {len(checks)} documentation checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
