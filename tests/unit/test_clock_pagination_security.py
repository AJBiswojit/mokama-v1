"""Clock injection, signed cursors and the cryptographic helpers.

Grouped in one module because they are the small, pure components Prompt 01 adds:
each has a narrow contract, and the interesting failures are edge cases rather
than interactions.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from pathlib import Path

import pytest
from app.core.clock import (
    UTC,
    Clock,
    FrozenClock,
    OffsetClock,
    SystemClock,
    ensure_aware,
    utcnow,
)
from app.core.pagination import (
    CURSOR_VERSION,
    MAX_CURSOR_LENGTH,
    SORT_CREATED_ASC,
    SORT_CREATED_DESC,
    CursorCodec,
    InvalidCursor,
    Page,
    PageRequest,
    build_page,
    cursor_offset_predicate,
    resolve_limit,
)
from app.core.security import (
    DEFAULT_TOKEN_BYTES,
    constant_time_compare,
    generate_numeric_code,
    generate_token,
    generate_url_token,
    hash_password,
    hmac_sha256,
    mask_phone,
    needs_rehash,
    otp_hmac,
    sha256_hex,
    verify_otp_hmac,
    verify_password,
)
from pydantic import ValidationError

# --- clock -----------------------------------------------------------------


def test_system_clock_returns_aware_utc() -> None:
    now = SystemClock().now()
    assert now.tzinfo is not None
    assert now.utcoffset() == dt.timedelta(0)


def test_utcnow_is_the_single_wall_clock_read() -> None:
    """Services must not call ``datetime.now``; this is the canonical reader."""
    assert abs((utcnow() - dt.datetime.now(UTC)).total_seconds()) < 1


def test_frozen_clock_only_moves_when_advanced() -> None:
    clock = FrozenClock()
    first = clock.now()
    assert clock.now() == first
    clock.advance(seconds=90)
    assert (clock.now() - first) == dt.timedelta(seconds=90)
    clock.advance(days=1)
    assert (clock.now() - first) == dt.timedelta(days=1, seconds=90)


def test_frozen_clock_sleep_does_not_block() -> None:
    """A test must never actually wait for a business deadline."""
    import time

    clock = FrozenClock()
    started = time.monotonic()
    import asyncio

    asyncio.get_event_loop_policy().new_event_loop().run_until_complete(clock.sleep(3600))
    assert time.monotonic() - started < 0.5
    assert (clock.now() - dt.datetime(2026, 1, 1, tzinfo=UTC)) >= dt.timedelta(hours=1)


def test_frozen_clock_can_be_set_absolutely() -> None:
    clock = FrozenClock()
    target = dt.datetime(2030, 6, 1, 12, 30, tzinfo=UTC)
    clock.set(target)
    assert clock.now() == target


def test_naive_datetimes_are_rejected() -> None:
    """A naive value in an Indian product is wrong by 5h30m for part of the year."""
    with pytest.raises(ValueError, match="naive datetime rejected"):
        ensure_aware(dt.datetime(2026, 1, 1))
    with pytest.raises(ValueError, match="naive datetime rejected"):
        FrozenClock(dt.datetime(2026, 1, 1))


def test_timezone_aware_input_is_converted_to_utc() -> None:
    ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
    local = dt.datetime(2026, 3, 1, 12, 0, tzinfo=ist)
    assert ensure_aware(local) == dt.datetime(2026, 3, 1, 6, 30, tzinfo=UTC)


def test_frozen_clock_is_a_clock() -> None:
    assert isinstance(FrozenClock(), Clock)
    assert isinstance(SystemClock(), Clock)


def test_offset_clock_applies_a_fixed_skew() -> None:
    inner = FrozenClock(dt.datetime(2026, 1, 1, tzinfo=UTC))
    clock = OffsetClock(inner, dt.timedelta(seconds=-30))
    assert clock.now() == dt.datetime(2025, 12, 31, 23, 59, 30, tzinfo=UTC)


def test_services_do_not_read_the_wall_clock_directly() -> None:
    """Part M8: time reads go through the injected clock.

    A grep-based guard is blunt, but it is the only way to stop a scattered
    ``datetime.now()`` from being introduced later. ``clock.py`` is the single
    permitted place, and ``db.py`` reads the *database* clock on purpose.
    """
    pattern = re.compile(r"datetime\.now\(|utcnow\(\)|time\.time\(\)|date\.today\(")
    offenders: list[str] = []
    for path in (Path(__file__).resolve().parents[2] / "app").rglob("*.py"):
        if path.name == "clock.py" or "migrations" in path.parts:
            continue
        for number, line in enumerate(str(path.read_text(encoding="utf-8")).splitlines(), 1):
            match = pattern.search(line)
            if match and "clock" not in line and "#" not in line[: match.start()]:
                offenders.append(f"{path.relative_to(path.parents[2])}:{number}: {line.strip()}")
    assert not offenders, "wall-clock reads outside app/core/clock.py:\n" + "\n".join(offenders)


# --- pagination ------------------------------------------------------------


@pytest.fixture
def codec() -> CursorCodec:
    return CursorCodec("c" * 40, ttl_seconds=3600)


@pytest.fixture
def now() -> dt.datetime:
    return dt.datetime(2026, 12, 8, 9, 0, tzinfo=UTC)


def test_cursor_round_trip(codec: CursorCodec, now: dt.datetime) -> None:
    row_id = uuid.uuid4()
    token = codec.encode(created_at=now, row_id=row_id, now=now)
    decoded = codec.decode(token, now=now)
    assert decoded.row_id == row_id
    assert decoded.created_at == now
    assert decoded.version == CURSOR_VERSION


def test_cursor_is_opaque(codec: CursorCodec, now: dt.datetime) -> None:
    """Nothing legible should appear: the client cannot construct a position."""
    row_id = uuid.uuid4()
    token = codec.encode(created_at=now, row_id=row_id, now=now)
    assert str(row_id) not in token
    assert "2026" not in token
    assert len(token) < MAX_CURSOR_LENGTH


def test_tampered_cursor_is_rejected(codec: CursorCodec, now: dt.datetime) -> None:
    token = codec.encode(created_at=now, row_id=uuid.uuid4(), now=now)
    for mutated in (token[:-1] + ("a" if token[-1] != "a" else "b"), token + "x", "z" + token[1:]):
        with pytest.raises(InvalidCursor):
            codec.decode(mutated, now=now)


@pytest.mark.parametrize("bad", ["", "abc", "1.2", "1.2.3.4", "x.y.z", ". . "])
def test_malformed_cursors_are_rejected(codec: CursorCodec, now: dt.datetime, bad: str) -> None:
    with pytest.raises(InvalidCursor):
        codec.decode(bad, now=now)


def test_cursor_from_a_different_key_is_rejected(now: dt.datetime) -> None:
    """A cursor signed by another deployment must not be accepted."""
    mine = CursorCodec("a" * 40)
    theirs = CursorCodec("b" * 40)
    token = theirs.encode(created_at=now, row_id=uuid.uuid4(), now=now)
    with pytest.raises(InvalidCursor, match="signature"):
        mine.decode(token, now=now)


def test_expired_cursor_is_rejected(codec: CursorCodec, now: dt.datetime) -> None:
    token = codec.encode(created_at=now, row_id=uuid.uuid4(), now=now)
    with pytest.raises(InvalidCursor, match="expired"):
        codec.decode(token, now=now + dt.timedelta(hours=2))


def test_cursor_is_bound_to_the_filters(codec: CursorCodec, now: dt.datetime) -> None:
    """Reusing a cursor against a different filter set must fail."""
    token = codec.encode(created_at=now, row_id=uuid.uuid4(), filters={"status": "open"}, now=now)
    assert codec.decode(token, filters={"status": "open"}, now=now)
    with pytest.raises(InvalidCursor):
        codec.decode(token, filters={"status": "closed"}, now=now)
    with pytest.raises(InvalidCursor):
        codec.decode(token, now=now)  # filters dropped entirely


def test_cursor_is_bound_to_the_sort(codec: CursorCodec, now: dt.datetime) -> None:
    token = codec.encode(created_at=now, row_id=uuid.uuid4(), sort=SORT_CREATED_DESC, now=now)
    with pytest.raises(InvalidCursor):
        codec.decode(token, sort=SORT_CREATED_ASC, now=now)


def test_filter_order_does_not_change_the_signature(codec: CursorCodec, now: dt.datetime) -> None:
    """Dict ordering must not make an otherwise-valid cursor fail."""
    token = codec.encode(
        created_at=now,
        row_id=uuid.uuid4(),
        filters={"a": 1, "b": 2},
        now=now,
    )
    assert codec.decode(token, filters={"b": 2, "a": 1}, now=now)


def test_unsupported_sort_cannot_be_encoded(codec: CursorCodec, now: dt.datetime) -> None:
    with pytest.raises(ValueError, match="unsupported sort"):
        codec.encode(created_at=now, row_id=uuid.uuid4(), sort="name", now=now)


def test_naive_timestamp_cannot_be_encoded(codec: CursorCodec) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        codec.encode(created_at=dt.datetime(2026, 1, 1), row_id=uuid.uuid4(), now=utcnow())


def test_codec_refuses_an_empty_secret() -> None:
    with pytest.raises(ValueError, match="non-empty secret"):
        CursorCodec("")


def test_oversized_cursor_is_rejected_before_decoding(codec: CursorCodec, now: dt.datetime) -> None:
    with pytest.raises(InvalidCursor, match="implausibly long"):
        codec.decode("1." + "a" * MAX_CURSOR_LENGTH + ".sig", now=now)


def test_keyset_predicate_uses_a_unique_tie_breaker(codec: CursorCodec, now: dt.datetime) -> None:
    """A ``created_at``-only predicate would repeat or skip rows on a tie."""
    from sqlalchemy import Column, DateTime, Uuid
    from sqlalchemy.sql import ColumnElement

    created_at = Column("created_at", DateTime(timezone=True))
    row_id = Column("id", Uuid(as_uuid=True))
    cursor = codec.decode(
        codec.encode(created_at=now, row_id=uuid.uuid4(), sort=SORT_CREATED_DESC, now=now),
        now=now,
    )
    predicate = cursor_offset_predicate(cursor, created_at_column=created_at, id_column=row_id)
    rendered = str(predicate)
    assert "created_at" in rendered
    assert str(row_id) in rendered or "id" in rendered
    assert isinstance(predicate, ColumnElement)


def codec_cursor(now: dt.datetime, row_id: uuid.UUID, sort: str) -> object:
    from app.core.pagination import Cursor

    return Cursor(created_at=now, row_id=row_id, sort=sort, expires_at=now + dt.timedelta(hours=1))


def test_resolve_limit_clamps_without_failing() -> None:
    assert resolve_limit(None, default=20, maximum=100) == 20
    assert resolve_limit(50, default=20, maximum=100) == 50
    assert resolve_limit(10_000, default=20, maximum=100) == 100
    assert resolve_limit(0, default=20, maximum=100) == 1


def test_page_schema_is_frozen_and_strict() -> None:
    page = Page[int](items=[1, 2], next_cursor=None, has_more=False, limit=20)
    assert page.items == [1, 2]
    with pytest.raises(ValidationError):
        Page[int](items=[], limit=20, unexpected=True)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        page.limit = 30  # type: ignore[misc]


def test_build_page_reports_has_more_exactly(codec: CursorCodec) -> None:
    """The caller fetches limit+1 rows; ``has_more`` is then exact, not a guess."""

    class Row:
        def __init__(self, number: int) -> None:
            self.id = uuid.uuid4()
            self.created_at = dt.datetime(2026, 12, 8, 9, number, tzinfo=UTC)

    clock = FrozenClock(dt.datetime(2026, 12, 8, 10, 0, tzinfo=UTC))
    rows = [Row(number) for number in range(4)]
    full = build_page(rows, limit=3, codec=codec, clock=clock)
    assert len(full.items) == 3
    assert full.has_more is True
    assert full.next_cursor is not None

    last = build_page(rows[:3], limit=3, codec=codec, clock=clock)
    assert last.has_more is False
    assert last.next_cursor is None


def test_page_request_defaults() -> None:
    request = PageRequest(limit=20)
    assert request.cursor is None
    assert request.sort == SORT_CREATED_DESC


# --- security --------------------------------------------------------------


def test_sha256_is_stable_and_hex() -> None:
    assert sha256_hex("abc") == sha256_hex(b"abc")
    assert len(sha256_hex("abc")) == 64
    assert int(sha256_hex("abc"), 16) >= 0


def test_hmac_differs_from_a_plain_digest() -> None:
    assert hmac_sha256("key", "message") != sha256_hex("message")
    assert hmac_sha256("key", "message") == hmac_sha256(b"key", b"message")


def test_constant_time_compare_handles_lengths_and_types() -> None:
    assert constant_time_compare("abc", "abc") is True
    assert constant_time_compare("abc", "abd") is False
    assert constant_time_compare("a", "abc") is False
    assert constant_time_compare(b"abc", "abc") is True


def test_generate_token_has_enough_entropy() -> None:
    token = generate_token()
    assert len(token) >= 40
    assert generate_token() != generate_token()
    with pytest.raises(ValueError, match="128 bits"):
        generate_token(8)


def test_numeric_code_is_uniform_and_padded() -> None:
    codes = {generate_numeric_code(6) for _ in range(200)}
    assert all(len(code) == 6 and code.isdigit() for code in codes)
    assert len(codes) > 150, "codes should not collide this often"
    with pytest.raises(ValueError):
        generate_numeric_code(3)


def test_url_token_uses_the_safe_alphabet() -> None:
    token = generate_url_token(32)
    assert len(token) == 32
    assert set(token) <= set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")


def test_default_token_bytes_is_256_bits() -> None:
    assert DEFAULT_TOKEN_BYTES == 32


def test_password_hash_is_argon2id_and_verifies() -> None:
    hashed = hash_password("correct horse battery staple")
    assert hashed.startswith("$argon2id$")
    assert verify_password("correct horse battery staple", hashed) is True
    assert verify_password("wrong", hashed) is False


def test_empty_password_is_not_hashed() -> None:
    """A blank hash is indistinguishable from "no password set"."""
    with pytest.raises(ValueError, match="empty password"):
        hash_password("")


@pytest.mark.parametrize(
    "malformed",
    [
        "",
        "not-a-hash",
        "$argon2id$v=19$m=65536,t=3,p=4$truncated",
        "$2b$12$abcdefghijklmnopqrstuv",  # bcrypt, not argon2
        "$argon2i$v=19$m=1$c2FsdA$aGFzaA",
        "\x00\x01\x02",
    ],
)
def test_malformed_hashes_fail_safely(malformed: str) -> None:
    """A corrupt row must deny the login, not 500 and reveal it is interesting."""
    assert verify_password("anything", malformed) is False


def test_needs_rehash_is_true_for_malformed_hashes() -> None:
    assert needs_rehash("garbage") is True
    assert needs_rehash(hash_password("x")) is False


def test_otp_hmac_is_bound_to_phone_and_purpose() -> None:
    digest = otp_hmac("secret", phone="+919876543210", code="123456", purpose="login")
    assert verify_otp_hmac(
        "secret", phone="+919876543210", code="123456", purpose="login", digest=digest
    )
    # A stolen digest must not work for another number or another flow.
    assert not verify_otp_hmac(
        "secret", phone="+919999999999", code="123456", purpose="login", digest=digest
    )
    assert not verify_otp_hmac(
        "secret", phone="+919876543210", code="123456", purpose="reset", digest=digest
    )
    assert not verify_otp_hmac(
        "other", phone="+919876543210", code="123456", purpose="login", digest=digest
    )


def test_mask_phone_keeps_country_code_and_last_two() -> None:
    assert mask_phone("+919876543210") == "+91********10"
    assert "9876543210" not in mask_phone("+919876543210")
    assert mask_phone("123") == "***"


def test_cursor_can_be_bound_to_the_caller(codec: CursorCodec, now: dt.datetime) -> None:
    """A cursor minted for one principal must not work for another.

    Owner criterion: the signature binds "caller scope where applicable". Without
    it, the ``next`` link in user A's response walks user B's listing from A's
    keyset position - no forgery needed, just a copy-pasted cursor.
    """
    token = codec.encode(
        created_at=now,
        row_id=uuid.uuid4(),
        sort=SORT_CREATED_DESC,
        now=now,
        caller="user-a",
    )
    assert codec.decode(token, now=now, caller="user-a") is not None
    with pytest.raises(InvalidCursor):
        codec.decode(token, now=now, caller="user-b")
    with pytest.raises(InvalidCursor):
        # Stripping the binding is not possible either: it is signed material.
        codec.decode(token, now=now)


def test_cursor_without_a_caller_is_still_valid(codec: CursorCodec, now: dt.datetime) -> None:
    """Public, caller-independent listings keep working unchanged."""
    token = codec.encode(created_at=now, row_id=uuid.uuid4(), now=now)
    assert codec.decode(token, now=now) is not None
