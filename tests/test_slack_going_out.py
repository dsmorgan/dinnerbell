# SPDX-License-Identifier: AGPL-3.0-or-later
"""Going out to eat (#57) in Slack: **I'll go out** beside the role offers once a place is
nominated, **Nominate a place** and **Take back** on the card and Home, **I'll go out** on the
message about a nomination, the buttons from when In was two, **Go out** and **Stay in** after a
tie, the picks while going out, Adjust on a decision to go out, offers to go out, and the short
lines going-out refusals show."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from dinnerbell.channels.slack import ids, preview
from dinnerbell.channels.slack.blocks import local_clock
from dinnerbell.channels.slack.interactions import (
    CHOSEN,
    GOING_OUT_SAID,
    NOMINATED,
    SWITCHED_OUT,
    TAKEN_BACK,
    WOULD_GO_OUT,
)
from dinnerbell.channels.slack.messages import (
    GOING_OUT_REFUSALS,
    MAX_OWN_NOMINATIONS,
    SHARED_CODES,
    GoingOutCard,
    RenderContext,
    going_out_refusal,
    render,
)
from dinnerbell.channels.slack.views import NO_PLACE, PICKS_AND_PLACE, PICKS_FOR_YOU, nominate_modal, parse_nomination
from dinnerbell.domain import going_out as going_out_rules
from dinnerbell.domain import labels
from dinnerbell.domain import notifications as note
from dinnerbell.domain.catalog import Mode
from dinnerbell.domain.events import (
    NO_OFFERS_OUT,
    NO_ROLES_OUT,
    STALE_CALL,
    EventRuleViolation,
    EventState,
    GoingOut,
    Response,
    RoleOffer,
    Status,
    check_can_offer_role,
)
from dinnerbell.domain.preferences import Stance, TargetType
from dinnerbell.services import call_admin, calls, coordinator, event_views, going_out
from dinnerbell.services.preferences import set_my_preference
from tests.support.calls import OPENS, House
from tests.support.fake_slack import CHANNEL, state
from tests.support.slack import SLACK_IDS, Slack, wire
from tests.test_going_out import act, close_answers, nominate, open_dinner, tied
from tests.test_going_out import database as database  # the fixtures, re-exported for pytest
from tests.test_going_out import house as house
from tests.test_slack_offers import submit_form

pytestmark = pytest.mark.anyio


@pytest.fixture
async def slack(house: House) -> AsyncIterator[Slack]:
    wired = await wire(house)
    yield wired
    await wired.conn.stop()


def action_ids(blocks: list[dict[str, Any]]) -> list[str]:
    return [e["action_id"] for b in blocks if b["type"] == "actions" for e in b.get("elements", ())]


def selected(card: dict[str, Any]) -> list[str]:
    return [
        e["text"]["text"] for b in card["blocks"] if b["type"] == "actions" for e in b["elements"] if e.get("style")
    ]


def text_of(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False)


async def going_out_of(house: House, event_id: int, name: str) -> tuple[Status, bool] | None:
    mine = (await house.context(event_id)).response_of(house[name].id)
    return None if mine is None else (mine.status, mine.going_out)


def listed(view: dict[str, Any]) -> dict[str, list[str]]:
    """The modal's catalog menu after its way to take a pick back: each group's label and places."""
    menu = next(b["element"] for b in view["blocks"] if b.get("block_id") == "item")
    return {
        g["label"]["text"]: [o["text"]["text"].split(" (")[0] for o in g["options"]] for g in menu["option_groups"][1:]
    }


PLACES = {labels.DINE_IN_PLACES: ["Noodle Bar", "Taco Place"], labels.OTHER_PLACES: ["Siam Garden", "Taqueria"]}
CARD_IN = "card_in"
TAKE_BACK = ids.withdraw_nomination_action(1)


def dm(name: str) -> str:
    """The bot's direct message with ``name``, as the fake Slack opens it."""
    return "D" + SLACK_IDS[name][1:]


async def card_for(slack: Slack, who: str, event_id: int) -> dict[str, Any]:
    await slack.click(who, ids.ANSWER, ids.card_value(event_id, 1))
    return slack.cards(who)[-1]


# Values and refusals ----------------------------------------------------------------------------


def test_nomination_values_round_trip_and_refuse_anything_else() -> None:
    assert ids.parse_nomination(ids.nomination_value(7, 2, 61)) == (7, 2, 61)
    for bad in ("7:2", "7:2:0", "x:2:61", 61, None, "7:2:61:1"):
        with pytest.raises(ids.BadValue):
            ids.parse_nomination(bad)


def test_go_out_and_stay_in_are_menu_choices_and_separate_buttons() -> None:
    assert ids.parse_menu(ids.menu_value(ids.MenuChoice.GO_OUT, 7, 1)) == (ids.MenuChoice.GO_OUT, 7, 1)
    assert ids.parse_menu("home:7:1") == (ids.MenuChoice.STAY_IN, 7, 1)
    assert ids.CHOOSE_GOING_OUT == {ids.CHOOSE_GO_OUT: True, ids.CHOOSE_STAY_IN: False}
    assert ids.CARD_GOING_OUT == {ids.CARD_IN_HOME: False, ids.CARD_GO_OUT: True}
    assert ids.CARD_TOGGLE_GO_OUT == {ids.CARD_OFFER_GO_OUT: True, ids.CARD_WITHDRAW_GO_OUT: False}
    assert {*ids.CARD_GOING_OUT, *ids.CARD_TOGGLE_GO_OUT} <= ids.CARD_ACTIONS


