# Voice-assisted employer job drafting (Prompt 19, Batch 19C-3)

Status: **Implemented for the 19C-3 contract; verdict recorded in the status document.** The sixteen
E2E workflows, the restricted `mokama_app` journey and the 35-scenario synthetic language dataset
are implemented and passing. Remaining gaps are external: native Odia review, live provider
evaluation and current official post-introductory pricing. See "Acceptance status" at the end.
This document is not Prompt 19 acceptance evidence by itself.

Binding sources: Part I I1 to I5, Part M1 and M7, Prompt 19 item 4 (TTS is separate).

## 1. Journey

```
Client                       Server
  | record <= 30 s WAV
  |--- POST /api/v1/ai/stt (multipart: file, language or|hi|en) -->  Stage A (independent paid op)
  |<-- transcript (private, no-store, nothing stored) ---------------
  | shows transcript; employer edits or corrects it
  |--- POST /api/v1/ai/job-parse {text, source} -->                   Stage B (independent paid op)
  |<-- draft + reference suggestions (no-store) ---------------------
  | shows editable draft, AI-filled fields marked, employer chooses
  |    funding plan, address, worker-count resolution, confirms
  |--- POST /api/v1/jobs (ordinary JobCreate, Idempotency-Key) -->   the ONLY path that creates a job
  |<-- 201 job (existing publication rules apply) ------------------
```

- Stage A and Stage B are **separate authenticated operations**. Nothing chains STT into the LLM.
  A successful transcript never implies permission to parse, and a parse never repeats STT.
- The server does not persist transcripts. The client keeps the text it needs for a retry.
- Manual typing uses Stage B with `source: "typed"` and needs only AI_PROCESSING consent.
- Every outcome that is not a draft is the standard `AI_UNAVAILABLE` manual fallback, with an
  empty `details` object in the envelope. The client then shows the ordinary manual form.

## 2. Four object classes (never interchangeable)

| Class | Produced by | Trust | Where it may go |
| --- | --- | --- | --- |
| 1. Provider extraction (`Extraction`) | Sarvam-105B V2 structured output | Untrusted | Strict parse, then discarded. Never persisted. |
| 2. Validated suggestion (`VoiceDraft`) | `voice_draft.build_draft` (deterministic) | Validated, advisory | Returned to the employer for review only. |
| 3. Authoritative match (`ReferenceResolution`) | `reference_resolution.resolve_references` (DB catalogue) | Authoritative IDs, suggested | Returned for review. Selected IDs are re-validated by `POST /jobs`. |
| 4. Employer-confirmed input (`JobCreate`) | The employer's explicit submission | Confirmed by a human request | `POST /jobs` only. |

The provider never constructs a `JobCreate`. The draft endpoint never calls the job service.

## 3. Endpoint contracts

### 3.1 `POST /api/v1/ai/stt` (unchanged by 19C-3)

Multipart `file` (WAV, at most 30 s and 6 MiB) and `language` (`or`, `hi`, `en`).
Requires an active employer, AI_PROCESSING and VOICE_PROCESSING. Response is `no-store`.

```json
{
  "status": "transcript",
  "locale": "od-IN",
  "transcript": "<employer speech as text>",
  "requested_language": "or",
  "detected_language": "or",
  "review_required": false,
  "review_reason": null
}
```

A null or mismatched detected language sets `review_required: true`. Nothing is parsed
automatically. Language codes map `or` to `od-IN`, `hi` to `hi-IN` and `en` to `en-IN`.
Requested, detected, undetermined and employer-corrected languages stay distinct.

### 3.2 `POST /api/v1/ai/job-parse`

Request (`extra="forbid"`):

```json
{
  "text": "Need 3 masons tomorrow at 800 per worker, 9 to 5, Khordha",
  "source": "voice_transcript"
}
```

- `text`: 1 to 4000 characters. The confirmed text, which the employer may have edited.
- `source`: `typed` (default) or `voice_transcript`. It is a client claim, not proof of origin.
  It only adds the VOICE_PROCESSING consent check. No operation ID is accepted, because the STT
  stage stores nothing that could prove ownership.

