"""Opaque, signed cursor pagination.

Part C4: "Cursor pagination (``?limit=20&cursor=...``)". Keyset pagination (not
``OFFSET``) because an offset skips or repeats rows when new rows arrive between
pages - unacceptable when the rows are jobs a worker is being paid for.

Design decisions (recorded in ``docs/DECISIONS.md`` D-01-07):

* **The cursor is opaque and signed.** It carries ``(created_at, id)`` plus the
  filter/sort binding and an expiry, serialised compactly and authenticated with
  HMAC-SHA256. A client cannot forge a position, and a tampered or truncated
  cursor is rejected with 400 rather than silently starting from the beginning.
* **The tie-breaker is mandatory.** ``created_at`` alone is not unique; two rows
  written in the same microsecond would let a page boundary repeat or skip a
  row. ``id`` is appended to every ordering and every cursor.
* **The binding prevents cross-query reuse.** The signature covers the caller's
  normalised filters, the sort key and the cursor version, so a cursor minted
  for ``?status=open`` cannot be replayed against ``?status=closed`` (which
  would return rows from an unrelated keyset position).
* **Caller binding is optional but signature-covered.** A listing whose rows
  depend on who is asking passes ``caller`` so the cursor cannot be handed to a
  different principal.
* **Expiry is signature-covered.** Extending the lifetime requires the key, so
  a stale cursor cannot be revived by editing the payload.
* **No secrets in the cursor.** Only a timestamp, a UUID, a filter digest and an
  expiry - all already known to the client that received it.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import json
import uuid
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from app.core.clock import Clock
from app.core.errors import BadRequest
from app.core.security import constant_time_compare, hmac_sha256_b64

#: Bumped when the payload layout changes; old cursors fail closed instead of
#: being misread under the new layout.
CURSOR_VERSION = 1

#: Sorts the cursor scheme supports. ``-`` means descending.
SORT_CREATED_DESC = "-created_at"
SORT_CREATED_ASC = "created_at"
SORT_NOTIFICATION_STREAM = "notification_stream_seq"
#: Prompt 11: score DESC, then the carrier timestamp (``updated_at``) DESC, then
#: row id ASC. The numeric score travels in the signed payload (``n``).
SORT_SCORE_UPDATED_DESC = "-score_updated_at"
#: Prompt 11 worker feed: ``created_at`` DESC, then the signed numeric proximity
#: factor DESC, then row id ASC.
SORT_CREATED_PROXIMITY_DESC = "-created_at_proximity"
SUPPORTED_SORTS: frozenset[str] = frozenset(
    {
        SORT_CREATED_DESC,
        SORT_CREATED_ASC,
        SORT_SCORE_UPDATED_DESC,
        SORT_CREATED_PROXIMITY_DESC,
    }
)

#: A cursor longer than this is not one we produced; reject before decoding.
MAX_CURSOR_LENGTH = 512

T = TypeVar("T")


class InvalidCursor(BadRequest):
    """The supplied cursor is malformed, tampered with, or expired (400)."""

    code = "INVALID_CURSOR"
    message_code = "error.invalid_cursor"
    default_message = "This page link is no longer valid. Start again from the first page."


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(value + padding)
    except (binascii.Error, ValueError) as exc:
        raise InvalidCursor("cursor is not valid base64url") from exc


def _canonical_filters(filters: dict[str, Any] | None) -> str:
    """Stable JSON of the filters, so dict ordering cannot change the signature."""
    if not filters:
        return ""
    return json.dumps(filters, sort_keys=True, separators=(",", ":"), default=str)


@dataclass(frozen=True, slots=True)
class Cursor:
    """Decoded cursor contents."""

    created_at: dt.datetime
    row_id: uuid.UUID
    sort: str
    expires_at: dt.datetime
    version: int = CURSOR_VERSION
    #: Optional third sort key (Prompt 11 score/proximity orderings). Signed
    #: like every other payload field; ``None`` for legacy two-key listings.
    numeric: float | None = None


@dataclass(frozen=True, slots=True)
class StreamCursor:
    """Decoded per-user publication-order cursor for durable SSE replay."""

    sequence: int
    expires_at: dt.datetime


class CursorCodec:
    """Encode and decode opaque cursors for one signing key."""

    __slots__ = ("_key", "_ttl_seconds")

    def __init__(self, secret: str, *, ttl_seconds: int = 24 * 60 * 60) -> None:
        if not secret:
            # An unsigned cursor is a client-controlled position: refuse to run.
            raise ValueError("cursor signing requires a non-empty secret")
        if ttl_seconds <= 0:
            raise ValueError("cursor TTL must be positive")
        self._key = secret
        self._ttl_seconds = ttl_seconds

    def _sign(
        self,
        payload_b64: str,
        filters: str,
        sort: str,
        version: int,
        caller: str | None = None,
    ) -> str:
        # ``caller`` binds the cursor to the principal that received it. Without
        # it a cursor is portable: user A's ``next`` link works verbatim for user
        # B, walking B's listing from A's keyset position. The parameter is
        # optional so callers with no caller concept (pre-auth, tests) are
        # unaffected, and it is part of the signed material so it cannot be
        # stripped by editing the token.
        message = f"v{version}|{sort}|{filters}|{caller or ''}|{payload_b64}"
        return hmac_sha256_b64(self._key, message)

    def encode(
        self,
        *,
        created_at: dt.datetime,
        row_id: uuid.UUID,
        sort: str = SORT_CREATED_DESC,
        filters: dict[str, Any] | None = None,
        now: dt.datetime,
        caller: str | None = None,
        numeric: float | None = None,
    ) -> str:
        """Mint a cursor positioned after ``(created_at, row_id)``.

        Pass ``caller`` (the authenticated principal, or the anonymous scope) for
        any listing whose rows are caller-dependent, so the cursor cannot be
        reused by a different caller. ``numeric`` carries the third sort key for
        the score/proximity orderings; it is optional and absent from legacy
        two-key payloads.
        """
        if sort not in SUPPORTED_SORTS:
            raise ValueError(f"unsupported sort for cursor pagination: {sort!r}")
        if created_at.tzinfo is None:
            raise ValueError("cursor timestamps must be timezone-aware")
        if numeric is not None and (
            isinstance(numeric, bool) or not isinstance(numeric, (int, float))
        ):
            raise ValueError("cursor numeric key must be a number")
        expires_at = now + dt.timedelta(seconds=self._ttl_seconds)
        payload: dict[str, Any] = {
            "t": created_at.astimezone(dt.UTC).isoformat(),
            "i": str(row_id),
            "e": expires_at.astimezone(dt.UTC).isoformat(),
        }
        if numeric is not None:
            payload["n"] = float(numeric)
        payload_b64 = _b64encode(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
        signature = self._sign(
            payload_b64, _canonical_filters(filters), sort, CURSOR_VERSION, caller
        )
        return f"{CURSOR_VERSION}.{payload_b64}.{signature}"

    def encode_stream(
        self,
        *,
        sequence: int,
        now: dt.datetime,
        caller: str,
        filters: dict[str, Any] | None = None,
    ) -> str:
        """Sign an ordered replay position using the shared cursor codec."""
        if sequence < 0:
            raise ValueError("stream sequence must be non-negative")
        expires_at = now + dt.timedelta(seconds=self._ttl_seconds)
        payload_b64 = _b64encode(
            json.dumps(
                {"s": sequence, "e": expires_at.astimezone(dt.UTC).isoformat()},
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        signature = self._sign(
            payload_b64,
            _canonical_filters(filters),
            SORT_NOTIFICATION_STREAM,
            CURSOR_VERSION,
            caller,
        )
        return f"{CURSOR_VERSION}.{payload_b64}.{signature}"

    def decode_stream(
        self,
        token: str,
        *,
        now: dt.datetime,
        caller: str,
        filters: dict[str, Any] | None = None,
    ) -> StreamCursor:
        """Validate caller-bound SSE replay position with the shared cursor key."""
        if not token or len(token) > MAX_CURSOR_LENGTH:
            raise InvalidCursor("cursor is invalid")
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != str(CURSOR_VERSION):
            raise InvalidCursor("cursor is invalid")
        _, payload_b64, signature = parts
        expected = self._sign(
            payload_b64,
            _canonical_filters(filters),
            SORT_NOTIFICATION_STREAM,
            CURSOR_VERSION,
            caller,
        )
        if not constant_time_compare(signature, expected):
            raise InvalidCursor("cursor is invalid")
        try:
            payload = json.loads(_b64decode(payload_b64))
            sequence = payload["s"]
            expires_at = dt.datetime.fromisoformat(payload["e"])
            if type(sequence) is not int or sequence < 0 or expires_at.tzinfo is None:
                raise ValueError
        except (json.JSONDecodeError, UnicodeDecodeError, KeyError, TypeError, ValueError) as exc:
            raise InvalidCursor("cursor is invalid") from exc
        expires_at = expires_at.astimezone(dt.UTC)
        if now >= expires_at:
            raise InvalidCursor("cursor is invalid")
        return StreamCursor(sequence=sequence, expires_at=expires_at)

    def decode(
        self,
        token: str,
        *,
        sort: str = SORT_CREATED_DESC,
        filters: dict[str, Any] | None = None,
        now: dt.datetime,
        caller: str | None = None,
    ) -> Cursor:
        """Validate and decode ``token``.

        Every failure mode - wrong shape, bad base64, bad JSON, bad UUID, bad
        signature, expired, wrong sort, wrong filters - raises
        :class:`InvalidCursor` with a client-safe message. The specific reason is
        deliberately not disclosed: telling a client *why* a signature failed is
        a forgery oracle.
        """
        if not token:
            raise InvalidCursor("cursor is empty")
        if len(token) > MAX_CURSOR_LENGTH:
            raise InvalidCursor("cursor is implausibly long")
        parts = token.split(".")
        if len(parts) != 3:
            raise InvalidCursor("cursor has the wrong shape")
        version_text, payload_b64, signature = parts
        try:
            version = int(version_text)
        except ValueError as exc:
            raise InvalidCursor("cursor version is not numeric") from exc
        if version != CURSOR_VERSION:
            raise InvalidCursor("cursor version is no longer supported")
        expected = self._sign(payload_b64, _canonical_filters(filters), sort, version, caller)
        if not constant_time_compare(signature, expected):
            raise InvalidCursor("cursor signature is not valid")
        try:
            payload = json.loads(_b64decode(payload_b64))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise InvalidCursor("cursor payload is not readable") from exc
        if not isinstance(payload, dict):
            raise InvalidCursor("cursor payload has the wrong shape")
        try:
            created_at = dt.datetime.fromisoformat(str(payload["t"]))
            row_id = uuid.UUID(str(payload["i"]))
            expires_at = dt.datetime.fromisoformat(str(payload["e"]))
        except (KeyError, ValueError, TypeError) as exc:
            raise InvalidCursor("cursor payload is incomplete") from exc
        raw_numeric = payload.get("n")
        numeric: float | None = None
        if raw_numeric is not None:
            if isinstance(raw_numeric, bool) or not isinstance(raw_numeric, (int, float)):
                raise InvalidCursor("cursor payload is incomplete")
            numeric = float(raw_numeric)
        if created_at.tzinfo is None or expires_at.tzinfo is None:
            raise InvalidCursor("cursor timestamps must be timezone-aware")
        if now >= expires_at:
            raise InvalidCursor("cursor has expired")
        return Cursor(
            created_at=created_at.astimezone(dt.UTC),
            row_id=row_id,
            sort=sort,
            expires_at=expires_at.astimezone(dt.UTC),
            version=version,
            numeric=numeric,
        )


class Page(BaseModel, Generic[T]):
    """A page of results plus the cursor for the next page.

    ``next_cursor`` is ``None`` on the last page. ``has_more`` is explicit so a
    client does not have to infer the end of the list from a short page (which
    is wrong when the last page is exactly ``limit`` rows).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    items: list[T] = Field(default_factory=list)
    next_cursor: str | None = None
    has_more: bool = False
    limit: int = Field(ge=1)


