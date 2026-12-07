# SPDX-License-Identifier: AGPL-3.0-or-later
"""Dinner calls: the event state machine, responses, coverage, decisions, and meal time.

Spec sections 5.1 to 5.5, 6.1 to 6.4, and 8. Everything here is pure: callers pass the clock
reading and the household time zone in.
"""

from __future__ import annotations

import hashlib
import math
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from enum import StrEnum

from dinnerbell.domain.catalog import CatalogItem, Mode
from dinnerbell.domain.meals import Slot
from dinnerbell.domain.members import Member

MAX_GUESTS = 20
MAX_NOTE_LENGTH = 200
MAX_SUGGESTION_LENGTH = 100
MAX_SUGGESTIONS = 3
MIN_HEAD_COUNT = 2
DONE_AFTER_MEAL = timedelta(hours=2)
EARLY_CLOSE_QUIET = timedelta(minutes=10)
"""How long responses must sit unchanged before a call with people in closes early: time to
invite a guest, or add an eat window, a suggestion, or an offer to cook after tapping In."""
MAX_DEADLINE_SHIFT_MINUTES = 240
AD_HOC_DAYS_AHEAD = 7
MAX_PROPOSALS = 10
"""Proposals per call, ranked and added together: enough choice, and a Slack message that fits."""
MAX_ADDED_PER_MEMBER = 3
CANCEL_NOTE_MAX = 140
"""A call-off reason: one line, short enough for a Slack notification preview."""
QUARTER_HOUR = timedelta(minutes=15)
LAST_MINUTE = timedelta(minutes=1)
"""How long before midnight a call's day has its last minute, 23:59 local: the latest a decision
time runs and the latest rounding puts a meal time (#215). The tick runs twice within it."""
LATEST_EAT_TIME = time(23, 45)
"""The latest eat time, the day's last quarter hour: a later one would round up past midnight."""


class EventState(StrEnum):
    SCHEDULED = "scheduled"
    COLLECTING = "collecting"
    VOTING = "voting"
    DECIDED = "decided"
    DONE = "done"
    ABANDONED = "abandoned"
    CANCELLED = "cancelled"

    @property
    def is_open(self) -> bool:
        """Still in progress: not done, abandoned, or cancelled."""
        return self in OPEN_STATES

    @property
    def label(self) -> str:
        return STATE_LABELS[self]


OPEN_STATES = frozenset({EventState.SCHEDULED, EventState.COLLECTING, EventState.VOTING, EventState.DECIDED})
STATE_LABELS = {
    EventState.SCHEDULED: "Scheduled",
    EventState.COLLECTING: "Who's in?",
    EventState.VOTING: "Voting",
    EventState.DECIDED: "Decided",
    EventState.DONE: "Done",
    EventState.ABANDONED: "On your own",
    EventState.CANCELLED: "Called off",
}

TRANSITIONS: Mapping[EventState, frozenset[EventState]] = {
    # Scheduled to abandoned: its whole window passed while the server was down (missed).
    EventState.SCHEDULED: frozenset({EventState.COLLECTING, EventState.CANCELLED, EventState.ABANDONED}),
    # Collecting to decided: an offer is on once its time comes (FR-4); a call always votes first.
    EventState.COLLECTING: frozenset(
        {EventState.VOTING, EventState.DECIDED, EventState.ABANDONED, EventState.CANCELLED}
    ),
    # Back to collecting (today) or scheduled (a later day) is the admin's re-run (FR-6).
    EventState.VOTING: frozenset(
        {EventState.DECIDED, EventState.ABANDONED, EventState.CANCELLED, EventState.COLLECTING, EventState.SCHEDULED}
    ),
    EventState.DECIDED: frozenset({EventState.DONE, EventState.CANCELLED, EventState.COLLECTING, EventState.SCHEDULED}),
    # Re-runs: to collecting for today, to scheduled for a later day (FR-3 timing).
    EventState.ABANDONED: frozenset({EventState.COLLECTING, EventState.SCHEDULED}),
    EventState.CANCELLED: frozenset({EventState.COLLECTING, EventState.SCHEDULED}),
    EventState.DONE: frozenset(),
}


class IllegalTransition(Exception):
    code = "illegal_transition"
    """A stable reason code for logs (#75), as on ``EventRuleViolation``."""

    def __init__(self, current: EventState, target: EventState) -> None:
        super().__init__(f"An event can't go from {current.value} to {target.value}.")
        self.current = current
        self.target = target