GOING_OUT_CODES = {
    "no_nomination",
    "already_nominated",
    "not_a_restaurant",
    "not_in",
    "no_cuisine",
    "doesnt_fit",
    "not_yours",
    "not_tied",
    "not_coordinator",
    "choosing_going_out",
    "going_out",
    "not_going_out",
    "already_chosen",
    "nominated_enough",
    "too_many_nominations",
    "no_place_fits",
}


@pytest.mark.parametrize("code", sorted(GOING_OUT_CODES))
def test_every_going_out_refusal_has_a_short_line_or_keeps_the_services(code: str) -> None:
    exc = EventRuleViolation("The service's own words.", code=code)
    line = GOING_OUT_REFUSALS.get(code)  # "going_out" has none: its own words say to re-run
    shown = going_out_refusal(exc, going_out_action=True)
    assert shown == (line or str(exc)) and shown.endswith(".")
    # Codes other rules share map only on a going-out tap; elsewhere they keep the service's words.
    elsewhere = going_out_refusal(exc)
    assert elsewhere == (str(exc) if code in SHARED_CODES or line is None else line)


async def test_a_shared_code_from_another_action_keeps_the_services_words(slack: Slack, house: House) -> None:
    """Assign roles on a decision to go out is refused with ``going_out``, as adding a home pick
    while going out is; its own words, which say to re-run the call, reach the person."""
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    await close_answers(house, event_id)
    await slack.click("Alex", ids.ASSIGN_ROLES, ids.card_value(event_id, 1))  # Alex is an admin
    assert not slack.fake.of("views.open")
    assert slack.ephemerals("Alex")[-1] == NO_ROLES_OUT


def test_a_refusal_without_a_going_out_code_keeps_its_words() -> None:
    assert going_out_refusal(EventRuleViolation("Something else.", code="stale_run")) == "Something else."
    assert going_out_refusal(ValueError("No code.")) == "No code."
    assert MAX_OWN_NOMINATIONS == going_out_rules.MAX_NOMINATIONS_PER_MEMBER


PICKED = {"selected_options": [{"value": PICKS_FOR_YOU}]}


def test_the_nominate_form_takes_exactly_one_way() -> None:
    picks = PICKED
    assert parse_nomination(state(dinnerbell_picks=picks)).dinnerbell_picks
    named = parse_nomination(state(free_text={"value": " Taco Place "}, cuisine={"selected_option": {"value": "4"}}))
    assert (named.free_text, named.cuisine_id, named.item_id) == ("Taco Place", 4, None)
    assert parse_nomination(state(item={"selected_option": {"value": "3"}})).item_id == 3
    with pytest.raises(Exception, match=NO_PLACE):
        parse_nomination(state())
    with pytest.raises(Exception, match=PICKS_AND_PLACE):
        parse_nomination(state(dinnerbell_picks=picks, free_text={"value": "Taco Place"}))
    with pytest.raises(ids.BadValue):
        parse_nomination(state(dinnerbell_picks={"selected_options": [{"value": "other"}]}))


def test_an_empty_going_out_card_adds_nothing() -> None:
    assert GoingOutCard().lines() == [] and GoingOutCard().buttons(preview.event()) == []


# The card -----------------------------------------------------------------------------------------


async def test_ill_go_out_joins_the_role_offers_once_a_place_is_nominated(slack: Slack, house: House) -> None:
    event_id = await open_dinner(house)
    before = await card_for(slack, "Kim", event_id)
    assert CARD_IN in action_ids(before["blocks"]) and ids.CARD_OFFER_GO_OUT not in action_ids(before["blocks"])
    assert ids.NOMINATE in action_ids(before["blocks"])
    assert "Rather go out?" in text_of(before)

    await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    card = await card_for(slack, "Kim", event_id)
    offers = next(b for b in card["blocks"] if ids.CARD_OFFER_GO_OUT in action_ids([b]))
    assert [e["text"]["text"] for e in offers["elements"]][:4] == [
        "I can cook",
        "I can pick up",
        "I'll order",
        "I'll go out",
    ]
    assert selected(card) == ["✓ In"]  # one In, and the toggle is off
    assert "Nominated: Taco Place (Sam)" in text_of(card) and "So far: 2 in at home, 1 going out" in text_of(card)

    await slack.tap_card("Kim", ids.CARD_OFFER_GO_OUT, card)
    assert await going_out_of(house, event_id, "Kim") == (Status.IN, True)
    out = slack.cards("Kim")[-1]
    assert selected(out) == ["✓ In", "✓ I'll go out"]
    await slack.tap_card("Kim", "card_offer_cook", out)
    both = slack.cards("Kim")[-1]
    assert selected(both) == ["✓ In", "✓ I can cook", "✓ I'll go out"]
    await slack.tap_card("Kim", ids.CARD_WITHDRAW_GO_OUT, both)
    assert await going_out_of(house, event_id, "Kim") == (Status.IN, False)
    assert selected(slack.cards("Kim")[-1]) == ["✓ In", "✓ I can cook"]


