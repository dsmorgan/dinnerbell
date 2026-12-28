# SPDX-License-Identifier: AGPL-3.0-or-later
"""Going out to eat (#57, ADR 0013) through the services: nominating, I'll go out, the count when
answers close, the tie and its choice or timeout, Let Dinnerbell pick, a decision to go out, and
re-running or calling off a call that had nominations."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from dinnerbell.channels.slack.blocks import Directory
from dinnerbell.channels.slack.messages import RenderContext, render
from dinnerbell.config import Settings
from dinnerbell.db.contributions import ContributionRepository
from dinnerbell.db.events import ResponseRepository
from dinnerbell.db.models import NominationRow
from dinnerbell.db.repositories import MemberRepository
from dinnerbell.domain.catalog import ItemKind, Mode
from dinnerbell.domain.contributions import Kind
from dinnerbell.domain.events import (
    CHOOSING_GOING_OUT,
    WORK_ROLES,
    AssignmentRole,
    EventRuleViolation,
    EventState,
    GoingOut,
    Proposal,
    ProposalSource,
    RoleOffer,
    Status,
    Step,
)
from dinnerbell.domain.going_out import (
    ALREADY_CHOSEN,
    DINNERBELL_PICKS_LABEL,
    NO_PLACE_FITS,
    STAYING_IN_NOTE,
    WAIT_RAN_OUT,
)
from dinnerbell.domain.meals import Slot
from dinnerbell.domain.members import Capabilities, Role
from dinnerbell.domain.notifications import CoordinatingGiven, GoingOutToChoose, from_payload
from dinnerbell.domain.preferences import Stance, TargetType
from dinnerbell.services import call_admin, calls, coordinator, event_views, going_out, guests, members, offers
from dinnerbell.services.database import Database, open_database
from dinnerbell.services.errors import NotFound
from dinnerbell.services.lifecycle import DOESNT_FIT, misfit
from dinnerbell.services.offers import OfferInput
from dinnerbell.services.preferences import group_preferences, set_my_preference
from tests.support.calls import OPENS, RESPOND_BY, VOTE_BY, House, RecordingChannel, dinner_id, furnish, make_house
from tests.support.clock import FakeClock

pytestmark = pytest.mark.anyio


@pytest.fixture
async def database(migrated: Settings) -> AsyncIterator[Database]:
    database = open_database(migrated.async_database_url)
    yield database
    await database.close()


@pytest.fixture
async def house(database: Database, clock: FakeClock, migrated: Settings) -> House:
    house = await furnish(await make_house(database.sessionmaker, clock, migrated.admin_email))
    await house.add_item("Taco Place", Mode.PICKUP, Mode.DINE_IN, cuisine="Mexican")
    await house.add_item("Noodle Bar", Mode.DINE_IN, cuisine="Thai")
    return house


async def act(house: House, use_case: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any) -> Any:
    async with house.sessionmaker() as db:
        return await use_case(db, *args, now=house.clock(), **kwargs)


async def open_dinner(house: House, *, home: tuple[str, ...] = ("Alex", "Sam", "Kim")) -> int:
    """Open the dinner call with ``home`` in, and Alex offering to pick up."""
    house.clock.now = OPENS
    await house.tick()
    event_id = await dinner_id(house)
    for name in home:
        await act(house, calls.respond, house[name], event_id, Status.IN)
    await act(house, calls.offer_role, house["Alex"], event_id, RoleOffer.PICKUP, True)
    return event_id


async def nominate(house: House, name: str, event_id: int, **kwargs: Any) -> Any:
    return await act(house, going_out.nominate, house[name], event_id, **kwargs)


async def close_answers(house: House, event_id: int) -> None:
    house.clock.now = RESPOND_BY
    assert await house.tick() == [Step.CLOSE_RESPONSES]


def recipient(entry: Any) -> int:
    return int(entry.idempotency_key.rsplit(":member", 1)[1])


def nominated_to(entries: list[Any]) -> list[tuple[int, str]]:
    return [(recipient(e), e.idempotency_key.split(":")[-2]) for e in entries if e.kind == "going_out_nominated"]


# Nominating ------------------------------------------------------------------------------------


async def test_nominating_turns_on_ill_go_out_and_tells_each_member_at_home_once(house: House) -> None:
    event_id = await open_dinner(house)
    first = await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    ctx = await house.context(event_id)
    assert ctx.response_of(house["Sam"].id).going_out  # type: ignore[union-attr]
    assert sorted(nominated_to(await house.outbox())) == sorted(
        [(house["Alex"].id, str(first.id)), (house["Kim"].id, str(first.id))]
    )
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    await act(house, calls.respond, house["Lee"], event_id, Status.IN)
    await nominate(house, "Alex", event_id, dinnerbell_picks=True)
    assert len(nominated_to(await house.outbox())) == 2  # only the first place messages anyone
    view = await act(house, event_views.event_view, house["Kim"], event_id)
    assert [n.place for n in view.nominations] == ["Taco Place", DINNERBELL_PICKS_LABEL]
    assert view.can.go_out and not view.can.choose_going_out


async def test_ill_go_out_needs_a_nomination(house: House) -> None:
    event_id = await open_dinner(house)
    with pytest.raises(EventRuleViolation) as refused:
        await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    assert refused.value.code == "no_nomination"
    view = await act(house, event_views.event_view, house["Kim"], event_id)
    assert view.can.nominate and not view.can.go_out


async def test_a_nomination_that_doesnt_fit_is_refused_like_a_pick(house: House) -> None:
    event_id = await open_dinner(house)
    mexican = house.tags["Mexican"].id
    await act(house, set_my_preference, house["Kim"], TargetType.TAG, mexican, Stance(veto=True))
    with pytest.raises(EventRuleViolation) as refused:
        await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    assert (str(refused.value), refused.value.code) == (DOESNT_FIT, "doesnt_fit")  # never names the veto
    with pytest.raises(EventRuleViolation) as cooked:
        await nominate(house, "Sam", event_id, item_id=house.items["Sam's Tacos"].id)
    assert cooked.value.code == "not_a_restaurant"
    with pytest.raises(EventRuleViolation) as not_in:
        await nominate(house, "Lee", event_id, item_id=house.items["Noodle Bar"].id)
    assert not_in.value.code == "not_in"
    with pytest.raises(EventRuleViolation) as no_cuisine:
        await nominate(house, "Sam", event_id, free_text="Pho Corner")
    assert no_cuisine.value.code == "no_cuisine"
    assert (await house.context(event_id)).nominations == []


async def test_an_unmarked_restaurant_can_be_nominated_and_deciding_marks_it(house: House) -> None:
    event_id = await open_dinner(house)
    garden = house.items["Siam Garden"]
    nomination = await nominate(house, "Sam", event_id, free_text=" siam GARDEN ")  # no cuisine needed
    assert (nomination.item_id, nomination.free_text) == (garden.id, None)
    view = await act(house, event_views.event_view, house["Kim"], event_id)
    assert [i.name for i in view.places.dine_in] == ["Noodle Bar", "Taco Place"]
    assert [i.name for i in view.places.others] == ["Siam Garden", "Taqueria"]
    assert Mode.DINE_IN not in (await house.context(event_id)).items[garden.id].modes  # only the decision marks it
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    await close_answers(house, event_id)
    event = await house.event(event_id)
    assert (event.state, event.decided_item_id, event.decided_mode) == (EventState.DECIDED, garden.id, Mode.DINE_IN)
    items = (await house.context(event_id)).items
    assert items[garden.id].modes == {Mode.PICKUP, Mode.DELIVERY, Mode.DINE_IN}
    assert len([i for i in items.values() if i.key == garden.key]) == 1  # never a duplicate
    (marked,) = await house.audits("catalog.mode_added")
    assert marked.payload["mode"] == "dine_in"


async def test_a_place_added_to_the_vote_can_be_unmarked_too(house: House) -> None:
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    await close_answers(house, event_id)
    added = await act(house, calls.add_proposal, house["Kim"], event_id, Mode.DINE_IN, free_text="taqueria")
    assert added.item_id == house.items["Taqueria"].id
    with pytest.raises(EventRuleViolation, match=r"^Taco Place is already a proposal\. Vote for it instead\.$"):
        await act(house, calls.add_proposal, house["Kim"], event_id, Mode.DINE_IN, item_id=house.items["Taco Place"].id)
    with pytest.raises(EventRuleViolation) as cooked:
        await act(
            house, calls.add_proposal, house["Kim"], event_id, Mode.DINE_IN, item_id=house.items["Sam's Tacos"].id
        )
    assert cooked.value.code == "not_a_restaurant"


@pytest.mark.parametrize(("source", "refused"), [(ProposalSource.SYSTEM, "unavailable"), (ProposalSource.MEMBER, None)])
async def test_only_a_place_someone_named_may_lack_dine_in(
    house: House, source: ProposalSource, refused: str | None
) -> None:
    """Dinnerbell's own draw needs **Go out**, such as when a place loses it during the vote."""
    event_id = await open_dinner(house)
    ctx = await house.context(event_id)
    garden = house.items["Siam Garden"]
    assert Mode.DINE_IN not in garden.modes
    pick = Proposal(1, event_id, Mode.DINE_IN, 1, source, item_id=garden.id)
    async with house.sessionmaker() as db:
        group = await group_preferences(db, house.household.id, ctx.veto_people)
    problem = misfit(ctx, pick, group, settled=True)
    assert (problem.code if problem is not None else None) == refused
    if problem is not None:
        assert str(problem) == "Siam Garden isn't marked Go out in the catalog."


