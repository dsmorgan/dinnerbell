# SPDX-License-Identifier: AGPL-3.0-or-later
"""A changed meal time tells everyone who's in (#439, spec 5.7): who hears in Slack, when it's
news and when it only corrects the record, a guest without Slack, and the rules that close a
message nobody needs any more. Pushes, guests' included, are in ``test_guest_push``."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from dinnerbell.channels.slack.messages import render
from dinnerbell.config import Settings
from dinnerbell.db.models import OutboxRow
from dinnerbell.domain.catalog import Mode
from dinnerbell.domain.events import AssignmentRole, RoleOffer, Status
from dinnerbell.domain.members import NotifyVia
from dinnerbell.domain.notifications import DeliveryResult, MealTimeChanged, MessageRef, Notification, from_payload
from dinnerbell.services import call_context as cc
from dinnerbell.services import calls, coordinator, guests, outbox, web_app
from dinnerbell.services.coordinator import Adjustment
from dinnerbell.services.outbox import AS_LAST_HEARD, TIME_MOVED_ON, TOLD_AGAIN, as_last_heard
from tests.conftest import invite
from tests.support.calls import RESPOND_BY, House, RecordingChannel
from tests.support.clock import FakeClock
from tests.support.fake_oidc import FakeProvider
from tests.support.slack import SLACK_IDS, link
from tests.support.web import htmx, submit
from tests.test_auth_flow import member, rows
from tests.test_coordinator import CTX, act, add_guest, open_dinner, pick_ids, sent
from tests.test_coordinator import database as database  # the fixtures, re-exported for pytest
from tests.test_coordinator import house as house
from tests.test_events_web import admin as admin
from tests.test_events_web import proposal_ids, sign_in_as, start, tick
from tests.test_push import FakeSender, device, drain, queued, switch
from tests.test_push_domain import SAMPLES
from tests.test_slack_adjust import adjust, as_is, decided, opened_now

pytestmark = pytest.mark.anyio


async def told(house: House) -> set[int]:
    return {n.recipient_id for n in await sent(house, "meal_time_changed")}


async def move(house: House, who: str, event_id: int, at: time) -> None:
    await act(house, calls.set_meal_time, house[who], event_id, at)


async def test_before_the_meal_everyone_in_hears_the_new_time_but_whoever_changed_it(house: House) -> None:
    event_id = await decided(house)
    await move(house, "Sam", event_id, time(19, 0))
    assert await told(house) == {house["Alex"].id, house["Lee"].id}  # Kim never answered
    message: MealTimeChanged = (await sent(house, "meal_time_changed"))[0]
    text = json.dumps(render(message, CTX).payload(), ensure_ascii=False)
    assert "*Sam changed the time for dinner" in text and "Siam Garden" in text
    assert "• *When:* 7:00 PM (it was 6:30 PM)" in text
    assert "is at 7:00 PM now, not 6:30 PM." in text
    assert await sent(house, "decision_updated")  # the decision still updates in place


async def test_the_time_it_already_has_tells_nobody(house: House) -> None:
    event_id = await decided(house)
    await move(house, "Sam", event_id, time(18, 30))
    assert await told(house) == set()


async def test_once_both_times_have_passed_it_only_corrects_the_record(house: House) -> None:
    """At 6:40 PM, moving the 6:30 PM meal to 6:35 PM is a correction; moving it on to 7:30 PM,
    still ahead, is news again."""
    event_id = await decided(house)
    event = await house.event(event_id)
    assert event.meal_time is not None
    house.clock.now = event.meal_time + timedelta(minutes=10)
    await move(house, "Sam", event_id, time(18, 35))
    assert await told(house) == set()
    await move(house, "Sam", event_id, time(19, 30))
    assert await told(house) == {house["Alex"].id, house["Lee"].id}


async def test_a_time_moved_earlier_than_now_is_still_news(house: House) -> None:
    """At 6:00 PM, the 6:30 PM meal moved to 5:45 PM: everyone is late, and needs to hear it."""
    event_id = await decided(house)
    event = await house.event(event_id)
    assert event.meal_time is not None
    house.clock.now = event.meal_time - timedelta(minutes=30)
    await move(house, "Sam", event_id, time(17, 45))
    assert await told(house) == {house["Alex"].id, house["Lee"].id}


async def test_a_guest_without_slack_is_told_through_whoever_invited_them_only_if_they_are_out(house: House) -> None:
    pat = await add_guest(house, "Pat")
    jo = await add_guest(house, "Jo")
    event_id = await open_dinner(house)
    for name in ("Alex", "Sam", "Lee"):
        await act(house, calls.respond, house[name], event_id, Status.IN)
    await act(house, calls.offer_role, house["Alex"], event_id, RoleOffer.PICKUP, True)
    await act(house, guests.invite, house["Lee"], event_id, guest_id=pat.id)
    await act(house, guests.invite, house["Kim"], event_id, guest_id=jo.id)
    await act(house, calls.respond, pat, event_id, Status.IN)
    await act(house, calls.respond, jo, event_id, Status.IN)
    await act(house, calls.claim_coordinator, house["Sam"], event_id)
    house.clock.now = RESPOND_BY
    await house.tick()
    await act(house, calls.lock, house["Sam"], event_id, (await pick_ids(house, event_id))["Siam Garden"])
    await move(house, "Sam", event_id, time(19, 0))
    messages = await sent(house, "meal_time_changed")
    # Lee is in and hears for Pat; Kim, out, hears for Jo. The web app is off: no push-only rows.
    assert {n.recipient_id for n in messages} == {house["Alex"].id, house["Lee"].id, house["Kim"].id}
    (through,) = [n for n in messages if n.via is not None]
    assert (through.member.id, through.via.id) == (jo.id, house["Kim"].id)
    text = json.dumps(render(through, CTX).payload())
    assert "Hi Kim!" in text and "Your guest Jo is in for it." in text
    # Had Kim, who is out, made the change, Jo's message would be a push only, to Jo.
    ctx = await house.context(event_id)
    told_now, pushed = cc.meal_time_changed(ctx, through.was, house["Kim"], house.clock())
    assert jo.id not in {m.member.id for m in told_now}
    assert [(m.member.id, m.via) for m in pushed if m.member.id == jo.id] == [(jo.id, None)]


async def test_a_call_off_closes_the_message_unsent(house: House) -> None:
    event_id = await decided(house)
    await move(house, "Sam", event_id, time(19, 0))
    await act(house, calls.cancel_call, house["Sam"], event_id)
    channel = RecordingChannel()
    await house.drain(channel)
    assert "meal_time_changed" not in channel.kinds and "event_cancelled" in channel.kinds


async def test_a_later_change_replaces_a_message_not_sent_yet(house: House) -> None:
    """Changed to 7:00 PM, then a minute later to 7:30 PM, before the drainer ran: each person
    gets one message, about 7:30 PM, and the older one closes unsent."""
    event_id = await decided(house)
    await move(house, "Sam", event_id, time(19, 0))
    house.clock.now += timedelta(minutes=1)
    await move(house, "Sam", event_id, time(19, 30))
    channel = RecordingChannel()
    await house.drain(channel)
    went = [s for s in channel.sent if s.kind == "meal_time_changed"]
    assert sorted(s.recipient for s in went) == sorted([house["Alex"].id, house["Lee"].id])
    async with house.sessionmaker() as db:
        rows = list(await db.scalars(select(OutboxRow).where(OutboxRow.kind == "meal_time_changed")))
    assert len(rows) == 4
    for row in rows:
        message = from_payload(row.kind, row.payload)
        assert isinstance(message, MealTimeChanged)
        latest = message.decision.meal_time.astimezone(ZoneInfo(message.event.timezone)).time() == time(19, 30)
        assert (row.last_error is None) is latest and (row.last_error == TIME_MOVED_ON) is not latest


async def test_adjust_in_slack_tells_everyone_too(house: House) -> None:
    event_id = await decided(house)
    wanted = replace(as_is(house), meal_time=time(19, 0))
    await adjust(house, "Sam", event_id, wanted)
    assert await told(house) == {house["Alex"].id, house["Lee"].id}


# What the message says it was --------------------------------------------------------------------


@dataclass
class Keeping(RecordingChannel):
    """Keeps each direct message about the meal time as it went."""

    went: list[MealTimeChanged] = field(default_factory=list)

    async def deliver(self, notification: Notification, *, thread: MessageRef | None = None) -> DeliveryResult:
        if isinstance(notification, MealTimeChanged):
            self.went.append(notification)
        return await super().deliver(notification, thread=thread)


def local(moment: object, message: MealTimeChanged) -> time:
    assert hasattr(moment, "astimezone")
    return moment.astimezone(ZoneInfo(message.event.timezone)).time()  # type: ignore[no-any-return]


async def closed_notes(house: House) -> list[str | None]:
    async with house.sessionmaker() as db:
        found = await db.scalars(select(OutboxRow).where(OutboxRow.kind == "meal_time_changed").order_by(OutboxRow.id))
        return [row.last_error for row in found]


async def test_a_change_undone_before_its_message_went_tells_nobody(house: House) -> None:
    """6:30 PM to 7:00 PM and back to 6:30 PM before the drainer ran: nobody heard 7:00 PM, so
    "moved to 6:30 PM, it was 7:00 PM" would only confuse. Both messages close unsent."""
    event_id = await decided(house)
    await move(house, "Sam", event_id, time(19, 0))
    house.clock.now += timedelta(minutes=1)
    await move(house, "Sam", event_id, time(18, 30))
    channel = Keeping()
    await house.drain(channel)
    assert channel.went == []
    assert await closed_notes(house) == [TIME_MOVED_ON, TIME_MOVED_ON, AS_LAST_HEARD, AS_LAST_HEARD]


async def test_two_changes_before_the_message_went_say_the_time_they_last_heard(house: House) -> None:
    """6:30 PM to 7:00 PM to 7:30 PM: the one message says it was 6:30 PM, not 7:00 PM."""
    event_id = await decided(house)
    await move(house, "Sam", event_id, time(19, 0))
    house.clock.now += timedelta(minutes=1)
    await move(house, "Sam", event_id, time(19, 30))
    channel = Keeping()
    await house.drain(channel)
    assert sorted(m.recipient_id for m in channel.went) == sorted([house["Alex"].id, house["Lee"].id])
    for message in channel.went:
        assert (local(message.decision.meal_time, message), local(message.was, message)) == (time(19, 30), time(18, 30))


async def test_once_a_message_went_the_next_says_the_time_it_named(house: House) -> None:
    """7:00 PM went out; then back to 6:30 PM: that's news, and it was 7:00 PM."""
    event_id = await decided(house)
    await move(house, "Sam", event_id, time(19, 0))
    await house.drain(Keeping())
    house.clock.now += timedelta(minutes=1)
    await move(house, "Sam", event_id, time(18, 30))
    channel = Keeping()
    await house.drain(channel)
    assert len(channel.went) == 2
    for message in channel.went:
        assert (local(message.decision.meal_time, message), local(message.was, message)) == (time(18, 30), time(19, 0))