async def test_ill_go_out_on_home(slack: Slack, house: House) -> None:
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    value = ids.card_value(event_id, 1)
    for action, on in ids.CARD_TOGGLE_GO_OUT.items():
        await slack.click("Lee", action, value, home=True, channel=None)  # Lee hadn't answered
        assert await going_out_of(house, event_id, "Lee") == (Status.IN, on)
        home = slack.last_home("Lee")
        assert WOULD_GO_OUT[on] in text_of(home) and ("You'd go out." in text_of(home)) is on


async def test_the_buttons_from_when_in_was_two_still_answer(slack: Slack, house: House) -> None:
    """A message drawn then can still hold them: each is an In, with I'll go out on or off, and
    the card is drawn again as it is now."""
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    value = ids.card_value(event_id, 1)
    for action, out, shown in (
        (ids.CARD_GO_OUT, True, ["✓ In", "✓ I'll go out"]),
        (CARD_IN, True, ["✓ In", "✓ I'll go out"]),  # a plain In keeps it
        (ids.CARD_IN_HOME, False, ["✓ In"]),
        (CARD_IN, False, ["✓ In"]),
    ):
        await slack.click("Kim", action, value, ephemeral=True)
        assert await going_out_of(house, event_id, "Kim") == (Status.IN, out)
        card = slack.cards("Kim")[-1]
        assert selected(card) == shown and not set(ids.CARD_GOING_OUT) & set(action_ids(card["blocks"]))
        assert GOING_OUT_SAID[out] not in text_of(card)  # Home's line; the card's buttons show it
    await slack.click("Kim", ids.CARD_GO_OUT, value, home=True, channel=None)
    assert GOING_OUT_SAID[True] in text_of(slack.last_home("Kim"))


async def test_go_out_without_a_nomination_says_so_briefly(slack: Slack, house: House) -> None:
    event_id = await open_dinner(house)
    await card_for(slack, "Kim", event_id)
    for action in (ids.CARD_OFFER_GO_OUT, ids.CARD_GO_OUT):  # the toggle, and the button it replaced
        await slack.click("Kim", action, ids.card_value(event_id, 1), ephemeral=True)
        assert await going_out_of(house, event_id, "Kim") == (Status.IN, False)
        assert GOING_OUT_REFUSALS["no_nomination"] in text_of(slack.cards("Kim")[-1])


async def test_nominate_opens_the_modal_and_saves_a_place(slack: Slack, house: House) -> None:
    event_id = await open_dinner(house)
    card = await card_for(slack, "Kim", event_id)
    await slack.tap_card("Kim", ids.NOMINATE, card)
    (opened,) = slack.fake.of("views.open")
    view = opened.args["view"]
    assert view["callback_id"] == ids.NOMINATE_VIEW and ids.ViewOrigin.decode(view["private_metadata"]).run == 1
    assert listed(view) == PLACES

    origin = ids.ViewOrigin(event_id, CHANNEL, run=1)
    values = state(item={"selected_option": {"value": str(house.items["Noodle Bar"].id)}})
    response = await slack.submit("Kim", ids.NOMINATE_VIEW, values, event_id, origin=origin)
    assert not response.body
    fresh = slack.cards("Kim")[-1]  # a new card, as after a tap on the call message
    assert NOMINATED in text_of(fresh) and selected(fresh) == ["✓ In", "✓ I'll go out"]
    assert "Take back Noodle Bar" in text_of(fresh)
    home_origin = ids.ViewOrigin(event_id, None, home=True, run=1)
    await slack.submit("Kim", ids.NOMINATE_VIEW, state(dinnerbell_picks=PICKED), event_id, origin=home_origin)
    assert NOMINATED in text_of(slack.last_home("Kim"))  # from Home, Home says it
    places = [n.place for n in (await act(house, event_views.event_view, house["Kim"], event_id)).nominations]
    assert places == ["Noodle Bar", labels.DINNERBELL_PICKS]
    assert await going_out_of(house, event_id, "Kim") == (Status.IN, True)

    # The same place again: the service's own words, which name it.
    await slack.submit("Sam", ids.NOMINATE_VIEW, values, event_id, origin=origin)
    assert "Noodle Bar" in slack.ephemerals("Sam")[-1]
    # A name with no cuisine: refused under Cuisine, and the modal stays open.
    told = len(slack.ephemerals("Sam"))
    no_cuisine = state(free_text={"value": "Pho Corner"}, cuisine={"selected_option": None})
    refused = await slack.submit("Sam", ids.NOMINATE_VIEW, no_cuisine, event_id, origin=origin)
    assert json.loads(refused.body) == {
        "response_action": "errors",
        "errors": {"cuisine": GOING_OUT_REFUSALS["no_cuisine"]},
    }
    assert len(slack.ephemerals("Sam")) == told
    # A restaurant the catalog has needs none, marked Go out or not: it's that place.
    for typed in ("taco  place", "SIAM garden"):
        by_name = state(free_text={"value": typed}, cuisine={"selected_option": None})
        assert not (await slack.submit("Sam", ids.NOMINATE_VIEW, by_name, event_id, origin=origin)).body
    view = await act(house, event_views.event_view, house["Sam"], event_id)
    assert {"Taco Place", "Siam Garden"} <= {n.place for n in view.nominations}
    # Opened again, the modal marks the places nominated already.
    marked = text_of(nominate_modal(view, origin))
    assert "Taco Place (already nominated)" in marked and "Noodle Bar (already nominated)" in marked
    # Someone who isn't in: the going-out line for a shared code.
    await slack.submit("Lee", ids.NOMINATE_VIEW, values, event_id, origin=origin)
    assert slack.ephemerals("Lee")[-1] == GOING_OUT_REFUSALS["not_in"]


