# SPDX-License-Identifier: AGPL-3.0-or-later
"""Nightly backups and scheduler jobs with a fake clock."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from dinnerbell.channels.base import NullChannel
from dinnerbell.config import Settings
from dinnerbell.db.engine import create_app_engine, create_sessionmaker
from dinnerbell.scheduler import runner
from dinnerbell.services import backups
from dinnerbell.services.health import SchedulerState
from tests.support.clock import FakeClock

NOW = datetime(2026, 10, 22, 12, tzinfo=UTC)


def make_backup(directory: Path, day: date) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = backups.backup_path(directory, day)
    path.write_bytes(b"")
    return path


def test_backup_is_a_consistent_copy(migrated: Settings) -> None:
    result = backups.run_backup(migrated.database_path, migrated.backup_dir, date(2026, 10, 22), now=NOW)
    assert result.created
    assert result.path == migrated.backup_dir / "dinnerbell-2026-10-22.db"
    with sqlite3.connect(result.path) as copy:
        tables = {row[0] for row in copy.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"household", "member", "session", "audit"} <= tables
    assert not list(migrated.backup_dir.glob("*.partial"))


def test_backup_is_idempotent_per_day(migrated: Settings) -> None:
    first = backups.run_backup(migrated.database_path, migrated.backup_dir, date(2026, 10, 22), now=NOW)
    mtime = first.path.stat().st_mtime_ns
    second = backups.run_backup(migrated.database_path, migrated.backup_dir, date(2026, 10, 22), now=NOW)
    assert not second.created
    assert second.path.stat().st_mtime_ns == mtime


def test_backup_prunes_by_retention(migrated: Settings) -> None:
    today = date(2026, 10, 22)
    for i in range(1, 60):
        make_backup(migrated.backup_dir, today - timedelta(days=i))
    stranger = migrated.backup_dir / "notes.txt"
    stranger.write_text("not ours")
    result = backups.run_backup(migrated.database_path, migrated.backup_dir, today, now=NOW)
    remaining = backups.existing_backups(migrated.backup_dir)
    assert len(remaining) == 14 + 5  # see test_domain.TestBackupRetention
    assert today in remaining
    assert len(result.deleted) == 60 - len(remaining)
    assert stranger.exists()


def test_newest_backup(tmp_path: Path) -> None:
    assert backups.newest_backup(tmp_path / "none") is None
    make_backup(tmp_path, date(2026, 1, 1))
    make_backup(tmp_path, date(2026, 1, 2))
    newest = backups.newest_backup(tmp_path)
    assert newest is not None
    assert newest.name == "dinnerbell-2026-01-02.db"
    assert newest.at.tzinfo is not None


@pytest.fixture
async def job_context(migrated: Settings, clock: FakeClock) -> AsyncIterator[runner.JobContext]:
    engine = create_app_engine(migrated.async_database_url)
    yield runner.JobContext(
        state=SchedulerState(),
        clock=clock,
        zone=ZoneInfo(migrated.timezone),
        database_path=migrated.database_path,
        backup_dir=migrated.backup_dir,
        sessionmaker=create_sessionmaker(engine),
        channel=NullChannel(),
    )
    await engine.dispose()  # an open connection's thread would outlive the test's loop (#93)


@pytest.mark.anyio
async def test_heartbeat_records_tick(job_context: runner.JobContext, clock: FakeClock) -> None:
    await runner.heartbeat(job_context)
    assert job_context.state.last_tick == clock.now
    assert job_context.state.tick_is_fresh(clock.now + timedelta(seconds=89))
    assert not job_context.state.tick_is_fresh(clock.now + timedelta(seconds=91))


@pytest.mark.anyio
async def test_nightly_backup_uses_household_date(job_context: runner.JobContext, clock: FakeClock) -> None:
    # 2026-10-22 18:00 UTC, then 04:00 UTC the next day, which is still 2026-10-22 in Chicago.
    clock.advance(timedelta(hours=10))
    await runner.nightly_backup(job_context)
    assert list(backups.existing_backups(job_context.backup_dir)) == [date(2026, 10, 22)]
    assert job_context.state.last_backup is not None
    await runner.nightly_backup(job_context)  # same day again: nothing new
    assert len(backups.existing_backups(job_context.backup_dir)) == 1


@pytest.mark.anyio
async def test_backup_failure_is_logged_not_raised(
    job_context: runner.JobContext, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def explode(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(backups, "run_backup", explode)
    await runner.nightly_backup(job_context)
    assert job_context.state.last_backup is None
    assert "database backup failed" in caplog.text


@pytest.mark.anyio
async def test_purge_sessions_job(job_context: runner.JobContext) -> None:
    await runner.purge_sessions(job_context)  # nothing to purge; must not fail


async def _started_jobs(scheduler: Any) -> dict[str, Any]:
    """Start paused so job defaults and next run times are filled in, then stop."""
    scheduler.start(paused=True)
    try:
        return {job.id: job for job in scheduler.get_jobs()}
    finally:
        scheduler.shutdown(wait=False)


@pytest.mark.anyio
async def test_build_scheduler_schedules_jobs(job_context: runner.JobContext) -> None:
    from datetime import UTC

    scheduler = runner.build_scheduler(job_context)
    jobs = await _started_jobs(scheduler)
    # Regression: catch-up used to be a second job that could overlap the nightly one and
    # delete its .partial file. Now there is one backup job, moved to run now.
    assert set(jobs) == {
        "heartbeat",
        "nightly_backup",
        "purge_sessions",
        "purge_conversations",
        "call_tick",
        "drain_outbox",
        "drain_push",
        "purge_pushes",
        "prune_outbox",
        "refresh_weather",
        "follow_zone",
    }
    for name, seconds in (("call_tick", 30), ("drain_outbox", 5), ("drain_push", 5), ("refresh_weather", 300)):
        assert jobs[name].trigger.interval == timedelta(seconds=seconds)
        assert jobs[name].max_instances == 1  # a slow tick never overlaps the next one
        assert jobs[name].next_run_time - datetime.now(UTC) < timedelta(minutes=1)  # catch up at start
    backup = jobs["nightly_backup"]
    assert "hour='3'" in str(backup.trigger) and "minute='30'" in str(backup.trigger)
    assert backup.max_instances == 1
    assert backup.next_run_time - datetime.now(UTC) < timedelta(minutes=1)
    prune = jobs["prune_outbox"]  # nightly, after the backup, and run on wake if the host slept (#340)
    assert "hour='4'" in str(prune.trigger) and "minute='15'" in str(prune.trigger)
    assert prune.misfire_grace_time is None and prune.max_instances == 1


@pytest.mark.anyio
async def test_no_catch_up_when_recent_backup_exists(job_context: runner.JobContext, clock: FakeClock) -> None:
    import os
    from datetime import UTC

    path = make_backup(job_context.backup_dir, clock.now.date())
    os.utime(path, (clock.now.timestamp(), clock.now.timestamp()))
    jobs = await _started_jobs(runner.build_scheduler(job_context))
    nightly = jobs["nightly_backup"].next_run_time.astimezone(job_context.zone)
    assert (nightly.hour, nightly.minute) == (3, 30)
    assert nightly > datetime.now(UTC)


async def _started_scheduler(job_context: runner.JobContext, job: Any) -> tuple[Any, Any]:
    import asyncio
    from datetime import UTC

    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    started = asyncio.Event()

    async def wrapped(ctx: runner.JobContext) -> None:
        started.set()
        await job(ctx)

    scheduler = AsyncIOScheduler()
    scheduler.add_job(runner._tracked(wrapped), args=[job_context], next_run_time=datetime.now(UTC))
    scheduler.start()
    await asyncio.wait_for(started.wait(), timeout=5)
    assert len(job_context.running) == 1
    return scheduler, started


@pytest.mark.anyio
async def test_stop_cancels_a_job_that_outlasts_the_grace_and_waits_for_it(job_context: runner.JobContext) -> None:
    """Regression: shutdown used to dispose the engine while a cancelled job was still unwinding."""
    import asyncio

    cleaned_up: list[bool] = []

    async def slow_job(_ctx: runner.JobContext) -> None:
        try:
            await asyncio.sleep(3600)
        finally:
            await asyncio.sleep(0.05)  # async cleanup, like a session rollback
            cleaned_up.append(True)

    scheduler, _ = await _started_scheduler(job_context, slow_job)
    await runner.stop_scheduler(scheduler, job_context, grace=0.1)
    assert cleaned_up == [True]
    assert job_context.running == set()


@pytest.mark.anyio
async def test_stop_lets_a_running_job_finish(job_context: runner.JobContext) -> None:
    """Regression (#93): APScheduler's cancel stranded a job's aiosqlite thread mid-query, and the
    thread died with "Event loop is closed" if the loop closed first. A job within the grace
    now finishes instead of being cancelled."""
    import asyncio

    outcome: list[str] = []

    async def job(_ctx: runner.JobContext) -> None:
        try:
            await asyncio.sleep(0.2)
            outcome.append("finished")
        except asyncio.CancelledError:
            outcome.append("cancelled")
            raise

    scheduler, _ = await _started_scheduler(job_context, job)
    await runner.stop_scheduler(scheduler, job_context, grace=5)
    assert outcome == ["finished"]
    assert job_context.running == set()


@pytest.mark.anyio
async def test_a_job_failing_during_shutdown_is_logged(
    job_context: runner.JobContext, caplog: pytest.LogCaptureFixture
) -> None:
    async def job(_ctx: runner.JobContext) -> None:
        import asyncio

        await asyncio.sleep(0.05)
        raise ValueError("boom")

    scheduler, _ = await _started_scheduler(job_context, job)
    await runner.stop_scheduler(scheduler, job_context, grace=5)
    assert "scheduled job failed during shutdown" in caplog.text


async def _scheduler_with_a_due_drain(job_context: runner.JobContext, outcome: list[str]) -> Any:
    """A running scheduler with a drain just made due, which queues a wakeup on the loop, just as
    the 5-second drains' timer does when it fires."""
    import asyncio

    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from sqlalchemy import text

    async def drain(ctx: runner.JobContext) -> None:
        outcome.append("started")
        async with ctx.sessionmaker() as db:
            await db.execute(text("SELECT 1"))
            await asyncio.sleep(0.05)
        outcome.append("finished")

    scheduler = AsyncIOScheduler()
    scheduler.start()
    await asyncio.sleep(0)  # let the start's own wakeup run, with nothing to do
    scheduler.add_job(runner._tracked(drain), args=[job_context], id="drain", next_run_time=datetime.now(UTC))
    return scheduler


@pytest.mark.anyio
async def test_stop_waits_for_a_job_the_scheduler_started_just_before(job_context: runner.JobContext) -> None:
    """Regression (#338): ``AsyncIOScheduler.shutdown`` only queues the shutdown on the loop. A job
    submitted just before ``stop_scheduler`` but not yet started ran after it had found nothing
    running and returned; the shutdown then cancelled the job's wrapper (logged as "raised an
    exception") and the engine closed under the job. A drain left that way kept its aiosqlite
    connection open past the test, which failed as leaking one."""
    import asyncio

    outcome: list[str] = []
    scheduler = await _scheduler_with_a_due_drain(job_context, outcome)
    await asyncio.sleep(0)  # the wakeup runs and submits the drain, whose task hasn't started
    assert outcome == [] and job_context.running == set()
    await runner.stop_scheduler(scheduler, job_context, grace=5)
    assert not scheduler.running
    assert outcome == ["started", "finished"]
    assert job_context.running == set()


@pytest.mark.anyio
async def test_stop_starts_nothing_from_a_wakeup_still_queued(job_context: runner.JobContext) -> None:
    """Regression (#338): with the wakeup still queued, ``stop_scheduler`` returned with the
    scheduler running, and the wakeup then started the due drain against a closing engine."""
    import asyncio

    outcome: list[str] = []
    scheduler = await _scheduler_with_a_due_drain(job_context, outcome)
    await runner.stop_scheduler(scheduler, job_context, grace=5)
    assert not scheduler.running
    await asyncio.sleep(0)  # anything still queued on the loop runs
    assert outcome == []
    assert job_context.running == set()


def test_stale_partial_backups_are_removed(migrated: Settings) -> None:
    migrated.backup_dir.mkdir(parents=True)
    stale = migrated.backup_dir / "dinnerbell-2026-10-01.partial"
    stale.write_bytes(b"half a database")
    backups.run_backup(migrated.database_path, migrated.backup_dir, date(2026, 10, 22), now=NOW)
    assert not stale.exists()


def test_backup_opens_the_live_database_read_only(migrated: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[tuple[str, bool]] = []
    real_connect = sqlite3.connect

    def recording_connect(database: object, *args: object, **kwargs: object) -> sqlite3.Connection:
        opened.append((str(database), bool(kwargs.get("uri"))))
        return real_connect(database, *args, **kwargs)  # type: ignore[call-overload,no-any-return]

    monkeypatch.setattr(backups.sqlite3, "connect", recording_connect)
    backups.run_backup(migrated.database_path, migrated.backup_dir, date(2026, 10, 22), now=NOW)
    source = opened[0]
    assert source[0].startswith("file:///") and source[0].endswith("dinnerbell.db?mode=ro")
    assert source[1] is True


def test_a_backup_that_fails_its_check_is_retried_then_deleted(
    migrated: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    def failing(path: Path, require_tables: object) -> None:
        calls.append(1)
        raise backups.BackupCheckFailed("bad")

    monkeypatch.setattr(backups, "_check", failing)
    with pytest.raises(backups.BackupCheckFailed):
        backups.run_backup(migrated.database_path, migrated.backup_dir, date(2026, 10, 22), now=NOW)
    assert len(calls) == backups.BACKUP_ATTEMPTS
    assert not list(migrated.backup_dir.glob("dinnerbell-*"))


@pytest.mark.anyio
async def test_a_failing_backup_sets_the_health_field(
    job_context: runner.JobContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*_args: object) -> None:
        raise backups.BackupCheckFailed("bad")

    monkeypatch.setattr(backups, "run_backup", explode)
    await runner.nightly_backup(job_context)
    assert job_context.state.backup_failing is True
    monkeypatch.undo()
    await runner.nightly_backup(job_context)
    assert job_context.state.backup_failing is False


def test_stale_one_off_partials_are_removed_but_fresh_ones_stay(migrated: Settings) -> None:
    import os

    migrated.backup_dir.mkdir(parents=True, exist_ok=True)
    stale = migrated.backup_dir / "pre-reset-0.8.0-20260101T000000Z.partial"
    fresh = migrated.backup_dir / "pre-reset-0.8.0-20261022T000000Z.partial"
    stale.write_bytes(b"x")
    fresh.write_bytes(b"x")
    old = NOW.timestamp() - 2 * 3600
    os.utime(stale, (old, old))
    os.utime(fresh, (NOW.timestamp() - 60, NOW.timestamp() - 60))
    backups.run_backup(migrated.database_path, migrated.backup_dir, date(2026, 10, 22), now=NOW)
    assert not stale.exists()
    assert fresh.exists()


def test_a_corrupt_copy_is_made_again(migrated: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    """A real bad copy (garbled bytes), not a mocked check: the first copy fails quick_check, the
    second is good."""
    real = backups._copy_online
    copies: list[int] = []

    def garbling(database_path: Path, target: Path) -> None:
        real(database_path, target)
        copies.append(1)
        if len(copies) == 1:
            target.write_bytes(b"not a database" * 200)

    monkeypatch.setattr(backups, "_copy_online", garbling)
    result = backups.run_backup(migrated.database_path, migrated.backup_dir, date(2026, 10, 22), now=NOW)
    assert result.created
    assert len(copies) == 2
    with sqlite3.connect(result.path) as db:
        assert db.execute("PRAGMA quick_check").fetchall() == [("ok",)]


def test_stale_partials_go_even_when_the_backup_then_fails(migrated: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    migrated.backup_dir.mkdir(parents=True, exist_ok=True)
    stale = migrated.backup_dir / "dinnerbell-2026-10-01.partial"
    stale.write_bytes(b"x")

    def explode(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(backups, "_copy_online", explode)
    with pytest.raises(OSError, match="disk full"):
        backups.run_backup(migrated.database_path, migrated.backup_dir, date(2026, 10, 22), now=NOW)
    assert not stale.exists()


@pytest.mark.anyio
async def test_prune_outbox_job(
    job_context: runner.JobContext, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    await runner.prune_outbox(job_context)  # nothing to prune; must not fail or log
    assert "old notifications removed" not in caplog.text

    async def removed(*_args: object) -> int:
        return 3

    async def broken(*_args: object) -> int:
        raise RuntimeError("boom")

    monkeypatch.setattr(runner.outbox, "prune", removed)
    await runner.prune_outbox(job_context)
    assert any(r.message == "old notifications removed" and r.__dict__["count"] == 3 for r in caplog.records)
    monkeypatch.setattr(runner.outbox, "prune", broken)
    await runner.prune_outbox(job_context)  # logged, never raised
    assert "outbox prune failed" in caplog.text


@pytest.mark.anyio
async def test_purge_conversations_job(
    job_context: runner.JobContext, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await runner.purge_conversations(job_context)  # nothing to purge; must not fail

    async def removed(*args: object) -> int:
        return 2

    monkeypatch.setattr(runner.retention, "purge_idle_conversations", removed)
    await runner.purge_conversations(job_context)
    assert "idle assistant conversations removed" in caplog.text

    async def broken(*args: object) -> int:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(runner.retention, "purge_idle_conversations", broken)
    monkeypatch.setattr(runner.retention, "purge_expired_drafts", removed)
    await runner.purge_conversations(job_context)  # logged, never raised
    assert "assistant conversation purge failed" in caplog.text
    assert "expired assistant drafts removed" in caplog.text  # a failed conversation purge doesn't stop it

    monkeypatch.setattr(runner.retention, "purge_expired_drafts", broken)
    await runner.purge_conversations(job_context)
    assert "assistant draft purge failed" in caplog.text

    monkeypatch.setattr(runner.retention, "settle_stale_reservations", removed)
    await runner.purge_conversations(job_context)
    assert "stale assistant reservations settled" in caplog.text  # #391
    monkeypatch.setattr(runner.retention, "settle_stale_reservations", broken)
    monkeypatch.setattr(runner.retention, "purge_idle_conversations", removed)
    caplog.clear()
    await runner.purge_conversations(job_context)
    assert "assistant stale reservation settle failed" in caplog.text
    assert "idle assistant conversations removed" in caplog.text  # a failed settle doesn't stop the purge


def _fire_times(trigger: Any, start: datetime, end: datetime) -> list[datetime]:
    """The trigger's fire times from ``start`` to ``end``, as the scheduler computes them: each
    from the one before, with "now" a second after it."""
    times: list[datetime] = []
    previous = None
    now = start
    while (fire := trigger.get_next_fire_time(previous, now)) is not None and fire < end:
        times.append(fire.astimezone(UTC))
        previous, now = fire, fire.astimezone(UTC) + timedelta(seconds=1)
    return times


@pytest.mark.anyio
async def test_the_backup_runs_once_on_a_night_without_0330(job_context: runner.JobContext) -> None:
    """In Europe/Athens, 03:00 to 04:00 doesn't exist on the last Sunday of March (2026-03-29).
    APScheduler runs the backup once that night, at 01:30 UTC (04:30 on the wall clock)."""
    import dataclasses

    athens = dataclasses.replace(job_context, zone=ZoneInfo("Europe/Athens"))
    trigger = (await _started_jobs(runner.build_scheduler(athens)))["nightly_backup"].trigger
    spring = _fire_times(trigger, datetime(2026, 3, 27, 12, tzinfo=UTC), datetime(2026, 3, 31, 12, tzinfo=UTC))
    assert spring == [
        datetime(2026, 3, 28, 1, 30, tzinfo=UTC),
        datetime(2026, 3, 29, 1, 30, tzinfo=UTC),  # the night without 03:30
        datetime(2026, 3, 30, 0, 30, tzinfo=UTC),
        datetime(2026, 3, 31, 0, 30, tzinfo=UTC),
    ]
    assert [t.astimezone(athens.zone).date() for t in spring] == [date(2026, 3, d) for d in (28, 29, 30, 31)]
    # On the night 03:30 happens twice (2026-10-25), it runs twice; the second run finds the
    # day's copy and writes nothing (test_backup_is_idempotent_per_day).
    autumn = _fire_times(trigger, datetime(2026, 10, 24, 12, tzinfo=UTC), datetime(2026, 10, 25, 12, tzinfo=UTC))
    assert [t.astimezone(athens.zone).date() for t in autumn] == [date(2026, 10, 25)] * 2


@pytest.mark.anyio
async def test_a_backup_missed_while_the_host_slept_runs_on_wake(job_context: runner.JobContext) -> None:
    """A host suspended across 03:30 for longer than the hour's misfire grace the other jobs get
    wakes with the backup's run time two hours past. It runs then, once, instead of being skipped
    with nothing in /healthz to show for it."""
    import asyncio

    from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_MISSED, JobEvent

    scheduler = runner.build_scheduler(job_context)
    outcome: asyncio.Queue[int] = asyncio.Queue()

    def record(event: JobEvent) -> None:
        if event.job_id == "nightly_backup":
            outcome.put_nowait(event.code)

    scheduler.add_listener(record, EVENT_JOB_EXECUTED | EVENT_JOB_MISSED)
    scheduler.start(paused=True)
    try:
        for job in scheduler.get_jobs():
            if job.id != "nightly_backup":
                job.remove()
        overslept = datetime.now(UTC) - timedelta(hours=2)
        scheduler.modify_job("nightly_backup", next_run_time=overslept)
        scheduler.resume()
        assert await asyncio.wait_for(outcome.get(), timeout=10) == EVENT_JOB_EXECUTED
    finally:
        await runner.stop_scheduler(scheduler, job_context)
    assert len(backups.existing_backups(job_context.backup_dir)) == 1
    assert job_context.state.backup_failing is False