async def test_on_both_slack_and_the_device_each_say_what_they_told(house: House) -> None:
    """Lee is on **Both**. 7:00 PM went to Slack but not yet to Lee's phone; then back to
    6:30 PM. Slack told Lee 7:00 PM, so Slack now says the time moved to 6:30 PM. It also says
    the time was 7:00 PM. The phone never showed 7:00 PM, so it shows nothing: the undo closes
    as the time Lee last heard there, and the 7:00 PM push as superseded."""
    event_id = await decided(house)
    await switch(house, True)
    await link(house, "Lee", SLACK_IDS["Lee"])
    async with house.sessionmaker() as db:
        await web_app.set_my_notify_via(db, house["Lee"], NotifyVia.BOTH, now=house.clock())
    phone = await device(house, "Lee")
    await move(house, "Sam", event_id, time(19, 0))
    await house.drain(Keeping())  # Slack only: the push waits
    house.clock.now += timedelta(minutes=1)
    await move(house, "Sam", event_id, time(18, 30))
    channel = Keeping()
    await house.drain(channel)
    sender = FakeSender()
    while (await drain(house, sender)).sent:
        pass
    (lees,) = [m for m in channel.went if m.recipient_id == house["Lee"].id]
    assert (local(lees.decision.meal_time, lees), local(lees.was, lees)) == (time(18, 30), time(19, 0))
    assert sender.sent == []
    assert await queued(house) == [  # (whose, device, note, sent, closed)
        ("Lee", phone, TIME_MOVED_ON, False, True),
        ("Lee", phone, AS_LAST_HEARD, False, True),
    ]


