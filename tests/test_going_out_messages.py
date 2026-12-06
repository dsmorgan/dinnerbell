# SPDX-License-Identifier: AGPL-3.0-or-later
"""How many direct messages going out to eat sends (#57), counted per member through the real
outbox. Five members: people hear about the only place in play, new or back, and the coordinator hears once."""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from dinnerbell.db.models import OutboxRow
from dinnerbell.domain.catalog import Mode
from dinnerbell.domain.events import EventState, GoingOut, RoleOffer, Status
from dinnerbell.domain.meals import Slot
from dinnerbell.domain.notifications import SUPERSEDED_BY_PROGRESS, from_payload
from dinnerbell.services import call_admin, calls, going_out, offers
from dinnerbell.services.offers import OfferInput
from tests.support.calls import MEAL, OPENS, VOTE_BY, ZONE, House, RecordingChannel, dinner_id
from tests.test_going_out import act, close_answers, database, house, nominate

__all__ = ["database", "house"]
pytestmark = pytest.mark.anyio

EVERYONE = ("Alex", "Sam", "Kim", "Lee", "Jo")


async def all_in(house: House, *, claimed: bool, out: str | None = None) -> int:
    """Five members answer before the reminder, all in but ``out``. Alex can pick up, and
    coordinates if it's ``claimed``."""
    await house.add_member("Jo")
    house.clock.now = OPENS
    await house.tick()
    event_id = await dinner_id(house)
    for name in EVERYONE:
        await act(house, calls.respond, house[name], event_id, Status.OUT if name == out else Status.IN)
    await act(house, calls.offer_role, house["Alex"], event_id, RoleOffer.PICKUP, True)
    if claimed:
        await act(house, calls.claim_coordinator, house["Alex"], event_id)
    return event_id


async def direct(house: House) -> list[tuple[str, str]]:
    """Each direct message queued so far, as its kind and who gets it, in the order queued."""
    names = {m.id: n for n, m in house.people.items()}
    found = []
    for entry in await house.outbox():
        to = from_payload(entry.kind, entry.payload).recipient_id
        if to is not None:
            found.append((entry.kind, names[to]))
    return found


async def coordinator(house: House, event_id: int) -> str:
    event = await house.event(event_id)
    return next(n for n, m in house.people.items() if m.id == event.coordinator_id)


def nominated_to(*names: str) -> list[tuple[str, str]]:
    return [("going_out_nominated", n) for n in names]


@pytest.mark.parametrize(("claimed", "total"), [(True, 4), (False, 5)])
async def test_two_nominations_then_a_vote(house: House, claimed: bool, total: int) -> None:
    event_id = await all_in(house, claimed=claimed)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await nominate(house, "Kim", event_id, item_id=house.items["Taco Place"].id)
    await act(house, calls.offer_going_out, house["Lee"], event_id, True)
    await close_answers(house, event_id)
    assert (await house.event(event_id)).going_out is GoingOut.OUT
    house.clock.now = VOTE_BY
    await house.tick()
    assert (await house.event(event_id)).state is EventState.DECIDED
    lead = await coordinator(house, event_id)
    sent = await direct(house)
    picked = [] if claimed else [("coordinator_picked", lead)]
    assert Counter(sent) == Counter(nominated_to("Alex", "Kim", "Lee", "Jo") + picked)
    assert len(sent) == total


@pytest.mark.parametrize(("claimed", "total"), [(True, 4), (False, 5)])
async def test_one_place_decided_at_once(house: House, claimed: bool, total: int) -> None:
    event_id = await all_in(house, claimed=claimed)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    for name in ("Kim", "Lee"):
        await act(house, calls.offer_going_out, house[name], event_id, True)
    await close_answers(house, event_id)
    assert (await house.event(event_id)).state is EventState.DECIDED
    lead = await coordinator(house, event_id)
    sent = await direct(house)
    picked = [] if claimed else [("coordinator_picked", lead)]
    assert Counter(sent) == Counter(nominated_to("Alex", "Kim", "Lee", "Jo") + picked)
    assert len(sent) == total
    # The decision's post names them, so the claimed coordinator still hears.
    (post,) = [e for e in await house.outbox() if e.kind == "decision_made"]
    assert post.payload["event"]["coordinator"]["id"] == house[lead].id
    channel = RecordingChannel()
    await house.drain(channel)
    delivered = [s.kind for s in channel.sent if s.recipient is not None]
    # Everything goes out but the nominations, which the call moved past before they were sent.
    assert delivered == ([] if claimed else ["coordinator_picked"])


