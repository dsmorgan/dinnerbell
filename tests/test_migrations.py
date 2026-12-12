# SPDX-License-Identifier: AGPL-3.0-or-later
"""Alembic migrations: fresh databases, reruns, unknown revisions, and model drift."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from dinnerbell.config import Settings
from dinnerbell.db.engine import create_sync_engine
from dinnerbell.db.migrate import SchemaTooNewError, head_revision, run_migrations
from dinnerbell.db.models import Base

M0_TABLES = {"household", "member", "session", "audit"}
M1_TABLES = {"tag", "catalog_item", "catalog_item_tag", "catalog_item_cook", "preference", "meal_log"}
M2_TABLES = {"event", "response", "suggestion", "proposal", "vote", "assignment", "outbox"}
M3_TABLES = {"feedback", "invitation"}
M4_TABLES = {"contribution", "badge_award", "slack_badge_file", "slack_badge_composite"}
M7_TABLES = {"stance_edit"}
M6_TABLES = {"assistant_usage", "assistant_conversation"}
M6_DRAFT_TABLES = {"assistant_draft"}
SHUFFLE_TABLES = {"shown_place"}
CODE_TABLES = {"sign_in_code"}
PUSH_TABLES = {"push_subscription", "push_queue"}
WEATHER_TABLES = {"local_weather"}
MEMORY_TABLES = {"assistant_memory_fact"}
GOING_OUT_TABLES = {"nomination"}


def test_migrates_an_empty_database(settings: Settings) -> None:
    assert not settings.database_path.exists()
    run_migrations(settings.sync_database_url, settings.database_path)
    engine = create_engine(settings.sync_database_url)
    try:
        inspector = inspect(engine)
        everything = M0_TABLES | M1_TABLES | M2_TABLES | M3_TABLES | M4_TABLES | M6_TABLES | M6_DRAFT_TABLES | M7_TABLES
        everything |= SHUFFLE_TABLES | CODE_TABLES | PUSH_TABLES | WEATHER_TABLES | MEMORY_TABLES | GOING_OUT_TABLES
        assert set(inspector.get_table_names()) == everything | {"alembic_version"}
        for table in everything - {"household"}:
            assert "household_id" in {c["name"] for c in inspector.get_columns(table)}, table
        member_columns = {c["name"] for c in inspector.get_columns("member")}
        assert {"feedback_reminder", "mute_dm_reminders", "oidc_subject", "slack_user_id"} <= member_columns
        assert {"dietary_needs", "join_refused"} <= member_columns
        with engine.connect() as connection:
            assert MigrationContext.configure(connection).get_current_heads() == (head_revision(),)
    finally:
        engine.dispose()


def test_rerun_is_a_no_op(migrated: Settings) -> None:
    run_migrations(migrated.sync_database_url, migrated.database_path)


def test_pragmas_are_applied(migrated: Settings) -> None:
    engine = create_sync_engine(migrated.sync_database_url)
    try:
        with engine.connect() as connection:
            assert connection.execute(text("PRAGMA journal_mode")).scalar() == "wal"
            assert connection.execute(text("PRAGMA foreign_keys")).scalar() == 1
    finally:
        engine.dispose()


def test_refuses_unknown_newer_revision(migrated: Settings) -> None:
    engine = create_engine(migrated.sync_database_url)
    try:
        with engine.begin() as connection:
            connection.execute(text("UPDATE alembic_version SET version_num = '9999_from_the_future'"))
    finally:
        engine.dispose()
    with pytest.raises(SchemaTooNewError, match="9999_from_the_future"):
        run_migrations(migrated.sync_database_url, migrated.database_path)


def test_models_match_migrations(migrated: Settings) -> None:
    engine = create_engine(migrated.sync_database_url)
    try:
        with engine.connect() as connection:
            context = MigrationContext.configure(connection, opts={"compare_type": True})
            assert compare_metadata(context, Base.metadata) == []
    finally:
        engine.dispose()


def test_creates_missing_data_directory(tmp_path: Path) -> None:
    from tests.conftest import make_settings

    settings = make_settings(tmp_path, database_url=f"sqlite:///{tmp_path}/nested/dir/db.sqlite")
    run_migrations(settings.sync_database_url, settings.database_path)
    assert settings.database_path.exists()


def test_downgrade_then_upgrade(migrated: Settings) -> None:
    from alembic import command

    from dinnerbell.db.migrate import _alembic_config, migration_engine

    engine = migration_engine(migrated.sync_database_url)
    try:
        with engine.begin() as connection:
            command.downgrade(_alembic_config(connection), "base")
        assert set(inspect(engine).get_table_names()) == {"alembic_version"}
    finally:
        engine.dispose()
    run_migrations(migrated.sync_database_url, migrated.database_path)


def test_database_errors_hide_bound_parameters(migrated: Settings) -> None:
    """SEC-5: an SQL error message must not carry the email or token it was called with."""
    import asyncio

    from sqlalchemy.exc import OperationalError

    from dinnerbell.db.engine import create_app_engine

    statement = text("SELECT * FROM no_such_table WHERE email = :email")
    engine = create_sync_engine(migrated.sync_database_url)
    try:
        with engine.connect() as connection, pytest.raises(OperationalError) as caught:
            connection.execute(statement, {"email": "leak@example.com"})
    finally:
        engine.dispose()
    assert "leak@example.com" not in str(caught.value)

    async def run_async() -> str:
        async_engine = create_app_engine(migrated.async_database_url)
        try:
            async with async_engine.connect() as connection:
                await connection.execute(statement, {"email": "leak@example.com"})
        except OperationalError as exc:
            return str(exc)
        finally:
            await async_engine.dispose()
        return ""

    message = asyncio.run(run_async())
    assert "no_such_table" in message
    assert "leak@example.com" not in message


def _upgrade_to(settings: Settings, revision: str) -> None:
    """Upgrade as ``run_migrations`` does, with foreign keys off, but only to ``revision``."""
    from alembic import command

    from dinnerbell.db.migrate import _alembic_config, migration_engine

    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    engine = migration_engine(settings.sync_database_url)
    try:
        with engine.begin() as connection:
            command.upgrade(_alembic_config(connection), revision)
    finally:
        engine.dispose()


def _downgrade_to(settings: Settings, revision: str) -> None:
    """Downgrade with foreign keys off, so a batch rebuild can't cascade, and check every
    reference before committing (#36)."""
    from alembic import command

    from dinnerbell.db.migrate import _alembic_config, migrating, migration_engine

    engine = migration_engine(settings.sync_database_url)
    try:
        with migrating(engine) as connection:
            command.downgrade(_alembic_config(connection), revision)
    finally:
        engine.dispose()


def test_meal_log_event_has_no_foreign_key_until_m2(settings: Settings) -> None:
    _upgrade_to(settings, "0002_catalog")
    engine = create_engine(settings.sync_database_url)
    try:
        inspector = inspect(engine)
        assert not set(inspector.get_table_names()) & M2_TABLES
        event = next(c for c in inspector.get_columns("meal_log") if c["name"] == "event_id")
        assert event["nullable"]
        assert all("event_id" not in fk["constrained_columns"] for fk in inspector.get_foreign_keys("meal_log"))
    finally:
        engine.dispose()


def test_m2_links_meal_log_to_event_once(migrated: Settings) -> None:
    engine = create_engine(migrated.sync_database_url)
    try:
        inspector = inspect(engine)
        fks = [fk for fk in inspector.get_foreign_keys("meal_log") if fk["constrained_columns"] == ["event_id"]]
        assert [(fk["referred_table"], fk["options"].get("ondelete")) for fk in fks] == [("event", "SET NULL")]
        assert {"column_names": ["event_id"], "name": "uq_meal_log_event_id"} in [
            {"column_names": u["column_names"], "name": u["name"]} for u in inspector.get_unique_constraints("meal_log")
        ]
        calls = next(i for i in inspector.get_indexes("event") if i["name"] == "uq_event_call_per_slot")
        assert calls["unique"] and calls["column_names"] == ["household_id", "slot", "date"]
    finally:
        engine.dispose()


EVENT_INSERT = (
    "INSERT INTO event (household_id, kind, slot, date, state, run, version, opens_at, respond_deadline, "
    "reminder_minutes, vote_minutes, created_at, updated_at) VALUES (1, :kind, 'dinner', '2026-10-22', "
    "'collecting', 1, 1, :t, :t, 15, 45, :t, :t)"
)
OFFER_INSERT = (
    "INSERT INTO event (household_id, kind, slot, date, state, run, version, opens_at, respond_deadline, "
    "reminder_minutes, vote_minutes, capacity, created_at, updated_at) VALUES (1, 'offer', 'dinner', "
    "'2026-10-22', 'collecting', 1, 1, :t, :t, 0, 0, :capacity, :t, :t)"
)
STAMP = "2026-10-22 00:00:00"


def test_one_call_per_household_slot_and_date(migrated: Settings) -> None:
    from sqlalchemy.exc import IntegrityError

    engine = create_sync_engine(migrated.sync_database_url)
    try:
        with engine.begin() as c:
            c.execute(
                text("INSERT INTO household (name, timezone, settings, created_at) VALUES ('H', 'UTC', '{}', :t)"),
                {"t": STAMP},
            )
            c.execute(text(EVENT_INSERT), {"kind": "call", "t": STAMP})
            c.execute(text(OFFER_INSERT), {"capacity": 3, "t": STAMP})  # offers don't count
        with pytest.raises(IntegrityError, match="UNIQUE"), engine.begin() as c:
            c.execute(text(EVENT_INSERT), {"kind": "call", "t": STAMP})
    finally:
        engine.dispose()


def test_upgrade_backfills_schedule_and_downgrade_removes_it(settings: Settings) -> None:
    import json

    _upgrade_to(settings, "0002_catalog")
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            c.execute(
                text(
                    "INSERT INTO household (name, timezone, settings, created_at) VALUES "
                    "('Home', 'UTC', '{\"variety_window_days\": 9}', :t), "
                    "('Custom', 'UTC', '{\"proposal_count\": 5}', :t)"
                ),
                {"t": STAMP},
            )
        run_migrations(settings.sync_database_url, settings.database_path)
        with engine.connect() as c:
            stored = [json.loads(row[0]) for row in c.execute(text("SELECT settings FROM household ORDER BY id"))]
        assert stored[0]["variety_window_days"] == 9
        assert stored[0]["slots"]["dinner"]["call_time"] == "15:00"
        assert stored[0]["slots"]["lunch"]["enabled"] is False
        assert stored[0]["ranking_weights"]["cuisine_variety"] == 3.0
        assert stored[0]["proposal_count"] == 3
        assert stored[1]["proposal_count"] == 5  # an existing value is kept
        with engine.begin() as c:
            c.execute(text(EVENT_INSERT), {"kind": "call", "t": STAMP})
            item = c.execute(
                text(
                    "INSERT INTO catalog_item (household_id, kind, name, name_key, modes, active, created_at, "
                    "updated_at) VALUES (1, 'restaurant', 'X', 'x', '[\"pickup\"]', 1, :t, :t) RETURNING id"
                ),
                {"t": STAMP},
            ).scalar_one()
            c.execute(
                text(
                    "INSERT INTO meal_log (household_id, date, slot, item_id, cuisine_tags, participants, event_id, "
                    "created_at, updated_at) VALUES (1, '2026-10-22', 'dinner', :i, '[]', '[]', 1, :t, :t)"
                ),
                {"i": item, "t": STAMP},
            )
    finally:
        engine.dispose()
    _downgrade_to(settings, "0002_catalog")
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            stored = [json.loads(row[0]) for row in c.execute(text("SELECT settings FROM household ORDER BY id"))]
            meals = c.execute(text("SELECT event_id FROM meal_log")).all()
        assert stored == [{"variety_window_days": 9}, {}]
        assert meals == [(None,)]  # the meal stays; its link to the dropped event doesn't
        assert not set(inspect(engine).get_table_names()) & M2_TABLES
    finally:
        engine.dispose()
    run_migrations(settings.sync_database_url, settings.database_path)


def test_upgrade_backfills_variety_window(settings: Settings) -> None:
    import json

    from alembic import command

    from dinnerbell.db.migrate import _alembic_config

    settings.database_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as connection:
            command.upgrade(_alembic_config(connection), "0001_initial")
            connection.execute(
                text(
                    "INSERT INTO household (name, timezone, settings, created_at) "
                    "VALUES ('Home', 'UTC', '{\"slack\": 1}', '2026-10-22 00:00:00'),"
                    " ('Other', 'UTC', '{\"variety_window_days\": 10}', '2026-10-22 00:00:00')"
                )
            )
            command.upgrade(_alembic_config(connection), "0002_catalog")
        with engine.connect() as connection:
            stored = [
                json.loads(row[0]) for row in connection.execute(text("SELECT settings FROM household ORDER BY id"))
            ]
        assert stored == [{"slack": 1, "variety_window_days": 7}, {"variety_window_days": 10}]
        with engine.begin() as connection:
            command.downgrade(_alembic_config(connection), "0001_initial")
        with engine.connect() as connection:
            stored = [
                json.loads(row[0]) for row in connection.execute(text("SELECT settings FROM household ORDER BY id"))
            ]
        assert stored == [{"slack": 1}, {}]
    finally:
        engine.dispose()


def test_migrations_run_without_cascades_and_refuse_dangling_references(settings: Settings) -> None:
    """Migrations run with foreign keys off, so a batch rebuild can't cascade-delete rows, then
    check every reference and roll back if any is broken. Regression: a dangling event_id made
    0003's rebuild of meal_log fail with a raw integrity error."""
    from dinnerbell.db.migrate import IntegrityCheckFailed

    _upgrade_to(settings, "0002_catalog")
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            c.execute(
                text("INSERT INTO household (name, timezone, settings, created_at) VALUES ('H', 'UTC', '{}', :t)"),
                {"t": STAMP},
            )
            c.execute(
                text(
                    "INSERT INTO catalog_item (household_id, kind, name, name_key, modes, active, created_at, "
                    "updated_at) VALUES (1, 'restaurant', 'X', 'x', '[\"pickup\"]', 1, :t, :t)"
                ),
                {"t": STAMP},
            )
            c.execute(
                text(
                    "INSERT INTO meal_log (household_id, date, slot, item_id, cuisine_tags, participants, event_id, "
                    "created_at, updated_at) VALUES (1, '2026-10-22', 'dinner', 1, '[]', '[]', 999, :t, :t)"
                ),
                {"t": STAMP},
            )
        with pytest.raises(IntegrityCheckFailed, match="meal_log"):
            run_migrations(settings.sync_database_url, settings.database_path)
        with engine.connect() as c:
            assert MigrationContext.configure(c).get_current_heads() == ("0002_catalog",)  # rolled back
            assert c.execute(text("SELECT event_id FROM meal_log")).all() == [(999,)]
            assert c.execute(text("PRAGMA foreign_keys")).scalar() == 1  # app connections keep them on
            # Regression: pysqlite committed each CREATE TABLE as it ran, so the refused upgrade
            # left 0003's tables behind and the next start failed with "table event already exists".
            tables = {row[0] for row in c.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))}
            assert tables == M0_TABLES | M1_TABLES | {"alembic_version"}
        with engine.begin() as c:
            c.execute(text("UPDATE meal_log SET event_id = NULL"))
        run_migrations(settings.sync_database_url, settings.database_path)  # fixed: now it upgrades
        with engine.connect() as c:
            assert MigrationContext.configure(c).get_current_heads() == (head_revision(),)
    finally:
        engine.dispose()


def test_0006_adds_who_called_a_call_off_and_downgrade_removes_it(settings: Settings) -> None:
    _upgrade_to(settings, "0005_event_locked_by")
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            c.execute(
                text("INSERT INTO household (name, timezone, settings, created_at) VALUES ('H', 'UTC', '{}', :t)"),
                {"t": STAMP},
            )
            c.execute(text(EVENT_INSERT), {"kind": "call", "t": STAMP})
        run_migrations(settings.sync_database_url, settings.database_path)
        columns = {c["name"]: c for c in inspect(engine).get_columns("event")}
        assert columns["ended_by"]["nullable"] and columns["end_note"]["nullable"]
        fks = [fk for fk in inspect(engine).get_foreign_keys("event") if fk["constrained_columns"] == ["ended_by"]]
        assert [(fk["referred_table"], fk["options"].get("ondelete")) for fk in fks] == [("member", "SET NULL")]
        with engine.begin() as c:
            assert c.execute(text("SELECT ended_by, end_note FROM event")).all() == [(None, None)]  # existing rows
            c.execute(
                text(
                    "INSERT INTO member (household_id, display_name, email, role, can_cook, can_pickup, can_order, "
                    "mute_dm_reminders, feedback_reminder, active, slack_link_locked, created_at, updated_at) "
                    "VALUES (1, 'Sam', 'sam@example.com', 'member', 0, 0, 0, 0, 0, 1, 0, :t, :t)"
                ),
                {"t": STAMP},
            )
            c.execute(text("UPDATE event SET state = 'cancelled', ended_by = 1, end_note = 'Snow day'"))
    finally:
        engine.dispose()
    _downgrade_to(settings, "0005_event_locked_by")
    engine = create_sync_engine(settings.sync_database_url)
    try:
        assert not {"ended_by", "end_note"} & {c["name"] for c in inspect(engine).get_columns("event")}
        with engine.connect() as c:
            assert c.execute(text("SELECT state FROM event")).all() == [("cancelled",)]  # the call itself stays
    finally:
        engine.dispose()
    run_migrations(settings.sync_database_url, settings.database_path)


# 0007: event IDs are never reused (#60) -------------------------------------------------------

EVENT_CHILDREN = ("response", "suggestion", "proposal", "vote", "assignment", "outbox", "meal_log")
CALL_ROWS = [
    "INSERT INTO household (id, name, timezone, settings, created_at) VALUES (1, 'H', 'UTC', '{}', :t)",
    "INSERT INTO member (id, household_id, display_name, email, role, can_cook, can_pickup, can_order, "
    "mute_dm_reminders, feedback_reminder, active, slack_link_locked, created_at, updated_at) "
    "VALUES (1, 1, 'Sam', 'sam@example.com', 'admin', 1, 0, 0, 0, 0, 1, 0, :t, :t)",
    "INSERT INTO catalog_item (id, household_id, kind, name, name_key, modes, active, created_at, updated_at) "
    "VALUES (1, 1, 'restaurant', 'X', 'x', '[\"pickup\"]', 1, :t, :t)",
    "INSERT INTO event (id, household_id, kind, slot, date, state, run, version, opens_at, respond_deadline, "
    "reminder_minutes, vote_minutes, created_by, coordinator_id, decided_item_id, decided_mode, created_at, "
    "updated_at) VALUES (1, 1, 'call', 'dinner', '2026-10-21', 'done', 1, 3, :t, :t, 15, 45, 1, 1, 1, 'pickup', "
    ":t, :t)",
    "INSERT INTO event (id, household_id, kind, slot, date, state, run, version, opens_at, respond_deadline, "
    "reminder_minutes, vote_minutes, created_at, updated_at) "
    "VALUES (2, 1, 'call', 'dinner', '2026-10-22', 'voting', 2, 1, :t, :t, 15, 45, :t, :t)",
    "INSERT INTO response (household_id, event_id, member_id, status, guests, guest_needs, offers_cook, "
    "offers_pickup, offers_order, maybe_at_deadline, responded_at, updated_at) "
    "VALUES (1, 2, 1, 'in', 1, '[]', 0, 1, 0, 0, :t, :t), (1, 1, 1, 'in', 0, '[]', 0, 0, 0, 0, :t, :t)",
    "INSERT INTO suggestion (household_id, event_id, member_id, free_text, created_at) VALUES (1, 2, 1, 'Soup', :t)",
    "INSERT INTO proposal (id, household_id, event_id, item_id, mode, rank, reasons, source, created_at) "
    "VALUES (1, 1, 2, 1, 'pickup', 1, '[]', 'system', :t)",
    "INSERT INTO vote (household_id, event_id, proposal_id, member_id, created_at) VALUES (1, 2, 1, 1, :t)",
    "INSERT INTO assignment (household_id, event_id, member_id, role, created_at) VALUES (1, 1, 1, 'pickup', :t)",
    "INSERT INTO outbox (household_id, event_id, kind, payload, idempotency_key, message_key, created_at, "
    "updated_at, available_at, attempts, delivered_at, ref_channel, ref_message) VALUES "
    "(1, 2, 'call_opened', '{}', 'event:2:run2:call_opened', 'event:2:run2:call', :t, :t, :t, 1, :t, 'C1', '1.0'), "
    "(1, 2, 'call_updated', '{}', 'event:2:run2:call_updated:1', 'event:2:run2:call', :t, :t, :t, 0, NULL, NULL, "
    "NULL)",
    "INSERT INTO meal_log (household_id, date, slot, item_id, cuisine_tags, participants, event_id, created_at, "
    "updated_at) VALUES (1, '2026-10-21', 'dinner', 1, '[]', '[]', 1, :t, :t)",
]


def _populate_calls(settings: Settings) -> None:
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            for statement in CALL_ROWS:
                c.execute(text(statement), {"t": STAMP})
    finally:
        engine.dispose()


