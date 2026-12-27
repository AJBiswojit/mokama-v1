> V3: read [Part M](PART_M_v3_contracts.md) alongside this part. It supersedes conflicting legacy wording.

# APPENDIX A: DEFAULT SETTINGS (seed into `settings`)

| Key | Default | Meaning |
|---|---|---|
| `REQUEST_TTL_SECONDS` | 600 | Worker response window |
| `FUNDING_WINDOW_SECONDS` | 7200 | Employer funding window after accept |
| `FUNDING_REMINDER_SECONDS` | 3600 | Reminder time |
| `TRANCHE_ORDER_TTL_SECONDS` | 1800 | Unpaid order expiry |
| `ARRIVAL_AUTO_CONFIRM_SECONDS` | 1800 | Auto-confirm arrival |
| `NO_SHOW_REMINDER_SECONDS` | 7200 | After start time |
| `NO_SHOW_DECLARE_SECONDS` | 14400 | After start time |
| `NO_SHOW_EMPLOYER_DECISION_SECONDS` | 86400 | Then job auto-reopens |
| `APPROVAL_WINDOW_SECONDS` | 86400 | Employer review window |
| `WAGE_PROPOSAL_TTL_SECONDS` | 86400 | Proposal expiry |
| `DISPUTE_RESPONSE_SECONDS` | 86400 | Other side's reply time |
| `DISPUTE_SLA_SECONDS` | 259200 | 72 h admin target |
| `DISPUTE_RAISE_WINDOW_SECONDS` | 259200 | Post-settlement complaint window |
| `MIN_DISPUTE_WINDOW_SECONDS` | 172800 | Minimum dispute window for funding mode choice |
| `HOLD_BUFFER_DAYS` | 5 | Added to shift end for `hold_until` |
| `PROVIDER_MAX_HOLD_DAYS` | (set from provider) | Hard cap; **required before ESCROW mode** |
| `FULL_UPFRONT_MAX_DAYS` | 3 | Multi-day jobs up to this are funded up front |
| `FUND_NEXT_DAY_BY` | 20:00 | IST, evening before |
| `CANCEL_FREE_WINDOW_HOURS` | 12 | Full refund only when more than this many hours remain before start |
| `CANCEL_LATE_COMP_PCT` | 25 | Of first day's wage at or within the free window |
| `CANCEL_AFTER_ARRIVAL_PCT` | 50 | Of that day's wage |
| `PLATFORM_FEE_BPS` | 0 | Basis points (100 = 1%) |
| `PLATFORM_FEE_PAYER` | employer | worker / employer / split |
| `GATEWAY_FEE_PAYER` | platform | Who absorbs gateway fees |
| `MANUAL_RELEASE_APPROVAL_THRESHOLD_PAISE` | 500000 | Rs 5,000 needs second admin |
| `BONUS_CAP_PCT_OF_WAGE` | 100 | Max bonus on one day |
| `MAX_JOB_SPAN_DAYS` | 30 | |
| `WAGE_SANITY_MAX_PAISE_PER_DAY` | 1500000 | Rs 15,000 sanity cap |
| `REQUIRE_PAYOUT_BEFORE_ACCEPT` | true | Worker needs verified payout account |
| `WORKER_BROWSE_ENABLED` | true | Job feed and interests |
| `LOCATION_CHECK_ENABLED` | false | Arrival location check |
| `AUTO_APPROVE_ENABLED` | true | Account auto-pass rules |
| `MIN_AGE_YEARS` | 18 | |
| `MAX_TRADES_PER_WORKER` | 3 | |
| `MATCH_BLAST_SIZE` | 5 | Workers per new job |
| `MATCH_BLASTS_PER_WORKER_PER_DAY` | 5 | |
| `INTERESTS_PER_WORKER_PER_DAY` | 20 | |
| `OTP_TTL_SECONDS` | 300 | |
| `OTP_MAX_ATTEMPTS` | 5 | |
| `OTP_RESEND_COOLDOWN_SECONDS` | 45 | |
| `OTP_SENDS_PER_HOUR_PER_PHONE` | 5 | |
| `OTP_SENDS_PER_HOUR_PER_IP` | 20 | |
| `ACCESS_TTL_SECONDS` | 900 | |
| `REFRESH_TTL_DAYS` | 30 | |
| `QUIET_HOURS` | 21:00-07:00 | Non-critical SMS held |
| `HONOUR_*` | See Part E8 | One key per event |
| `AI_ENABLED` and per-feature flags | true / true | Kill switches |
| `PAYMENT_ESCROW_USER_WHITELIST` | empty | Used during rollout |

