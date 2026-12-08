"""Reference data contract: nullable translations, review status, external codes.

Revision ID: 0005_reference_data_contract
Revises: 0004_schema_integrity

Prompt 03 owner decisions D1, D2, D4 and D7 are implemented here:

* ``name_hi`` and ``name_or`` become nullable. Each carries ``*_review`` with
  ``missing`` / ``unreviewed`` / ``reviewed``. Existing non-NULL text is marked
  ``unreviewed`` because nothing in the repository verified it.
* ``states``, ``districts`` and ``blocks`` gain ``is_active`` and ``sort_order``
  (the public endpoints return active rows only, in a stable order).
* External identities get explicit namespaces: ``lgd_code`` on states, districts
  and blocks, and ``census_2011_code`` on states and districts. Census
  sub-districts are never stored as blocks.
* ``settings.key`` must match the registry naming form.
* The runtime role ``mokama_app`` loses INSERT, UPDATE, DELETE and TRUNCATE on
  the reference and settings tables. Writes happen only through the operator
  commands, which run on the migration or seed connection.

Downgrade never destroys information and never invents a translation. It
refuses (raising SQLSTATE 55000) if any row holds data the prior schema cannot
represent: a NULL translation, a review record, an inactive row, a non-zero
sort order or an external code. Restoring those would require a decision the
migration cannot make on an operator's behalf.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_reference_data_contract"
down_revision: str | None = "0004_schema_integrity"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Tables that carry Hindi and Odia names.
_LOCALISED: tuple[str, ...] = ("states", "districts", "blocks", "trades", "employer_categories")
#: Tables that gain ``is_active`` and ``sort_order`` (trades and categories already have them).
_CATALOGUE: tuple[str, ...] = ("states", "districts", "blocks")
#: External identity columns per table (namespaced; never shared).
_EXTERNAL: dict[str, tuple[str, ...]] = {
    "states": ("lgd_code", "census_2011_code"),
    "districts": ("lgd_code", "census_2011_code"),
    "blocks": ("lgd_code",),
}
#: Everything the runtime role may only read.
_READ_ONLY_FOR_RUNTIME: tuple[str, ...] = (*_LOCALISED, "settings")


def _check_name(table: str, lang: str) -> str:
    return f"ck_{table}_name_{lang}_review"


def upgrade() -> None:
    """Make translations honest, namespace external codes, and lock writes for runtime."""
    for table in _LOCALISED:
        op.alter_column(table, "name_hi", existing_type=sa.String(120), nullable=True)
        op.alter_column(table, "name_or", existing_type=sa.String(120), nullable=True)
        for lang in ("hi", "or"):
            op.add_column(
                table,
                sa.Column(
                    f"name_{lang}_review",
                    sa.String(16),
                    nullable=False,
                    server_default="missing",
                ),
            )
            # Existing text was never verified by a reviewer: unreviewed, not reviewed.
            op.execute(
                f"UPDATE public.{table} SET name_{lang}_review = 'unreviewed' "  # noqa: S608
                f"WHERE name_{lang} IS NOT NULL"
            )
            op.create_check_constraint(
                op.f(_check_name(table, lang)),
                table,
                f"(name_{lang} IS NULL AND name_{lang}_review = 'missing') "
                f"OR (name_{lang} IS NOT NULL AND name_{lang}_review IN ('unreviewed', 'reviewed') "
                f"AND btrim(name_{lang}) <> '')",
            )

    for table in _CATALOGUE:
        op.add_column(
            table,
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        )
        op.add_column(
            table,
            sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        )
        op.create_index(f"ix_{table}_active_sort", table, ["is_active", "sort_order"])

    for table, columns in _EXTERNAL.items():
        for column in columns:
            op.add_column(table, sa.Column(column, sa.String(16), nullable=True))
            op.create_unique_constraint(op.f(f"uq_{table}_{column}"), table, [column])
            op.create_check_constraint(
                op.f(f"ck_{table}_{column}_digits"), table, f"{column} ~ '^[0-9]+$'"
            )

    op.create_check_constraint(
        op.f("ck_settings_key_format"), "settings", "key ~ '^[A-Z][A-Z0-9_]*$'"
    )

    for table in _READ_ONLY_FOR_RUNTIME:
        op.execute(
            f"REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE public.{table} FROM mokama_app"
        )


def _would_lose_data(table: str) -> str:
    """SQL predicate that is TRUE for any row the prior schema cannot represent."""
    clauses = [
        "name_hi IS NULL",
        "name_or IS NULL",
        "name_hi_review = 'reviewed'",
        "name_or_review = 'reviewed'",
    ]
    if table in _CATALOGUE:
        # trades and employer_categories already had these columns in 0004.
        clauses += ["NOT is_active", "sort_order <> 0"]
    clauses += [f"{column} IS NOT NULL" for column in _EXTERNAL.get(table, ())]
    return " OR ".join(f"({clause})" for clause in clauses)


def _refuse_if_data_would_be_lost(table: str) -> str:
    """PL/pgSQL guard that raises (and rolls the downgrade back) instead of dropping data.

    Built by concatenation from module constants, never from input.
    """
    predicate = _would_lose_data(table)
    return (
        "DO $guard$ BEGIN "  # noqa: S608 - table names are module constants, never input
        "IF EXISTS (SELECT 1 FROM public." + table + " WHERE " + predicate + ") THEN "
        "RAISE EXCEPTION 'downgrade 0005 refused: public." + table + " holds translations, "
        "review records, activity flags, sort orders or external codes that the prior schema "
        "cannot represent' USING ERRCODE = '55000'; "
        "END IF; END $guard$;"
    )


def downgrade() -> None:
    """Restore the 0004 shape only when no information would be discarded."""
    for table in _LOCALISED:
        op.execute(_refuse_if_data_would_be_lost(table))

    for table in _READ_ONLY_FOR_RUNTIME:
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.{table} TO mokama_app")

    op.drop_constraint(op.f("ck_settings_key_format"), "settings", type_="check")

    for table, columns in _EXTERNAL.items():
        for column in columns:
            op.drop_constraint(op.f(f"ck_{table}_{column}_digits"), table, type_="check")
            op.drop_constraint(op.f(f"uq_{table}_{column}"), table, type_="unique")
            op.drop_column(table, column)

    for table in _CATALOGUE:
        op.drop_index(f"ix_{table}_active_sort", table_name=table)
        op.drop_column(table, "sort_order")
        op.drop_column(table, "is_active")

    for table in _LOCALISED:
        for lang in ("hi", "or"):
            op.drop_constraint(op.f(_check_name(table, lang)), table, type_="check")
            op.drop_column(table, f"name_{lang}_review")
        op.alter_column(table, "name_hi", existing_type=sa.String(120), nullable=False)
        op.alter_column(table, "name_or", existing_type=sa.String(120), nullable=False)
