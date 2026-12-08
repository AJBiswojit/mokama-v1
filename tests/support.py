"""HTTP helpers shared by tests.

We call the ASGI app directly through ``httpx.ASGITransport`` instead of
Starlette's ``TestClient``: the installed Starlette version emits a deprecation
warning for ``TestClient`` ("install httpx2"), and the suite treats warnings as
errors for our own modules. The async transport also exercises the real async
code paths that production uses.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx


@asynccontextmanager
async def lifespan_client(
    app: object, *, base_url: str = "http://testserver"
) -> AsyncIterator[httpx.AsyncClient]:
    """Client that runs the app's lifespan (creating engine/redis) then closes it."""
    transport = httpx.ASGITransport(app=app)  # type: ignore[arg-type]
    async with (
        app.router.lifespan_context(app),  # type: ignore[attr-defined]
        httpx.AsyncClient(transport=transport, base_url=base_url) as client,
    ):
        yield client


@asynccontextmanager
async def bare_client(
    app: object, *, base_url: str = "http://testserver"
) -> AsyncIterator[httpx.AsyncClient]:
    """Client without lifespan, for tests that inject their own app state."""
    transport = httpx.ASGITransport(app=app)  # type: ignore[arg-type]
    async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
        yield client