Authorisation is re-evaluated on every request: authenticated session, active employer role,
the AI_PROCESSING consent version, and VOICE_PROCESSING when `source` is `voice_transcript`.
Consent is checked at the pre-check, again at admission, and again at attempt creation.
AI_EVALUATION_RETENTION is optional and independent.

Response `200` (`no-store`):

```json
{
  "status": "draft",
  "draft": {
    "status": "review_required",
    "title": "Mason for three days",
    "trade_text": "Masonry",
    "job_type": "per_day",
    "start_date": "2027-01-04",
    "end_date": "2027-01-06",
    "start_time": "09:00",
    "end_time": "17:00",
    "wage_per_day_paise": 80000,
    "rate_per_hour_paise": null,
    "max_hours": null,
    "description": "Brick and plaster work at the site",
    "workers_needed": 1,
    "requested_worker_count": 3,
    "employer_selections_required": ["funding_plan", "worker_count_resolution"],
    "missing_fields": ["address_text"],
    "uncertain_fields": [],
    "warnings": ["one_worker_per_job"],
    "reference_date": "2026-12-29"
  },
  "references": {
    "trade": {"status": "exact", "id": "<catalogue uuid>", "label": "Masonry", "candidates": []},
    "state": {"status": "exact", "id": "<catalogue uuid>", "label": "Odisha", "candidates": []},
    "district": {"status": "exact", "id": "<catalogue uuid>", "label": "Khordha", "candidates": []},
    "block": {"status": "missing", "id": null, "label": null, "candidates": []},
    "address_text_missing": true,
    "conflicts": []
  }
}
```

The example is illustrative and synthetic. Identifiers and values come from the catalogue and the
text at runtime.

Non-draft outcomes return `503 AI_UNAVAILABLE` with an empty `details`. Input refused by the
sanitiser, or too long, returns `422 VALIDATION_FAILED` with `details.errors[].reason`, so the
employer can correct the text.

### 3.3 `POST /api/v1/jobs` (existing, unchanged)

The employer submits an ordinary `JobCreate` after completing the draft. Existing validation,
publication rules and side effects apply. No AI route calls this path.

## 4. Field mapping: voice draft to `JobCreate`

| `JobCreate` field | Source | Rule when absent or unresolved |
| --- | --- | --- |
| `title` (5 to 100) | Extraction `title` | Missing. Never padded or truncated. |
| `description` (10 to 2000) | Extraction `description` | Missing if absent or shorter than 10. Never filled with filler text. |
| `trade_id` | `references.trade` (catalogue) | Missing unless exact. Ambiguous requires explicit selection. Never an AI UUID. |
| `job_type` | Extraction `job_type` | Missing. Never inferred from the other wage basis. |
| `start_date`, `end_date` | Extraction dates | Missing if absent. Past or inverted dates are flagged, never moved. |
| `start_time`, `end_time` | Extraction times | Missing if absent. Uncertain times are not made exact. End must be after start (no overnight). |
| `wage_per_day_paise` | Extraction `wage_per_day_rupees` x 100 | Exact paise only (fraction of a paisa refused). Never divided, multiplied or converted to hourly. |
| `rate_per_hour_paise` | Extraction `rate_per_hour_rupees` x 100 | As above. Never converted to daily. |
| `max_hours` | Extraction `max_hours` | Required for hourly. Must fit the calendar day. |
| `state_id`, `district_id`, `block_id` | `references` (catalogue) | Missing unless exact or implied by a unique catalogue hierarchy. Conflicts are `contradictory`. |
| `address_text` (5 to 500) | Never from AI | **Always missing.** The employer enters the worksite address. |
| `pincode` | Never from AI | Optional. Not inferred. |
| `funding_plan` | Never from AI | **Employer selection required** (listed in `employer_selections_required`). |
| Worker count | `requested_worker_count` | One worker per job (Part M1). See section 5. |

## 5. Multiple workers

- Creation quantity stays one. The stated quantity is kept as `requested_worker_count`.
- Any stated quantity above one returns the `one_worker_per_job` warning, adds
  `worker_count_resolution` to `employer_selections_required`, and makes the draft
  `review_required`. It is never complete until the employer resolves it.
