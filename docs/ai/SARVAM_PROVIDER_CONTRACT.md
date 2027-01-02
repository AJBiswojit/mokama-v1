# Sarvam provider contract (Prompt 19, Phase 1, corrected)

Status: **verified from official Sarvam documentation on 2026-12-29. No adapter exists yet,
and no live call has been made.** Only verified facts are recorded. Anything not verified
is listed under "Open items" and must not be implemented as fact.

## Approved selection (owner)

| Capability | Approved provider model | Status |
| --- | --- | --- |
| Speech to text | `saaras:v4` | Default. Legacy `saaras:v3` not used. |
| Text to speech | **`bulbul:v3`** | Approved default. Must be sent explicitly. |
| Language model | `sarvam-105b` | Approved. Introductory pricing, time-limited (see below). |

`bulbul:v4-flash` is documented here as a **future alternative only**. It is not used, and the
adapter must never fall back to it or to any other model automatically. Switching models
requires a new decision record and a new price version.

## Source documents

| Area | Official URL | Verified |
| --- | --- | --- |
| STT REST | https://docs.sarvam.ai/api-reference/speech-to-text/transcribe | 2026-12-29 |
| TTS REST | https://docs.sarvam.ai/api-reference/text-to-speech/convert | 2026-12-29 |
| TTS overview (languages, formats, limits) | https://docs.sarvam.ai/api/api-guides-tutorials/text-to-speech/overview | 2026-12-29 |
| Chat completion v1 (Sarvam-105B) | https://docs.sarvam.ai/api-reference/chat/chat-completions-v1 (search-indexed official reference; primary page content seen through search extract) | 2026-12-29 |
| Chat completion guide | https://docs.sarvam.ai/api/api-guides-tutorials/chat-completion/overview | 2026-12-29 |
| Pricing (pages 1 and 2) | https://docs.sarvam.ai/api/getting-started/pricing | 2026-12-29 |
| Rate limits | https://docs.sarvam.ai/api/getting-started/rate-limits | 2026-12-29 |
| Commercial licensing | https://docs.sarvam.ai/api/getting-started/commercial-licensing | 2026-12-29 |

## Authentication

- STT and TTS: header `api-subscription-key: <key>`.
- Chat completions `POST /v2/chat/completions` (approved, see the V2 section; V1 is not used at runtime): `api-subscription-key` header, or
  `Authorization: Bearer <token>`. The adapter uses the `api-subscription-key` header only.
- Keys are read from configuration, never printed, logged or stored in repository files.

## Speech to text: `POST https://api.sarvam.ai/speech-to-text`

| Item | Verified value |
| --- | --- |
| Body | multipart form, field `file` |
| Model | `saaras:v4` (default); `mode` defaults to `transcribe` |
| Audio length | up to 30 s on REST (longer needs the Batch API, out of scope) |
| Formats | WAV, MP3, AAC, AIFF, OGG, OPUS, FLAC, MP4/M4A, AMR, WMA, WebM, PCM |
| Raw PCM | `input_audio_codec=pcm_s16le` at 16 kHz mono 16-bit only; `pcm_l16`, `pcm_raw` unsupported |
| Language | `language_code` BCP-47; `unknown` auto-detects |
| Odia | **`od-IN`** (not `or-IN`) |
| Timestamps | `timestamp_granularity` (`word` only on `saaras:v4`); `with_timestamps` is legacy |
| Keyterms | up to 50 terms, 64 characters each, `saaras:v4` only |
| Response | `request_id`, `transcript`, `language_code` (nullable), optional `language_probability`, optional `words`/`segments` |
| Errors | 400, 402, 403, 429, 500, 503 |

STT response `language_code` values: the BCP-47 codes `hi-IN`, `bn-IN`, `kn-IN`, `ml-IN`, `mr-IN`,
`od-IN`, `pa-IN`, `ta-IN`, `te-IN`, `en-IN`, `gu-IN`, `as-IN`, `ur-IN`, `ne-IN`, `kok-IN`, `ks-IN`,
`sd-IN`, `sa-IN`, `sat-IN`, `mni-IN`, `brx-IN`, `mai-IN`, `doi-IN`, or JSON `null` when no language
is detected (REST reference, fetched 2026-12-29). `unknown` is a request-side value only. It is not
documented as a response value, so a response containing it is treated as malformed (fail closed).
Open verification: confirm in live certification whether any response returns `unknown`.
`language_probability` is returned only for auto-detected requests and is never required.

