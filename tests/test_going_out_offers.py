# SPDX-License-Identifier: AGPL-3.0-or-later
"""Offers to go out to eat (#57, ADR 0013, FR-5) through the services: one becomes a nomination
on a call taking answers, replaces a call that hasn't opened, becomes a place in a going-out vote,
is refused while the household decides on home, and otherwise stands on its own, with seats."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest

from dinnerbell.domain.catalog import CatalogItem, ItemKind, Mode
from dinnerbell.domain.events import AssignmentRole, EventRuleViolation, EventState, GoingOut, RoleOffer, Status
from dinnerbell.domain.meals import Slot
from dinnerbell.domain.offers import FULL, OfferPath
from dinnerbell.domain.preferences import Stance, TargetType
from dinnerbell.services import calls, event_views, offers
from dinnerbell.services.lifecycle import DOESNT_FIT, OfferedInstead
from dinnerbell.services.offers import OfferInput
from dinnerbell.services.preferences import set_my_preference
from tests.support.calls import DONE_AT, MEAL, OPENS, House, dinner_id
from tests.test_going_out import act, close_answers, database, house, nominate, open_dinner, tied

__all__ = ["database", "house"]
pytestmark = pytest.mark.anyio

MORNING = datetime(2026, 10, 22, 15, 0, tzinfo=UTC)
"""10:00 AM in Chicago, before the dinner call opens."""
DAY = date(2026, 10, 22)


def eat_out(house: House, name: str | None = "Noodle Bar", **changes: Any) -> OfferInput:
    values: dict[str, Any] = {
        "slot": Slot.DINNER,
        "day": DAY,
        "mode": Mode.DINE_IN,
        "at": time(18, 30),
        "capacity": 2,
        "item_id": house.items[name].id if name is not None else None,
    }
    return OfferInput(**(values | changes))


async def post(house: House, who: str, data: OfferInput) -> offers.Posted:
    posted: offers.Posted = await act(house, offers.post_offer, house[who], data)
    return posted


async def catalog(house: House, event_id: int, name: str) -> list[CatalogItem]:
    return [i for i in (await house.context(event_id)).items.values() if i.name == name]


# The call is taking answers ---------------------------------------------------------------------


async def test_while_answers_are_open_it_becomes_a_nomination(house: House) -> None:
    event_id = await open_dinner(house)
    posted = await post(house, "Lee", eat_out(house))
    assert (posted.path, posted.event_id, posted.mode) == (OfferPath.NOMINATE, event_id, Mode.DINE_IN)
    ctx = await house.context(event_id)
    (nomination,) = ctx.live_nominations
    assert (nomination.member_id, nomination.item_id) == (house["Lee"].id, house.items["Noodle Bar"].id)
    lee = ctx.response_of(house["Lee"].id)
    assert lee is not None and (lee.status, lee.going_out, lee.offers) == (Status.IN, True, {RoleOffer.ORDER})
    assert "offer_posted" not in await house.kinds()
    (row,) = await house.audits("event.offer_nominated")
    assert row.payload == {"nomination_id": nomination.id, "item_id": house.items["Noodle Bar"].id}


async def test_a_nominating_offer_is_refused_as_a_nomination_is_and_changes_nothing(house: House) -> None:
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    with pytest.raises(EventRuleViolation) as again:
        await post(house, "Lee", eat_out(house))
    assert again.value.code == "already_nominated"
    await act(house, set_my_preference, house["Kim"], TargetType.TAG, house.tags["Mexican"].id, Stance(veto=True))
    with pytest.raises(EventRuleViolation) as vetoed:
        await post(house, "Lee", eat_out(house, "Taco Place"))
    assert (str(vetoed.value), vetoed.value.code) == (DOESNT_FIT, "doesnt_fit")
    for data, code in (
        (eat_out(house, "Sam's Tacos"), "not_a_restaurant"),
        (eat_out(house, None, free_text="Pho Corner"), "no_cuisine"),
        (eat_out(house, None), "both_given"),
    ):
        with pytest.raises(EventRuleViolation) as refused:
            await post(house, "Lee", data)
        assert refused.value.code == code
    ctx = await house.context(event_id)
    assert ctx.response_of(house["Lee"].id) is None and len(ctx.nominations) == 1  # the In rolled back too


async def test_an_offer_replaces_your_own_nomination_your_out_took_off(house: House) -> None:
    """Sam's nomination of the same place stopped counting when he answered Out. His offer counts
    him in again, which would bring it back, so the offer takes its place rather than be refused."""
    event_id = await open_dinner(house)
    first = await nominate(house, "Sam", event_id, item_id=house.items["Noodle Bar"].id)
    await act(house, calls.respond, house["Sam"], event_id, Status.OUT)
    await post(house, "Sam", eat_out(house))
    ctx = await house.context(event_id)
    (only,) = ctx.nominations
    assert only.id != first.id and ctx.live_nominations == [only]


async def test_a_typed_name_is_the_restaurant_that_has_it(house: House) -> None:
    event_id = await open_dinner(house)
    await post(house, "Lee", eat_out(house, None, free_text="siam garden"))
    (nomination,) = (await house.context(event_id)).nominations
    assert (nomination.item_id, nomination.free_text) == (house.items["Siam Garden"].id, None)


# Before the call opens --------------------------------------------------------------------------


async def test_before_the_call_it_stands_in_for_it_and_calling_it_off_brings_the_call_back(house: House) -> None:
    house.clock.now = MORNING
    posted = await post(house, "Sam", eat_out(house))
    assert posted.path is OfferPath.NEW
    house.clock.now = OPENS
    await house.tick()
    assert "call_opened" not in await house.kinds()
    with pytest.raises(OfferedInstead, match="Sam is going out"):
        await act(house, calls.start_call, house["Kim"], Slot.DINNER, DAY)
    await act(house, calls.cancel_call, house["Sam"], posted.event_id)
    house.clock.now = OPENS + timedelta(minutes=1)
    await house.tick()
    assert (await house.event(await dinner_id(house))).state is EventState.COLLECTING


async def test_it_replaces_a_scheduled_call(house: House) -> None:
    house.clock.now = MORNING
    tomorrow = DAY + timedelta(days=1)
    call = await act(house, calls.start_call, house["Kim"], Slot.DINNER, tomorrow)
    posted = await post(house, "Sam", eat_out(house, day=tomorrow))
    assert posted.path is OfferPath.REPLACE
    replaced = await house.event(call.id)
    assert (replaced.state, replaced.end_note) == (EventState.CANCELLED, "Sam is going out to eat instead.")
    # Calling the offer off doesn't bring a scheduled call back, but a member can start it again.
    await act(house, calls.cancel_call, house["Sam"], posted.event_id)
    house.clock.now = OPENS + timedelta(days=1)
    await house.tick()
    assert (await house.event(call.id)).state is EventState.CANCELLED
    await act(house, calls.restart_call, house["Kim"], call.id)
    assert (await house.event(call.id)).state is EventState.COLLECTING


async def test_one_over_before_the_call_opens_leaves_it_alone(house: House) -> None:
    house.clock.now = MORNING
    assert (await post(house, "Sam", eat_out(house, at=time(13, 30)))).path is OfferPath.NEW
    house.clock.now = OPENS
    await house.tick()
    assert (await house.event(await dinner_id(house))).state is EventState.COLLECTING


# The household is deciding ----------------------------------------------------------------------


async def test_during_a_going_out_vote_it_joins_as_a_place(house: House) -> None:
    event_id = await open_dinner(house)
    for name in ("Noodle Bar", "Taco Place"):
        await nominate(house, "Sam", event_id, item_id=house.items[name].id)
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    await close_answers(house, event_id)
    assert (await house.event(event_id)).going_out is GoingOut.OUT
    posted = await post(house, "Kim", eat_out(house, "Siam Garden"))  # not marked Dine in
    assert (posted.path, posted.event_id) == (OfferPath.ATTACH, event_id)
    ctx = await house.context(event_id)
    pick = next(p for p in ctx.proposals if p.item_id == house.items["Siam Garden"].id)
    assert (pick.mode, pick.proposed_by, pick.reasons) == (Mode.DINE_IN, house["Kim"].id, ("Added by Kim.",))
    with pytest.raises(EventRuleViolation) as not_in:
        await post(house, "Lee", eat_out(house, "Taqueria"))
    assert not_in.value.code == "not_in"


async def test_during_a_tie_or_a_vote_on_home_its_refused(house: House) -> None:
    event_id = await tied(house)
    with pytest.raises(EventRuleViolation, match="choosing whether to go out") as tie:
        await post(house, "Kim", eat_out(house, None, free_text="Pho Corner", cuisine_id=house.tags["Thai"].id))
    assert tie.value.code == "household_deciding"
    house.clock.now += timedelta(minutes=1)
    from dinnerbell.services import going_out

    await act(house, going_out.choose, house["Alex"], event_id, out=False)
    with pytest.raises(EventRuleViolation, match="at home that day, together") as home:
        await post(house, "Kim", eat_out(house))
    assert home.value.code == "household_deciding"
    assert await catalog(house, event_id, "Pho Corner") == []  # nothing joins the catalog


# On its own -------------------------------------------------------------------------------------


async def test_on_its_own_people_take_seats_and_its_logged_as_eaten_out(house: House) -> None:
    house.clock.now = MORNING
    garden = house.items["Siam Garden"]
    offer_id = (await post(house, "Sam", eat_out(house, "Siam Garden", capacity=1))).event_id
    (posted,) = [e for e in await house.outbox() if e.kind == "offer_posted"]
    assert posted.payload["event"] is not None
    await act(house, offers.join, house["Kim"], offer_id)
    with pytest.raises(EventRuleViolation, match=FULL):
        await act(house, offers.join, house["Lee"], offer_id)
    view = await act(house, event_views.event_view, house["Kim"], offer_id)
    assert view.offer is not None and view.offer.full and view.offer.spare == "0 seats"
    ctx = await house.context(offer_id)
    assert [a for a in ctx.assignments if a.role is not AssignmentRole.COORDINATOR] == []  # nobody cooks or orders
    assert Mode.DINE_IN not in ctx.items[garden.id].modes
    house.clock.now = MEAL
    await house.tick()
    assert (await house.event(offer_id)).state is EventState.DECIDED
    assert Mode.DINE_IN in (await house.context(offer_id)).items[garden.id].modes  # it's on, so it's marked
    house.clock.now = DONE_AT
    await house.tick()
    (meal,) = await house.meals()
    assert (meal.item_id, meal.event_id, len(meal.participants)) == (garden.id, offer_id, 2)
    assert (await house.event(offer_id)).decided_mode is Mode.DINE_IN  # the log's event says how, as for a call


async def test_calling_it_off_leaves_the_restaurant_unmarked(house: House) -> None:
    house.clock.now = MORNING
    offer_id = (await post(house, "Sam", eat_out(house, "Siam Garden"))).event_id
    await act(house, calls.cancel_call, house["Sam"], offer_id)
    assert Mode.DINE_IN not in (await house.context(offer_id)).items[house.items["Siam Garden"].id].modes


async def test_a_new_place_joins_the_catalog_and_a_known_name_never_twice(house: House) -> None:
    house.clock.now = MORNING
    thai = house.tags["Thai"].id
    new = await post(house, "Sam", eat_out(house, None, free_text="Pho Corner", cuisine_id=thai, slot=Slot.LUNCH))
    (made,) = await catalog(house, new.event_id, "Pho Corner")
    assert (made.kind, made.modes) == (ItemKind.RESTAURANT, {Mode.DINE_IN})
    known = await post(house, "Kim", eat_out(house, None, free_text="taqueria", slot=Slot.LUNCH))
    assert known.item_name == "Taqueria"
    assert len(await catalog(house, known.event_id, "Taqueria")) == 1


async def test_the_form_lists_marked_places_then_the_rest(house: House) -> None:
    form = await act(house, offers.offer_form, house["Kim"])
    assert [i.name for i in form.places.dine_in] == ["Noodle Bar", "Taco Place"]
    assert [i.name for i in form.places.others] == ["Siam Garden", "Taqueria"]
    assert [i.name for i in form.home_meals] == ["Sam's Tacos"]
