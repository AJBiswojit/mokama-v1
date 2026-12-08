#!/usr/bin/env python3
"""Regenerate human guide and verify duplicated agent instructions."""

import sys
from pathlib import Path

root = Path(__file__).resolve().parents[1]
docs = root / "docs"
master = (docs / "MASTER_CONTEXT.md").read_text()
parts = sorted((docs / "guide").glob("PART_*.md"))
parts = [p for p in parts if not p.name.startswith("PART_M")]
content = (
    "# MoKama V3 — complete human guide\n\nGenerated from canonical modular docs. Part M takes precedence.\n\n"
    + "\n\n---\n\n".join(
        [
            (docs / "guide/PART_M_v3_contracts.md").read_text(),
            master,
            *[p.read_text() for p in parts],
            (docs / "guide/APPENDICES.md").read_text(),
            *[p.read_text() for p in sorted((docs / "prompts").glob("PROMPT_*.md"))],
        ]
    )
    + "\n"
)
outputs = {
    root / "CLAUDE.md": master,
    root / "AGENTS.md": master,
    docs / "FULL_GUIDE_for_humans.md": content,
}
if "--check" in sys.argv:
    bad = [str(p) for p, s in outputs.items() if not p.exists() or p.read_text() != s]
    if bad:
        raise SystemExit("Out of sync: " + ", ".join(bad))
    print("Generated documents match canonical sources.")
else:
    for p, s in outputs.items():
        p.write_text(s)