async def test_a_place_is_nominated_once(house: House) -> None:
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    with pytest.raises(EventRuleViolation) as again:
        await nominate(house, "Kim", event_id, free_text="noodle bar")  # the catalog's dine-in place by name
    assert again.value.code == "already_nominated"
    await nominate(house, "Kim", event_id, dinnerbell_picks=True)
    with pytest.raises(EventRuleViolation) as picks_again:
        await nominate(house, "Alex", event_id, dinnerbell_picks=True)
    assert picks_again.value.code == "already_nominated"


async def test_withdraw_only_your_own_and_a_nominator_who_leaves_takes_theirs(house: House) -> None:
    event_id = await open_dinner(house)
    mine = await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    with pytest.raises(EventRuleViolation) as theirs:
        await act(house, going_out.withdraw, house["Kim"], event_id, mine.id)
    assert theirs.value.code == "not_yours"
    with pytest.raises(NotFound):
        await act(house, going_out.withdraw, house["Kim"], event_id, mine.id + 100)
    await act(house, calls.respond, house["Sam"], event_id, Status.OUT)
    assert (await house.context(event_id)).live_nominations == []
    await act(house, calls.respond, house["Sam"], event_id, Status.IN)
    assert [n.id for n in (await house.context(event_id)).live_nominations] == [mine.id]
    await act(house, going_out.withdraw, house["Sam"], event_id, mine.id)
    assert (await house.context(event_id)).nominations == []