def _snapshot(settings: Settings) -> dict[str, object]:
    """Every row of ``event`` and the tables that refer to it, and the event table's indexes
    and constraints, for comparing across a rebuild."""
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            rows = {t: c.execute(text(f"SELECT * FROM {t} ORDER BY rowid")).all() for t in ("event", *EVENT_CHILDREN)}  # noqa: S608
            indexes = c.execute(
                text(
                    "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL "
                    "AND tbl_name NOT IN ('contribution', 'badge_award', 'slack_badge_file', 'slack_badge_composite', "
                    "'stance_edit', 'assistant_usage', 'assistant_conversation', 'assistant_draft', 'shown_place', "
                    "'push_subscription', 'push_queue', 'assistant_memory_fact', 'nomination') "
                    "ORDER BY name"
                )
            ).all()
            table = c.execute(text("SELECT sql FROM sqlite_master WHERE name = 'event'")).scalar_one()
            assert c.execute(text("PRAGMA foreign_key_check")).all() == []
    finally:
        engine.dispose()
    # The primary key moves inline (``id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT``); the rest stay.
    lines = (line.strip().rstrip(",") for line in table.splitlines())
    constraints = sorted(line for line in lines if "CONSTRAINT" in line and "PRIMARY KEY" not in line)
    return {"rows": rows, "indexes": indexes, "constraints": constraints}


def _table_lines(sql: str) -> list[str]:
    """A table's columns and constraints, in any order: a later rebuild, such as 0049's, can put
    them back in another order without changing the table."""
    return sorted(line.strip().rstrip(",") for line in sql.splitlines())


def _event_sql(settings: Settings) -> str:
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            sql: str = c.execute(text("SELECT sql FROM sqlite_master WHERE name = 'event'")).scalar_one()
    finally:
        engine.dispose()
    return sql


def test_0007_rebuilds_event_without_losing_a_row(settings: Settings) -> None:
    """Rebuilding ``event``, the parent of every call table, keeps every child row and every
    reference, up and down and up again, along with the event table's indexes (the one-call-per-
    slot partial index too) and constraints."""
    _upgrade_to(settings, "0006_event_ended_by")
    _populate_calls(settings)
    before = _snapshot(settings)
    assert all(before["rows"][t] for t in ("event", *EVENT_CHILDREN))  # type: ignore[index]
    assert "AUTOINCREMENT" not in _event_sql(settings)

    _upgrade_to(settings, "0007_event_autoincrement")  # later revisions add their own indexes
    assert "AUTOINCREMENT" in _event_sql(settings)
    assert _snapshot(settings) == before

    _downgrade_to(settings, "0006_event_ended_by")
    assert "AUTOINCREMENT" not in _event_sql(settings)
    assert _snapshot(settings) == before

    _upgrade_to(settings, "0007_event_autoincrement")  # later revisions add their own indexes
    assert _snapshot(settings) == before
    index = next(i for i in before["indexes"] if i[0] == "uq_event_call_per_slot")  # type: ignore[attr-defined]
    assert index[1].endswith("WHERE kind = 'call'")


def test_0007_never_reuses_an_event_id(settings: Settings, tmp_path: Path) -> None:
    """After the upgrade, deleting the newest event doesn't free its ID, on a database that
    already had events before migrating."""
    _upgrade_to(settings, "0006_event_ended_by")
    _populate_calls(settings)
    run_migrations(settings.sync_database_url, settings.database_path)
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            c.execute(text("DELETE FROM event WHERE id = 2"))
            c.execute(text(EVENT_INSERT), {"kind": "call", "t": STAMP})
            assert c.execute(text("SELECT max(id) FROM event")).scalar() == 3
            assert c.execute(text("SELECT count(*) FROM response WHERE event_id = 3")).scalar() == 0
    finally:
        engine.dispose()


def test_0007_refuses_to_run_with_foreign_keys_on(settings: Settings) -> None:
    """With foreign keys on, dropping the old event table would cascade, so 0007 refuses."""
    from alembic import command

    from dinnerbell.db.migrate import _alembic_config

    _upgrade_to(settings, "0006_event_ended_by")
    _populate_calls(settings)
    engine = create_sync_engine(settings.sync_database_url)  # the app's engine: foreign keys on
    try:
        with pytest.raises(RuntimeError, match="foreign keys on"), engine.begin() as connection:
            command.upgrade(_alembic_config(connection), "0007_event_autoincrement")
        with engine.connect() as c:
            assert c.execute(text("SELECT count(*) FROM response")).scalar() == 2
    finally:
        engine.dispose()


def test_0008_adds_feedback_that_goes_with_its_meal_and_downgrade_removes_it(settings: Settings) -> None:
    _upgrade_to(settings, "0007_event_autoincrement")
    engine = create_sync_engine(settings.sync_database_url)
    member = (
        "INSERT INTO member (household_id, display_name, email, role, can_cook, can_pickup, can_order, "
        "mute_dm_reminders, feedback_reminder, active, slack_link_locked, created_at, updated_at) "
        "VALUES (1, 'Sam', 'sam@example.com', 'member', 0, 0, 0, 0, 0, 1, 0, :t, :t)"
    )
    try:
        with engine.begin() as c:
            c.execute(
                text("INSERT INTO household (name, timezone, settings, created_at) VALUES ('H', 'UTC', '{}', :t)"),
                {"t": STAMP},
            )
            c.execute(text(member), {"t": STAMP})
            c.execute(
                text(
                    "INSERT INTO catalog_item (household_id, kind, name, name_key, modes, active, created_at, "
                    "updated_at) VALUES (1, 'restaurant', 'X', 'x', '[\"pickup\"]', 1, :t, :t)"
                ),
                {"t": STAMP},
            )
            c.execute(
                text(
                    "INSERT INTO meal_log (household_id, date, slot, item_id, cuisine_tags, participants, "
                    "created_at, updated_at) VALUES (1, '2026-10-22', 'dinner', 1, '[]', '[]', :t, :t)"
                ),
                {"t": STAMP},
            )
        _upgrade_to(settings, "0008_meal_feedback")  # 0020 replaces food and place with rating
        engine.dispose()  # a connection from before the table existed reads stale foreign key lists
        fks = {
            (fk["constrained_columns"][0], fk["referred_table"], fk["options"].get("ondelete"))
            for fk in inspect(engine).get_foreign_keys("feedback")
        }
        assert fks == {
            ("household_id", "household", "CASCADE"),
            ("meal_id", "meal_log", "CASCADE"),  # feedback goes with its meal
            ("member_id", "member", "CASCADE"),
            ("item_id", "catalog_item", "RESTRICT"),
            ("cook_member_id", "member", "SET NULL"),
        }
        insert = text(
            "INSERT INTO feedback (household_id, meal_id, member_id, food, place_issues, cook_thanks, item_id, "
            "item_name, item_kind, participants, created_at, updated_at) "
            "VALUES (1, 1, 1, :food, '[]', 0, 1, 'X', 'restaurant', '[]', :t, :t)"
        )
        with engine.begin() as c:
            c.execute(text("PRAGMA foreign_keys=ON"))
            c.execute(insert, {"food": "not_again", "t": STAMP})
        with pytest.raises(IntegrityError), engine.begin() as c:
            c.execute(insert, {"food": "loved", "t": STAMP})  # one per member per meal
        with pytest.raises(IntegrityError), engine.begin() as c:
            c.execute(text("UPDATE feedback SET food = 'meh'"))
        with engine.begin() as c:
            c.execute(text("PRAGMA foreign_keys=ON"))
            c.execute(text("DELETE FROM meal_log"))
            assert c.execute(text("SELECT count(*) FROM feedback")).scalar() == 0
    finally:
        engine.dispose()
    _downgrade_to(settings, "0007_event_autoincrement")
    engine = create_sync_engine(settings.sync_database_url)
    try:
        assert "feedback" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
    run_migrations(settings.sync_database_url, settings.database_path)


# 0009: meal IDs are never reused (#56) ---------------------------------------------------------

FEEDBACK_ROW = (
    "INSERT INTO feedback (household_id, meal_id, member_id, food, place_issues, cook_thanks, item_id, item_name, "
    "item_kind, participants, created_at, updated_at) VALUES (1, :meal, 1, 'loved', '[]', 0, 1, 'X', 'restaurant', "
    "'[]', :t, :t)"
)
MEAL_ROW = (
    "INSERT INTO meal_log (household_id, date, slot, item_id, cuisine_tags, participants, created_at, updated_at) "
    "VALUES (1, :day, 'lunch', 1, '[]', '[]', :t, :t)"
)


def _populate_meals(settings: Settings) -> None:
    """The calls of 0007's test, a second meal with no call, and feedback on both meals."""
    _populate_calls(settings)
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            c.execute(text(MEAL_ROW), {"day": "2026-10-22", "t": STAMP})
            for meal in (1, 2):
                c.execute(text(FEEDBACK_ROW), {"meal": meal, "t": STAMP})
    finally:
        engine.dispose()


def _meal_snapshot(settings: Settings) -> dict[str, object]:
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            rows = {t: c.execute(text(f"SELECT * FROM {t} ORDER BY rowid")).all() for t in ("meal_log", "feedback")}  # noqa: S608
            indexes = c.execute(
                text(
                    "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'meal_log' "
                    "AND sql IS NOT NULL ORDER BY name"
                )
            ).all()
            assert c.execute(text("PRAGMA foreign_key_check")).all() == []
    finally:
        engine.dispose()
    return {"rows": rows, "indexes": indexes}


def _meal_log_sql(settings: Settings) -> str:
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            sql: str = c.execute(text("SELECT sql FROM sqlite_master WHERE name = 'meal_log'")).scalar_one()
    finally:
        engine.dispose()
    return sql


def test_0009_rebuilds_meal_log_without_losing_a_row_or_its_feedback(settings: Settings) -> None:
    """Feedback cascades with its meal, so a rebuild with foreign keys on would empty it. Every
    meal and every feedback row survive, up, down, and up again, with meal_log's indexes."""
    _upgrade_to(settings, "0008_meal_feedback")
    _populate_meals(settings)
    before = _meal_snapshot(settings)
    assert [len(before["rows"][t]) for t in ("meal_log", "feedback")] == [2, 2]  # type: ignore[index]
    assert "AUTOINCREMENT" not in _meal_log_sql(settings)

    _upgrade_to(settings, "0009_meal_log_autoincrement")
    assert "AUTOINCREMENT" in _meal_log_sql(settings)
    assert _meal_snapshot(settings) == before

    _downgrade_to(settings, "0008_meal_feedback")
    assert "AUTOINCREMENT" not in _meal_log_sql(settings)
    assert _meal_snapshot(settings) == before

    _upgrade_to(settings, "0009_meal_log_autoincrement")
    assert _meal_snapshot(settings) == before
    assert _snapshot(settings)["rows"]["meal_log"] == before["rows"]["meal_log"]  # type: ignore[index]


def test_0009_never_reuses_a_meal_id(settings: Settings) -> None:
    """After the upgrade, deleting the newest meal doesn't free its ID, and deleting a meal
    still deletes its feedback."""
    _upgrade_to(settings, "0008_meal_feedback")
    _populate_meals(settings)
    run_migrations(settings.sync_database_url, settings.database_path)
    engine = create_sync_engine(settings.sync_database_url)  # foreign keys on, as the app runs
    try:
        with engine.begin() as c:
            c.execute(text("DELETE FROM meal_log WHERE id = 2"))
            assert c.execute(text("SELECT count(*) FROM feedback WHERE meal_id = 2")).scalar() == 0
            c.execute(text(MEAL_ROW), {"day": "2026-10-23", "t": STAMP})
            assert c.execute(text("SELECT max(id) FROM meal_log")).scalar() == 3
            c.execute(text("DELETE FROM meal_log"))
            c.execute(text(MEAL_ROW), {"day": "2026-10-24", "t": STAMP})
            assert c.execute(text("SELECT id FROM meal_log")).scalar() == 4
    finally:
        engine.dispose()


def test_0009_refuses_to_run_with_foreign_keys_on(settings: Settings) -> None:
    """With foreign keys on, dropping the old meal_log would delete all feedback, so 0009 refuses."""
    from alembic import command

    from dinnerbell.db.migrate import _alembic_config

    _upgrade_to(settings, "0008_meal_feedback")
    _populate_meals(settings)
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with pytest.raises(RuntimeError, match="foreign keys on"), engine.begin() as connection:
            command.upgrade(_alembic_config(connection), "0009_meal_log_autoincrement")
        with engine.connect() as c:
            assert c.execute(text("SELECT count(*) FROM feedback")).scalar() == 2
    finally:
        engine.dispose()


# 0010: offers' spare servings --------------------------------------------------------------------


def _event_foreign_keys(settings: Settings) -> list[object]:
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            # id and seq number the keys, and a rebuild may number them differently.
            return sorted(tuple(row)[2:] for row in c.execute(text("PRAGMA foreign_key_list(event)")).all())
    finally:
        engine.dispose()


def _without_capacity(snapshot: dict[str, object]) -> dict[str, object]:
    """``snapshot`` with event rows minus their last column, ``capacity``, which must be NULL."""
    rows = dict(snapshot["rows"])  # type: ignore[call-overload]
    assert all(row[-1] is None for row in rows["event"])
    rows["event"] = [tuple(row)[:-1] for row in rows["event"]]
    return {**snapshot, "rows": rows}


CAPACITY_CHECK = (
    "CONSTRAINT ck_event_capacity CHECK ((kind = 'call' AND capacity IS NULL) OR "
    "(kind = 'offer' AND capacity IS NOT NULL AND capacity BETWEEN 1 AND 20))"
)


def test_0010_rebuilds_event_without_losing_a_row(settings: Settings) -> None:
    """Up, down, and up again, every event and child row survives, with the event table's
    indexes, foreign keys, and constraints; the upgrade adds only the empty capacity column and
    its check."""
    _upgrade_to(settings, "0009_meal_log_autoincrement")
    _populate_calls(settings)
    before, fks = _snapshot(settings), _event_foreign_keys(settings)
    assert all(before["rows"][t] for t in ("event", *EVENT_CHILDREN))  # type: ignore[index]

    _upgrade_to(settings, "0010_offers")
    after = _without_capacity(_snapshot(settings))
    assert after["rows"] == before["rows"] and after["indexes"] == before["indexes"]
    assert after["constraints"] == sorted([*before["constraints"], CAPACITY_CHECK])  # type: ignore[misc]
    assert _event_foreign_keys(settings) == fks
    assert "AUTOINCREMENT" in _event_sql(settings)

    _downgrade_to(settings, "0009_meal_log_autoincrement")
    assert _snapshot(settings) == before and _event_foreign_keys(settings) == fks
    _upgrade_to(settings, "0010_offers")
    assert _without_capacity(_snapshot(settings))["rows"] == before["rows"]


def _delete_newest_call(settings: Settings) -> None:
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            for table in ("vote", "proposal", "suggestion", "response", "outbox"):
                c.execute(text(f"DELETE FROM {table} WHERE event_id = 2"))  # noqa: S608 - fixed names
            c.execute(text("DELETE FROM event WHERE id = 2"))
    finally:
        engine.dispose()


def _next_event_id(settings: Settings) -> int:
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            c.execute(text(EVENT_INSERT), {"kind": "call", "t": STAMP})
            found: int = c.execute(text("SELECT max(id) FROM event")).scalar_one()
    finally:
        engine.dispose()
    return found


@pytest.mark.parametrize("down_and_up", [False, True])
def test_0010_never_gives_back_an_id_deleted_before_it(settings: Settings, down_and_up: bool) -> None:
    """The newest call was deleted (discarded, say) before the upgrade. The rebuild must keep
    the AUTOINCREMENT high-water mark, not reseed it from the largest ID left, or that call's ID
    comes back (#60). A downgrade rebuilds the table too, and keeps it as well."""
    _upgrade_to(settings, "0009_meal_log_autoincrement")
    _populate_calls(settings)
    _delete_newest_call(settings)
    _upgrade_to(settings, "0010_offers")
    if down_and_up:
        _downgrade_to(settings, "0009_meal_log_autoincrement")
        _upgrade_to(settings, "0010_offers")
    assert _next_event_id(settings) == 3


def test_0010_lets_only_offers_have_a_capacity(settings: Settings) -> None:
    """A call can't have a capacity and an offer must have one from 1 to 20. A downgrade removes
    offers with their rows, leaving everything else as it was."""
    from sqlalchemy.exc import IntegrityError

    _upgrade_to(settings, "0009_meal_log_autoincrement")
    _populate_calls(settings)
    before = _snapshot(settings)
    _upgrade_to(settings, "0010_offers")
    engine = create_sync_engine(settings.sync_database_url)
    try:
        for capacity in (None, 0, 21):
            with pytest.raises(IntegrityError, match="CHECK"), engine.begin() as c:
                c.execute(text(OFFER_INSERT), {"capacity": capacity, "t": STAMP})
        with pytest.raises(IntegrityError, match="CHECK"), engine.begin() as c:
            c.execute(text(OFFER_INSERT.replace("'offer'", "'call'")), {"capacity": 3, "t": STAMP})
        with engine.begin() as c:
            c.execute(text(OFFER_INSERT), {"capacity": 3, "t": STAMP})
            offer = c.execute(text("SELECT max(id) FROM event")).scalar_one()
            c.execute(
                text(
                    "INSERT INTO response (household_id, event_id, member_id, status, guests, guest_needs, "
                    "offers_cook, offers_pickup, offers_order, maybe_at_deadline, responded_at, updated_at) "
                    "VALUES (1, :e, 1, 'in', 0, '[]', 0, 0, 0, 0, :t, :t)"
                ),
                {"e": offer, "t": STAMP},
            )
    finally:
        engine.dispose()
    _downgrade_to(settings, "0009_meal_log_autoincrement")
    assert _snapshot(settings)["rows"] == before["rows"]
    run_migrations(settings.sync_database_url, settings.database_path)


def test_0010_refuses_to_run_with_foreign_keys_on(settings: Settings) -> None:
    """Like 0007, it rebuilds ``event``, so with foreign keys on it refuses rather than cascade."""
    from alembic import command

    from dinnerbell.db.migrate import _alembic_config

    _upgrade_to(settings, "0009_meal_log_autoincrement")
    _populate_calls(settings)
    engine = create_sync_engine(settings.sync_database_url)  # the app's engine: foreign keys on
    try:
        with pytest.raises(RuntimeError, match="foreign keys on"), engine.begin() as connection:
            command.upgrade(_alembic_config(connection), "0010_offers")
        with engine.connect() as c:
            assert c.execute(text("SELECT count(*) FROM response")).scalar() == 2
    finally:
        engine.dispose()


# 0011: guests (#38) ------------------------------------------------------------------------------

GUEST_INSERT = (
    "INSERT INTO member (household_id, display_name, email, role, can_cook, can_pickup, can_order, "
    "mute_dm_reminders, feedback_reminder, active, slack_link_locked, created_at, updated_at) "
    "VALUES (1, :name, :email, :role, 0, 0, 0, 0, 0, 1, 0, :t, :t)"
)


def _members(settings: Settings) -> list[tuple[object, ...]]:
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            return [tuple(r) for r in c.execute(text("SELECT * FROM member ORDER BY id")).all()]
    finally:
        engine.dispose()


def test_0011_adds_guests_and_invitations_without_losing_a_row(settings: Settings) -> None:
    """The member rebuild keeps every member and every row that refers to one; afterward only a
    guest may have no email, and a downgrade takes guests away with their rows."""
    from sqlalchemy.exc import IntegrityError

    _upgrade_to(settings, "0010_offers")
    _populate_calls(settings)
    before, members = _snapshot(settings), _members(settings)
    _upgrade_to(settings, "0011_guests")
    assert _snapshot(settings)["rows"] == before["rows"]
    # plus dietary_needs, join_refused, slack_email, slack_guest_account
    assert [m[:-4] for m in _members(settings)] == members
    assert all(m[-4:] == ("[]", 0, None, 0) for m in _members(settings))
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with pytest.raises(IntegrityError, match="CHECK"), engine.begin() as c:
            c.execute(text(GUEST_INSERT), {"name": "Ann", "email": None, "role": "member", "t": STAMP})
        with pytest.raises(IntegrityError, match="CHECK"), engine.begin() as c:  # nor an empty one
            c.execute(text(GUEST_INSERT), {"name": "Cy", "email": "", "role": "member", "t": STAMP})
        with pytest.raises(IntegrityError, match="CHECK"), engine.begin() as c:  # a guest never has a sign-in email
            c.execute(text(GUEST_INSERT), {"name": "Bo", "email": "bo@example.com", "role": "guest", "t": STAMP})
        with engine.begin() as c:
            c.execute(text(GUEST_INSERT), {"name": "Pat", "email": None, "role": "guest", "t": STAMP})
            guest = c.execute(text("SELECT max(id) FROM member")).scalar_one()
            c.execute(
                text(
                    "INSERT INTO invitation (household_id, event_id, guest_id, invited_by, created_at) "
                    "VALUES (1, 2, :g, 1, :t)"
                ),
                {"g": guest, "t": STAMP},
            )
            c.execute(
                text(
                    "INSERT INTO response (household_id, event_id, member_id, status, guests, guest_needs, "
                    "offers_cook, offers_pickup, offers_order, maybe_at_deadline, responded_at, updated_at) "
                    "VALUES (1, 2, :g, 'in', 0, '[]', 0, 0, 0, 0, :t, :t)"
                ),
                {"g": guest, "t": STAMP},
            )
        with pytest.raises(IntegrityError, match="UNIQUE"), engine.begin() as c:
            c.execute(
                text(
                    "INSERT INTO invitation (household_id, event_id, guest_id, invited_by, created_at) "
                    "VALUES (1, 2, :g, 1, :t)"
                ),
                {"g": guest, "t": STAMP},
            )
        with engine.begin() as c:
            c.execute(text("PRAGMA foreign_keys=ON"))
            c.execute(text("DELETE FROM event WHERE id = 2"))
            assert c.execute(text("SELECT count(*) FROM invitation")).scalar() == 0  # goes with its call
    finally:
        engine.dispose()
    _downgrade_to(settings, "0010_offers")
    assert _members(settings) == members
    assert "invitation" not in inspect(create_engine(settings.sync_database_url)).get_table_names()
    run_migrations(settings.sync_database_url, settings.database_path)


