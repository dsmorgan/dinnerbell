# SPDX-License-Identifier: AGPL-3.0-or-later
"""How many direct messages going out to eat sends (#57), counted per member through the real
outbox. Five members: people hear about the first place only, and the coordinator hears once."""

from __future__ import annotations

from collections import Counter

import pytest

from dinnerbell.domain.catalog import Mode
from dinnerbell.domain.events import EventState, GoingOut, RoleOffer, Status
from dinnerbell.domain.meals import Slot
from dinnerbell.domain.notifications import from_payload
from dinnerbell.services import calls, event_views, going_out, offers
from dinnerbell.services.offers import OfferInput
from tests.support.calls import MEAL, OPENS, VOTE_BY, House, RecordingChannel, dinner_id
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


async def test_a_nomination_back_in_play_messages_nobody(house: House) -> None:
    """Its nominator answers Out, which turns off everyone's I'll go out, then In: the place counts
    again, and I'll go out is back on the call, but nobody is messaged. A place nominated then
    isn't the first, so it messages nobody either."""
    event_id = await all_in(house, claimed=True)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await act(house, calls.respond, house["Sam"], event_id, Status.OUT)
    before = await direct(house)
    await act(house, calls.respond, house["Sam"], event_id, Status.IN)
    assert (await act(house, event_views.event_view, house["Kim"], event_id)).can.go_out
    await nominate(house, "Lee", event_id, item_id=house.items["Taco Place"].id)
    assert await direct(house) == before


async def test_an_offer_that_becomes_a_nomination_follows_the_same_rule(house: House) -> None:
    event_id = await all_in(house, claimed=True)
    at = MEAL.astimezone((await house.context(event_id)).zone).time()
    for who, place in (("Sam", "Noodle Bar"), ("Kim", "Taco Place")):
        item_id = house.items[place].id
        data = OfferInput(slot=Slot.DINNER, day=OPENS.date(), mode=Mode.DINE_IN, at=at, capacity=2, item_id=item_id)
        await act(house, offers.post_offer, house[who], data)
    assert Counter(await direct(house)) == Counter(nominated_to("Alex", "Kim", "Lee", "Jo"))