async def test_a_deactivated_nominator_takes_theirs_too(house: House) -> None:
    """Sam nominated the only place and Kim would go; an admin deactivates Sam (#515). It works as
    when Sam answers Out: Kim is in at home and hears it, and another place later doesn't count
    Kim as going out."""
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    await act(house, members.set_member_active, house["Alex"], house["Sam"].id, False)
    told = [e.payload["member"]["id"] for e in await house.outbox() if e.kind == "going_out_at_home"]
    assert told == [house["Kim"].id]
    await nominate(house, "Alex", event_id, item_id=house.items["Taco Place"].id)
    kims = (await house.context(event_id)).response_of(house["Kim"].id)
    assert kims is not None and kims.is_in and not kims.going_out


async def test_deactivating_one_of_two_nominators_leaves_the_other_place(house: House) -> None:
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await nominate(house, "Kim", event_id, item_id=house.items["Taco Place"].id)
    await act(house, members.set_member_active, house["Alex"], house["Sam"].id, False)
    assert "going_out_at_home" not in await house.kinds()
    kims = (await house.context(event_id)).response_of(house["Kim"].id)
    assert kims is not None and kims.going_out


# The count when answers close -------------------------------------------------------------------


async def test_more_going_out_with_one_place_decides_at_once(house: House) -> None:
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    await close_answers(house, event_id)
    event = await house.event(event_id)
    assert event.state is EventState.DECIDED
    assert (event.going_out, event.decided_mode) == (GoingOut.OUT, Mode.DINE_IN)
    assert event.decided_item_id == house.items["Taco Place"].id
    assert event.coordinator_id is not None
    ctx = await house.context(event_id)
    assert [a for a in ctx.assignments if a.role in WORK_ROLES] == []
    assert "proposals_ready" not in await house.kinds()
    counted = [a.payload for a in await house.audits("event.going_out_counted")]
    assert counted == [{"home": 1, "out": 2, "outcome": "out", "places": 1}]
    assert [a.payload["how"] for a in await house.audits("event.decided")] == ["only_place"]
    # Going out has no roles to assign, and keeps its place.
    coordinating = house.people[next(n for n, m in house.people.items() if m.id == event.coordinator_id)]
    with pytest.raises(EventRuleViolation) as no_roles:
        await act(house, coordinator.choose_roles, coordinating, event_id)
    assert no_roles.value.code == "going_out"
    with pytest.raises(EventRuleViolation, match=r"^Nobody cooks when the household goes out\.$"):
        await act(house, calls.change_assignment, coordinating, event_id, AssignmentRole.COOK, house["Sam"].id)
    # Mark done logs it as eaten out.
    await act(house, calls.mark_done, house["Alex"], event_id)
    assert [m.item_id for m in await house.meals()] == [house.items["Taco Place"].id]


async def test_more_at_home_goes_on_as_usual(house: House) -> None:
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    await close_answers(house, event_id)
    event = await house.event(event_id)
    assert (event.state, event.going_out) == (EventState.VOTING, GoingOut.HOME)
    ctx = await house.context(event_id)
    assert ctx.proposals and all(p.mode.home for p in ctx.proposals)
    assert "proposals_ready" in await house.kinds()


async def test_let_dinnerbell_pick_draws_only_dine_in_places(house: House) -> None:
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, dinnerbell_picks=True)
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    await close_answers(house, event_id)
    event = await house.event(event_id)
    assert (event.state, event.going_out) == (EventState.VOTING, GoingOut.OUT)
    ctx = await house.context(event_id)
    assert {p.mode for p in ctx.proposals} == {Mode.DINE_IN}
    assert {ctx.items[p.item_id].name for p in ctx.proposals if p.item_id} == {"Taco Place", "Noodle Bar"}
    # Adding a place while going out is dine-in only; the household never shuffles to home picks.
    with pytest.raises(EventRuleViolation) as home_pick:
        await act(house, calls.add_proposal, house["Kim"], event_id, Mode.PICKUP, item_id=house.items["Taqueria"].id)
    assert home_pick.value.code == "going_out"
    with pytest.raises(EventRuleViolation) as shuffled:
        await act(house, coordinator.shuffle, house["Alex"], event_id, run=event.run, shuffles=0)
    assert shuffled.value.code == "going_out"


async def test_a_place_by_name_joins_the_catalog_as_dine_in_when_decided(house: House) -> None:
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, free_text="Pho Corner", cuisine_id=house.tags["Thai"].id)
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    await close_answers(house, event_id)
    event = await house.event(event_id)
    assert event.state is EventState.DECIDED
    item = (await house.context(event_id)).items[event.decided_item_id]  # type: ignore[index]
    assert (item.name, item.kind, item.modes) == ("Pho Corner", ItemKind.RESTAURANT, frozenset({Mode.DINE_IN}))


async def test_an_offer_pick_drops_when_the_household_goes_out(house: House) -> None:
    event_id = await open_dinner(house, home=("Alex", "Sam"))
    await act(house, offers.post_offer, house["Kim"], _offer(house, Mode.PICKUP, "Taqueria"))
    offered = (await house.context(event_id)).proposals
    assert [p.proposed_by for p in offered] == [house["Kim"].id]  # the offer joined the call as a pick
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await act(house, calls.offer_going_out, house["Alex"], event_id, True)
    await close_answers(house, event_id)
    event = await house.event(event_id)
    assert (event.state, event.decided_item_id) == (EventState.DECIDED, house.items["Noodle Bar"].id)
    dropped = [a.payload for a in await house.audits("event.pick_dropped")]
    assert dropped == [{"proposal_id": offered[0].id, "item_id": house.items["Taqueria"].id, "mode": "pickup"}]


