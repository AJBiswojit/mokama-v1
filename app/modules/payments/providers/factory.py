"""Fail-closed provider factory: synthetic dev/test only; no real adapter."""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from typing import Any

from app.core.config import AppEnv, Settings
from app.core.errors import ServiceUnavailable
from app.modules.payments.providers.mock import SyntheticMockProvider


def provider_for(settings: Settings, clock: Any = None) -> SyntheticMockProvider:
    if AppEnv(settings.app_env) is AppEnv.PROD or settings.payment_provider != "mock":
        raise ServiceUnavailable(details={"reason": "real_provider_execution_disabled"})
    configured = getattr(settings, "mock_payment_state_path", None)
    if configured:
        path = Path(configured)
    else:
        digest = hashlib.sha256(settings.database_url.encode()).hexdigest()[:16]
        path = (
            Path(
                os.environ.get(
                    "MOKAMA_MOCK_STATE_DIR",
                    str(Path(tempfile.gettempdir()) / "mokama-mock-payments"),
                )
            )
            / f"{settings.app_env.value}-{digest}.json"
        )
    return SyntheticMockProvider(state_path=path, clock=clock)
