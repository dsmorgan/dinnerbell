# SPDX-License-Identifier: AGPL-3.0-or-later
"""Going out to eat (#57): the pure rules. Who counts, the outcome, live nominations, who may
nominate or choose, the wait after a tie, and the dine-in way's place among the others."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

from dinnerbell.domain.catalog import CatalogItem, ItemKind, Meal, Mode
from dinnerbell.domain.events import (
    CHOOSING_GOING_OUT,
    EARLY_CLOSE_QUIET,
    GOING_OUT_PICKS,
    HOME_PICKS,
    NO_ROLES_OUT,
    Coverage,
    Event,
    EventKind,
    EventRuleViolation,
    EventState,
    GoingOut,
    InvalidResponse,
    Response,
    RoleOffer,
    Status,
    Step,
    check_can_shuffle,
    check_can_vote,
    check_has_roles,
    check_pick_mode,
    default_roles,
    due_step,
    early_close_at,
    lead_role,
    resolve_maybes,
    roles_unclear,
    with_going_out,
    with_status,
    with_usual_offers,
)
from dinnerbell.domain.going_out import (
    ALREADY_CHOSEN,
    MAX_NOMINATIONS_PER_MEMBER,
    WAIT_RAN_OUT,
    GoingOutCount,
    Nomination,
    check_can_choose,
    check_can_go_out,
    check_can_nominate,
    check_eat_out,
    check_nomination_room,
    choice_due,
    count,
    live,
    places_to_eat,
)
from dinnerbell.domain.labels import choosing_ended
from dinnerbell.domain.meals import Slot
from dinnerbell.domain.members import Capabilities, Member, Role
from dinnerbell.domain.offers import OfferPath, check_capacity, offer_path, replaces_call, spare_word
from dinnerbell.domain.ranking import GroupPreferences, RankingSnapshot, RankItem, rank
from dinnerbell.domain.schedule import Weights

NOW = datetime(2026, 10, 22, 21, 30, tzinfo=UTC)
FAR = NOW + timedelta(days=2)


def member(member_id: int, *, admin: bool = False, guest: bool = False) -> Member:
    role = Role.GUEST if guest else Role.ADMIN if admin else Role.MEMBER
    return Member(member_id, 1, f"M{member_id}", None, role=role, capabilities=Capabilities(), active=True)


def event(state: EventState = EventState.COLLECTING, **changes: object) -> Event:
    base = Event(
        id=1,
        household_id=1,
        kind=EventKind.CALL,
        slot=Slot.DINNER,
        day=date(2026, 10, 22),
        state=state,
        run=1,
        opens_at=NOW - timedelta(hours=1),
        respond_deadline=NOW,
        reminder_minutes=15,
        vote_minutes=45,
        vote_deadline=NOW + timedelta(minutes=45),
        coordinator_id=1,
    )
    return replace(base, **changes)  # type: ignore[arg-type]


def answer(member_id: int, status: Status = Status.IN, *, out: bool = False, late: bool = False) -> Response:
    return Response(member_id, status, going_out=out, late=late, responded_at=NOW)


def test_members_in_on_time_count_and_guests_and_late_joiners_dont() -> None:
    members = {1: member(1), 2: member(2), 3: member(3), 4: member(4, guest=True), 5: member(5)}
    answers = [
        answer(1),
        answer(2, out=True),
        answer(3, out=True),
        answer(4, out=True),  # a guest counts toward the head count only
        answer(5, out=True, late=True),  # so does a late joiner
        answer(6, out=True),  # nobody the call knows
    ]
    assert count(answers, members) == GoingOutCount(home=1, out=2)
    assert count([answer(1, Status.MAYBE), answer(2, Status.OUT)], members) == GoingOutCount()


@pytest.mark.parametrize(
    ("home", "out", "outcome"),
    [(1, 2, GoingOut.OUT), (2, 1, GoingOut.HOME), (2, 2, GoingOut.TIED), (0, 0, GoingOut.TIED)],
)
def test_the_majority_decides_and_a_tie_is_a_tie(home: int, out: int, outcome: GoingOut) -> None:
    assert GoingOutCount(home=home, out=out).outcome is outcome


def test_a_nomination_counts_while_its_nominator_is_in() -> None:
    ours = [Nomination(1, 1, member_id=1, item_id=5), Nomination(2, 1, member_id=2, dinnerbell_picks=True)]
    assert live(ours, [answer(1), answer(2, Status.OUT)]) == [ours[0]]
    assert live(ours, [answer(1, Status.MAYBE)]) == []


def test_who_may_nominate_and_go_out() -> None:
    check_can_nominate(event(), member(2), answer(2))
    for refused, args in {
        "not_in": (event(), member(2), None),
        "responses_closed": (event(EventState.VOTING), member(2), answer(2)),
        "guests_dont": (event(), member(4, guest=True), answer(4)),
    }.items():
        with pytest.raises(EventRuleViolation) as caught:
            check_can_nominate(*args)  # type: ignore[arg-type]
        assert caught.value.code == refused
    with pytest.raises(EventRuleViolation) as none_yet:
        check_can_go_out(member(2), [])
    assert none_yet.value.code == "no_nomination"
    nominated = [Nomination(1, 1, member_id=1, item_id=5)]
    check_can_go_out(member(2), nominated)
    with pytest.raises(EventRuleViolation):
        check_can_go_out(member(4, guest=True), nominated)


def test_room_for_nominations() -> None:
    mine = [Nomination(n, 1, member_id=2, item_id=n) for n in range(MAX_NOMINATIONS_PER_MEMBER)]
    with pytest.raises(EventRuleViolation) as enough:
        check_nomination_room(mine, member(2))
    assert enough.value.code == "nominated_enough"
    check_nomination_room(mine, member(3))
    full = [Nomination(n, 1, member_id=n, item_id=n) for n in range(10)]
    with pytest.raises(EventRuleViolation) as too_many:
        check_nomination_room(full, member(99))
    assert too_many.value.code == "too_many_nominations"


def item(item_id: int, name: str, *modes: Mode, kind: ItemKind = ItemKind.RESTAURANT) -> CatalogItem:
    return CatalogItem(item_id, 1, kind, name, frozenset(modes), frozenset(), frozenset())


def test_you_can_go_out_to_any_active_restaurant() -> None:
    check_eat_out(item(1, "Taco Place", Mode.PICKUP))
    check_eat_out(item(1, "Taco Place", Mode.DINE_IN))
    for place, code in (
        (item(2, "Tacos", Mode.COOK, kind=ItemKind.HOME), "not_a_restaurant"),
        (replace(item(1, "Taco Place", Mode.DINE_IN), active=False), "not_in_catalog"),
    ):
        with pytest.raises(EventRuleViolation) as refused:
            check_eat_out(place)
        assert refused.value.code == code


def test_places_marked_dine_in_come_first_and_a_typed_name_finds_either() -> None:
    marked, unmarked = item(1, "Noodle Bar", Mode.DINE_IN), item(2, "Taco Place", Mode.PICKUP)
    home, gone = item(3, "Tacos", Mode.COOK, kind=ItemKind.HOME), replace(item(4, "Old Place"), active=False)
    places = places_to_eat([unmarked, home, gone, marked])
    assert (places.dine_in, places.others, places.all) == ((marked,), (unmarked,), (marked, unmarked))
    assert places.named("  taco PLACE ") == unmarked
    assert places.named("noodle bar") == marked
    assert places.named("Tacos") is None and places.named("Old Place") is None and places.named("") is None


# I'll go out ------------------------------------------------------------------------------------


def test_ill_go_out_counts_you_in_and_keeps_your_other_offers() -> None:
    fresh = with_going_out(None, 2, True, NOW)
    assert fresh is not None and fresh.is_in and fresh.going_out
    cooking = replace(answer(2), offers=frozenset({RoleOffer.COOK}))
    both = with_going_out(cooking, 2, True, NOW)
    assert both is not None and both.going_out and both.offers == {RoleOffer.COOK}
    home = with_going_out(both, 2, False, NOW)
    assert home is not None and not home.going_out and home.offers == {RoleOffer.COOK}
    assert with_going_out(both, 2, True, NOW) is None  # nothing to change
    assert with_going_out(None, 2, False, NOW) is None and with_going_out(cooking, 2, False, NOW) is None


def test_a_maybe_keeps_ill_go_out_and_an_out_drops_it() -> None:
    maybe = with_going_out(answer(2, Status.MAYBE), 2, True, NOW)
    assert maybe is not None and (maybe.status, maybe.going_out) == (Status.MAYBE, True)
    assert with_status(maybe, 2, Status.IN, NOW).going_out
    assert not with_status(maybe, 2, Status.OUT, NOW).going_out
    back = with_going_out(answer(2, Status.OUT), 2, True, NOW)
    assert back is not None and back.is_in and back.going_out
    (resolved,) = resolve_maybes([maybe])
    assert (resolved.status, resolved.going_out) == (Status.OUT, False)


def test_ill_go_out_leaves_your_usual_offers_their_turn() -> None:
    cook = replace(member(2), capabilities=Capabilities(can_cook=True))
    on = with_going_out(None, 2, True, NOW)
    assert on is not None
    assert with_usual_offers(on, cook).offers == {RoleOffer.COOK}


def test_the_coordinator_or_an_admin_chooses_after_a_tie() -> None:
    tie = event(EventState.VOTING, going_out=GoingOut.TIED, going_out_tied=True)
    assert check_can_choose(tie, member(1)).value == "coordinator"
    assert check_can_choose(tie, member(3, admin=True)).value == "admin"
    with pytest.raises(EventRuleViolation) as member_refused:
        check_can_choose(tie, member(2))
    assert member_refused.value.code == "not_coordinator"
    for settled, said in (
        (replace(tie, going_out=GoingOut.HOME, going_out_by=3), ALREADY_CHOSEN),
        (replace(tie, going_out=GoingOut.OUT), WAIT_RAN_OUT),  # nobody chose in time
        (replace(tie, going_out=GoingOut.NO_PLACE), WAIT_RAN_OUT),
    ):
        with pytest.raises(EventRuleViolation) as again:
            check_can_choose(settled, member(1))
        assert (str(again.value), again.value.code) == (said, "already_chosen")
    with pytest.raises(EventRuleViolation) as never_tied:
        check_can_choose(event(EventState.VOTING, going_out=GoingOut.OUT), member(1))
    assert never_tied.value.code == "not_tied"


def test_a_call_where_everyone_in_goes_out_closes_early_with_no_role_offered() -> None:
    """Going out needs nobody to cook, pick up, or order, so it closes early without an offer.
    One member in, at home, still needs one."""
    collecting = event(respond_deadline=FAR, vote_deadline=None)
    changed = NOW - timedelta(minutes=5)
    answers = [replace(answer(1, out=True), updated_at=changed), replace(answer(2, out=True), updated_at=changed)]
    assert early_close_at(collecting, answers, [1, 2], Coverage(), nominated=True) == changed + EARLY_CLOSE_QUIET
    one_home = [answers[0], replace(answers[1], going_out=False)]
    assert early_close_at(collecting, one_home, [1, 2], Coverage(), nominated=True) is None
    # A Go out with no live nomination left has nowhere to go, so it covers nothing.
    assert early_close_at(collecting, answers, [1, 2], Coverage()) is None
    later = NOW + EARLY_CLOSE_QUIET
    assert due_step(collecting, later, stale_after=FAR, responses=answers, active_member_ids=[1, 2]) is None
    nominated = due_step(
        collecting, later, stale_after=FAR, responses=answers, active_member_ids=[1, 2], nominated=True
    )
    assert nominated is Step.CLOSE_RESPONSES


def test_while_tied_nobody_votes_or_shuffles() -> None:
    tie = event(EventState.VOTING, going_out=GoingOut.TIED, going_out_tied=True)
    with pytest.raises(EventRuleViolation, match=CHOOSING_GOING_OUT):
        check_can_vote(tie, member(2), answer(2))
    with pytest.raises(EventRuleViolation, match=CHOOSING_GOING_OUT):
        check_can_shuffle(tie, member(1))
    with pytest.raises(EventRuleViolation) as out:
        check_can_shuffle(replace(tie, going_out=GoingOut.OUT), member(1))
    assert out.value.code == "going_out"


def test_the_wait_after_a_tie_ends_by_the_meal_and_the_decision_time() -> None:
    meal = NOW + timedelta(hours=2)
    assert choice_due(NOW, wait_minutes=15, meal=meal, vote_deadline=NOW + timedelta(hours=1)) == NOW + timedelta(
        minutes=15
    )
    assert choice_due(NOW, wait_minutes=90, meal=meal, vote_deadline=NOW + timedelta(hours=1)) == NOW + timedelta(
        hours=1
    )
    assert choice_due(NOW, wait_minutes=180, meal=meal, vote_deadline=meal + timedelta(hours=1)) == meal


def test_the_scheduler_settles_a_tie_when_the_wait_ends() -> None:
    due = NOW + timedelta(minutes=15)
    tie = event(EventState.VOTING, going_out=GoingOut.TIED, going_out_tied=True, going_out_due_at=due)
    assert due_step(tie, NOW, stale_after=FAR) is None
    assert due_step(tie, due, stale_after=FAR) is Step.SETTLE_GOING_OUT
    assert due_step(replace(tie, going_out=GoingOut.OUT), due, stale_after=FAR) is None


@pytest.mark.parametrize("moved", [-5, 0, 5, None])
def test_a_tie_settles_at_the_wait_or_the_decision_time_whichever_is_first(moved: int | None) -> None:
    """``going_out_settles_at`` is what every page and message shows, and when the scheduler acts."""
    due = NOW + timedelta(minutes=15)
    deadline = None if moved is None else due + timedelta(minutes=moved)
    tie = event(EventState.VOTING, going_out=GoingOut.TIED, going_out_due_at=due, vote_deadline=deadline)
    settles = due - timedelta(minutes=5) if moved == -5 else due
    assert tie.going_out_settles_at == settles
    assert due_step(tie, settles - timedelta(seconds=1), stale_after=FAR) is None
    assert due_step(tie, settles, stale_after=FAR) is Step.SETTLE_GOING_OUT
    for over in (replace(tie, going_out=GoingOut.OUT), replace(tie, state=EventState.CANCELLED)):
        assert over.going_out_settles_at is None


@pytest.mark.parametrize(
    ("state", "way", "eating"),
    [
        (EventState.VOTING, GoingOut.OUT, "going out"),
        (EventState.DECIDED, GoingOut.OUT, "going out"),  # one place, decided at once
        (EventState.VOTING, GoingOut.NO_PLACE, "eating at home"),
        (EventState.VOTING, GoingOut.TIED, None),  # someone can still choose
        (EventState.ABANDONED, GoingOut.NO_PLACE, None),  # no meal, so nowhere to eat it
        (EventState.CANCELLED, GoingOut.OUT, None),
    ],
)
def test_what_a_move_that_ended_the_choice_says(state: EventState, way: GoingOut, eating: str | None) -> None:
    said = choosing_ended(event(state, going_out=way), " tonight")
    assert said == (f"The time to choose is up, and the household is {eating} tonight." if eating else None)


def test_picks_match_the_way_the_household_eats() -> None:
    check_pick_mode(event(EventState.VOTING), Mode.PICKUP)
    check_pick_mode(event(EventState.VOTING, going_out=GoingOut.OUT), Mode.DINE_IN)
    with pytest.raises(EventRuleViolation, match=GOING_OUT_PICKS):
        check_pick_mode(event(EventState.VOTING, going_out=GoingOut.OUT), Mode.COOK)
    with pytest.raises(EventRuleViolation, match=HOME_PICKS):
        check_pick_mode(event(EventState.VOTING, going_out=GoingOut.HOME), Mode.DINE_IN)


def test_going_out_has_no_roles() -> None:
    coverage = Coverage()
    assert default_roles(Mode.DINE_IN, coverage) == {}
    assert not roles_unclear(Mode.DINE_IN, coverage)
    assert coverage.covers(Mode.DINE_IN, frozenset())
    assert lead_role(Mode.DINE_IN) is None and lead_role(None) is None
    decided = event(EventState.DECIDED, decided_mode=Mode.DINE_IN)
    with pytest.raises(EventRuleViolation, match=NO_ROLES_OUT):
        check_has_roles(decided)
    check_has_roles(replace(decided, decided_mode=Mode.PICKUP))
    assert not Mode.DINE_IN.home and Mode.COOK.home


def test_an_offer_stands_alone_once_the_household_goes_out() -> None:
    at = NOW + timedelta(hours=2)
    assert offer_path(event(EventState.VOTING), Mode.PICKUP, at) is OfferPath.ATTACH
    for way in (GoingOut.OUT, GoingOut.TIED):
        assert offer_path(event(EventState.VOTING, going_out=way), Mode.PICKUP, at) is OfferPath.NEW
    assert offer_path(event(EventState.VOTING, going_out=GoingOut.HOME), Mode.PICKUP, at) is OfferPath.ATTACH


def test_an_offer_to_go_out_joins_the_call_or_waits_for_the_household() -> None:
    at = NOW + timedelta(hours=2)
    assert offer_path(None, Mode.DINE_IN, at) is OfferPath.NEW
    assert offer_path(event(), Mode.DINE_IN, at) is OfferPath.NOMINATE
    assert offer_path(event(EventState.VOTING, going_out=GoingOut.OUT), Mode.DINE_IN, at) is OfferPath.ATTACH
    for way in (None, GoingOut.HOME, GoingOut.NO_PLACE, GoingOut.TIED):
        with pytest.raises(EventRuleViolation) as refused:
            offer_path(event(EventState.VOTING, going_out=way), Mode.DINE_IN, at)
        assert refused.value.code == "household_deciding"
        assert ("choosing whether to go out" in str(refused.value)) is (way is GoingOut.TIED)
    scheduled = event(EventState.SCHEDULED, opens_at=NOW + timedelta(hours=1))
    assert offer_path(scheduled, Mode.DINE_IN, at) is OfferPath.REPLACE
    assert offer_path(scheduled, Mode.DINE_IN, NOW) is OfferPath.NEW  # over before the call opens
    for over in (EventState.DECIDED, EventState.DONE, EventState.CANCELLED, EventState.ABANDONED):
        assert offer_path(event(over), Mode.DINE_IN, at) is OfferPath.NEW


def test_an_offer_to_go_out_stands_in_for_the_call_like_a_cooking_offer() -> None:
    offer = event(kind=EventKind.OFFER, decided_mode=Mode.DINE_IN, meal_time=NOW + timedelta(hours=2))
    assert replaces_call(offer, NOW)
    assert replaces_call(replace(offer, decided_mode=Mode.COOK), NOW)
    assert not replaces_call(replace(offer, decided_mode=Mode.PICKUP), NOW)
    assert not replaces_call(offer, NOW + timedelta(hours=3))
    assert not replaces_call(replace(offer, state=EventState.CANCELLED), NOW)


def test_going_out_has_seats_and_other_offers_have_servings() -> None:
    assert [spare_word(Mode.DINE_IN, n) for n in (0, 1, 2)] == ["seats", "seat", "seats"]
    assert [spare_word(Mode.COOK, n) for n in (0, 1, 2)] == ["servings", "serving", "servings"]
    for mode, word in ((Mode.DINE_IN, "seats"), (Mode.PICKUP, "servings"), (None, "servings")):
        with pytest.raises(InvalidResponse, match=f"Spare {word} run from 1 to 20"):
            check_capacity(21, mode)


def test_a_dine_in_draw_ranks_only_places_to_eat_at() -> None:
    items = (
        RankItem(1, "Taco Place", frozenset({Mode.PICKUP, Mode.DINE_IN}), frozenset({1}), frozenset({1})),
        RankItem(2, "Noodle Bar", frozenset({Mode.DINE_IN}), frozenset({2}), frozenset({2})),
        RankItem(3, "Siam Garden", frozenset({Mode.PICKUP}), frozenset({2}), frozenset({2})),
    )
    coverage = Coverage(pickups=(1,))
    base = RankingSnapshot(
        items=items,
        preferences=GroupPreferences(),
        coverage=coverage,
        weights=Weights(),
        window_days=7,
        meal=Meal.DINNER,
        limit=5,
    )
    home = rank(base)
    assert {(p.item_id, p.mode) for p in home} == {(1, Mode.PICKUP), (3, Mode.PICKUP)}
    out = rank(replace(base, modes=(Mode.DINE_IN,)))
    assert {(p.item_id, p.mode) for p in out} == {(1, Mode.DINE_IN), (2, Mode.DINE_IN)}