## Text to speech: `POST https://api.sarvam.ai/text-to-speech`

| Item | Verified value |
| --- | --- |
| Body | JSON object |
| Model | **`bulbul:v3`** sent explicitly (API default when omitted is also v3; the adapter never relies on the default) |
| Text | 1 to 2,500 characters (REST); the product cap is smaller and defined by the template layer |
| `language_code` | required; one of `hi-IN`, `en-IN`, `bn-IN`, `gu-IN`, `kn-IN`, `ml-IN`, `mr-IN`, `od-IN`, `pa-IN`, `ta-IN`, `te-IN` |
| Speaker | must match the model. v3 has 37 names; default `shubh` |
| Ranges | `pace` 0.5–2.0 (1.0); `pitch` -0.5–0.5 (0.0); `loudness` 0.1–2.5 (1.0); `temperature` 0.01–1.0 (0.6) |
| `speech_sample_rate` | REST: 8000, 16000, 22050, 24000, 32000, 44100, 48000 (default 22050) |
| `output_audio_codec` | default `wav`; `mp3`, `aac`, `flac`, `opus`, `linear16`, `mulaw`, `alaw` also listed. `opus` needs 8000/16000/24000/48000 Hz |
| `enable_cached_responses` | Beta; behaviour not guaranteed. **Must be `false`** for this product |
| `enable_preprocessing` | default false |
| `dict_id` | `p_` + 8 hex; unknown returns 404 |
| Response | `request_id`, `audios` (base64; decode before use) |
| Errors | 400, 402, 403, 422, 429, 500 |

Bulbul v3 limits equal Bulbul v4-flash limits per the official TTS page.

### Speakers for Bulbul v3 (official list)

shubh, aditya, ritu, priya, neha, rahul, pooja, rohan, simran, kavya, amit, dev, ishita,
shreya, ratan, varun, manan, sumit, roopa, kabir, aayan, ashutosh, advait, anand, tanya,
tarun, sunny, mani, gokul, vijay, shruti, suhani, mohit, kavitha, rehan, soham, rupali.

## Language model: `POST https://api.sarvam.ai/v2/chat/completions` (Sarvam-105B, V2 approved)

Owner decision D-19-H approves V2. It supersedes the earlier V1 selection. V1 is legacy and is not used,
and there is no automatic fallback between endpoints.

| Item | Verified value |
| --- | --- |
| Model | `sarvam-105b` (128K context). `sarvam-105b-conversations` (32K) is **not** approved |
| Auth | `api-subscription-key` header (V2 also accepts `Authorization: Bearer`; the adapter sends the header only) |
| Body | `model`, `messages` (roles per API), optional `temperature`, `top_p`, `reasoning_effort`, `max_tokens`, `stream`, `stop`, `response_format` |
| Structured output | `response_format: {"type":"json_schema","json_schema":{...}}` (guaranteed schema) or `json_object` (valid JSON, no schema). The adapter uses `json_schema` only |
| Reasoning | **on by default** upstream. The adapter always sends `reasoning_effort: null` (JSON null, never the string `"null"`, never omitted). The sarvam-105b model page documents `reasoning_effort=None` as the way to turn reasoning off (owner decisions D-19-F and D-19-H). Reasoning tokens would otherwise bill as completion tokens |
| `max_tokens` | Sent explicitly: 512 (job parse), 768 (dispute summary). On V2, omitting it lets generation run to the context limit, so it is never omitted. Plan ceiling: Starter 4096, Pro 16384, Business 128000 |
| Response | `choices[].message.content`; `finish_reason` values are `stop`, `length`, `tool_calls`, `content_filter`, `function_call`. Only `stop` is accepted. Usage: `prompt_tokens`, `completion_tokens`, `total_tokens` (optional `prompt_tokens_details.cached_tokens`, a subset of `prompt_tokens`; see the V2 section) |
| Errors | 400, 403, 422, 429, 500 |