@pytest.mark.parametrize("claimed", [True, False])
async def test_a_tie_with_one_member_out(house: House, claimed: bool) -> None:
    event_id = await all_in(house, claimed=claimed, out="Jo")
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await nominate(house, "Lee", event_id, item_id=house.items["Taco Place"].id)
    await close_answers(house, event_id)
    assert (await house.event(event_id)).going_out is GoingOut.TIED
    lead = await coordinator(house, event_id)
    (asked,) = [e for e in await house.outbox() if e.kind == "going_out_to_choose"]
    assert asked.payload["picked"] is not claimed  # one message says both
    assert len(await house.audits("event.coordinator_picked")) == (0 if claimed else 1)  # still audited
    await act(house, going_out.choose, house[lead], event_id, out=True)
    house.clock.now = VOTE_BY
    await house.tick()
    assert (await house.event(event_id)).state is EventState.DECIDED
    sent = await direct(house)
    assert Counter(sent) == Counter([*nominated_to("Alex", "Kim", "Lee"), ("going_out_to_choose", lead)])
    assert len(sent) == 4


async def test_the_tie_message_goes_unsent_once_the_picked_coordinator_hands_off(house: House) -> None:
    event_id = await all_in(house, claimed=False, out="Jo")
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await nominate(house, "Lee", event_id, item_id=house.items["Taco Place"].id)
    await close_answers(house, event_id)
    lead = await coordinator(house, event_id)
    other = next(n for n in ("Alex", "Sam", "Kim", "Lee") if n != lead)
    await act(house, calls.hand_off, house[lead], event_id, house[other].id)
    channel = RecordingChannel()
    await house.drain(channel)
    assert "going_out_to_choose" not in channel.kinds


async def test_a_nomination_after_a_reset_messages_people_again(house: House) -> None:
    event_id = await all_in(house, claimed=True)
    first = await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    await act(house, going_out.withdraw, house["Sam"], event_id, first.id)
    before = await direct(house)
    assert before[4:] == [("going_out_at_home", "Kim")]
    await nominate(house, "Lee", event_id, item_id=house.items["Taco Place"].id)
    await nominate(house, "Lee", event_id, dinnerbell_picks=True)  # the second one messages nobody
    again = (await direct(house))[len(before) :]
    assert Counter(again) == Counter(nominated_to("Alex", "Sam", "Kim", "Jo"))


# Back in play ------------------------------------------------------------------------------------


Step = Callable[[House, int], Awaitable[Any]]


async def answer(house: House, name: str, event_id: int, status: Status) -> None:
    """Answer a minute after whatever came before, as people do."""
    house.clock.now += timedelta(minutes=1)
    await act(house, calls.respond, house[name], event_id, status)


async def offer(house: House, name: str, place: str, mode: Mode) -> None:
    at = MEAL.astimezone(ZoneInfo(ZONE)).time()
    item_id = house.items[place].id
    data = OfferInput(slot=Slot.DINNER, day=OPENS.date(), mode=mode, at=at, capacity=2, item_id=item_id)
    await act(house, offers.post_offer, house[name], data)


async def undo_out(house: House, event_id: int) -> None:
    """What the assistant's Undo does: Sam's In, as it was before the Out."""
    mine = (await house.context(event_id)).response_of(house["Sam"].id)
    assert mine is not None
    earlier = replace(mine, status=Status.IN, going_out=True)
    await act(house, calls.restore_answer, house["Sam"], event_id, earlier, expect=lambda _: None)


BACK: dict[str, Step] = {
    "in": lambda h, e: act(h, calls.respond, h["Sam"], e, Status.IN),
    "ill_go_out": lambda h, e: act(h, calls.offer_going_out, h["Sam"], e, True),
    "offer_role": lambda h, e: act(h, calls.offer_role, h["Sam"], e, RoleOffer.ORDER, True),
    "toggle_role": lambda h, e: act(h, calls.toggle_role, h["Sam"], e, RoleOffer.ORDER),
    "claim": lambda h, e: act(h, calls.claim_coordinator, h["Sam"], e),
    "hand_off": lambda h, e: act(h, calls.hand_off, h["Alex"], e, h["Sam"].id),
    "assigned": lambda h, e: act(h, call_admin.assign_coordinator, h["Alex"], e, h["Sam"].id),
    "offer_at_home": lambda h, _: offer(h, "Sam", "Taco Place", Mode.PICKUP),
    "undo": undo_out,
}


FROM_MAYBE = ("in", "claim", "hand_off", "assigned", "offer_at_home", "undo")  # a role offer leaves a maybe one


@pytest.mark.parametrize(("path", "away"), [(p, Status.OUT) for p in BACK] + [(p, Status.MAYBE) for p in FROM_MAYBE])
async def test_a_nomination_back_in_play_messages_people_again(house: House, path: str, away: Status) -> None:
    """Sam's is the only place. He answers Out or Maybe, then is in again, whichever way: everyone
    in at home hears again, and he doesn't. A place nominated then isn't the first."""
    event_id = await all_in(house, claimed=path != "claim")
    await house.add_member("Max")  # hasn't answered, so Undo doesn't close answers early
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    await answer(house, "Jo", event_id, Status.MAYBE)
    await answer(house, "Sam", event_id, away)
    before = await direct(house)
    assert before[-1] == ("going_out_at_home", "Kim")
    house.clock.now += timedelta(minutes=1)
    await BACK[path](house, event_id)
    mine = (await house.context(event_id)).response_of(house["Sam"].id)
    assert mine is not None and mine.is_in
    again = [m for m in (await direct(house))[len(before) :] if m[0] != "coordinating_given"]
    assert Counter(again) == Counter(nominated_to("Alex", "Kim", "Lee"))  # Jo is a maybe
    sent = await direct(house)
    await nominate(house, "Lee", event_id, dinnerbell_picks=True)
    assert await direct(house) == sent


