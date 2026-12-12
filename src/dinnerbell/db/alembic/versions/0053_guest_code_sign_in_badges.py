# SPDX-License-Identifier: AGPL-3.0-or-later
"""Guests who sign in with a code earn their badges (#440): ``member.signed_in_with_code_at``.

A guest earns badges once they're linked to Slack or have signed in with a code. Sessions expire
and can be signed out, so the first code sign-in is recorded here, and nothing clears it. Null
for everyone at first: until this release, no guest could sign in with a code. A guest who did
on a build from before this revision gets the badges their counts reach, quietly, at their next
code sign-in. ``member.code_signed_in_at`` can't serve: it changes at every sign-in, and a member
has it too.

SQLite adds the column in place, so nothing is rebuilt. A downgrade rebuilds ``member`` in batch
mode, as 0042's does, dropping the column; ``member`` has no AUTOINCREMENT to keep. Badges awarded
since stay, and a guest without Slack earns no new ones.

Revision ID: 0053_guest_code_sign_in_badges
Revises: 0052_memory_fact_asked_to_keep
Create Date: 2026-12-12
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0053_guest_code_sign_in_badges"
down_revision: str | None = "0052_memory_fact_asked_to_keep"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("member", sa.Column("signed_in_with_code_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("member") as batch_op:
        batch_op.drop_column("signed_in_with_code_at")