async def test_a_time_put_back_after_your_own_change_is_news_to_you(house: House) -> None:
    """Sam moves dinner to 8:30 PM, Alex moves it to 7:15 PM, and Sam puts it back (#514). Nobody
    messages Alex about their own change, so 8:30 PM is news to Alex, in Slack and on the phone."""
    event_id = await decided(house)
    await switch(house, True)
    await link(house, "Alex", SLACK_IDS["Alex"])
    async with house.sessionmaker() as db:
        await web_app.set_my_notify_via(db, house["Alex"], NotifyVia.BOTH, now=house.clock())
    await device(house, "Alex")
    heard: list[list[tuple[time, time]]] = []
    pushed: list[list[str]] = []
    for who, at in (("Sam", time(20, 30)), ("Alex", time(19, 15)), ("Sam", time(20, 30))):
        house.clock.now += timedelta(minutes=1)
        await move(house, who, event_id, at)
        channel, sender = Keeping(), FakeSender()
        await house.drain(channel)
        while (await drain(house, sender)).sent:
            pass
        alexs = [m for m in channel.went if m.recipient_id == house["Alex"].id]
        heard.append([(local(m.decision.meal_time, m), local(m.was, m)) for m in alexs])
        titles = [json.loads(body)["notification"]["title"] for _, body, *_ in sender.sent]
        pushed.append([title for title in titles if "moved to" in title])
    assert heard == [[(time(20, 30), time(18, 30))], [], [(time(20, 30), time(19, 15))]]
    assert pushed == [["Dinner moved to 8:30 PM"], [], ["Dinner moved to 8:30 PM"]]


