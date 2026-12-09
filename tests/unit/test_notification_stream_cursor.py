"""Caller- and purpose-bound notification replay cursor contract."""

from __future__ import annotations

import datetime as dt

import pytest
from app.core.pagination import CursorCodec, InvalidCursor

pytestmark = pytest.mark.unit


def test_stream_cursor_round_trip_binds_caller_and_stream_purpose() -> None:
    codec = CursorCodec("cursor-test-secret", ttl_seconds=60)
    now = dt.datetime(2026, 12, 9, tzinfo=dt.UTC)
    token = codec.encode_stream(
        sequence=12,
        now=now,
        caller="user-a",
        filters={"purpose": "notification-stream"},
    )
    decoded = codec.decode_stream(
        token,
        now=now,
        caller="user-a",
        filters={"purpose": "notification-stream"},
    )
    assert decoded.sequence == 12
    assert decoded.expires_at == now + dt.timedelta(seconds=60)
    with pytest.raises(InvalidCursor):
        codec.decode_stream(
            token,
            now=now,
            caller="user-b",
            filters={"purpose": "notification-stream"},
        )
    with pytest.raises(InvalidCursor):
        codec.decode_stream(
            token,
            now=now,
            caller="user-a",
            filters={"purpose": "other"},
        )
    with pytest.raises(InvalidCursor):
        codec.decode_stream(
            token,
            now=now + dt.timedelta(seconds=60),
            caller="user-a",
            filters={"purpose": "notification-stream"},
        )


def test_stream_cursor_rejects_bad_shape_and_negative_positions() -> None:
    codec = CursorCodec("cursor-test-secret")
    now = dt.datetime(2026, 12, 9, tzinfo=dt.UTC)
    with pytest.raises(ValueError):
        codec.encode_stream(sequence=-1, now=now, caller="user-a")
    for malformed in ("", "1.a.b", "x" * 513):
        with pytest.raises(InvalidCursor):
            codec.decode_stream(malformed, now=now, caller="user-a")