def _offer(house: House, mode: Mode, name: str) -> OfferInput:
    return OfferInput(
        slot=Slot.DINNER, day=OPENS.date(), at=time(18, 30), capacity=2, mode=mode, item_id=house.items[name].id
    )


# A tie ------------------------------------------------------------------------------------------


async def tied(house: House) -> int:
    """Alex and Kim at home, Sam and Lee going out to the Noodle Bar or the Taco Place."""
    event_id = await open_dinner(house, home=("Alex", "Kim", "Sam", "Lee"))
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await nominate(house, "Lee", event_id, item_id=house.items["Taco Place"].id)
    await close_answers(house, event_id)
    event = await house.event(event_id)
    assert (event.state, event.going_out, event.going_out_tied) == (EventState.VOTING, GoingOut.TIED, True)
    assert event.going_out_due_at is not None and event.going_out_due_at <= VOTE_BY
    return event_id


async def test_a_tie_waits_for_a_choice_and_refuses_votes(house: House) -> None:
    event_id = await tied(house)
    event = await house.event(event_id)
    told = [e for e in await house.outbox() if e.kind == "going_out_to_choose"]
    assert [recipient(e) for e in told] == [event.coordinator_id]
    assert "proposals_ready" not in await house.kinds()
    pick = (await house.context(event_id)).proposals[0]
    with pytest.raises(EventRuleViolation) as voting:
        await act(house, calls.vote, house["Kim"], event_id, pick.id)
    assert str(voting.value) == CHOOSING_GOING_OUT
    not_coordinating = next(n for n in ("Kim", "Sam", "Lee") if house[n].id != event.coordinator_id)
    with pytest.raises(EventRuleViolation) as member:
        await act(house, going_out.choose, house[not_coordinating], event_id, out=True)
    assert member.value.code == "not_coordinator"


async def test_a_new_coordinator_hears_the_tie_is_theirs_to_choose(house: House) -> None:
    """An admin gives the call to someone who's in while the tie waits (#515): they're asked to
    choose, by the same time, and the message still waiting for the old coordinator never goes.
    Kim, deactivated since, doesn't change what the tie was."""
    event_id = await tied(house)
    await act(house, call_admin.assign_coordinator, house["Alex"], event_id, house["Kim"].id)
    await act(house, members.set_member_active, house["Alex"], house["Kim"].id, False)
    await act(house, call_admin.assign_coordinator, house["Alex"], event_id, house["Lee"].id)
    event = await house.event(event_id)
    asked = [from_payload(e.kind, e.payload) for e in await house.outbox() if e.kind == "going_out_to_choose"]
    lees = next(m for m in asked if m.recipient_id == house["Lee"].id)
    assert isinstance(lees, GoingOutToChoose)
    assert (lees.due_at, lees.each_way) == (event.going_out_settles_at, 2)
    channel = RecordingChannel()
    await house.drain(channel)
    assert [s.recipient for s in channel.sent if s.kind == "going_out_to_choose"] == [house["Lee"].id]


async def test_a_new_coordinator_who_wasnt_in_hears_the_tie_is_theirs_too(house: House) -> None:
    """Pat never answered, so being given the call joins them late: they hear that, without a word
    about a vote nobody can cast yet, and that the choice is theirs (#515)."""
    async with house.sessionmaker() as db:
        house.people["Pat"] = await MemberRepository(db).add(
            household_id=house.household.id,
            email="pat@example.com",
            display_name="Pat",
            role=Role.MEMBER,
            capabilities=Capabilities(),
            now=OPENS,
        )
        await db.commit()
    event_id = await tied(house)
    await act(house, call_admin.assign_coordinator, house["Alex"], event_id, house["Pat"].id)
    pats = [
        found
        for e in await house.outbox()
        if (found := from_payload(e.kind, e.payload)).recipient_id == house["Pat"].id
    ]
    given, ask = pats
    assert isinstance(given, CoordinatingGiven) and isinstance(ask, GoingOutToChoose)
    assert ask.each_way == 2
    text = json.dumps(render(given, RenderContext("https://dinnerbell.example.com", Directory())).payload())
    assert "Answers have closed, so you joined late." in text and "vote" not in text


async def test_the_tie_question_never_arrives_once_its_settled(house: House) -> None:
    event_id = await tied(house)
    await act(house, going_out.choose, house["Alex"], event_id, out=False)
    assert (await house.event(event_id)).state is EventState.VOTING
    channel = RecordingChannel()
    await house.drain(channel)
    assert "going_out_to_choose" not in channel.kinds


async def test_choosing_stay_in_drops_the_places(house: House) -> None:
    event_id = await tied(house)
    event = await house.event(event_id)
    chooser = next(m for m in house.people.values() if m.id == event.coordinator_id)
    await act(house, going_out.choose, chooser, event_id, out=False, run=event.run)
    event = await house.event(event_id)
    assert (event.going_out, event.going_out_by, event.going_out_due_at) == (GoingOut.HOME, chooser.id, None)
    ctx = await house.context(event_id)
    assert ctx.proposals and all(p.mode.home for p in ctx.proposals)
    chosen = [a.payload for a in await house.audits("event.going_out_chosen")]
    assert chosen == [{"out": False, "outcome": "home", "by": chooser.id, "as": "coordinator", "dropped": 2}]
    dropped = [a.payload["mode"] for a in await house.audits("event.pick_dropped")]
    assert dropped == ["dine_in", "dine_in"]  # each place audited as it goes
    assert "proposals_ready" in await house.kinds()
    with pytest.raises(EventRuleViolation) as again:
        await act(house, going_out.choose, house["Alex"], event_id, out=True)
    assert (str(again.value), again.value.code) == (ALREADY_CHOSEN, "already_chosen")