- The AI never creates several jobs and never multiplies or divides wages.
- "₹800 per worker" (`wage_scope: per_worker`) keeps ₹800 per worker.
- "₹2,400 total for the group" (`wage_scope: group_total`) leaves the wage unset and reports
  `wage_per_worker` as missing. The total is never divided.
- An unstated scope keeps the number as a suggestion, flags `wage_scope_required`, and needs
  review. It is never multiplied.

## 6. Reference resolution

- Only the backend establishes IDs. The extraction carries labels and no identifiers. A
  provider-supplied UUID is refused at the strict parse.
- Matching is exact after NFC normalisation and case folding. English names and trade slugs
  always match. Hindi and Odia names match only when marked `reviewed` in the catalogue.
  An unreviewed translation never decides a match.
- Statuses: `exact`, `implied` (a unique parent inferred from a matching child), `ambiguous`
  (candidates returned, no pick), `missing`, `unknown` (the label is not echoed back),
  `inactive` (matches only inactive rows), `unsupported_geography` (matches only inactive
  geography), `contradictory` (for example a district from another state, or a block from
  another district).
- The hierarchy is enforced: district within state, block within district. Nothing is repaired.
- There is **no approved alias table** in the repository. Aliases are not matched. This is a
  tracked blocker, not an invented feature.
- Pilot geography is the active catalogue only. AI parsing never widens it.

## 7. Date and time rules

- Reference instant is the admission instant of the logical parse, converted to Asia/Kolkata.
  It is sent to the model as context and kept the same across retries of that parse.
- Relative words are resolved by the model from that reference date. The server then checks the
  result. Past start dates are flagged (`past_start_date`), never moved. Inverted dates are flagged.
- "Morning" or "evening" with no clock time: the model must null the time and list it in
  `uncertain_fields`. The server drops any time listed as uncertain.
- Leap days, month-end and year-end rollovers are covered by deterministic unit tests.

## 8. Privacy and untrusted content

- Transcripts, edits and provider output are untrusted. Text goes only into the user message.
  The system prompt is fixed and versioned (`job_parse_v2`).
- Outbound text passes the existing sanitiser first. It masks phone numbers, email addresses,
  URLs, Aadhaar-like and long numeric runs (bank-account shaped), PAN, IFSC, UPI handles,
  coordinates, labelled addresses, EXIF-style metadata and secret-looking fields. If sensitive
  content remains, the request is refused before any spend. Every outbound request body is built
  by `build_request`.
- Audio is never sent to the model, and is never stored by this feature.
- Nothing persists transcripts or provider output. The draft is returned once with `no-store`.
  Idempotency storage keeps a digest of the request intent, not the text.
- Unknown keys, provider IDs, financial fields (`payment_mode`, `funding_plan`, commission,
  escrow), string or boolean money, and out-of-range values are refused at the strict parse.
- Provider output cannot mutate a job, a booking, a payment, an Honour score or a notification.

## 9. Money and pricing

- Integer paise everywhere. ₹800 per day is 80000 paise. ₹100 per hour is 10000 paise.
- The wage ceiling `WAGE_SANITY_MAX_PAISE_PER_DAY` is read before any quota, reservation or
  provider call. A missing or invalid operator setting fails closed with `AI_UNAVAILABLE`.
- Sarvam-105B introductory pricing. The approved boundary is
  `2027-01-01T00:00:00+05:30`, exclusive. Nothing extends it and no 2027 rate is invented.
  The owner reports that this boundary has passed. The sandbox clock reads 2027-01-02 UTC while
  this session's stated date is 2026-12-29. That discrepancy is recorded for the owner and does
  not change the behaviour. Admission fails closed when the price is expired or when no successor
  price is recorded. Manual job entry and STT review stay available.
- Synthetic successor price versions exist only in tests (`synthetic-e2e`). Their verification
  date is a parameter. A successor older than 90 days is refused (`PRICE_MAX_VERIFICATION_AGE_DAYS`).
