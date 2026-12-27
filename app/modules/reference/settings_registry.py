"""The one typed registry of database-backed business settings (Prompt 03, D4).

Every key the database may hold is declared here once, with its type, bounds,
default, unit, description, public flag and owning prompt. Nothing else defines
a business setting.

Precedence and boundaries (owner decisions D4 and D7):

* **Deployment settings and secrets stay in env ``Settings``.** ``ENV_ONLY_KEYS``
  lists the business-looking keys that are env-only (access and refresh TTLs,
  payment mode, funding mode, gateway fee payer, AI kill switch). The seed
  refuses to write them, and the service refuses to read them, so no database
  value can duplicate an independently configurable env value.
* **Operator values are never overwritten.** ``seed_reference`` inserts missing
  keys only. Once a row exists, the operator owns it.
* **Nullable is distinct from missing.** ``value = JSON null`` is an explicit
  value when the definition is ``nullable``. A missing row is a configuration
  error for every key.
* **No silent coercion.** A stored or supplied value must match its declared
  type exactly (``1`` is not ``true``, ``"5"`` is not ``5``).
* **Freshness.** ``gating`` settings guard security or money. The service reads
  them straight from the database on every call. Other settings use the 60 s
  in-process cache (see ``settings_service``).
* ``REQUIRE_PAYOUT_BEFORE_ACCEPT`` is a *mode-specific rule*, not a global
  boolean. ``payout_required_before_accept`` derives it from the payment mode
  and nothing is stored for it.

Values come from Appendix A, Appendix E, Part M and the owner decisions. Where
Part M supersedes an Appendix A value, the Part M value is seeded and the
superseded key is listed in ``SUPERSEDED_APPENDIX_A_KEYS`` with its reason.
"""

from __future__ import annotations

import enum
import re
from dataclasses import dataclass
from typing import Any, Final

#: Keys that must never live in the ``settings`` table (env-only by decision D4).
ENV_ONLY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "ACCESS_TTL_SECONDS",
        "REFRESH_TTL_DAYS",
        "PAYMENT_MODE",
        "FUNDING_MODE",
        "GATEWAY_FEE_PAYER",
        "AI_ENABLED",
    }
)

#: Appendix A keys deliberately not seeded, with the authority that replaces them.
SUPERSEDED_APPENDIX_A_KEYS: Final[dict[str, str]] = {
    "FUNDING_REMINDER_SECONDS": (
        "Part M (rolling funding) replaces it with fixed reminder clock times "
        "NEXT_DAY_FUNDING_REMINDER_18 and NEXT_DAY_FUNDING_REMINDER_1930."
    ),
    "FUNDING_START_BUFFER_SECONDS": (
        "Part M sets the hard funding cutoff at start-1h, seeded as "
        "FUNDING_CUTOFF_BEFORE_START_SECONDS. The 900 s appendix value conflicts and is not seeded."
    ),
    "PROVIDER_MAX_HOLD_DAYS": (
        "Seeded as NULL: the provider sets it. ESCROW enablement must reject NULL (Prompt 13/14)."
    ),
}

_HHMM: Final[re.Pattern[str]] = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
_WINDOW: Final[re.Pattern[str]] = re.compile(
    r"^([01][0-9]|2[0-3]):[0-5][0-9]-([01][0-9]|2[0-3]):[0-5][0-9]$"
)
_MAX_LIST_ITEMS: Final[int] = 1000


class SettingKind(enum.StrEnum):
    INT = "int"
    BOOL = "bool"
    HHMM = "hh:mm"
    WINDOW = "hh:mm-hh:mm"
    ENUM = "enum"
    STR_LIST = "str_list"
    DERIVED = "derived"


class SettingValidationError(ValueError):
    """A value does not match its registry definition. Never coerced; always raised."""


@dataclass(frozen=True, slots=True)
class SettingDef:
    key: str
    kind: SettingKind
    default: Any
    unit: str
    description: str
    owner_prompt: str
    public: bool = False
    nullable: bool = False
    minimum: int | None = None
    maximum: int | None = None
    choices: tuple[str, ...] | None = None
    verified: bool = True
    gating: bool = False

    @property
    def seeded(self) -> bool:
        """Derived rules are computed, never stored."""
        return self.kind is not SettingKind.DERIVED