async def test_an_admin_chooses_go_out_and_the_vote_is_among_places(house: House) -> None:
    event_id = await tied(house)
    await act(house, going_out.choose, house["Alex"], event_id, out=True)
    ctx = await house.context(event_id)
    assert {p.mode for p in ctx.proposals} == {Mode.DINE_IN}
    assert [p.rank for p in ctx.proposals] == [1, 2]
    assert (await house.audits("event.going_out_chosen"))[-1].payload["by"] == house["Alex"].id
    await act(house, calls.vote, house["Kim"], event_id, ctx.proposals[0].id)


async def test_nobody_choosing_after_a_tie_goes_out(house: House) -> None:
    event_id = await tied(house)
    event = await house.event(event_id)
    house.clock.now = event.going_out_due_at  # type: ignore[assignment]
    assert await house.tick() == [Step.SETTLE_GOING_OUT]
    event = await house.event(event_id)
    assert (event.going_out, event.going_out_by) == (GoingOut.OUT, None)
    assert event.state is EventState.VOTING  # two places: the vote is among them
    chosen = (await house.audits("event.going_out_chosen"))[-1]
    assert (chosen.actor_member_id, chosen.payload["out"]) == (None, True)
    with pytest.raises(EventRuleViolation) as late:
        await act(house, going_out.choose, house["Alex"], event_id, out=False)
    assert (str(late.value), late.value.code) == (WAIT_RAN_OUT, "already_chosen")


async def tied_on_one_place(house: House) -> int:
    """Alex and Kim at home; Sam and Lee going out to the Noodle Bar, the only place."""
    event_id = await open_dinner(house, home=("Alex", "Kim", "Sam", "Lee"))
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await act(house, calls.offer_going_out, house["Lee"], event_id, True)
    await close_answers(house, event_id)
    assert (await house.event(event_id)).going_out is GoingOut.TIED
    return event_id


async def test_a_veto_during_the_tie_keeps_the_household_in_and_says_why(house: House) -> None:
    """The only place stops fitting while the coordinator could choose: Go out is refused with a
    reason, and the wait running out keeps the household in, once, without an error."""
    event_id = await tied_on_one_place(house)
    thai = house.tags["Thai"].id
    await act(house, set_my_preference, house["Kim"], TargetType.TAG, thai, Stance(veto=True))
    with pytest.raises(EventRuleViolation) as refused:
        await act(house, going_out.choose, house["Alex"], event_id, out=True)
    assert (str(refused.value), refused.value.code) == (NO_PLACE_FITS, "no_place_fits")
    event = await house.event(event_id)
    house.clock.now = event.going_out_due_at  # type: ignore[assignment]
    assert await house.tick() == [Step.SETTLE_GOING_OUT]
    assert await house.tick() == []  # settled once: the scheduler doesn't try again
    event = await house.event(event_id)
    assert (event.state, event.going_out) == (EventState.VOTING, GoingOut.NO_PLACE)
    ctx = await house.context(event_id)
    assert ctx.proposals and all(p.mode.home for p in ctx.proposals)
    told = sorted(recipient(e) for e in await house.outbox() if e.kind == "going_out_no_place")
    assert told == sorted([house["Sam"].id, house["Lee"].id])
    view = await act(house, event_views.event_view, house["Lee"], event_id)
    assert view.info.going_out_note == STAYING_IN_NOTE


async def test_going_out_with_no_place_that_fits_stays_in_and_says_why(house: House) -> None:
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    mexican = house.tags["Mexican"].id
    await act(house, set_my_preference, house["Alex"], TargetType.TAG, mexican, Stance(veto=True))
    await close_answers(house, event_id)
    event = await house.event(event_id)
    assert (event.state, event.going_out) == (EventState.VOTING, GoingOut.NO_PLACE)
    told = sorted(recipient(e) for e in await house.outbox() if e.kind == "going_out_no_place")
    assert told == sorted([house["Sam"].id, house["Kim"].id])
    assert (await house.audits("event.going_out_counted"))[-1].payload["outcome"] == "no_place"
    page = await act(house, event_views.event_view, house["Kim"], event_id)
    assert page.info.going_out_note == STAYING_IN_NOTE