Pre-release detail to re-verify before go-live: the v1 reference page is only seen through a
search extract. Parameter ranges above come from that extract and must be rechecked against
the live reference when the adapter is written.

## Pricing (official, INR, excludes GST, verified 2026-12-29)

Pay as you go (PAYG) rates. Plan rates are lower; this product uses **PAYG only**, because no
plan or credit purchase is authorized.

| Service | PAYG rate | Unit and rounding | Expiry |
| --- | --- | --- | --- |
| STT `saaras:v4` (REST) | ₹0.49 per minute | billed per second | none stated |
| TTS `bulbul:v3` | ₹3.00 per 1,000 characters | rounded to the nearest character | none stated |
| TTS `bulbul:v4-flash` (not used) | ₹2.00 per 1,000 characters | as above | none stated |
| Sarvam-105B input | ₹10 per 1M tokens | per token | **Introductory pricing**, see below |
| Sarvam-105B cached input | ₹0.25 per 1M tokens | per token | introductory |
| Sarvam-105B output | ₹25 per 1M tokens | reasoning tokens bill as output | introductory |

**Sarvam-105B introductory pricing.** The official pricing page lists `sarvam-105b` under
"Introductory pricing", and states that introductory pricing applies to `sarvam-105b`,
`sarvam-105b-conversations` and two DeepSeek models "through the end of 2026". The page does
not state a separate end date for `sarvam-105b`. The approved exclusive boundary is
**2027-01-01T00:00:00+05:30** (the same instant as the end of 2026-12-31 Asia/Kolkata). It is not
extended, and no 2027 rate is invented. The price-version record must carry that
expiry, and admission must fail closed after it unless a verified successor price is recorded.

**Status as of 19C-3 evidence.** The owner reports that the boundary has passed. The sandbox clock
reads 2027-01-02 UTC while the session date is 2026-12-29; this is recorded for the owner.
The public pricing page read in 19C-3 still lists the intro rate and does not state an end date
for `sarvam-105b` specifically. No successor price is recorded in production, none was activated,
and no 2027 rate is known to this repository. Offline E2E uses `synthetic-e2e` successor versions
only, labelled as test fixtures. A synthetic successor is refused after 90 days of verification age.

Currency note: the pricing page is in INR and states approximately ₹94 = $1. No conversion is
used by this product.

## Rate limits (PAYG, per account, verified 2026-12-29)

| API | Limit |
| --- | --- |
| STT REST | 150 req/min |
| TTS REST and HTTP stream | 150 req/min |
| Sarvam-105B (`sarvam-105b`) | 60 req/min |
| Batch STT (not used) | 20 req/min |

Per-account enforcement, token-bucket replenishment. Over-limit responses are `429`. Plan
limits are higher but not applicable (no paid plan authorized). Our own quotas (Prompt 19
authorization) are stricter and are enforced in the application, not by the provider.

## Errors and billing-relevant responses

- `402` (`insufficient_quota_error`): credits exhausted. Distinct from `429`. Treated as
  **provider refusal before execution** only when the response proves no work ran; otherwise
  the attempt is UNKNOWN.
- `429`: rate limit. The application never retries a billable call after an ambiguous submission.
- `5xx` and timeouts after submission: UNKNOWN cost unless provider usage proves otherwise.

## Commercial terms (official, verified 2026-12-29)

- Output generated while credits are consumed on the account carries a production license
  (per the Sarvam EULA). Free credits (₹100 for verified users) count.
- Re-selling Sarvam voices or models as a standalone product is not permitted.
- Instant voice cloning is out of scope. Only preset voices are approved.
- Generated audio must be created on the company's own account and stored under the
  retention rules of this product (no retention by default).

## Locale mapping (application locale stays unchanged)

| App locale | STT / TTS code | Note |
| --- | --- | --- |
| `en` | `en-IN` | verified |
| `hi` | `hi-IN` | verified |
| `or` | `od-IN` | verified in both STT and TTS lists; Odia production gated on native evaluation |

## Re-verification on 2026-12-29 (Batch 19B)