def test_0011_names_a_member_with_an_empty_email_and_changes_nothing(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    """The new email check would fail the rebuild with a raw IntegrityError. The upgrade says
    which member instead (by ID, never the email), logs the usual critical line, and rolls back."""
    from dinnerbell import main as cli
    from dinnerbell.db.migrate import UpgradeBlocked

    _upgrade_to(settings, "0010_offers")
    _populate_calls(settings)
    _execute(settings, "UPDATE member SET email = '' WHERE id = 1")
    before = _members(settings)
    with pytest.raises(UpgradeBlocked, match=r"Member 1 has an empty email"):
        run_migrations(settings.sync_database_url, settings.database_path)
    assert _members(settings) == before
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            assert MigrationContext.configure(c).get_current_heads() == ("0010_offers",)
    finally:
        engine.dispose()
    with caplog.at_level(logging.CRITICAL):
        assert cli._migrate(settings) is False
    assert [r.levelno for r in caplog.records] == [logging.CRITICAL]
    assert "Member 1 has an empty email" in caplog.records[0].getMessage()
    _execute(settings, "UPDATE member SET email = 'sam@example.com' WHERE id = 1")
    run_migrations(settings.sync_database_url, settings.database_path)


def test_0011_refuses_to_run_with_foreign_keys_on(settings: Settings) -> None:
    """Rebuilding ``member`` with foreign keys on would cascade to nearly every table."""
    from alembic import command

    from dinnerbell.db.migrate import _alembic_config

    _upgrade_to(settings, "0010_offers")
    _populate_calls(settings)
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with pytest.raises(RuntimeError, match="foreign keys on"), engine.begin() as connection:
            command.upgrade(_alembic_config(connection), "0011_guests")
        with engine.connect() as c:
            assert c.execute(text("SELECT count(*) FROM response")).scalar() == 2
    finally:
        engine.dispose()


# 0012: the meals each catalog item is for (#72) --------------------------------------------------

CATALOG_ROWS = [
    "INSERT INTO catalog_item (id, household_id, kind, name, name_key, modes, active, created_at, updated_at) "
    "VALUES (2, 1, 'home', 'Pancakes', 'pancakes', '[\"cook\"]', 0, :t, :t)",
    "INSERT INTO tag (id, household_id, kind, name, name_key, created_at) VALUES (1, 1, 'cuisine', 'Thai', 'thai', :t)",
    "INSERT INTO catalog_item_tag (household_id, item_id, tag_id) VALUES (1, 1, 1), (1, 2, 1)",
    "INSERT INTO catalog_item_cook (household_id, item_id, member_id) VALUES (1, 2, 1)",
    "INSERT INTO preference (household_id, member_id, item_id, veto, score, updated_at) VALUES (1, 1, 2, 0, 2, :t)",
    "INSERT INTO suggestion (household_id, event_id, member_id, item_id, created_at) VALUES (1, 2, 1, 2, :t)",
]
CATALOG_CHILDREN = ("catalog_item_tag", "catalog_item_cook", "preference")


@pytest.fixture
def migrate_command(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """``dinnerbell migrate``'s environment, pointed at ``settings``' database."""
    from tests.test_config import REQUIRED

    for key, value in REQUIRED.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("DINNERBELL_INSTANCE_LABEL", raising=False)
    monkeypatch.setenv("DINNERBELL_DATABASE_URL", settings.sync_database_url)
    root = logging.getLogger()
    saved = root.handlers[:], root.level
    try:
        yield
    finally:
        root.handlers[:], level = saved
        root.setLevel(level)


def _populate_catalog(settings: Settings) -> None:
    _populate_calls(settings)
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            for statement in CATALOG_ROWS:
                c.execute(text(statement), {"t": STAMP})
    finally:
        engine.dispose()


def _catalog(settings: Settings) -> dict[str, object]:
    """Every catalog item, and every row of the tables that refer to one."""
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            rows = {t: c.execute(text(f"SELECT * FROM {t} ORDER BY rowid")).all() for t in CATALOG_CHILDREN}  # noqa: S608
            items = [tuple(r) for r in c.execute(text("SELECT * FROM catalog_item ORDER BY id")).all()]
            assert c.execute(text("PRAGMA foreign_key_check")).all() == []
    finally:
        engine.dispose()
    return {"items": items, "children": rows}


def _catalog_columns(settings: Settings) -> list[str]:
    return [c["name"] for c in inspect(create_engine(settings.sync_database_url)).get_columns("catalog_item")]


def _calls_before_late_join(settings: Settings) -> object:
    """The call rows, without the columns 0014, 0025, and 0027 add to ``response`` at the end (#76,
    #180, #196), 0015 adds to ``event`` (#87), and 0026 adds to ``proposal`` (#178), for comparing with
    rows read before ``dinnerbell migrate`` took the database to the head."""
    rows: dict[str, list[tuple[object, ...]]] = _snapshot(settings)["rows"]  # type: ignore[assignment]
    added = len(LATE_COLUMNS) + len(USUAL_OFFERS_COLUMNS) + len(AWAY_COLUMNS) + len(GOING_OUT_RESPONSE_COLUMNS)
    return rows | {
        "response": [tuple(r)[:-added] for r in rows["response"]],
        "event": [tuple(r)[: -len(EVENT_ADDED)] for r in rows["event"]],
        "proposal": [tuple(r)[:-1] for r in rows["proposal"]],
    }


def test_0012_gives_every_item_lunch_and_dinner_and_downgrade_drops_the_column(
    settings: Settings, migrate_command: None
) -> None:
    """``dinnerbell migrate`` on a populated 0011 database rebuilds ``catalog_item`` without losing
    an item or a row that refers to one, and every item is for lunch and dinner (6). Afterward
    at least one meal is required. Down and up again gives the same."""
    from dinnerbell import main as cli
    from dinnerbell.db.catalog import meals_from_bits
    from dinnerbell.domain.catalog import DEFAULT_MEALS

    _upgrade_to(settings, "0011_guests")
    _populate_catalog(settings)
    before, calls = _catalog(settings), _snapshot(settings)["rows"]
    assert "meals" not in _catalog_columns(settings)

    assert cli.main(["migrate"]) == 0
    after = _catalog(settings)
    assert after["children"] == before["children"] and _calls_before_late_join(settings) == calls
    assert _catalog_columns(settings)[-1] == "meals"
    assert [i[:-1] for i in after["items"]] == before["items"]  # type: ignore[attr-defined]
    assert {i[-1] for i in after["items"]} == {6}  # type: ignore[attr-defined]
    assert meals_from_bits(6) == DEFAULT_MEALS
    engine = create_sync_engine(settings.sync_database_url)
    try:
        for bits in (0, 8, -1):
            with pytest.raises(IntegrityError, match="CHECK"), engine.begin() as c:
                c.execute(text("UPDATE catalog_item SET meals = :m WHERE id = 1"), {"m": bits})
        with engine.begin() as c:
            c.execute(text("UPDATE catalog_item SET meals = 1 WHERE id = 2"))  # breakfast only
    finally:
        engine.dispose()

    _downgrade_to(settings, "0011_guests")
    assert "meals" not in _catalog_columns(settings)
    assert _catalog(settings) == before and _snapshot(settings)["rows"] == calls

    assert cli.main(["migrate"]) == 0
    assert {i[-1] for i in _catalog(settings)["items"]} == {6}  # type: ignore[attr-defined]


def test_0012_refuses_to_run_with_foreign_keys_on(settings: Settings) -> None:
    """Rebuilding ``catalog_item`` with foreign keys on would cascade to its tags, cooks, and
    preferences, and the proposals and meals that refer to it would refuse the drop."""
    from alembic import command

    from dinnerbell.db.migrate import _alembic_config

    _upgrade_to(settings, "0011_guests")
    _populate_catalog(settings)
    before = _catalog(settings)
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with pytest.raises(RuntimeError, match="foreign keys on"), engine.begin() as connection:
            command.upgrade(_alembic_config(connection), "0012_catalog_meals")
    finally:
        engine.dispose()
    assert _catalog(settings) == before


# 0013: breakfast calls (#58) ---------------------------------------------------------------------

BREAKFAST = "0013_breakfast"
BEFORE_BREAKFAST = "0012_catalog_meals"
"""0013's revision and the one before it. Renumbering 0013 changes only these two."""
BREAKFAST_CALL = (
    "INSERT INTO event (household_id, kind, slot, date, state, run, version, opens_at, respond_deadline, "
    "reminder_minutes, vote_minutes, created_at, updated_at) VALUES (1, 'call', 'breakfast', '2026-10-24', "
    "'collecting', 1, 1, :t, :t, 10, 15, :t, :t)"
)
BREAKFAST_MEAL = (
    "INSERT INTO meal_log (household_id, date, slot, item_id, cuisine_tags, participants, created_at, updated_at) "
    "VALUES (1, '2026-10-24', 'breakfast', 1, '[]', '[]', :t, :t)"
)


def _execute(settings: Settings, *statements: str) -> None:
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            for statement in statements:
                c.execute(text(statement), {"t": STAMP})
    finally:
        engine.dispose()


def _slot_checks(settings: Settings) -> list[str]:
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            tables = [
                c.execute(text("SELECT sql FROM sqlite_master WHERE name = :n"), {"n": n}).scalar_one()
                for n in ("event", "meal_log")
            ]
    finally:
        engine.dispose()
    return [line.strip().rstrip(",") for sql in tables for line in sql.splitlines() if "ck_" in line and "slot" in line]


def _sequences(settings: Settings) -> dict[str, int]:
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            return {str(n): int(s) for n, s in c.execute(text("SELECT name, seq FROM sqlite_sequence")).all()}
    finally:
        engine.dispose()


def test_0013_lets_calls_and_meals_be_breakfast_and_downgrade_refuses_while_any_are(
    settings: Settings, migrate_command: None
) -> None:
    """``dinnerbell migrate`` on a populated 0012 database rebuilds ``event`` and ``meal_log``
    without losing a row, an index, a foreign key, or an AUTOINCREMENT high-water mark, and both
    take breakfast afterward. A downgrade refuses while a breakfast call or meal exists, and
    changes nothing; without them it goes back to lunch and dinner only, and up again."""
    from alembic.util.exc import CommandError

    from dinnerbell import main as cli

    _upgrade_to(settings, BEFORE_BREAKFAST)
    _populate_calls(settings)
    _delete_newest_call(settings)  # the rebuild must not give its ID back
    before, fks, sequences = _snapshot(settings), _event_foreign_keys(settings), _sequences(settings)
    with pytest.raises(IntegrityError, match="CHECK"):
        _execute(settings, BREAKFAST_CALL)
    with pytest.raises(IntegrityError, match="CHECK"):
        _execute(settings, BREAKFAST_MEAL)

    assert cli.main(["migrate"]) == 0
    after = _snapshot(settings)
    assert _calls_before_late_join(settings) == before["rows"] and after["indexes"] == before["indexes"]
    # 0024 rebuilds badge_award with AUTOINCREMENT, 0034 rebuilds assistant_draft, and 0045
    # rebuilds proposal (emptied with the newest call), which each add their own high-water mark.
    marks = {"badge_award": 0, "assistant_draft": 0, "proposal": 0}
    assert _event_foreign_keys(settings) == fks and _sequences(settings) == sequences | marks
    assert "AUTOINCREMENT" in _event_sql(settings)
    assert _slot_checks(settings) == [
        "CONSTRAINT ck_event_slot CHECK (slot IN ('breakfast', 'lunch', 'dinner'))",
        "CONSTRAINT ck_meal_log_slot CHECK (slot IN ('breakfast', 'lunch', 'dinner'))",
    ]
    with pytest.raises(IntegrityError, match="CHECK"):
        _execute(settings, BREAKFAST_CALL.replace("'breakfast'", "'brunch'"))
    _execute(settings, BREAKFAST_CALL, BREAKFAST_MEAL)
    assert _next_event_id(settings) == 4  # the breakfast call took 3; 2 never comes back
    with_breakfast = _snapshot(settings)

    refusal = rf"1 breakfast call\(s\) or offer\(s\) and 1 breakfast meal\(s\), which {BEFORE_BREAKFAST} can't"
    with pytest.raises((RuntimeError, CommandError), match=refusal):
        _downgrade_to(settings, BEFORE_BREAKFAST)
    assert _snapshot(settings) == with_breakfast
    _execute(
        settings,
        "DELETE FROM event WHERE slot = 'breakfast'",
        "DELETE FROM meal_log WHERE slot = 'breakfast'",
        "DELETE FROM event WHERE id = 4",
    )
    _downgrade_to(settings, BEFORE_BREAKFAST)
    assert _snapshot(settings)["rows"] == before["rows"] and _event_foreign_keys(settings) == fks
    assert "slot IN ('lunch', 'dinner')" in _slot_checks(settings)[0]
    assert cli.main(["migrate"]) == 0
    assert _calls_before_late_join(settings) == before["rows"]
    assert _next_event_id(settings) == 5


def test_0013_refuses_to_run_with_foreign_keys_on(settings: Settings) -> None:
    """Rebuilding ``event`` and ``meal_log`` with foreign keys on would cascade to every call's
    rows and all feedback."""
    from alembic import command

    from dinnerbell.db.migrate import _alembic_config

    _upgrade_to(settings, BEFORE_BREAKFAST)
    _populate_calls(settings)
    before = _snapshot(settings)
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with pytest.raises(RuntimeError, match="foreign keys on"), engine.begin() as connection:
            command.upgrade(_alembic_config(connection), BREAKFAST)
    finally:
        engine.dispose()
    assert _snapshot(settings) == before


# 0014: joining a call late (#76) -----------------------------------------------------------------

LATE_COLUMNS = ("late", "vote_counts")
USUAL_OFFERS_COLUMNS = ("usual_offers_done",)
"""What 0025 adds to ``response``, after ``LATE_COLUMNS`` (#180)."""
AWAY_COLUMNS = ("away_until",)
GOING_OUT_RESPONSE_COLUMNS = ("going_out",)
"""What 0027 adds to ``response``, after ``USUAL_OFFERS_COLUMNS`` (#196)."""


def _response_table(settings: Settings) -> tuple[list[str], str]:
    engine = create_engine(settings.sync_database_url)
    try:
        columns = [c["name"] for c in inspect(engine).get_columns("response")]
        with engine.connect() as c:
            table = c.execute(text("SELECT sql FROM sqlite_master WHERE name = 'response'")).scalar_one()
    finally:
        engine.dispose()
    return columns, table


def test_0014_marks_every_answer_on_time_and_downgrade_drops_the_columns(
    settings: Settings, migrate_command: None
) -> None:
    """``dinnerbell migrate`` on a populated 0013 database adds ``late`` and ``vote_counts`` to
    every answer, both false, in place: no other row or constraint changes. Down drops them and
    gives back the 0013 table exactly; up again gives the same."""
    from dinnerbell import main as cli

    _upgrade_to(settings, BREAKFAST)
    _populate_catalog(settings)
    before, catalog = _snapshot(settings), _catalog(settings)
    columns, table = _response_table(settings)
    assert not set(LATE_COLUMNS) & set(columns)
    assert before["rows"]["response"]  # type: ignore[index]

    assert cli.main(["migrate"]) == 0
    after, _ = _response_table(settings)
    assert after == [*columns, *LATE_COLUMNS, *USUAL_OFFERS_COLUMNS, *AWAY_COLUMNS, *GOING_OUT_RESPONSE_COLUMNS]
    assert _calls_before_late_join(settings) == before["rows"] and _catalog(settings) == catalog
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            assert set(c.execute(text("SELECT late, vote_counts FROM response")).all()) == {(0, 0)}
            c.execute(text("UPDATE response SET late = 1, vote_counts = 1 WHERE id = 1"))
            with pytest.raises(IntegrityError, match="CHECK"):  # the 0003 checks are still there
                c.execute(text("UPDATE response SET status = 'late' WHERE id = 1"))
    finally:
        engine.dispose()

    _downgrade_to(settings, BREAKFAST)
    after_columns, after_table = _response_table(settings)
    assert after_columns == columns and _table_lines(after_table) == _table_lines(table)
    assert _snapshot(settings) == before and _catalog(settings) == catalog

    assert cli.main(["migrate"]) == 0
    assert _response_table(settings)[0] == [
        *columns,
        *LATE_COLUMNS,
        *USUAL_OFFERS_COLUMNS,
        *AWAY_COLUMNS,
        *GOING_OUT_RESPONSE_COLUMNS,
    ]
    assert _calls_before_late_join(settings) == before["rows"]
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            assert set(c.execute(text("SELECT late, vote_counts FROM response")).all()) == {(0, 0)}
    finally:
        engine.dispose()


# 0015: coordinator powers (#87) ------------------------------------------------------------------

COORDINATOR_COLUMNS = ("shuffles", "shuffle_note", "roles_due_at", "tie_how", "tie_by")
GOING_OUT_EVENT_COLUMNS = ("going_out", "going_out_due_at", "going_out_by", "going_out_tied")
EVENT_ADDED = (*COORDINATOR_COLUMNS, *GOING_OUT_EVENT_COLUMNS)
"""What 0015 (#87) and 0049 (#57) add to the end of ``event``, as the head has it."""
EVENT_ADDED_EMPTY = (0, None, None, None, None, None, None, None, 0)
LATE_JOIN = "0014_late_join"


def _event_columns(settings: Settings) -> list[str]:
    engine = create_engine(settings.sync_database_url)
    try:
        return [c["name"] for c in inspect(engine).get_columns("event")]
    finally:
        engine.dispose()


def test_0015_adds_the_coordinator_columns_and_downgrade_drops_them(settings: Settings, migrate_command: None) -> None:
    """``dinnerbell migrate`` on a populated 0014 database adds the five coordinator columns to
    every call in place: ``shuffles`` is 0 and the rest are NULL, and no other row or constraint
    changes. Down drops them and gives back the 0014 table exactly; up again gives the same."""
    from dinnerbell import main as cli

    _upgrade_to(settings, LATE_JOIN)
    _populate_calls(settings)
    before = _snapshot(settings)
    columns, table = _event_columns(settings), _event_sql(settings)
    assert not set(COORDINATOR_COLUMNS) & set(columns)
    assert before["rows"]["event"]  # type: ignore[index]

    assert cli.main(["migrate"]) == 0
    assert _event_columns(settings) == [*columns, *EVENT_ADDED]
    after = _snapshot(settings)
    assert [tuple(r)[: -len(EVENT_ADDED)] for r in after["rows"]["event"]] == before["rows"]["event"]  # type: ignore[index]
    assert {tuple(r)[-len(EVENT_ADDED) :] for r in after["rows"]["event"]} == {EVENT_ADDED_EMPTY}  # type: ignore[index]
    assert after["indexes"] == before["indexes"]
    # 0049 (#57) changes the mode check and adds the going-out one; every other constraint stays.
    changed = ("ck_event_mode", "ck_event_going_out")
    assert [c for c in after["constraints"] if not any(n in c for n in changed)] == [  # type: ignore[attr-defined]
        c
        for c in before["constraints"]  # type: ignore[attr-defined]
        if not any(n in c for n in changed)
    ]
    assert any("dine_in" in c for c in after["constraints"])  # type: ignore[attr-defined]
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:  # a call in flight can use them
            c.execute(
                text("UPDATE event SET shuffles = 2, shuffle_note = 'x', tie_how = 'chose', tie_by = 1"), {"t": STAMP}
            )
    finally:
        engine.dispose()

    _downgrade_to(settings, LATE_JOIN)
    assert _event_columns(settings) == columns and _table_lines(_event_sql(settings)) == _table_lines(table)
    assert _snapshot(settings) == before

    assert cli.main(["migrate"]) == 0
    assert _event_columns(settings) == [*columns, *EVENT_ADDED]
    assert {tuple(r)[-len(EVENT_ADDED) :] for r in _snapshot(settings)["rows"]["event"]} == {  # type: ignore[index]
        EVENT_ADDED_EMPTY
    }


def test_0015_downgrade_refuses_while_a_role_choice_is_pending(settings: Settings, migrate_command: None) -> None:
    """A call waiting on the coordinator has nobody assigned to its role, and an older release would
    never assign one, so the downgrade refuses, naming how many, and changes nothing."""
    from dinnerbell import main as cli

    _upgrade_to(settings, LATE_JOIN)
    _populate_calls(settings)
    assert cli.main(["migrate"]) == 0
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            c.execute(text("UPDATE event SET roles_due_at = :t WHERE id = 1"), {"t": STAMP})
        columns = _event_columns(settings)
        with pytest.raises(RuntimeError, match=r"1 call\(s\) are waiting"):
            _downgrade_to(settings, LATE_JOIN)
        assert _event_columns(settings) == columns
        with engine.begin() as c:
            c.execute(text("UPDATE event SET roles_due_at = NULL"))
    finally:
        engine.dispose()
    _downgrade_to(settings, LATE_JOIN)
    assert not set(COORDINATOR_COLUMNS) & set(_event_columns(settings))


# 0016: contributions and badges (M4) -------------------------------------------------------------

COORDINATOR = "0015_coordinator"


def _tables(settings: Settings) -> set[str]:
    engine = create_engine(settings.sync_database_url)
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def _rows_outside_m4(settings: Settings) -> dict[str, list[object]]:
    """Every row of every table that existed at 0015, for comparing across the migration."""
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            names = sorted(inspect(engine).get_table_names())
            return {
                t: list(c.execute(text(f"SELECT * FROM {t} ORDER BY rowid")).all())  # noqa: S608
                for t in names
                if t
                not in {
                    "contribution",
                    "badge_award",
                    "slack_badge_file",
                    "slack_badge_composite",
                    "assistant_usage",
                    "assistant_conversation",
                    "assistant_draft",
                    "shown_place",
                    "stance_edit",
                    "sign_in_code",
                    *PUSH_TABLES,
                    *WEATHER_TABLES,
                    *MEMORY_TABLES,
                    *GOING_OUT_TABLES,
                    "alembic_version",
                }
            }
    finally:
        engine.dispose()


def test_0016_adds_contributions_and_badges_without_touching_a_row_and_downgrade_removes_them(
    settings: Settings, migrate_command: None
) -> None:
    """``dinnerbell migrate`` on a populated 0015 database adds two empty tables and changes no
    row. The tables refuse a duplicate count, a count with neither or both sources, a kind or tier
    they don't know, and an award made twice. Down drops them, clears the backfill marker, and
    gives back the 0015 database exactly; up again gives the same."""
    from dinnerbell import main as cli

    _upgrade_to(settings, COORDINATOR)
    _populate_calls(settings)
    _execute(settings, 'UPDATE household SET settings = \'{"contributions_backfilled": "x", "keep": 1}\'')
    before = _rows_outside_m4(settings)
    assert before["event"] and not {"contribution", "badge_award"} & _tables(settings)

    assert cli.main(["migrate"]) == 0
    assert {"contribution", "badge_award"} <= _tables(settings)
    after = _rows_outside_m4(settings)
    ours = {"household", "member", "response", "proposal", "event"}
    assert {k: v for k, v in after.items() if k not in ours} == {k: v for k, v in before.items() if k not in ours}
    assert [row[:-8] for row in after["member"]] == before["member"]  # 0022 to 0053 add eight
    assert [row[:-3] for row in after["response"]] == before["response"]  # 0025, 0027, and 0049 add three, last
    assert [row[:-4] for row in after["event"]] == before["event"]  # 0049 adds four, last
    assert [row[:-1] for row in after["proposal"]] == before["proposal"]  # 0026 adds one, last
    (household,) = after["household"]
    assert json.loads(household[3]) == {"contributions_backfilled": "x", "keep": 1, "feedback_cap": 0}  # type: ignore[index]  # 0021
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            assert c.execute(text("SELECT count(*) FROM contribution")).scalar_one() == 0
            assert c.execute(text("SELECT count(*) FROM badge_award")).scalar_one() == 0
            assert c.execute(text("PRAGMA foreign_key_check")).all() == []
        credit = (
            "INSERT INTO contribution (household_id, member_id, kind, day, {sources}, created_at) "
            "VALUES (1, 1, '{kind}', '2026-10-21', {values}, :t)"
        )

        def count(kind: str, sources: str = "event_id", values: str = "1") -> str:
            return credit.format(kind=kind, sources=sources, values=values)

        with engine.begin() as c:
            c.execute(text(count("picked_up")), {"t": STAMP})
        for bad, why in (
            (count("picked_up"), "UNIQUE"),  # the same call counted twice
            (count("juggled"), "CHECK"),
            (count("cooked", "event_id, meal_id", "1, 1"), "CHECK"),  # from a call and a meal
        ):
            with pytest.raises(IntegrityError, match=why), engine.begin() as c:
                c.execute(text(bad), {"t": STAMP})
        award = (
            "INSERT INTO badge_award (household_id, member_id, badge_key, tier, awarded_at, announcement) "
            "VALUES (1, 1, 'chef', '{tier}', :t, '{state}')"
        )
        with engine.begin() as c:
            c.execute(text(award.format(tier="first", state="pending")), {"t": STAMP})
        for bad, why in (
            (award.format(tier="first", state="skipped"), "UNIQUE"),  # the same tier twice
            (award.format(tier="platinum", state="pending"), "CHECK"),
            (award.format(tier="bronze", state="maybe"), "CHECK"),
        ):
            with pytest.raises(IntegrityError, match=why), engine.begin() as c:
                c.execute(text(bad), {"t": STAMP})
        with engine.begin() as c:  # leave a row of each for the downgrade to drop
            c.execute(text("PRAGMA foreign_keys = ON"))
            c.execute(text("UPDATE badge_award SET event_id = 1"))
            c.execute(text("DELETE FROM contribution"))
    finally:
        engine.dispose()

    _downgrade_to(settings, COORDINATOR)
    assert not {"contribution", "badge_award"} & _tables(settings)
    assert _rows_outside_m4(settings)["event"] == before["event"]
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            assert json.loads(c.execute(text("SELECT settings FROM household")).scalar_one()) == {"keep": 1}
    finally:
        engine.dispose()

    assert cli.main(["migrate"]) == 0
    assert {"contribution", "badge_award"} <= _tables(settings)
    again = _rows_outside_m4(settings)
    assert {k: v for k, v in again.items() if k not in ours} == {k: v for k, v in before.items() if k not in ours}
    assert [row[:-8] for row in again["member"]] == before["member"]


# 0017: Slack badge art (#105) ------------------------------------------------------------------------


def test_0017_adds_the_badge_file_table_and_downgrade_removes_it(settings: Settings) -> None:
    """Up adds one empty table that refuses a second file for the same household, badge, and tier;
    down drops it and leaves the 0016 database as it was; up again gives the same."""
    _upgrade_to(settings, "0016_contributions")
    _populate_calls(settings)
    before = _rows_outside_m4(settings)
    assert "slack_badge_file" not in _tables(settings)

    _upgrade_to(settings, "0017_slack_badge_file")
    assert _rows_outside_m4(settings) == before
    row = (
        "INSERT INTO slack_badge_file (household_id, badge_key, tier, content_hash, file_id, uploaded_at) "
        "VALUES (1, 'chef', 'gold', 'abc', 'F1', :t)"
    )
    _execute(settings, row)
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with pytest.raises(IntegrityError, match="UNIQUE"), engine.begin() as c:
            c.execute(text(row), {"t": STAMP})
    finally:
        engine.dispose()

    _downgrade_to(settings, "0016_contributions")
    assert "slack_badge_file" not in _tables(settings)
    assert _rows_outside_m4(settings) == before
    _upgrade_to(settings, "0017_slack_badge_file")
    assert "slack_badge_file" in _tables(settings)


# 0018: Gambler (#108) --------------------------------------------------------------------------------

GAMBLED_ROW = (
    "INSERT INTO contribution (household_id, member_id, kind, day, event_id, created_at) "
    "VALUES (1, 1, :kind, '2026-10-22', 1, :t)"
)


def test_0018_lets_a_contribution_be_gambled_and_downgrade_refuses_while_any_are(settings: Settings) -> None:
    """Up keeps every row and accepts ``gambled``; down refuses while one exists, restores the old
    check once none do, and up again gives the same."""
    _upgrade_to(settings, "0017_slack_badge_file")
    _populate_calls(settings)
    _execute(settings, GAMBLED_ROW.replace(":kind", "'cooked'"))
    with pytest.raises(IntegrityError, match="ck_contribution_kind"):
        _execute(settings, GAMBLED_ROW.replace(":kind", "'gambled'"))

    _upgrade_to(settings, "0018_gambler")
    _execute(settings, GAMBLED_ROW.replace(":kind", "'gambled'"))
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            kinds = sorted(c.execute(text("SELECT kind FROM contribution")).scalars())
    finally:
        engine.dispose()
    assert kinds == ["cooked", "gambled"]

    with pytest.raises(RuntimeError, match="1 gambled"):
        _downgrade_to(settings, "0017_slack_badge_file")
    _execute(settings, "DELETE FROM contribution WHERE kind = 'gambled'")
    _execute(settings, 'UPDATE household SET settings = \'{"gambler_backfilled": "x", "keep": 1}\'')
    _downgrade_to(settings, "0017_slack_badge_file")
    assert _household_settings(settings) == {"keep": 1}  # upgrading again counts Gambler afresh
    with pytest.raises(IntegrityError, match="ck_contribution_kind"):
        _execute(settings, GAMBLED_ROW.replace(":kind", "'gambled'"))
    _upgrade_to(settings, "0018_gambler")
    _execute(settings, GAMBLED_ROW.replace(":kind", "'gambled'"))


def _household_settings(settings: Settings) -> dict[str, object]:
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            return dict(json.loads(c.execute(text("SELECT settings FROM household")).scalar_one()))
    finally:
        engine.dispose()


# 0019: composite badge pictures (#114) -----------------------------------------------------------------


def test_0019_adds_the_composite_table_and_downgrade_removes_it(settings: Settings) -> None:
    """Up adds one empty table that refuses a second picture for the same member; down drops it
    and leaves the 0018 database as it was; up again gives the same."""
    _upgrade_to(settings, "0018_gambler")
    _populate_calls(settings)
    before = _rows_outside_m4(settings)
    assert "slack_badge_composite" not in _tables(settings)

    _upgrade_to(settings, "0019_slack_badge_composite")
    assert _rows_outside_m4(settings) == before
    row = (
        "INSERT INTO slack_badge_composite (household_id, member_id, content_hash, file_id, uploaded_at) "
        "VALUES (1, 1, 'abc', 'F1', :t)"
    )
    _execute(settings, row)
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with pytest.raises(IntegrityError, match="UNIQUE"), engine.begin() as c:
            c.execute(text(row), {"t": STAMP})
    finally:
        engine.dispose()

    _downgrade_to(settings, "0018_gambler")
    assert "slack_badge_composite" not in _tables(settings)
    _upgrade_to(settings, "0019_slack_badge_composite")
    assert "slack_badge_composite" in _tables(settings)


# 0020: one rating per meal -----------------------------------------------------------------------

OLD_FEEDBACK = (
    "INSERT INTO feedback (household_id, meal_id, member_id, food, place, place_issues, cook_thanks, cook_note, "
    "item_id, item_name, item_kind, participants, created_at, updated_at) "
    "VALUES (1, :meal, :member, {food}, {place}, '[\"other\"]', 0, 'Yum', 1, 'X', 'restaurant', '[]', :t, :t)"
)
# (food, place) before 0020, and the rating it becomes: scores loved +2, fine 0, not_again -2,
# averaged when both are set.
CONVERSIONS = [
    ("loved", None, "loved"),
    ("fine", None, "fine"),
    ("not_again", None, "hated"),
    (None, "loved", "loved"),
    (None, "not_again", "hated"),
    ("loved", "loved", "loved"),
    ("loved", "fine", "liked"),
    ("fine", "loved", "liked"),
    ("fine", "not_again", "disliked"),
    ("not_again", "fine", "disliked"),
    ("loved", "not_again", "fine"),
    ("not_again", "not_again", "hated"),
    ("fine", "fine", "fine"),
    (None, None, None),
]


def _literal(value: str | None) -> str:
    return "NULL" if value is None else f"'{value}'"


def _feedback_rows(settings: Settings, columns: str) -> list[tuple[object, ...]]:
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            return [tuple(r) for r in c.execute(text(f"SELECT {columns} FROM feedback ORDER BY id"))]  # noqa: S608
    finally:
        engine.dispose()


def test_0020_turns_food_and_place_into_one_rating_and_downgrade_turns_it_back(settings: Settings) -> None:
    """Up converts every row's food and place into one rating and keeps everything else; down
    turns the rating back into food, with place empty and the note gone; up again gives the
    same."""
    _upgrade_to(settings, "0019_slack_badge_composite")
    _populate_calls(settings)  # a household, members, and a restaurant
    meals = [MEAL_ROW.replace(":day", f"'2026-10-{n + 1:02d}'") for n in range(len(CONVERSIONS))]
    _execute(settings, *meals)
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            meal_ids = list(c.execute(text("SELECT id FROM meal_log ORDER BY id DESC")).scalars())[: len(CONVERSIONS)]
            for meal, (food, place, _) in zip(sorted(meal_ids), CONVERSIONS, strict=True):
                insert = OLD_FEEDBACK.format(food=_literal(food), place=_literal(place))
                c.execute(text(insert), {"meal": meal, "member": 1, "t": STAMP})
    finally:
        engine.dispose()
    kept = "id, meal_id, member_id, place_issues, cook_thanks, cook_note, item_id, created_at"
    before = _feedback_rows(settings, kept)

    _upgrade_to(settings, "0020_one_rating")
    assert [r[0] for r in _feedback_rows(settings, "rating")] == [want for _, _, want in CONVERSIONS]
    assert _feedback_rows(settings, kept) == before
    assert {r[0] for r in _feedback_rows(settings, "issue_note")} == {None}
    with pytest.raises(IntegrityError, match="ck_feedback_rating"):
        _execute(settings, "UPDATE feedback SET rating = 'not_again'")
    _execute(settings, "UPDATE feedback SET issue_note = 'No forks' WHERE rating = 'liked'")

    _downgrade_to(settings, "0019_slack_badge_composite")
    downgraded = {"hated": "not_again", "disliked": "not_again", "fine": "fine", "liked": "loved", "loved": "loved"}
    assert _feedback_rows(settings, "food, place") == [
        (None if want is None else downgraded[want], None) for _, _, want in CONVERSIONS
    ]
    assert _feedback_rows(settings, kept) == before
    with pytest.raises(IntegrityError, match="ck_feedback_food"):
        _execute(settings, "UPDATE feedback SET food = 'liked'")
    with pytest.raises(IntegrityError, match="ck_feedback_place"):
        _execute(settings, "UPDATE feedback SET place = 'liked'")

    _upgrade_to(settings, "0020_one_rating")
    want_again = {"not_again": "hated", "fine": "fine", "loved": "loved"}
    assert [r[0] for r in _feedback_rows(settings, "rating")] == [
        None if want is None else want_again[downgraded[want]] for _, _, want in CONVERSIONS
    ]


# 0021: feedback-informed ranking (FR-55) ------------------------------------------------------------

FEEDBACK_RANKING_ROWS = [
    "INSERT INTO tag (id, household_id, kind, name, name_key, created_at) VALUES (1, 1, 'cuisine', 'Thai', 'thai', :t)",
    "INSERT INTO catalog_item (id, household_id, kind, name, name_key, modes, active, created_at, updated_at) "
    "VALUES (2, 1, 'restaurant', 'Y', 'y', '[\"pickup\"]', 1, :t, :t)",
    "INSERT INTO preference (household_id, member_id, item_id, veto, score, updated_at) "
    "VALUES (1, 1, 1, 0, 2, '2026-10-20 12:00:00'), (1, 1, 2, 1, 0, '2026-10-21 08:30:00')",
    "INSERT INTO preference (household_id, member_id, tag_id, veto, score, updated_at) VALUES (1, 1, 1, 0, -1, :t)",
    "INSERT INTO household (id, name, timezone, settings, created_at) "
    "VALUES (2, 'Other', 'UTC', '{\"keep\": 1, \"ranking_temperature\": 0.5}', :t)",
    "INSERT INTO feedback (household_id, meal_id, member_id, rating, place_issues, cook_thanks, item_id, item_name, "
    "item_kind, participants, created_at, updated_at) "
    "VALUES (1, 1, 1, 'hated', '[]', 0, 1, 'X', 'restaurant', '[]', :t, '2026-10-23 01:30:00')",
]


def _stance_edits(settings: Settings) -> list[tuple[object, ...]]:
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            query = "SELECT household_id, member_id, item_id, edited_at FROM stance_edit ORDER BY item_id"
            return [tuple(r) for r in c.execute(text(query))]
    finally:
        engine.dispose()


def _every_household_settings(settings: Settings) -> list[dict[str, object]]:
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            return [json.loads(r[0]) for r in c.execute(text("SELECT settings FROM household ORDER BY id"))]
    finally:
        engine.dispose()


def test_0021_records_stance_edits_and_turns_feedback_off_and_downgrade_undoes_both(settings: Settings) -> None:
    """Up adds ``stance_edit``, filled from each item stance with the time it was saved (tag
    stances have no ratings to override), adds ``feedback.rating_saved_at`` from each row's
    ``updated_at``, and sets Feedback to 0 in every household's settings, keeping the rest. Down
    drops the table, the column, and the setting and changes no other row; up again gives the
    same."""
    _upgrade_to(settings, "0020_one_rating")
    _populate_calls(settings)
    _execute(settings, *FEEDBACK_RANKING_ROWS)
    before = _rows_outside_m4(settings)
    old_settings = _every_household_settings(settings)

    _upgrade_to(settings, "0021_feedback_ranking")
    assert "stance_edit" in _tables(settings)
    assert _stance_edits(settings) == [(1, 1, 1, "2026-10-20 12:00:00"), (1, 1, 2, "2026-10-21 08:30:00")]
    assert _every_household_settings(settings) == [
        {"feedback_cap": 0},
        {"keep": 1, "ranking_temperature": 0.5, "feedback_cap": 0},
    ]
    after = _rows_outside_m4(settings)
    ours = {"household", "feedback"}
    assert {k: v for k, v in after.items() if k not in ours} == {k: v for k, v in before.items() if k not in ours}
    assert _feedback_rows(settings, "rating, updated_at, rating_saved_at") == [
        ("hated", "2026-10-23 01:30:00", "2026-10-23 01:30:00")
    ]
    with pytest.raises(IntegrityError, match="UNIQUE"):  # one edit time per member per item
        _execute(settings, "INSERT INTO stance_edit (household_id, member_id, item_id, edited_at) VALUES (1, 1, 1, :t)")

    _downgrade_to(settings, "0020_one_rating")
    assert "stance_edit" not in _tables(settings)
    assert _every_household_settings(settings) == old_settings  # json_remove rewrites the text, so compare values
    down = _rows_outside_m4(settings)
    assert {k: v for k, v in down.items() if k != "household"} == {k: v for k, v in before.items() if k != "household"}
    engine = create_engine(settings.sync_database_url)
    try:
        assert "rating_saved_at" not in {c["name"] for c in inspect(engine).get_columns("feedback")}
    finally:
        engine.dispose()

    _upgrade_to(settings, "0021_feedback_ranking")
    assert len(_stance_edits(settings)) == 2
    assert all(s["feedback_cap"] == 0 for s in _every_household_settings(settings))


# 0022: fun mode (#153) ------------------------------------------------------------------------------


def _fun_modes(settings: Settings) -> list[tuple[object, ...]]:
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            return [tuple(r) for r in c.execute(text("SELECT id, fun_mode FROM member ORDER BY id"))]
    finally:
        engine.dispose()


def test_0022_turns_fun_mode_on_for_everyone_and_downgrade_drops_it(settings: Settings) -> None:
    """Up adds ``member.fun_mode``, on for every member and guest already there and for anyone
    added later. Down drops the column and changes no other row; up again gives the same."""
    _upgrade_to(settings, "0021_feedback_ranking")
    _populate_calls(settings)
    _execute(
        settings,
        "INSERT INTO member (id, household_id, display_name, email, role, can_cook, can_pickup, can_order, "
        "mute_dm_reminders, feedback_reminder, active, slack_link_locked, created_at, updated_at) "
        "VALUES (2, 1, 'Pat', NULL, 'guest', 0, 0, 0, 0, 0, 1, 0, :t, :t)",
    )
    before = _rows_outside_m4(settings)

    _upgrade_to(settings, "0022_fun_mode")
    assert _fun_modes(settings) == [(1, 1), (2, 1)]
    after = _rows_outside_m4(settings)
    assert [row[:-1] for row in after["member"]] == before["member"]  # the new column is last
    assert {k: v for k, v in after.items() if k != "member"} == {k: v for k, v in before.items() if k != "member"}
    _execute(
        settings,
        "INSERT INTO member (id, household_id, display_name, email, role, can_cook, can_pickup, can_order, "
        "mute_dm_reminders, feedback_reminder, active, slack_link_locked, created_at, updated_at) "
        "VALUES (3, 1, 'Lee', 'lee@example.com', 'member', 0, 0, 0, 0, 0, 1, 0, :t, :t)",
    )
    assert _fun_modes(settings)[-1] == (3, 1)
    _execute(settings, "DELETE FROM member WHERE id = 3")

    _downgrade_to(settings, "0021_feedback_ranking")
    assert _rows_outside_m4(settings) == before
    _upgrade_to(settings, "0022_fun_mode")
    assert _fun_modes(settings) == [(1, 1), (2, 1)]


# 0023: the den's badge marker (#153) ----------------------------------------------------------------


def test_0023_marks_every_badge_so_far_seen_and_downgrade_drops_it(settings: Settings) -> None:
    """Up adds ``member.fun_seen_award`` at each member's newest award, or 0 without one, so no
    badge earned before it flips. Down drops the column and changes no other row."""
    _upgrade_to(settings, "0022_fun_mode")
    _populate_calls(settings)
    _execute(
        settings,
        "INSERT INTO member (id, household_id, display_name, email, role, can_cook, can_pickup, can_order, "
        "mute_dm_reminders, feedback_reminder, active, slack_link_locked, created_at, updated_at) "
        "VALUES (2, 1, 'Pat', NULL, 'guest', 0, 0, 0, 0, 0, 1, 0, :t, :t)",
        "INSERT INTO badge_award (id, household_id, member_id, badge_key, tier, awarded_at, announcement) "
        "VALUES (4, 1, 1, 'chef', 'first', :t, 'announced'), (9, 1, 1, 'chef', 'bronze', :t, 'pending')",
    )
    before = _rows_outside_m4(settings)
    _upgrade_to(settings, "0023_fun_seen_award")
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            assert c.execute(text("SELECT id, fun_seen_award FROM member ORDER BY id")).all() == [(1, 9), (2, 0)]
    finally:
        engine.dispose()
    after = _rows_outside_m4(settings)
    assert [row[:-1] for row in after["member"]] == before["member"]
    assert {k: v for k, v in after.items() if k != "member"} == {k: v for k, v in before.items() if k != "member"}
    _downgrade_to(settings, "0022_fun_mode")
    assert _rows_outside_m4(settings) == before


# 0024: badge award IDs are never reused (#162) ------------------------------------------------------


def _badge_awards(settings: Settings) -> tuple[str, list[object]]:
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            sql: str = c.execute(text("SELECT sql FROM sqlite_master WHERE name = 'badge_award'")).scalar_one()
            return sql, list(c.execute(text("SELECT * FROM badge_award ORDER BY id")).all())
    finally:
        engine.dispose()


def test_0024_rebuilds_badge_award_without_losing_a_row_and_never_reuses_an_id(settings: Settings) -> None:
    """Up rebuilds ``badge_award`` with AUTOINCREMENT, keeping every award; then taking back the
    newest award doesn't free its ID. Down rebuilds it without, and changes no other row."""
    _upgrade_to(settings, "0023_fun_seen_award")
    _populate_calls(settings)
    _execute(
        settings,
        "INSERT INTO badge_award (id, household_id, member_id, badge_key, tier, awarded_at, announcement) "
        "VALUES (4, 1, 1, 'chef', 'first', :t, 'announced'), (9, 1, 1, 'chef', 'bronze', :t, 'pending')",
    )
    sql, awards = _badge_awards(settings)
    others = _rows_outside_m4(settings)
    assert "AUTOINCREMENT" not in sql and len(awards) == 2

    _upgrade_to(settings, "0024_badge_award_autoincrement")
    sql, after = _badge_awards(settings)
    assert "AUTOINCREMENT" in sql and after == awards
    assert _rows_outside_m4(settings) == others
    _execute(
        settings,
        "DELETE FROM badge_award WHERE id = 9",
        "INSERT INTO badge_award (household_id, member_id, badge_key, tier, awarded_at, announcement) "
        "VALUES (1, 1, 'chef', 'bronze', :t, 'pending')",
    )
    assert [row[0] for row in _badge_awards(settings)[1]] == [4, 10]

    _downgrade_to(settings, "0023_fun_seen_award")
    sql, down = _badge_awards(settings)
    assert "AUTOINCREMENT" not in sql and [row[0] for row in down] == [4, 10]
    assert _rows_outside_m4(settings) == others


@pytest.mark.parametrize(("awards", "marker", "next_id"), [((4, 9), 15, 16), ((), 12, 13), ((4, 9), 7, 10)])
def test_0024_starts_new_award_ids_above_every_den_marker(
    settings: Settings, awards: tuple[int, ...], marker: int, next_id: int
) -> None:
    """A den marker can name an award already deleted (``scrub-test``), even with none left. After
    the upgrade, the next award's ID is above both the largest award and the largest marker, so it
    flips the den."""
    _upgrade_to(settings, "0023_fun_seen_award")
    _populate_calls(settings)
    insert = (
        "INSERT INTO badge_award (id, household_id, member_id, badge_key, tier, awarded_at, announcement) "
        "VALUES (:id, 1, 1, 'chef', :tier, :t, 'announced')"
    )
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            for award_id, tier in zip(awards, ("first", "bronze"), strict=False):
                c.execute(text(insert), {"id": award_id, "tier": tier, "t": STAMP})
            c.execute(text("UPDATE member SET fun_seen_award = :m WHERE id = 1"), {"m": marker})
    finally:
        engine.dispose()
    _upgrade_to(settings, "0024_badge_award_autoincrement")
    _execute(
        settings,
        "INSERT INTO badge_award (household_id, member_id, badge_key, tier, awarded_at, announcement) "
        "VALUES (1, 1, 'chef', 'silver', :t, 'pending')",
    )
    assert _badge_awards(settings)[1][-1][0] == next_id


# 0025: usual offers start on (#180) ---------------------------------------------------------------


def _usual_offers_done(settings: Settings) -> list[object]:
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            return list(c.execute(text("SELECT event_id, usual_offers_done FROM response ORDER BY rowid")).all())
    finally:
        engine.dispose()


def test_0025_marks_every_saved_answer_done_and_downgrade_drops_it(settings: Settings) -> None:
    """Up adds ``response.usual_offers_done``, on for every answer saved before it, so no saved
    answer gains an offer; a new answer starts with it off. Down drops the column and changes
    no other row."""
    _upgrade_to(settings, "0024_badge_award_autoincrement")
    _populate_calls(settings)
    before = _rows_outside_m4(settings)
    _upgrade_to(settings, "0025_usual_offers_done")
    assert _usual_offers_done(settings) == [(2, 1), (1, 1)]
    after = _rows_outside_m4(settings)
    assert [row[:-1] for row in after["response"]] == before["response"]  # the new column is last
    assert {k: v for k, v in after.items() if k != "response"} == {k: v for k, v in before.items() if k != "response"}
    _execute(
        settings,
        "INSERT INTO event (id, household_id, kind, slot, date, state, run, version, opens_at, respond_deadline, "
        "reminder_minutes, vote_minutes, created_at, updated_at) "
        "VALUES (3, 1, 'call', 'dinner', '2026-10-23', 'collecting', 1, 1, :t, :t, 15, 45, :t, :t)",
        "INSERT INTO response (household_id, event_id, member_id, status, guests, guest_needs, offers_cook, "
        "offers_pickup, offers_order, maybe_at_deadline, responded_at, updated_at) "
        "VALUES (1, 3, 1, 'maybe', 0, '[]', 0, 0, 0, 0, :t, :t)",
    )
    assert _usual_offers_done(settings)[-1] == (3, 0)
    _execute(settings, "DELETE FROM response WHERE event_id = 3", "DELETE FROM event WHERE id = 3")

    _downgrade_to(settings, "0024_badge_award_autoincrement")
    assert _rows_outside_m4(settings) == before


# 0028: unregistered guests earn no badges (#201) -------------------------------------------------


def _news(*people: tuple[int, str]) -> list[dict[str, object]]:
    return [{"person": {"id": i, "name": n}, "badges": [{"name": "Chef", "tier": "First"}]} for i, n in people]


def _queued(settings: Settings) -> list[tuple[str, str, dict[str, object], bool]]:
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            rows = c.execute(text("SELECT idempotency_key, kind, payload, delivered_at FROM outbox ORDER BY id")).all()
    finally:
        engine.dispose()
    return [(key, kind, json.loads(payload), delivered is not None) for key, kind, payload, delivered in rows]


def test_0028_takes_back_unregistered_guests_badges_and_keeps_their_contributions(settings: Settings) -> None:
    """Up deletes the awards of guests with no Slack user, active or not, and takes them out of
    badge posts and recaps still waiting to go: a post that named only them is deleted. A
    member's and a registered guest's awards, every contribution, and posts already delivered or
    given up on stay. Down changes nothing."""
    _upgrade_to(settings, "0027_away")
    _populate_calls(settings)
    member = (
        "INSERT INTO member (id, household_id, display_name, email, role, can_cook, can_pickup, can_order, "
        "mute_dm_reminders, feedback_reminder, active, slack_link_locked, slack_user_id, created_at, updated_at) "
    )
    outbox = (
        "INSERT INTO outbox (household_id, kind, payload, idempotency_key, created_at, updated_at, available_at, "
        "attempts, delivered_at) VALUES "
    )
    both, guest_only = _news((1, "Sam"), (2, "Pat")), _news((2, "Pat"))
    recap_payload = {"month": "2026-10-01", "meals": 1, "badges": both, "more_badges": 0}
    _execute(
        settings,
        member + "VALUES (2, 1, 'Pat', NULL, 'guest', 0, 0, 0, 0, 0, 1, 0, NULL, :t, :t)",
        member + "VALUES (3, 1, 'Riley', NULL, 'guest', 0, 0, 0, 0, 0, 1, 0, 'U07RILEY', :t, :t)",
        # Removed by an admin: still a guest with no Slack user, so their awards go too.
        member + "VALUES (4, 1, 'Jo', NULL, 'guest', 0, 0, 0, 0, 0, 0, 0, NULL, :t, :t)",
        "UPDATE member SET join_refused = 1 WHERE id = 4",
        "INSERT INTO contribution (household_id, member_id, kind, day, event_id, created_at) "
        "VALUES (1, 2, 'picked_up', '2026-10-21', 1, :t), (1, 3, 'picked_up', '2026-10-21', 1, :t)",
        "INSERT INTO badge_award (id, household_id, member_id, badge_key, tier, awarded_at, announcement) "
        "VALUES (1, 1, 1, 'chef', 'first', :t, 'announced'), (2, 1, 2, 'road_runner', 'first', :t, 'announced'), "
        "(3, 1, 2, 'on_a_roll', 'first', :t, 'pending'), (4, 1, 3, 'road_runner', 'first', :t, 'pending'), "
        "(5, 1, 4, 'chef', 'first', :t, 'announced')",
        outbox + f"(1, 'badges_earned', '{json.dumps({'key': 1, 'news': both})}', 'badges:1', :t, :t, :t, 0, NULL), "
        f"(1, 'badges_earned', '{json.dumps({'key': 2, 'news': guest_only})}', 'badges:2', :t, :t, :t, 0, NULL), "
        f"(1, 'badges_earned', '{json.dumps({'key': 5, 'news': guest_only})}', 'badges:5', :t, :t, :t, 1, :t), "
        f"(1, 'badges_earned', '{json.dumps({'key': 3, 'news': both})}', 'badges:3', :t, :t, :t, 5, NULL), "
        f"(1, 'monthly_recap', '{json.dumps(recap_payload)}', 'recap:2026-10', :t, :t, :t, 0, NULL)",
    )
    _execute(settings, "UPDATE outbox SET failed_at = :t WHERE idempotency_key = 'badges:3'")
    others = _rows_outside_m4(settings)
    contributions_before = _contributions(settings)

    _upgrade_to(settings, "0028_unregistered_guest_badges")
    # Pat's are gone, and so is Jo's: removed or not, a guest with no Slack user keeps none.
    assert [(row[0], row[2]) for row in _badge_awards(settings)[1]] == [(1, 1), (4, 3)]
    assert _contributions(settings) == contributions_before
    queued = _queued(settings)
    assert [(key, delivered) for key, _, _, delivered in queued] == [
        ("event:2:run2:call_opened", True),
        ("event:2:run2:call_updated:1", False),
        ("badges:1", False),  # Sam is still in it
        ("badges:5", True),  # delivered already: history, untouched
        ("badges:3", False),  # given up on: never sent, so untouched
        ("recap:2026-10", False),
    ]
    assert queued[2][2]["news"] == _news((1, "Sam"))
    assert queued[3][2]["news"] == guest_only
    assert queued[4][2]["news"] == both
    assert queued[5][2] == recap_payload | {"badges": _news((1, "Sam"))}
    after = _rows_outside_m4(settings)
    assert {k: v for k, v in after.items() if k != "outbox"} == {k: v for k, v in others.items() if k != "outbox"}

    _downgrade_to(settings, "0027_away")
    assert [(row[0], row[2]) for row in _badge_awards(settings)[1]] == [(1, 1), (4, 3)]
    assert _queued(settings) == queued


# 0029: guests don't coordinate (#227) --------------------------------------------------------------


def test_0029_clears_a_guest_coordinating_an_open_call_and_keeps_the_rest(settings: Settings) -> None:
    """Up clears the coordinator, and the coordinating assignment, of each open call a guest
    coordinates, audits it, and closes a queued message about it. A member's call, a guest's
    other roles, and a call that's finished keep everything. Down changes nothing."""
    _upgrade_to(settings, "0028_unregistered_guest_badges")
    _populate_calls(settings)  # event 1 is done and event 2 voting
    member = (
        "INSERT INTO member (id, household_id, display_name, email, role, can_cook, can_pickup, can_order, "
        "mute_dm_reminders, feedback_reminder, active, slack_link_locked, slack_user_id, created_at, updated_at) "
    )
    event = (
        "INSERT INTO event (id, household_id, kind, slot, date, state, run, version, opens_at, respond_deadline, "
        "reminder_minutes, vote_minutes, coordinator_id, roles_due_at, created_at, updated_at) VALUES "
    )
    outbox = (
        "INSERT INTO outbox (household_id, event_id, kind, payload, idempotency_key, created_at, updated_at, "
        "available_at, attempts, delivered_at) VALUES "
    )
    assign = "INSERT INTO assignment (household_id, event_id, member_id, role, created_at) VALUES "
    ask = {"member": {"id": 2, "name": "Pat"}}
    mine = {"member": {"id": 1, "name": "Sam"}}
    _execute(
        settings,
        member + "VALUES (2, 1, 'Pat', NULL, 'guest', 0, 0, 0, 0, 0, 1, 0, 'U07PAT', :t, :t)",
        member + "VALUES (3, 1, 'Jo', NULL, 'guest', 0, 0, 0, 0, 0, 1, 0, NULL, :t, :t)",
        "UPDATE event SET coordinator_id = 2 WHERE id = 2",  # voting, a registered guest
        event + "(3, 1, 'call', 'lunch', '2026-10-22', 'decided', 1, 1, :t, :t, 15, 45, 3, :t, :t, :t)",
        event + "(4, 1, 'call', 'lunch', '2026-10-23', 'collecting', 1, 1, :t, :t, 15, 45, 3, NULL, :t, :t)",
        event + "(5, 1, 'call', 'lunch', '2026-10-24', 'scheduled', 1, 1, :t, :t, 15, 45, 2, NULL, :t, :t)",
        event + "(6, 1, 'call', 'lunch', '2026-10-25', 'collecting', 1, 1, :t, :t, 15, 45, 1, NULL, :t, :t)",
        event + "(7, 1, 'call', 'lunch', '2026-10-26', 'done', 1, 1, :t, :t, 15, 45, 3, NULL, :t, :t)",
        event + "(8, 1, 'call', 'lunch', '2026-10-27', 'abandoned', 1, 1, :t, :t, 15, 45, 2, NULL, :t, :t)",
        event + "(9, 1, 'call', 'lunch', '2026-10-28', 'cancelled', 1, 1, :t, :t, 15, 45, 3, NULL, :t, :t)",
        assign + "(1, 3, 3, 'coordinator', :t), (1, 3, 3, 'cook', :t), (1, 7, 3, 'coordinator', :t), "
        "(1, 6, 1, 'coordinator', :t)",
        "INSERT INTO response (household_id, event_id, member_id, status, guests, guest_needs, offers_cook, "
        "offers_pickup, offers_order, maybe_at_deadline, responded_at, updated_at) "
        "VALUES (1, 2, 2, 'in', 0, '[]', 0, 0, 0, 0, :t, :t)",
        "INSERT INTO contribution (household_id, member_id, kind, day, event_id, created_at) "
        "VALUES (1, 3, 'coordinated', '2026-10-26', 7, :t)",
        "INSERT INTO badge_award (id, household_id, member_id, badge_key, tier, awarded_at, announcement) "
        "VALUES (1, 1, 3, 'quarterback', 'first', :t, 'announced')",
        outbox + f"(1, 3, 'roles_to_choose', '{json.dumps(ask)}', 'ask:guest', :t, :t, :t, 0, NULL), "
        f"(1, 2, 'coordinating_given', '{json.dumps(ask)}', 'given:guest', :t, :t, :t, 0, NULL), "
        f"(1, 6, 'roles_to_choose', '{json.dumps(mine)}', 'ask:member', :t, :t, :t, 0, NULL), "
        f"(1, 3, 'roles_to_choose', '{json.dumps(ask)}', 'ask:sent', :t, :t, :t, 1, :t)",
    )

    def read(sql: str) -> list[tuple[object, ...]]:
        engine = create_engine(settings.sync_database_url)
        try:
            with engine.connect() as c:
                return [tuple(row) for row in c.execute(text(sql)).all()]
        finally:
            engine.dispose()

    coordinators = "SELECT id, coordinator_id FROM event ORDER BY id"
    assignments = "SELECT event_id, member_id, role FROM assignment WHERE member_id IN (1, 3) ORDER BY event_id, role"
    others = "SELECT event_id, member_id, status FROM response ORDER BY event_id, member_id"
    responses_before = read(others)
    _upgrade_to(settings, "0029_guests_dont_coordinate")
    assert read(coordinators) == [
        (1, 1),  # done, a member
        (2, None),
        (3, None),
        (4, None),
        (5, None),
        (6, 1),  # open, a member
        (7, 3),  # done, a guest: their history
        (8, 2),  # abandoned
        (9, 3),  # cancelled
    ]
    assert read(assignments) == [
        (1, 1, "pickup"),
        (3, 3, "cook"),  # a guest keeps a role they were assigned
        (6, 1, "coordinator"),
        (7, 3, "coordinator"),
    ]
    assert read(others) == responses_before  # whoever was in stays in
    assert read("SELECT roles_due_at IS NOT NULL FROM event WHERE id = 3") == [(1,)]  # the tick resolves it
    assert read("SELECT member_id FROM contribution WHERE kind = 'coordinated'") == [(3,)]
    assert read("SELECT member_id, badge_key FROM badge_award") == [(3, "quarterback")]
    assert read(
        "SELECT target, actor_member_id, payload FROM audit WHERE action = 'event.coordinator_released' ORDER BY target"
    ) == [
        ("event:2", None, json.dumps({"member_id": 2, "why": "guest"})),
        ("event:3", None, json.dumps({"member_id": 3, "why": "guest"})),
        ("event:4", None, json.dumps({"member_id": 3, "why": "guest"})),
        ("event:5", None, json.dumps({"member_id": 2, "why": "guest"})),
    ]
    queued = dict(read("SELECT idempotency_key, delivered_at IS NOT NULL FROM outbox WHERE idempotency_key LIKE '%:%'"))
    assert (queued["ask:guest"], queued["given:guest"], queued["ask:member"], queued["ask:sent"]) == (1, 1, 0, 1)

    before = read(coordinators)
    _downgrade_to(settings, "0028_unregistered_guest_badges")
    assert read(coordinators) == before


def _queue_0029(settings: Settings, *rows: tuple[int | None, str, str, object]) -> None:
    """Queue ``(event_id, kind, key, payload)`` rows, with the payload as the app stores it."""
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            for event_id, kind, key, payload in rows:
                c.execute(
                    text(
                        "INSERT INTO outbox (household_id, event_id, kind, payload, idempotency_key, created_at, "
                        "updated_at, available_at, attempts) VALUES (1, :event, :kind, :payload, :key, :t, :t, :t, 0)"
                    ),
                    {
                        "event": event_id,
                        "kind": kind,
                        "key": key,
                        "payload": payload if isinstance(payload, str) else json.dumps(payload),
                        "t": STAMP,
                    },
                )
    finally:
        engine.dispose()


def _guest_on_a_decided_call(settings: Settings) -> None:
    """Event 3 is decided, and Pat, a guest, coordinates it. Event 2 has a member coordinating."""
    _upgrade_to(settings, "0028_unregistered_guest_badges")
    _populate_calls(settings)
    _execute(
        settings,
        "INSERT INTO member (id, household_id, display_name, email, role, can_cook, can_pickup, can_order, "
        "mute_dm_reminders, feedback_reminder, active, slack_link_locked, slack_user_id, created_at, updated_at) "
        "VALUES (2, 1, 'Pat', NULL, 'guest', 0, 0, 0, 0, 0, 1, 0, 'U07PAT', :t, :t)",
        "UPDATE event SET coordinator_id = 1 WHERE id = 2",
        "INSERT INTO event (id, household_id, kind, slot, date, state, run, version, opens_at, respond_deadline, "
        "reminder_minutes, vote_minutes, coordinator_id, created_at, updated_at) VALUES "
        "(3, 1, 'call', 'lunch', '2026-10-22', 'decided', 1, 1, :t, :t, 15, 45, 2, :t, :t)",
    )


def test_0029_rewrites_or_closes_each_queued_message_about_a_guest_coordinating(settings: Settings) -> None:
    """With real payloads: a guest's message loses coordinating and keeps their other roles; one
    that was only about coordinating is closed, and so is anything telling a coordinator what to
    do. Each row left reads, and renders, and says nobody coordinates. A member's rows survive."""
    from dataclasses import replace

    from dinnerbell.channels.slack import preview as samples
    from dinnerbell.channels.slack.messages import RenderContext, render
    from dinnerbell.domain import notifications as note
    from dinnerbell.domain.events import AssignmentRole
    from dinnerbell.domain.notifications import to_payload

    ctx = RenderContext(samples.BASE_URL, samples.DIRECTORY)
    pat, sam = note.PersonInfo(2, "Pat"), note.PersonInfo(1, "Sam")
    cook, lead = AssignmentRole.COOK, AssignmentRole.COORDINATOR
    event = replace(samples.DECIDED, coordinator=pat)
    decision = replace(samples.DECISION, assignments=(note.AssignmentInfo(lead, pat), note.AssignmentInfo(cook, sam)))
    member_event = replace(samples.DECIDED, coordinator=sam)
    rows: dict[str, tuple[int, note.Notification]] = {
        "guest:both": (3, note.AssignmentMade(event, 1, pat, (cook, lead), decision)),
        "guest:lead": (3, note.AssignmentMade(event, 2, pat, (lead,), decision)),
        "guest:cook": (3, note.AssignmentMade(event, 3, pat, (cook,), decision)),
        "guest:ask": (3, note.RolesToChoose(event, pat, decision, samples.ROLES_DUE)),
        "guest:given": (3, note.CoordinatingGiven(event, pat, sam, samples.ROLES_DUE)),
        "guest:vacated": (3, note.RoleVacated(event, pat, note.PersonInfo(9, "Jo"), (cook,))),
        "member:told": (3, note.AssignmentMade(event, 4, sam, (cook,), decision)),
        "member:update": (3, note.DecisionUpdated(event, decision)),
        "other:lead": (2, note.AssignmentMade(member_event, 5, sam, (cook, lead), decision)),
        "other:ask": (2, note.RolesToChoose(member_event, sam, decision, samples.ROLES_DUE)),
        "other:given": (2, note.CoordinatingGiven(member_event, sam, pat, samples.ROLES_DUE)),
        "other:vacated": (2, note.RoleVacated(member_event, sam, note.PersonInfo(9, "Jo"), (cook,))),
    }
    _guest_on_a_decided_call(settings)
    _queue_0029(settings, *((e, n.kind, key, to_payload(n)) for key, (e, n) in rows.items()))
    _upgrade_to(settings, "0029_guests_dont_coordinate")

    found = {key: (kind, payload, sent) for key, kind, payload, sent in _queued(settings) if key in rows}
    closed = {key for key, (_, _, sent) in found.items() if sent}
    assert closed == {"guest:lead", "guest:ask", "guest:given", "guest:vacated"}

    def decoded(key: str) -> note.AssignmentMade:
        kind, payload, _ = found[key]
        told = note.from_payload(kind, payload)
        assert isinstance(told, note.AssignmentMade)
        return told

    both, cook_only = decoded("guest:both"), decoded("guest:cook")
    assert both.roles == (cook,) and cook_only.roles == (cook,)
    assert both.event.coordinator is None
    assert "coordinating" not in json.dumps(render(both, ctx).payload()).lower()
    told = decoded("member:told")
    update = note.from_payload(found["member:update"][0], found["member:update"][1])
    assert isinstance(update, note.DecisionUpdated)
    assert told.event.coordinator is None and update.event.coordinator is None
    assert [a.role for a in told.decision.assignments] == [cook] == [a.role for a in update.decision.assignments]
    render(told, ctx), render(update, ctx)
    # A call a member coordinates: every row just as it was queued.
    for key in ("other:lead", "other:ask", "other:given", "other:vacated"):
        assert found[key][1] == json.loads(json.dumps(to_payload(rows[key][1]))), key
    assert decoded("other:lead").roles == (cook, lead)


@pytest.mark.parametrize(
    "payload",
    ['"a string"', "[1, 2]", "not json", "null", "7", '{"member": 5}', '{"member": {"id": [2]}, "roles": 5}'],
)
@pytest.mark.parametrize("kind", ["roles_to_choose", "assignment_made", "decision_updated"])
def test_0029_skips_a_row_it_cant_read(settings: Settings, kind: str, payload: str) -> None:
    """A row that isn't what it should be can't stop the upgrade: the migration leaves it as it was."""
    _guest_on_a_decided_call(settings)
    _queue_0029(settings, (3, kind, "odd:row", payload))
    _upgrade_to(settings, "0029_guests_dont_coordinate")
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            row = c.execute(text("SELECT payload, delivered_at FROM outbox WHERE idempotency_key = 'odd:row'")).one()
            coordinator = c.execute(text("SELECT coordinator_id FROM event WHERE id = 3")).scalar_one()
    finally:
        engine.dispose()
    assert (str(row[0]), row[1]) == (payload, None) and coordinator is None  # SQLite reads 7 as a number


def test_0029_with_no_guests_changes_nothing(settings: Settings) -> None:
    _upgrade_to(settings, "0028_unregistered_guest_badges")
    _populate_calls(settings)
    before = _snapshot(settings)
    _upgrade_to(settings, "0029_guests_dont_coordinate")
    assert _snapshot(settings) == before


def _contributions(settings: Settings) -> list[object]:
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            return list(c.execute(text("SELECT * FROM contribution ORDER BY id")).all())
    finally:
        engine.dispose()


def test_a_second_migrator_waits_then_reports_a_lock(settings: Settings, caplog: pytest.LogCaptureFixture) -> None:
    """Another process holding the write lock: the loser waits, then raises MigrationLocked
    instead of a raw "database is locked" (audit #14)."""
    import sqlite3

    from dinnerbell.db.migrate import MigrationLocked

    run_migrations(settings.sync_database_url, settings.database_path)
    holder = sqlite3.connect(settings.database_path, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        with pytest.raises(MigrationLocked) as caught:
            run_migrations(settings.sync_database_url, settings.database_path, busy_timeout_ms=50, attempts=2)
        assert "another Dinnerbell process" in str(caught.value)
        holder.execute("ROLLBACK")
        run_migrations(settings.sync_database_url, settings.database_path, busy_timeout_ms=50, attempts=2)
    finally:
        holder.close()


def test_migrate_command_exits_nonzero_when_locked(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    from dinnerbell import main as main_module
    from dinnerbell.db.migrate import MigrationLocked

    def locked(*_args: object, **_kwargs: object) -> None:
        raise MigrationLocked("The database is locked: another Dinnerbell process")

    monkeypatch.setattr(main_module, "run_migrations", locked)
    assert main_module._migrate(settings) is False


def test_the_alembic_cli_path_reports_a_lock_readably(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    import functools
    import sqlite3

    from alembic import command
    from alembic.config import Config

    from dinnerbell.db import migrate
    from dinnerbell.db.migrate import SCRIPT_LOCATION, MigrationLocked

    run_migrations(settings.sync_database_url, settings.database_path)
    # env.py imports migration_engine each time alembic runs it: shorten the wait.
    monkeypatch.setattr(migrate, "migration_engine", functools.partial(migrate.migration_engine, busy_timeout_ms=50))
    config = Config()
    config.set_main_option("script_location", str(SCRIPT_LOCATION))
    config.set_main_option("sqlalchemy.url", settings.sync_database_url)
    holder = sqlite3.connect(settings.database_path, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        with pytest.raises(MigrationLocked, match="another Dinnerbell process"):
            command.downgrade(config, "-1")
    finally:
        holder.close()


# 0026: a takeout pick's way is chosen (#178) ---------------------------------------------------------


def test_0026_marks_picks_someone_added_as_chosen_and_downgrade_drops_it(settings: Settings) -> None:
    """Up adds ``proposal.mode_chosen``: on for a pick someone added (a member's or an offer's,
    ``proposed_by`` set), so a call voting during the upgrade doesn't ask about it again, and off
    for a drawn pick. It keeps every proposal and the rows that refer to them. Down drops the
    column and changes no other row."""
    _upgrade_to(settings, "0025_usual_offers_done")
    _populate_calls(settings)
    _execute(
        settings,
        "INSERT INTO proposal (id, household_id, event_id, free_text, mode, rank, reasons, source, proposed_by, "
        "created_at) VALUES (2, 1, 2, 'Pho', 'delivery', 2, '[]', 'member', 1, :t)",
    )
    before = _rows_outside_m4(settings)
    assert len(before["proposal"]) == 2

    _upgrade_to(settings, "0026_proposal_mode_chosen")
    after = _rows_outside_m4(settings)
    assert [(row[0], row[-1]) for row in after["proposal"]] == [(1, 0), (2, 1)]  # drawn, then added
    assert [row[:-1] for row in after["proposal"]] == before["proposal"]  # the new column is last
    assert {k: v for k, v in after.items() if k != "proposal"} == {k: v for k, v in before.items() if k != "proposal"}
    _downgrade_to(settings, "0025_usual_offers_done")
    assert _rows_outside_m4(settings) == before


# 0027: away (#196) ------------------------------------------------------------------------------------


def test_0027_adds_empty_away_columns_and_downgrade_drops_them(settings: Settings) -> None:
    """Up adds ``member.away_first`` and ``away_last`` and ``response.away_until``, empty for every
    row, so nobody is away and no answer is an away out. Down drops them and changes no row."""
    _upgrade_to(settings, "0026_proposal_mode_chosen")
    _populate_calls(settings)
    before = _rows_outside_m4(settings)
    assert before["member"] and before["response"]

    _upgrade_to(settings, "0027_away")
    after = _rows_outside_m4(settings)
    assert {row[-2:] for row in after["member"]} == {(None, None)}
    assert {row[-1] for row in after["response"]} == {None}
    assert [row[:-2] for row in after["member"]] == before["member"]
    assert [row[:-1] for row in after["response"]] == before["response"]
    _downgrade_to(settings, "0026_proposal_mode_chosen")
    assert _rows_outside_m4(settings) == before


# 0030: light, dark, or auto (#231) --------------------------------------------------------------------


def _color_modes(settings: Settings) -> list[tuple[object, ...]]:
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            return [tuple(r) for r in c.execute(text("SELECT id, color_mode FROM member ORDER BY id"))]
    finally:
        engine.dispose()


def test_0030_puts_everyone_on_auto_refuses_other_modes_and_downgrade_drops_it(settings: Settings) -> None:
    """Up adds ``member.color_mode``, auto for every member and guest already there and for anyone
    added later, and refuses a mode that isn't auto, light, or dark. Down drops the column and
    changes no other row."""
    _upgrade_to(settings, "0029_guests_dont_coordinate")
    _populate_calls(settings)
    _execute(
        settings,
        "INSERT INTO member (id, household_id, display_name, email, role, can_cook, can_pickup, can_order, "
        "mute_dm_reminders, feedback_reminder, active, slack_link_locked, created_at, updated_at) "
        "VALUES (2, 1, 'Pat', NULL, 'guest', 0, 0, 0, 0, 0, 1, 0, :t, :t)",
    )
    before = _rows_outside_m4(settings)

    _upgrade_to(settings, "0030_color_mode")
    assert _color_modes(settings) == [(1, "auto"), (2, "auto")]
    after = _rows_outside_m4(settings)
    assert [row[:-1] for row in after["member"]] == before["member"]  # the new column is last
    assert {k: v for k, v in after.items() if k != "member"} == {k: v for k, v in before.items() if k != "member"}
    _execute(
        settings,
        "INSERT INTO member (id, household_id, display_name, email, role, can_cook, can_pickup, can_order, "
        "mute_dm_reminders, feedback_reminder, active, slack_link_locked, created_at, updated_at) "
        "VALUES (3, 1, 'Lee', 'lee@example.com', 'member', 0, 0, 0, 0, 0, 1, 0, :t, :t)",
        "UPDATE member SET color_mode = 'dark' WHERE id = 2",
    )
    assert _color_modes(settings) == [(1, "auto"), (2, "dark"), (3, "auto")]
    with pytest.raises(IntegrityError, match="ck_member_color_mode"):
        _execute(settings, "UPDATE member SET color_mode = 'Dark' WHERE id = 1")
    _execute(settings, "DELETE FROM member WHERE id = 3", "UPDATE member SET color_mode = 'auto' WHERE id = 2")

    _downgrade_to(settings, "0029_guests_dont_coordinate")
    assert _rows_outside_m4(settings) == before
    _upgrade_to(settings, "0030_color_mode")
    assert _color_modes(settings) == [(1, "auto"), (2, "auto")]


def _member_schema(settings: Settings) -> str:
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            sql: str = c.execute(text("SELECT sql FROM sqlite_master WHERE name = 'member'")).scalar_one()
            return sql
    finally:
        engine.dispose()


def test_0030_downgrades_after_a_later_revision_rebuilds_member(settings: Settings) -> None:
    """A later revision that rebuilds ``member`` in batch mode turns the column's check into a
    table constraint, which SQLite won't drop a column from in place. 0030's downgrade still
    drops the column and its check, keeps the role check, and changes no other row."""
    from alembic.operations import Operations

    from dinnerbell.db.migrate import migration_engine

    _upgrade_to(settings, "0029_guests_dont_coordinate")
    _populate_calls(settings)
    before = _rows_outside_m4(settings)
    _upgrade_to(settings, "0030_color_mode")
    engine = migration_engine(settings.sync_database_url)
    try:
        with (
            engine.begin() as c,
            Operations(MigrationContext.configure(c)).batch_alter_table("member", recreate="always"),
        ):
            pass  # a later revision's rebuild, changing nothing
    finally:
        engine.dispose()
    # The rebuild moved the check off the column into a table-level clause of its own.
    clauses = [line.strip().rstrip(",") for line in _member_schema(settings).splitlines()]
    assert "color_mode VARCHAR(5) DEFAULT 'auto' NOT NULL" in clauses
    assert "CONSTRAINT ck_member_color_mode CHECK (color_mode IN ('auto', 'light', 'dark'))" in clauses

    _downgrade_to(settings, "0029_guests_dont_coordinate")
    schema = _member_schema(settings)
    assert "color_mode" not in schema and "ck_member_role" in schema and "ck_member_email" in schema
    assert _rows_outside_m4(settings) == before
    _upgrade_to(settings, "0030_color_mode")
    assert _color_modes(settings)[0] == (1, "auto")


def test_0031_adds_the_assistant_tables_and_downgrade_drops_them(settings: Settings) -> None:
    """The assistant's usage and conversations (ADR 0009) start empty; a downgrade drops them."""
    _upgrade_to(settings, "0030_color_mode")
    engine = create_engine(settings.sync_database_url)
    try:
        assert not M6_TABLES & set(inspect(engine).get_table_names())
        run_migrations(settings.sync_database_url, settings.database_path)
        inspector = inspect(engine)
        assert set(inspector.get_table_names()) >= M6_TABLES
        with engine.connect() as c:
            assert c.execute(text("SELECT count(*) FROM assistant_usage")).scalar_one() == 0
            assert c.execute(text("SELECT count(*) FROM assistant_conversation")).scalar_one() == 0
        _downgrade_to(settings, "0030_color_mode")
        assert not M6_TABLES & set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_0032_adds_the_assistant_drafts_table_and_downgrade_drops_it(settings: Settings) -> None:
    """The assistant's drafts (ADR 0009) start empty; a downgrade drops them."""
    _upgrade_to(settings, "0031_assistant")
    engine = create_engine(settings.sync_database_url)
    try:
        assert not M6_DRAFT_TABLES & set(inspect(engine).get_table_names())
        run_migrations(settings.sync_database_url, settings.database_path)
        assert set(inspect(engine).get_table_names()) >= M6_DRAFT_TABLES
        with engine.connect() as c:
            assert c.execute(text("SELECT count(*) FROM assistant_draft")).scalar_one() == 0
            table = c.execute(text("SELECT sql FROM sqlite_master WHERE name = 'assistant_draft'")).scalar_one()
        assert "AUTOINCREMENT" in table  # a purge that empties it never lets an ID come back
        _downgrade_to(settings, "0031_assistant")
        assert not M6_DRAFT_TABLES & set(inspect(engine).get_table_names())
        assert set(inspect(engine).get_table_names()) >= M6_TABLES
    finally:
        engine.dispose()


def test_0033_marks_no_earlier_draft_confirmed_and_downgrade_drops_it(settings: Settings) -> None:
    """Up adds ``assistant_draft.confirmed_at``, empty for every draft saved before it, so none
    of them opens an import link. Down drops it and changes no row."""
    _upgrade_to(settings, "0032_assistant_drafts")
    _populate_calls(settings)
    _execute(
        settings,
        "INSERT INTO assistant_draft (household_id, member_id, conversation_key, kind, payload, title, lines, "
        "created_at, expires_at, used_at) SELECT household_id, id, 'web:' || id, 'catalog', '{}', 'Add', '[]', "
        ":t, :t, :t FROM member",
    )
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            before = [tuple(r) for r in c.execute(text("SELECT * FROM assistant_draft ORDER BY id"))]
        assert before
        _upgrade_to(settings, "0033_assistant_draft_confirmed")
        with engine.connect() as c:
            after = [tuple(r) for r in c.execute(text("SELECT * FROM assistant_draft ORDER BY id"))]
        assert [row[:-1] for row in after] == before and {row[-1] for row in after} == {None}
        _downgrade_to(settings, "0032_assistant_drafts")
        with engine.connect() as c:
            assert [tuple(r) for r in c.execute(text("SELECT * FROM assistant_draft ORDER BY id"))] == before
    finally:
        engine.dispose()


DRAFT_INSERT = (
    "INSERT INTO assistant_draft (household_id, member_id, conversation_key, kind, payload, title, lines, "
    "created_at, expires_at) SELECT household_id, id, 'web:' || id, :kind, '{}', 'Draft', '[]', :t, :t FROM member"
)


def _drafts(settings: Settings) -> tuple[str, list[tuple[object, ...]]]:
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            sql = c.execute(text("SELECT sql FROM sqlite_master WHERE name = 'assistant_draft'")).scalar_one()
            return sql, [tuple(r) for r in c.execute(text("SELECT * FROM assistant_draft ORDER BY id"))]
    finally:
        engine.dispose()


def test_0034_lets_drafts_hold_call_actions_keeps_every_row_and_never_reuses_an_id(settings: Settings) -> None:
    """Up widens ``assistant_draft.kind`` to the call actions (#251), keeping every draft and the
    AUTOINCREMENT high-water mark: a draft deleted before the upgrade never gives its ID to a new
    one. Down deletes the call-action drafts, which the old check can't store, and keeps the rest."""
    _upgrade_to(settings, "0033_assistant_draft_confirmed")
    _populate_calls(settings)
    _execute(settings, DRAFT_INSERT.replace(":kind", "'catalog'"))
    sql, before = _drafts(settings)
    assert before and "'answer'" not in sql
    with pytest.raises(IntegrityError):
        _execute(settings, DRAFT_INSERT.replace(":kind", "'answer'"))
    newest = max(int(str(row[0])) for row in before)
    _execute(settings, f"DELETE FROM assistant_draft WHERE id = {newest}")  # noqa: S608 - an integer

    _upgrade_to(settings, "0034_assistant_call_actions")
    sql, after = _drafts(settings)
    assert "AUTOINCREMENT" in sql and after == before[:-1]
    for kind in ("answer", "vote", "suggestion", "role", "offer_off", "guest", "guest_answer", "call"):
        _execute(settings, DRAFT_INSERT.replace(":kind", f"'{kind}'"))
    _, added = _drafts(settings)
    assert min(int(str(row[0])) for row in added[len(after) :]) == newest + 1

    _downgrade_to(settings, "0033_assistant_draft_confirmed")
    sql, down = _drafts(settings)
    assert "AUTOINCREMENT" in sql and "'answer'" not in sql and down == after


def test_0035_lets_drafts_hold_own_data_keeps_every_row_and_never_reuses_an_id(settings: Settings) -> None:
    """Up widens ``assistant_draft.kind`` to the member's own data (#253), keeping every draft,
    call actions included, and the AUTOINCREMENT high-water mark. Down deletes the own-data
    drafts, which the old check can't store, and keeps the rest."""
    _upgrade_to(settings, "0034_assistant_call_actions")
    _populate_calls(settings)
    _execute(settings, DRAFT_INSERT.replace(":kind", "'catalog'"), DRAFT_INSERT.replace(":kind", "'vote'"))
    sql, before = _drafts(settings)
    assert before and "'preference'" not in sql
    with pytest.raises(IntegrityError):
        _execute(settings, DRAFT_INSERT.replace(":kind", "'preference'"))
    newest = max(int(str(row[0])) for row in before)
    _execute(settings, f"DELETE FROM assistant_draft WHERE id = {newest}")  # noqa: S608 - an integer

    _upgrade_to(settings, "0035_assistant_own_data")
    sql, after = _drafts(settings)
    assert "AUTOINCREMENT" in sql and after == before[:-1]
    for kind in ("preference", "feedback", "away"):
        _execute(settings, DRAFT_INSERT.replace(":kind", f"'{kind}'"))
    _, added = _drafts(settings)
    assert min(int(str(row[0])) for row in added[len(after) :]) == newest + 1
    with pytest.raises(IntegrityError):
        _execute(settings, DRAFT_INSERT.replace(":kind", "'stance'"))

    _downgrade_to(settings, "0034_assistant_call_actions")
    sql, down = _drafts(settings)
    assert "AUTOINCREMENT" in sql and "'preference'" not in sql and down == after


def test_0036_lets_drafts_hold_coordinating_keeps_every_row_and_never_reuses_an_id(settings: Settings) -> None:
    """Up widens ``assistant_draft.kind`` to coordinating (#252), keeping every draft, own data
    included, and the AUTOINCREMENT high-water mark. Down deletes the coordinating drafts, which
    the old check can't store, and keeps the rest."""
    _upgrade_to(settings, "0035_assistant_own_data")
    _populate_calls(settings)
    _execute(settings, DRAFT_INSERT.replace(":kind", "'catalog'"), DRAFT_INSERT.replace(":kind", "'away'"))
    sql, before = _drafts(settings)
    assert before and "'decide'" not in sql
    with pytest.raises(IntegrityError):
        _execute(settings, DRAFT_INSERT.replace(":kind", "'decide'"))
    newest = max(int(str(row[0])) for row in before)
    _execute(settings, f"DELETE FROM assistant_draft WHERE id = {newest}")  # noqa: S608 - an integer

    _upgrade_to(settings, "0036_assistant_coordinating")
    sql, after = _drafts(settings)
    assert "AUTOINCREMENT" in sql and after == before[:-1]
    for kind in ("decide", "shuffle", "plan", "hand_off", "mark_done", "call_off"):
        _execute(settings, DRAFT_INSERT.replace(":kind", f"'{kind}'"))
    _, added = _drafts(settings)
    assert min(int(str(row[0])) for row in added[len(after) :]) == newest + 1
    with pytest.raises(IntegrityError):
        _execute(settings, DRAFT_INSERT.replace(":kind", "'lock'"))

    _downgrade_to(settings, "0035_assistant_own_data")
    sql, down = _drafts(settings)
    assert "AUTOINCREMENT" in sql and "'decide'" not in sql and down == after


def test_0037_lets_drafts_hold_catalog_edits_and_meals_keeps_every_row_and_never_reuses_an_id(
    settings: Settings,
) -> None:
    """Up widens ``assistant_draft.kind`` to catalog edits and the meal log (#254), keeping every
    draft, coordinating included, and the AUTOINCREMENT high-water mark. Down deletes the new
    kinds' drafts, which the old check can't store, and keeps the rest."""
    _upgrade_to(settings, "0036_assistant_coordinating")
    _populate_calls(settings)
    _execute(settings, DRAFT_INSERT.replace(":kind", "'catalog'"), DRAFT_INSERT.replace(":kind", "'decide'"))
    sql, before = _drafts(settings)
    assert before and "'item_edit'" not in sql
    with pytest.raises(IntegrityError):
        _execute(settings, DRAFT_INSERT.replace(":kind", "'item_edit'"))
    newest = max(int(str(row[0])) for row in before)
    _execute(settings, f"DELETE FROM assistant_draft WHERE id = {newest}")  # noqa: S608 - an integer

    _upgrade_to(settings, "0037_assistant_catalog_edits")
    sql, after = _drafts(settings)
    assert "AUTOINCREMENT" in sql and after == before[:-1]
    for kind in ("item_edit", "item_active", "meal_log", "meal_edit", "meal_delete"):
        _execute(settings, DRAFT_INSERT.replace(":kind", f"'{kind}'"))
    _, added = _drafts(settings)
    assert min(int(str(row[0])) for row in added[len(after) :]) == newest + 1
    with pytest.raises(IntegrityError):
        _execute(settings, DRAFT_INSERT.replace(":kind", "'item'"))

    _downgrade_to(settings, "0036_assistant_coordinating")
    sql, down = _drafts(settings)
    assert "AUTOINCREMENT" in sql and "'item_edit'" not in sql and down == after


SHOWN_INSERT = "INSERT INTO shown_place (household_id, event_id, run, item_id, shuffle) VALUES (1, 2, 2, 1, :n)"


def test_0038_adds_the_shown_places_table_and_downgrade_drops_it(settings: Settings) -> None:
    """Up adds ``shown_place`` (#290), empty, with one row per place a call's run showed, and
    changes no other row. Down drops it, with what it held, and gives back the 0037 rows."""
    _upgrade_to(settings, "0037_assistant_catalog_edits")
    _populate_calls(settings)
    before = _snapshot(settings)
    engine = create_engine(settings.sync_database_url)
    try:
        assert not SHUFFLE_TABLES & set(inspect(engine).get_table_names())
        _upgrade_to(settings, "0038_shown_places")
        assert set(inspect(engine).get_table_names()) >= SHUFFLE_TABLES
        with engine.connect() as c:
            assert c.execute(text("SELECT count(*) FROM shown_place")).scalar_one() == 0
        assert _snapshot(settings) == before
        _execute(settings, SHOWN_INSERT.replace(":n", "0"))
        with pytest.raises(IntegrityError):  # a place once per run
            _execute(settings, SHOWN_INSERT.replace(":n", "1"))
        _execute(settings, SHOWN_INSERT.replace(":n", "1").replace("2, 2, 1", "2, 3, 1"))  # the next run's own

        _downgrade_to(settings, "0037_assistant_catalog_edits")
        assert not SHUFFLE_TABLES & set(inspect(engine).get_table_names())
        assert _snapshot(settings) == before
    finally:
        engine.dispose()


def test_0039_lets_drafts_hold_needs_and_can_usually_keeps_every_row_and_never_reuses_an_id(
    settings: Settings,
) -> None:
    """Up widens ``assistant_draft.kind`` to the member's dietary needs and **I can usually**
    (#278), keeping every draft and the AUTOINCREMENT high-water mark. Down deletes the new kinds'
    drafts, which the old check can't store, and keeps the rest."""
    _upgrade_to(settings, "0038_shown_places")
    _populate_calls(settings)
    _execute(settings, DRAFT_INSERT.replace(":kind", "'away'"), DRAFT_INSERT.replace(":kind", "'meal_log'"))
    sql, before = _drafts(settings)
    assert before and "'needs'" not in sql
    with pytest.raises(IntegrityError):
        _execute(settings, DRAFT_INSERT.replace(":kind", "'needs'"))
    newest = max(int(str(row[0])) for row in before)
    _execute(settings, f"DELETE FROM assistant_draft WHERE id = {newest}")  # noqa: S608 - an integer

    _upgrade_to(settings, "0039_assistant_needs")
    sql, after = _drafts(settings)
    assert "AUTOINCREMENT" in sql and after == before[:-1]
    for kind in ("needs", "can_usually"):
        _execute(settings, DRAFT_INSERT.replace(":kind", f"'{kind}'"))
    _, added = _drafts(settings)
    assert min(int(str(row[0])) for row in added[len(after) :]) == newest + 1
    with pytest.raises(IntegrityError):
        _execute(settings, DRAFT_INSERT.replace(":kind", "'capabilities'"))

    _downgrade_to(settings, "0038_shown_places")
    sql, down = _drafts(settings)
    assert "AUTOINCREMENT" in sql and "'needs'" not in sql and down == after


def _needs(settings: Settings) -> dict[int, list[int]]:
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            rows = c.execute(text("SELECT id, dietary_needs FROM member ORDER BY id")).all()
    finally:
        engine.dispose()
    return {int(member_id): json.loads(needs) for member_id, needs in rows}


def test_0040_keeps_only_dietary_needs_that_name_one_of_the_households_dietary_tags(settings: Settings) -> None:
    """Up drops IDs a past tag merge left in members' dietary needs (#298): a removed tag, a tag
    of another kind, and another household's dietary tag. It keeps the rest. Down changes nothing."""
    _upgrade_to(settings, "0039_assistant_needs")
    _populate_calls(settings)
    _execute(
        settings,
        "INSERT INTO household (id, name, timezone, settings, created_at) VALUES (2, 'Other', 'UTC', '{}', :t)",
        "INSERT INTO tag (id, household_id, kind, name, name_key, created_at) VALUES "
        "(10, 1, 'dietary', 'Vegan', 'vegan', :t), (11, 1, 'cuisine', 'Lao', 'lao', :t), "
        "(12, 2, 'dietary', 'Halal', 'halal', :t), (13, 1, 'dietary', 'Kosher', 'kosher', :t)",
        "INSERT INTO member (id, household_id, display_name, email, role, can_cook, can_pickup, can_order, "
        "mute_dm_reminders, feedback_reminder, active, slack_link_locked, created_at, updated_at) "
        "VALUES (2, 1, 'Alex', 'alex@example.com', 'member', 0, 0, 0, 0, 0, 1, 0, :t, :t)",
        "UPDATE member SET dietary_needs = '[99, 11, 10, 12]' WHERE id = 1",
        "UPDATE member SET dietary_needs = '[13, 10]' WHERE id = 2",
        "INSERT INTO member (id, household_id, display_name, email, role, can_cook, can_pickup, can_order, "
        "mute_dm_reminders, feedback_reminder, active, slack_link_locked, created_at, updated_at, dietary_needs) "
        "VALUES (3, 1, 'Robin', NULL, 'guest', 0, 0, 0, 0, 0, 0, 0, :t, :t, 'null'), "
        "(4, 1, 'Kim', NULL, 'guest', 0, 0, 0, 0, 0, 1, 0, :t, :t, '[10, \"x\"]'), "
        "(5, 1, 'Lee', NULL, 'guest', 0, 0, 0, 0, 0, 1, 0, :t, :t, '[10, 10]'), "
        "(6, 1, 'Max', NULL, 'guest', 0, 0, 0, 0, 0, 1, 0, :t, :t, '[10.0, [10]]')",
    )
    _upgrade_to(settings, "0040_orphan_dietary_needs")
    expected = {1: [10], 2: [13, 10], 3: [], 4: [10], 5: [10], 6: []}  # an untouched list keeps its order
    assert _needs(settings) == expected
    _downgrade_to(settings, "0039_assistant_needs")
    assert _needs(settings) == expected


# 0041: Slack, the web app, or both (#138) ----------------------------------------------------------


def _notify_via(settings: Settings) -> list[tuple[object, ...]]:
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            return [tuple(r) for r in c.execute(text("SELECT id, notify_via FROM member ORDER BY id"))]
    finally:
        engine.dispose()


def test_0041_leaves_everyone_unchosen_refuses_other_values_and_downgrade_drops_it(settings: Settings) -> None:
    """Up adds ``member.notify_via``, null for every member and guest already there and for anyone
    added later, so each one's default still comes from their Slack link, and refuses a value
    that isn't slack, web, or both. Down drops the column and changes no other row."""
    _upgrade_to(settings, "0040_orphan_dietary_needs")
    _populate_calls(settings)
    _execute(
        settings,
        "INSERT INTO member (id, household_id, display_name, email, role, can_cook, can_pickup, can_order, "
        "mute_dm_reminders, feedback_reminder, active, slack_link_locked, created_at, updated_at) "
        "VALUES (2, 1, 'Pat', NULL, 'guest', 0, 0, 0, 0, 0, 1, 0, :t, :t)",
    )
    before = _rows_outside_m4(settings)

    _upgrade_to(settings, "0041_notify_via")
    assert _notify_via(settings) == [(1, None), (2, None)]
    after = _rows_outside_m4(settings)
    assert [row[:-1] for row in after["member"]] == before["member"]  # the new column is last
    assert {k: v for k, v in after.items() if k != "member"} == {k: v for k, v in before.items() if k != "member"}
    _execute(
        settings,
        "INSERT INTO member (id, household_id, display_name, email, role, can_cook, can_pickup, can_order, "
        "mute_dm_reminders, feedback_reminder, active, slack_link_locked, created_at, updated_at) "
        "VALUES (3, 1, 'Lee', 'lee@example.com', 'member', 0, 0, 0, 0, 0, 1, 0, :t, :t)",
        "UPDATE member SET notify_via = 'web' WHERE id = 1",
        "UPDATE member SET notify_via = 'both' WHERE id = 3",
    )
    assert _notify_via(settings) == [(1, "web"), (2, None), (3, "both")]
    for value in ("Web", "push", ""):
        with pytest.raises(IntegrityError, match="ck_member_notify_via"):
            _execute(settings, f"UPDATE member SET notify_via = '{value}' WHERE id = 1")  # noqa: S608 - constants
    _execute(settings, "DELETE FROM member WHERE id = 3")

    _downgrade_to(settings, "0040_orphan_dietary_needs")
    schema = _member_schema(settings)
    assert "notify_via" not in schema and "ck_member_color_mode" in schema and "ck_member_role" in schema
    assert _rows_outside_m4(settings) == before
    _upgrade_to(settings, "0041_notify_via")
    assert _notify_via(settings) == [(1, None), (2, None)]


# 0042: Sign in with a code, and Devices (#138) -------------------------------------------------
# If another revision lands first, renumber these two and nothing else.
CODES_REVISION = "0042_sign_in_codes"
BEFORE_CODES = "0041_notify_via"


def _sessions(settings: Settings) -> list[tuple[object, ...]]:
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            return [tuple(r) for r in c.execute(text("SELECT * FROM session ORDER BY id"))]
    finally:
        engine.dispose()


def test_0042_names_and_labels_every_session_and_downgrade_drops_codes(settings: Settings) -> None:
    """Up adds ``sign_in_code``, empty, and ``member.code_signed_in_at``, null for everyone, and
    gives every session a random public ID, never its token hash, and the label "Unknown
    device", signing nobody out. Down drops all of it, and every session and member stays as it
    was."""
    _upgrade_to(settings, BEFORE_CODES)
    _populate_calls(settings)
    _execute(
        settings,
        "INSERT INTO session (id, household_id, member_id, created_at, expires_at, last_seen) "
        "VALUES ('" + "a" * 64 + "', 1, 1, :t, :t, :t), ('" + "b" * 64 + "', 1, 1, :t, :t, :t)",
    )
    before = _rows_outside_m4(settings)
    sessions_before = _sessions(settings)

    _upgrade_to(settings, CODES_REVISION)
    assert "sign_in_code" in _tables(settings)
    after = _sessions(settings)
    assert [row[:-2] for row in after] == sessions_before  # the two new columns are last
    public_ids = [row[-2] for row in after]
    assert len(set(public_ids)) == 2 and all(isinstance(p, str) and len(p) == 22 for p in public_ids)
    assert not {row[0] for row in after} & set(public_ids)
    assert [row[-1] for row in after] == ["Unknown device", "Unknown device"]
    rest = _rows_outside_m4(settings)
    assert [row[:-1] for row in rest["member"]] == before["member"]  # code_signed_in_at is last
    assert [row[-1] for row in rest["member"]] == [None] * len(before["member"])
    ours = {"session", "member"}
    assert {k: v for k, v in rest.items() if k not in ours} == {k: v for k, v in before.items() if k not in ours}
    with pytest.raises(IntegrityError, match=r"session\.public_id"):
        _execute(settings, f"UPDATE session SET public_id = '{public_ids[0]}' WHERE id = '{'b' * 64}'")  # noqa: S608
    with pytest.raises(IntegrityError, match=r"session\.device"):
        _execute(settings, "UPDATE session SET device = NULL")
    _execute(
        settings,
        "INSERT INTO sign_in_code (household_id, member_id, code_hash, created_by, created_at, expires_at) "
        "VALUES (1, 1, '" + "c" * 64 + "', 1, :t, :t)",
    )
    with pytest.raises(IntegrityError, match=r"sign_in_code\.member_id"):
        _execute(
            settings,
            "INSERT INTO sign_in_code (household_id, member_id, code_hash, created_at, expires_at) "
            "VALUES (1, 1, '" + "d" * 64 + "', :t, :t)",
        )

    _execute(settings, "UPDATE member SET code_signed_in_at = :t WHERE id = 1")
    _downgrade_to(settings, BEFORE_CODES)
    assert "sign_in_code" not in _tables(settings) and "code_signed_in_at" not in _member_schema(settings)
    assert "ck_member_notify_via" in _member_schema(settings)
    assert _sessions(settings) == sessions_before
    assert _rows_outside_m4(settings) == before
    _upgrade_to(settings, CODES_REVISION)
    assert [row[:-2] for row in _sessions(settings)] == sessions_before


# 0043: web push (#138) -----------------------------------------------------------------------------

PUSH_REVISION, BEFORE_PUSH = "0043_web_push", "0042_sign_in_codes"
SESSION_ROW = (
    "INSERT INTO session (id, household_id, member_id, created_at, expires_at, last_seen, public_id, device) "
    "VALUES ('{id}', 1, 1, :t, :t, :t, '{public}', 'iPhone · Safari')"
)
"""The push tables' revision and the one before it. If another revision lands first, renumber the
file and change these two names; nothing else here names a revision."""


def test_0043_adds_empty_push_tables_that_follow_their_rows_and_downgrade_drops_them(settings: Settings) -> None:
    """Up adds ``push_subscription`` and ``push_queue``, empty, and touches no other row. A push
    goes with its outbox row, its device, and its member; a device goes with its session. Down
    drops both and changes no other row."""
    _upgrade_to(settings, BEFORE_PUSH)
    _populate_calls(settings)
    _execute(
        settings,
        "INSERT INTO outbox (id, household_id, event_id, kind, payload, idempotency_key, created_at, updated_at, "
        "available_at, attempts) VALUES (99, 1, NULL, 'guest_joined', '{}', 'join:9:admin1', :t, :t, :t, 0)",
    )
    before = _rows_outside_m4(settings)

    _upgrade_to(settings, PUSH_REVISION)
    assert _rows_outside_m4(settings) == before
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            c.execute(text("PRAGMA foreign_keys = ON"))
            assert c.execute(text("SELECT count(*) FROM push_subscription")).scalar() == 0
            c.execute(
                text(SESSION_ROW.format(id="s1", public="p1")),
                {"t": STAMP},
            )
            c.execute(
                text(
                    "INSERT INTO push_subscription (id, household_id, member_id, session_id, endpoint, p256dh, auth, "
                    "created_at) VALUES (1, 1, 1, 's1', 'https://fcm.googleapis.com/fcm/send/a', 'k', 'a', :t)"
                ),
                {"t": STAMP},
            )
            push = (
                "INSERT INTO push_queue (household_id, outbox_id, subscription_id, member_id, created_at, "
                "available_at, attempts) VALUES (1, 99, 1, 1, :t, :t, 0)"
            )
            c.execute(text(push), {"t": STAMP})
            with pytest.raises(IntegrityError, match="UNIQUE"):
                c.execute(text(push), {"t": STAMP})  # one push per outbox row and device
            c.execute(text("DELETE FROM outbox WHERE id = 99"))
            assert c.execute(text("SELECT count(*) FROM push_queue")).scalar() == 0
            c.execute(text("DELETE FROM session WHERE id = 's1'"))  # signing out ends the device's pushes
            assert c.execute(text("SELECT count(*) FROM push_subscription")).scalar() == 0
    finally:
        engine.dispose()

    _downgrade_to(settings, BEFORE_PUSH)
    engine = create_sync_engine(settings.sync_database_url)
    try:
        names = set(inspect(engine).get_table_names())
    finally:
        engine.dispose()
    assert not names & PUSH_TABLES
    _upgrade_to(settings, PUSH_REVISION)


def _push_rows(settings: Settings) -> dict[str, list[tuple[object, ...]]]:
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            return {t: [tuple(r) for r in c.execute(text(f"SELECT * FROM {t} ORDER BY id"))] for t in PUSH_TABLES}  # noqa: S608
    finally:
        engine.dispose()


def test_a_rebuild_of_session_keeps_every_push_device_and_its_cascade(settings: Settings) -> None:
    """0042 rebuilds ``session`` in batch mode, and a later revision may again. Rebuilt the way
    migrations run (foreign keys off), the table that ``push_subscription.session_id`` refers to
    is the new ``session``: every device and push stays, nothing dangles, and signing out still
    deletes the device and its pushes."""
    from alembic.operations import Operations

    _upgrade_to(settings, PUSH_REVISION)
    _populate_calls(settings)
    _execute(
        settings,
        SESSION_ROW.format(id="s1", public="p1"),
        SESSION_ROW.format(id="s2", public="p2"),
        "INSERT INTO outbox (id, household_id, event_id, kind, payload, idempotency_key, created_at, updated_at, "
        "available_at, attempts) VALUES (99, 1, NULL, 'guest_joined', '{}', 'join:9:admin1', :t, :t, :t, 0)",
        "INSERT INTO push_subscription (id, household_id, member_id, session_id, endpoint, p256dh, auth, created_at) "
        "VALUES (1, 1, 1, 's1', 'https://fcm.googleapis.com/fcm/send/a', 'k', 'a', :t), "
        "(2, 1, 1, 's2', 'https://fcm.googleapis.com/fcm/send/b', 'k', 'a', :t)",
        "INSERT INTO push_queue (household_id, outbox_id, subscription_id, member_id, created_at, available_at, "
        "attempts) VALUES (1, 99, 1, 1, :t, :t, 0), (1, 99, 2, 1, :t, :t, 0)",
    )
    before = _rows_outside_m4(settings)
    pushes_before = _push_rows(settings)
    assert len(pushes_before["push_subscription"]) == 2 and len(pushes_before["push_queue"]) == 2

    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            c.exec_driver_sql("PRAGMA foreign_keys = OFF")
            with Operations(MigrationContext.configure(c)).batch_alter_table("session", recreate="always"):
                pass
            c.commit()
        with engine.begin() as c:
            c.exec_driver_sql("PRAGMA foreign_keys = ON")
            assert c.exec_driver_sql("PRAGMA foreign_key_check").all() == []
            refers = c.exec_driver_sql("SELECT sql FROM sqlite_master WHERE name = 'push_subscription'").scalar_one()
            assert 'REFERENCES "session"' in refers or "REFERENCES session" in refers
    finally:
        engine.dispose()
    assert _rows_outside_m4(settings) == before
    assert _push_rows(settings) == pushes_before

    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            c.exec_driver_sql("PRAGMA foreign_keys = ON")
            c.exec_driver_sql("DELETE FROM session WHERE id = 's1'")
            assert c.exec_driver_sql("SELECT id FROM push_subscription").all() == [(2,)]
            assert c.exec_driver_sql("SELECT subscription_id FROM push_queue").all() == [(2,)]
    finally:
        engine.dispose()


WEATHER_REVISION = "0044_local_weather"


def test_0044_adds_an_empty_local_weather_table_and_downgrade_drops_it(settings: Settings) -> None:
    """Up adds ``local_weather``, empty, and touches no other row, so every household keeps the
    seasonal weather until an admin turns local weather on (ADR 0011). Down drops it and changes
    no other row."""
    _upgrade_to(settings, PUSH_REVISION)
    _populate_calls(settings)
    before = _rows_outside_m4(settings)

    _upgrade_to(settings, WEATHER_REVISION)
    assert _rows_outside_m4(settings) == before
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            assert c.execute(text("SELECT count(*) FROM local_weather")).scalar() == 0
            c.execute(
                text(
                    "INSERT INTO local_weather (household_id, enabled, postal_code, country, latitude, longitude, "
                    "place, updated_at) VALUES (1, 1, '12345', 'US', 40.1, -75.2, 'Elmford, Northshire', :t)"
                ),
                {"t": STAMP},
            )
    finally:
        engine.dispose()

    _downgrade_to(settings, PUSH_REVISION)
    assert "local_weather" not in _tables(settings)
    assert _rows_outside_m4(settings) == before
    _upgrade_to(settings, WEATHER_REVISION)


# 0045: proposal IDs are never reused (#330) -------------------------------------------------------

PROPOSAL_REVISION = "0045_proposal_autoincrement"
MORE_PICKS = (
    "INSERT INTO catalog_item (id, household_id, kind, name, name_key, modes, active, created_at, updated_at) "
    "VALUES (2, 1, 'restaurant', 'Y', 'y', '[\"pickup\", \"delivery\"]', 1, :t, :t)",
    "INSERT INTO proposal (id, household_id, event_id, item_id, free_text, mode, rank, reasons, source, "
    "mode_chosen, created_at) VALUES (2, 1, 2, NULL, 'Soup', 'cook', 2, '[]', 'member', 0, :t), "
    "(7, 1, 2, 2, NULL, 'delivery', 3, '[\"Nobody had it lately.\"]', 'system', 1, :t)",
    "INSERT INTO vote (household_id, event_id, proposal_id, member_id, created_at) VALUES (1, 2, 7, 1, :t)",
)


def _proposal_schema(settings: Settings) -> dict[str, object]:
    """``proposal``'s table SQL, its indexes, and every foreign key to and from it."""
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            sql = c.execute(text("SELECT sql FROM sqlite_master WHERE name = 'proposal'")).scalar_one()
            indexes = c.execute(
                text("SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'proposal' ORDER BY name")
            ).all()
            # A rebuild may list the keys in another order, which numbers them differently.
            keys = {
                t: sorted(tuple(k[2:]) for k in c.exec_driver_sql(f"PRAGMA foreign_key_list({t})").all())
                for t in ("proposal", "vote")
            }
            assert c.execute(text("PRAGMA foreign_key_check")).all() == []
    finally:
        engine.dispose()
    lines = (line.strip().rstrip(",") for line in sql.splitlines())
    constraints = sorted(line for line in lines if "CONSTRAINT" in line and "PRIMARY KEY" not in line)
    return {"sql": sql, "indexes": indexes, "keys": keys, "constraints": constraints}


def test_0045_rebuilds_proposal_without_losing_a_row_and_never_reuses_an_id(settings: Settings) -> None:
    """Up rebuilds ``proposal`` with AUTOINCREMENT, keeping every pick, every vote on it, its
    indexes, constraints, and foreign keys; then deleting the newest pick doesn't free its ID, as
    a shuffle does. Down rebuilds it without, and changes no other row."""
    _upgrade_to(settings, WEATHER_REVISION)
    _populate_calls(settings)
    _execute(settings, *MORE_PICKS)
    before, rows = _proposal_schema(settings), _rows_outside_m4(settings)
    assert "AUTOINCREMENT" not in before["sql"]  # type: ignore[operator]
    assert len(rows["proposal"]) == 3 and len(rows["vote"]) == 2

    _upgrade_to(settings, PROPOSAL_REVISION)
    after = _proposal_schema(settings)
    assert "AUTOINCREMENT" in after["sql"]  # type: ignore[operator]
    assert {k: after[k] for k in ("indexes", "keys", "constraints")} == {
        k: before[k] for k in ("indexes", "keys", "constraints")
    }
    assert _rows_outside_m4(settings) == rows
    assert _sequences(settings)["proposal"] == 7
    _execute(
        settings,
        "DELETE FROM proposal WHERE id = 7",  # the vote on it goes with it, as a shuffle's would
        "INSERT INTO proposal (household_id, event_id, item_id, mode, rank, reasons, source, created_at) "
        "VALUES (1, 2, 2, 'pickup', 3, '[]', 'system', :t)",
    )
    ids = [row[0] for row in _rows_outside_m4(settings)["proposal"]]
    assert ids == [1, 2, 8]
    changed = _rows_outside_m4(settings)

    _downgrade_to(settings, WEATHER_REVISION)
    down = _proposal_schema(settings)
    assert "AUTOINCREMENT" not in down["sql"]  # type: ignore[operator]
    assert {k: down[k] for k in ("indexes", "keys", "constraints")} == {
        k: before[k] for k in ("indexes", "keys", "constraints")
    }
    assert _rows_outside_m4(settings) == changed
    assert "proposal" not in _sequences(settings)


def test_0045_seeds_the_mark_of_an_empty_proposal_table(settings: Settings) -> None:
    """A database with no picks yet still gets a high-water mark, at 0, so the first pick is 1."""
    _upgrade_to(settings, PROPOSAL_REVISION)
    assert _sequences(settings)["proposal"] == 0


def test_0045_refuses_to_run_with_foreign_keys_on(settings: Settings) -> None:
    """With foreign keys on, dropping the old proposal table would delete every vote, so 0045 refuses."""
    from alembic import command

    from dinnerbell.db.migrate import _alembic_config

    _upgrade_to(settings, WEATHER_REVISION)
    _populate_calls(settings)
    engine = create_sync_engine(settings.sync_database_url)  # the app's engine: foreign keys on
    try:
        with pytest.raises(RuntimeError, match="foreign keys on"), engine.begin() as connection:
            command.upgrade(_alembic_config(connection), PROPOSAL_REVISION)
        with engine.connect() as c:
            assert c.execute(text("SELECT count(*) FROM vote")).scalar() == 1
    finally:
        engine.dispose()


GOING_OUT_REVISION = "0049_going_out"
BEFORE_GOING_OUT = "0048_memory_fact_by_member"


def _count(settings: Settings, sql: str) -> int:
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            return int(c.execute(text(sql)).scalar() or 0)
    finally:
        engine.dispose()


REBUILT = ("event", "proposal", "feedback")
"""The tables 0049 rebuilds to change their mode check, and ``event``'s to add ``going_out``'s."""
A_RATING = (
    "INSERT INTO feedback (household_id, meal_id, member_id, rating, place_issues, cook_thanks, item_id, item_name, "
    "item_kind, participants, mode, created_at, updated_at) "
    "VALUES (1, 1, 1, 'loved', '[]', 0, 1, 'X', 'restaurant', '[]', 'pickup', :t, :t)"
)


def _rebuilt_schema(settings: Settings) -> dict[str, object]:
    """The constraints, indexes, and foreign keys of the tables 0049 rebuilds, leaving out the
    mode and going-out checks, which 0049 changes on purpose."""
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            schema: dict[str, object] = {}
            for table in REBUILT:
                sql: str = c.execute(text("SELECT sql FROM sqlite_master WHERE name = :n"), {"n": table}).scalar_one()
                lines = (line.strip().rstrip(",") for line in sql.splitlines())
                changed = (f"ck_{table}_mode", "ck_event_going_out")
                schema[f"{table} constraints"] = sorted(
                    line for line in lines if "CONSTRAINT" in line and not any(name in line for name in changed)
                )
                schema[f"{table} indexes"] = c.execute(
                    text("SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = :n ORDER BY name"),
                    {"n": table},
                ).all()
                schema[f"{table} keys"] = sorted(
                    tuple(k[2:]) for k in c.exec_driver_sql(f"PRAGMA foreign_key_list({table})").all()
                )
            assert c.execute(text("PRAGMA foreign_key_check")).all() == []
    finally:
        engine.dispose()
    return schema


def test_0049_keeps_every_call_takes_dine_in_and_downgrade_refuses_while_any_is(settings: Settings) -> None:
    """Up rebuilds ``event``, ``proposal``, and ``feedback`` to take ``dine_in`` without changing a
    row, a constraint, an index, a foreign key, or an ID's high-water mark; gives every answer
    ``going_out`` false; and adds an empty ``nomination`` table. Down refuses while a dine-in call,
    pick, feedback row, or catalog item exists, and changes nothing; without one it gives back the
    0048 database exactly."""
    from alembic.util.exc import CommandError

    _upgrade_to(settings, BEFORE_GOING_OUT)
    _populate_calls(settings)
    _execute(settings, A_RATING, "DELETE FROM proposal WHERE id = 1")  # a shuffle's: the mark stays at 1
    before = _rows_outside_m4(settings)
    schema = _rebuilt_schema(settings)
    marks = _sequences(settings)
    assert before["event"] and before["feedback"] and before["response"]

    _upgrade_to(settings, GOING_OUT_REVISION)
    after = _rows_outside_m4(settings)
    assert _count(settings, "SELECT count(*) FROM nomination") == 0
    assert [tuple(r)[: -len(GOING_OUT_EVENT_COLUMNS)] for r in after["event"]] == before["event"]  # type: ignore[arg-type]
    assert {tuple(r)[-len(GOING_OUT_EVENT_COLUMNS) :] for r in after["event"]} == {(None, None, None, 0)}  # type: ignore[arg-type]
    assert [tuple(r)[:-1] for r in after["response"]] == before["response"]  # type: ignore[arg-type]
    assert {tuple(r)[-1] for r in after["response"]} == {0}  # type: ignore[arg-type]
    assert {k: v for k, v in after.items() if k not in {"event", "response"}} == {
        k: v for k, v in before.items() if k not in {"event", "response"}
    }
    assert _rebuilt_schema(settings) == schema
    assert {k: v for k, v in _sequences(settings).items() if k in marks} == marks
    _execute(
        settings,
        "UPDATE event SET decided_mode = 'dine_in' WHERE id = 1",
        "INSERT INTO nomination (household_id, event_id, member_id, item_id, dinnerbell_picks, created_at) "
        "VALUES (1, 2, 1, 1, 0, :t)",
    )
    with pytest.raises((RuntimeError, CommandError), match="dine-in"):
        _downgrade_to(settings, BEFORE_GOING_OUT)
    assert _count(settings, "SELECT count(*) FROM nomination") == 1

    _execute(settings, "UPDATE event SET decided_mode = 'pickup' WHERE id = 1", "DELETE FROM nomination")
    _downgrade_to(settings, BEFORE_GOING_OUT)
    assert _count(settings, "SELECT count(*) FROM sqlite_master WHERE name = 'nomination'") == 0
    assert _rows_outside_m4(settings) == before
    assert _rebuilt_schema(settings) == schema
    assert _sequences(settings) == marks


def test_0049_downgrade_refuses_while_a_catalog_item_can_be_had_dine_in(settings: Settings) -> None:
    """The old code can't read a catalog item that lists ``dine_in``, so every catalog load would
    fail. Down refuses while one exists, and changes nothing."""
    from alembic.util.exc import CommandError

    _upgrade_to(settings, GOING_OUT_REVISION)
    _populate_calls(settings)
    _execute(settings, 'UPDATE catalog_item SET modes = \'["pickup", "dine_in"]\' WHERE id = 1')
    with pytest.raises((RuntimeError, CommandError), match=r"1 dine-in .*catalog item"):
        _downgrade_to(settings, BEFORE_GOING_OUT)
    assert _count(settings, "SELECT count(*) FROM sqlite_master WHERE name = 'nomination'") == 1

    _execute(settings, "UPDATE catalog_item SET modes = '[\"pickup\"]' WHERE id = 1")
    _downgrade_to(settings, BEFORE_GOING_OUT)
    assert _count(settings, "SELECT count(*) FROM sqlite_master WHERE name = 'nomination'") == 0


def test_0051_lets_drafts_hold_going_out_keeps_every_row_and_never_reuses_an_id(settings: Settings) -> None:
    """Up widens ``assistant_draft.kind`` to going out (#57), keeping every draft and the
    AUTOINCREMENT high-water mark. Down deletes the new kinds' drafts, which the old check can't
    store, and keeps the rest."""
    _upgrade_to(settings, "0050_assistant_gaps")
    _populate_calls(settings)
    _execute(settings, DRAFT_INSERT.replace(":kind", "'role'"), DRAFT_INSERT.replace(":kind", "'close'"))
    sql, before = _drafts(settings)
    assert before and "'nominate'" not in sql
    with pytest.raises(IntegrityError):
        _execute(settings, DRAFT_INSERT.replace(":kind", "'nominate'"))
    newest = max(int(str(row[0])) for row in before)
    _execute(settings, f"DELETE FROM assistant_draft WHERE id = {newest}")  # noqa: S608 - an integer

    _upgrade_to(settings, "0051_assistant_going_out")
    sql, after = _drafts(settings)
    assert "AUTOINCREMENT" in sql and after == before[:-1]
    for kind in ("nominate", "nomination_off", "go_out", "choose_out"):
        _execute(settings, DRAFT_INSERT.replace(":kind", f"'{kind}'"))
    _, added = _drafts(settings)
    assert min(int(str(row[0])) for row in added[len(after) :]) == newest + 1
    with pytest.raises(IntegrityError):
        _execute(settings, DRAFT_INSERT.replace(":kind", "'stay_in'"))

    _downgrade_to(settings, "0050_assistant_gaps")
    sql, down = _drafts(settings)
    assert "AUTOINCREMENT" in sql and "'nominate'" not in sql and down == after


def _memory_facts(settings: Settings) -> tuple[str, list[tuple[object, ...]]]:
    """``assistant_memory_fact``'s schema, as what a rebuild must keep, and its rows."""
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            sql = str(
                c.execute(text("SELECT sql FROM sqlite_master WHERE name = 'assistant_memory_fact'")).scalar_one()
            )
            columns = [tuple(r) for r in c.exec_driver_sql("PRAGMA table_info(assistant_memory_fact)").all()]
            keys = sorted(tuple(k[2:]) for k in c.exec_driver_sql("PRAGMA foreign_key_list(assistant_memory_fact)"))
            listed = "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = :table"
            indexes = sorted(tuple(i) for i in c.execute(text(listed), {"table": "assistant_memory_fact"}))
            checks = sorted(re.findall(r"CONSTRAINT \w+ CHECK \([^\n]*\)\)", sql))
            rows = [tuple(r) for r in c.execute(text("SELECT * FROM assistant_memory_fact ORDER BY id")).all()]
            autoincrement = "AUTOINCREMENT" if "AUTOINCREMENT" in sql else ""
            return f"{autoincrement}\n{columns}\n{keys}\n{indexes}\n{checks}", rows
    finally:
        engine.dispose()


def test_0052_marks_no_fact_asked_to_keep_and_downgrade_keeps_every_fact(settings: Settings) -> None:
    """Up adds ``assistant_memory_fact.asked_to_keep`` (#434), false for every fact that exists.
    Down drops it and keeps every fact, AUTOINCREMENT, and its high-water mark, so an old page's
    Remove never reaches a newer fact."""
    _upgrade_to(settings, "0051_assistant_going_out")
    _populate_calls(settings)
    insert = (
        "INSERT INTO assistant_memory_fact (household_id, member_id, kind, text, source_key, written_at, by_member) "
        "VALUES (1, 1, 'like', :text, 'web:1', :t, :own)"
    )
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.begin() as c:
            for words, own in (("loves pho", 0), ("avoids dairy", 1), ("gone soon", 0)):
                c.execute(text(insert), {"t": STAMP, "text": words, "own": own})
    finally:
        engine.dispose()
    _execute(settings, "DELETE FROM assistant_memory_fact WHERE text = 'gone soon'")
    schema, before = _memory_facts(settings)
    assert "ck_assistant_memory_fact_kind" in schema and "ix_assistant_memory_fact_member_id" in schema
    marks = _sequences(settings)

    _upgrade_to(settings, "0052_memory_fact_asked_to_keep")
    sql, after = _memory_facts(settings)
    assert "AUTOINCREMENT" in sql
    assert [r[:-1] for r in after] == before and {r[-1] for r in after} == {0}
    _execute(settings, "UPDATE assistant_memory_fact SET asked_to_keep = 1 WHERE text = 'loves pho'")

    _downgrade_to(settings, "0051_assistant_going_out")
    sql, down = _memory_facts(settings)
    assert "AUTOINCREMENT" in sql and "asked_to_keep" not in sql
    assert down == before and sql == schema
    assert _sequences(settings) == marks


def _badge_rows(settings: Settings) -> list[tuple[object, ...]]:
    engine = create_sync_engine(settings.sync_database_url)
    try:
        with engine.connect() as c:
            return [tuple(r) for r in c.execute(text("SELECT * FROM badge_award ORDER BY id"))]
    finally:
        engine.dispose()


def test_0053_records_no_guest_code_sign_in_and_downgrade_keeps_every_member_and_badge(settings: Settings) -> None:
    """Up adds ``member.signed_in_with_code_at`` (#440), null for every member and guest already
    there, even a guest with ``code_signed_in_at``: no catch-up ran for them, so their next code
    sign-in records it. Down drops the column and changes no other row, and the badges a guest
    earned stay."""
    _upgrade_to(settings, "0052_memory_fact_asked_to_keep")
    _populate_calls(settings)
    _execute(
        settings,
        "INSERT INTO member (id, household_id, display_name, email, role, can_cook, can_pickup, can_order, "
        "mute_dm_reminders, feedback_reminder, active, slack_link_locked, code_signed_in_at, created_at, "
        "updated_at) VALUES (2, 1, 'Pat', NULL, 'guest', 0, 0, 0, 0, 0, 1, 0, :t, :t, :t)",
    )
    before = _rows_outside_m4(settings)

    _upgrade_to(settings, "0053_guest_code_sign_in_badges")
    after = _rows_outside_m4(settings)
    assert [row[:-1] for row in after["member"]] == before["member"]  # the new column is last
    assert [row[-1] for row in after["member"]] == [None] * len(before["member"])
    assert {k: v for k, v in after.items() if k != "member"} == {k: v for k, v in before.items() if k != "member"}
    _execute(
        settings,
        "UPDATE member SET signed_in_with_code_at = :t WHERE id = 2",
        "INSERT INTO badge_award (household_id, member_id, badge_key, tier, awarded_at, announcement) "
        "VALUES (1, 2, 'road_runner', 'bronze', :t, 'skipped')",
    )
    badges = _badge_rows(settings)
    schema = _member_schema(settings)

    _downgrade_to(settings, "0052_memory_fact_asked_to_keep")
    down = _member_schema(settings)
    assert "signed_in_with_code_at" not in down and "code_signed_in_at" in down
    assert "ck_member_notify_via" in down and "ck_member_role" in down and "ck_member_email" in down
    assert "AUTOINCREMENT" not in schema and "AUTOINCREMENT" not in down  # nothing to keep
    assert _rows_outside_m4(settings) == before
    assert _badge_rows(settings) == badges
    _upgrade_to(settings, "0053_guest_code_sign_in_badges")
    assert [row[-1] for row in _rows_outside_m4(settings)["member"]] == [None] * len(before["member"])
