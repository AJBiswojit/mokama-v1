<!-- Session wrapper: see docs/SESSION_TEMPLATE.md -->
**Files to read first (only these, not the whole guide):**
- `docs/guide/PART_M_v3_contracts.md`
- `docs/MASTER_CONTEXT.md`
- `docs/SANDBOX.md`
- `docs/guide/PART_D_database.md`
- `docs/guide/PART_G_api.md`
- `docs/guide/PART_I_ai_rules.md`
- `docs/guide/PART_J_security_privacy.md`

---

## PROMPT 19: AI module
**Depends on:** 18. **Read:** Part I (all), Part G7, Part D7 (ai_suggestions), Part J.

```text
TASK: Build the AI module exactly as specified in Part I.

BUILD
1. Provider interfaces with real adapters AND fakes: SpeechToText, TextToSpeech, LLM. Adapters read keys from env; every call has a timeout (STT 15 s, LLM 20 s), one retry on temporary errors, a circuit breaker, and cost/latency logging into ai_suggestions.
2. POST /ai/stt: multipart audio up to 30 s and a size cap, language hint (or, hi, en), returns text and detected language. Reject other content types. Do not keep the audio after transcription unless the user consents; default is delete immediately.
3. POST /ai/jobs/parse: input text (and optional language). Pipeline: (a) mask phone numbers and obvious personal data, (b) call the LLM with the system prompt from I3 and a strict JSON schema, (c) validate the output with Pydantic, (d) map trade and location names to reference ids with pg_trgm fuzzy matching across en/hi/or names (return top candidates with scores, never guess below the threshold), (e) return a draft job + confidence + missing_fields + warnings. The draft is NEVER saved as a job automatically; the client shows it to the employer, who edits and confirms through POST /jobs.
4. POST /ai/tts: text to speech for fixed notification texts and job summaries in Odia/Hindi. Cache by hash(text, language, voice) in object storage. Rate limit.
5. Admin dispute summary: POST /admin/disputes/{id}/ai-summary builds the summary ONLY from database facts passed in a structured form (timeline, claims, evidence list, amounts, rules), returns: neutral summary, points of agreement, points of conflict, relevant rules from this guide, and 2-3 suggested resolution options marked "suggestion only". Stores nothing as a decision.
6. Duplicate and fraud assistance: a job (and on-submit hook) comparing name + date of birth + block, document hashes, and phone-pattern anomalies; creates risk_flags with a score; never blocks automatically.
7. Feedback endpoint: stores accepted/corrected output in ai_suggestions.user_correction for evaluation.
8. Safety: user text goes only into the user message, never into the system prompt; strip or neutralise instructions; output is data, validated, never executed; no secrets in prompts; timeouts and fallbacks return a clear AI_UNAVAILABLE error so the client falls back to the manual form; AI_ENABLED flag and per-feature kill switches in settings.
9. Evaluation set: tests/ai_golden/ with at least 20 job utterances (Odia, Hindi, English, mixed, noisy, ambiguous) and the expected structured result; a test runner using the fake LLM for CI and an optional script to run the same set against the real LLM and report accuracy by field.

TESTS: schema validation failures handled, prompt-injection attempts in job text do not change the output schema or leak the system prompt, fuzzy match thresholds, location/trade mapping, rate limits, kill switches, fallbacks, cost logging, privacy (phone masked before the LLM call).
```


## V3 mandatory acceptance criteria
M7 consent/redaction, hard budget, native Odia tests and manual fallbacks. Treat Part M as binding and superseding any conflicting legacy instruction above. Add specific tests for this prompt; record evidence and future dependencies in docs/PROGRESS.md.
