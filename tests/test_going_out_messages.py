# SPDX-License-Identifier: AGPL-3.0-or-later
"""How many direct messages going out to eat sends (#57), counted per member through the real
outbox. Five members: people hear about the only place in play, new or back, and the coordinator hears once."""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from dinnerbell.db.models import OutboxRow, PushRow
from dinnerbell.domain.catalog import Mode
from dinnerbell.domain.events import EventState, GoingOut, RoleOffer, Status
from dinnerbell.domain.meals import Slot
from dinnerbell.domain.notifications import (
    SUPERSEDED_BY_PROGRESS,
    DeliveryResult,
    GoingOutNominated,
    MessageRef,
    Notification,
    from_payload,
)
from dinnerbell.services import call_admin, calls, going_out, offers, push
from dinnerbell.services.offers import OfferInput
from tests.conftest import BASE_URL
from tests.support.calls import MEAL, OPENS, VOTE_BY, ZONE, House, RecordingChannel, dinner_id
from tests.test_going_out import act, close_answers, database, house, nominate
from tests.test_push import FakeSender, device, switch

__all__ = ["database", "house"]
pytestmark = pytest.mark.anyio

EVERYONE = ("Alex", "Sam", "Kim", "Lee", "Jo")


async def all_in(house: House, *, claimed: bool, out: str | None = None) -> int:
    """Five members answer before the reminder, all in but ``out``. Alex can pick up, and
    coordinates if it's ``claimed``."""
    if "Jo" not in house.people:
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


async def test_the_tie_message_goes_to_the_new_coordinator_once_the_picked_one_hands_off(house: House) -> None:
    event_id = await all_in(house, claimed=False, out="Jo")
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await nominate(house, "Lee", event_id, item_id=house.items["Taco Place"].id)
    await close_answers(house, event_id)
    lead = await coordinator(house, event_id)
    other = next(n for n in ("Alex", "Sam", "Kim", "Lee") if n != lead)
    await act(house, calls.hand_off, house[lead], event_id, house[other].id)
    channel = RecordingChannel()
    await house.drain(channel)
    asked = [s.recipient for s in channel.sent if s.kind == "going_out_to_choose"]
    assert asked == [house[other].id]  # the new coordinator's, never the old one's (#515)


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


async def test_a_late_join_during_a_home_vote_messages_nobody(house: House) -> None:
    """Sam answered Out, so his place was out of play when home won. Made coordinator during the
    vote, he's in again, but there's nothing to go out to any more."""
    event_id = await all_in(house, claimed=True)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await answer(house, "Sam", event_id, Status.OUT)
    await close_answers(house, event_id)
    before = await direct(house)
    await act(house, call_admin.assign_coordinator, house["Alex"], event_id, house["Sam"].id)
    ctx = await house.context(event_id)
    assert ctx.event.state is EventState.VOTING and ctx.live_nominations  # only the state says no
    assert (await direct(house))[len(before) :] == [("coordinating_given", "Sam")]


# Changes before the first message goes ------------------------------------------------------------


@dataclass
class Listener:
    """Both ways a member hears: Slack's drainer and the push drainer, as (who, place)."""

    house: House
    how: str
    devices: dict[int, str] = field(default_factory=dict)
    channel: Places = field(default_factory=lambda: Places())
    sender: FakeSender = field(default_factory=FakeSender)

    async def drain(self) -> None:
        if self.how == "slack":
            await self.house.drain(self.channel)
        else:
            more = True
            while more:  # a pass takes at most ``push.PER_DEVICE`` for each device
                done = await push.drain(self.house.sessionmaker, self.sender, self.house.clock, BASE_URL)
                more = bool(done.sent or done.closed)

    @property
    def heard(self) -> Counter[tuple[str, str]]:
        names = {m.id: n for n, m in self.house.people.items()}
        if self.how == "slack":
            return Counter((names[n.member.id], n.place) for n in self.channel.nominated)
        found = [(self.devices[target.subscription_id], body.decode()) for target, body, *_ in self.sender.sent]
        return Counter(
            (who, p) for who, body in found for p in ("Noodle Bar", "Taco Place") if f"nominated {p}" in body
        )


@dataclass
class Places(RecordingChannel):
    nominated: list[GoingOutNominated] = field(default_factory=list)

    async def deliver(self, notification: Notification, *, thread: MessageRef | None = None) -> DeliveryResult:
        result = await super().deliver(notification, thread=thread)
        if isinstance(notification, GoingOutNominated):
            self.nominated.append(notification)
        return result


@pytest.fixture(params=["slack", "push"])
async def listener(house: House, request: pytest.FixtureRequest) -> Listener:
    """Everyone hears one way: in Slack, or, with the web app on, on a device each."""
    await house.add_member("Jo")
    found = Listener(house, request.param)
    if found.how == "push":
        await switch(house, True)
        found.devices = {await device(house, name): name for name in EVERYONE}
    return found


