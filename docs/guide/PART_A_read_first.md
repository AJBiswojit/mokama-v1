> V3: read [Part M](PART_M_v3_contracts.md) alongside this part. It supersedes conflicting legacy wording.

# PART A: READ FIRST

## A1. How to use this guide
1. Copy the working pack into the repository; docs/guide/ is canonical.
2. Start a fresh AI session for each prompt. Read docs/MASTER_CONTEXT.md first, then **one** prompt from Part H.
3. Run the tests and review the code before moving to the next prompt. Commit after each prompt.
4. Do not skip prompts. Later prompts assume earlier ones are finished.
5. If the AI invents a rule that is not in this guide, ask it to follow the guide or write the decision into `docs/DECISIONS.md`.

## A2. Blockers you must clear before the payment prompts (13, 14, 21)

> **Honest warning: escrow may not be available to you on day one.**

- **You cannot hold workers' money yourself.** Only an RBI-authorised payment aggregator can. Your backend must instruct a licensed provider, and mirror its state in your own ledger.
- **Razorpay Route has eligibility rules.** Its own documentation says that, after the RBI Payment Aggregator guidelines of September 2025, a business needs domestic turnover above Rs 40 lakh (shown by GST-3B returns) in the current or previous financial year, and the linked account must deal directly with the customer. A new startup may not meet this. Ask Razorpay before you plan around it.
- **Cashfree Easy Split supports delayed vendor settlement**, but the delay is time-limited. Their docs show a "defer by days" setting and an error if you set a date beyond a maximum date. The deferral feature also needs to be pre-configured by their account manager. Ask them for the **maximum hold period**.
- **Everything about hold duration, fees, vendor KYC (UPI vs bank) and your eligibility must be confirmed in writing by the provider.** I did not verify your approval chances. I am not a lawyer or financial advisor. Have a CA or lawyer review the payment structure, GST on commission, and any tax deductions.

**Decision (7 Dec 2026):** MoKama is not a funded startup, so Razorpay Startup Perks should not be assumed. The team will **keep the escrow design** and build everything against the mock provider. The real provider (and whether it approves a pre-revenue marketplace) is decided after the build. Until a provider confirms in writing, the app launches in `RECORD_ONLY` mode if needed. Start the provider conversations early (Razorpay, Cashfree, PayU and others), because their answers can take days or weeks and decide whether Prompts 13, 14 and 21 are used as written.

**How this guide protects you:**
- All money logic sits behind a `PaymentProvider` interface (Part F).
- A **mock provider** lets you build and test the entire escrow flow with no real provider.
- A config flag `PAYMENT_MODE` supports `MOCK`, `ESCROW`, and `RECORD_ONLY`. If approval is delayed, you can launch with `RECORD_ONLY` and switch on `ESCROW` later without rewriting job logic.
- Because holds are time-limited, the default funding model is **per-day tranches** (Part F), so no money sits on hold for long.

## A3. Decisions already made (change only if you have a reason)

| # | Decision | Default in this guide |
|---|---|---|
| D1 | Database | PostgreSQL 16 |
| D2 | Backend | FastAPI, async |
| D3 | Payments | Escrow-style through a licensed provider, mock provider first |
| D4 | Login | Mobile number + OTP (SMS, then WhatsApp, then voice call). Email optional. Optional PIN. |
| D5 | Roles per phone number | **One person can be both worker and employer** (one user, two role profiles). A person can never hire themselves. |
| D6 | Minimum age | 18+ only |
| D7 | Admin | Email + password + app-based second step. Roles: super_admin, moderator, support. |
| D8 | Languages | English, Hindi, Odia (API returns codes; the frontend translates) |
| D9 | Funding model | `full_upfront` for one-day jobs, hourly jobs, and multi-day jobs up to 3 days; `per_day_tranche` (rolling) for longer jobs. Always limited by the provider's maximum hold (see Part F2). |
| D10 | Platform commission | 0% at launch, but the schema supports it (`platform_fee_bps`) |
| D11 | Timers | **Every timer is live from day one** (the old system had them switched off) |
| D12 | Dispute fairness | Only the party at fault is penalised. Raising a dispute costs nothing. |
| D13 | Realtime | Server-Sent Events backed by Redis pub/sub |
| D14 | Scheduler | Database-backed deadlines table, polled by a worker with row locking |
| D15 | File storage | S3-compatible private storage (MinIO in development) |

