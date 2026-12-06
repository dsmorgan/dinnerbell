# SPDX-License-Identifier: AGPL-3.0-or-later
"""Going out to eat (#57, ADR 0013): nominations, **I'll go out**, the count at the deadline, and
who chooses after a tie. Pure: callers pass the clock reading in.

While answers are open, a member who's in can nominate going out: a catalog restaurant, a place by
name, or **Let Dinnerbell pick**. Once a call has a nomination, each member's answer has **I'll go
out** beside the role offers. When answers close, members who are in on time count, with it on for
going out and without it for home, and the majority decides for the whole household; a tie goes
to the coordinator or an admin.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from dinnerbell.domain.catalog import CatalogItem, ItemKind, Mode, name_key
from dinnerbell.domain.events import (
    GUESTS_DONT,
    MAX_ADDED_PER_MEMBER,
    MAX_PROPOSALS,
    ActingAs,
    Event,
    EventRuleViolation,
    EventState,
    GoingOut,
    Response,
    is_coordinator,
)
from dinnerbell.domain.members import Member

MAX_NOMINATIONS = MAX_PROPOSALS
"""Nominations per call: as many places as a vote can hold."""
MAX_NOMINATIONS_PER_MEMBER = MAX_ADDED_PER_MEMBER

NOMINATE_IN_FIRST = "Answer In first, then nominate a place to go out to."
NOMINATIONS_CLOSED = "You can nominate a place only while answers are open."
NO_NOMINATION = "Nobody has nominated a place to go out to yet. Nominate one first."
NOT_A_RESTAURANT = "{item} is a home meal, so you can't go out to it. Choose a restaurant."
ALREADY_NOMINATED = "{place} is nominated already. Turn on I'll go out instead."
DINNERBELL_PICKS_ALREADY = "Someone already asked Dinnerbell to pick. Turn on I'll go out instead."
TOO_MANY_NOMINATIONS = f"This call already has {MAX_NOMINATIONS} nominations. Turn on I'll go out instead."
NOMINATED_ENOUGH = f"You've nominated {MAX_NOMINATIONS_PER_MEMBER} places for this call already."
NOT_YOUR_NOMINATION = "You can take back only your own nomination."
NO_SUCH_NOMINATION = "No such nomination."
CHOOSERS = "Only the coordinator or an admin can choose whether the household goes out."
NOT_TIED = "The answers didn't tie, so there's nothing to choose."
NONE_NOMINATED = "No place is nominated now, so you're in at home."
"""To each member whose **I'll go out** turned off because the last live nomination went (#57)."""
NOMINATE_ONE = "Nominate one to go out."
"""Added to ``NONE_NOMINATED`` while answers are open."""
ALREADY_CHOSEN = "Someone already chose whether the household goes out."
WAIT_RAN_OUT = "It's already settled: nobody chose in time."
NO_PLACE_FITS = (
    "No nominated place works for everyone who's in any more, so the household can't go out. Choose Stay in."
)
STAYING_IN_NOTE = (
    "More of you would go out, but no nominated place works for everyone who's in, so the household is eating at home."
)
DINNERBELL_PICKS_LABEL = "Let Dinnerbell pick"


@dataclass(frozen=True, slots=True)
class Nomination:
    """One member's nomination of a place to go out to (#57): a catalog restaurant, a place
    by name with its cuisine, or ``dinnerbell_picks``, which asks for ranked dine-in places."""

    id: int
    event_id: int
    member_id: int
    item_id: int | None = None
    free_text: str | None = None
    free_cuisine_id: int | None = None
    dinnerbell_picks: bool = False
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class GoingOutCount:
    """Members in on time, each way (#57)."""

    home: int = 0
    out: int = 0

    @property
    def outcome(self) -> GoingOut:
        if self.out > self.home:
            return GoingOut.OUT
        if self.home > self.out:
            return GoingOut.HOME
        return GoingOut.TIED


def live(nominations: Iterable[Nomination], responses: Iterable[Response]) -> list[Nomination]:
    """The nominations that count now: those whose nominator is in. A nominator who answers out or
    maybe takes theirs with them, as an offer's pick goes when its offerer says out (FR-5); it
    comes back if they answer in again while answers are open."""
    in_now = {r.member_id for r in responses if r.is_in}
    return [n for n in nominations if n.member_id in in_now]


def count(responses: Iterable[Response], members: Mapping[int, Member]) -> GoingOutCount:
    """Who counts toward going out (#57): household members who are in and answered on time.
    Guests and late joiners count toward the head count only. Run it after maybes turn out."""
    home = out = 0
    for response in responses:
        member = members.get(response.member_id)
        if member is None or not member.is_member or not response.is_in or response.late:
            continue
        if response.going_out:
            out += 1
        else:
            home += 1
    return GoingOutCount(home=home, out=out)


