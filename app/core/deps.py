"""Dependency providers shared by routers.

Prompt 00 keeps this intentionally small: configuration and the lifecycle
owned resources (database engine, Redis client). The full dependency graph
(clock, unit of work, auth principals) arrives with Prompt 01.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from app.core.config import Settings


def get_settings_dep(request: Request) -> Settings:
    """Return the settings object created by ``create_app``.

    Reading from ``app.state`` keeps a single source of truth per process and
    lets tests inject a different settings object without touching globals.
    """
    settings: Settings = request.app.state.settings
    return settings


SettingsDep = Annotated[Settings, Depends(get_settings_dep)]