async def test_nominate_refuses_to_open_for_someone_who_isnt_in(slack: Slack, house: House) -> None:
    event_id = await open_dinner(house)
    await slack.click("Lee", ids.NOMINATE, ids.card_value(event_id, 1), home=True, channel=None)
    assert not slack.fake.of("views.open")
    assert GOING_OUT_REFUSALS["not_in"] in text_of(slack.last_home("Lee"))


async def test_a_fourth_nomination_is_refused_before_the_modal_opens(slack: Slack, house: House) -> None:
    event_id = await open_dinner(house)
    await nominate(house, "Kim", event_id, item_id=house.items["Noodle Bar"].id)
    await nominate(house, "Kim", event_id, item_id=house.items["Taco Place"].id)
    await nominate(house, "Kim", event_id, dinnerbell_picks=True)
    await slack.click("Kim", ids.NOMINATE, ids.card_value(event_id, 1), home=True, channel=None)
    assert not slack.fake.of("views.open")
    assert GOING_OUT_REFUSALS["nominated_enough"] in text_of(slack.last_home("Kim"))


async def test_take_back_on_the_card_and_on_home(slack: Slack, house: House) -> None:
    event_id = await open_dinner(house)
    first = await nominate(house, "Kim", event_id, item_id=house.items["Noodle Bar"].id)
    await nominate(house, "Kim", event_id, dinnerbell_picks=True)
    card = await card_for(slack, "Kim", event_id)
    take_back = [
        e
        for b in card["blocks"]
        if b["type"] == "actions"
        for e in b["elements"]
        if e["action_id"] in ids.WITHDRAW_NOMINATIONS
    ]
    assert [e["text"]["text"] for e in take_back] == ["Take back Noodle Bar", "Take back Let Dinnerbell pick"]
    assert [e["action_id"] for e in take_back] == ["withdraw_nomination_1", "withdraw_nomination_2"]  # unique
    await slack.click("Kim", take_back[0]["action_id"], take_back[0]["value"], ephemeral=True)
    assert TAKEN_BACK in text_of(slack.cards("Kim")[-1])
    assert [n.id for n in (await house.context(event_id)).nominations if n.id == first.id] == []

    # Someone else's: refused, in a short line, and nothing changes.
    second = (await house.context(event_id)).nominations[0]
    await slack.click("Sam", TAKE_BACK, ids.nomination_value(event_id, 1, second.id), home=True)
    assert GOING_OUT_REFUSALS["not_yours"] in text_of(slack.last_home("Sam"))
    # On Home, Kim's own: Home is drawn again, with the notice.
    await slack.click("Kim", TAKE_BACK, ids.nomination_value(event_id, 1, second.id), home=True)
    assert TAKEN_BACK in text_of(slack.last_home("Kim"))
    assert (await house.context(event_id)).nominations == []


async def test_take_back_only_on_cards_and_home(slack: Slack, house: House) -> None:
    event_id = await open_dinner(house)
    mine = await nominate(house, "Kim", event_id, item_id=house.items["Noodle Bar"].id)
    await slack.click("Kim", TAKE_BACK, ids.nomination_value(event_id, 1, mine.id))  # not ephemeral
    assert len((await house.context(event_id)).nominations) == 1


# The message about a nomination ------------------------------------------------------------------


async def test_ill_go_out_on_the_nomination_message_turns_it_on(slack: Slack, house: House) -> None:
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    await slack.drain()
    told = [
        c
        for c in slack.fake.of("chat.postMessage")
        if c.args["channel"] == "U03KIM" and ids.SWITCH_GO_OUT in text_of(c.args)
    ]
    assert told
    await slack.click("Kim", ids.SWITCH_GO_OUT, ids.card_value(event_id, 1), channel=dm("Kim"))
    assert await going_out_of(house, event_id, "Kim") == (Status.IN, True)
    await slack.click("Kim", ids.SWITCH_GO_OUT, ids.card_value(event_id, 2), channel=dm("Kim"))
    assert slack.ephemerals("Kim") == [SWITCHED_OUT, STALE_CALL]  # a later run's changes nothing


async def test_a_maybe_who_taps_ill_go_out_hears_it_counts_once_theyre_in(slack: Slack, house: House) -> None:
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    await act(house, calls.respond, house["Kim"], event_id, Status.MAYBE)
    value = ids.card_value(event_id, 1)
    await slack.click("Kim", ids.SWITCH_GO_OUT, value, channel=dm("Kim"))
    assert slack.ephemerals("Kim") == [labels.MAYBE_GO_OUT]
    assert await going_out_of(house, event_id, "Kim") == (Status.MAYBE, True)
    await slack.click("Kim", ids.CARD_WITHDRAW_GO_OUT, value, home=True, channel=None)
    assert WOULD_GO_OUT[False] in text_of(slack.last_home("Kim"))
    await slack.click("Kim", ids.CARD_OFFER_GO_OUT, value, home=True, channel=None)
    home = text_of(slack.last_home("Kim"))
    assert labels.MAYBE_GO_OUT in home and WOULD_GO_OUT[True] not in home