class EventRuleViolation(Exception):
    """An action the call rules forbid right now. The message is written for the person who tried it."""

    code = "rule"
    """A short, stable reason code for logs (#75), such as ``not_in`` or ``responses_closed``:
    the message is for people and may change. A refusal without its own code keeps its class's."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class DuplicatePick(EventRuleViolation):
    """A second pick for a place the call already has (#77). The use cases refuse it first,
    naming the pick; this is the backstop where every pick is written."""

    code = "already_proposed"


CALL_FINISHED = "This call already finished."
STALE_CALL = "That can't happen anymore."
OFFER_JOIN_INSTEAD = "This is an offer: tap Count me in to join it."
OFFER_CHANGE = "To change an offer, call it off and post a new one."
NO_COORDINATOR = "An offer has no coordinator: whoever made it is in charge."
GUESTS_DONT = "Guests can answer and pitch in, but not that."
GUESTS_DONT_COORDINATE = "Only household members coordinate."
"""FR-58, #227: to a guest who tries it, and to whoever tries to give it to a guest."""
GUEST_NOT_INVITED = "You haven't been invited to this one. Ask a household member to invite you."
"""For a guest at a rule only members may use (#38). ``domain.guests`` has the full matrix."""
JOIN_LATE_PROMPT = "You missed the answers. Join late?"
"""What a surface asks before a vote or a pick from someone who isn't in joins them late (#76)."""
NOT_IN_JOIN_LATE = "You missed the answers, so you're not in for this call. Tap I'm in (late) to join, then try again."
"""Why a vote or a pick from someone who isn't in did nothing, when nobody asked them to join late."""
TAKEN_OFF = "The coordinator has you out for this one. Ask them if you can take part after all."
LATE_TOO_LATE = "It's decided already, so it's too late to join. Ask the coordinator, or make an offer."
ALREADY_A_PICK = "That's already a proposal on the call. Vote for it instead."


class JoinLateFirst(EventRuleViolation):
    """Someone who isn't in voted or added a pick while voting, without saying they'd join late
    (#76). A surface that can ask asks ``JOIN_LATE_PROMPT``, then tries again with ``join_late``."""

    code = "not_in"


class StaleRun(EventRuleViolation):
    """The person acted on an earlier run of a call that has since been started again."""

    code = "stale_run"


WINDOW_MOVED = "The call has moved on since then, so nothing changed."


class WindowMoved(EventRuleViolation):
    """Close now was confirmed for a window that's no longer the open one."""

    code = "window_moved"


SHUFFLED_SINCE = "The proposals were shuffled since you looked, so nothing changed."


class ShuffledSince(EventRuleViolation):
    """Shuffle was tapped on proposals drawn before a shuffle that has happened since (#330)."""

    code = "shuffled_since"


def check_expected_shuffles(event: Event, expected: int | None) -> None:
    """``expected`` is the shuffle count the person's Shuffle button was drawn at, or None when
    their surface doesn't say, such as a Slack message posted before the count was in the button.
    A double tap, or the coordinator and an admin tapping together, would otherwise shuffle
    twice, and use two of the call's shuffles for one tap."""
    if expected is not None and expected != event.shuffles:
        raise ShuffledSince(SHUFFLED_SINCE)


def check_run(event: Event, run: int | None) -> None:
    """``run`` is the run of the call the person saw, or None when their surface doesn't say.
    A call-off, Close now, or restart from a page left open across a restart would otherwise
    act on the newer run, which the person never saw."""
    if run is not None and run != event.run:
        raise StaleRun(STALE_CALL)


def friendly(exc: IllegalTransition) -> EventRuleViolation:
    """``exc`` as a message for the person whose action lost a race, such as a call-off that
    arrived just after the scheduler marked the meal done."""
    if exc.current.is_open:
        return EventRuleViolation(STALE_CALL, code="stale_call")
    return EventRuleViolation(CALL_FINISHED, code="call_finished")


class InvalidResponse(ValueError):
    """Response details that can never be saved. The message is safe to show."""


def transition(current: EventState, target: EventState) -> EventState:
    """Return ``target`` if the state machine allows it, or raise IllegalTransition."""
    if target not in TRANSITIONS[current]:
        raise IllegalTransition(current, target)
    return target


class EventKind(StrEnum):
    CALL = "call"
    OFFER = "offer"
    """Someone announcing a meal they're making or getting, with seats to spare (FR-4,
    ``domain.offers``)."""


class EndReason(StrEnum):
    TOO_FEW = "too_few"
    NO_COVERAGE = "no_coverage"
    MISSED = "missed"
    """The server was down until it was too late to decide for that day; ended quietly."""


class Status(StrEnum):
    IN = "in"
    OUT = "out"
    MAYBE = "maybe"


class RoleOffer(StrEnum):
    """Roles a member can offer in a response. Coordinating is a claim on the event instead."""

    COOK = "cook"
    PICKUP = "pickup"
    ORDER = "order"


class AssignmentRole(StrEnum):
    COOK = "cook"
    PICKUP = "pickup"
    ORDER = "order"
    COORDINATOR = "coordinator"


class ProposalSource(StrEnum):
    SYSTEM = "system"
    COORDINATOR = "coordinator"
    MEMBER = "member"


MODE_ROLES: dict[Mode, tuple[AssignmentRole, ...]] = {
    Mode.COOK: (AssignmentRole.COOK,),
    Mode.PICKUP: (AssignmentRole.ORDER, AssignmentRole.PICKUP),
    Mode.DELIVERY: (AssignmentRole.ORDER,),
    Mode.DINE_IN: (),
}
"""The roles each way of getting a meal needs (#178): someone orders takeout, and for pickup,
someone picks it up too. They can be the same person. Going out needs none: the coordinator
owns it (#57)."""
LEAD_ROLE = {Mode.COOK: AssignmentRole.COOK, Mode.PICKUP: AssignmentRole.ORDER, Mode.DELIVERY: AssignmentRole.ORDER}
"""The role "Who cooks" or "Who orders" names. Takeout keeps its orderer when it switches between
pickup and delivery; only the pickup person comes and goes (#178). Dine-in has none (#57): check
``Mode.home`` first."""


def lead_role(mode: Mode | None) -> AssignmentRole | None:
    """``LEAD_ROLE`` for ``mode``, or None for no mode or going out, which has no roles (#57)."""
    return LEAD_ROLE.get(mode) if mode is not None else None


NO_ROLES_OUT = "Going out has no roles or way to change. Re-run the call to choose again."
WORK_ROLES = (AssignmentRole.COOK, AssignmentRole.ORDER, AssignmentRole.PICKUP)
"""The roles that get the meal on the table, in the order they're listed. Coordinating isn't one."""
TAKEOUT_WAYS = (Mode.PICKUP, Mode.DELIVERY)
MODE_OFFER = {Mode.COOK: RoleOffer.COOK, Mode.PICKUP: RoleOffer.PICKUP, Mode.DELIVERY: RoleOffer.ORDER}
"""The role a member offers by adding a pick in ``mode``: whoever adds a pick does it (#74)."""


class Window(StrEnum):
    RESPOND = "respond"
    VOTE = "vote"


class TieHow(StrEnum):
    """How a tie for the most votes was broken (FR-16), in the order the rules try them."""

    CHOSE = "chose"
    """The coordinator (or an admin standing in) chose among the tied picks."""
    COORDINATOR_VOTE = "coordinator_vote"
    ADMIN_VOTE = "admin_vote"
    LEAST_RECENT = "least_recent"
    """The tied pick eaten longest ago, never eaten counting as longest."""
    RANDOM = "random"
    """The stored rank, which is the order the draw produced."""


class GoingOut(StrEnum):
    """What the answers said about going out, once they closed on a call with nominations (#57)."""

    OUT = "out"
    """More would go out, or a tie went that way: the household goes out, all of it."""
    HOME = "home"
    """More would eat at home, or a tie went that way: the call goes on as usual."""
    TIED = "tied"
    """As many each way: the coordinator or an admin chooses, within the household's wait."""
    NO_PLACE = "no_place"
    """More would go out, or a tie went that way, but no nominated place fits everyone who's in
    any more: the household eats at home, and the call says why."""


CHOOSING_GOING_OUT = "First choose whether the household stays in or goes out."


def check_not_choosing_going_out(event: Event) -> None:
    """While a tie on going out waits for a choice (#57), the picks aren't settled: nobody votes,
    adds, locks, shuffles, or decides until the household knows where it's eating."""
    if event.choosing_going_out:
        raise EventRuleViolation(CHOOSING_GOING_OUT, code="choosing_going_out")


MAX_SHUFFLES = 3
"""Shuffles per call (#87): the button disappears after the third."""
DEFAULT_ROLES_CHOICE_MINUTES = 15
"""How long the coordinator has to choose roles before the automatic assignment stands."""


@dataclass(frozen=True, slots=True)
class Event:
    id: int
    household_id: int
    kind: EventKind
    slot: Slot
    day: date
    state: EventState
    run: int
    opens_at: datetime
    respond_deadline: datetime
    reminder_minutes: int
    vote_minutes: int
    created_by: int | None = None
    coordinator_id: int | None = None
    vote_deadline: datetime | None = None
    reminder_sent_at: datetime | None = None
    decided_item_id: int | None = None
    decided_mode: Mode | None = None
    meal_time: datetime | None = None
    decided_at: datetime | None = None
    done_at: datetime | None = None
    end_reason: EndReason | None = None
    locked_by: int | None = None
    """Who locked the decision (FR-15), or None when the vote decided it."""
    ended_by: int | None = None
    """Who called the call off (FR-56), or None. A restart or re-run clears it."""
    end_note: str | None = None
    """The reason they gave, if any (``clean_cancel_note``)."""
    capacity: int | None = None
    """An offer's spare servings: how many others, guests included, can join it (FR-4). None
    for a call. An offer keeps its item, mode, and time in ``decided_item_id``,
    ``decided_mode``, and ``meal_time`` from the start, and closes at ``respond_deadline``,
    its time."""
    shuffles: int = 0
    """How many times the coordinator has shuffled this run's picks (#87), at most
    ``MAX_SHUFFLES``. It goes into the next draw's seed (``ranking_seed``)."""
    shuffle_note: str | None = None
    """The picks message's context line after a shuffle, such as "Kim shuffled the picks (2
    replaced)." Plain words with a name and no mention, so an edit pings nobody (#92)."""
    roles_due_at: datetime | None = None
    """While set, the coordinator is choosing the winning pick's mode and roles (#87) and the
    automatic assignment waits until then (``Step.ASSIGN_ROLES``)."""
    tie_how: TieHow | None = None
    """How a tie for the most votes was broken (FR-16), or None when there wasn't one."""
    tie_by: int | None = None
    """Who broke it, when a person did (``TieHow.CHOSE``, or a vote that decided it)."""
    going_out: GoingOut | None = None
    """What the answers said about going out (#57), once they closed on a call with nominations:
    out, home, or tied while the coordinator or an admin chooses. None otherwise."""
    going_out_due_at: datetime | None = None
    """While the household is tied, when the wait to choose ends. Moving the decision time leaves
    it alone, so show ``going_out_settles_at`` instead."""
    going_out_by: int | None = None
    """Who chose stay in or go out after a tie, or None when the wait ran out."""
    going_out_tied: bool = False
    """The answers tied, so someone chose, or the wait ran out."""

    @property
    def choosing_going_out(self) -> bool:
        """Answers tied on going out, and the coordinator or an admin hasn't chosen yet (#57)."""
        return self.going_out is GoingOut.TIED

    @property
    def going_out_settles_at(self) -> datetime | None:
        """While someone chooses after a tie on going out (#57), when their time is up and the
        household goes out (``Step.SETTLE_GOING_OUT``): the end of the wait, or the decision time
        if that's been moved before it. None otherwise."""
        if self.state is not EventState.VOTING or not self.choosing_going_out or self.going_out_due_at is None:
            return None
        return min(self.going_out_due_at, self.vote_deadline or self.going_out_due_at)

    @property
    def is_offer(self) -> bool:
        return self.kind is EventKind.OFFER

    @property
    def remind_at(self) -> datetime:
        return self.respond_deadline - timedelta(minutes=self.reminder_minutes)

    @property
    def path(self) -> str:
        return f"/events/{self.id}"

    @property
    def key(self) -> str:
        """The prefix for this run's notification keys. A re-run starts fresh messages."""
        return f"event:{self.id}:run{self.run}"


@dataclass(frozen=True, slots=True)
class Response:
    member_id: int
    status: Status
    guests: int = 0
    guest_needs: frozenset[int] = frozenset()
    eat_from: time | None = None
    eat_until: time | None = None
    offers: frozenset[RoleOffer] = frozenset()
    note: str | None = None
    maybe_at_deadline: bool = False
    responded_at: datetime | None = None
    updated_at: datetime | None = None
    """The last change to the response, for the early close (``closes_early``)."""
    late: bool = False
    """They joined while voting, after missing the answers (#76). While ``late``, ``status`` says
    whether they're taking part: in, or out because the coordinator switched them off."""
    vote_counts: bool = False
    """The coordinator counts a late joiner's votes like anyone's (``counts_vote``)."""
    usual_offers_done: bool = False
    """Their usual offers have had their one turn on this call (``with_usual_offers``): turned
    on when they answered in, or skipped because they turned an offer off first (#180)."""
    away_until: date | None = None
    """Out because they're away (FR-63, #196), and the day they're back, which "away until" names.
    Only ``services.away`` writes it, and their own answer clears it: ``with_status`` and
    ``with_details`` here, and anything that counts them in (the repository keeps it only on an
    out)."""
    going_out: bool = False
    """**I'll go out** is on (#57), beside the role offers: while they're in, they count for going
    out rather than for home. As with a role offer, a maybe can have it on, and an out can't."""

    @property
    def is_in(self) -> bool:
        return self.status is Status.IN

    @property
    def taken_off(self) -> bool:
        """A late joiner the coordinator switched off: out for this call, and can't rejoin."""
        return self.late and self.status is Status.OUT

    @property
    def head_count(self) -> int:
        return 1 + self.guests if self.is_in else 0


@dataclass(frozen=True, slots=True)
class Suggestion:
    member_id: int
    item_id: int | None = None
    free_text: str | None = None


AFTER_DECISION_RANK = 0
"""The ``rank`` of the row for a place someone changed the plan to after the decision (#219). Picks
rank from 1, so this row is never one of them: it exists so the decided place has a proposal, and
nobody saw it or voted for it (``Proposal.after_decision``)."""


@dataclass(frozen=True, slots=True)
class Proposal:
    """A candidate for a call: a catalog item, or free text with a cuisine (FR-13)."""

    id: int
    event_id: int
    mode: Mode
    rank: int
    source: ProposalSource
    item_id: int | None = None
    free_text: str | None = None
    free_cuisine_id: int | None = None
    score: float | None = None
    reasons: tuple[str, ...] = ()
    proposed_by: int | None = None
    mode_chosen: bool = False
    """Someone chose its way (#178): the member who added it, the offer it came from, or the
    coordinator or an admin during the vote. A decision on it doesn't ask again
    (``way_unsettled``). Only a drawn pick starts without."""

    @property
    def after_decision(self) -> bool:
        """Added when someone changed the place after the decision (#219), so not a pick."""
        return self.rank == AFTER_DECISION_RANK


@dataclass(frozen=True, slots=True)
class Assignment:
    id: int
    member_id: int
    role: AssignmentRole


@dataclass(frozen=True, slots=True)
class Details:
    """The Details form (FR-8), already parsed. Validated by ``check_details``. It has no guest
    count: a call's guests come only from invitations (#240), and a count saved on an answer
    before that stays as it is (``with_details``). An offer keeps its own (``domain.offers``)."""

    eat_from: time | None = None
    eat_until: time | None = None
    suggestion_item_ids: tuple[int, ...] = ()
    suggestion_texts: tuple[str, ...] = ()
    note: str | None = None


@dataclass(frozen=True, slots=True)
class ProposalTally:
    """What the decision rule needs to know about one proposal."""

    id: int
    rank: int
    covered: bool
    voters: frozenset[int] = field(default_factory=frozenset)
    """Voters whose votes count (``counted_votes``)."""
    days_since_eaten: int | None = None
    """Whole days since the household last ate it, or None if never: the least recent tie-break."""


# Responses -------------------------------------------------------------------------------------


def _is_control(char: str) -> bool:
    return unicodedata.category(char).startswith("C")


def clean_text(value: str | None, limit: int, what: str) -> str | None:
    text = " ".join((value or "").split())
    if not text:
        return None
    if len(text) > limit:
        raise InvalidResponse(f"{what} is at most {limit} characters.")
    if any(_is_control(char) for char in text):
        raise InvalidResponse(f"{what} can't contain control characters.")
    return text


def check_details(details: Details, *, active_item_ids: Iterable[int]) -> Details:
    """Validate the Details form and return it with text normalized."""
    if any(t is not None and t > LATEST_EAT_TIME for t in (details.eat_from, details.eat_until)):
        raise InvalidResponse("Pick eating times by 11:45 PM.")
    if details.eat_from and details.eat_until and details.eat_until < details.eat_from:
        raise InvalidResponse("The latest time to eat can't be before the earliest.")
    if not set(details.suggestion_item_ids) <= set(active_item_ids):
        raise InvalidResponse("That suggestion isn't in the catalog anymore. Reload the page and try again.")
    cleaned = (clean_text(v, MAX_SUGGESTION_LENGTH, "A suggestion") for v in details.suggestion_texts)
    texts = tuple(t for t in cleaned if t)
    if len(set(details.suggestion_item_ids)) + len(texts) > MAX_SUGGESTIONS:
        raise InvalidResponse(f"Suggest up to {MAX_SUGGESTIONS} things.")
    return Details(
        eat_from=details.eat_from,
        eat_until=details.eat_until,
        suggestion_item_ids=tuple(dict.fromkeys(details.suggestion_item_ids)),
        suggestion_texts=texts,
        note=clean_text(details.note, MAX_NOTE_LENGTH, "A note"),
    )


def check_can_respond(event: Event, actor: Member, *, invited: bool = False) -> None:
    """FR-7: members respond while the response window is open. An offer is joined instead
    (``domain.offers``), where seats are counted. A guest responds only to a call they're
    ``invited`` to (#38); ``domain.guests`` has the rest of what a guest may do."""
    if not actor.active:
        raise EventRuleViolation("Only active members can respond.", code="inactive")
    if actor.is_guest and not invited:
        raise EventRuleViolation(GUEST_NOT_INVITED, code="not_invited")
    if event.is_offer:
        raise EventRuleViolation(OFFER_JOIN_INSTEAD, code="is_offer")
    if event.state is not EventState.COLLECTING:
        raise EventRuleViolation("Responses are closed for this call.", code="responses_closed")


def with_status(current: Response | None, member_id: int, status: Status, now: datetime) -> Response:
    """A new status. Saying out withdraws role offers: someone who isn't there can't cook, or go out (#57). An
    out their away window wrote (#196) becomes theirs, answered now: the window answered for
    them, so it earns no quick answer and no place in line for a role (``coverage``)."""
    if current is None:
        return Response(member_id=member_id, status=status, responded_at=now)
    offers = frozenset() if status is Status.OUT else current.offers
    answered = now if current.away_until is not None else current.responded_at
    going_out = current.going_out and status is not Status.OUT
    return replace(current, status=status, offers=offers, responded_at=answered, away_until=None, going_out=going_out)


def with_offer(
    current: Response | None, member_id: int, role: RoleOffer, offered: bool, now: datetime
) -> Response | None:
    """Offer or withdraw a role; None when there's nothing to change. Offering to cook, pick
    up, or order counts you in unless you said maybe: the person doing the work is at the meal.
    Withdrawing one, or being counted in by offering one, ends the turn of their usual offers
    (``with_usual_offers``): they chose this call's offers themselves, so answering in later
    turns on nothing more."""
    if not offered:
        if current is None:
            return None
        return replace(current, offers=current.offers - {role}, usual_offers_done=True)
    status = Status.MAYBE if current is not None and current.status is Status.MAYBE else Status.IN
    base = with_status(current, member_id, status, now)
    done = base.usual_offers_done or status is Status.IN
    return replace(base, offers=base.offers | {role}, usual_offers_done=done)


def with_going_out(current: Response | None, member_id: int, on: bool, now: datetime) -> Response | None:
    """Turn **I'll go out** on or off (#57); None when there's nothing to change. Turning it on
    counts you in unless you said maybe, as offering a role does (``with_offer``). It isn't a
    role, so it leaves the turn of your usual offers alone: if home wins, they still hold."""
    if not on:
        return replace(current, going_out=False) if current is not None and current.going_out else None
    if current is not None and current.going_out and current.status is not Status.OUT:
        return None
    status = Status.MAYBE if current is not None and current.status is Status.MAYBE else Status.IN
    return replace(with_status(current, member_id, status, now), going_out=True)


def usual_offers(member: Member) -> frozenset[RoleOffer]:
    """The offers ``member``'s usual settings on Preferences stand for (#180)."""
    caps = member.capabilities
    usual = ((RoleOffer.COOK, caps.can_cook), (RoleOffer.PICKUP, caps.can_pickup), (RoleOffer.ORDER, caps.can_order))
    return frozenset(role for role, on in usual if on)


def with_usual_offers(response: Response, member: Member) -> Response:
    """#180: the offers ``member``'s usual settings stand for turn on once per call, the first
    time they count as in, however that happens: tapping In, saving Details first, claiming
    coordinating or being given it, or joining late. After that the call's offers are theirs:
    turning one off, saying out, or answering in again never brings one back. Being counted in
    by offering a role or adding a pick is their own choice of offers, so it ends the turn with
    only that role (``with_offer``, ``with_pick_role``), and so does turning an offer off while
    a maybe. A maybe or an out turns nothing on. An item's cook list still decides who can cook
    it (``coverage``)."""
    if not response.is_in or response.usual_offers_done:
        return response
    return replace(response, offers=response.offers | usual_offers(member), usual_offers_done=True)


def with_details(current: Response | None, member_id: int, details: Details, now: datetime) -> Response:
    """Details without a status yet count the member in. On an away out (#196) they're the
    member's own answer, answered now, as in ``with_status``. Details has no guest count
    (#240), so a count saved before that keeps counting until the call ends."""
    base = current or Response(member_id=member_id, status=Status.IN, responded_at=now)
    return replace(
        base,
        responded_at=now if base.away_until is not None else base.responded_at,
        eat_from=details.eat_from,
        eat_until=details.eat_until,
        note=details.note,
        away_until=None,
    )


def resolve_maybes(responses: Iterable[Response], *, early: bool = False) -> list[Response]:
    """FR-9: unresolved maybes become out at the deadline, or when answers close ``early``
    (FR-56). Returns only the changed responses. Answers that closed early cut a maybe short,
    though they answered on time, so ``vote_counts`` marks that their vote counts if they join
    late (``with_late_join``)."""
    return [
        replace(r, status=Status.OUT, offers=frozenset(), going_out=False, maybe_at_deadline=True, vote_counts=early)
        for r in responses
        if r.status is Status.MAYBE
    ]


def head_count(responses: Iterable[Response]) -> int:
    """Members who are in, plus their guests."""
    return sum(r.head_count for r in responses)


def veto_participants(responses: Iterable[Response]) -> frozenset[int]:
    """Whose vetoes apply (FR-9, FR-28): members in, and maybes, including maybes the deadline
    turned out, because they might still turn up. Not someone who joined late (#76): their
    stances and dietary needs warn about picks instead of removing them (``late_people``),
    unless they were a maybe at the deadline, whose stances applied on time."""
    return frozenset(
        r.member_id for r in responses if r.maybe_at_deadline or (r.status is not Status.OUT and not r.late)
    )


def late_people(responses: Iterable[Response]) -> frozenset[int]:
    """Late joiners taking part (#76), whose stances and dietary needs only warn."""
    return frozenset(r.member_id for r in responses if r.late and r.is_in)


def needs_reminder(member: Member, response: Response | None) -> bool:
    """FR-11: one direct message to active members who haven't answered at all. Maybes are not
    nudged again, and members who muted reminders are skipped."""
    return member.active and response is None and not member.mute_dm_reminders


def wants_feedback_reminder(member: Member) -> bool:
    """FR-48: the feedback reminder goes to active members who turned it on. Muting direct-
    message reminders wins: a muted member gets no reminder of any kind."""
    return member.active and member.feedback_reminder and not member.mute_dm_reminders


# Coverage (FR-17) -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Coverage:
    """Who offered what, among members who are in and active."""

    cooks: tuple[int, ...] = ()
    pickups: tuple[int, ...] = ()
    orderers: tuple[int, ...] = ()
    """Who could order a delivery: those who offered to, then those who usually order (#190)."""
    order_offers: tuple[int, ...] = ()
    """Who has **I'll order** on for this call. Only they order a pickup by default (#178)."""
    usual_since: datetime | None = None
    """When nobody offered anything and only **I can usually** > **Order** covers the call: when
    the first of those members last changed a setting. That's the latest they can have turned it
    on, so the early close waits out its quiet spell from then (``early_close_at``)."""

    def covers(self, mode: Mode, cook_list: frozenset[int]) -> bool:
        """Someone can take ``mode``'s lead role (FR-17): someone who can cook it, or order a
        delivery. A pickup needs someone to pick it up, who orders it too when nobody else who's
        in can (#178)."""
        if mode is Mode.DINE_IN:
            return True  # going out needs nobody to cook, pick up, or order (#57)
        return bool(self.for_role(AssignmentRole.PICKUP if mode is Mode.PICKUP else LEAD_ROLE[mode], cook_list))

    def volunteers(self, mode: Mode, role: AssignmentRole, cook_list: frozenset[int] = frozenset()) -> tuple[int, ...]:
        """Who offered for ``role`` when the meal is had ``mode``'s way, best first: ``for_role``,
        except that ordering a pickup goes only to those with **I'll order** on (#178)."""
        if mode is Mode.PICKUP and role is AssignmentRole.ORDER:
            return self.order_offers
        return self.for_role(role, cook_list)

    def for_role(self, role: AssignmentRole, cook_list: frozenset[int] = frozenset()) -> tuple[int, ...]:
        """Members who could take ``role``, best first. A cook must be on the item's cook list
        when it has one."""
        if role is AssignmentRole.COOK:
            return tuple(m for m in self.cooks if m in cook_list) if cook_list else self.cooks
        if role is AssignmentRole.PICKUP:
            return self.pickups
        return self.orderers if role is AssignmentRole.ORDER else ()


def coverage(responses: Iterable[Response], members: Mapping[int, Member]) -> Coverage:
    """FR-17 coverage from responses, in the order members first answered. Delivery needs any
    participating member who offered to order or can order."""
    ordered = sorted(
        (r for r in responses if r.is_in and r.member_id in members and members[r.member_id].active),
        key=lambda r: (r.responded_at is None, r.responded_at.timestamp() if r.responded_at else 0.0, r.member_id),
    )
    cooks = tuple(r.member_id for r in ordered if RoleOffer.COOK in r.offers)
    pickups = tuple(r.member_id for r in ordered if RoleOffer.PICKUP in r.offers)
    offered_order = [r.member_id for r in ordered if RoleOffer.ORDER in r.offers]
    can_order = [r.member_id for r in ordered if members[r.member_id].capabilities.can_order]
    orderers = tuple(dict.fromkeys(offered_order + can_order))
    usual = [] if cooks or pickups or offered_order else [members[m].updated_at for m in can_order]
    changed = [at for at in usual if at is not None]
    return Coverage(
        cooks=cooks,
        pickups=pickups,
        orderers=orderers,
        order_offers=tuple(offered_order),
        usual_since=min(changed) if changed and len(changed) == len(usual) else None,
    )


# Decisions (FR-16) -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Winner:
    """The proposal that won, and, when the most votes were tied, how the tie was broken."""

    tally: ProposalTally
    tie: TieHow | None = None
    by: int | None = None
    """The person whose vote broke the tie, when one did."""


def tied_leaders(tallies: Iterable[ProposalTally]) -> list[ProposalTally]:
    """The covered proposals sharing the most votes, when two or more do, in ranking order;
    otherwise none. These are what the coordinator's **Break the tie** chooses among."""
    eligible = [t for t in tallies if t.covered]
    top = max((len(t.voters) for t in eligible), default=0)
    tied = sorted((t for t in eligible if len(t.voters) == top), key=lambda t: t.rank)
    return tied if len(tied) > 1 else []


def decide_winner(
    tallies: Iterable[ProposalTally],
    *,
    coordinator_id: int | None,
    admin_ids: frozenset[int],
) -> Winner | None:
    """The proposal that wins at the vote deadline, or None if none is covered (FR-16).

    Most counted votes wins. A tie goes, in this order, to the tied proposal the coordinator
    voted for; the one more admins voted for (only with no coordinator); the one eaten longest
    ago, where never eaten is the longest; then the stored rank. Each rule only narrows the tied
    proposals, and the one that leaves a single proposal is how the tie was broken.
    """
    eligible = [t for t in tallies if t.covered]
    if not eligible:
        return None
    top = max(len(t.voters) for t in eligible)
    tied = [t for t in eligible if len(t.voters) == top]
    if len(tied) == 1:
        return Winner(tied[0])
    how: TieHow | None = None
    by: int | None = None
    if coordinator_id is not None:
        voted = [t for t in tied if coordinator_id in t.voters]
        if voted and len(voted) < len(tied):
            tied, how, by = voted, TieHow.COORDINATOR_VOTE, coordinator_id
    if len(tied) > 1 and coordinator_id is None:
        most = max(len(t.voters & admin_ids) for t in tied)
        picked = [t for t in tied if len(t.voters & admin_ids) == most]
        if most and len(picked) < len(tied):
            tied, how = picked, TieHow.ADMIN_VOTE
            by = next(iter(sorted(tied[0].voters & admin_ids))) if len(tied[0].voters & admin_ids) == 1 else None
    if len(tied) > 1:
        # Never eaten counts as the longest ago.
        longest = max(math.inf if t.days_since_eaten is None else t.days_since_eaten for t in tied)
        oldest = [t for t in tied if (math.inf if t.days_since_eaten is None else t.days_since_eaten) == longest]
        if len(oldest) < len(tied):
            tied, how, by = oldest, TieHow.LEAST_RECENT, None
    if len(tied) > 1:
        tied, how, by = [min(tied, key=lambda t: t.rank)], TieHow.RANDOM, None
    if top == 0:  # nobody voted: the rules still pick, but there is no tie to report
        return Winner(tied[0])
    return Winner(tied[0], how, by)


def choose_winner(
    tallies: Iterable[ProposalTally],
    *,
    coordinator_id: int | None,
    admin_ids: frozenset[int],
) -> ProposalTally | None:
    """``decide_winner``'s proposal, without how a tie was broken."""
    winner = decide_winner(tallies, coordinator_id=coordinator_id, admin_ids=admin_ids)
    return None if winner is None else winner.tally


def tie_line(how: TieHow, by: str | None, *, coordinator: bool = False) -> str:
    """The decision message's note on how a tie was broken: "Tied; Kim (coordinator) chose". ``by``
    is the name of the person who broke it, if one did; ``coordinator`` says they coordinate."""
    who = None if by is None else f"{by} (coordinator)" if coordinator else by
    match how:
        case TieHow.CHOSE:
            return f"Tied; {who or 'the coordinator'} chose"
        case TieHow.COORDINATOR_VOTE:
            return f"Tied; {who or 'the coordinator'} voted for it"
        case TieHow.ADMIN_VOTE:
            return f"Tied; {who or 'an admin'} voted for it"
        case TieHow.LEAST_RECENT:
            return "Tied; least recently eaten"
        case TieHow.RANDOM:
            return "Tied; drawn at random"
    raise ValueError(how)  # pragma: no cover - the match above is exhaustive


def default_roles(
    mode: Mode,
    coverage: Coverage,
    cook_list: frozenset[int] = frozenset(),
    *,
    lead: int | None = None,
    pickup: int | None = None,
) -> dict[AssignmentRole, int]:
    """Who does each role ``mode`` needs (FR-17, #178), with ``lead`` (who cooks or orders) and
    ``pickup`` (who picks up) as chosen, and the first volunteer for whatever isn't. For pickup
    the roles go to different people by default: the first pickup volunteer picks up, and the
    first other person with **I'll order** on for the call orders; with nobody else, the pickup
    person orders too. Someone who usually orders but turned it off isn't asked, as they are for
    a delivery. A role nobody can take is left out. Going out has no roles (#57)."""
    if mode is Mode.DINE_IN:
        return {}
    if mode is not Mode.PICKUP:
        role = LEAD_ROLE[mode]
        who = lead if lead is not None else next(iter(coverage.for_role(role, cook_list)), None)
        return {role: who} if who is not None else {}
    picker = pickup if pickup is not None else next(iter(coverage.pickups), None)
    if lead is None:
        others = [m for m in coverage.order_offers if m != picker]
        lead = others[0] if others else picker
    roles: dict[AssignmentRole, int] = {}
    if lead is not None:
        roles[AssignmentRole.ORDER] = lead
    if picker is not None:
        roles[AssignmentRole.PICKUP] = picker
    return roles


def roles_unclear(mode: Mode, coverage: Coverage, cook_list: frozenset[int] = frozenset()) -> bool:
    """Whether the winning pick's roles have no clear owner (FR-61): nobody offered for the role,
    or more than one person did. For pickup, the pickup role is unclear the same way, and the
    order role when more than one person besides the pickup person has **I'll order** on (#178);
    with nobody else, the pickup person orders, which is clear. Going out has no roles (#57)."""
    if mode is Mode.DINE_IN:
        return False
    lead = coverage.volunteers(mode, LEAD_ROLE[mode], cook_list)
    if mode is not Mode.PICKUP:
        return len(lead) != 1
    if len(coverage.pickups) != 1:
        return True
    return len([m for m in lead if m != coverage.pickups[0]]) > 1


def takeout_ways(modes: Iterable[Mode]) -> tuple[Mode, ...]:
    """The ways a takeout pick can switch between during the vote (#178): pickup and delivery,
    when the place allows both; otherwise none."""
    allowed = frozenset(modes)
    return TAKEOUT_WAYS if allowed >= frozenset(TAKEOUT_WAYS) else ()


def way_unsettled(proposal: Proposal, item_modes: Iterable[Mode]) -> bool:
    """Whether the winning pick's way is still the coordinator's to choose at the decision (#178):
    its place allows pickup and delivery, and nobody chose it, as for a drawn pick nobody set
    during the vote."""
    if proposal.mode is Mode.DINE_IN:  # going out has no way to choose (#57)
        return False
    return bool(takeout_ways(item_modes)) and not proposal.mode_chosen


@dataclass(frozen=True, slots=True)
class NamedRoles:
    """Who the coordinator names for the roles as they lock a pick or break a tie (#252): the way
    (``mode``, None for the pick's), who cooks or orders (``lead``), and who picks up (``pickup``),
    each None for the first volunteer, as **Assign roles** takes them."""

    mode: Mode | None = None
    lead: int | None = None
    pickup: int | None = None


def assign_roles(
    mode: Mode, coverage: Coverage, cook_list: frozenset[int], coordinator_id: int | None
) -> dict[AssignmentRole, int]:
    """Assignments for a decision: the first volunteers take the mode's roles (``default_roles``;
    the coordinator can change them afterward), and the coordinator is assigned as coordinator."""
    assigned = default_roles(mode, coverage, cook_list)
    if coordinator_id is not None:
        assigned[AssignmentRole.COORDINATOR] = coordinator_id
    return assigned


def round_up_to_quarter(moment: datetime) -> datetime:
    """Round up to the next quarter hour; a time already on one stays put."""
    epoch = datetime(2000, 1, 1, tzinfo=moment.tzinfo)
    quarters = math.ceil((moment - epoch) / QUARTER_HOUR)
    return epoch + quarters * QUARTER_HOUR


def meal_time(
    responses: Iterable[Response], *, day: date, zone: tzinfo, default: time, not_before: datetime
) -> datetime:
    """FR-19: the latest "earliest" across participants' eat windows, rounded up to the
    quarter hour. With no eat windows, the slot's usual meal time. Never before ``not_before``
    (the decision), so a decision can't land in the past. When rounding would leave ``day``, the
    day's last minute, 23:59 local, or the decision itself if that's later (#215). So only a
    decision made after ``day`` gets a meal time off ``day``."""
    earliest = [r.eat_from for r in responses if r.is_in and r.eat_from is not None]
    wall = max(earliest) if earliest else default
    candidate = datetime.combine(day, wall, tzinfo=zone).astimezone(UTC)
    decision = not_before.astimezone(UTC)
    rounded = round_up_to_quarter(max(candidate, decision))
    ends = call_ends_at(day, zone)
    return rounded if rounded < ends else max(ends - LAST_MINUTE, decision)


# Who may do what ------------------------------------------------------------------------------


def is_coordinator(event: Event, actor: Member) -> bool:
    return event.coordinator_id is not None and event.coordinator_id == actor.id


def check_can_coordinate(person: Member) -> None:
    """Only household members coordinate (FR-10, FR-58, #227): a guest never does, however it
    would come to them."""
    if person.is_guest:
        raise EventRuleViolation(GUESTS_DONT_COORDINATE, code="guests_dont")


def check_claim_coordinator(event: Event, actor: Member, *, mine: Response | None = None) -> None:
    """Claiming puts someone in (``with_coordinating``), so a late joiner the coordinator switched
    off (``mine``) can't claim it, as they can't rejoin on their own (#76)."""
    if not actor.active:
        raise EventRuleViolation("Only active members can coordinate.", code="inactive")
    check_can_coordinate(actor)
    if event.is_offer:
        raise EventRuleViolation(NO_COORDINATOR, code="is_offer")
    if event.state not in {EventState.COLLECTING, EventState.VOTING}:
        raise EventRuleViolation("You can claim coordinating only while the call is open.", code="call_not_open")
    if event.coordinator_id is not None:
        raise EventRuleViolation(
            "Someone is already coordinating. They can hand it off to you.", code="has_coordinator"
        )
    if mine is not None and mine.taken_off:
        raise EventRuleViolation(TAKEN_OFF, code="taken_off")


COORDINATOR_NOT_IN = "It's decided, so only someone who's in can coordinate. Pick someone who's in."
COORDINATOR_TAKEN_OFF = "They're switched off for this call. Switch them back on first."


def check_coordinator_in(event: Event, response: Response | None) -> None:
    """Whoever coordinates is in (#154). Taking it on puts them in while the call is open
    (``with_coordinating``), but nobody joins once it's decided (FR-60), so then only someone
    who's in already can be handed it, or assigned it. A late joiner switched off isn't put
    back by being handed it, as they can't claim it either (``check_claim_coordinator``)."""
    if response is not None and response.taken_off:
        raise EventRuleViolation(COORDINATOR_TAKEN_OFF, code="taken_off")
    if event.state is EventState.DECIDED and (response is None or not response.is_in):
        raise EventRuleViolation(COORDINATOR_NOT_IN, code="not_in")


def with_coordinating(event: Event, current: Response | None, member_id: int, now: datetime) -> Response | None:
    """The answer of whoever takes on coordinating, by claiming it, a hand-off, or an admin
    (#154): coordinating puts them in. None when nothing changes. While answers are open
    they're in, as tapping In does. While voting a member joins late, as **I'm in (late)**
    does, so their guests and stances don't change the picks (FR-60), but their vote counts, as
    a coordinator's always has; a late joiner already in gets a counting vote too. They can
    switch it off like anyone's. Once decided nobody joins, so ``check_coordinator_in`` refuses
    anyone who isn't in."""
    voting = event.state is EventState.VOTING
    if current is not None and current.is_in:
        if voting and current.late and not current.vote_counts:
            return replace(current, vote_counts=True)
        return None
    if voting:
        return replace(with_late_join(current, member_id, now), vote_counts=True)
    return with_status(current, member_id, Status.IN, now)


def drops_coordinating(event: Event, response: Response) -> bool:
    """Whether ``response`` ends its member's coordinating (#154): the coordinator said out, was
    switched off as a late joiner, or was a maybe when answers closed. A maybe doesn't, until
    then: they may still come."""
    return event.coordinator_id == response.member_id and response.status is Status.OUT


def coordinator_seed(household_id: int, event_id: int, run: int) -> int:
    """The seed for picking a coordinator when voting starts (#179). A digest of the household,
    the call, and the run, as ``ranking.ranking_seed`` is, so the pick is the same in every
    process and on every restart, and a new run picks again."""
    digest = hashlib.sha256(f"dinnerbell coordinator {household_id} {event_id} {run}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


def coordinator_candidates(responses: Iterable[Response], members: Mapping[int, Member]) -> list[int]:
    """Whom voting can pick to coordinate (#179), by ID: active members who are in. Not guests,
    and not maybes, who are out by then (FR-9)."""
    return sorted(
        r.member_id for r in responses if r.is_in and (m := members.get(r.member_id)) is not None and m.is_member
    )


def pick_coordinator(event: Event, responses: Iterable[Response], members: Mapping[int, Member]) -> int | None:
    """Who coordinates when voting starts and nobody does (#179): one of
    ``coordinator_candidates``, chosen by ``coordinator_seed``, so the same call and run always
    pick the same member. None when someone coordinates already, or no member is in."""
    if event.coordinator_id is not None or event.is_offer:
        return None
    candidates = coordinator_candidates(responses, members)
    if not candidates:
        return None
    return candidates[coordinator_seed(event.household_id, event.id, event.run) % len(candidates)]


def check_assign_coordinator(event: Event) -> None:
    """FR-10: the admin assigns, replaces, or clears the coordinator of a posted, open call."""
    if event.is_offer:
        raise EventRuleViolation(NO_COORDINATOR, code="is_offer")
    if event.state not in OPEN_STATES - {EventState.SCHEDULED}:
        raise EventRuleViolation("This call is over.", code="call_finished")


def check_handoff(event: Event, actor: Member, target: Member) -> None:
    if event.is_offer:
        raise EventRuleViolation(NO_COORDINATOR, code="is_offer")
    if not is_coordinator(event, actor):
        raise EventRuleViolation("Only the coordinator can hand off coordinating.", code="not_coordinator")
    if event.state not in {EventState.COLLECTING, EventState.VOTING, EventState.DECIDED}:
        raise EventRuleViolation("This call is over.", code="call_finished")
    if not target.active or target.id == actor.id:
        raise EventRuleViolation("Choose another active member.", code="bad_member")
    check_can_coordinate(target)


def check_can_vote(event: Event, actor: Member, response: Response | None) -> None:
    if actor.is_guest:
        raise EventRuleViolation(GUESTS_DONT, code="guests_dont")
    if event.state is not EventState.VOTING:
        raise EventRuleViolation("Voting is closed.", code="voting_closed")
    check_not_choosing_going_out(event)
    if not actor.active or not ((response is not None and response.is_in) or is_coordinator(event, actor)):
        raise EventRuleViolation("Only people who are in can vote.", code="not_in")


def check_can_propose(event: Event, actor: Member) -> None:
    if actor.is_guest:
        raise EventRuleViolation(GUESTS_DONT, code="guests_dont")
    if event.state is not EventState.VOTING:
        raise EventRuleViolation("You can add proposals only while voting is open.", code="voting_closed")
    check_not_choosing_going_out(event)
    if not actor.active:
        raise EventRuleViolation("Only active members can add proposals.", code="inactive")


GOING_OUT_PICKS = "The household is going out, so add a place to go out to."
HOME_PICKS = "You can't choose going out here. Choose cook, pickup, or delivery."
"""For a pick on a call that isn't going out, and for a change to a decision or a finished call, even
one that went out, so it says nothing about what the household is doing."""


def check_pick_mode(event: Event, mode: Mode) -> None:
    """A call the household goes out on votes among places to eat at; any other, among ways to eat
    at home (#57)."""
    going = event.going_out is GoingOut.OUT
    if going and mode is not Mode.DINE_IN:
        raise EventRuleViolation(GOING_OUT_PICKS, code="going_out")
    if not going and mode is Mode.DINE_IN:
        raise EventRuleViolation(HOME_PICKS, code="not_going_out")


def check_proposal_room(proposals: Iterable[Proposal], actor: Member) -> None:
    """FR-13 within limits: at most ``MAX_PROPOSALS`` per call, ``MAX_ADDED_PER_MEMBER`` from one member."""
    existing = list(proposals)
    if len(existing) >= MAX_PROPOSALS:
        raise EventRuleViolation(
            f"This call already has {MAX_PROPOSALS} proposals. Vote for one of them.", code="too_many_proposals"
        )
    if sum(1 for p in existing if p.proposed_by == actor.id) >= MAX_ADDED_PER_MEMBER:
        raise EventRuleViolation(
            f"You've added {MAX_ADDED_PER_MEMBER} proposals to this call already.", code="added_enough"
        )


def check_in_to_add(mine: Response | None) -> None:
    """Once voting has started, only someone who's in can add a pick: they'll do it (#74).
    Someone who isn't joins late first (#76, ``join_late``)."""
    if mine is None or not mine.is_in:
        raise JoinLateFirst(NOT_IN_JOIN_LATE)


def with_pick_role(current: Response | None, member_id: int, mode: Mode, now: datetime, *, join: bool) -> Response:
    """The answer of whoever adds a pick in ``mode``, offering the role it needs: whoever adds a
    pick does it (#74), so it's covered (FR-17). The caller checks they can (``can_do``). It
    skips ``check_can_respond``, because a pick can be added after responses close. While
    responses are open (``join``), adding one counts you in, as offering a role does, and ends
    the turn of your usual offers (``with_usual_offers``); after that, only someone already in
    can (``check_in_to_add``)."""
    if not join:
        check_in_to_add(current)
    base = with_status(current, member_id, Status.IN, now)
    if mode is Mode.DINE_IN:  # a place to go out to needs nobody to do anything (#57)
        return base
    return replace(base, offers=base.offers | {MODE_OFFER[mode]}, usual_offers_done=True)


# Joining late (#76) -------------------------------------------------------------------------------


def check_can_join_late(event: Event, actor: Member, mine: Response | None) -> bool:
    """Whether ``actor`` may join ``event`` late: a member who's out, or never answered, while
    it's voting. A maybe the deadline turned out is out. Returns False when they're in already,
    so there's nothing to do. A guest comes only by invitation, while answers are open (#38),
    and someone the coordinator switched off stays off. Joining after the decision isn't
    offered: they ask the coordinator, or make an offer."""
    if not actor.active:
        raise EventRuleViolation("Only active members can join a call.", code="inactive")
    if actor.is_guest:
        raise EventRuleViolation(GUESTS_DONT, code="guests_dont")
    if event.is_offer:
        raise EventRuleViolation(OFFER_JOIN_INSTEAD, code="is_offer")
    if event.state is EventState.COLLECTING:
        raise EventRuleViolation("Answers are still open, so just tap In.", code="responses_open")
    if event.state is EventState.DECIDED:
        raise EventRuleViolation(LATE_TOO_LATE, code="too_late")
    if event.state is EventState.SCHEDULED:
        raise EventRuleViolation("Answers haven't opened yet.", code="not_open")
    if event.state is not EventState.VOTING:
        raise EventRuleViolation(CALL_FINISHED, code="call_finished")
    if mine is not None and mine.taken_off:
        raise EventRuleViolation(TAKEN_OFF, code="taken_off")
    return mine is None or not mine.is_in


def with_late_join(current: Response | None, member_id: int, now: datetime) -> Response:
    """``member_id``'s answer once they join late: in, marked late, with their vote not counted
    until the coordinator says so, unless answers closed early on their maybe
    (``resolve_maybes``): they answered on time, so their vote counts. Their place in line for a
    role (``coverage``) starts now, after everyone who answered on time. Details left from an
    earlier answer, such as guests, their needs, and an eat window, are cleared, so joining
    never changes the head count or meal time on its own."""
    counts = late_vote_counts(current)
    base = with_status(current, member_id, Status.IN, now)
    return replace(
        base,
        late=True,
        vote_counts=counts,
        responded_at=now,
        guests=0,
        guest_needs=frozenset(),
        eat_from=None,
        eat_until=None,
    )


def late_vote_counts(current: Response | None) -> bool:
    """Whether joining late gives ``current``'s member a vote that counts at once: they were a
    maybe that answers closing early turned out (``resolve_maybes``), so they answered on time."""
    return current is not None and current.maybe_at_deadline and current.vote_counts and not current.late


def with_late_switches(
    current: Response, *, taking_part: bool | None = None, vote_counts: bool | None = None
) -> Response:
    """A late joiner's answer after the coordinator flips a switch. Taking part off makes them
    out for this call; their role offers stay, unused, so switching it back on restores them."""
    changed = current
    if taking_part is not None:
        changed = replace(changed, status=Status.IN if taking_part else Status.OUT)
    if vote_counts is not None:
        changed = replace(changed, vote_counts=vote_counts)
    return changed


LATE_SWITCHERS = "Only the coordinator or an admin can change that."
COORDINATORS_OWN = (
    "That's the coordinator's own vote, so only they can change it. To have someone else coordinate, "
    "assign the coordinator on the web."
)


def check_can_switch_late(event: Event, actor: Member, member_id: int | None = None) -> ActingAs:
    """Who flips a late joiner's switches, taking part and vote counts (#76): the coordinator,
    or any admin, alongside them (#179). Only while voting, the only time anyone joins late. An
    admin can't flip the coordinator's own switches (``member_id``): a coordinator's vote always
    counts, and taking part off would release them (FR-10), so an admin reassigns coordinating
    instead. Returns the capacity they act in, for the audit row."""
    if not actor.active:
        raise EventRuleViolation("Only active members can change that.", code="inactive")
    if actor.is_guest:
        raise EventRuleViolation(GUESTS_DONT, code="guests_dont")
    if event.state is not EventState.VOTING:
        raise EventRuleViolation("You can change that only while voting is open.", code="voting_closed")
    if is_coordinator(event, actor):
        return ActingAs.COORDINATOR
    if actor.is_admin:
        if member_id is not None and member_id == event.coordinator_id:
            raise EventRuleViolation(COORDINATORS_OWN, code="coordinators_own")
        return ActingAs.ADMIN
    raise EventRuleViolation(LATE_SWITCHERS, code="not_coordinator")


SHUFFLERS = "Only the coordinator or an admin can shuffle the proposals."
TIE_BREAKERS = "Only the coordinator or an admin can break a tie."


def _check_picks_power(event: Event, actor: Member, *, refusal: str, closed: str) -> ActingAs:
    """Who may use a power over the picks while voting (#87): the coordinator, or any admin,
    alongside them (#179). Returns the capacity they act in, for the audit row."""
    if not actor.active:
        raise EventRuleViolation("Only active members can do that.", code="inactive")
    if actor.is_guest:
        raise EventRuleViolation(GUESTS_DONT, code="guests_dont")
    if event.is_offer:
        raise EventRuleViolation(NO_COORDINATOR, code="is_offer")
    if event.state is not EventState.VOTING:
        raise EventRuleViolation(closed, code="voting_closed")
    check_not_choosing_going_out(event)
    if is_coordinator(event, actor):
        return ActingAs.COORDINATOR
    if actor.is_admin:
        return ActingAs.ADMIN
    raise EventRuleViolation(refusal, code="not_coordinator")


NO_SHUFFLE_OUT = "The household is going out, so there's nothing to shuffle. Add a place to eat at instead."


def check_can_shuffle(event: Event, actor: Member) -> ActingAs:
    """Shuffle the picks (FR-61): the coordinator or an admin, while voting, at most
    ``MAX_SHUFFLES`` times a call. Not while the household is going out (#57)."""
    capacity = _check_picks_power(event, actor, refusal=SHUFFLERS, closed="You can shuffle only while voting is open.")
    if event.going_out is GoingOut.OUT:
        raise EventRuleViolation(NO_SHUFFLE_OUT, code="going_out")
    if event.shuffles >= MAX_SHUFFLES:
        raise EventRuleViolation(
            f"The proposals have been shuffled {MAX_SHUFFLES} times already.", code="shuffle_limit"
        )
    return capacity


def check_can_break_tie(event: Event, actor: Member) -> ActingAs:
    """Break a tie (FR-16): the coordinator or an admin, while voting."""
    return _check_picks_power(
        event, actor, refusal=TIE_BREAKERS, closed="You can break a tie only while voting is open."
    )


def check_can_choose_roles(event: Event, actor: Member) -> None:
    """Choose the winning pick's mode and who does its role (FR-61): the coordinator or an admin,
    while the call is decided. It is ``check_can_manage_decision`` for a call that hasn't been
    marked done, and that isn't going out (#57)."""
    _check_decided(event, actor)
    check_has_roles(event)


def _check_decided(event: Event, actor: Member) -> None:
    check_can_manage_decision(event, actor)
    if event.state is not EventState.DECIDED:
        raise EventRuleViolation("There's no decision to change.", code="not_decided")


def check_has_roles(event: Event) -> None:
    """A decision to go out has no roles, no way, and no place to switch to (#57): the
    coordinator owns it. Re-run the call to choose again."""
    if event.decided_mode is Mode.DINE_IN:
        raise EventRuleViolation(NO_ROLES_OUT, code="going_out")


def check_can_change_place(event: Event, actor: Member) -> ActingAs:
    """Change the place after the decision (#219, spec 5.7): the coordinator or an admin, while
    the call is decided. Returns the capacity they act in, for the audit row."""
    check_can_choose_roles(event, actor)
    return ActingAs.COORDINATOR if is_coordinator(event, actor) else ActingAs.ADMIN


def check_can_correct_place(event: Event, actor: Member) -> None:
    """Correct the place after **Mark done** (#220, spec 5.7): an admin only, as with who did what
    after the fact (#162). Not the coordinator, a guest, or an offer. Before done, it's
    ``check_can_change_place``."""
    if not actor.active:
        raise EventRuleViolation("Only active members can change the decision.", code="inactive")
    if event.is_offer:
        raise EventRuleViolation(OFFER_CHANGE, code="is_offer")
    if not actor.is_admin:
        raise EventRuleViolation("Only an admin can correct the place once the meal is done.", code="not_admin")
    if event.state is not EventState.DONE:
        raise EventRuleViolation("You can correct the place once the meal is done.", code="not_done")


WAY_SETTERS = "Only the coordinator or an admin can choose pickup or delivery."


def check_can_set_way(event: Event, actor: Member) -> None:
    """Set a takeout pick to pickup or delivery during the vote (#178): who may choose the roles
    after the decision (FR-61), the coordinator or any admin, while voting is open."""
    if not actor.active:
        raise EventRuleViolation("Only active members can change the proposals.", code="inactive")
    if event.is_offer:
        raise EventRuleViolation(OFFER_CHANGE, code="is_offer")
    if event.state is not EventState.VOTING:
        raise EventRuleViolation("You can choose pickup or delivery only while voting is open.", code="voting_closed")
    check_not_choosing_going_out(event)
    if not (is_coordinator(event, actor) or actor.is_admin):
        raise EventRuleViolation(WAY_SETTERS, code="not_coordinator")


DECISION_TIME_MOVERS = "Only the coordinator or an admin can move the decision time."


def check_can_move_decision_time(event: Event, actor: Member, *, now: datetime) -> ActingAs:
    """Move the decision time earlier or later while voting (#198, FR-6): the coordinator or any
    admin, until it has passed (``check_deadline_ahead``). Returns the capacity they act in, for
    the audit row. The admin moves either window from the web with ``call_admin.move_deadline``."""
    if not actor.active:
        raise EventRuleViolation("Only active members can move the decision time.", code="inactive")
    if event.is_offer:
        raise EventRuleViolation("An offer has no window to move. It closes at its time.", code="is_offer")
    if event.state is not EventState.VOTING or event.vote_deadline is None:
        raise EventRuleViolation("You can move the decision time only while voting is open.", code="voting_closed")
    check_deadline_ahead(event, Window.VOTE, now=now)
    if is_coordinator(event, actor):
        return ActingAs.COORDINATOR
    if actor.is_admin:
        return ActingAs.ADMIN
    raise EventRuleViolation(DECISION_TIME_MOVERS, code="not_coordinator")


WINDOW_PASSED = {
    Window.RESPOND: ("Answers have closed, so their deadline can't move.", "responses_closed"),
    Window.VOTE: ("Voting has closed, so the decision time can't move.", "voting_closed"),
}


def check_deadline_ahead(event: Event, window: Window, *, now: datetime) -> None:
    """A deadline that has passed is the scheduler's to act on. Moving it later in the gap
    before the next tick would reopen a window that has closed, so it's refused."""
    deadline = event.respond_deadline if window is Window.RESPOND else event.vote_deadline
    if deadline is not None and deadline <= now:
        message, code = WINDOW_PASSED[window]
        raise EventRuleViolation(message, code=code)


ADJUST_IS_THE_COORDINATORS = "Only the coordinator can adjust the plan here. An admin can change it on the web."


def check_can_adjust(event: Event, actor: Member) -> None:
    """**Adjust** in Slack (spec 5.7): the meal time, who does the role, and handing off, in one
    modal. Only the coordinator, while the call is decided; an admin's overrides stay on the
    web."""
    if not event.is_offer and not is_coordinator(event, actor):
        raise EventRuleViolation(ADJUST_IS_THE_COORDINATORS, code="not_coordinator")
    _check_decided(event, actor)  # going out keeps the meal time and the hand-off (#57)


def shuffle_candidates(
    proposals: Iterable[Proposal], votes: Mapping[int, Iterable[int]], suggested_item_ids: Iterable[int]
) -> list[Proposal]:
    """The picks a shuffle may redraw (FR-61): ranked ones only, never one a member added, an
    offer made, or someone suggested. With nobody having voted, every ranked pick; otherwise
    only those with no votes at all, counted or not, since a vote is somebody's choice."""
    suggested = frozenset(suggested_item_ids)
    ranked = [
        p
        for p in proposals
        if p.source is ProposalSource.SYSTEM and p.proposed_by is None and p.item_id not in suggested
    ]
    anyone_voted = any(votes.get(p.id) for p in proposals)
    return [p for p in ranked if not anyone_voted or not votes.get(p.id)]


def ranked_places(proposals: Iterable[Proposal]) -> frozenset[int]:
    """The catalog places of the ranked picks, the ones ranking drew rather than a member or an
    offer: what a shuffle records as shown (FR-61, #290). Free-text picks have no place."""
    return frozenset(
        p.item_id
        for p in proposals
        if p.item_id is not None and p.source is ProposalSource.SYSTEM and p.proposed_by is None
    )


NO_OFFERS_OUT = "Going out has no cooking, pickup, or ordering, so there's nothing to offer."


def check_can_offer_role(event: Event, actor: Member, mine: Response | None, *, invited: bool = False) -> None:
    """FR-8 and #76: role offers go with answering, while answers are open; a late joiner who's
    taking part can still offer one while voting, as part of their late answer. Not while the
    household is going out, may be (a tie), or decided to: going out has no roles (#57)."""
    if event.going_out in {GoingOut.OUT, GoingOut.TIED} or event.decided_mode is Mode.DINE_IN:
        raise EventRuleViolation(NO_OFFERS_OUT, code="going_out")
    if event.state is EventState.VOTING and mine is not None and mine.late and mine.is_in and actor.active:
        return
    check_can_respond(event, actor, invited=invited)


def counts_vote(response: Response | None) -> bool:
    """Whether a vote counts toward the tally, ties, and the decision (FR-16, #76). Votes of
    people who answered on time always count, as does the vote of a coordinator who isn't in
    (``response`` None). A late joiner's counts only while they're taking part and the
    coordinator has turned on "vote counts"; otherwise it's shown, marked as not counting."""
    return response is None or not response.late or (response.is_in and response.vote_counts)


def counted_votes(votes: Mapping[int, Iterable[int]], responses: Iterable[Response]) -> dict[int, frozenset[int]]:
    """Each proposal's voters whose votes count (``counts_vote``), by proposal ID. The one place
    the decision, its ties, and every surface's tally get their counts from."""
    by_member = {r.member_id: r for r in responses}
    return {
        proposal_id: frozenset(m for m in voters if counts_vote(by_member.get(m)))
        for proposal_id, voters in votes.items()
    }


def can_do(item: CatalogItem | None, mode: Mode, member_id: int) -> bool:
    """FR-17: whether a member can take ``mode``'s role for ``item``. Anyone can pick up or
    order; someone can cook an item when it has no cook list or they're on it. Something new
    (``item`` None) has no cook list."""
    return mode is not Mode.COOK or item is None or not item.cook_ids or member_id in item.cook_ids


def not_on_cook_list(item: CatalogItem, ask: str) -> str:
    """Why someone off ``item``'s cook list can't cook it; ``ask`` says who to ask instead."""
    return f"{item.name} has a cook list, and you're not on it. {ask}."


def check_cook_list(item: CatalogItem, mode: Mode, actor: Member, *, ask: str) -> None:
    """An offer to cook ``item`` means the offerer cooks it, so they must be able to
    (``can_do``). ``ask`` ends the refusal, such as "Ask a cook to offer it"."""
    if not can_do(item, mode, actor.id):
        raise EventRuleViolation(not_on_cook_list(item, ask), code="cook_list")


def check_can_lock(event: Event, actor: Member) -> None:
    """FR-15: the coordinator, or the admin, locks a proposal during the vote window."""
    if actor.is_guest:
        raise EventRuleViolation(GUESTS_DONT, code="guests_dont")
    if event.state is not EventState.VOTING:
        raise EventRuleViolation("Voting is closed.", code="voting_closed")
    check_not_choosing_going_out(event)
    if not actor.active or not (is_coordinator(event, actor) or actor.is_admin):
        raise EventRuleViolation("Only the coordinator or an admin can lock a proposal.", code="not_coordinator")


def check_can_manage_decision(event: Event, actor: Member) -> None:
    """Change the meal time or who does a role: the coordinator while decided, the admin also
    after the fact (spec 5.7)."""
    if not actor.active:
        raise EventRuleViolation("Only active members can change the decision.", code="inactive")
    if event.is_offer:
        raise EventRuleViolation(OFFER_CHANGE, code="is_offer")
    if actor.is_admin and event.state in {EventState.DECIDED, EventState.DONE}:
        return
    if not is_coordinator(event, actor):
        raise EventRuleViolation("Only the coordinator or an admin can change the decision.", code="not_coordinator")
    if event.state is not EventState.DECIDED:
        raise EventRuleViolation("There's no decision to change.", code="not_decided")


def check_can_mark_done(event: Event, actor: Member, response: Response | None, *, now: datetime) -> None:
    """FR-21: any member who's in marks a decided event done; so can the coordinator and admin.
    Members can only once it's meal time, so a stray tap can't end the call early; admins can
    any time, to correct the record. A guest can't (#227): the meal ends on its own."""
    if actor.is_guest:
        raise EventRuleViolation(GUESTS_DONT, code="guests_dont")
    if event.state is not EventState.DECIDED:
        raise EventRuleViolation("Only a decided meal can be marked done.", code="not_decided")
    participant = response is not None and response.is_in
    if not actor.active or not (participant or is_coordinator(event, actor) or actor.is_admin):
        raise EventRuleViolation("Only someone at the meal can mark it done.", code="not_at_meal")
    if not actor.is_admin and event.meal_time is not None and now < event.meal_time:
        raise EventRuleViolation("You can mark the meal done once it's meal time.", code="too_early")


class ActingAs(StrEnum):
    """The capacity someone acts in, for the audit row of a call-off or a close: the narrowest
    that allows it."""

    COORDINATOR = "coordinator"
    STARTER = "starter"
    ADMIN = "admin"


STARTER_STATES = frozenset({EventState.SCHEDULED, EventState.COLLECTING, EventState.VOTING})
"""While the member who started a call may still call it off. Once it's decided, people may be
cooking or driving, so only the coordinator or an admin can."""
CLOSABLE_STATES = frozenset({EventState.COLLECTING, EventState.VOTING})


def check_can_cancel(event: Event, actor: Member) -> ActingAs:
    """FR-56: who may call a call off. The coordinator and admins, in any open state; the
    member who started an ad-hoc call (``created_by``), until it's decided. Returns the
    narrowest capacity that allows it, so an admin who coordinates is audited as coordinator.
    Whoever made an offer may call it off until it's done, even once it has closed: they're
    the one cooking or driving."""
    if not actor.active:
        raise EventRuleViolation("Only active members can call off a call.", code="inactive")
    if actor.is_guest:
        raise EventRuleViolation(GUESTS_DONT, code="guests_dont")
    if not event.state.is_open:
        raise EventRuleViolation(CALL_FINISHED, code="call_finished")
    if event.is_offer:
        if event.created_by is not None and event.created_by == actor.id:
            return ActingAs.STARTER
        if actor.is_admin:
            return ActingAs.ADMIN
        raise EventRuleViolation("Only whoever made the offer, or an admin, can call it off.", code="not_offerer")
    if is_coordinator(event, actor):
        return ActingAs.COORDINATOR
    starter = event.created_by is not None and event.created_by == actor.id
    if starter and event.state in STARTER_STATES:
        return ActingAs.STARTER
    if actor.is_admin:
        return ActingAs.ADMIN
    if starter:
        raise EventRuleViolation(
            "It's decided now, so only the coordinator or an admin can call it off.", code="not_coordinator"
        )
    raise EventRuleViolation(
        "Only the coordinator, whoever started this call, or an admin can call it off.", code="not_allowed"
    )


def check_can_close_window(event: Event, actor: Member) -> Window:
    """FR-56: the coordinator or an admin closes the open window now: "Start the vote now"
    while collecting, "Decide now" while voting. Returns the window it closes."""
    if not actor.active:
        raise EventRuleViolation("Only active members can close a window.", code="inactive")
    if not event.state.is_open:
        raise EventRuleViolation(CALL_FINISHED, code="call_finished")
    if event.is_offer:
        raise EventRuleViolation("An offer closes at its time. Call it off instead if plans changed.", code="is_offer")
    if event.state not in CLOSABLE_STATES:
        raise EventRuleViolation("There's no open window to close.", code="no_window")
    if not (is_coordinator(event, actor) or actor.is_admin):
        raise EventRuleViolation("Only the coordinator or an admin can close it now.", code="not_coordinator")
    check_not_choosing_going_out(event)
    return Window.RESPOND if event.state is EventState.COLLECTING else Window.VOTE


def check_expected_window(event: Event, window: Window, expected: Window | None, *, now: datetime) -> None:
    """``expected`` is the window the person confirmed closing, or None when their surface
    doesn't say. ``window`` is the one open now. A confirmation that arrives after the call
    moved on, or a second one racing the first, must not close the next window, nor close
    this one again once its deadline has passed and the call is advancing."""
    if expected is None:
        return
    deadline = event.respond_deadline if window is Window.RESPOND else event.vote_deadline
    if window is not expected or (deadline is not None and deadline <= now):
        raise WindowMoved(WINDOW_MOVED)


def clean_cancel_note(text: str | None) -> str | None:
    """A call-off reason as one line of at most ``CANCEL_NOTE_MAX`` characters, or None when
    blank. Whitespace runs become one space and other control characters are dropped, keeping
    the zero-width joiner that emoji sequences use. Longer text is cut, not refused: the reason
    is optional, and refusing it would lose the call-off."""
    kept = "".join(c for c in " ".join((text or "").split()) if c == "\u200d" or not _is_control(c))
    return kept[:CANCEL_NOTE_MAX].strip() or None


def check_skip_day(day: date, today: date) -> None:
    """An admin skips a daily call from today up to ``AD_HOC_DAYS_AHEAD`` days ahead: the
    days anyone can start a call for."""
    if day < today:
        raise EventRuleViolation("You can skip today's call or a later day's.", code="bad_day")
    if day > today + timedelta(days=AD_HOC_DAYS_AHEAD):
        raise EventRuleViolation(f"You can skip a call up to {AD_HOC_DAYS_AHEAD} days ahead.", code="bad_day")


def check_ad_hoc_day(day: date, today: date) -> None:
    if day < today:
        raise EventRuleViolation("You can start a call for today or a later day.", code="bad_day")
    if day > today + timedelta(days=AD_HOC_DAYS_AHEAD):
        raise EventRuleViolation(f"You can start a call up to {AD_HOC_DAYS_AHEAD} days ahead.", code="bad_day")


def check_rerun(event: Event, today: date, *, now: datetime, too_late_after: datetime) -> None:
    """``too_late_after`` is the usual meal time plus two hours on ``today``: past it, a re-run
    of today's call would only be expired again. Offers aren't re-run: post a new one."""
    if event.is_offer:
        raise EventRuleViolation("Only a call can be re-run. Post a new offer instead.", code="is_offer")
    if event.state not in {EventState.VOTING, EventState.DECIDED, EventState.ABANDONED, EventState.CANCELLED}:
        raise EventRuleViolation(
            "Only a call that's voting, decided, abandoned, or called off can be re-run.", code="not_rerunnable"
        )
    if event.day < today:
        raise EventRuleViolation("Only today's or a later call can be re-run.", code="bad_day")
    if event.day == today and now >= too_late_after:
        raise EventRuleViolation(
            "It's too late to re-run today's call. Start one for tomorrow instead.", code="too_late"
        )


def check_restart(
    event: Event, today: date, *, now: datetime, too_late_after: datetime, any_time: bool = False
) -> None:
    """FR-56: any member starts a called-off call again, under the re-run's timing rules.
    ``any_time``, on a test instance only (#60), lifts the too-late rule."""
    if event.is_offer:
        raise EventRuleViolation("Only a call can start again. Post a new offer instead.", code="is_offer")
    if event.state is not EventState.CANCELLED:
        raise EventRuleViolation(f"There's already a {event.slot.value} call for that day.", code="call_exists")
    if event.day < today:  # pragma: no cover - start_call allows only today or later
        raise EventRuleViolation("You can start a call for today or a later day.", code="bad_day")
    if event.day == today and now >= too_late_after and not any_time:
        raise EventRuleViolation(
            f"It's too late to start today's {event.slot.value} call again. Start one for tomorrow instead.",
            code="too_late",
        )


def shifted_deadline(current: datetime, minutes: int | None, now: datetime, *, latest: datetime) -> datetime:
    """A window's new deadline: ``minutes`` later (negative is earlier), or now when None.
    Never earlier than now, so shortening past the present closes the window. Never ``latest``,
    midnight after the call's day, or later, when the call would expire unfinished: a move that
    far is refused, and one that lands in the last minute of the day stops at its start, or at
    now if that's later, so the tick gets there first."""
    if minutes is None:
        return now
    if not -MAX_DEADLINE_SHIFT_MINUTES <= minutes <= MAX_DEADLINE_SHIFT_MINUTES:
        raise EventRuleViolation(
            f"Move a deadline by at most {MAX_DEADLINE_SHIFT_MINUTES} minutes at a time.", code="bad_deadline"
        )
    moved = max(current + timedelta(minutes=minutes), now)
    if moved >= latest:
        raise EventRuleViolation("That would run past midnight, when the call ends.", code="bad_deadline")
    return min(moved, max(latest - LAST_MINUTE, now))


def check_window_change(event: Event, window: Window) -> datetime:
    """The deadline the admin, or the coordinator while voting, may move right now, or
    EventRuleViolation. An offer has no windows: it closes at its time."""
    if event.is_offer:
        raise EventRuleViolation("An offer has no window to move. It closes at its time.", code="is_offer")
    if window is Window.RESPOND and event.state is EventState.COLLECTING:
        return event.respond_deadline
    if window is Window.VOTE and event.state is EventState.VOTING and event.vote_deadline is not None:
        return event.vote_deadline
    raise EventRuleViolation("That window isn't open.", code="no_window")


def posted_before_its_day(event: Event, zone: tzinfo) -> bool:
    """Whether ``event`` was posted before its day (issue #59). Only posting early opens a call
    before its day, and ``opens_at`` records when responses opened, so it stays true through
    voting, a decision, a call-off, and a re-run or restart, which keep it posted
    (``lifecycle.reopen``). A scheduled call hasn't been posted at all."""
    return event.state is not EventState.SCHEDULED and event.opens_at.astimezone(zone).date() < event.day


def restarts_scheduled(event: Event, today: date, zone: tzinfo) -> bool:
    """Whether ``event``, started again, waits for its day's call time instead of opening now: a
    later day's call that was never posted early (FR-3, issue #59)."""
    return event.day > today and not posted_before_its_day(event, zone)


def check_can_post_now(event: Event, actor: Member, *, now: datetime) -> bool:
    """Issue #59: any active member, who could start the call, posts a scheduled call now,
    such as tomorrow's lunch the evening before. Returns whether there's anything to post: a
    call that's posted already stays as it is. A finished call, or a scheduled one whose
    response window has passed (the scheduler expires it instead, FR-2), is refused."""
    if not actor.active:
        raise EventRuleViolation("Only active members can post a call.", code="inactive")
    if actor.is_guest:
        raise EventRuleViolation(GUESTS_DONT, code="guests_dont")
    if event.is_offer:
        raise EventRuleViolation("An offer is posted as soon as it's made.", code="is_offer")
    if not event.state.is_open:
        raise EventRuleViolation(CALL_FINISHED, code="call_finished")
    if event.state is not EventState.SCHEDULED:
        return False
    if now >= event.respond_deadline:
        raise EventRuleViolation("It's too late to post this call.", code="too_late")
    return True


# Scheduler steps -------------------------------------------------------------------------------


class Step(StrEnum):
    EXPIRE = "expire"
    OPEN = "open"
    REMIND = "remind"
    CLOSE_RESPONSES = "close_responses"
    CLOSE_VOTING = "close_voting"
    ASSIGN_ROLES = "assign_roles"
    """The coordinator didn't choose the roles in time: the automatic assignment stands (#87)."""
    SETTLE_GOING_OUT = "settle_going_out"
    """Nobody chose stay in or go out after a tie in time: the household goes out (#57)."""
    MARK_DONE = "mark_done"


UNDECIDED = frozenset({EventState.SCHEDULED, EventState.COLLECTING, EventState.VOTING})


def stale_after(event: Event, *, usual_meal: time, zone: tzinfo) -> datetime:
    """When an undecided call is too old to finish: the later of the slot's usual meal time
    plus two hours and the call's own vote deadline plus two hours, but never past midnight
    after its day. A late ad-hoc call keeps its evening; a call nobody could reach after a long
    outage doesn't decide dinner at 22:00 or on Saturday."""
    usual = datetime.combine(event.day, usual_meal, tzinfo=zone).astimezone(UTC) + DONE_AFTER_MEAL
    return min(call_ends_at(event.day, zone), max(usual, decision_deadline(event) + DONE_AFTER_MEAL))


def call_ends_at(day: date, zone: tzinfo) -> datetime:
    """Midnight after ``day`` in ``zone``. A call for ``day`` that's still undecided is stale by
    then (``stale_after``), so no deadline of it runs past it."""
    return datetime.combine(day + timedelta(days=1), time(0), tzinfo=zone).astimezone(UTC)


def decision_deadline(event: Event) -> datetime:
    """The call's decision time: the vote deadline, once there is one, or else the response
    deadline plus the call's time to vote. Answers that close early keep it (``voting_closes``),
    so only the coordinator or an admin ends voting sooner (FR-56)."""
    return event.vote_deadline or event.respond_deadline + timedelta(minutes=event.vote_minutes)


def voting_closes(event: Event, kept: datetime, zone: tzinfo) -> datetime:
    """When voting closes, once answers close: ``kept``, the decision time from before they
    closed (``decision_deadline``), so answers closing early, whether everyone answered or by
    Close now, never decide the call sooner (FR-56). A ``kept`` of midnight or later is too late
    to decide on the call's day (``stale_after``), so voting gets its usual time from the close
    (``event.respond_deadline``) instead, or, for a call posted early whose answers closed before
    its day, runs until that day's last minute, so it isn't decided the day before. Either way it
    stops at the day's last minute, so the call decides rather than expiring at midnight (#215).
    Answers that close later than that minute decide at once."""
    ends = call_ends_at(event.day, zone)
    last = ends - LAST_MINUTE
    if kept < ends:
        return min(kept, last)
    if event.respond_deadline.astimezone(zone).date() < event.day:
        return last
    return min(event.respond_deadline + timedelta(minutes=event.vote_minutes), last)


def closes_early(
    event: Event,
    now: datetime,
    responses: Iterable[Response],
    active_member_ids: Iterable[int],
    coverage: Coverage,
    guest_ids: Iterable[int] = (),
    *,
    nominated: bool = False,
) -> bool:
    """FR-56: whether a collecting call's responses close before the deadline.

    Every active member must have answered in this run (an answer kept from before a re-run or
    restart doesn't count): in, out, or maybe, since closing turns maybes out. With fewer than
    two in and anyone a maybe, it waits for the deadline: only outs end a call early. With
    nobody in, it closes at once and ends on-your-own. With anyone in, it waits until no
    response has changed for ``EARLY_CLOSE_QUIET``, so tapping In first and inviting a guest or
    adding an offer next is never cut short; with two or more eating, someone must also be able
    to cook, pick up, or order (``coverage``). Otherwise the call waits for its deadline, or for Close now.

    ``active_member_ids`` are the household's members and admins, whom the call waits for;
    ``guest_ids`` are the guests invited to it (#38). Nobody waits for a guest, but a guest's
    answer counts like anyone's toward who's in, the head count, and the quiet spell.

    ``nominated`` is whether the call has a live nomination (#57): only then does everyone who's
    in answering Go out cover the call without a role.
    """
    at = early_close_at(event, responses, active_member_ids, coverage, guest_ids, nominated=nominated)
    return at is not None and now >= at


def early_close_at(
    event: Event,
    responses: Iterable[Response],
    active_member_ids: Iterable[int],
    coverage: Coverage,
    guest_ids: Iterable[int] = (),
    *,
    nominated: bool = False,
) -> datetime | None:
    """When ``closes_early`` turns true for these responses, or None if it doesn't: at the last
    change when nobody is in, after ``EARLY_CLOSE_QUIET`` when anyone is. When only someone's
    **I can usually** > **Order** covers the call, a change to their settings counts as a change
    too: Preferences saves each tap, so a stray one has the quiet spell to be taken back before
    it opens the vote and messages everyone."""
    active = frozenset(active_member_ids)
    counted = active | frozenset(guest_ids)
    this_run = [
        r for r in responses if r.member_id in counted and r.updated_at is not None and r.updated_at >= event.opens_at
    ]
    answered = {r.member_id for r in this_run} & active
    if not active or answered != active:
        return None
    if head_count(this_run) < MIN_HEAD_COUNT and any(r.status is Status.MAYBE for r in this_run):
        return None  # only outs end a call early: a maybe might still make it two
    last_change = max(r.updated_at for r in this_run if r.updated_at is not None)
    if not any(r.is_in for r in this_run):
        return last_change
    # Everyone who's in would go out (#57): going out needs nobody to cook, pick up, or order,
    # as long as there's somewhere to go. With no live nomination, I'll go out covers nothing.
    everyone_out = nominated and all(r.going_out for r in this_run if r.is_in)
    if head_count(this_run) < MIN_HEAD_COUNT or everyone_out:
        return last_change + EARLY_CLOSE_QUIET
    if not (coverage.cooks or coverage.pickups or coverage.orderers):
        return None
    return max(last_change, coverage.usual_since or last_change) + EARLY_CLOSE_QUIET


def _step_times(
    event: Event,
    *,
    stale_after: datetime,
    responses: Iterable[Response],
    active_member_ids: Iterable[int],
    coverage: Coverage | None,
    guest_ids: Iterable[int],
    nominated: bool,
) -> list[tuple[datetime, Step]]:
    """Every step ``event`` can owe, with the time it falls due, in priority order:
    ``due_step`` takes the first one due, and ``owed_since`` the earliest time."""
    if event.is_offer:
        # An offer has no reminder and no early close: it takes people until its time (FR-4),
        # then it's on, and done two hours after. Its plan was set when it was posted, so after
        # downtime it catches up to done instead of expiring like an undecided call.
        if event.state is EventState.COLLECTING:
            return [(event.respond_deadline, Step.CLOSE_RESPONSES)]
        if event.state is EventState.DECIDED and event.meal_time is not None:
            return [(event.meal_time + DONE_AFTER_MEAL, Step.MARK_DONE)]
        return []
    times: list[tuple[datetime, Step]] = []
    if event.state in UNDECIDED:
        times.append((stale_after, Step.EXPIRE))
    if event.state is EventState.SCHEDULED:
        times += [(event.respond_deadline, Step.EXPIRE), (event.opens_at, Step.OPEN)]
    if event.state is EventState.COLLECTING:
        times.append((event.respond_deadline, Step.CLOSE_RESPONSES))
        early = early_close_at(
            event, responses, active_member_ids, coverage or Coverage(), guest_ids, nominated=nominated
        )
        if early is not None:
            times.append((early, Step.CLOSE_RESPONSES))
        if event.reminder_sent_at is None:
            times.append((event.remind_at, Step.REMIND))
    if (settles := event.going_out_settles_at) is not None:
        # The tie comes first: voting can't close until the household knows where it's eating.
        times.append((settles, Step.SETTLE_GOING_OUT))
    if event.state is EventState.VOTING and event.vote_deadline is not None:
        times.append((event.vote_deadline, Step.CLOSE_VOTING))
    if event.state is EventState.DECIDED:
        if event.roles_due_at is not None:
            times.append((event.roles_due_at, Step.ASSIGN_ROLES))
        if event.meal_time is not None:
            times.append((event.meal_time + DONE_AFTER_MEAL, Step.MARK_DONE))
    return times


def due_step(
    event: Event,
    now: datetime,
    *,
    stale_after: datetime,
    responses: Iterable[Response] = (),
    active_member_ids: Iterable[int] = (),
    coverage: Coverage | None = None,
    guest_ids: Iterable[int] = (),
    nominated: bool = False,
) -> Step | None:
    """The next thing the scheduler owes ``event`` at ``now``, if anything.

    After downtime, calling this repeatedly walks an event through every missed step. A
    reminder whose deadline has already passed is skipped: it would only arrive too late. An
    undecided call past ``stale_after``, or a scheduled call whose response window already
    passed, expires instead of being caught up (FR-2). Responses close early by
    ``closes_early``, given the call's responses, the household's active members, and the
    responses' coverage; with none passed, they close at the deadline.
    """
    times = _step_times(
        event,
        stale_after=stale_after,
        responses=responses,
        active_member_ids=active_member_ids,
        coverage=coverage,
        guest_ids=guest_ids,
        nominated=nominated,
    )
    return next((step for at, step in times if now >= at), None)


STUCK_AFTER = timedelta(hours=1)
"""A call that has owed the scheduler a step for longer than this is stuck (#142)."""


def owed_since(
    event: Event,
    *,
    stale_after: datetime,
    responses: Iterable[Response] = (),
    active_member_ids: Iterable[int] = (),
    coverage: Coverage | None = None,
    guest_ids: Iterable[int] = (),
    nominated: bool = False,
) -> datetime | None:
    """When ``event``, as stored, started owing the scheduler a step: the earliest moment at
    which ``due_step``, given the same arguments, returns one. None if it never will, such as
    for a finished call."""
    times = _step_times(
        event,
        stale_after=stale_after,
        responses=responses,
        active_member_ids=active_member_ids,
        coverage=coverage,
        guest_ids=guest_ids,
        nominated=nominated,
    )
    return min((at for at, _ in times), default=None)


def stuck_for(owed: datetime | None, now: datetime, *, running_since: datetime) -> timedelta | None:
    """How long a call that has owed a step since ``owed`` has been stuck at ``now``, or None if
    it isn't stuck: it has waited no longer than ``STUCK_AFTER``.

    The wait counts from ``running_since``, when the scheduler started, at the earliest: a step
    that fell due while Dinnerbell was down is caught up on the first tick, so it isn't stuck.
    """
    if owed is None:
        return None
    waited = now - max(owed, running_since)
    return waited if waited > STUCK_AFTER else None


def should_open_today(
    *, enabled: bool, opens_at: datetime, respond_deadline: datetime, now: datetime, exists: bool
) -> bool:
    """FR-2: open the standing call once its time has come, unless it already exists. A call
    whose response window already closed (the server was down all afternoon) is skipped rather
    than opened only to be abandoned at once."""
    return enabled and not exists and opens_at <= now < respond_deadline
