# SPDX-License-Identifier: AGPL-3.0-or-later
"""Members edit their own memory facts (#380, spec 6.14 **Memory**):
``assistant_memory_fact.by_member``.

A member can now edit a fact's text, kind, and expiry on the Assistant page. An edited fact is
marked ``by_member``, so a later rollup never replaces it with its own wording or drops it past
the 20-fact limit; it can still remove it, citing a message of the member's that mentions it. Every fact
that exists already came from a rollup, so the column starts false.

SQLite adds the column in place, so nothing is rebuilt. A downgrade drops it in batch mode; the
edited facts stay, as ordinary facts a rollup may replace.

Revision ID: 0048_memory_fact_by_member
Revises: 0047_assistant_memory
Create Date: 2026-11-29
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0048_memory_fact_by_member"
down_revision: str | None = "0047_assistant_memory"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "assistant_memory_fact", sa.Column("by_member", sa.Boolean(), server_default=sa.false(), nullable=False)
    )


def downgrade() -> None:
    with op.batch_alter_table("assistant_memory_fact") as batch_op:
        batch_op.drop_column("by_member")
