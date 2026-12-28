# SPDX-License-Identifier: AGPL-3.0-or-later
"""The notification outbox: idempotency, coalescing, ordered and concurrent delivery, retries."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import text

from dinnerbell.channels.slack.api import SlackRateLimited
from dinnerbell.config import Settings
from dinnerbell.db.outbox import OutboxEntry, OutboxRepository
from dinnerbell.domain import notifications as n
from dinnerbell.domain.catalog import ItemKind, Mode
from dinnerbell.domain.events import AssignmentRole, EndReason, EventState, ProposalSource
from dinnerbell.domain.meals import Slot
from dinnerbell.domain.notifications import SUPERSEDED_BY_CALL_OFF, SUPERSEDED_BY_PROGRESS, SUPERSEDED_BY_ROLE_MOVE
from dinnerbell.services import outbox
from dinnerbell.services.bootstrap import bootstrap
from dinnerbell.services.database import Database, open_database
from dinnerbell.services.health import outbox_backlog
from tests.support.calls import RecordingChannel
from tests.support.clock import FakeClock

pytestmark = pytest.mark.anyio
NOW = datetime(2026, 10, 22, 20, 0, tzinfo=UTC)


def info(event_id: int, run: int = 1) -> n.EventInfo:
    return n.EventInfo(
        event_id, 1, Slot.DINNER, date(2026, 10, 22), EventState.COLLECTING, run, f"/events/{event_id}", "UTC", NOW
    )


def opened(event_id: int) -> n.CallOpened:
    return n.CallOpened(info(event_id), ())


def updated(event_id: int, head_count: int) -> n.CallUpdated:
    return n.CallUpdated(info(event_id), head_count=head_count)


@pytest.fixture
async def database(migrated: Settings, clock: FakeClock) -> AsyncIterator[Database]:
    clock.now = NOW
    database = open_database(migrated.async_database_url)
    async with database.sessionmaker() as db:
        await bootstrap(db, household_name="Home", timezone="UTC", admin_email="a@example.com", now=clock())
        for event_id in (1, 2):
            await db.execute(
                text(
                    "INSERT INTO event (id, household_id, kind, slot, date, state, run, version, opens_at, "
                    "respond_deadline, reminder_minutes, vote_minutes, created_at, updated_at) VALUES "
                    "(:id, 1, 'call', :slot, '2026-10-22', 'collecting', 1, 1, :t, :t, 15, 45, :t, :t)"
                ),
                {"id": event_id, "slot": "dinner" if event_id == 1 else "lunch", "t": "2026-10-22 20:00:00"},
            )
        await db.commit()
    yield database
    await database.close()


async def enqueue(database: Database, *notes: n.Notification, now: datetime = NOW) -> None:
    async with database.sessionmaker() as db:
        for note in notes:
            await OutboxRepository(db).enqueue(1, note.event.id, note, now)
        await db.commit()


async def entries(database: Database) -> list[OutboxEntry]:
    async with database.sessionmaker() as db:
        return await OutboxRepository(db).for_household(1)


async def test_the_same_key_is_stored_once(database: Database) -> None:
    await enqueue(database, opened(1), opened(1))
    await enqueue(database, opened(1))
    assert [e.idempotency_key for e in await entries(database)] == ["event:1:run1:call_opened"]


async def test_pending_updates_coalesce_and_claimed_ones_do_not(database: Database, clock: FakeClock) -> None:
    await enqueue(database, opened(1), updated(1, 1), updated(1, 2), updated(1, 3))
    rows = await entries(database)
    assert [(e.kind, e.idempotency_key, e.payload["head_count"]) for e in rows] == [
        ("call_opened", "event:1:run1:call_opened", 0),
        ("call_updated", "event:1:run1:call_updated:1", 3),  # the latest state won
    ]
    async with database.sessionmaker() as db:
        assert await OutboxRepository(db).claim(rows[1].id, "t", now=NOW, until=NOW + timedelta(minutes=5))
        await db.commit()
    await enqueue(database, updated(1, 4))  # the first update is out for delivery: queue another
    assert [e.idempotency_key for e in await entries(database)][-1] == "event:1:run1:call_updated:2"


async def test_delivery_threads_and_updates_use_the_posts_ref(database: Database, clock: FakeClock) -> None:
    ready = n.ProposalsReady(info(1), ())
    called_off = n.EventCancelled(info(1))
    await enqueue(database, opened(1), updated(1, 2), ready, n.ProposalsUpdated(info(1), ()), called_off)
    channel = RecordingChannel()
    assert (await outbox.drain(database.sessionmaker, channel, clock)).delivered == 5
    call_ref, ready_ref = channel.sent[0].ref, channel.sent[2].ref
    assert [(s.op, s.ref if s.op == "update" else s.thread) for s in channel.sent] == [
        ("deliver", None),
        ("update", call_ref),
        ("deliver", None),  # the picks post at the top level (#92)
        ("update", ready_ref),
        ("deliver", call_ref),  # a call-off still replies under the call
    ]
    assert await outbox.drain(database.sessionmaker, channel, clock) == outbox.DrainResult()


async def test_a_queued_row_keeps_the_thread_it_was_written_with(database: Database, clock: FakeClock) -> None:
    """Upgrade (#92): picks queued by the old version carry a ``thread_key``, and the drainer
    still threads them under the call, whatever the class says now."""
    await enqueue(database, opened(1))
    await enqueue(database, n.ProposalsReady(info(1), ()))
    async with database.sessionmaker() as db:
        await db.execute(
            text("UPDATE outbox SET thread_key = 'event:1:run1:call' WHERE kind = 'proposals_ready'"),
        )
        await db.commit()
    channel = RecordingChannel()
    assert (await outbox.drain(database.sessionmaker, channel, clock)).delivered == 2
    assert [(s.kind, s.thread) for s in channel.sent] == [
        ("call_opened", None),
        ("proposals_ready", channel.sent[0].ref),
    ]


async def test_a_failure_holds_back_its_events_later_rows_only(database: Database, clock: FakeClock) -> None:
    await enqueue(database, opened(1), opened(2), updated(1, 2), updated(2, 2))
    channel = RecordingChannel(fail=1)  # the first call fails: event 1's post
    result = await outbox.drain(database.sessionmaker, channel, clock)
    assert (result.delivered, result.retrying) == (2, 1)
    assert [(s.kind, s.key) for s in channel.sent] == [
        ("call_opened", "event:2:run1:call_opened"),
        ("call_updated", "event:2:run1:call_updated"),
    ]
    first = (await entries(database))[0]
    assert (first.attempts, first.available_at) == (1, clock() + timedelta(seconds=30))
    async with database.sessionmaker() as db:
        row = (
            await db.execute(text("SELECT last_error, claim_token FROM outbox WHERE id = :id"), {"id": first.id})
        ).one()
    assert row == ("ConnectionError: slack is down", None)
    assert (await outbox.drain(database.sessionmaker, channel, clock)).delivered == 0  # not due yet
    clock.advance(timedelta(seconds=30))
    assert (await outbox.drain(database.sessionmaker, channel, clock)).delivered == 2
    assert [s.kind for s in channel.sent][-2:] == ["call_opened", "call_updated"]


async def test_retries_back_off_then_give_up_and_unblock(database: Database, clock: FakeClock) -> None:
    await enqueue(database, opened(1), updated(1, 2))
    channel = RecordingChannel(fail=outbox.MAX_ATTEMPTS)
    waits = []
    for _ in range(outbox.MAX_ATTEMPTS):
        result = await outbox.drain(database.sessionmaker, channel, clock)
        row = (await entries(database))[0]
        waits.append(row.available_at - clock())
        clock.now = row.available_at
    assert waits[: outbox.MAX_ATTEMPTS - 1] == [timedelta(seconds=30 * 2**i) for i in range(outbox.MAX_ATTEMPTS - 1)]
    # The post failed for good, so it stops holding back its update, which has no message to
    # edit and is closed out in the same drain.
    assert (result.failed, result.delivered) == (1, 1)
    async with database.sessionmaker() as db:
        rows = (
            await db.execute(text("SELECT failed_at IS NOT NULL, delivered_at IS NOT NULL, last_error FROM outbox"))
        ).all()
        assert await OutboxRepository(db).backlog() == (0, 1)
    assert rows == [(1, 0, "ConnectionError: slack is down"), (0, 1, outbox.NO_MESSAGE)]
    assert outbox.retry_delay(20) == timedelta(hours=1)


async def test_a_corrupt_payload_fails_for_good(database: Database, clock: FakeClock) -> None:
    await enqueue(database, opened(1))
    async with database.sessionmaker() as db:
        await db.execute(text("UPDATE outbox SET payload = '{}'"))
        await db.commit()
    result = await outbox.drain(database.sessionmaker, RecordingChannel(), clock)
    assert result.failed == 1
    assert await outbox_backlog(database.sessionmaker) == (0, 1)


@dataclass
class SlowChannel(RecordingChannel):
    """Yields to the event loop mid-delivery, so concurrent drainers interleave."""

    started: list[str] = field(default_factory=list)

    async def deliver(self, notification: n.Notification, *, thread: n.MessageRef | None = None) -> n.DeliveryResult:
        self.started.append(notification.idempotency_key)
        await asyncio.sleep(0.01)
        return await super().deliver(notification, thread=thread)


async def test_concurrent_drainers_never_deliver_a_row_twice(database: Database, clock: FakeClock) -> None:
    notes: list[n.Notification] = []
    for event_id in (1, 2):
        notes += [opened(event_id), n.CallAbandoned(info(event_id), EndReason.TOO_FEW)]
        notes += [n.ResponseReminder(info(event_id), n.PersonInfo(m, "M")) for m in range(1, 6)]
    await enqueue(database, *notes)
    channel = SlowChannel()
    results = await asyncio.gather(*(outbox.drain(database.sessionmaker, channel, clock) for _ in range(4)))
    keys = [s.key for s in channel.sent]
    assert len(keys) == len(set(keys)) == len(notes)
    assert sum(r.delivered for r in results) == len(notes)
    for event_id in (1, 2):  # and in order within each event
        mine = [k for k in keys if k.startswith(f"event:{event_id}:")]
        assert mine == [note.idempotency_key for note in notes if note.event.id == event_id]


async def test_an_expired_claim_can_be_taken_over(
    database: Database, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    await enqueue(database, opened(1))
    (row,) = await entries(database)
    async with database.sessionmaker() as db:
        repo = OutboxRepository(db)
        assert await repo.claim(row.id, "dead", now=NOW, until=NOW + outbox.LEASE)
        assert not await repo.claim(row.id, "other", now=NOW + timedelta(minutes=1), until=NOW + outbox.LEASE)
        await db.commit()
    clock.now = NOW + outbox.LEASE  # the first drainer died mid-delivery
    channel = RecordingChannel()
    assert (await outbox.drain(database.sessionmaker, channel, clock)).delivered == 1
    async with database.sessionmaker() as db:  # the dead drainer's late acknowledgment is refused
        assert not await OutboxRepository(db).delivered(row.id, "dead", now=clock(), ref=None)
        assert not await OutboxRepository(db).failed(row.id, "dead", error="x", retry_at=None, now=clock())


async def test_health_reports_the_backlog(database: Database, migrated: Settings) -> None:
    await enqueue(database, opened(1), opened(2))
    assert await outbox_backlog(database.sessionmaker) == (2, 0)
    broken = open_database(f"sqlite+aiosqlite:///{migrated.database_path.parent}/missing/nope.db")
    try:
        assert await outbox_backlog(broken.sessionmaker) is None
    finally:
        await broken.close()


async def test_an_update_coalesced_after_listing_is_delivered_as_latest(
    database: Database, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: the drainer delivered the payload it listed, not the one it claimed, so an
    update coalesced in between was lost."""
    await enqueue(database, opened(1))
    await outbox.drain(database.sessionmaker, RecordingChannel(), clock)
    await enqueue(database, updated(1, 2))
    listed = OutboxRepository.due

    async def list_then_vote(self: OutboxRepository, limit: int, now: datetime) -> list[OutboxEntry]:
        rows = await listed(self, limit, now)
        await enqueue(database, updated(1, 3))  # a vote lands after the listing, before the claim
        return rows

    monkeypatch.setattr(OutboxRepository, "due", list_then_vote)
    seen: list[n.Notification] = []

    class Capturing(RecordingChannel):
        async def update(self, ref: n.MessageRef, notification: n.Notification) -> None:
            seen.append(notification)

    await outbox.drain(database.sessionmaker, Capturing(), clock)
    assert [getattr(s, "head_count", None) for s in seen] == [3]


@dataclass
class FailingUpdates(RecordingChannel):
    """Fails every update; optionally fails one post for good."""

    permanent_for: str | None = None

    async def update(self, ref: n.MessageRef, notification: n.Notification) -> None:
        raise ConnectionError("message is locked")

    async def deliver(self, notification: n.Notification, *, thread: n.MessageRef | None = None) -> n.DeliveryResult:
        if notification.kind == self.permanent_for:
            raise n.PermanentDeliveryError("channel_not_found")
        return await super().deliver(notification, thread=thread)


async def test_a_failed_update_does_not_hold_back_its_event(database: Database, clock: FakeClock) -> None:
    """Regression: a failing message edit blocked the event's later posts while it backed off;
    the next update carries the latest state anyway."""
    await enqueue(database, opened(1), updated(1, 2), n.CallAbandoned(info(1), EndReason.TOO_FEW))
    channel = FailingUpdates()
    result = await outbox.drain(database.sessionmaker, channel, clock)
    assert (result.delivered, result.retrying) == (2, 1)
    assert [s.kind for s in channel.sent] == ["call_opened", "call_abandoned"]
    update = next(e for e in await entries(database) if e.kind == "call_updated")
    assert update.available_at == clock() + timedelta(seconds=30)  # still retried, just not blocking


async def test_a_permanent_delivery_error_gives_up_at_once(database: Database, clock: FakeClock) -> None:
    await enqueue(database, n.ProposalsReady(info(1), ()), n.CallAbandoned(info(1), EndReason.TOO_FEW))
    channel = FailingUpdates(permanent_for="proposals_ready")
    result = await outbox.drain(database.sessionmaker, channel, clock)
    assert (result.failed, result.retrying, result.delivered) == (1, 0, 1)
    first = (await entries(database))[0]
    assert first.attempts == 1
    async with database.sessionmaker() as db:
        failed = (
            await db.execute(
                text("SELECT failed_at IS NOT NULL, last_error FROM outbox WHERE id = :i"), {"i": first.id}
            )
        ).one()
    assert failed == (1, "PermanentDeliveryError: channel_not_found")


async def test_null_channel_refs_are_not_real_messages(database: Database, clock: FakeClock) -> None:
    """Regression: a call posted before Slack was configured left a made-up ref, and Slack was
    then asked to edit and thread under a message that doesn't exist."""
    from dinnerbell.channels.base import NullChannel

    await enqueue(database, opened(1))
    await outbox.drain(database.sessionmaker, NullChannel(), clock)
    await enqueue(database, updated(1, 2), n.ProposalsReady(info(1), ()))
    async with database.sessionmaker() as db:  # as queued by a version that threaded the picks
        await db.execute(text("UPDATE outbox SET thread_key = 'event:1:run1:call' WHERE kind = 'proposals_ready'"))
        await db.commit()
    slack = RecordingChannel()
    assert (await outbox.drain(database.sessionmaker, slack, clock)).delivered == 2
    assert [(s.op, s.kind, s.thread) for s in slack.sent] == [("deliver", "proposals_ready", None)]
    async with database.sessionmaker() as db:
        note = await db.scalar(text("SELECT last_error FROM outbox WHERE kind = 'call_updated'"))
    assert note == outbox.NO_MESSAGE


async def test_rows_backing_off_never_starve_newer_events(database: Database, clock: FakeClock) -> None:
    """Regression: the drainer listed the oldest 100 pending rows whether due or not, so more
    than 100 rows waiting to retry hid every newer event's notifications."""
    reminders = [n.ResponseReminder(info(1), n.PersonInfo(m, "M")) for m in range(1, outbox.BATCH + 21)]
    await enqueue(database, *reminders)
    async with database.sessionmaker() as db:
        await db.execute(text("UPDATE outbox SET available_at = '2099-01-01 00:00:00', attempts = 3"))
        await db.commit()
    await enqueue(database, opened(2))
    channel = RecordingChannel()
    assert (await outbox.drain(database.sessionmaker, channel, clock)).delivered == 1
    assert [s.key for s in channel.sent] == ["event:2:run1:call_opened"]


async def test_a_failing_direct_message_does_not_hold_back_channel_posts(database: Database, clock: FakeClock) -> None:
    """Regression: a reminder DM that kept failing (say, a member who left Slack) delayed the
    event's proposals post until it gave up. Only posts that create a message hold others back."""
    await enqueue(database, opened(1))
    await outbox.drain(database.sessionmaker, RecordingChannel(), clock)
    await enqueue(database, n.ResponseReminder(info(1), n.PersonInfo(4, "Lee")), n.ProposalsReady(info(1), ()))
    channel = RecordingChannel(fail=1)  # the DM fails
    result = await outbox.drain(database.sessionmaker, channel, clock)
    assert (result.retrying, result.delivered) == (1, 1)
    assert [s.kind for s in channel.sent] == ["proposals_ready"]
    clock.advance(timedelta(seconds=30))
    await enqueue(database, n.MaybeResolved(info(1), n.PersonInfo(4, "Lee")))
    assert (await outbox.drain(database.sessionmaker, channel, clock)).delivered == 2  # the retry, then the next DM


@dataclass
class Edits(RecordingChannel):
    """Records each edit's head count; can hold an edit in flight or fail the next ones."""

    edits: list[int] = field(default_factory=list)
    hold: asyncio.Event | None = None
    holding: asyncio.Event = field(default_factory=asyncio.Event)
    fail_updates: int = 0

    async def update(self, ref: n.MessageRef, notification: n.Notification) -> None:
        if self.hold is not None:
            hold, self.hold = self.hold, None
            self.holding.set()
            await hold.wait()
        if self.fail_updates:
            self.fail_updates -= 1
            raise ConnectionError("rate limited")
        self.edits.append(getattr(notification, "head_count", -1))


async def posted_call(database: Database, clock: FakeClock) -> None:
    """Event 1's call message, delivered, so updates have a message to edit."""
    await enqueue(database, opened(1))
    await outbox.drain(database.sessionmaker, RecordingChannel(), clock)


async def test_an_update_in_flight_is_never_overtaken_by_a_newer_one(database: Database, clock: FakeClock) -> None:
    """Regression: a newer update queued while an older one was being sent could go out
    first, and the older one then landed on top, leaving the message showing stale state."""
    await posted_call(database, clock)
    await enqueue(database, updated(1, 2))
    hold = asyncio.Event()
    channel = Edits(hold=hold)
    first = asyncio.create_task(outbox.drain(database.sessionmaker, channel, clock))
    await channel.holding.wait()  # the edit showing 2 is in flight
    await enqueue(database, updated(1, 3))
    await outbox.drain(database.sessionmaker, channel, clock)  # another drainer meanwhile
    assert channel.edits == []  # it waited rather than send 3 beneath the edit in flight
    hold.set()
    await first
    await outbox.drain(database.sessionmaker, channel, clock)
    assert channel.edits == [2, 3]


async def test_a_failed_update_never_lands_after_a_newer_one(database: Database, clock: FakeClock) -> None:
    """Regression: the reviewer's case. The older edit failed after the newer one was queued,
    the newer one went out, and the older one's retry overwrote it: edits [3, 2]."""
    await posted_call(database, clock)
    await enqueue(database, updated(1, 2))
    hold = asyncio.Event()
    channel = Edits(hold=hold, fail_updates=1)
    first = asyncio.create_task(outbox.drain(database.sessionmaker, channel, clock))
    await channel.holding.wait()
    await enqueue(database, updated(1, 3))
    hold.set()
    await first  # the edit showing 2 failed and waits to retry
    await outbox.drain(database.sessionmaker, channel, clock)
    clock.advance(timedelta(minutes=5))
    await outbox.drain(database.sessionmaker, channel, clock)
    assert channel.edits == [3]
    async with database.sessionmaker() as db:
        notes = (await db.execute(text("SELECT last_error FROM outbox WHERE kind = 'call_updated' ORDER BY id"))).all()
    assert notes == [(outbox.SUPERSEDED,), (None,)]


async def test_a_tried_update_never_absorbs_newer_state(database: Database, clock: FakeClock) -> None:
    await posted_call(database, clock)
    await enqueue(database, updated(1, 2))
    await outbox.drain(database.sessionmaker, Edits(fail_updates=1), clock)
    await enqueue(database, updated(1, 3))
    keys = [e.idempotency_key for e in await entries(database) if e.kind == "call_updated"]
    assert keys == ["event:1:run1:call_updated:1", "event:1:run1:call_updated:2"]


@dataclass
class SlowEdits(Edits):
    async def update(self, ref: n.MessageRef, notification: n.Notification) -> None:
        await asyncio.sleep(0.002)
        await super().update(ref, notification)


async def test_concurrent_drains_end_on_the_latest_state(database: Database, clock: FakeClock) -> None:
    await posted_call(database, clock)
    channel = SlowEdits(fail_updates=3)
    for count in range(1, 13):
        await enqueue(database, updated(1, count))
        await asyncio.gather(*(outbox.drain(database.sessionmaker, channel, clock) for _ in range(3)))
        clock.advance(timedelta(seconds=7))
    for _ in range(6):  # let every retry come due
        clock.advance(timedelta(minutes=10))
        await outbox.drain(database.sessionmaker, channel, clock)
    assert channel.edits[-1] == 12
    assert channel.edits == sorted(channel.edits)  # never an older state after a newer one


@dataclass
class HintingChannel:
    """Raises a chosen exception on every delivery."""

    error: Exception
    calls: int = 0

    async def deliver(self, notification: n.Notification, *, thread: n.MessageRef | None = None) -> n.DeliveryResult:
        self.calls += 1
        raise self.error

    async def update(self, ref: n.MessageRef, notification: n.Notification) -> None:
        raise AssertionError("no update expected")


class SlowDown(Exception):
    def __init__(self, retry_after: object) -> None:
        super().__init__("slow down")
        self.retry_after = retry_after


@pytest.mark.parametrize(
    ("retry_after", "wait"),
    [
        (180, timedelta(minutes=3)),  # longer than the first 30-second backoff: it wins
        (2.5, timedelta(seconds=30)),  # shorter: the backoff wins
        (86_400, timedelta(hours=1)),  # capped at an hour
        (float("inf"), timedelta(hours=1)),
        ("180", timedelta(seconds=30)),  # not a number: ignored
        (True, timedelta(seconds=30)),
        (-5, timedelta(seconds=30)),
        (float("nan"), timedelta(seconds=30)),
    ],
)
async def test_a_channel_can_ask_for_a_longer_wait(
    database: Database, clock: FakeClock, retry_after: object, wait: timedelta
) -> None:
    await enqueue(database, opened(1))
    assert (await outbox.drain(database.sessionmaker, HintingChannel(SlowDown(retry_after)), clock)).retrying == 1
    (row,) = await entries(database)
    assert row.available_at == clock() + wait


async def test_a_later_backoff_still_beats_a_short_ask(database: Database, clock: FakeClock) -> None:
    await enqueue(database, opened(1))
    channel = HintingChannel(SlowDown(45))
    await outbox.drain(database.sessionmaker, channel, clock)
    clock.now = (await entries(database))[0].available_at
    await outbox.drain(database.sessionmaker, channel, clock)
    (row,) = await entries(database)
    assert row.available_at == clock() + timedelta(minutes=1)  # the second backoff, not 45 s


async def test_a_held_delivery_is_not_an_attempt(database: Database, clock: FakeClock) -> None:
    await enqueue(database, opened(1), updated(1, 2))
    channel = HintingChannel(n.HeldDelivery("not ready", retry_after=60))
    for _ in range(outbox.MAX_ATTEMPTS + 3):
        result = await outbox.drain(database.sessionmaker, channel, clock)
        assert (result.held, result.failed, result.delivered) == (1, 0, 0)  # the update waits behind it
        first = (await entries(database))[0]
        assert (first.attempts, first.available_at) == (0, clock() + timedelta(seconds=60))
        clock.now = first.available_at
    async with database.sessionmaker() as db:
        error = (await db.execute(text("SELECT last_error FROM outbox ORDER BY id LIMIT 1"))).scalar_one()
    assert error == "HeldDelivery: not ready"


async def test_a_hold_waits_at_least_a_few_seconds(database: Database, clock: FakeClock) -> None:
    await enqueue(database, opened(1))
    await outbox.drain(database.sessionmaker, HintingChannel(n.HeldDelivery("soon", retry_after=0)), clock)
    assert (await entries(database))[0].available_at == clock() + outbox.MIN_HOLD


async def test_an_unavailable_channel_ends_the_pass(database: Database, clock: FakeClock) -> None:
    await enqueue(database, opened(1), opened(2))
    channel = HintingChannel(n.ChannelUnavailable("slack is down"))
    result = await outbox.drain(database.sessionmaker, channel, clock)
    assert (channel.calls, result.retrying, result.stopped) == (1, 1, True)  # event 2 waits for the next pass
    other = HintingChannel(ConnectionError("one row's trouble"))
    clock.advance(timedelta(minutes=1))
    assert (await outbox.drain(database.sessionmaker, other, clock)).stopped is False
    assert other.calls == 2  # any other failure tries every row


@dataclass
class HoldsFirstEdit(Edits):
    """Holds the first edit, after a newer change lands while the channel has it."""

    database: Database | None = None
    tripped: bool = False

    async def update(self, ref: n.MessageRef, notification: n.Notification) -> None:
        if not self.tripped:
            self.tripped = True
            assert self.database is not None
            await enqueue(self.database, updated(1, 3))
            raise n.HeldDelivery("setup", retry_after=60)
        await super().update(ref, notification)


async def test_a_held_update_never_takes_on_newer_state(database: Database, clock: FakeClock) -> None:
    """Regression (re-review B1): a held update went back to untried, a later update merged
    into it, and a newer row with older state then superseded it: the message ended at 3 when
    the latest state was 4. Only the newest row for a message may take on new state."""
    await posted_call(database, clock)
    await enqueue(database, updated(1, 2))
    channel = HoldsFirstEdit(database=database)
    await outbox.drain(database.sessionmaker, channel, clock)
    await enqueue(database, updated(1, 4))  # the newest state, while the first row is held
    heads = [e.payload["head_count"] for e in await entries(database) if e.kind == "call_updated"]
    assert heads == [2, 4]  # 4 joined the newest row, not the held one
    for _ in range(2):
        clock.advance(timedelta(minutes=2))
        await outbox.drain(database.sessionmaker, channel, clock)
    assert channel.edits[-1] == 4


async def test_a_hold_after_the_claim_expired_is_not_counted(
    database: Database, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    """If another drainer took the row over after this one's lease ran out, giving the claim
    back must fail, and the drain neither counts it as held nor touches the row."""
    await enqueue(database, opened(1))

    @dataclass
    class SlowHold(RecordingChannel):
        async def deliver(
            self, notification: n.Notification, *, thread: n.MessageRef | None = None
        ) -> n.DeliveryResult:
            clock.advance(outbox.LEASE + timedelta(seconds=1))
            async with database.sessionmaker() as db:
                (row,) = await OutboxRepository(db).for_household(1)
                assert await OutboxRepository(db).claim(row.id, "other", now=clock(), until=clock() + outbox.LEASE)
                await db.commit()
            raise n.HeldDelivery("not ready", retry_after=60)

    result = await outbox.drain(database.sessionmaker, SlowHold(), clock)
    assert (result.held, result.retrying, result.failed) == (0, 0, 0)
    assert any(r.message == "outbox claim expired during delivery" for r in caplog.records)
    async with database.sessionmaker() as db:
        token, attempts = (await db.execute(text("SELECT claim_token, attempts FROM outbox"))).one()
    assert (token, attempts) == ("other", 2)  # the other drainer's claim stands


async def test_an_outage_never_uses_up_attempts(database: Database, clock: FakeClock) -> None:
    """A two-hour outage loses nothing: every row survives it and is delivered, in order, once
    the channel is back."""
    await enqueue(database, opened(1), updated(1, 2), opened(2))
    down = HintingChannel(n.ChannelUnavailable("slack is down"))
    for _ in range(2 * 60 * 2):  # a drain every 30 seconds, for 2 hours
        await outbox.drain(database.sessionmaker, down, clock)
        clock.advance(timedelta(seconds=30))
    async with database.sessionmaker() as db:
        rows = (await db.execute(text("SELECT attempts, failed_at, last_error FROM outbox ORDER BY id"))).all()
        assert await OutboxRepository(db).backlog() == (3, 0)
    assert all(attempts == 0 and failed_at is None for attempts, failed_at, _ in rows)
    assert rows[0][2] == "ChannelUnavailable: slack is down"  # the update waits behind its post, untried
    waits = [row.available_at - clock() for row in await entries(database)]
    assert max(waits) <= outbox.LONGEST_OUTAGE_RETRY  # the backoff stays capped

    up = RecordingChannel()
    for _ in range(3):
        clock.advance(outbox.LONGEST_OUTAGE_RETRY)
        await outbox.drain(database.sessionmaker, up, clock)
    assert [(s.kind, s.key) for s in up.sent] == [
        ("call_opened", "event:1:run1:call_opened"),
        ("call_updated", "event:1:run1:call_updated"),
        ("call_opened", "event:2:run1:call_opened"),
    ]
    async with database.sessionmaker() as db:
        assert await OutboxRepository(db).backlog() == (0, 0)


@pytest.mark.parametrize(
    ("age", "wait"),
    [
        (timedelta(0), timedelta(seconds=30)),
        (timedelta(minutes=1), timedelta(seconds=30)),
        (timedelta(minutes=8), timedelta(minutes=2)),
        (timedelta(hours=3), timedelta(minutes=5)),
    ],
)
def test_the_outage_backoff_grows_to_a_cap(age: timedelta, wait: timedelta) -> None:
    assert outbox.outage_delay(age) == wait


async def test_an_outage_does_not_hide_a_rows_own_failures(database: Database, clock: FakeClock) -> None:
    """Attempts spent before an outage stay spent, and the row still gives up on its own errors."""
    await enqueue(database, opened(1))
    other = HintingChannel(ConnectionError("this row's trouble"))
    await outbox.drain(database.sessionmaker, other, clock)
    clock.advance(timedelta(hours=1))
    await outbox.drain(database.sessionmaker, HintingChannel(n.ChannelUnavailable("down")), clock)
    assert (await entries(database))[0].attempts == 1  # the outage left it alone
    for _ in range(outbox.MAX_ATTEMPTS):
        clock.advance(timedelta(hours=2))
        await outbox.drain(database.sessionmaker, other, clock)
    async with database.sessionmaker() as db:
        assert await OutboxRepository(db).backlog() == (0, 1)


async def test_a_row_too_old_is_failed_not_sent_late(
    database: Database, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    await enqueue(database, opened(1), updated(1, 2), opened(2))
    clock.advance(outbox.MAX_AGE - timedelta(minutes=1))
    channel = RecordingChannel()
    # An outage that ends just before the limit still delivers everything.
    assert (await outbox.drain(database.sessionmaker, channel, clock)).delivered == 3

    await enqueue(database, n.ResponseReminder(info(2), n.PersonInfo(7, "Kim")), now=clock())
    clock.advance(outbox.MAX_AGE + timedelta(seconds=1))
    sent = len(channel.sent)
    result = await outbox.drain(database.sessionmaker, channel, clock)
    assert (result.failed, result.delivered) == (1, 0)
    assert len(channel.sent) == sent
    async with database.sessionmaker() as db:
        error = (await db.execute(text("SELECT last_error FROM outbox WHERE failed_at IS NOT NULL"))).scalar_one()
        assert await OutboxRepository(db).backlog() == (0, 1)
    assert error == outbox.EXPIRED
    assert any(r.message == "notification expired" for r in caplog.records)


async def test_an_expired_post_stops_holding_back_its_events_later_rows(database: Database, clock: FakeClock) -> None:
    await enqueue(database, opened(1))
    clock.advance(outbox.MAX_AGE + timedelta(minutes=1))
    await enqueue(database, updated(1, 2), now=clock())
    channel = HintingChannel(n.ChannelUnavailable("slack is down"))
    result = await outbox.drain(database.sessionmaker, channel, clock)
    # The post is too old to send, and the update, with no message to edit, is closed out.
    assert (channel.calls, result.failed, result.delivered) == (0, 1, 1)
    async with database.sessionmaker() as db:
        rows = (await db.execute(text("SELECT failed_at IS NOT NULL, last_error FROM outbox ORDER BY id"))).all()
    assert rows == [(1, outbox.EXPIRED), (0, outbox.NO_MESSAGE)]


async def test_an_outage_ending_late_still_sends_only_the_newest_update(database: Database, clock: FakeClock) -> None:
    """Status posts need no age rule of their own: updates coalesce into the newest state."""
    await posted_call(database, clock)
    for count in range(2, 7):
        await enqueue(database, updated(1, count))
        await outbox.drain(database.sessionmaker, HintingChannel(n.ChannelUnavailable("down")), clock)
        clock.advance(timedelta(hours=1))
    channel = Edits()
    await outbox.drain(database.sessionmaker, channel, clock)
    assert channel.edits == [6]


async def test_a_response_reminder_is_dropped_once_the_call_moves_on(database: Database, clock: FakeClock) -> None:
    """The call left collecting while the reminder waited, such as through an outage."""
    await enqueue(database, n.ResponseReminder(info(1), n.PersonInfo(7, "Kim")))
    async with database.sessionmaker() as db:
        await db.execute(text("UPDATE event SET state='done' WHERE id=1"))
        await db.commit()
    channel = RecordingChannel()
    result = await outbox.drain(database.sessionmaker, channel, clock)
    assert (channel.sent, result.superseded) == ([], 1)
    async with database.sessionmaker() as db:
        note = (await db.execute(text("SELECT last_error FROM outbox"))).scalar_one()
    assert note == SUPERSEDED_BY_PROGRESS


async def test_a_response_reminder_is_still_sent_while_the_call_collects(database: Database, clock: FakeClock) -> None:
    await enqueue(database, n.ResponseReminder(info(1), n.PersonInfo(7, "Kim")))
    channel = RecordingChannel()
    await outbox.drain(database.sessionmaker, channel, clock)
    assert [s.kind for s in channel.sent] == ["response_reminder"]


@dataclass
class DownEdits(Edits):
    """Every edit finds the channel unavailable until ``up``."""

    up: bool = False

    async def update(self, ref: n.MessageRef, notification: n.Notification) -> None:
        if not self.up:
            raise n.ChannelUnavailable("slack is down")
        await super().update(ref, notification)


async def test_a_fresh_update_merged_into_an_old_row_is_not_expired(database: Database, clock: FakeClock) -> None:
    """The age limit is on the newest content: a row that waited out a long outage and then took
    on a fresh update carries state that is minutes old."""
    await posted_call(database, clock)
    channel = DownEdits()
    await enqueue(database, updated(1, 2), now=clock())
    for _ in range(24):  # Slack stays down for 24 hours; the row is tried hourly, never claimed
        clock.advance(timedelta(hours=1))
        await outbox.drain(database.sessionmaker, channel, clock)
    await enqueue(database, updated(1, 9), now=clock())  # merges into the same, untried row
    assert len([e for e in await entries(database) if e.kind == "call_updated"]) == 1
    clock.advance(timedelta(hours=1))  # the row is now 25 hours old, its content 1 hour
    channel.up = True
    result = await outbox.drain(database.sessionmaker, channel, clock)
    assert (result.delivered, result.failed, channel.edits) == (1, 0, [9])


async def test_an_update_nobody_refreshed_does_expire(database: Database, clock: FakeClock) -> None:
    await posted_call(database, clock)
    await enqueue(database, updated(1, 2), now=clock())
    clock.advance(outbox.MAX_AGE + timedelta(minutes=1))
    channel = DownEdits(up=True)
    result = await outbox.drain(database.sessionmaker, channel, clock)
    assert (result.failed, channel.edits) == (1, [])


@pytest.mark.parametrize(
    ("change", "note"),
    [
        ("UPDATE event SET state='voting' WHERE id=1", SUPERSEDED_BY_PROGRESS),
        ("UPDATE event SET state='decided' WHERE id=1", SUPERSEDED_BY_PROGRESS),
        ("UPDATE event SET state='cancelled' WHERE id=1", SUPERSEDED_BY_CALL_OFF),
        ("UPDATE event SET run=2 WHERE id=1", SUPERSEDED_BY_CALL_OFF),  # started again
    ],
)
async def test_a_response_reminder_is_closed_when_the_call_moves_on_any_way(
    database: Database, clock: FakeClock, change: str, note: str
) -> None:
    await enqueue(database, n.ResponseReminder(info(1), n.PersonInfo(7, "Kim")))
    async with database.sessionmaker() as db:
        await db.execute(text(change))
        await db.commit()
    channel = RecordingChannel()
    result = await outbox.drain(database.sessionmaker, channel, clock)
    assert (channel.sent, result.superseded) == ([], 1)
    async with database.sessionmaker() as db:
        assert (await db.execute(text("SELECT last_error FROM outbox"))).scalar_one() == note


def roles_to_choose() -> n.RolesToChoose:
    kim = n.PersonInfo(7, "Kim")
    item = n.ItemInfo(3, "Siam Garden", ItemKind.RESTAURANT)
    proposal = n.ProposalInfo(4, 1, item, Mode.PICKUP, (), ProposalSource.SYSTEM)
    decision = n.DecisionInfo(
        proposal, NOW, 2, (n.ParticipantInfo(kim),), (n.AssignmentInfo(AssignmentRole.COORDINATOR, kim),)
    )
    return n.RolesToChoose(info(1), kim, decision, NOW + timedelta(hours=1))


@pytest.mark.parametrize(
    ("state", "sent"), [("decided", True), ("done", False), ("cancelled", False), ("voting", False)]
)
async def test_roles_to_choose_goes_only_while_the_call_is_decided(
    database: Database, clock: FakeClock, state: str, sent: bool
) -> None:
    await enqueue(database, replace(roles_to_choose(), member=n.PersonInfo(1, "Alex")))
    async with database.sessionmaker() as db:  # it goes only to the coordinator (#515)
        await db.execute(
            text("UPDATE event SET state = :state, coordinator_id = 1, roles_due_at = :due WHERE id = 1"),
            {"state": state, "due": "2026-10-23 00:00:00"},
        )
        await db.commit()
    channel = RecordingChannel()
    await outbox.drain(database.sessionmaker, channel, clock)
    assert [s.kind for s in channel.sent] == (["roles_to_choose"] if sent else [])


@pytest.mark.parametrize(("state", "sent"), [("voting", True), ("done", True), ("cancelled", False)])
async def test_maybe_resolved_is_dropped_only_by_a_call_off(
    database: Database, clock: FakeClock, state: str, sent: bool
) -> None:
    await enqueue(database, n.MaybeResolved(info(1), n.PersonInfo(7, "Kim")))
    async with database.sessionmaker() as db:
        await db.execute(text("UPDATE event SET state = :state WHERE id = 1"), {"state": state})
        await db.commit()
    channel = RecordingChannel()
    await outbox.drain(database.sessionmaker, channel, clock)
    assert [s.kind for s in channel.sent] == (["maybe_resolved"] if sent else [])


async def assigned(database: Database, role: str = "pickup", member_id: int = 1) -> None:
    """Assignment 5 of call 1: ``member_id`` has ``role``."""
    async with database.sessionmaker() as db:
        await db.execute(
            text(
                "INSERT INTO assignment (id, household_id, event_id, member_id, role, created_at) "
                "VALUES (5, 1, 1, :m, :r, '2026-10-22 20:00:00')"
            ),
            {"m": member_id, "r": role},
        )
        await db.commit()


async def test_assignment_made_still_goes_after_the_call_is_done(database: Database, clock: FakeClock) -> None:
    alex = n.PersonInfo(1, "Alex")
    decision = roles_to_choose().decision
    await assigned(database)
    await enqueue(database, n.AssignmentMade(info(1), 5, alex, (AssignmentRole.PICKUP,), decision))
    async with database.sessionmaker() as db:
        await db.execute(text("UPDATE event SET state='done' WHERE id=1"))
        await db.commit()
    channel = RecordingChannel()
    await outbox.drain(database.sessionmaker, channel, clock)
    assert [s.kind for s in channel.sent] == ["assignment_made"]


@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM assignment WHERE id = 5",  # the role went to someone else, or nobody
        "UPDATE assignment SET role = 'order' WHERE id = 5",  # they no longer have a role it names
    ],
)
async def test_assignment_made_closes_once_the_role_moved_on(database: Database, clock: FakeClock, change: str) -> None:
    """A retry must never say "You're picking up" after "You're off it" (#331)."""
    alex = n.PersonInfo(1, "Alex")
    await assigned(database)
    await enqueue(database, n.AssignmentMade(info(1), 5, alex, (AssignmentRole.PICKUP,), roles_to_choose().decision))
    async with database.sessionmaker() as db:
        await db.execute(text(change))
        await db.commit()
    channel = RecordingChannel()
    result = await outbox.drain(database.sessionmaker, channel, clock)
    assert (channel.sent, result.superseded) == ([], 1)
    async with database.sessionmaker() as db:
        assert (await db.execute(text("SELECT last_error FROM outbox"))).scalar_one() == SUPERSEDED_BY_ROLE_MOVE


@pytest.mark.parametrize(
    ("asked", "wait"),
    [
        (120, timedelta(minutes=2)),  # longer than the outage backoff: Slack's ask wins
        (5, timedelta(seconds=30)),  # shorter: the outage backoff wins
        (86_400, timedelta(hours=1)),  # beyond the cap: at most an hour
    ],
)
async def test_a_rate_limit_waits_as_asked_without_using_an_attempt(
    database: Database, clock: FakeClock, asked: int, wait: timedelta
) -> None:
    await enqueue(database, opened(1), opened(2))
    channel = HintingChannel(SlackRateLimited("slow down", retry_after=asked))
    result = await outbox.drain(database.sessionmaker, channel, clock)
    assert (result.retrying, result.stopped, result.failed) == (1, True, 0)
    first = (await entries(database))[0]
    assert (first.attempts, first.available_at) == (0, clock() + wait)
