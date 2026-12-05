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
    Response,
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
    roles_unclear,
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
    check_dine_in,
    check_nomination_room,
    choice_due,
    count,
    live,
)
from dinnerbell.domain.meals import Slot
from dinnerbell.domain.members import Capabilities, Member, Role
from dinnerbell.domain.offers import OfferPath, offer_path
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
        check_can_go_out(event(), member(2), [])
    assert none_yet.value.code == "no_nomination"
    nominated = [Nomination(1, 1, member_id=1, item_id=5)]
    check_can_go_out(event(), member(2), nominated)
    with pytest.raises(EventRuleViolation):
        check_can_go_out(event(), member(4, guest=True), nominated)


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


def test_a_catalog_nomination_must_be_dine_in() -> None:
    place = CatalogItem(1, 1, ItemKind.RESTAURANT, "Taco Place", frozenset({Mode.PICKUP}), frozenset(), frozenset())
    with pytest.raises(EventRuleViolation) as not_dine_in:
        check_dine_in(place)
    assert str(not_dine_in.value) == "Taco Place isn't marked dine-in in the catalog."
    check_dine_in(replace(place, modes=frozenset({Mode.DINE_IN})))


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
