# Sarvam provider contract (Prompt 19, Phase 1)

Status: **verified from official documentation on 2026-12-29. No adapter exists yet, and
no live call has been made.** Verified facts only. Anything not listed here is not
assumed.

Sources (official, fetched for this record):

- Speech to text, REST: https://docs.sarvam.ai/api-reference/speech-to-text/transcribe
- Text to speech, REST: https://docs.sarvam.ai/api-reference/text-to-speech/convert
- Text to speech overview (language list, formats, limits): https://docs.sarvam.ai/api/api-guides-tutorials/text-to-speech/overview
- Pricing (earlier fetch, page 1 only; see "Open items"): https://docs.sarvam.ai/api/getting-started/pricing

## Speech to text (REST)

| Item | Verified value |
| --- | --- |
| Method and URL | `POST https://api.sarvam.ai/speech-to-text` |
| Auth | header `api-subscription-key` |
| Body | multipart form with a `file` field |
| Audio length | up to 30 seconds on REST; longer audio requires the Batch API (not used here) |
| Formats | WAV, MP3, AAC, AIFF, OGG, OPUS, FLAC, MP4/M4A, AMR, WMA, WebM, PCM |
| Raw PCM | `input_audio_codec=pcm_s16le` at 16 kHz mono 16-bit only; `pcm_l16` and `pcm_raw` are not supported on this endpoint |
| Model | `saaras:v4` (default and recommended); `saaras:v3` is legacy |
| Mode | `transcribe` (default), `translate`, `verbatim`, `translit`, `codemix` |
| `language_code` | BCP-47 from the list below, or `unknown` for auto-detect |
| Odia code | **`od-IN`** (not `or-IN`) |
| Timestamps | `timestamp_granularity` (`word` supported only by `saaras:v4` in transcribe, codemix, verbatim and translit; `segment`). `with_timestamps` is legacy |
| Diarization | Not on REST; Batch API only, separate pricing (out of scope) |
| Keyterms | up to 50 terms, 64 characters each, `saaras:v4` only, JSON array in one field |
| Response | `request_id`, `transcript`, `language_code` (nullable), optional `words`/`segments`, optional `language_probability` |
| Errors | 400, 402, 403, 429, 500, 503 |

Supported `language_code` values: `unknown`, `hi-IN`, `bn-IN`, `kn-IN`, `ml-IN`, `mr-IN`,
`od-IN`, `pa-IN`, `ta-IN`, `te-IN`, `en-IN`, `gu-IN`, `as-IN`, `ur-IN`, `ne-IN`,
`kok-IN`, `ks-IN`, `sd-IN`, `sa-IN`, `sat-IN`, `mni-IN`, `brx-IN`, `mai-IN`, `doi-IN`.

## Text to speech (REST)

| Item | Verified value |
| --- | --- |
| Method and URL | `POST https://api.sarvam.ai/text-to-speech` |
| Auth | header `api-subscription-key` |
| Body | JSON object |
| `text` | 1 to 2,500 characters (REST) |
| `language_code` | required; one of the 11 codes below |
| Models | `bulbul:v4-flash` (recommended for new integrations); `bulbul:v3` is the API default when `model` is omitted, so the adapter must always send `model` explicitly |
| Speakers | not shared between models; a mismatched speaker returns 400. v3 default `shubh`; v4-flash default `shubh_enhi_ads` |
| `pace` | 0.5 to 2.0 (default 1.0) |
| `pitch` | -0.5 to 0.5 (default 0.0) |
| `loudness` | 0.1 to 2.5 (default 1.0) |
| `temperature` | 0.01 to 1.0 (default 0.6) |
| `speech_sample_rate` | 8000, 16000, 22050, 24000, 32000, 44100, 48000 Hz (REST; default 22050) |
| `output_audio_codec` | default `wav`; `opus` requires a rate of 8000, 16000, 24000 or 48000 (not 22050) |
| `enable_preprocessing` | default false |
| `enable_cached_responses` | Beta; behaviour not guaranteed. **Must stay false** for this product |
| `dict_id` | `p_` + 8 hex characters; unknown ID returns 404 |
| Response | `request_id`, `audios` (list of base64 strings, decode before use) |
| Errors | 400, 402, 403, 422, 429, 500 |

Supported `language_code` values for TTS: `hi-IN`, `en-IN`, `bn-IN`, `gu-IN`, `kn-IN`,
`ml-IN`, `mr-IN`, **`od-IN`**, `pa-IN`, `ta-IN`, `te-IN`. The TTS page calls these 11
languages; the Odia code matches the STT code.

## Decisions taken from this contract

1. Odia code is `od-IN` for both STT and TTS. The adapter maps the app's `or` locale to
   `od-IN` at one place, with a test. Odia remains **gated on native evaluation**
   (D-19/Part M). Nothing here authorizes Odia production.
2. STT is capped at 30 s and 6 MiB on the app side, which matches the Prompt 19 audio
   limits. Longer audio is rejected, never truncated silently.
3. TTS sends `model` explicitly as `bulbul:v4-flash`, and `enable_cached_responses=false`.
   Private audio is never cached by the provider.
4. TTS input is limited to the approved fixed templates and authorized job summaries.
   The 2,500 character provider cap is not a product limit; the product cap is smaller
   and defined by the template layer.

## Open items (not verified; do not implement until verified)

- Pricing page 2 and the rupee-per-unit values for `saaras:v4` are not confirmed.
  Earlier page 1 values (STT ₹0.49/min PAYG, TTS Bulbul v3 ₹3.00 and v4-flash ₹2.00 per
  1,000 characters) must be re-verified before any micro-rupee price version is written.
- Rate limits: the verified official page is https://docs.sarvam.ai/api/getting-started/rate-limits.
  Not yet fetched; the search-snippet figures (20 req/min REST) are not authoritative.
- Batch API, streaming and WebSocket are out of scope for Prompt 19.
- Live provider execution stays disabled. No API key or account is used by this work.