async def test_someone_who_changes_the_time_before_a_message_went_never_hears_the_old_one(house: House) -> None:
    """Sam moves dinner to 8:30 PM, and Alex moves it to 7:15 PM before Alex's message goes: it
    closes unsent, since 8:30 PM isn't right any more (#514). Lee hears only 7:15 PM."""
    event_id = await decided(house)
    await move(house, "Sam", event_id, time(20, 30))
    house.clock.now += timedelta(minutes=1)
    await move(house, "Alex", event_id, time(19, 15))
    channel = Keeping()
    await house.drain(channel)
    assert {m.recipient_id for m in channel.went} == {house["Sam"].id, house["Lee"].id}
    assert {local(m.decision.meal_time, m) for m in channel.went} == {time(19, 15)}
    assert (await closed_notes(house)).count(TIME_MOVED_ON) == 2  # Alex's and Lee's about 8:30 PM


async def test_a_time_put_back_before_any_message_went_is_told_once(house: House) -> None:
    """8:30 PM, 7:15 PM by Alex, and 8:30 PM again, all before the drainer ran: both of Alex's
    messages name the right time, so only the newer one goes."""
    event_id = await decided(house)
    for who, at in (("Sam", time(20, 30)), ("Alex", time(19, 15)), ("Sam", time(20, 30))):
        house.clock.now += timedelta(minutes=1)
        await move(house, who, event_id, at)
    channel = Keeping()
    await house.drain(channel)
    (alexs,) = [m for m in channel.went if m.recipient_id == house["Alex"].id]
    assert (local(alexs.decision.meal_time, alexs), local(alexs.was, alexs)) == (time(20, 30), time(19, 15))
    assert TOLD_AGAIN in await closed_notes(house)