async def test_a_tie_that_settles_late_still_leaves_time_to_vote_at_breakfast(house: House) -> None:
    """Breakfast votes for 15 minutes, and the wait to choose takes them all. Settling going out
    with two places gives the vote 15 minutes more, never past the meal time, and says so."""
    breakfast_day = OPENS.date()
    house.clock.now = datetime(2026, 10, 22, 11, 30, tzinfo=UTC)  # 6:30 AM in Chicago
    async with house.sessionmaker() as db:
        started = await calls.start_call(db, house["Kim"], Slot.BREAKFAST, breakfast_day, now=house.clock())
    event_id = started.id
    for name in ("Alex", "Kim", "Sam", "Lee"):
        await act(house, calls.respond, house[name], event_id, Status.IN)
    await act(house, calls.offer_role, house["Alex"], event_id, RoleOffer.PICKUP, True)
    for name, place in (("Sam", "Noodle Bar"), ("Lee", "Taco Place")):
        await nominate(house, name, event_id, item_id=house.items[place].id)
    event = await house.event(event_id)
    house.clock.now = event.respond_deadline
    assert await house.tick() == [Step.CLOSE_RESPONSES]
    event = await house.event(event_id)
    assert event.going_out is GoingOut.TIED and event.going_out_due_at == event.vote_deadline  # no vote left
    house.clock.now = event.going_out_due_at  # type: ignore[assignment]
    assert await house.tick() == [Step.SETTLE_GOING_OUT]
    settled = await house.event(event_id)
    assert settled.state is EventState.VOTING and settled.going_out is GoingOut.OUT
    assert settled.vote_deadline == house.clock() + timedelta(minutes=15)
    moved = (await house.audits("event.deadline_moved"))[-1].payload
    assert (moved["why"], moved["to"]) == ("going_out", settled.vote_deadline.isoformat())


# Answers ----------------------------------------------------------------------------------------


async def going(house: House, event_id: int, name: str) -> bool:
    mine = (await house.context(event_id)).response_of(house[name].id)
    return mine is not None and mine.going_out


async def test_in_and_maybe_keep_ill_go_out_and_out_drops_it(house: House) -> None:
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    for status, kept in ((Status.IN, True), (Status.MAYBE, True), (Status.IN, True), (Status.OUT, False)):
        await act(house, calls.respond, house["Kim"], event_id, status)
        assert await going(house, event_id, "Kim") is kept
    await act(house, calls.respond, house["Kim"], event_id, Status.IN)
    assert not await going(house, event_id, "Kim")


async def test_ill_go_out_turns_on_and_off_beside_the_other_offers(house: House) -> None:
    """It counts someone in who hadn't answered, with their usual offers, and holds beside an
    offer to cook: either way the household goes, the other offer stands."""
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await act(house, calls.offer_going_out, house["Lee"], event_id, True)
    lee = (await house.context(event_id)).response_of(house["Lee"].id)
    assert lee is not None and (lee.status, lee.going_out, lee.offers) == (Status.IN, True, {RoleOffer.ORDER})
    await act(house, calls.offer_role, house["Sam"], event_id, RoleOffer.COOK, True)
    sam = (await house.context(event_id)).response_of(house["Sam"].id)
    assert sam is not None and sam.going_out and sam.offers == {RoleOffer.COOK}
    await act(house, calls.offer_going_out, house["Lee"], event_id, False)
    lee = (await house.context(event_id)).response_of(house["Lee"].id)
    assert lee is not None and (lee.status, lee.going_out, lee.offers) == (Status.IN, False, {RoleOffer.ORDER})
    view = await act(house, event_views.event_view, house["Kim"], event_id)
    assert {e.member.name for e in view.roster if e.going_out} == {"Sam"}


async def test_cook_and_go_out_counts_for_out_and_the_cook_holds_if_home_wins(house: House) -> None:
    event_id = await open_dinner(house)
    await act(house, calls.offer_role, house["Sam"], event_id, RoleOffer.COOK, True)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await close_answers(house, event_id)  # Alex and Kim at home, Sam out
    counted = (await house.audits("event.going_out_counted"))[-1].payload
    assert (counted["home"], counted["out"], counted["outcome"]) == (2, 1, "home")
    ctx = await house.context(event_id)
    assert house["Sam"].id in ctx.coverage.cooks
    tacos = house.items["Sam's Tacos"].id
    added = await act(house, calls.add_proposal, house["Sam"], event_id, Mode.COOK, item_id=tacos)
    assert (added.item_id, added.mode) == (tacos, Mode.COOK)


async def test_an_invited_guest_never_gets_ill_go_out(house: House) -> None:
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    async with house.sessionmaker() as db:
        pat = await MemberRepository(db).add_guest(
            household_id=house.household.id,
            display_name="Pat",
            dietary_needs=frozenset(),
            slack_user_id="U07PAT",
            now=house.clock(),
        )
        await db.commit()
    await act(house, guests.invite, house["Kim"], event_id, guest_id=pat.id)
    await act(house, calls.respond, pat, event_id, Status.IN)
    assert not (await act(house, event_views.event_view, pat, event_id)).can.go_out
    with pytest.raises(EventRuleViolation):
        await act(house, calls.offer_going_out, pat, event_id, True)


async def test_an_old_slack_button_still_answers_both_ways(house: House) -> None:
    """Messages drawn when In was two buttons send ``going_out`` with the In."""
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    for wanted in (True, False):
        await act(house, calls.respond, house["Kim"], event_id, Status.IN, going_out=wanted)
        assert await going(house, event_id, "Kim") is wanted


async def test_the_only_nominator_back_from_maybe_is_in_at_home_until_they_say(house: House) -> None:
    """A maybe's nomination doesn't count, so with no other the call has nowhere to go, and
    everyone's I'll go out turns off. Their In brings the nomination back, and the toggle."""
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await act(house, calls.respond, house["Sam"], event_id, Status.MAYBE)
    assert not await going(house, event_id, "Sam")
    for name in ("Sam", "Kim"):
        assert not (await act(house, event_views.event_view, house[name], event_id)).can.go_out
    await act(house, calls.respond, house["Sam"], event_id, Status.IN)
    assert not await going(house, event_id, "Sam")
    assert (await act(house, event_views.event_view, house["Kim"], event_id)).can.go_out
    await act(house, calls.offer_going_out, house["Sam"], event_id, True)
    assert await going(house, event_id, "Sam")


