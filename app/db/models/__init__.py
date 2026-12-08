"""ORM models.

Prompt 01 registers only the ``idempotency_keys`` infrastructure table. Prompt 02
owns the business schema (users, jobs, escrow, disputes, ...) and adds its models
here so ``alembic revision --autogenerate`` sees them.
"""

from __future__ import annotations

from app.db.models.idempotency import IdempotencyKey

__all__ = ["IdempotencyKey"]