async def test_your_own_changes_count_even_when_an_earlier_message_never_went(house: House) -> None:
    """Sam moves dinner to 8:30 PM, and Alex to 7:15 PM before hearing of it, then back to 8:30 PM.
    Sam puts it back to 6:30 PM, the time Alex knew at first. Alex set 8:30 PM, so that's news
    (#514), in Slack and on the phone."""
    event_id = await decided(house)
    await switch(house, True)
    await link(house, "Alex", SLACK_IDS["Alex"])
    async with house.sessionmaker() as db:
        await web_app.set_my_notify_via(db, house["Alex"], NotifyVia.BOTH, now=house.clock())
    await device(house, "Alex")
    channel, sender = Keeping(), FakeSender()
    steps = (("Sam", time(20, 30)), ("Alex", time(19, 15)), ("Alex", time(20, 30)), ("Sam", time(18, 30)))
    for n, (who, at) in enumerate(steps):
        house.clock.now += timedelta(minutes=1)
        await move(house, who, event_id, at)
        if n > 0:  # nothing went before Alex's first change
            await house.drain(channel)
            while (await drain(house, sender)).sent:
                pass
    (alexs,) = [m for m in channel.went if m.recipient_id == house["Alex"].id]
    assert (local(alexs.decision.meal_time, alexs), local(alexs.was, alexs)) == (time(18, 30), time(20, 30))
    titles = [json.loads(body)["notification"]["title"] for _, body, *_ in sender.sent]
    assert [t for t in titles if "moved to" in t] == ["Dinner moved to 6:30 PM"]


@dataclass
class Row:
    """A meal-time message as the outbox keeps it, in the model below."""

    to: int
    by: int
    message: MealTimeChanged
    state: str = "waiting"


def model_drain(rows: list[Row], known: list[datetime], current: datetime) -> None:
    """One drainer pass over ``rows``, by its rules, with ``as_last_heard`` itself. What each
    message says it was must be what its reader knew, unless they changed it themselves since."""
    for n, row in enumerate(rows):
        if row.state != "waiting":
            continue
        row.state = "closed"
        newer = any(r.to == row.to and r.state != "closed" for r in rows[n + 1 :])
        if row.message.decision.meal_time != current or newer:
            continue
        earlier = [(r.message, r.by == row.to or r.state == "sent") for r in rows[:n] if row.to in (r.to, r.by)]
        found = as_last_heard(row.message, earlier)  # type: ignore[arg-type]  # payloads, decoded already
        if isinstance(found, MealTimeChanged):
            if not any(r.by == row.to for r in rows[n + 1 :]):  # else it's from before a change of their own
                assert found.was == known[row.to]
            known[row.to] = current
            row.state = "sent"


@pytest.mark.parametrize(("people", "changes"), [(2, 5), (3, 4)])
def test_everyone_ends_up_knowing_the_time_whatever_the_order(
    monkeypatch: pytest.MonkeyPatch, people: int, changes: int
) -> None:
    """Every order of up to ``changes`` changes by ``people`` people among three times, with and
    without a drainer pass after each: after a last pass, everyone knows the time it is (#514).
    The first change is always person 0's to the second time, since names and times are alike."""
    monkeypatch.setattr(outbox, "from_payload", lambda kind, payload: payload)
    sample = SAMPLES["meal_time_changed"]
    assert isinstance(sample, MealTimeChanged)
    times = [sample.was + timedelta(hours=n) for n in range(3)]
    ends = 0

    def step(rows: list[Row], known: list[datetime], current: datetime, left: int) -> None:
        nonlocal ends
        for by in range(people):
            for new in times:
                if new == current or (not rows and (by, new) != (0, times[1])):
                    continue
                message = replace(sample, was=current, decision=replace(sample.decision, meal_time=new))
                queued_now = [Row(to, by, message) for to in range(people) if to != by]
                for drained in (True, False):
                    after = [replace(r) for r in (*rows, *queued_now)]
                    knows = [new if n == by else t for n, t in enumerate(known)]
                    if drained:
                        model_drain(after, knows, new)
                        assert knows == [new] * people
                        ends += 1
                    if left > 1:
                        step(after, knows, new, left - 1)

    step([], [times[0]] * people, times[0], changes)
    assert ends > 1000


