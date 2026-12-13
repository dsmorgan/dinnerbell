# SPDX-License-Identifier: AGPL-3.0-or-later
"""A changed meal time tells everyone who's in (#439, spec 5.7): who hears in Slack, when it's
news and when it only corrects the record, a guest without Slack, and the rules that close a
message nobody needs any more. Pushes, guests' included, are in ``test_guest_push``."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from dinnerbell.channels.slack.messages import render
from dinnerbell.db.models import OutboxRow
from dinnerbell.domain.events import RoleOffer, Status
from dinnerbell.domain.notifications import MealTimeChanged, from_payload
from dinnerbell.services import calls, guests
from dinnerbell.services.outbox import TOLD_AGAIN
from tests.support.calls import RESPOND_BY, House, RecordingChannel
from tests.test_coordinator import CTX, act, add_guest, open_dinner, pick_ids, sent
from tests.test_coordinator import database as database  # the fixtures, re-exported for pytest
from tests.test_coordinator import house as house
from tests.test_slack_adjust import adjust, as_is, decided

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
        assert (row.last_error is None) is latest and (row.last_error == TOLD_AGAIN) is not latest


async def test_adjust_in_slack_tells_everyone_too(house: House) -> None:
    event_id = await decided(house)
    wanted = replace(as_is(house), meal_time=time(19, 0))
    await adjust(house, "Sam", event_id, wanted)
    assert await told(house) == {house["Alex"].id, house["Lee"].id}