async def test_the_card_and_the_reminder_tell_a_maybe_too(slack: Slack, house: House) -> None:
    """The card has the line, as it has why a tap changed nothing; the reminder's goes beside it."""
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    await act(house, calls.respond, house["Kim"], event_id, Status.MAYBE)
    await slack.tap_card("Kim", ids.CARD_OFFER_GO_OUT, await card_for(slack, "Kim", event_id))
    card = slack.cards("Kim")[-1]
    assert selected(card) == ["✓ Maybe", "✓ I'll go out"] and labels.MAYBE_GO_OUT in text_of(card)
    await slack.tap_card("Kim", ids.CARD_WITHDRAW_GO_OUT, card)
    card = slack.cards("Kim")[-1]
    assert selected(card) == ["✓ Maybe"] and labels.MAYBE_GO_OUT not in text_of(card)
    slack.fake.clear()
    value = ids.card_value(event_id, 1)
    await slack.click("Kim", ids.CARD_OFFER_GO_OUT, value, channel=dm("Kim"), message_ts="1.000100")
    (update,) = slack.fake.of("chat.update")
    assert "✓ I'll go out" in selected(update.args) and slack.ephemerals("Kim") == [labels.MAYBE_GO_OUT]


# A tie ------------------------------------------------------------------------------------------


async def coordinator_name(house: House, event_id: int) -> str:
    coordinator_id = (await house.event(event_id)).coordinator_id
    return next(n for n, m in house.people.items() if m.id == coordinator_id)


async def test_the_coordinator_chooses_from_the_message(slack: Slack, house: House) -> None:
    event_id = await tied(house)
    chooser = await coordinator_name(house, event_id)
    await slack.drain()
    asked = [c for c in slack.fake.of("chat.postMessage") if ids.CHOOSE_GO_OUT in text_of(c.args)]
    assert asked
    other = next(n for n in ("Kim", "Sam", "Lee") if n != chooser)
    await slack.click(other, ids.CHOOSE_GO_OUT, ids.card_value(event_id, 1), channel=dm(other))
    assert (await house.event(event_id)).going_out is GoingOut.TIED
    await slack.click(chooser, ids.CHOOSE_STAY_IN, ids.card_value(event_id, 1), channel=dm(chooser))
    event = await house.event(event_id)
    assert event.going_out is GoingOut.HOME
    await slack.click(chooser, ids.CHOOSE_GO_OUT, ids.card_value(event_id, 1), channel=dm(chooser))
    assert (await house.event(event_id)).going_out is GoingOut.HOME  # not tied any more
    assert slack.ephemerals(chooser)[-1] == GOING_OUT_REFUSALS["already_chosen"]


async def test_an_admin_chooses_on_home(slack: Slack, house: House) -> None:
    event_id = await tied(house)
    await slack.open_home("Alex")
    home = slack.last_home("Alex")
    assert {ids.CHOOSE_GO_OUT, ids.CHOOSE_STAY_IN} <= set(action_ids(home["blocks"]))
    assert "It's a tie between eating at home and going out" in text_of(home)
    await slack.click("Alex", ids.CHOOSE_GO_OUT, ids.card_value(event_id, 1), home=True, channel=None)
    assert (await house.event(event_id)).going_out is GoingOut.OUT
    assert CHOSEN[True] in text_of(slack.last_home("Alex"))