def _int(
    key: str,
    default: int | None,
    *,
    unit: str,
    description: str,
    owner: str,
    minimum: int,
    maximum: int,
    public: bool = False,
    nullable: bool = False,
    verified: bool = True,
    gating: bool = False,
) -> SettingDef:
    return SettingDef(
        key=key,
        kind=SettingKind.INT,
        default=default,
        unit=unit,
        description=description,
        owner_prompt=owner,
        public=public,
        nullable=nullable,
        minimum=minimum,
        maximum=maximum,
        verified=verified,
        gating=gating,
    )


def _bool(
    key: str, default: bool, *, description: str, owner: str, public: bool = False
) -> SettingDef:
    return SettingDef(
        key=key,
        kind=SettingKind.BOOL,
        default=default,
        unit="flag",
        description=description,
        owner_prompt=owner,
        public=public,
    )


def _hhmm(
    key: str, default: str, *, description: str, owner: str, public: bool = True
) -> SettingDef:
    return SettingDef(
        key=key,
        kind=SettingKind.HHMM,
        default=default,
        unit="clock time (Asia/Kolkata)",
        description=description,
        owner_prompt=owner,
        public=public,
    )


#: Seconds bounded to one year, unless a tighter bound is stated.
_SECONDS_MAX: Final[int] = 365 * 24 * 3600