## A4. Lessons from the old system that this build must fix

| Old problem | New rule |
|---|---|
| Login codes and live connections lived in server memory, so only one server could run | Redis and PostgreSQL hold all state. Servers are stateless. |
| Timeout jobs were built but never started | One scheduler, started with the app, with a health check that fails if it stops |
| Messages promised things that never happened (72-hour reviews, auto-confirmations) | **No promise without an engine.** Every promised timer must have a scheduled action and a test. |
| Both sides got penalised in every dispute | Outcome-based honour changes (Part E8) |
| No remedy for a worker who never arrives | No-show flow with automatic refund (Part E) |
| Two servers could penalise twice | Row locking and unique keys on every scheduled action |
| Logout did not end the session on the server | Refresh tokens stored hashed on the server and revocable |
| Deleted users could keep working for 15 minutes | Every request checks the user's status (cached 30 seconds, cleared on change) |
| Admin login error revealed whether an admin email existed | Same error for every login failure |
| Test mode returned the OTP in the response | OTPs are never returned. Dev uses a fixed test-number list. |
| Only 3 of 8 notification types were saved | Every notification is saved, then delivered |
| Unverified registration could be overwritten | A phone number belongs to one user from the first OTP |
| No privacy policy or consent record | Consent table with versions, language and time |
| Hosting unclear | Docker-based deployment described in Part L |
| Job could freeze forever | Every state that waits for a person has a timer and an exit |

## A5. Working in the Arena sandbox ("Workflow A")

Verified by a capability test on 7 Dec 2026 (raw evidence in `docs/CAPABILITY_REPORT.md`):

| Works | Does not work or differs | Still unknown |
|---|---|---|
| Shell, git, `gh` (push and PR with no permission prompt) | **Docker is not installed** | Total session length |
| pip and npm installs (PyPI, npm, GitHub reachable) | `apt-get` is blocked (Debian mirrors unreachable) | Usage limits and credits |
| PostgreSQL 16.16 (embedded via npm) with pgcrypto, btree_gist, pg_trgm, citext, exclusion constraint, `SKIP LOCKED`, asyncpg and SQLAlchemy async | Python is **3.11.2**, not 3.12 | Whether files outside the repo survive a recycled sandbox |
| Redis 6.2.14 via `redislite` (ping, set, get) | Redis is **6.2**, not 7 | Whether CI run logs can be downloaded |
| Default command timeout 30 s, up to 1800 s if you set it | Branch name is fixed per session (`arena/...`); cannot create `capability-test` | |

**Rules that follow from this:**
1. One session = one prompt = one pull request on the fixed session branch. Never push to `main`.
2. Start services with `bash scripts/sandbox_services.sh start`, then `eval "$(bash scripts/sandbox_services.sh env)"`. Nothing in the tests may need Docker.
3. Code must run on Python 3.11 and 3.12, and on Redis 6.2 and 7. CI (Python 3.11 and 3.12, Postgres 16, Redis 7) is the final gate.
4. Only the repository is saved between sessions. Recreate the virtual environment and services at the start of each session (about a minute). Push often.
5. Pass an explicit timeout (600 s or more) for test runs and migrations.
6. Load tests, chaos tests, backup-restore drills and real-provider contract tests are written in the sandbox but **run on your own machine or staging**.
7. Real SMS, payment and AI providers are not reachable from the sandbox. Tests use fakes only, which the guide already requires.