def about(place: str, *names: str) -> Counter[tuple[str, str]]:
    return Counter((name, place) for name in names)


@pytest.mark.parametrize("gone", ["taken_back", "out", "own_second"])
async def test_a_first_place_gone_before_its_message_goes_names_the_one_left(listener: Listener, gone: str) -> None:
    """The later place messaged nobody itself, so the waiting message is about it now. Whoever
    nominated it doesn't hear about their own, even with I'll go out off again, and Lee, who'd go
    out already, doesn't hear."""
    house = listener.house
    event_id = await all_in(house, claimed=True)
    first = await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    second = "Sam" if gone == "own_second" else "Kim"
    await nominate(house, second, event_id, item_id=house.items["Taco Place"].id)
    await act(house, calls.offer_going_out, house[second], event_id, False)
    await nominate(house, "Lee", event_id, dinnerbell_picks=True)  # later still, so never the one named
    if gone == "out":
        await answer(house, "Sam", event_id, Status.OUT)
    else:
        await act(house, going_out.withdraw, house["Sam"], event_id, first.id)
    await listener.drain()
    assert listener.heard == about("Taco Place", *(n for n in ("Alex", "Kim", "Jo") if n != second))


@pytest.mark.parametrize("gone", [False, True])
async def test_only_members_still_in_at_home_hear(listener: Listener, gone: bool) -> None:
    """Kim turned on I'll go out, Lee answered Out, and Jo said maybe before the send, so "You're in
    at home" isn't true of them, whether the message keeps its place or names the one left."""
    house = listener.house
    event_id = await all_in(house, claimed=True)
    first = await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    await answer(house, "Lee", event_id, Status.OUT)
    await answer(house, "Jo", event_id, Status.MAYBE)
    if gone:
        await act(house, going_out.withdraw, house["Sam"], event_id, first.id)
    await listener.drain()
    assert listener.heard == about("Taco Place" if gone else "Noodle Bar", "Alex")


@pytest.mark.parametrize("returned", [False, True])
async def test_back_in_at_home_before_the_send_still_hears_once(listener: Listener, returned: bool) -> None:
    """Kim turns I'll go out on and off, and Lee answers Out and In, before the send. With
    ``returned``, Sam's place goes and comes back while Lee is out, so the newer message isn't for
    Lee, and the older one still goes."""
    house = listener.house
    event_id = await all_in(house, claimed=True)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    await answer(house, "Lee", event_id, Status.OUT)
    if returned:
        await answer(house, "Sam", event_id, Status.OUT)
        await answer(house, "Sam", event_id, Status.IN)
    await act(house, calls.offer_going_out, house["Kim"], event_id, False)
    await answer(house, "Lee", event_id, Status.IN)
    await listener.drain()
    assert listener.heard == about("Noodle Bar", "Alex", "Kim", "Lee", "Jo")


async def test_a_message_keeps_its_place_while_its_live_though_an_earlier_one_is_back(listener: Listener) -> None:
    house = listener.house
    event_id = await all_in(house, claimed=True)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await answer(house, "Sam", event_id, Status.OUT)
    await nominate(house, "Kim", event_id, item_id=house.items["Taco Place"].id)
    await answer(house, "Sam", event_id, Status.IN)  # silent, beside Kim's
    await listener.drain()
    assert listener.heard == about("Taco Place", "Alex", "Lee", "Jo")


@pytest.mark.parametrize("other", ["call", "kind"])
async def test_a_newer_row_for_another_call_or_of_another_kind_closes_nothing(listener: Listener, other: str) -> None:
    house = listener.house
    event_id = await all_in(house, claimed=True)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    later = house.clock() + timedelta(days=1)  # still waiting when the first ones go
    async with house.sessionmaker() as db:
        for row in list(await db.scalars(select(OutboxRow).where(OutboxRow.kind == "going_out_nominated"))):
            newer = OutboxRow(
                household_id=row.household_id,
                event_id=None if other == "call" else row.event_id,
                kind="going_out_no_place" if other == "kind" else row.kind,
                payload=row.payload,
                idempotency_key=f"{row.idempotency_key}:newer",
                created_at=row.created_at,
                updated_at=row.updated_at,
                available_at=later,
                attempts=0,
            )
            db.add(newer)
            await db.flush()
            for waiting in list(await db.scalars(select(PushRow).where(PushRow.outbox_id == row.id))):
                db.add(
                    PushRow(
                        household_id=waiting.household_id,
                        outbox_id=newer.id,
                        subscription_id=waiting.subscription_id,
                        member_id=waiting.member_id,
                        created_at=waiting.created_at,
                        available_at=later,
                        attempts=0,
                    )
                )
        await db.commit()
    await listener.drain()
    assert listener.heard == about("Noodle Bar", "Alex", "Kim", "Lee", "Jo")