REGISTRY: Final[tuple[SettingDef, ...]] = (
    # --- Request, funding and cancellation timers -------------------------------
    _int(
        "REQUEST_TTL_SECONDS",
        600,
        unit="seconds",
        description="Worker response window for a job request.",
        owner="12",
        minimum=60,
        maximum=7 * 24 * 3600,
        public=True,
    ),
    _int(
        "FUNDING_WINDOW_SECONDS",
        7200,
        unit="seconds",
        description="Employer funding window after an accepted request.",
        owner="14",
        minimum=60,
        maximum=_SECONDS_MAX,
        public=True,
    ),
    _hhmm(
        "NEXT_DAY_FUNDING_REMINDER_18",
        "18:00",
        description=(
            "First previous-evening funding reminder (Part M, IST). Sent only if still unfunded."
        ),
        owner="14",
    ),
    _hhmm(
        "NEXT_DAY_FUNDING_REMINDER_1930",
        "19:30",
        description=(
            "Second previous-evening funding reminder (Part M, IST). Sent only if still unfunded."
        ),
        owner="14",
    ),
    _hhmm(
        "FUND_NEXT_DAY_BY",
        "20:00",
        description="Funding target for next-day work, previous evening (Part M, IST).",
        owner="14",
    ),
    _int(
        "FUNDING_CUTOFF_BEFORE_START_SECONDS",
        3600,
        unit="seconds",
        description=(
            "Hard funding cutoff before work start (Part M: start-1h). Gates money movement."
        ),
        owner="14",
        minimum=0,
        maximum=24 * 3600,
        gating=True,
    ),
    _int(
        "TRANCHE_ORDER_TTL_SECONDS",
        1800,
        unit="seconds",
        description="Lifetime of an unpaid payment order before it expires.",
        owner="14",
        minimum=60,
        maximum=24 * 3600,
        gating=True,
    ),
    _int(
        "MIN_DISPUTE_WINDOW_SECONDS",
        172800,
        unit="seconds",
        description="Minimum dispute window required before a funding mode may be chosen.",
        owner="14",
        minimum=3600,
        maximum=_SECONDS_MAX,
        gating=True,
    ),
    _int(
        "CANCEL_FREE_WINDOW_HOURS",
        12,
        unit="hours",
        description=(
            "Full refund is available only when more than this many hours remain before start; "
            "at the boundary, late compensation applies."
        ),
        owner="14",
        minimum=0,
        maximum=24 * 30,
        gating=True,
    ),
    _int(
        "CANCEL_LATE_COMP_PCT",
        25,
        unit="percent",
        description=(
            "Compensation, as a percentage of the first day's wage, for a late cancellation."
        ),
        owner="14",
        minimum=0,
        maximum=100,
        gating=True,
    ),
    _int(
        "CANCEL_AFTER_ARRIVAL_PCT",
        50,
        unit="percent",
        description=(
            "Share of that day's wage payable when cancelling after the worker has arrived."
        ),
        owner="14",
        minimum=0,
        maximum=100,
        gating=True,
    ),
    # --- Per-day and hourly work --------------------------------------------------
    _int(
        "ARRIVAL_AUTO_CONFIRM_SECONDS",
        1800,
        unit="seconds",
        description="Time after which an arrival is confirmed automatically.",
        owner="15",
        minimum=60,
        maximum=24 * 3600,
    ),
    _int(
        "NO_SHOW_REMINDER_SECONDS",
        7200,
        unit="seconds",
        description="Time after the start time before the no-show reminder.",
        owner="15",
        minimum=60,
        maximum=24 * 3600,
    ),
    _int(
        "NO_SHOW_DECLARE_SECONDS",
        14400,
        unit="seconds",
        description="Time after the start time before a no-show may be declared.",
        owner="15",
        minimum=60,
        maximum=24 * 3600,
    ),
    _int(
        "NO_SHOW_EMPLOYER_DECISION_SECONDS",
        86400,
        unit="seconds",
        description=(
            "Employer decision window after a no-show; then the job reopens (Part M timer)."
        ),
        owner="15",
        minimum=3600,
        maximum=7 * 24 * 3600,
        public=True,
    ),
    _int(
        "APPROVAL_WINDOW_SECONDS",
        86400,
        unit="seconds",
        description="Employer review window after the actual finish (Part M M5).",
        owner="15",
        minimum=3600,
        maximum=7 * 24 * 3600,
        public=True,
    ),
    _int(
        "WAGE_PROPOSAL_TTL_SECONDS",
        86400,
        unit="seconds",
        description="Expiry of a wage-reduction proposal (Part M M5).",
        owner="15",
        minimum=3600,
        maximum=7 * 24 * 3600,
        public=True,
    ),
    _int(
        "WORK_COMPLETION_ESCALATION_SECONDS",
        86400,
        unit="seconds",
        description="Time after shift end before work-completion overdue escalates (Part M timer).",
        owner="15",
        minimum=3600,
        maximum=7 * 24 * 3600,
    ),
    _int(
        "BONUS_CAP_PCT_OF_WAGE",
        100,
        unit="percent",
        description="Maximum bonus on one day, as a percentage of that day's wage.",
        owner="15",
        minimum=0,
        maximum=1000,
        gating=True,
    ),
    _bool(
        "LOCATION_CHECK_ENABLED",
        False,
        description="Arrival location check. Off until the privacy review approves it.",
        owner="15",
    ),
    _int(
        "LOCATION_CHECK_RADIUS_M",
        500,
        unit="metres",
        description=(
            "Arrival location-check radius (provisional product policy, not a "
            "verified device-accuracy claim). Only the rounded distance and "
            "within-radius result are stored; raw worker coordinates never are."
        ),
        owner="15",
        minimum=1,
        maximum=100000,
    ),
    _int(
        "WAGE_FLOOR_PER_DAY_PAISE",
        None,
        unit="paise",
        description=(
            "Authoritative minimum daily wage floor for accepting wage "
            "reductions. NULL means no authoritative floor is configured and "
            "reductions fail closed; no rate is ever invented here."
        ),
        owner="15",
        minimum=0,
        maximum=10**11,
        nullable=True,
    ),
    _int(
        "WAGE_FLOOR_PER_HOUR_PAISE",
        None,
        unit="paise",
        description=(
            "Authoritative minimum hourly wage floor (O1A) for accepting hourly "
            "wage reductions. Typed and separate from the daily floor: it is "
            "never derived automatically from a daily rate. NULL means no "
            "authoritative floor is configured and hourly reductions fail "
            "closed; no statutory rate is ever invented here."
        ),
        owner="16",
        minimum=0,
        maximum=10**11,
        nullable=True,
    ),
    # --- External payments ------------------------------------------------------
    _int(
        "EXTERNAL_DECLARATION_TTL_SECONDS",
        86400,
        unit="seconds",
        description="Expiry of an external payment declaration. Expiry never deems payment made.",
        owner="13",
        minimum=3600,
        maximum=7 * 24 * 3600,
        gating=True,
    ),
    _int(
        "EXTERNAL_PAYMENT_REMINDER_SECONDS",
        86400,
        unit="seconds",
        description="Time after an external payment falls due before the reminder.",
        owner="15",
        minimum=3600,
        maximum=7 * 24 * 3600,
    ),
    _int(
        "EXTERNAL_PAYMENT_ESCALATION_SECONDS",
        259200,
        unit="seconds",
        description="Time after an external payment falls due before escalation.",
        owner="16",
        minimum=3600,
        maximum=14 * 24 * 3600,
    ),
    # --- Availability and matching -------------------------------------------
    _int(
        "AVAILABILITY_TTL_SECONDS",
        86400,
        unit="seconds",
        description=(
            "Availability expires this long after the last refresh. Frozen at the "
            "approved fixed 24-hour contract (owner decision 8 of the ten approved "
            "V3 policies, Prompt 11 U-2): runtime configuration cannot silently "
            "extend or shorten the approved availability window. The shared "
            "read-time effective-availability rule and the AVAILABILITY_EXPIRE "
            "scheduler due rule both read this key."
        ),
        owner="11",
        minimum=86400,
        maximum=86400,
    ),
    _bool(
        "WORKER_BROWSE_ENABLED",
        False,
        description="Worker job feed. Off by default (owner decision D4; Appendix A says true).",
        owner="11",
    ),
    _int(
        "MATCH_BLAST_SIZE",
        5,
        unit="workers",
        description="Workers contacted for each new job.",
        owner="11",
        minimum=1,
        maximum=100,
    ),
    _int(
        "MATCH_BLASTS_PER_WORKER_PER_DAY",
        5,
        unit="count",
        description="Match blasts one worker may receive per day.",
        owner="11",
        minimum=1,
        maximum=100,
    ),
    _int(
        "INTERESTS_PER_WORKER_PER_DAY",
        20,
        unit="count",
        description="Interest expressions one worker may make per day.",
        owner="11",
        minimum=1,
        maximum=500,
    ),
    # --- Honour score (Part M M6; E8 deltas are superseded) ----------------------
    _int(
        "HONOUR_SCORE_START",
        50,
        unit="points",
        description=(
            "Starting honour score for every user and role. Frozen at the binding "
            "initial score of 50; the 0..100 clamp is a Part M invariant of the "
            "engine, not a setting."
        ),
        owner="08",
        minimum=50,
        maximum=50,
    ),
    _int(
        "HONOUR_FAST_ACCEPT_DELTA",
        2,
        unit="points",
        description="Fast acceptance of a funded or confirmed booking (once per assignment).",
        owner="08",
        minimum=-100,
        maximum=100,
    ),
    _int(
        "HONOUR_FAST_ACCEPT_DAILY_LIMIT",
        1,
        unit="count",
        description=(
            "Fast-acceptance rewards one worker may receive per local day "
            "(Asia/Kolkata). Frozen at the binding maximum of one."
        ),
        owner="08",
        minimum=1,
        maximum=1,
    ),
    _int(
        "HONOUR_COMPLETED_WORK_DELTA",
        5,
        unit="points",
        description="Completed and paid work (once per assignment).",
        owner="08",
        minimum=-100,
        maximum=100,
    ),
    _int(
        "HONOUR_EMPLOYER_ON_TIME_DELTA",
        3,
        unit="points",
        description="Employer confirms all relevant funding, approval and payment on time.",
        owner="08",
        minimum=-100,
        maximum=100,
    ),
    _int(
        "HONOUR_NO_SHOW_DELTA",
        -8,
        unit="points",
        description="Verified no-show, subject to appeal. Never applied to unanswered requests.",
        owner="08",
        minimum=-100,
        maximum=100,
    ),
    _int(
        "HONOUR_NO_RESPONSE_DELTA",
        0,
        unit="points",
        description=(
            "Unanswered or undelivered request. Mandatory zero-weight fairness "
            "policy (Part M M6): no honour penalty, not configurable."
        ),
        owner="08",
        minimum=0,
        maximum=0,
    ),
    _int(
        "HONOUR_REJECTED_REQUEST_DELTA",
        0,
        unit="points",
        description=(
            "Rejected request. Mandatory zero-weight fairness policy (owner "
            "decision D4): no honour penalty, not configurable."
        ),
        owner="08",
        minimum=0,
        maximum=0,
    ),
    _int(
        "HONOUR_WORKER_CANCEL_DELTA",
        -6,
        unit="points",
        description="Worker cancels after booking (per cancellation incident).",
        owner="08",
        minimum=-100,
        maximum=100,
    ),
    _int(
        "HONOUR_FUNDING_MISSED_DELTA",
        -2,
        unit="points",
        description=(
            "Employer misses an applicable funding window, once per distinct "
            "missed obligation (never double-charged per incident)."
        ),
        owner="08",
        minimum=-100,
        maximum=100,
    ),
    _int(
        "HONOUR_EMPLOYER_LATE_CANCEL_DELTA",
        -3,
        unit="points",
        description=(
            "Employer cancels less than 12 hours before start after booking; "
            "exactly 12 hours is not penalised."
        ),
        owner="08",
        minimum=-100,
        maximum=100,
    ),
    _int(
        "HONOUR_EMPLOYER_SILENT_REVIEW_DELTA",
        -1,
        unit="points",
        description="Employer silent past the review window; auto-approve used.",
        owner="08",
        minimum=-100,
        maximum=100,
    ),
    _int(
        "HONOUR_DISPUTE_RAISED_DELTA",
        0,
        unit="points",
        description=(
            "Raising a dispute. Mandatory zero-weight fairness policy (Part M "
            "M6): no penalty for raising, not configurable."
        ),
        owner="08",
        minimum=0,
        maximum=0,
    ),
    _int(
        "HONOUR_DISPUTE_LOST_DELTA",
        -5,
        unit="points",
        description=(
            "Dispute lost under explicit applicable fault attribution only; "
            "never inferred from payout splits."
        ),
        owner="08",
        minimum=-100,
        maximum=100,
    ),
    _int(
        "HONOUR_DISPUTE_WON_DELTA",
        2,
        unit="points",
        description="Dispute won under the approved explicit fault-attribution policy.",
        owner="08",
        minimum=-100,
        maximum=100,
    ),
    _int(
        "HONOUR_DISPUTE_NEUTRAL_DELTA",
        0,
        unit="points",
        description=(
            "Neutral or near 50/50 split outcome. Mandatory zero-weight fairness "
            "policy (Part M M6): not configurable."
        ),
        owner="08",
        minimum=0,
        maximum=0,
    ),
    _int(
        "HONOUR_DISPUTE_FRIVOLOUS_DELTA",
        -3,
        unit="points",
        description=(
            "Dispute marked frivolous after an explicit supported finding; never "
            "automatic because a claimant lost."
        ),
        owner="08",
        minimum=-100,
        maximum=100,
    ),
    _int(
        "HONOUR_ADMIN_ADJUST_MAX",
        10,
        unit="points",
        description=(
            "Maximum absolute requested delta for one exceptional administrator "
            "adjustment (binding cap 10; per-operation, not cumulative)."
        ),
        owner="08",
        minimum=1,
        maximum=10,
    ),
    _int(
        "HONOUR_APPEAL_SLA_SECONDS",
        259200,
        unit="seconds",
        description="Appeal review target: appeal plus 72 h, with a support alert (Part M timer).",
        owner="18",
        minimum=3600,
        maximum=14 * 24 * 3600,
    ),
    # --- Disputes ---------------------------------------------------------------
    _int(
        "DISPUTE_RESPONSE_SECONDS",
        86400,
        unit="seconds",
        description="Time the other side has to reply to a dispute.",
        owner="17",
        minimum=3600,
        maximum=14 * 24 * 3600,
        public=True,
    ),
    _int(
        "DISPUTE_SLA_SECONDS",
        259200,
        unit="seconds",
        description="Administrative target for resolving a dispute (72 h).",
        owner="17",
        minimum=3600,
        maximum=30 * 24 * 3600,
    ),
    _int(
        "DISPUTE_RAISE_WINDOW_SECONDS",
        259200,
        unit="seconds",
        description="Complaints remain available this long after settlement (Part M M5).",
        owner="17",
        minimum=3600,
        maximum=30 * 24 * 3600,
        gating=True,
    ),
    # --- Money and platform fees ---------------------------------------------
    _int(
        "HOLD_BUFFER_DAYS",
        5,
        unit="days",
        description=(
            "Days added to shift end for the provider hold. UNVERIFIED: confirm with "
            "the provider and CA."
        ),
        owner="13",
        minimum=0,
        maximum=365,
        verified=False,
        gating=True,
    ),
    _int(
        "PROVIDER_MAX_HOLD_DAYS",
        None,
        unit="days",
        description=(
            "Provider hard cap on holds. NULL until the provider is chosen; ESCROW "
            "requires a value."
        ),
        owner="13",
        minimum=1,
        maximum=3650,
        nullable=True,
        gating=True,
    ),
    _int(
        "FULL_UPFRONT_MAX_DAYS",
        3,
        unit="days",
        description="Multi-day jobs up to this length are funded up front.",
        owner="13",
        minimum=1,
        maximum=30,
    ),
    _int(
        "PLATFORM_FEE_BPS",
        0,
        unit="basis points",
        description="Platform fee in basis points (100 = 1%). Zero for the pilot (Appendix E).",
        owner="13",
        minimum=0,
        maximum=10000,
        gating=True,
    ),
    SettingDef(
        key="PLATFORM_FEE_PAYER",
        kind=SettingKind.ENUM,
        default="employer",
        unit="party",
        description="Who pays the platform fee. Employer for the pilot (Appendix E).",
        owner_prompt="13",
        choices=("worker", "employer", "split"),
        gating=True,
    ),
    _int(
        "MANUAL_RELEASE_APPROVAL_THRESHOLD_PAISE",
        500000,
        unit="paise",
        description="Manual releases at or above this amount need a second admin (Rs 5,000).",
        owner="14",
        minimum=0,
        maximum=10**11,
        gating=True,
    ),
    _int(
        "WAGE_SANITY_MAX_PAISE_PER_DAY",
        1500000,
        unit="paise",
        description="Sanity cap on a single day's wage (Rs 15,000).",
        owner="10",
        minimum=1,
        maximum=10**9,
        gating=True,
    ),
    _int(
        "MAX_JOB_SPAN_DAYS",
        30,
        unit="days",
        description=(
            "Maximum inclusive work-date span of one job (work duration only; this is "
            "not a booking horizon or an idle timeout)."
        ),
        owner="10",
        minimum=1,
        maximum=366,
    ),
    _int(
        "JOB_IDLE_EXPIRY_DAYS",
        30,
        unit="days",
        description=(
            "Part E2 inactivity interval: an OPEN job expires this long after its last "
            "qualifying activity, whichever is earlier than the end of its start date. "
            "Distinct from MAX_JOB_SPAN_DAYS (work duration)."
        ),
        owner="10",
        minimum=1,
        maximum=365,
    ),
    SettingDef(
        key="REQUIRE_PAYOUT_BEFORE_ACCEPT",
        kind=SettingKind.DERIVED,
        default=None,
        unit="rule",
        description=(
            "Mode-specific rule, not a stored setting: RECORD_ONLY does not require provider "
            "KYC; ESCROW requires provider payout readiness. See payout_required_before_accept()."
        ),
        owner_prompt="12",
        gating=True,
    ),
    SettingDef(
        key="PAYMENT_ESCROW_USER_WHITELIST",
        kind=SettingKind.STR_LIST,
        default=[],
        unit="user ids",
        description=(
            "Users allowed to use ESCROW during rollout. Empty until the provider is approved."
        ),
        owner_prompt="21",
        gating=True,
    ),
    # --- Eligibility and feature flags -------------------------------------------
    _int(
        "MIN_AGE_YEARS",
        18,
        unit="years",
        description="Minimum age to register as a worker or employer.",
        owner="05",
        minimum=16,
        maximum=100,
        public=True,
    ),
    _int(
        "MAX_TRADES_PER_WORKER",
        3,
        unit="count",
        description="Trades one worker may register.",
        owner="05",
        minimum=1,
        maximum=20,
        public=True,
    ),
    _bool(
        "AUTO_APPROVE_ENABLED",
        True,
        description="Account auto-pass rules for verification.",
        owner="05",
    ),
    # --- OTP business tunables (secrets stay env-only) ------------------------------
    _int(
        "OTP_TTL_SECONDS",
        300,
        unit="seconds",
        description="Lifetime of an OTP challenge.",
        owner="04",
        minimum=30,
        maximum=3600,
        gating=True,
    ),
    _int(
        "OTP_MAX_ATTEMPTS",
        5,
        unit="count",
        description="Wrong attempts before an OTP challenge is burned.",
        owner="04",
        minimum=1,
        maximum=20,
        gating=True,
    ),
    _int(
        "OTP_RESEND_COOLDOWN_SECONDS",
        45,
        unit="seconds",
        description="Minimum wait before an OTP may be resent.",
        owner="04",
        minimum=0,
        maximum=3600,
        public=True,
        gating=True,
    ),
    _int(
        "OTP_SENDS_PER_HOUR_PER_PHONE",
        5,
        unit="count",
        description="OTP sends allowed per phone number per hour.",
        owner="04",
        minimum=1,
        maximum=100,
        gating=True,
    ),
    _int(
        "OTP_SENDS_PER_HOUR_PER_IP",
        20,
        unit="count",
        description="OTP sends allowed per client IP per hour.",
        owner="04",
        minimum=1,
        maximum=1000,
        gating=True,
    ),
    _int(
        "OTP_SENDS_PER_DAY_PER_DEVICE",
        200,
        unit="count",
        description="OTP sends allowed per untrusted device label per day.",
        owner="04",
        minimum=1,
        maximum=5000,
        gating=True,
    ),
    # Prompt 04 does not specify PIN shape/length. Six numeric digits is the
    # conservative selected policy; keep it typed and operator-visible.
    _int(
        "PIN_LENGTH",
        6,
        unit="digits",
        description="Required numeric PIN length for worker/employer authentication.",
        owner="04",
        minimum=6,
        maximum=6,
        gating=True,
    ),
    _int(
        "PIN_MAX_FAILURES",
        5,
        unit="count",
        description="PIN failures before OTP-required cooldown.",
        owner="04",
        minimum=5,
        maximum=5,
        gating=True,
    ),
    _int(
        "PIN_LOCKOUT_SECONDS",
        900,
        unit="seconds",
        description="PIN cooldown after the specified consecutive failures.",
        owner="04",
        minimum=900,
        maximum=900,
        gating=True,
    ),
    # --- Notifications ----------------------------------------------------------
    SettingDef(
        key="QUIET_HOURS",
        kind=SettingKind.WINDOW,
        default="21:00-07:00",
        unit="clock window (Asia/Kolkata)",
        description="Non-critical SMS is held during this window.",
        owner_prompt="07",
    ),
    # No production quota or spend budget was supplied. These remain explicit
    # NULL gates until an operator supplies approved limits; no channel may
    # infer unlimited capacity from a missing preference or setting.
    *(
        SettingDef(
            key=key,
            kind=SettingKind.INT,
            default=None,
            unit=unit,
            description=description,
            owner_prompt="07",
            nullable=True,
            minimum=1,
            verified=False,
            gating=True,
        )
        for key, unit, description in (
            (
                "NOTIFICATION_SMS_USER_DAILY_CAP",
                "messages/user/day",
                "Approved per-user SMS daily limit; NULL disables production SMS.",
            ),
            (
                "NOTIFICATION_SMS_GLOBAL_DAILY_CAP",
                "messages/day",
                "Approved global SMS daily limit; NULL disables production SMS.",
            ),
            (
                "NOTIFICATION_SMS_DAILY_SPEND_CAP_PAISE",
                "paise/day",
                "Approved SMS spend ceiling; NULL disables production SMS.",
            ),
            (
                "NOTIFICATION_WHATSAPP_USER_DAILY_CAP",
                "messages/user/day",
                "Approved per-user WhatsApp daily limit; NULL disables production WhatsApp.",
            ),
            (
                "NOTIFICATION_WHATSAPP_GLOBAL_DAILY_CAP",
                "messages/day",
                "Approved global WhatsApp daily limit; NULL disables production WhatsApp.",
            ),
            (
                "NOTIFICATION_WHATSAPP_DAILY_SPEND_CAP_PAISE",
                "paise/day",
                "Approved WhatsApp spend ceiling; NULL disables production WhatsApp.",
            ),
            (
                "NOTIFICATION_EMAIL_USER_DAILY_CAP",
                "messages/user/day",
                "Approved per-user email daily limit; NULL disables production email.",
            ),
            (
                "NOTIFICATION_EMAIL_GLOBAL_DAILY_CAP",
                "messages/day",
                "Approved global email daily limit; NULL disables production email.",
            ),
            (
                "NOTIFICATION_EMAIL_DAILY_SPEND_CAP_PAISE",
                "paise/day",
                "Approved email spend ceiling; NULL disables production email.",
            ),
        )
    ),
)