def check_can_nominate(event: Event, actor: Member, mine: Response | None) -> None:
    """A member who's in nominates while answers are open (#57). Guests never propose (FR-58)."""
    if actor.is_guest:
        raise EventRuleViolation(GUESTS_DONT, code="guests_dont")
    if not actor.active:
        raise EventRuleViolation("Only active members can nominate a place.", code="inactive")
    if event.is_offer or event.state is not EventState.COLLECTING:
        raise EventRuleViolation(NOMINATIONS_CLOSED, code="responses_closed")
    if mine is None or not mine.is_in:
        raise EventRuleViolation(NOMINATE_IN_FIRST, code="not_in")


def check_nomination_room(nominations: Iterable[Nomination], actor: Member) -> None:
    existing = list(nominations)
    if len(existing) >= MAX_NOMINATIONS:
        raise EventRuleViolation(TOO_MANY_NOMINATIONS, code="too_many_nominations")
    if sum(1 for n in existing if n.member_id == actor.id) >= MAX_NOMINATIONS_PER_MEMBER:
        raise EventRuleViolation(NOMINATED_ENOUGH, code="nominated_enough")


def check_eat_out(item: CatalogItem) -> None:
    """You can go out to any active restaurant, marked **Dine in** or not: deciding on one marks
    it. Only **Let Dinnerbell pick** needs the mark."""
    if not item.active:
        raise EventRuleViolation("That isn't in the catalog anymore.", code="not_in_catalog")
    if item.kind is not ItemKind.RESTAURANT:
        raise EventRuleViolation(NOT_A_RESTAURANT.format(item=item.name), code="not_a_restaurant")


@dataclass(frozen=True, slots=True)
class PlacesToEat:
    """The catalog's active restaurants, as every form that names a place to go out to lists them:
    those marked **Dine in**, then the rest, each in the order given."""

    dine_in: tuple[CatalogItem, ...] = ()
    others: tuple[CatalogItem, ...] = ()

    @property
    def all(self) -> tuple[CatalogItem, ...]:
        return self.dine_in + self.others

    def named(self, text: str) -> CatalogItem | None:
        """The restaurant a typed name means, which needs no cuisine."""
        return next((i for i in self.all if i.key == name_key(text)), None)


NO_PLACES = PlacesToEat()


def places_to_eat(items: Iterable[CatalogItem]) -> PlacesToEat:
    places = [i for i in items if i.active and i.kind is ItemKind.RESTAURANT]
    return PlacesToEat(
        dine_in=tuple(i for i in places if Mode.DINE_IN in i.modes),
        others=tuple(i for i in places if Mode.DINE_IN not in i.modes),
    )


def check_can_go_out(actor: Member, live_nominations: Iterable[Nomination]) -> None:
    """**I'll go out** turns on only once the call has a nomination, and only for a member: a
    guest's answer counts toward the head count, not toward going out."""
    if actor.is_guest:
        raise EventRuleViolation(GUESTS_DONT, code="guests_dont")
    if not any(True for _ in live_nominations):
        raise EventRuleViolation(NO_NOMINATION, code="no_nomination")


def check_can_choose(event: Event, actor: Member) -> ActingAs:
    """After a tie (#57): the coordinator, or any admin alongside them, chooses stay in or go out
    while the wait lasts. Returns the capacity they act in, for the audit row."""
    if not actor.active:
        raise EventRuleViolation("Only active members can do that.", code="inactive")
    if actor.is_guest:
        raise EventRuleViolation(GUESTS_DONT, code="guests_dont")
    if event.going_out_tied and not event.choosing_going_out:
        if event.going_out_by is not None:
            raise EventRuleViolation(ALREADY_CHOSEN, code="already_chosen")
        raise EventRuleViolation(WAIT_RAN_OUT, code="already_chosen")
    if event.state is not EventState.VOTING or not event.choosing_going_out:
        raise EventRuleViolation(NOT_TIED, code="not_tied")
    if is_coordinator(event, actor):
        return ActingAs.COORDINATOR
    if actor.is_admin:
        return ActingAs.ADMIN
    raise EventRuleViolation(CHOOSERS, code="not_coordinator")


def choice_due(now: datetime, *, wait_minutes: int, meal: datetime, vote_deadline: datetime) -> datetime:
    """When the wait to choose after a tie ends: the household's role-choice wait (FR-61), never
    past the meal time or the decision time."""
    return min(now + timedelta(minutes=wait_minutes), meal, vote_deadline)
