# SPDX-License-Identifier: AGPL-3.0-or-later
"""Going out to eat (#57, ADR 0013): the ``dine_in`` mode, nominations, the Go out answer, and
what the answers said.

- ``event.decided_mode``, ``proposal.mode``, and ``feedback.mode`` accept ``dine_in``.
- ``event`` gains ``going_out`` (``out``, ``home``, ``tied``, or ``no_place``, or null), ``going_out_due_at``
  (the end of the wait to choose after a tie), ``going_out_by`` (who chose), and
  ``going_out_tied``.
- ``response`` gains ``going_out``: in, and answered Go out. Every answer so far is false.
- A new ``nomination`` table holds each member's place to go out to: a catalog item, a name with
  its cuisine, or Let Dinnerbell pick.

Catalog items keep their modes as JSON, so ``dine_in`` needs no change there.

SQLite changes a check constraint only by rebuilding the table. ``event`` is the parent of every
call's rows, ``proposal`` of its votes, so this refuses to run with foreign keys on, which would
cascade-delete them, as 0013 does. ``run_migrations`` turns them off. ``event`` and ``proposal``
are AUTOINCREMENT, and each keeps its high-water mark across the rebuild.

A downgrade refuses while any dine-in call, pick, feedback, or catalog item exists, rather than
change them: the old checks can't store them, and the old code can't read the item. Production
never downgrades; it rolls back by restoring the backup taken before the upgrade (docs/setup.md, "Roll back").

Revision ID: 0049_going_out
Revises: 0048_memory_fact_by_member
Create Date: 2026-12-04
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from dinnerbell.db.types import UTCDateTime

revision: str = "0049_going_out"
down_revision: str | None = "0048_memory_fact_by_member"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FOREIGN_KEYS_ON = (
    "Rebuilding the event and proposal tables with foreign keys on would delete every call's responses, "
    "proposals, votes, assignments, and outbox rows. Run migrations with `dinnerbell migrate`, which turns them off."
)
DINE_IN_LEFT = (
    "This database has {count} dine-in call(s), pick(s), feedback row(s), or catalog item(s), which {revision} "
    "can't store or read. "
    "Restore the backup taken before the upgrade instead."
)
WITH_DINE_IN = "('cook', 'pickup', 'delivery', 'dine_in')"
WITHOUT_DINE_IN = "('cook', 'pickup', 'delivery')"
AUTOINCREMENT = ("event", "proposal")


def _require_foreign_keys_off() -> None:
    if op.get_bind().exec_driver_sql("PRAGMA foreign_keys").scalar():
        raise RuntimeError(FOREIGN_KEYS_ON)


def _sequence(table: str) -> int | None:
    found = op.get_bind().exec_driver_sql("SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)).scalar()
    return None if found is None else int(found)


def _restore_sequence(table: str, before: int | None) -> None:
    """A rebuild reseeds the sequence from the largest ID left. Keep the old mark when it's
    higher, so a deleted call's or pick's ID never comes back."""
    if before is None:
        return
    now = _sequence(table)
    if now is None:
        op.get_bind().exec_driver_sql("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table, before))
    elif now < before:
        op.get_bind().exec_driver_sql("UPDATE sqlite_sequence SET seq = ? WHERE name = ?", (before, table))


def _mode_checks(modes: str) -> None:
    for table, column, nullable in (
        ("event", "decided_mode", True),
        ("proposal", "mode", False),
        ("feedback", "mode", True),
    ):
        before = _sequence(table)
        kwargs = {"sqlite_autoincrement": True} if table in AUTOINCREMENT else {}
        check = f"{column} IS NULL OR {column} IN {modes}" if nullable else f"{column} IN {modes}"
        with op.batch_alter_table(table, recreate="always", table_kwargs=kwargs) as batch_op:
            batch_op.drop_constraint("mode", type_="check")
            batch_op.create_check_constraint("mode", check)
        _restore_sequence(table, before)


def upgrade() -> None:
    _require_foreign_keys_off()
    _mode_checks(WITH_DINE_IN)
    before = _sequence("event")
    with op.batch_alter_table("event", recreate="always", table_kwargs={"sqlite_autoincrement": True}) as batch_op:
        batch_op.add_column(sa.Column("going_out", sa.String(length=8), nullable=True))
        batch_op.add_column(sa.Column("going_out_due_at", UTCDateTime(), nullable=True))
        batch_op.add_column(sa.Column("going_out_by", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("going_out_tied", sa.Boolean(), server_default=sa.false(), nullable=False))
        batch_op.create_check_constraint(
            "going_out", "going_out IS NULL OR going_out IN ('out', 'home', 'tied', 'no_place')"
        )
    _restore_sequence("event", before)
    op.add_column("response", sa.Column("going_out", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.create_table(
        "nomination",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("household_id", sa.Integer(), nullable=False),
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column("member_id", sa.Integer(), nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=True),
        sa.Column("free_text", sa.String(length=100), nullable=True),
        sa.Column("free_cuisine_id", sa.Integer(), nullable=True),
        sa.Column("dinnerbell_picks", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "(dinnerbell_picks AND item_id IS NULL AND free_text IS NULL) OR "
            "(NOT dinnerbell_picks AND ((item_id IS NULL) <> (free_text IS NULL)))",
            name=op.f("ck_nomination_one_target"),
        ),
        sa.ForeignKeyConstraint(
            ["event_id"], ["event.id"], name=op.f("fk_nomination_event_id_event"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["free_cuisine_id"], ["tag.id"], name=op.f("fk_nomination_free_cuisine_id_tag"), ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["household_id"], ["household.id"], name=op.f("fk_nomination_household_id_household"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["item_id"], ["catalog_item.id"], name=op.f("fk_nomination_item_id_catalog_item"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["member_id"], ["member.id"], name=op.f("fk_nomination_member_id_member"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_nomination")),
        sqlite_autoincrement=True,
    )
    op.create_index(op.f("ix_nomination_event_id"), "nomination", ["event_id"], unique=False)


def downgrade() -> None:
    _require_foreign_keys_off()
    bind = op.get_bind()
    left = sum(
        int(bind.exec_driver_sql(sql).scalar() or 0)
        for sql in (
            "SELECT count(*) FROM event WHERE decided_mode = 'dine_in'",
            "SELECT count(*) FROM proposal WHERE mode = 'dine_in'",
            "SELECT count(*) FROM feedback WHERE mode = 'dine_in'",
            # The old code can't read a catalog item that can be had dine-in, so every catalog load would fail.
            "SELECT count(*) FROM catalog_item WHERE modes LIKE '%dine_in%'",
        )
    )
    if left:
        raise RuntimeError(DINE_IN_LEFT.format(count=left, revision=down_revision))
    op.drop_index(op.f("ix_nomination_event_id"), table_name="nomination")
    op.drop_table("nomination")
    op.execute("ALTER TABLE response DROP COLUMN going_out")  # in place: nothing refers to it
    before = _sequence("event")
    with op.batch_alter_table("event", recreate="always", table_kwargs={"sqlite_autoincrement": True}) as batch_op:
        batch_op.drop_constraint("going_out", type_="check")
        batch_op.drop_column("going_out_tied")
        batch_op.drop_column("going_out_by")
        batch_op.drop_column("going_out_due_at")
        batch_op.drop_column("going_out")
    _restore_sequence("event", before)
    _mode_checks(WITHOUT_DINE_IN)