async def test_a_decision_time_moved_before_the_wait_ends_is_when_the_choice_is_due(slack: Slack, house: House) -> None:
    """The call message and Home say when the tie really settles, as the call's page does."""
    event_id = await tied(house)
    event = await house.event(event_id)
    assert event.going_out_due_at is not None and event.vote_deadline is not None
    earlier = event.going_out_due_at - timedelta(minutes=5)
    minutes = int((earlier - event.vote_deadline).total_seconds() // 60)
    await slack.drain()
    await act(house, coordinator.move_decision_time, house["Alex"], event_id, minutes)
    assert (await house.event(event_id)).going_out_settles_at == earlier
    await slack.drain()
    by = local_clock(earlier, "America/Chicago")
    updates = [t for c in slack.fake.of("chat.update") if "It's a tie" in (t := text_of(c.args))]
    assert f"chooses by *{by}*" in updates[-1]
    await slack.open_home("Alex")
    assert f"chooses by {by}." in text_of(slack.last_home("Alex"))


async def move_time(slack: Slack, event_id: int, shift: str) -> str:
    """Alex, an admin, submits **Move the decision time**; the private reply."""
    values = state(shift={"type": "radio_buttons", "selected_option": {"value": shift}})
    origin = ids.ViewOrigin(event_id, CHANNEL, run=1)
    await slack.submit("Alex", ids.DECISION_TIME_VIEW, values, event_id, origin=origin)
    return slack.ephemerals("Alex")[-1]


async def modal_text(slack: Slack, event_id: int) -> str:
    slack.fake.clear()
    await slack.choose("Alex", ids.menu_value(ids.MenuChoice.MOVE, event_id, 1))
    (opened,) = slack.fake.of("views.open")
    return text_of(opened.args["view"])


async def test_moving_the_decision_time_says_what_it_does_in_a_tie_and_after(slack: Slack, house: House) -> None:
    event_id = await tied(house)
    shown = await modal_text(slack, event_id)
    assert "The decision time is *5:15 PM*." in shown and labels.EARLIER_SETTLES in shown
    assert "Voting closes" not in shown and labels.EARLIER_CLOSES not in shown
    assert await move_time(slack, event_id, "plus15") == "The decision time is now 5:30 PM."
    assert await move_time(slack, event_id, "minus15") == "The decision time is now 5:15 PM."
    # Alex chooses with the modal still open: it moves a vote now, and the reply says so.
    await act(house, going_out.choose, house["Alex"], event_id, out=True)
    assert await move_time(slack, event_id, "plus15") == "Voting now closes at 5:30 PM."
    shown = await modal_text(slack, event_id)
    assert "Voting closes at *5:30 PM*." in shown and labels.EARLIER_CLOSES in shown
    assert labels.EARLIER_SETTLES not in shown


@pytest.mark.parametrize("out", [True, False])
async def test_a_modal_left_open_across_the_choice_warned_that_it_closes_the_vote(
    slack: Slack, house: House, out: bool
) -> None:
    event_id = await tied(house)
    shown = await modal_text(slack, event_id)
    assert "If voting has started by then, voting closes instead, and the votes so far decide the plan." in shown
    await act(house, going_out.choose, house["Alex"], event_id, out=out)
    vote_by = (await house.event(event_id)).vote_deadline
    assert vote_by is not None
    house.clock.now = vote_by - timedelta(minutes=10)
    assert await move_time(slack, event_id, "minus15") == "Voting is closed for dinner."
    assert (await house.event(event_id)).state is EventState.DECIDED


@pytest.mark.parametrize("fits", [True, False])
async def test_a_decision_time_moved_into_the_past_in_a_tie_says_where_the_household_eats(
    slack: Slack, house: House, fits: bool
) -> None:
    """Going out, or at home when no place fits any more. The modal reads the same either way (FR-29)."""
    event_id = await tied(house)
    before = await modal_text(slack, event_id)
    if not fits:
        for place in ("Noodle Bar", "Taco Place"):
            veto = Stance(veto=True)
            await act(house, set_my_preference, house["Kim"], TargetType.ITEM, house.items[place].id, veto)
    assert await modal_text(slack, event_id) == before
    event = await house.event(event_id)
    assert event.vote_deadline is not None and event.going_out_due_at is not None
    early = event.going_out_due_at - timedelta(minutes=5)
    minutes = int((early - event.vote_deadline).total_seconds() // 60)
    await act(house, coordinator.move_decision_time, house["Alex"], event_id, minutes)
    where = "going out" if fits else "eating at home"
    assert await move_time(slack, event_id, "minus15") == f"The time to choose is up, and the household is {where}."
    assert (await house.event(event_id)).going_out is (GoingOut.OUT if fits else GoingOut.NO_PLACE)


async def test_an_admin_chooses_from_the_call_menu_after_confirming(slack: Slack, house: House) -> None:
    event_id = await tied(house)
    await slack.drain()
    menu = text_of([c.args for c in slack.fake.of("chat.update", "chat.postMessage")])
    assert ids.menu_value(ids.MenuChoice.GO_OUT, event_id, 1) in menu
    await slack.choose("Alex", ids.menu_value(ids.MenuChoice.STAY_IN, event_id, 1))
    (opened,) = slack.fake.of("views.open")
    view = opened.args["view"]
    assert view["callback_id"] == ids.STAY_IN_VIEW and view["close"]["text"] == "Not yet"
    origin = ids.ViewOrigin.decode(view["private_metadata"])
    await slack.submit("Alex", ids.STAY_IN_VIEW, {}, event_id, origin=origin)
    assert (await house.event(event_id)).going_out is GoingOut.HOME
    assert slack.ephemerals("Alex")[-1] == CHOSEN[False]


async def test_the_call_menu_refuses_a_member_who_cant_choose(slack: Slack, house: House) -> None:
    event_id = await tied(house)
    chooser = await coordinator_name(house, event_id)
    other = next(n for n in ("Kim", "Sam", "Lee") if n != chooser)
    await slack.choose(other, ids.menu_value(ids.MenuChoice.GO_OUT, event_id, 1))
    assert not slack.fake.of("views.open")
    assert slack.ephemerals(other)[-1] == GOING_OUT_REFUSALS["not_coordinator"]


async def test_add_a_pick_is_refused_while_choosing(slack: Slack, house: House) -> None:
    event_id = await tied(house)
    await slack.click("Kim", ids.ADD_PROPOSAL, str(event_id))
    assert not slack.fake.of("views.open")
    assert slack.ephemerals("Kim")[-1] == GOING_OUT_REFUSALS["choosing_going_out"]


async def test_after_a_re_run_the_earlier_runs_going_out_buttons_change_nothing(slack: Slack, house: House) -> None:
    event_id = await tied(house)
    chooser = await coordinator_name(house, event_id)
    await act(house, call_admin.rerun, house["Alex"], event_id)
    event = await house.event(event_id)
    assert (event.state, event.run) == (EventState.COLLECTING, 2)
    before = [(n.id, n.member_id) for n in (await house.context(event_id)).nominations]
    sams = next(n for n, by in before if by == house["Sam"].id)
    old = ids.card_value(event_id, 1)

    origin = ids.ViewOrigin(event_id, CHANNEL, run=1)
    picks = state(dinnerbell_picks=PICKED)
    await slack.submit("Kim", ids.NOMINATE_VIEW, picks, event_id, origin=origin)
    assert slack.ephemerals("Kim")[-1] == STALE_CALL
    await slack.click("Sam", TAKE_BACK, ids.nomination_value(event_id, 1, sams), home=True, channel=None)
    assert STALE_CALL in text_of(slack.last_home("Sam"))
    await slack.click(chooser, ids.CHOOSE_GO_OUT, old, channel=dm(chooser))
    assert slack.ephemerals(chooser)[-1] == STALE_CALL
    await slack.click("Kim", ids.SWITCH_GO_OUT, old, channel=dm("Kim"))
    assert slack.ephemerals("Kim")[-1] == STALE_CALL

    assert [(n.id, n.member_id) for n in (await house.context(event_id)).nominations] == before
    event = await house.event(event_id)
    assert (event.state, event.run, event.going_out) == (EventState.COLLECTING, 2, None)
    kim = (await house.context(event_id)).response_of(house["Kim"].id)
    assert kim is None or not kim.going_out


# Going out: the picks and the decision ------------------------------------------------------------


async def test_while_going_out_the_picks_are_places_and_never_shuffle(slack: Slack, house: House) -> None:
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, dinnerbell_picks=True)
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    await close_answers(house, event_id)
    await slack.drain()
    picks = [c.args for c in slack.fake.of("chat.postMessage") if "Places to eat out" in c.args.get("text", "")]
    assert picks and ids.SHUFFLE not in text_of(picks[-1]) and "Add a place" in text_of(picks[-1])
    await slack.click("Kim", ids.ADD_PROPOSAL, str(event_id))
    (opened,) = slack.fake.of("views.open")
    view = opened.args["view"]
    blocks = {b.get("block_id") for b in view["blocks"]}
    assert "mode" not in blocks and view["title"]["text"] == "Add a place"
    assert listed(view) == PLACES
    origin = ids.ViewOrigin.decode(view["private_metadata"])
    new = state(free_text={"value": "Pho Corner"}, cuisine={"selected_option": None})
    refused = await slack.submit("Kim", ids.PROPOSAL_VIEW, new, event_id, origin=origin)
    assert "cuisine" in json.loads(refused.body)["errors"]
    known = state(free_text={"value": "siam garden"}, cuisine={"selected_option": None})
    assert not (await slack.submit("Kim", ids.PROPOSAL_VIEW, known, event_id, origin=origin)).body
    added = (await house.context(event_id)).proposals[-1]
    assert (added.item_id, added.mode) == (house.items["Siam Garden"].id, Mode.DINE_IN)


async def going_out_vote(house: House) -> int:
    """Kim and Sam go out, Alex stays in, and Dinnerbell picks places: a going-out vote. Lee
    missed the answers."""
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, dinnerbell_picks=True)
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    await close_answers(house, event_id)
    assert (await house.event(event_id)).going_out is GoingOut.OUT
    return event_id