async def test_a_place_that_returns_is_heard_once_and_the_next_one_is_silent(house: House) -> None:
    event_id = await all_in(house, claimed=True)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    for name in ("Kim", "Lee"):
        await act(house, calls.offer_going_out, house[name], event_id, True)
    first = await direct(house)
    await answer(house, "Sam", event_id, Status.OUT)
    reset = await direct(house)
    assert Counter(reset[len(first) :]) == Counter([("going_out_at_home", "Kim"), ("going_out_at_home", "Lee")])
    await answer(house, "Sam", event_id, Status.IN)
    back = await direct(house)
    assert Counter(back[len(reset) :]) == Counter(nominated_to("Alex", "Kim", "Lee", "Jo"))
    mine = (await house.context(event_id)).response_of(house["Sam"].id)
    assert mine is not None and not mine.going_out  # Out dropped his own, and In leaves it off
    await nominate(house, "Jo", event_id, item_id=house.items["Taco Place"].id)
    assert await direct(house) == back


async def test_an_offer_to_go_out_that_brings_a_nomination_back_messages_once(house: House) -> None:
    """The offer's own place is the news, so the older one isn't a second message."""
    event_id = await all_in(house, claimed=True)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await answer(house, "Sam", event_id, Status.OUT)
    before = len(await house.outbox())
    await offer(house, "Sam", "Taco Place", Mode.DINE_IN)
    told = [e for e in (await house.outbox())[before:] if e.kind == "going_out_nominated"]
    assert len(told) == 4 and {e.payload["place"] for e in told} == {"Taco Place"}
    assert len((await house.context(event_id)).live_nominations) == 2


async def test_several_nominations_back_together_are_one_message_each(house: House) -> None:
    event_id = await all_in(house, claimed=True)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    await nominate(house, "Sam", event_id, dinnerbell_picks=True)
    await answer(house, "Sam", event_id, Status.OUT)
    before = len(await house.outbox())
    await answer(house, "Sam", event_id, Status.IN)
    told = [e for e in (await house.outbox())[before:] if e.kind == "going_out_nominated"]
    assert len(told) == 4 and {e.payload["place"] for e in told} == {"Noodle Bar"}  # the first he nominated


async def test_a_nomination_back_beside_a_live_one_messages_nobody(house: House) -> None:
    event_id = await all_in(house, claimed=True)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await nominate(house, "Lee", event_id, item_id=house.items["Taco Place"].id)
    before = await direct(house)
    await answer(house, "Sam", event_id, Status.OUT)
    await answer(house, "Sam", event_id, Status.IN)
    assert await direct(house) == before


async def test_each_return_messages_once_however_often_in_is_tapped(house: House) -> None:
    event_id = await all_in(house, claimed=True)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    channel = RecordingChannel()
    for _ in range(3):  # the nomination, then Out and In twice
        await house.drain(channel)
        await answer(house, "Sam", event_id, Status.OUT)
        await answer(house, "Sam", event_id, Status.IN)
        await act(house, calls.respond, house["Sam"], event_id, Status.IN)  # a double tap
        await answer(house, "Sam", event_id, Status.IN)
    assert Counter(await direct(house)) == Counter(nominated_to("Alex", "Kim", "Lee", "Jo") * 4)
    await house.drain(channel)
    assert channel.kinds.count("going_out_nominated") == 16


@pytest.mark.parametrize("gone", ["out", "maybe", "taken_back"])
async def test_a_nomination_out_of_play_before_its_message_goes_is_never_delivered(house: House, gone: str) -> None:
    """The outbox closes it just before sending, the first message or a return's."""
    event_id = await all_in(house, claimed=True)
    nomination = await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await answer(house, "Sam", event_id, Status.OUT)
    await answer(house, "Sam", event_id, Status.IN)
    if gone == "taken_back":
        await act(house, going_out.withdraw, house["Sam"], event_id, nomination.id)
    else:
        await answer(house, "Sam", event_id, Status(gone))
    channel = RecordingChannel()
    await house.drain(channel)
    assert "going_out_nominated" not in channel.kinds
    async with house.sessionmaker() as db:
        rows = list(await db.scalars(select(OutboxRow).where(OutboxRow.kind == "going_out_nominated")))
    assert len(rows) == 8 and {r.last_error for r in rows} == {SUPERSEDED_BY_PROGRESS}


async def test_an_offer_that_becomes_a_nomination_follows_the_same_rule(house: House) -> None:
    await all_in(house, claimed=True)
    for who, place in (("Sam", "Noodle Bar"), ("Kim", "Taco Place")):
        await offer(house, who, place, Mode.DINE_IN)
    assert Counter(await direct(house)) == Counter(nominated_to("Alex", "Kim", "Lee", "Jo"))
