"""Typed settings administration; runtime DML remains denied."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select, text

from app.core.errors import NotFound, ValidationFailed
from app.core.request_context import current_request_id
from app.core.uow import TransactionSession
from app.db.models.reference import Setting
from app.modules.reference.settings_registry import REGISTRY, validate_value

# The corresponding immutable DB contract in 0008 is deliberately narrower than the registry.
EDITABLE = frozenset({"REQUEST_TTL_SECONDS"})


async def read(session: TransactionSession) -> list[dict[str, Any]]:
    rows = (await session.raw.execute(select(Setting.key, Setting.value))).all()
    values = {str(row[0]): row[1] for row in rows}
    return [
        {
            "key": item.key,
            "value": values[item.key],
            "description": item.description,
            "editable": item.key in EDITABLE,
            # Prompt 18 typed editor: ranges/choices/kind/unit ride along so an
            # operator console can validate before submitting. Additive only —
            # the write contract (EDITABLE + validate_value) is unchanged (D-18-D/G).
            "kind": item.kind.value,
            "unit": item.unit,
            "minimum": item.minimum,
            "maximum": item.maximum,
            "choices": list(item.choices) if item.choices is not None else None,
            "nullable": item.nullable,
        }
        for item in REGISTRY
        if item.key in values
    ]


async def write(
    session: TransactionSession, sid: object, key: str, value: Any, reason: str
) -> dict[str, Any]:
    definition = next((item for item in REGISTRY if item.key == key and key in EDITABLE), None)
    if definition is None:
        raise ValidationFailed(details={"reason": "setting_not_editable"})
    try:
        validated = validate_value(definition, value)
    except ValueError as exc:
        raise ValidationFailed(details={"reason": "invalid_setting_value"}) from exc
    result = await session.raw.scalar(
        text(
            "SELECT public.admin_write_setting(:sid,:key,CAST(:value AS jsonb),:reason,:request_id)"
        ),
        {
            "sid": sid,
            "key": key,
            "value": json.dumps(validated),
            "reason": reason,
            "request_id": current_request_id(),
        },
    )
    if not result:
        raise NotFound()
    return {"key": key, "value": validated}