- STT has its own price. STT may remain available when parsing is unavailable.
- Current official post-introductory pricing has not been verified in this batch. No live
  provider call was made to check it.

## 10. Retry and accounting

- Parsing retries reuse the retained client text. They never repeat STT.
- Every provider wire attempt needs a durable attempt record first. Spend is settled from
  provider usage. An ambiguous outcome is recorded as UNKNOWN and keeps its exposure.
- A duplicate logical request is not charged again. Identical concurrent requests are admitted once.
- Successful STT spend is never reversed by a later parsing failure or a user cancellation.

## 11. Error envelopes

```json
{"error": {"code": "AI_UNAVAILABLE", "message": "AI assistance is currently unavailable. Please try again later.", "details": {}, "request_id": "..."}}
```

| Code | HTTP | Meaning for the client |
| --- | --- | --- |
| `AI_UNAVAILABLE` | 503 | Use the manual form. No reason is disclosed. |
| `AI_CONSENT_REQUIRED` | 403 | Ask for the missing consent (AI_PROCESSING or VOICE_PROCESSING). |
| `AI_CONSENT_VERSION_OUTDATED` | 409 | Re-accept the current consent version. |
| `AI_RATE_LIMITED` | 429 | Wait. Manual entry remains available. |
| `VALIDATION_FAILED` | 422 | The text was refused or too long. Correct it and retry. |

## 12. Client integration checklist

1. Record WAV up to 30 s. Call Stage A with the language hint. Show the transcript with an
   edit control. Do not auto-submit.
2. If `review_required` is true, prompt the employer to check the language and text.
3. When the employer is satisfied, call Stage B with `source: "voice_transcript"` and the
   edited text. Do not call Stage A again for a retry. Reuse the same text.
4. Show the draft. Highlight AI-filled fields. Show `missing_fields`, `uncertain_fields`,
   `warnings` and `employer_selections_required` as required work.
5. Let the employer choose references from `candidates` when `ambiguous`. Do not auto-pick.
6. Ask for the worksite address, the funding plan and the worker-count resolution. Do not
   pre-fill them from the draft.
7. On an `AI_UNAVAILABLE` outcome at any stage, show the manual form. The transcript stays
   available for the employer to copy.
8. Submit `POST /api/v1/jobs` only on an explicit employer action, with its own Idempotency-Key.

## 13. Acceptance status (honest)

| Item | Status | Evidence |
| --- | --- | --- |
| I3 extraction schema (provider and local strict parse) | Implemented | `tests/unit/test_sarvam_llm.py` (51 passed) |
| Deterministic I3 checks and paise conversion | Implemented | `tests/unit/test_ai_voice_draft.py` |
| Authoritative reference resolution | Implemented | `tests/integration/test_voice_job_parse.py` |
| Voice consent across stages, fail-closed ceiling | Implemented | `tests/integration/test_voice_job_parse.py` |
| Existing job-parse and consent regressions | Passing after supersession | Listed in the status document |
| Sixteen E2E workflows through ASGI (WF-01 to WF-16) | **Implemented and passing** | `tests/integration/test_voice_e2e_workflows.py` (24 passed) |
| Restricted `mokama_app` journey (WF-15 runtime) | **Implemented and passing** | `tests/integration/test_voice_restricted_runtime.py` |
| Language dataset (at least 20 scenarios) | **Implemented** (35 synthetic scenarios: en 21, hi 6, or 6, mixed 2) | `tests/integration/voice_language_dataset.py`, `tests/unit/test_voice_language_dataset.py`, `tests/integration/test_voice_language_dataset.py` |
| Native Odia review and pilot cases | **Not available** (owner prerequisite). Dataset evidence labels are `synthetic_contract_fixture`, `deterministic_validation` and `mocked_provider_output` only. No native-reviewed claim is made. | Blocker for pilot claims |
| Live provider evaluation | **Not run** (no live calls authorised) | Not a claim |
| Current official post-introductory pricing | **Not verified** in this batch | Blocker |
| Approved alias table for trades and places | **Not available** | Blocker |

Nothing in this document is native-reviewed language evidence. Mocked provider output proves
contract handling, not language accuracy.