async def test_a_late_joiner_offers_no_roles_while_the_household_goes_out(slack: Slack, house: House) -> None:
    event_id = await going_out_vote(house)
    assert await act(house, calls.join_late, house["Lee"], event_id)
    view = await act(house, event_views.event_view, house["Lee"], event_id)
    assert not view.can.late_roles
    with pytest.raises(EventRuleViolation) as refused:
        await act(house, calls.offer_role, house["Lee"], event_id, RoleOffer.PICKUP, True)
    assert (refused.value.code, str(refused.value)) == ("going_out", NO_OFFERS_OUT)
    with pytest.raises(EventRuleViolation):
        await act(house, calls.toggle_role, house["Lee"], event_id, RoleOffer.COOK)
    # Slack: Home has no role buttons for Lee, and a stale card's offer says why, in the rule's words.
    await slack.open_home("Lee")
    home = action_ids(slack.last_home("Lee")["blocks"])
    assert not {"card_offer_cook", "card_offer_pickup", "card_offer_order"} & set(home)
    await slack.click("Lee", "card_offer_pickup", ids.card_value(event_id, 1), home=True, channel=None)
    assert NO_OFFERS_OUT in text_of(slack.last_home("Lee"))
    lee = (await house.context(event_id)).response_of(house["Lee"].id)
    assert lee is not None and RoleOffer.PICKUP not in lee.offers


async def test_no_role_offers_while_tied(house: House) -> None:
    event_id = await tied(house)
    event = await house.event(event_id)
    late = Response(member_id=house["Kim"].id, status=Status.IN, late=True)
    with pytest.raises(EventRuleViolation) as refused:
        check_can_offer_role(event, house["Kim"], late)
    assert refused.value.code == "going_out"
    check_can_offer_role(replace(event, going_out=GoingOut.HOME), house["Kim"], late)  # eating at home: fine


def test_a_tie_keeps_the_offers_on_the_roster_and_going_out_leaves_them_off() -> None:
    """Whoever chooses between Go out and Stay in sees who can cook, pick up, or order."""
    ctx = RenderContext(preview.BASE_URL, preview.DIRECTORY)

    def roster(event: note.EventInfo) -> str:
        return text_of(render(note.CallUpdated(event, preview.ROSTER, (), head_count=3), ctx).payload())

    offers = ("can pick up", "can cook")
    assert all(offer in roster(preview.TIED) for offer in offers)
    assert all(offer in roster(preview.VOTING) for offer in offers)
    assert not any(offer in roster(preview.GOING_OUT) for offer in offers)