BY_KEY: Final[dict[str, SettingDef]] = {definition.key: definition for definition in REGISTRY}
PUBLIC_KEYS: Final[frozenset[str]] = frozenset(d.key for d in REGISTRY if d.public)
SEEDED: Final[tuple[SettingDef, ...]] = tuple(d for d in REGISTRY if d.seeded)


def _assert_registry_is_consistent() -> None:
    """Fail at import time, not at the first request, if the registry is malformed."""
    keys = [d.key for d in REGISTRY]
    if len(keys) != len(set(keys)):
        raise RuntimeError("settings registry contains duplicate keys")
    overlap = ENV_ONLY_KEYS.intersection(keys)
    if overlap:
        raise RuntimeError(f"env-only keys must not be registry settings: {sorted(overlap)}")
    for definition in REGISTRY:
        if definition.seeded:
            validate_value(definition, definition.default)
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", definition.key):
            raise RuntimeError(f"setting key {definition.key!r} violates the naming rule")


def validate_value(definition: SettingDef, value: Any) -> Any:
    """Return ``value`` if it matches ``definition`` exactly, otherwise raise.

    No coercion happens here: ``True`` is not ``1``, ``"5"`` is not ``5`` and an
    out-of-range integer is an error. A ``None`` is accepted only when the
    definition is ``nullable``.
    """
    if value is None:
        if definition.nullable:
            return None
        raise SettingValidationError(f"{definition.key} may not be null")
    kind = definition.kind
    if kind is SettingKind.DERIVED:
        raise SettingValidationError(f"{definition.key} is derived and cannot be stored")
    if kind is SettingKind.BOOL:
        if type(value) is not bool:
            raise SettingValidationError(f"{definition.key} must be a boolean")
        return value
    if kind is SettingKind.INT:
        if type(value) is not int:
            raise SettingValidationError(f"{definition.key} must be an integer")
        if definition.minimum is not None and value < definition.minimum:
            raise SettingValidationError(f"{definition.key} must be >= {definition.minimum}")
        if definition.maximum is not None and value > definition.maximum:
            raise SettingValidationError(f"{definition.key} must be <= {definition.maximum}")
        return value
    if kind is SettingKind.HHMM:
        if type(value) is not str or _HHMM.fullmatch(value) is None:
            raise SettingValidationError(f"{definition.key} must be HH:MM (24-hour)")
        return value
    if kind is SettingKind.WINDOW:
        if type(value) is not str or _WINDOW.fullmatch(value) is None:
            raise SettingValidationError(f"{definition.key} must be HH:MM-HH:MM (24-hour)")
        return value
    if kind is SettingKind.ENUM:
        if type(value) is not str or value not in (definition.choices or ()):
            raise SettingValidationError(
                f"{definition.key} must be one of {sorted(definition.choices or ())}"
            )
        return value
    if kind is SettingKind.STR_LIST:
        if type(value) is not list or len(value) > _MAX_LIST_ITEMS:
            raise SettingValidationError(f"{definition.key} must be a list of strings")
        if not all(type(item) is str and item.strip() == item and item for item in value):
            raise SettingValidationError(f"{definition.key} items must be non-empty strings")
        return value
    raise SettingValidationError(f"unsupported kind for {definition.key}")  # pragma: no cover


def payout_required_before_accept(payment_mode: str) -> bool:
    """REQUIRE_PAYOUT_BEFORE_ACCEPT, mode-specific (owner decision D4).

    ``RECORD_ONLY`` moves no money through the provider, so it does not require
    provider KYC. Everything else (``ESCROW``, and ``MOCK`` which is a test
    stand-in for ESCROW) requires provider payout readiness. An unknown mode
    fails closed.
    """
    if payment_mode == "RECORD_ONLY":
        return False
    if payment_mode in {"ESCROW", "MOCK"}:
        return True
    raise SettingValidationError(f"unknown payment mode {payment_mode!r}")


_assert_registry_is_consistent()

__all__ = [
    "BY_KEY",
    "ENV_ONLY_KEYS",
    "PUBLIC_KEYS",
    "REGISTRY",
    "SEEDED",
    "SUPERSEDED_APPENDIX_A_KEYS",
    "SettingDef",
    "SettingKind",
    "SettingValidationError",
    "payout_required_before_accept",
    "validate_value",
]
