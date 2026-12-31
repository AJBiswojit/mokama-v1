"""S3 private storage deletion (Prompt 19, Batch 19C-2 closure, storage delete extension).

No network: the S3 client is replaced by a recording fake. The tests assert what the backend
sends (bucket, key) and what it refuses to send. An absent object is success, as S3 reports it.
"""

from __future__ import annotations

import pytest
from app.core.errors import ValidationFailed
from app.modules.users.storage import S3Storage

GOOD = "final/" + "a" * 64


class RecordingClient:
    """Records each ``delete_object`` call. S3 returns success for a key that does not exist."""

    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    def delete_object(self, *, Bucket: str, Key: str) -> dict[str, object]:  # noqa: N803
        self.calls.append({"Bucket": Bucket, "Key": Key})
        return {"ResponseMetadata": {"HTTPStatusCode": 204}}


def _storage() -> tuple[S3Storage, RecordingClient]:
    storage = S3Storage.__new__(S3Storage)
    client = RecordingClient()
    storage.bucket = "synthetic-private-bucket"
    storage.client = client
    return storage, client


async def test_valid_final_key_is_deleted_from_the_configured_bucket() -> None:
    storage, client = _storage()
    await storage.delete_final(GOOD)
    assert client.calls == [{"Bucket": "synthetic-private-bucket", "Key": GOOD}]


async def test_deleting_an_absent_object_is_success_and_repeatable() -> None:
    storage, client = _storage()
    await storage.delete_final(GOOD)
    await storage.delete_final(GOOD)  # the second delete targets an already-absent key
    assert len(client.calls) == 2


@pytest.mark.parametrize(
    "key",
    [
        "staging/" + "a" * 64,  # another category
        "final/" + "a" * 63,  # too short
        "final/" + "a" * 65,  # too long
        "final/" + "A" * 64,  # uppercase is not the generated form
        "final/" + "g" * 64,  # not hex
        "final/../" + "a" * 61,  # traversal
        "final/" + "a" * 60 + "/x",  # embedded separator
        "final/a/" + "b" * 62,
        "",
        "other/" + "a" * 64,
    ],
)
async def test_malformed_or_foreign_keys_are_refused_before_any_client_call(key: str) -> None:
    storage, client = _storage()
    with pytest.raises(ValidationFailed):
        await storage.delete_final(key)
    assert client.calls == []