async def test_adjust_on_a_decision_to_go_out_changes_the_time_and_hands_off(slack: Slack, house: House) -> None:
    event_id = await open_dinner(house)
    await nominate(house, "Sam", event_id, item_id=house.items["Taco Place"].id)
    await act(house, calls.offer_going_out, house["Kim"], event_id, True)
    await close_answers(house, event_id)
    assert (await house.event(event_id)).state is EventState.DECIDED
    lead = await coordinator_name(house, event_id)
    await slack.drain()
    (decision,) = [c.args for c in slack.fake.of("chat.postMessage") if "going out to Taco Place" in c.args["text"]]
    assert "The household is going out for dinner" in text_of(decision) and ids.ASSIGN_ROLES not in text_of(decision)
    assert ids.ADJUST in action_ids(decision["blocks"])

    async def open_adjust() -> dict[str, Any]:
        slack.fake.clear()
        await slack.click(lead, ids.ADJUST, ids.card_value(event_id, 1))
        (opened,) = slack.fake.of("views.open")
        view: dict[str, Any] = opened.args["view"]
        assert view["callback_id"] == ids.ADJUST_VIEW
        return view

    view = await open_adjust()
    fields = {b["block_id"]: b for b in view["blocks"] if b["type"] == "input"}
    assert set(fields) == {"meal_time", "coordinator"}  # no roles, no way
    people = {o["text"]["text"] for o in fields["coordinator"]["element"]["options"]}
    assert people == {"Alex", "Sam", "Kim"}  # whoever is going
    lead_id = str(house[lead].id)
    values = state(meal_time={"selected_time": "19:15"}, coordinator={"selected_option": {"value": lead_id}})
    response = await slack.submit(
        lead, ids.ADJUST_VIEW, values, event_id, origin=ids.ViewOrigin.decode(view["private_metadata"])
    )
    assert not response.body
    assert slack.ephemerals(lead)[-1] == "Saved. The meal time is 7:15 PM."
    view_now = await act(house, event_views.event_view, house[lead], event_id)
    assert view_now.decision is not None
    assert view_now.decision.meal_time.astimezone(ZoneInfo(view_now.info.timezone)).time() == time(19, 15)

    # Handing off coordinating: the new coordinator owns the plan.
    other = next(n for n in ("Alex", "Sam", "Kim") if n != lead)
    view = await open_adjust()
    handed = state(
        meal_time={"selected_time": "19:15"}, coordinator={"selected_option": {"value": str(house[other].id)}}
    )
    await slack.submit(lead, ids.ADJUST_VIEW, handed, event_id, origin=ids.ViewOrigin.decode(view["private_metadata"]))
    assert slack.ephemerals(lead)[-1] == f"Saved. {other} is coordinating now, and is told."
    assert (await house.event(event_id)).coordinator_id == house[other].id


# Offers to go out ---------------------------------------------------------------------------------


def offer_out(**changes: dict[str, Any]) -> dict[str, Any]:
    return state(
        slot={"selected_option": {"value": "dinner"}},
        day={"selected_date": "2026-10-22"},
        mode={"selected_option": {"value": "dine_in"}},
        at={"selected_time": "18:30"},
        capacity={"value": "2"},
        **changes,
    )


async def test_an_offer_to_go_out_becomes_a_nomination_on_an_open_call(slack: Slack, house: House) -> None:
    event_id = await open_dinner(house)
    await slack.command("Kim", "offer")
    (opened,) = slack.fake.of("views.open")
    view = opened.args["view"]
    assert listed(view) == {"Home meals": ["Sam's Tacos"], **PLACES}
    ways = next(b["element"]["options"] for b in view["blocks"] if b.get("block_id") == "mode")
    assert [o["value"] for o in ways] == ["cook", "pickup", "delivery", "dine_in"]
    origin = ids.FormOrigin(CHANNEL)
    # A new place needs its cuisine, said under the field; a known name needs none.
    new = await submit_form(slack, "Kim", ids.OFFER_VIEW, offer_out(free_text={"value": "Pho Corner"}), origin)
    assert "cuisine" in json.loads(new.body)["errors"]
    known = await submit_form(slack, "Kim", ids.OFFER_VIEW, offer_out(free_text={"value": "siam garden"}), origin)
    assert not known.body
    assert "Siam Garden is nominated on it now" in slack.ephemerals("Kim")[-1]
    assert await going_out_of(house, event_id, "Kim") == (Status.IN, True)


async def test_a_standalone_offer_to_go_out_posts_seats(slack: Slack, house: House) -> None:
    house.clock.now = OPENS - timedelta(hours=5)
    noodles = {"selected_option": {"value": str(house.items["Noodle Bar"].id)}}
    await submit_form(slack, "Kim", ids.OFFER_VIEW, offer_out(item=noodles), ids.FormOrigin(CHANNEL))
    await slack.drain()
    (posted,) = [c.args for c in slack.fake.of("chat.postMessage") if "Noodle Bar" in c.args["text"]]
    assert "2 seats" in text_of(posted) and "serving" not in text_of(posted)