The STT REST reference and the chat completion v1 reference were fetched directly from the official
pages and the TTS convert reference was fetched too. Confirmed: STT `model`, `mode`, `language_code`, the
multipart `file` field, nullable `language_code` in the response, and the 30 s limit. TTS `text`,
`language_code`, `speaker`, `model`, `speech_sample_rate`, `output_audio_codec` (default `wav`),
`enable_cached_responses` (default false), the ranges, and the base64 `audios` response. Chat v1:
`model`, `messages`, `reasoning_effort` (sent as JSON `null`), `max_tokens` (512 job parse, 768 dispute summary), `response_format`
(`json_schema` or `json_object`), and the error set. The adapters implement these exactly. Items not
shown on the fetched pages are listed under Open items.

## Open items (not verified; must not be implemented as fact)

1. **Sarvam-105B pricing after the introductory period.** The approved boundary
   `2027-01-01T00:00:00+05:30` has passed, per the owner's correction in Batch 19C-3. No charge
   after it is admissible unless the operator records a verified successor price. Current official
   post-introductory rates were **not** verified in 19C-3. Date discrepancy recorded for the owner:
   the sandbox clock reads 2027-01-02 UTC while the session date is 2026-12-29.
2. **Data retention, provider logging and caching for these endpoints.** The privacy and data
   pages were not fetched. Until verified, the product treats every request as potentially
   retained by the provider and sends redacted input only.
3. **`sarvam-105b` v1 reference details** (exact `response_format` schema shape, `max_tokens`
   plan ceiling by product tier) are seen only through search extracts. Recheck before the
   adapter is written.
4. **Pricing for STT `saaras:v4` at plan tiers and for Dictate** is not used.
5. **Bulbul v3 output format support for `opus` on v3 specifically** is inherited from the
   shared TTS page; not separately verified for v3.
6. No live calls have been made. Every provider behaviour above is documentation-based.
7. **[RESOLVED by D-19-H: V2 approved]** Chat v1 `reasoning_effort` enum values. The page says `medium` is the default and that `null`
   turns reasoning off. The adapter sends `null` (owner decision D-19-F). The V1 page also gives `low`
   as the default in one place, and the chat page recommends V2 over V1. The adapter now uses V2 (the
   owner-approved endpoint). The V1 conflict is recorded for history; V2 documents `null` as reasoning off.
8. **Chat v1 `usage` fields.** The page lists `usage` as an optional object without its inner fields. The
   adapter requires `prompt_tokens`, `completion_tokens` and `total_tokens`, all non-negative integers, with
   `total_tokens == prompt_tokens + completion_tokens`. Missing, null, negative, non-integer or contradictory
   usage is UNKNOWN and is never treated as a free call. Authoritative reported expenditure is never
   reduced silently.
   Cached input: the official V2 example documents `prompt_tokens_details.cached_tokens`. The adapter reads it
   when present. It must be a non-negative integer no greater than `prompt_tokens`; absent or null means no
   cached input is claimed. Anything malformed or impossible is an UNKNOWN outcome. The cached part is charged
   once, at the cached rate, and the rest at the input rate. Discount applicability and billing for
   `sarvam-105b` are still unverified, so the cached rate is applied only under the introductory price row.
9. **Chat v1 `response_format.json_schema` inner keys** (`name`, `schema`, `strict`). The page documents the
   outer `json_schema` type only. The adapter sends the three inner keys as the conventional shape. Confirm
   against the live reference before any production use.

## V2 verification (2026-12-29, Batch 19B async integration)

Read-only checks of the official pages, with no live request:

- `POST https://api.sarvam.ai/v2/chat/completions`. The model list includes `sarvam-105b`. Unknown model IDs return 404.
- Correction: an earlier note said V2 documents no cached-token field. That was wrong; the V2 example includes it.
- `sarvam-105b` model page: reasoning is on by default and is turned off with `reasoning_effort=None`.
  With reasoning off the default temperature is 0.6. The adapter sends no temperature and therefore
  takes that documented default.
- `sarvam-105b-conversations` has reasoning always off. It is not approved for this product.
- V2 reasoning levels for `sarvam-105b` are `medium` as the documented value and `low`, `high`, `max`
  on reasoning models in general. `none` is documented for other models, not for `sarvam-105b`. The
  adapter uses JSON `null` for `sarvam-105b`, as the model page describes.