# Who hears, more ----------------------------------------------------------------------------------


async def test_someone_inactive_who_is_in_hears_nothing(house: House) -> None:
    event_id = await decided(house)
    await move(house, "Sam", event_id, time(19, 0))
    ctx = await house.context(event_id)
    lee = house["Lee"].id
    ctx.members[lee] = replace(ctx.members[lee], active=False)
    event = await house.event(event_id)
    assert event.meal_time is not None
    told_now, pushed = cc.meal_time_changed(ctx, event.meal_time - timedelta(minutes=30), house["Sam"], house.clock())
    assert {m.recipient_id for m in told_now} == {house["Alex"].id} and pushed == []


def test_change_the_plan_on_the_web_tells_everyone_in(
    admin: TestClient, provider: FakeProvider, clock: FakeClock, migrated: Settings
) -> None:
    """The admin is in and picks up; Sam coordinates and changes the time on the call's page."""
    event_id = start(admin)
    submit(admin, f"/events/{event_id}/respond", {"status": "in"})
    submit(admin, f"/events/{event_id}/offer", {"role": "pickup", "offered": "1"})
    invite(admin, "sam@example.com", "Sam")
    sign_in_as(admin, provider, "sam@example.com")
    submit(admin, f"/events/{event_id}/respond", {"status": "in"})
    submit(admin, f"/events/{event_id}/coordinate")
    clock.advance(timedelta(minutes=90))
    tick(admin, clock)
    first, *_ = proposal_ids(migrated)
    assert htmx(admin, f"/events/{event_id}/proposals/{first}/lock", {}).status_code == 200
    assert htmx(admin, f"/events/{event_id}/meal-time", {"at": "19:15"}).status_code == 200
    found = [from_payload(r.kind, r.payload) for r in rows(migrated, OutboxRow) if r.kind == "meal_time_changed"]
    (message,) = found
    assert isinstance(message, MealTimeChanged)
    assert message.recipient_id == member(migrated, "admin@example.com").id
    assert local(message.decision.meal_time, message) == time(19, 15)


async def shown(house: House, event_id: int) -> Adjustment:
    origin = await opened_now(house, event_id)
    assert origin.opened is not None
    o = origin.opened
    return Adjustment(o.meal_time, o.assignee_id, o.coordinator_id, o.mode, o.pickup_id, item_id=o.item_id)


async def test_adjusting_the_time_and_the_place_sends_both_messages(house: House) -> None:
    event_id = await decided(house)
    opened = await shown(house, event_id)
    wanted = Adjustment(time(19, 0), item_id=house.items["Taqueria"].id, place_mode=Mode.PICKUP)
    await act(house, coordinator.adjust, house["Sam"], event_id, wanted, opened=opened, run=1)
    assert await told(house) == {house["Alex"].id, house["Lee"].id}
    place = await sent(house, "place_changed")
    assert place and all(local(m.decision.meal_time, m) == time(19, 0) for m in place)  # it names the new time


async def test_adjusting_the_time_and_handing_off_sends_both_messages(house: House) -> None:
    """Lee takes over coordinating: Lee hears about the time, then gets the hand-off's message."""
    event_id = await decided(house)
    opened = await shown(house, event_id)
    await act(
        house,
        coordinator.adjust,
        house["Sam"],
        event_id,
        Adjustment(time(19, 0), coordinator_id=house["Lee"].id),
        opened=opened,
        run=1,
    )
    assert await told(house) == {house["Alex"].id, house["Lee"].id}
    handed = [n for n in await sent(house, "assignment_made") if n.member.id == house["Lee"].id][-1]
    assert AssignmentRole.COORDINATOR in handed.roles  # the hand-off's own message
    lees = [e for e in await house.outbox() if e.payload.get("member", {}).get("id") == house["Lee"].id]
    order = [e.kind for e in lees if e.kind in ("meal_time_changed", "assignment_made")]
    assert order[-2:] == ["meal_time_changed", "assignment_made"]  # the time first, then the hand-off