def at_home_to(entries: list[Any]) -> list[int]:
    """Who got ``going_out_at_home``, whose key ends with the member and a time stamp."""
    keys = [e.idempotency_key for e in entries if e.kind == "going_out_at_home"]
    return sorted(int(k.rsplit(":member", 1)[1].split(":")[0]) for k in keys)


async def test_taking_back_the_last_nomination_turns_go_out_back_to_at_home(house: House) -> None:
    event_id = await open_dinner(house)
    first = await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    answered = (await house.context(event_id)).response_of(house["Kim"].id)
    house.clock.advance(timedelta(minutes=3))
    await act(house, going_out.withdraw, house["Sam"], event_id, first.id)
    ctx = await house.context(event_id)
    assert not any(r.going_out for r in ctx.responses)
    assert ctx.response_of(house["Kim"].id).updated_at == answered.updated_at  # type: ignore[union-attr]
    assert at_home_to(await house.outbox()) == [house["Kim"].id]  # Sam took it back, so he knows
    reset_members = (await house.audits("event.going_out_reset"))[-1].payload["members"]
    assert sorted(reset_members) == sorted([house["Sam"].id, house["Kim"].id])  # both are at home now
    reset = (await house.audits("event.going_out_reset"))[-1]
    assert (reset.actor_member_id, reset.payload["why"]) == (house["Sam"].id, "withdrawn")
    second = await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    told = nominated_to(await house.outbox())
    assert (house["Kim"].id, str(second.id)) in told  # Kim hears about the new one


async def test_a_maybe_gets_no_message_when_the_last_nomination_goes(house: House) -> None:
    """Kim turned on I'll go out, then said maybe, which counts neither way: hers turns off too,
    but only Alex, who's in, hears."""
    event_id = await open_dinner(house)
    first = await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    for name in ("Alex", "Kim"):
        await act(house, calls.offer_going_out, house[name], event_id, True)
    await act(house, calls.respond, house["Kim"], event_id, Status.MAYBE)
    assert await going(house, event_id, "Kim")
    await act(house, going_out.withdraw, house["Sam"], event_id, first.id)
    assert not await going(house, event_id, "Kim")
    assert at_home_to(await house.outbox()) == [house["Alex"].id]


async def test_undo_never_puts_ill_go_out_back_with_nothing_nominated(house: House) -> None:
    """Kim's I'll go out was on when the assistant answered her Out. Sam takes back the only place,
    then she taps Undo: she's in again, at home."""
    event_id = await open_dinner(house)
    first = await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    earlier = (await house.context(event_id)).response_of(house["Kim"].id)
    assert earlier is not None and earlier.going_out
    await act(house, calls.respond, house["Kim"], event_id, Status.OUT)
    await act(house, going_out.withdraw, house["Sam"], event_id, first.id)
    await act(house, calls.restore_answer, house["Kim"], event_id, earlier, expect=lambda _: None)
    kim = (await house.context(event_id)).response_of(house["Kim"].id)
    assert kim is not None and kim.is_in and not kim.going_out
    assert at_home_to(await house.outbox()) == []  # her own tap


async def test_a_nominator_answering_out_leaves_nothing_to_go_to(house: House) -> None:
    """Lee nominates, Kim and Sam answer Go out, then Lee answers Out: nothing is live, so Kim
    and Sam are in at home again, told so, and audited, and the call doesn't close early, since
    nobody in can cook, pick up, or order. Their answers keep their times."""
    house.clock.now = OPENS
    await house.tick()
    event_id = await dinner_id(house)
    await act(house, calls.respond, house["Lee"], event_id, Status.IN)
    await act(house, calls.respond, house["Alex"], event_id, Status.OUT)
    await nominate(house, "Lee", event_id, item_id=house.items["Noodle Bar"].id)
    for name in ("Kim", "Sam"):
        await act(house, calls.offer_going_out, house[name], event_id, True)
    before = {r.member_id: r.updated_at for r in (await house.context(event_id)).responses}
    house.clock.advance(timedelta(minutes=5))
    await act(house, calls.respond, house["Lee"], event_id, Status.OUT)
    ctx = await house.context(event_id)
    assert not ctx.live_nominations and not any(r.going_out for r in ctx.responses)
    for name in ("Kim", "Sam"):
        assert ctx.response_of(house[name].id).updated_at == before[house[name].id]  # type: ignore[union-attr]
    going = sorted([house["Kim"].id, house["Sam"].id])
    assert at_home_to(await house.outbox()) == going
    reset = (await house.audits("event.going_out_reset"))[-1]
    assert (reset.actor_member_id, sorted(reset.payload["members"]), reset.payload["why"]) == (
        house["Lee"].id,
        going,
        "answer",
    )
    house.clock.advance(timedelta(minutes=30))
    assert await house.tick() == []  # no early close: going out covered it, and nothing's live
    assert (await house.event(event_id)).state is EventState.COLLECTING


