"""Settings registry: Appendix A coverage, typed validation and seed content (Prompt 03, D4/D5)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from app.core.config import PaymentMode
from app.modules.reference import settings_registry as reg
from app.modules.reference.seed import DATA_DIR, load_employer_categories, load_trades

ROOT = Path(__file__).resolve().parents[2]
APPENDICES = ROOT / "docs" / "guide" / "APPENDICES.md"

#: Values Appendix A gives that the owner decisions or Part M deliberately change.
DELIBERATE_DEVIATIONS: dict[str, Any] = {
    # D4: worker browse is off until the feed is launched, not on by default.
    "WORKER_BROWSE_ENABLED": False,
}


def _appendix_a_rows() -> list[tuple[str, str]]:
    text = APPENDICES.read_text(encoding="utf-8")
    section = text.split("# APPENDIX A", 1)[1].split("# APPENDIX B", 1)[0]
    rows = re.findall(r"^\| `([A-Z][A-Z0-9_]*)` \| ([^|]+?) \|", section, re.M)
    assert rows, "could not parse Appendix A"
    return rows


def test_every_appendix_a_key_is_accounted_for() -> None:
    """Nothing in Appendix A may be silently dropped: seeded, env-only or superseded."""
    registry_keys = {definition.key for definition in reg.REGISTRY}
    for key, _value in _appendix_a_rows():
        assert (
            key in registry_keys
            or key in reg.ENV_ONLY_KEYS
            or key in reg.SUPERSEDED_APPENDIX_A_KEYS
        ), f"Appendix A key {key} is neither seeded, env-only nor superseded"


def test_env_only_keys_are_never_registry_settings() -> None:
    registry_keys = {definition.key for definition in reg.REGISTRY}
    assert reg.ENV_ONLY_KEYS.isdisjoint(registry_keys)
    assert {"ACCESS_TTL_SECONDS", "REFRESH_TTL_DAYS", "PAYMENT_MODE", "FUNDING_MODE"} <= (
        reg.ENV_ONLY_KEYS
    )
    assert {"GATEWAY_FEE_PAYER", "AI_ENABLED"} <= reg.ENV_ONLY_KEYS


def test_integer_defaults_match_appendix_a_unless_a_decision_overrides_them() -> None:
    for key, raw in _appendix_a_rows():
        definition = reg.BY_KEY.get(key)
        if definition is None or not definition.seeded or key in DELIBERATE_DEVIATIONS:
            continue
        if re.fullmatch(r"\d+", raw.strip()):
            assert definition.default == int(raw.strip()), key


def test_deliberate_deviations_are_applied() -> None:
    for key, expected in DELIBERATE_DEVIATIONS.items():
        assert reg.BY_KEY[key].default == expected


def test_worker_browse_defaults_off_per_d4() -> None:
    assert reg.BY_KEY["WORKER_BROWSE_ENABLED"].default is False


def test_hold_buffer_is_seeded_but_flagged_unverified() -> None:
    definition = reg.BY_KEY["HOLD_BUFFER_DAYS"]
    assert definition.default == 5
    assert definition.verified is False
    assert definition.gating is True


def test_provider_max_hold_days_is_nullable_and_seeded_null() -> None:
    definition = reg.BY_KEY["PROVIDER_MAX_HOLD_DAYS"]
    assert definition.nullable is True
    assert definition.default is None


def test_reminder_times_follow_part_m() -> None:
    assert reg.BY_KEY["NEXT_DAY_FUNDING_REMINDER_18"].default == "18:00"
    assert reg.BY_KEY["NEXT_DAY_FUNDING_REMINDER_1930"].default == "19:30"
    assert reg.BY_KEY["FUND_NEXT_DAY_BY"].default == "20:00"
    assert reg.BY_KEY["FUNDING_CUTOFF_BEFORE_START_SECONDS"].default == 3600


def test_honour_values_come_from_part_m_not_e8() -> None:
    expected = {
        "HONOUR_SCORE_START": 50,
        "HONOUR_FAST_ACCEPT_DELTA": 2,
        "HONOUR_FAST_ACCEPT_DAILY_LIMIT": 1,
        "HONOUR_COMPLETED_WORK_DELTA": 5,
        "HONOUR_EMPLOYER_ON_TIME_DELTA": 3,
        "HONOUR_NO_SHOW_DELTA": -8,
        "HONOUR_NO_RESPONSE_DELTA": 0,
        "HONOUR_REJECTED_REQUEST_DELTA": 0,
        "HONOUR_APPEAL_SLA_SECONDS": 259200,
    }
    for key, value in expected.items():
        assert reg.BY_KEY[key].default == value, key


def test_no_honour_setting_penalises_unanswered_or_rejected_requests() -> None:
    assert reg.BY_KEY["HONOUR_NO_RESPONSE_DELTA"].default == 0
    assert reg.BY_KEY["HONOUR_REJECTED_REQUEST_DELTA"].default == 0


def test_payout_rule_is_mode_specific_and_not_stored() -> None:
    rule = reg.BY_KEY["REQUIRE_PAYOUT_BEFORE_ACCEPT"]
    assert rule.seeded is False
    assert reg.payout_required_before_accept("RECORD_ONLY") is False
    assert reg.payout_required_before_accept("ESCROW") is True
    assert reg.payout_required_before_accept("MOCK") is True  # fails closed
    with pytest.raises(reg.SettingValidationError):
        reg.payout_required_before_accept("CASH")


def test_public_allowlist_is_exactly_the_prompt_03_timers_and_limits() -> None:
    assert (
        frozenset(
            {
                "REQUEST_TTL_SECONDS",
                "FUNDING_WINDOW_SECONDS",
                "FUND_NEXT_DAY_BY",
                "NEXT_DAY_FUNDING_REMINDER_18",
                "NEXT_DAY_FUNDING_REMINDER_1930",
                "APPROVAL_WINDOW_SECONDS",
                "WAGE_PROPOSAL_TTL_SECONDS",
                "DISPUTE_RESPONSE_SECONDS",
                "NO_SHOW_EMPLOYER_DECISION_SECONDS",
                "OTP_RESEND_COOLDOWN_SECONDS",
                "MAX_TRADES_PER_WORKER",
                "MIN_AGE_YEARS",
            }
        )
        == reg.PUBLIC_KEYS
    )


def test_secrets_and_payment_internals_are_never_public() -> None:
    forbidden = re.compile(r"SECRET|KEY|TOKEN|PAYMENT|WEBHOOK|PROVIDER|OTP_HMAC|AI_")
    for key in reg.PUBLIC_KEYS:
        assert not forbidden.search(key), key


def test_every_registry_key_has_owner_description_and_unit() -> None:
    for definition in reg.REGISTRY:
        assert re.fullmatch(r"\d{2}", definition.owner_prompt), definition.key
        assert definition.description.strip(), definition.key
        assert definition.unit.strip(), definition.key


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("REQUEST_TTL_SECONDS", True),  # bool is not an int
        ("REQUEST_TTL_SECONDS", "600"),  # no coercion from string
        ("REQUEST_TTL_SECONDS", 600.0),  # no coercion from float
        ("REQUEST_TTL_SECONDS", 1),  # below minimum
        ("OTP_MAX_ATTEMPTS", 0),
        ("CANCEL_LATE_COMP_PCT", 101),
        ("FUND_NEXT_DAY_BY", "8pm"),
        ("FUND_NEXT_DAY_BY", "24:00"),
        ("QUIET_HOURS", "21-07"),
        ("PLATFORM_FEE_PAYER", "platform"),  # not in choices
        ("WORKER_BROWSE_ENABLED", 0),  # no int-to-bool coercion
        ("PAYMENT_ESCROW_USER_WHITELIST", "user-1"),
        ("PAYMENT_ESCROW_USER_WHITELIST", [""]),
        ("REQUEST_TTL_SECONDS", None),  # not nullable
        ("REQUIRE_PAYOUT_BEFORE_ACCEPT", True),  # derived: never storable
    ],
)
def test_invalid_values_are_rejected_without_coercion(key: str, value: object) -> None:
    with pytest.raises(reg.SettingValidationError):
        reg.validate_value(reg.BY_KEY[key], value)


def test_nullable_accepts_explicit_null_but_only_where_declared() -> None:
    assert reg.validate_value(reg.BY_KEY["PROVIDER_MAX_HOLD_DAYS"], None) is None
    assert reg.validate_value(reg.BY_KEY["PROVIDER_MAX_HOLD_DAYS"], 14) == 14
    with pytest.raises(reg.SettingValidationError):
        reg.validate_value(reg.BY_KEY["HOLD_BUFFER_DAYS"], None)


def test_valid_values_are_returned_unchanged() -> None:
    assert reg.validate_value(reg.BY_KEY["QUIET_HOURS"], "21:00-07:00") == "21:00-07:00"
    assert reg.validate_value(reg.BY_KEY["PAYMENT_ESCROW_USER_WHITELIST"], []) == []
    assert reg.validate_value(reg.BY_KEY["PLATFORM_FEE_PAYER"], "split") == "split"


def test_seeded_defaults_all_validate() -> None:
    for definition in reg.SEEDED:
        reg.validate_value(definition, definition.default)


def test_payment_mode_enums_are_unchanged_and_not_refactored() -> None:
    """Two PaymentMode enums exist (config.py, models/enums.py). D-03 documents them."""
    from app.db.models.enums import PaymentMode as ModelPaymentMode

    assert {m.value for m in PaymentMode} == {"ESCROW", "RECORD_ONLY", "MOCK"}
    assert {m.value for m in ModelPaymentMode} == {"ESCROW", "RECORD_ONLY"}


def test_superseded_keys_are_not_seeded() -> None:
    registry_keys = {definition.key for definition in reg.REGISTRY}
    assert registry_keys.isdisjoint({"FUNDING_REMINDER_SECONDS", "FUNDING_START_BUFFER_SECONDS"})


# ----------------------------------------------------------------- seed content
def test_trades_are_the_fifteen_appendix_b_slugs() -> None:
    trades = load_trades()
    assert [t.slug for t in trades] == [
        "mason",
        "carpenter",
        "electrician",
        "plumber",
        "painter",
        "welder",
        "helper",
        "driver",
        "farm_worker",
        "tile_fitter",
        "bar_bender",
        "machine_operator",
        "security_guard",
        "cleaner",
        "loader",
    ]


def test_employer_categories_are_the_ten_appendix_b_entries() -> None:
    categories = load_employer_categories()
    assert len(categories) == 10
    assert len({c.slug for c in categories}) == 10
    assert {c.name_en for c in categories} == {
        "Household",
        "Farmer",
        "Contractor",
        "Construction company",
        "Factory or manufacturing",
        "Shop or small business",
        "NGO",
        "Government project",
        "Transport or logistics",
        "Event or catering",
    }


def test_every_seeded_hindi_name_is_the_appendix_b_text_verbatim() -> None:
    appendix = APPENDICES.read_text(encoding="utf-8")
    for trade in load_trades():
        if trade.name_hi is not None:
            assert trade.name_hi in appendix, trade.slug


def test_no_odia_name_is_invented() -> None:
    assert all(t.name_or is None for t in load_trades())
    assert all(c.name_or is None for c in load_employer_categories())


def test_seed_files_are_valid_json_with_no_duplicate_slugs() -> None:
    for name in ("trades.json", "employer_categories.json"):
        document = json.loads((DATA_DIR / name).read_text(encoding="utf-8"))
        slugs = [record["slug"] for record in document["records"]]
        assert len(slugs) == len(set(slugs)), name
