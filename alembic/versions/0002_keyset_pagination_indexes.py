"""Indexes for keyset pagination and the flagged-transactions feed

Indexes are built CONCURRENTLY so the migration does not block writes on a large, live table.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_transactions_occurred_at_id",
            "transactions",
            ["occurred_at", "id"],
            postgresql_concurrently=True,
            if_not_exists=True,
        )
        op.create_index(
            "ix_transactions_flagged_occurred_at_id",
            "transactions",
            ["occurred_at", "id"],
            postgresql_where=sa.text("is_flagged"),
            postgresql_concurrently=True,
            if_not_exists=True,
        )
        op.drop_index(
            "ix_transactions_occurred_at",
            table_name="transactions",
            postgresql_concurrently=True,
            if_exists=True,
        )
        op.drop_index(
            "ix_transactions_is_flagged",
            table_name="transactions",
            postgresql_concurrently=True,
            if_exists=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_transactions_is_flagged",
            "transactions",
            ["is_flagged"],
            postgresql_concurrently=True,
            if_not_exists=True,
        )
        op.create_index(
            "ix_transactions_occurred_at",
            "transactions",
            ["occurred_at"],
            postgresql_concurrently=True,
            if_not_exists=True,
        )
        op.drop_index(
            "ix_transactions_flagged_occurred_at_id",
            table_name="transactions",
            postgresql_concurrently=True,
            if_exists=True,
        )
        op.drop_index(
            "ix_transactions_occurred_at_id",
            table_name="transactions",
            postgresql_concurrently=True,
            if_exists=True,
        )