@pytest.mark.parametrize("listener", ["push"], indirect=True)
async def test_a_newer_push_to_one_device_closes_nothing_on_another(listener: Listener) -> None:
    """The newer push to Kim's tablet closed unsent, so its older one goes, whatever her phone gets."""
    house = listener.house
    tablet = await device(house, "Kim", 2)
    listener.devices[tablet] = "Kim's tablet"
    event_id = await all_in(house, claimed=True)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await answer(house, "Sam", event_id, Status.OUT)
    await answer(house, "Sam", event_id, Status.IN)
    async with house.sessionmaker() as db:
        newest = await db.scalar(
            select(PushRow)
            .join(OutboxRow, OutboxRow.id == PushRow.outbox_id)
            .where(PushRow.subscription_id == tablet, OutboxRow.kind == "going_out_nominated")
            .order_by(PushRow.id.desc())
            .limit(1)
        )
        assert newest is not None
        newest.closed_at = house.clock()
        await db.commit()
    await listener.drain()
    assert listener.heard == about("Noodle Bar", "Alex", "Kim", "Kim's tablet", "Lee", "Jo")


@pytest.mark.parametrize("away", [Status.OUT, Status.MAYBE])
async def test_a_place_gone_and_back_before_its_message_goes_is_one_message(listener: Listener, away: Status) -> None:
    house = listener.house
    event_id = await all_in(house, claimed=True)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    for _ in range(2):
        await answer(house, "Sam", event_id, away)
        await answer(house, "Sam", event_id, Status.IN)
    await listener.drain()
    assert listener.heard == about("Noodle Bar", "Alex", "Kim", "Lee", "Jo")


async def test_back_then_replaced_before_any_message_goes_is_still_one_each(listener: Listener) -> None:
    """Both rules at once: two messages wait for each member, both about a place that's gone, and
    another is live. The newer one goes, about the place that's left."""
    house = listener.house
    event_id = await all_in(house, claimed=True)
    first = await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await answer(house, "Sam", event_id, Status.MAYBE)
    await answer(house, "Sam", event_id, Status.IN)
    await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    await act(house, going_out.withdraw, house["Sam"], event_id, first.id)
    await listener.drain()
    assert listener.heard == about("Taco Place", "Alex", "Kim", "Lee", "Jo")


async def test_only_a_newer_message_that_can_still_arrive_closes_an_older_one(listener: Listener) -> None:
    """Kim's newer message gave up, and Lee's was closed unsent, so their older ones still go."""
    house = listener.house
    event_id = await all_in(house, claimed=True)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await answer(house, "Sam", event_id, Status.OUT)
    await answer(house, "Sam", event_id, Status.IN)
    async with house.sessionmaker() as db:
        rows = list(await db.scalars(select(OutboxRow).where(OutboxRow.kind == "going_out_nominated")))
        newest = {r.payload["member"]["id"]: r for r in sorted(rows, key=lambda r: r.id)}
        kims, lees = newest[house["Kim"].id], newest[house["Lee"].id]
        kims.failed_at, kims.last_error = house.clock(), "gave up"
        lees.delivered_at, lees.last_error = house.clock(), SUPERSEDED_BY_PROGRESS
        for row in await db.scalars(select(PushRow).where(PushRow.outbox_id.in_([kims.id, lees.id]))):
            row.closed_at = house.clock()
        await db.commit()
    await listener.drain()
    assert listener.heard == about("Noodle Bar", "Alex", "Kim", "Lee", "Jo")


async def test_an_older_message_never_follows_a_newer_one_that_arrived(listener: Listener) -> None:
    """The first tries fail and wait to retry, and the return's message arrives meanwhile."""
    house = listener.house
    event_id = await all_in(house, claimed=True)
    await listener.drain()
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    listener.channel.fail, listener.sender.answers = 99, [500] * 4
    await listener.drain()
    listener.channel.fail, listener.sender.sent = 0, []
    house.clock.now += timedelta(seconds=1)
    for status in (Status.MAYBE, Status.IN):
        await act(house, calls.respond, house["Sam"], event_id, status)
    await listener.drain()
    house.clock.now += timedelta(minutes=10)  # the retries are due
    await listener.drain()
    assert listener.heard == about("Noodle Bar", "Alex", "Kim", "Lee", "Jo")


async def test_an_offer_that_becomes_a_nomination_follows_the_same_rule(house: House) -> None:
    await all_in(house, claimed=True)
    for who, place in (("Sam", "Noodle Bar"), ("Kim", "Taco Place")):
        await offer(house, who, place, Mode.DINE_IN)
    assert Counter(await direct(house)) == Counter(nominated_to("Alex", "Kim", "Lee", "Jo"))
