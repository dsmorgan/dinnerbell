# SPDX-License-Identifier: AGPL-3.0-or-later
"""The assistant saves a note when a member asks (#434, spec 6.14 **Memory**):
``assistant_memory_fact.asked_to_keep``.

While Memory is on, the assistant can save a note to the speaking member's own record during a
message, when they ask it to remember something. Such a note is marked ``asked_to_keep``: the
20-fact limit never pushes it out, but a later rollup may replace it, so a reworded near-copy
becomes one note, not two. Every fact that exists already came from a rollup or the member's own
edit, so the column starts false.

SQLite adds the column in place, so nothing is rebuilt. A downgrade drops it by rebuilding the
table, which nothing references; the saved notes stay, as ordinary facts a rollup may replace or
push out. The rebuild keeps AUTOINCREMENT and its high-water mark, as 0051 does for drafts, so an
old page's **Remove** can never reach a newer fact.

Revision ID: 0052_memory_fact_asked_to_keep
Revises: 0051_assistant_going_out
Create Date: 2026-12-12
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0052_memory_fact_asked_to_keep"
down_revision: str | None = "0051_assistant_going_out"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "assistant_memory_fact",
        sa.Column("asked_to_keep", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def _sequence() -> int:
    """``assistant_memory_fact``'s AUTOINCREMENT high-water mark: the largest ID it ever gave out."""
    found = (
        op.get_bind().exec_driver_sql("SELECT seq FROM sqlite_sequence WHERE name = 'assistant_memory_fact'").scalar()
    )
    return int(found or 0)


def _restore_sequence(before: int) -> None:
    bind = op.get_bind()
    if before <= _sequence():
        return
    if bind.exec_driver_sql("SELECT count(*) FROM sqlite_sequence WHERE name = 'assistant_memory_fact'").scalar():
        bind.exec_driver_sql("UPDATE sqlite_sequence SET seq = ? WHERE name = 'assistant_memory_fact'", (before,))
    else:
        bind.exec_driver_sql("INSERT INTO sqlite_sequence (name, seq) VALUES ('assistant_memory_fact', ?)", (before,))


def downgrade() -> None:
    before = _sequence()
    with op.batch_alter_table(
        "assistant_memory_fact", recreate="always", table_kwargs={"sqlite_autoincrement": True}
    ) as batch_op:
        batch_op.drop_column("asked_to_keep")
    _restore_sequence(before)
