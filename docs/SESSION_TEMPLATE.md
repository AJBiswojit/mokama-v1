# Session template (Workflow A: the agent runs tests in its own sandbox)

Paste this at the start of every prompt. Replace NN with the prompt number.

```text
ENVIRONMENT: You are in a sandbox on a FIXED session branch (arena/...). Do not create or switch branches. Never push to main. One session = one prompt = one pull request.

1. Read docs/MASTER_CONTEXT.md, docs/SANDBOX.md, docs/PREFLIGHT.md, docs/guide/PART_M_v3_contracts.md, docs/PROGRESS.md and docs/HANDOVER.md.
2. Read docs/prompts/PROMPT_NN.md and every file it lists under "Files to read first". Do not read other guide files unless needed.
3. DO NOT WRITE CODE YET. Reply with a plan of at most 40 lines: files to create or change, tables, endpoints, tests, assumptions, questions. Wait for my OK.
4. After my OK, prepare the environment:
   a. bash scripts/sandbox_services.sh start
   b. eval "$(bash scripts/sandbox_services.sh env)"
   c. bash scripts/sandbox_services.sh verify
   d. python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"   (after Prompt 00 exists)
   If the script fails, fix within approved scope or report the blocker; do not claim tests passed.
5. Build in small commits and push after each one (only the repository is saved if the sandbox is recycled).
6. Run ruff, mypy and pytest with an explicit command timeout of 600 seconds or more (the default is 30 s).
7. Final reply must contain:
   (a) the RAW output of the ruff, mypy and pytest commands, not a summary
   (b) anything you did NOT finish or could NOT run in this sandbox
   (c) assumptions added to docs/DECISIONS.md
   (d) an update to docs/CHANGELOG.md
   (e) the output of: gh pr checks
8. Update docs/PROGRESS.md and docs/HANDOVER.md with actual command evidence, migration, future test ownership and blockers. Push and open or update the pull request. Module gate must pass; release gate is separate.
```

For big prompts add: "Do only BUILD items X to Y in this session."