# APPENDIX B: SEED DATA (names need native-speaker review)

**Trades (suggested 15; slug in English, Hindi name suggested, Odia name to be written by a native speaker):**

| Slug | English | Hindi (review) | Odia |
|---|---|---|---|
| mason | Mason | राजमिस्त्री | (to add) |
| carpenter | Carpenter | बढ़ई | (to add) |
| electrician | Electrician | इलेक्ट्रीशियन | (to add) |
| plumber | Plumber | प्लंबर | (to add) |
| painter | Painter | पेंटर | (to add) |
| welder | Welder | वेल्डर | (to add) |
| helper | Helper / Labourer | मज़दूर / हेल्पर | (to add) |
| driver | Driver | ड्राइवर | (to add) |
| farm_worker | Farm worker | खेत मज़दूर | (to add) |
| tile_fitter | Tile fitter | टाइल मिस्त्री | (to add) |
| bar_bender | Steel fixer / Bar bender | सरिया मिस्त्री | (to add) |
| machine_operator | Machine operator (JCB etc.) | मशीन ऑपरेटर | (to add) |
| security_guard | Security guard | सुरक्षा गार्ड | (to add) |
| cleaner | Cleaner / Housekeeping | सफाई कर्मचारी | (to add) |
| loader | Loader / Porter | लोडर / कुली | (to add) |

**Employer categories (suggested 10):** Household, Farmer, Contractor, Construction company, Factory or manufacturing, Shop or small business, NGO, Government project, Transport or logistics, Event or catering.

Adjust both lists to match your real data from the old system if you have it.

# APPENDIX C: DECISIONS STILL OPEN (resolve and record in `docs/DECISIONS.md`)

| # | Decision | Needed before |
|---|---|---|
| 1 | Payment provider, eligibility, **maximum hold period**, vendor KYC rules, fees (Part A2). *Status: escrow design kept, provider decided after the build.* | Prompt 14 tuning and Prompt 21 |
| 2 | SMS provider and WhatsApp use; DLT sender and template registration | Prompt 04 go-live |
| 3 | Does one phone number hold both roles? (Default: yes) | Prompt 02 |
| 4 | Will MoKama charge a fee? Who pays it? GST treatment? | Prompt 13 settings, launch |
| 5 | How will IDs or labour cards be verified, if at all? (No Aadhaar numbers) | Prompt 05 |
| 6 | Who staffs approvals (24 h) and disputes (72 h)? | Launch |
| 7 | Hosting provider and region | Prompt 23 |
| 8 | Odia and Hindi text reviewed by native speakers (notifications, notices, seed data) | Prompt 07, 19 |
| 9 | Worker job feed (browse) on or off at launch | Prompt 11 |
| 10 | Arrival location check on or off | Prompt 15 |
| 11 | Applicable minimum wage and labour compliance review | Before pilot |
| 12 | More than one worker per job (not in version 1) | After launch |
| 13 | Legal review: privacy notice, terms, escrow structure, tax | Before launch |

# APPENDIX D: HOW TO WORK WITH THE AI SAFELY

- **Review money and permission code yourself.** Prompts 04, 12, 13, 14, 15, 17 deserve line-by-line reading.
- **Do not let the AI "improve" the rules.** If it suggests a different rule, decide consciously and update this guide.
- **Keep sessions small.** One prompt per session. If a prompt is too big for one session, split by its numbered BUILD items and say so.
- **After each prompt:** run the full test suite, read the diff, update `docs/CHANGELOG.md`, commit.
- **When something breaks in production:** add a failing test first, then fix.
- **Keep this guide current.** If you change a rule in code, change it here.

*End of guide.*

## Appendix E: V3 defaults (override earlier values)
- NO_RESPONSE honour delta 0; PLATFORM_FEE_BPS 0; PLATFORM_FEE_PAYER employer; no worker fee at pilot.
- AVAILABILITY_TTL_SECONDS 86400; EXTERNAL_DECLARATION_TTL_SECONDS 86400; EXTERNAL_PAYMENT_REMINDER_SECONDS 86400; EXTERNAL_PAYMENT_ESCALATION_SECONDS 259200.
- WORK_COMPLETION_ESCALATION_SECONDS 86400; HONOUR_APPEAL_SLA_SECONDS 259200; FUNDING_START_BUFFER_SECONDS 900.
- Monthly AI/SMS/payment subsidy budgets: owner sets explicit hard caps before pilot; unset disables billable optional features.
- Production default RECORD_ONLY only after pilot gate; ESCROW opt-in after provider gate. MOCK dev/test/staging only.
