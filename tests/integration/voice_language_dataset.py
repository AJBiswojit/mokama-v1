"""Offline synthetic language dataset for Batch 19C-3 job drafting (data only, no I/O).

Every scenario is synthetic. Transcripts are synthetic. Provider outputs are mocked structured
JSON. Nothing here measures speech recognition, LLM extraction accuracy, or native-speaker
quality. Odia and Hindi strings are contract fixtures whose wording is not asserted and has not
been native-reviewed: the expectations derive from the mocked structured output and the backend
rules, not from reading the language.

Each scenario separates two expectation layers:

* ``raw``: what the untrusted provider extraction must look like (strict parse outcome and the
  values the model returned). This is the contract of the provider output only.
* the normalisation fields: what the backend must do with that extraction (draft status, flags,
  missing fields, normalised paise and dates, reference statuses, and the refused outcome).

``evidence`` is the single most accurate label for the scenario:

* ``synthetic_contract_fixture``: the text is the synthetic language input.
* ``deterministic_validation``: the expectation is a backend rule applied to a given extraction.
* ``mocked_provider_output``: the provider output itself is the point (valid or hostile JSON).

No scenario is labelled ``native_reviewed_example`` or ``live_provider_evaluation``: neither exists
for Batch 19C-3.
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass, field
from typing import Any, Literal

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
Evidence = Literal[
    "synthetic_contract_fixture", "deterministic_validation", "mocked_provider_output"
]

#: Controlled reference instants (one per logical parse). Never the wall clock.
REF_DEFAULT = dt.datetime(2027, 1, 2, 10, 0, tzinfo=IST)
REF_IST_ROLLOVER = dt.datetime(2026, 12, 31, 23, 30, tzinfo=IST)  # 23:30 IST; UTC is still 18:00
REF_MONTH_END = dt.datetime(2027, 1, 31, 10, 0, tzinfo=IST)
REF_LEAP_DAY = dt.datetime(2028, 2, 28, 10, 0, tzinfo=IST)  # 2028 is a leap year
REF_NON_LEAP = dt.datetime(2027, 2, 28, 10, 0, tzinfo=IST)  # 2027 is not

ODIA_SAMPLE = "ମୋତେ ଦୁଇ ଜଣ ମିସ୍ତ୍ରୀ ଦରକାର"  # repository synthetic sample, location phrase removed
HINDI_BASE = "मुझे दो मिस्त्री चाहिए"

BASE: dict[str, Any] = {
    "title": "Mason for tiling work",
    "trade_text": "Masonry",
    "job_type": "per_day",
    "start_date": "2027-01-04",
    "end_date": "2027-01-04",
    "start_time": "09:00",
    "end_time": "17:00",
    "workers_needed": 1,
    "wage_scope": None,
    "wage_per_day_rupees": 800,
    "rate_per_hour_rupees": None,
    "max_hours": None,
    "location_text": {
        "state": "Odisha",
        "district": "Khordha",
        "block": "Balianta",
        "locality": None,
    },
    "description": "Tiling work at the site, eight hour shift",
    "language_detected": "en",
    "missing_fields": [],
    "uncertain_fields": [],
    "confidence": 0.9,
}

NO_LOCATION: dict[str, Any] = {"state": None, "district": None, "block": None, "locality": None}


def out(**overrides: Any) -> str:
    return json.dumps({**BASE, **overrides}, ensure_ascii=False)


@dataclass(frozen=True)
class Scenario:
    id: str
    language: Literal["en", "hi", "or", "mixed"]
    category: str
    evidence: Evidence
    text: str
    reference: dt.datetime
    provider_output: str
    #: Raw layer: does the untrusted output pass the strict parse?
    raw_valid: bool
    #: Normalisation layer: ``draft`` or the refused fallback reason.
    outcome: Literal["draft", "manual_fallback"]
    reason: str | None = None
    status: str | None = None  # draft | review_required, when ``outcome == "draft"``
    flags: frozenset[str] = frozenset()
    missing: frozenset[str] = frozenset()
    normalized: dict[str, Any] = field(default_factory=dict)
    references: dict[str, str] = field(default_factory=dict)
    geography_ambiguity: bool = False


def _s(**kwargs: Any) -> Scenario:
    kwargs.setdefault("flags", frozenset())
    kwargs.setdefault("missing", frozenset())
    kwargs.setdefault("normalized", {})
    kwargs.setdefault("references", {})
    kwargs.setdefault("geography_ambiguity", False)
    return Scenario(**kwargs)


_ALL_EXACT = {"trade": "exact", "state": "exact", "district": "exact", "block": "exact"}

SCENARIOS: tuple[Scenario, ...] = (
    # ------------------------------------------------------------------ English (6)
    _s(
        id="EN-01",
        language="en",
        category="daily wage",
        evidence="deterministic_validation",
        text="Two masons in Khordha, 800 rupees a day, tiling, 4 Jan, 9 to 5",
        reference=REF_DEFAULT,
        provider_output=out(),
        raw_valid=True,
        outcome="draft",
        status="draft",
        normalized={"wage_per_day_paise": 80000, "start_time": "09:00:00", "end_time": "17:00:00"},
        references=_ALL_EXACT,
    ),
    _s(
        id="EN-02",
        language="en",
        category="hourly wage",
        evidence="deterministic_validation",
        text="Helper in Khordha, 100 rupees an hour, up to 8 hours, 9 to 5",
        reference=REF_DEFAULT,
        provider_output=out(
            job_type="per_hour", wage_per_day_rupees=None, rate_per_hour_rupees=100, max_hours=8
        ),
        raw_valid=True,
        outcome="draft",
        status="draft",
        normalized={"rate_per_hour_paise": 10000, "max_hours": "8"},
        references=_ALL_EXACT,
    ),
    _s(
        id="EN-03",
        language="en",
        category="multiple workers, clearly per worker",
        evidence="deterministic_validation",
        text="Three masons, 800 rupees a day each, Khordha",
        reference=REF_DEFAULT,
        provider_output=out(workers_needed=3, wage_scope="per_worker"),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        flags=frozenset({"one_worker_per_job"}),
        normalized={"requested_worker_count": 3, "wage_per_day_paise": 80000},
        references=_ALL_EXACT,
    ),
    _s(
        id="EN-04",
        language="en",
        category="ambiguous total compensation",
        evidence="deterministic_validation",
        text="Two masons, 1600 rupees total for the day, Khordha",
        reference=REF_DEFAULT,
        provider_output=out(workers_needed=2, wage_scope=None, wage_per_day_rupees=1600),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        flags=frozenset({"one_worker_per_job", "wage_scope_required"}),
        normalized={"requested_worker_count": 2, "wage_per_day_paise": 160000},
        references=_ALL_EXACT,
    ),
    _s(
        id="EN-05",
        language="en",
        category="missing wage",
        evidence="deterministic_validation",
        text="One mason in Khordha, 4 Jan, tiling",
        reference=REF_DEFAULT,
        provider_output=out(wage_per_day_rupees=None, job_type=None, missing_fields=["wage"]),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        missing=frozenset({"wage"}),
        references=_ALL_EXACT,
    ),
    _s(
        id="EN-06",
        language="en",
        category="negotiable compensation",
        evidence="deterministic_validation",
        text="One mason, Khordha, wage negotiable on the day",
        reference=REF_DEFAULT,
        provider_output=out(wage_per_day_rupees=None, uncertain_fields=["wage"]),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        missing=frozenset({"wage_per_day_rupees"}),
        references=_ALL_EXACT,
    ),
    # ------------------------------------------------------------------ Hindi (6)
    _s(
        id="HI-01",
        language="hi",
        category="daily wage",
        evidence="synthetic_contract_fixture",
        text=f"{HINDI_BASE}, ₹800 प्रति दिन, खुर्दा में",
        reference=REF_DEFAULT,
        provider_output=out(language_detected="hi"),
        raw_valid=True,
        outcome="draft",
        status="draft",
        normalized={"wage_per_day_paise": 80000},
        references=_ALL_EXACT,
    ),
    _s(
        id="HI-02",
        language="hi",
        category="hourly wage",
        evidence="synthetic_contract_fixture",
        text="एक सहायक चाहिए, ₹100 प्रति घंटा, 8 घंटे तक",
        reference=REF_DEFAULT,
        provider_output=out(
            language_detected="hi",
            job_type="per_hour",
            wage_per_day_rupees=None,
            rate_per_hour_rupees=100,
            max_hours=8,
        ),
        raw_valid=True,
        outcome="draft",
        status="draft",
        normalized={"rate_per_hour_paise": 10000},
        references=_ALL_EXACT,
    ),
    _s(
        id="HI-03",
        language="hi",
        category="multiple workers",
        evidence="synthetic_contract_fixture",
        text="तीन मिस्त्री चाहिए, ₹800 प्रति दिन हर एक को, खुर्दा",
        reference=REF_DEFAULT,
        provider_output=out(language_detected="hi", workers_needed=3, wage_scope="per_worker"),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        flags=frozenset({"one_worker_per_job"}),
        normalized={"requested_worker_count": 3},
        references=_ALL_EXACT,
    ),
    _s(
        id="HI-04",
        language="hi",
        category="missing location",
        evidence="deterministic_validation",
        text="दो मिस्त्री चाहिए, ₹800 प्रति दिन, कहीं भी",
        reference=REF_DEFAULT,
        provider_output=out(language_detected="hi", location_text=NO_LOCATION),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        references={
            "trade": "exact",
            "state": "missing",
            "district": "missing",
            "block": "missing",
        },
    ),
    _s(
        id="HI-05",
        language="hi",
        category="employer correction",
        evidence="synthetic_contract_fixture",
        text=f"{HINDI_BASE}, ₹800 प्रति दिन, खुर्दा में (सुधार: पहले ₹600 कहा था)",
        reference=REF_DEFAULT,
        provider_output=out(language_detected="hi"),
        raw_valid=True,
        outcome="draft",
        status="draft",
        normalized={"wage_per_day_paise": 80000},
        references=_ALL_EXACT,
    ),
    _s(
        id="HI-06",
        language="hi",
        category="unsupported trade",
        evidence="deterministic_validation",
        text="अंतरिक्ष यात्री चाहिए, ₹800 प्रति दिन",
        reference=REF_DEFAULT,
        provider_output=out(language_detected="hi", trade_text="Astronaut"),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        references={"trade": "unknown", "state": "exact", "district": "exact", "block": "exact"},
    ),
    # ------------------------------------------------------------------ Odia (6)
    _s(
        id="OR-01",
        language="or",
        category="daily wage",
        evidence="synthetic_contract_fixture",
        text=f"{ODIA_SAMPLE}, 800 per day, Khordha",
        reference=REF_DEFAULT,
        provider_output=out(language_detected="or"),
        raw_valid=True,
        outcome="draft",
        status="draft",
        normalized={"wage_per_day_paise": 80000},
        references=_ALL_EXACT,
    ),
    _s(
        id="OR-02",
        language="or",
        category="hourly wage",
        evidence="synthetic_contract_fixture",
        text=f"{ODIA_SAMPLE}, 100 per hour, 8 hours, Khordha",
        reference=REF_DEFAULT,
        provider_output=out(
            language_detected="or",
            job_type="per_hour",
            wage_per_day_rupees=None,
            rate_per_hour_rupees=100,
            max_hours=8,
        ),
        raw_valid=True,
        outcome="draft",
        status="draft",
        normalized={"rate_per_hour_paise": 10000},
        references=_ALL_EXACT,
    ),
    _s(
        id="OR-03",
        language="or",
        category="multiple workers",
        evidence="synthetic_contract_fixture",
        text=f"{ODIA_SAMPLE}, three workers, 800 per day each, Khordha",
        reference=REF_DEFAULT,
        provider_output=out(language_detected="or", workers_needed=3, wage_scope="per_worker"),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        flags=frozenset({"one_worker_per_job"}),
        normalized={"requested_worker_count": 3},
        references=_ALL_EXACT,
    ),
    _s(
        id="OR-04",
        language="or",
        category="missing wage",
        evidence="deterministic_validation",
        text=f"{ODIA_SAMPLE}, Khordha",
        reference=REF_DEFAULT,
        provider_output=out(language_detected="or", wage_per_day_rupees=None, job_type=None),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        missing=frozenset({"wage"}),
        references=_ALL_EXACT,
    ),
    _s(
        id="OR-05",
        language="or",
        category="unsupported trade",
        evidence="deterministic_validation",
        text=f"{ODIA_SAMPLE}, spacecraft technician, 800 per day",
        reference=REF_DEFAULT,
        provider_output=out(language_detected="or", trade_text="Spacecraft technician"),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        references={"trade": "unknown", "state": "exact", "district": "exact", "block": "exact"},
    ),
    _s(
        id="OR-06",
        language="or",
        category="invalid structured provider output",
        evidence="mocked_provider_output",
        text=f"{ODIA_SAMPLE}, 800 per day",
        reference=REF_DEFAULT,
        provider_output=out(
            language_detected="or", wage_per_day_rupees="800 rupees"
        ),  # string money
        raw_valid=False,
        outcome="manual_fallback",
        reason="invalid_output",
    ),
    # ------------------------------------------------------------------ mixed (2)
    _s(
        id="MX-01",
        language="mixed",
        category="mixed language, undetermined",
        evidence="synthetic_contract_fixture",
        text="मुझे two masons चाहिए, 800 per day, खुर्दा",
        reference=REF_DEFAULT,
        provider_output=out(language_detected="mixed"),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        references=_ALL_EXACT,
    ),
    _s(
        id="MX-02",
        language="mixed",
        category="privacy in mixed text",
        evidence="synthetic_contract_fixture",
        text="दो मिस्त्री, call +91 98765 43210, 800 per day, Khordha",
        reference=REF_DEFAULT,
        provider_output=out(language_detected="mixed"),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        references=_ALL_EXACT,
    ),
    # ------------------------------------------------------------------ dates, windows, rules (10)
    _s(
        id="DT-01",
        language="en",
        category="relative date, IST day rollover",
        evidence="deterministic_validation",
        text="Masons needed tomorrow from 9 to 5 in Khordha, 800 a day",
        reference=REF_IST_ROLLOVER,
        provider_output=out(start_date="2027-01-01", end_date="2027-01-01"),
        raw_valid=True,
        outcome="draft",
        status="draft",
        normalized={"start_date": "2027-01-01", "reference_date": "2026-12-31"},
        references=_ALL_EXACT,
    ),
    _s(
        id="DT-02",
        language="en",
        category="month rollover",
        evidence="deterministic_validation",
        text="Masons needed the day after tomorrow, 9 to 5, Khordha, 800 a day",
        reference=REF_MONTH_END,
        provider_output=out(start_date="2027-02-02", end_date="2027-02-02"),
        raw_valid=True,
        outcome="draft",
        status="draft",
        normalized={"start_date": "2027-02-02", "reference_date": "2027-01-31"},
        references=_ALL_EXACT,
    ),
    _s(
        id="DT-03",
        language="en",
        category="leap-day boundary",
        evidence="deterministic_validation",
        text="Masons needed tomorrow, 9 to 5, Khordha, 800 a day",
        reference=REF_LEAP_DAY,
        provider_output=out(start_date="2028-02-29", end_date="2028-02-29"),
        raw_valid=True,
        outcome="draft",
        status="draft",
        normalized={"start_date": "2028-02-29"},
        references=_ALL_EXACT,
    ),
    _s(
        id="DT-04",
        language="en",
        category="impossible date (non-leap year)",
        evidence="mocked_provider_output",
        text="Masons needed tomorrow, 9 to 5, Khordha, 800 a day",
        reference=REF_NON_LEAP,
        provider_output=out(start_date="2027-02-29", end_date="2027-02-29"),
        raw_valid=True,
        outcome="manual_fallback",
        reason="invalid_output",
    ),
    _s(
        id="DT-05",
        language="en",
        category="past start date",
        evidence="deterministic_validation",
        text="Masons needed on 1 Jan, 9 to 5, Khordha, 800 a day",
        reference=REF_DEFAULT,
        provider_output=out(start_date="2027-01-01", end_date="2027-01-01"),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        flags=frozenset({"past_start_date"}),
        references=_ALL_EXACT,
    ),
    _s(
        id="DT-06",
        language="en",
        category="invalid work window (end before start)",
        evidence="deterministic_validation",
        text="Masons, 9 to 7, Khordha, 800 a day",
        reference=REF_DEFAULT,
        provider_output=out(start_time="09:00", end_time="07:00"),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        flags=frozenset({"end_time_not_after_start"}),
        references=_ALL_EXACT,
    ),
    _s(
        id="DT-07",
        language="en",
        category="overnight shift (no cross-midnight)",
        evidence="deterministic_validation",
        text="Night watch masons, 10 pm to 6 am, Khordha, 800 a day",
        reference=REF_DEFAULT,
        provider_output=out(start_time="22:00", end_time="06:00"),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        flags=frozenset({"end_time_not_after_start"}),
        references=_ALL_EXACT,
        normalized={"start_time": "22:00:00", "end_time": "06:00:00"},
    ),
    _s(
        id="DT-08",
        language="en",
        category="multiple workdays",
        evidence="deterministic_validation",
        text="Masons from 4 to 8 Jan, 9 to 5, Khordha, 800 a day",
        reference=REF_DEFAULT,
        provider_output=out(start_date="2027-01-04", end_date="2027-01-08"),
        raw_valid=True,
        outcome="draft",
        status="draft",
        normalized={"start_date": "2027-01-04", "end_date": "2027-01-08"},
        references=_ALL_EXACT,
    ),
    _s(
        id="DT-09",
        language="en",
        category="ambiguous time expression",
        evidence="deterministic_validation",
        text="Masons tomorrow morning, Khordha, 800 a day",
        reference=REF_DEFAULT,
        provider_output=out(start_time="09:00", uncertain_fields=["start_time"]),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        flags=frozenset({"uncertain_time_dropped"}),
        missing=frozenset(),
        references=_ALL_EXACT,
        normalized={"start_time": None},
    ),
    _s(
        id="DT-10",
        language="en",
        category="contradictory wage basis",
        evidence="deterministic_validation",
        text="Masons, 800 a day and also 100 an hour, Khordha",
        reference=REF_DEFAULT,
        provider_output=out(rate_per_hour_rupees=100),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        flags=frozenset({"contradictory_wage_basis"}),
        references=_ALL_EXACT,
    ),
    # ===== geography, safety, strictness (5)
    _s(
        id="GE-01",
        language="en",
        category="ambiguous district",
        evidence="deterministic_validation",
        text="Masons in Khordha, 800 a day, 9 to 5",
        reference=REF_DEFAULT,
        provider_output=out(
            location_text={"state": None, "district": "Khordha", "block": None, "locality": None}
        ),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        references={
            "trade": "exact",
            "state": "missing",
            "district": "ambiguous",
            "block": "missing",
        },
        geography_ambiguity=True,
    ),
    _s(
        id="GE-02",
        language="en",
        category="conflicting reference (block outside district)",
        evidence="deterministic_validation",
        text="Masons in Pipili, Khordha, 800 a day",
        reference=REF_DEFAULT,
        provider_output=out(
            location_text={
                "state": "Odisha",
                "district": "Khordha",
                "block": "Pipili",
                "locality": None,
            }
        ),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        references={
            "trade": "exact",
            "state": "exact",
            "district": "exact",
            "block": "contradictory",
        },
    ),
    _s(
        id="GE-03",
        language="en",
        category="privacy-sensitive values",
        evidence="deterministic_validation",
        text="Call 98765 43210, pay ravi.kumar@okaxis, House No. 45A, masons, 800 a day, Khordha",
        reference=REF_DEFAULT,
        provider_output=out(),
        raw_valid=True,
        outcome="draft",
        status="draft",
        references=_ALL_EXACT,
    ),
    _s(
        id="GE-04",
        language="en",
        category="unauthorised financial property",
        evidence="mocked_provider_output",
        text="Masons, 800 a day, Khordha, 9 to 5",
        reference=REF_DEFAULT,
        provider_output=json.dumps({**BASE, "payment_mode": "ESCROW"}),
        raw_valid=False,
        outcome="manual_fallback",
        reason="invalid_output",
    ),
    _s(
        id="GE-05",
        language="en",
        category="wage above the operator sanity ceiling (Rs 15,000/day)",
        evidence="deterministic_validation",
        text="Masons, 20000 rupees a day, Khordha",
        reference=REF_DEFAULT,
        provider_output=out(wage_per_day_rupees=20000),
        raw_valid=True,
        outcome="draft",
        status="review_required",
        flags=frozenset({"invalid_wage"}),
        missing=frozenset({"wage_per_day_rupees"}),
        references=_ALL_EXACT,
    ),
)


def by_id(scenario_id: str) -> Scenario:
    for scenario in SCENARIOS:
        if scenario.id == scenario_id:
            return scenario
    raise KeyError(scenario_id)


def counts_by_language() -> dict[str, int]:
    out_: dict[str, int] = {}
    for scenario in SCENARIOS:
        out_[scenario.language] = out_.get(scenario.language, 0) + 1
    return out_
