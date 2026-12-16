# SPDX-License-Identifier: AGPL-3.0-or-later
"""More of each Open-Meteo answer, for the assistant's weather tool (#474): ``local_weather``'s
``feels_like_c``, ``humidity_percent``, ``precipitation_mm``, and ``forecast``.

The first three are the current conditions beside the code, temperature, and wind; ``forecast``
is today's and tomorrow's summaries and hours, as JSON that ``domain.weather.forecast_from_json``
checks on every read. All are null at first: the next refresh, within 3 hours, fills them in.

SQLite adds the columns in place, so nothing is rebuilt. A downgrade rebuilds ``local_weather``
in batch mode, dropping them; the setting and the last answer's code, temperature, and wind stay.

Revision ID: 0054_local_weather_forecast
Revises: 0053_guest_code_sign_in_badges
Create Date: 2026-12-16
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0054_local_weather_forecast"
down_revision: str | None = "0053_guest_code_sign_in_badges"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = ("feels_like_c", "humidity_percent", "precipitation_mm")


def upgrade() -> None:
    for name in COLUMNS:
        op.add_column("local_weather", sa.Column(name, sa.Float(), nullable=True))
    op.add_column("local_weather", sa.Column("forecast", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("local_weather") as batch_op:
        batch_op.drop_column("forecast")
        for name in reversed(COLUMNS):
            batch_op.drop_column(name)