- `response_format` `json_schema` takes `name` (alphanumeric, `_`, `-`), `schema`, `strict` and an optional
  `description`. The adapter sends `name`, `schema` and `strict: true`.
- Usage: `prompt_tokens`, `completion_tokens`, `total_tokens`, and `prompt_tokens_details.cached_tokens` (the
  official V2 example documents it). Reasoning-token detail is not documented, and reasoning is off. Cached tokens
  are a subset of prompt tokens and are never counted twice. Applicability of the cached rate still needs
  billing confirmation before production.
- `finish_reason`: `length` truncates, `content_filter` withholds. The adapter accepts `stop` only.
- `max_tokens`: unset on V2 means generation runs to the context limit. The adapter always sets it.

Still not verified: whether the cached-token discount applies to `sarvam-105b` billing, and the live behaviour of every
field. Live certification remains deferred.


## STT language mismatch (owner decision D-19-K)

A structurally valid, nonempty transcript from the authenticated employer's request is returned, not discarded.
The response carries `requested_language`, `detected_language`, `review_required` and `review_reason`.
`language_mismatch` and `language_undetermined` require user review before any downstream job parsing.
Expenditure is settled before this decision. The request is never resubmitted because of a mismatch.

## STT price lifecycle (decision D-19-J)

The approved rate is the pay-as-you-go ₹0.49 per minute, billed per second, from the official pricing page.
Versions are provisioned only by `scripts/provision_ai_price.py` (operator path, dry run by default).
Admission refuses a missing, future, expired or unverified price with zero provider calls.
The rounding `ceil(billed_seconds × 490000 / 60)` is a MoKama policy, not a provider rule.
Provider-confirmed billing is not returned by this adapter, so STT cost is recorded as an estimate.

## Job-parse structured output v2 (Batch 19C-3)

Supersedes the four-field draft (`trade`, `city`, `headcount`, `hourly_rate_paise`). The decision is
recorded in `docs/DECISIONS.md`. The model and endpoint are unchanged: `sarvam-105b` on
`POST /v2/chat/completions`.

| Item | Value |
| --- | --- |
| Prompt identity | `job_parse_v2` (in the intent fingerprint and `ai_suggestions` params) |
| System prompt | Fixed constant. It carries the Part I I3 rules plus the approved `end_time` and `wage_scope` fields. User text never enters it |
| User message | `Reference date (Asia/Kolkata): YYYY-MM-DD` line, separator, then the sanitised employer text. The date is fixed per logical parse |
| Schema | `response_format: json_schema`, `strict: true`, `additionalProperties: false`. Every key required; nullable types for optional values |
| Keys | `title`, `trade_text`, `job_type`, `start_date`, `end_date`, `start_time`, `end_time`, `workers_needed`, `wage_scope`, `wage_per_day_rupees`, `rate_per_hour_rupees`, `max_hours`, `location_text` (`state`, `district`, `block`, `locality`), `description`, `language_detected`, `missing_fields`, `uncertain_fields`, `confidence` |
| Not in the schema | Any identifier, payment or funding field, status, publication flag, commission, or rupee-to-paise value |
| Money | Rupees as strict JSON numbers, bounded to 1,000,000. Converted to paise in code only |
| `reasoning_effort` | Still explicit JSON `null` |
| `max_tokens` | Still 512. Not raised |
| Finish reason | Only `stop` is accepted. Unchanged |
| Usage | Unchanged reconciliation: total equals prompt plus completion, cached tokens a subset of prompt |
| Local validation | `Extraction` is a strict model. Wrong types, booleans as numbers, string money, unknown keys, out-of-range values and missing keys are refused at parse |

Measured evidence (synthetic, offline, no live call):

- canonical synthetic output: 532 characters (cap `LLM_MAX_CONTENT_CHARS` = 16,000);
- outbound request overhead excluding user text: 3,563 characters;
- schema: 2,016 characters.

No live provider token measurement exists for v2. The 512-token output limit is kept. If a live
evaluation later shows truncation (`finish_reason` other than `stop`), the refusal path applies and
the limit must be changed through a recorded decision, not silently.

Tests: `tests/unit/test_sarvam_llm.py` (schema, strict parse, hostile output) and
`tests/unit/test_sarvam_provider.py` (wire body through `httpx.MockTransport`).