async def test_a_go_out_left_at_the_close_with_nothing_live_hears_it(house: House) -> None:
    """However a Go out outlived every nomination, the close counts it at home, and tells them,
    without asking them to nominate, since answers are closed."""
    event_id = await open_dinner(house)
    async with house.sessionmaker() as db:  # as a nomination an earlier release took away would
        kim = (await house.context(event_id)).response_of(house["Kim"].id)
        await ResponseRepository(db).save(house.household.id, event_id, replace(kim, going_out=True), house.clock())  # type: ignore[arg-type]
        await db.commit()
    await close_answers(house, event_id)
    event = await house.event(event_id)
    assert (event.state, event.going_out) == (EventState.VOTING, None)
    entries = [e for e in await house.outbox() if e.kind == "going_out_at_home"]
    assert at_home_to(entries) == [house["Kim"].id]
    assert entries[0].payload["open"] is False
    assert (await house.audits("event.going_out_reset"))[-1].payload["why"] == "closed"
    assert not (await house.context(event_id)).response_of(house["Kim"].id).going_out  # type: ignore[union-attr]


# Re-run and call off ----------------------------------------------------------------------------


async def test_rerun_clears_the_count_and_keeps_the_nominations(house: House) -> None:
    event_id = await tied(house)
    await act(house, call_admin.rerun, house["Alex"], event_id)
    event = await house.event(event_id)
    assert event.state is EventState.COLLECTING
    assert (event.going_out, event.going_out_due_at, event.going_out_tied) == (None, None, False)
    assert len((await house.context(event_id)).nominations) == 2


async def test_call_off_keeps_the_nominations_for_a_restart(house: House) -> None:
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await act(house, calls.cancel_call, house["Alex"], event_id)
    assert (await house.event(event_id)).state is EventState.CANCELLED
    async with house.sessionmaker() as db:
        kept = list(await db.scalars(select(NominationRow.event_id)))
    assert kept == [event_id]


async def suggesters(house: House, event_id: int) -> tuple[set[int], set[int]]:
    """Who has credit for suggesting the call's place, and for its being new."""
    async with house.sessionmaker() as db:
        counts, home = ContributionRepository(db), house.household.id
        return (
            await counts.credited(home, event_id, Kind.SUGGESTED),
            await counts.credited(home, event_id, Kind.EXPLORED),
        )


async def ate_at_taco_place(house: House, **kims: Any) -> int:
    """A done call that went out to Taco Place, Sam's nomination, over Kim's, if there is one."""
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    if kims:
        await nominate(house, "Kim", event_id, **kims)
    else:
        await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    await close_answers(house, event_id)
    if kims:
        (taco,) = [p.id for p in (await house.context(event_id)).proposals if p.proposed_by == house["Sam"].id]
        await act(house, calls.vote, house["Sam"], event_id, taco)
    house.clock.now = VOTE_BY
    await house.tick()
    await act(house, calls.mark_done, house["Alex"], event_id)
    event, sam = await house.event(event_id), {house["Sam"].id}
    assert (event.decided_item_id, event.decided_mode) == (house.items["Taco Place"].id, Mode.DINE_IN)
    assert await suggesters(house, event_id) == (sam, sam)
    return event_id


async def correct(house: House, event_id: int, **kwargs: Any) -> None:
    shown = (await house.event(event_id)).decided_item_id
    await act(house, coordinator.correct_place, house["Alex"], event_id, opened_item_id=shown, **kwargs)


async def test_correcting_a_meal_out_to_takeout_from_the_same_place_keeps_the_nominators_credit(house: House) -> None:
    event_id = await ate_at_taco_place(house)
    winner, credit = (await house.context(event_id)).winner, await suggesters(house, event_id)
    await correct(house, event_id, mode=Mode.PICKUP, opened_mode=Mode.DINE_IN)
    ctx = await house.context(event_id)
    assert (ctx.event.decided_item_id, ctx.event.decided_mode) == (house.items["Taco Place"].id, Mode.PICKUP)
    assert winner is not None and ctx.winner is not None and ctx.winner.id == winner.id
    assert await suggesters(house, event_id) == credit


async def test_correcting_a_meal_out_by_way_of_another_place_gives_the_nominators_credit_back(house: House) -> None:
    event_id = await ate_at_taco_place(house)
    rows, credit = len((await house.context(event_id)).proposals), await suggesters(house, event_id)
    await correct(house, event_id, item_id=house.items["Siam Garden"].id, mode=Mode.PICKUP)
    assert await suggesters(house, event_id) == (set(), set())
    await correct(house, event_id, item_id=house.items["Taco Place"].id, mode=Mode.PICKUP)
    ctx = await house.context(event_id)
    assert ctx.winner is not None and ctx.winner.proposed_by == house["Sam"].id and len(ctx.proposals) == rows
    assert await suggesters(house, event_id) == credit


@pytest.mark.parametrize("typed", [False, True], ids=["catalog", "typed"])
async def test_correcting_a_meal_out_to_another_nominated_place_credits_its_nominator(
    house: House, typed: bool
) -> None:
    if typed:
        kims: dict[str, Any] = {"free_text": "Pho Corner", "cuisine_id": house.tags["Thai"].id}
        asked: dict[str, Any] = {"name": "pho corner"}
    else:
        await house.add_item("Pho Corner", Mode.DELIVERY, Mode.DINE_IN, cuisine="Thai")
        kims = asked = {"item_id": house.items["Pho Corner"].id}
    event_id = await ate_at_taco_place(house, **kims)
    rows = len((await house.context(event_id)).proposals)
    await correct(house, event_id, mode=Mode.DELIVERY, **asked)
    ctx, kim = await house.context(event_id), {house["Kim"].id}
    assert ctx.winner is not None and ctx.winner.proposed_by == house["Kim"].id and len(ctx.proposals) == rows
    assert ctx.event.decided_item_id is not None and ctx.items[ctx.event.decided_item_id].name == "Pho Corner"
    assert await suggesters(house, event_id) == (kim, kim)