@dataclass(frozen=True, slots=True)
class PageRequest:
    """Validated pagination inputs for a router."""

    limit: int
    cursor: str | None = None
    sort: str = SORT_CREATED_DESC


def resolve_limit(
    requested: int | None,
    *,
    default: int,
    maximum: int,
) -> int:
    """Clamp ``limit`` into ``1..maximum``.

    Silently clamping (rather than 422) keeps ``?limit=1000`` from being a
    denial-of-service lever while not breaking clients that ask for too much.
    A limit below 1 is a client bug and is rejected by FastAPI's ``ge=1``.
    """
    if requested is None:
        return default
    return max(1, min(requested, maximum))


def build_page(
    rows: list[Any],
    *,
    limit: int,
    codec: CursorCodec,
    clock: Clock,
    filters: dict[str, Any] | None = None,
    sort: str = SORT_CREATED_DESC,
    created_at_of: Any = None,
    id_of: Any = None,
    caller: str | None = None,
    numeric_of: Any = None,
) -> Page[Any]:
    """Build a :class:`Page` from ``limit + 1`` fetched rows.

    The caller fetches one row more than ``limit``: if the extra row exists there
    is another page, and its first row is *not* included in ``items``. This is
    what makes ``has_more`` exact rather than a guess.
    """
    created_at_of = created_at_of or (lambda row: row.created_at)
    id_of = id_of or (lambda row: row.id)
    has_more = len(rows) > limit
    page_rows = rows[:limit]
    next_cursor: str | None = None
    if has_more and page_rows:
        last = page_rows[-1]
        next_cursor = codec.encode(
            created_at=created_at_of(last),
            row_id=id_of(last),
            sort=sort,
            filters=filters,
            now=clock.now(),
            caller=caller,
            numeric=(numeric_of(last) if numeric_of is not None else None),
        )
    return Page[Any](
        items=page_rows,
        next_cursor=next_cursor,
        has_more=has_more,
        limit=limit,
    )


def cursor_offset_predicate(
    cursor: Cursor,
    *,
    created_at_column: Any,
    id_column: Any,
) -> Any:
    """Keyset predicate for the row *after* ``cursor``.

    For descending order this is ``(created_at, id) < (t, i)``; for ascending it
    is ``>``. Written as an explicit tuple comparison so a duplicate timestamp
    cannot make a page boundary skip or repeat rows (the bug a naive
    ``created_at < :t`` produces when two rows share a timestamp).
    """
    if cursor.sort == SORT_CREATED_ASC:
        return (created_at_column > cursor.created_at) | (
            (created_at_column == cursor.created_at) & (id_column > cursor.row_id)
        )
    return (created_at_column < cursor.created_at) | (
        (created_at_column == cursor.created_at) & (id_column < cursor.row_id)
    )
