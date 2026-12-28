# SPDX-License-Identifier: AGPL-3.0-or-later
"""Notifications: what happened, as typed domain data, for a channel adapter to deliver
(spec sections 9 and 13.4, FR-33, FR-34). docs/channels.md is the adapter's contract.

Each notification carries IDs, names, times, items, and links as paths; nothing here knows
about Slack. Services write notifications to the outbox in the same transaction as the change
they describe. Three keys steer delivery:

- ``idempotency_key``: unique per household; writing the same key twice stores it once.
- ``message_key``: names a message that later notifications edit in place. A post with a
  ``message_key`` creates it; an update (``is_update``) edits it. Undelivered updates to the
  same message coalesce: only the latest state is sent.
- ``thread_key``: the ``message_key`` of the message to thread a post under.
"""

from __future__ import annotations

import types
from dataclasses import MISSING, dataclass, fields, is_dataclass
from datetime import date, datetime, time
from enum import Enum
from typing import Any, ClassVar, Protocol, Union, get_args, get_origin, get_type_hints

from dinnerbell.domain.catalog import ItemKind, Mode
from dinnerbell.domain.events import (
    AssignmentRole,
    EndReason,
    EventKind,
    EventState,
    GoingOut,
    ProposalSource,
    RoleOffer,
    Status,
)
from dinnerbell.domain.meals import Slot
from dinnerbell.domain.offers import spare_word

# Building blocks ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PersonInfo:
    id: int
    name: str


@dataclass(frozen=True, slots=True)
class PlanInfo:
    """The result of a decided call: what, how, and when. The call message names it."""

    item: str
    mode: Mode
    meal_time: datetime


@dataclass(frozen=True, slots=True)
class EventInfo:
    """The event a notification is about. ``path`` is the event page, relative to the base
    URL (FR-37). Times are UTC; ``timezone`` is the household's, for display."""

    id: int
    household_id: int
    slot: Slot
    day: date
    state: EventState
    run: int
    path: str
    timezone: str
    respond_deadline: datetime
    vote_deadline: datetime | None = None
    coordinator: PersonInfo | None = None
    end_reason: EndReason | None = None
    ended_by: PersonInfo | None = None
    """Who called the call off (FR-56), when it's cancelled."""
    end_note: str | None = None
    """The reason they gave, if any."""
    early: bool = False
    """Posted before its day (issue #59), so messages say which day its deadline is on."""
    kind: EventKind = EventKind.CALL
    """A call or an offer (FR-4)."""
    plan: PlanInfo | None = None
    """The result, once a call is decided, so the call message can name it."""
    shuffle_note: str | None = None
    """The picks message's context line after the coordinator shuffled them (#87), plain words."""
    going_out_note: str | None = None
    """Why the household is eating at home when more would go out (#57): no nominated place
    fits everyone who's in. Plain words, for the call's page and its picks message."""
    replaced: bool = False
    """An admin re-ran the call from voting or decided (FR-6), so this run's messages are
    replaced by the next run's: they say so, with no buttons, and an ``AssignmentCancelled``
    says the role is off because the call starts over."""
    going_out: GoingOut | None = None
    """What the answers said about going out (#57), once they closed on a call with nominations:
    the household goes out (the picks are places to eat at), stays in, or tied while the
    coordinator or an admin chooses."""
    going_out_due_at: datetime | None = None
    """While tied on going out, when the time to choose is up and the household goes out
    (``Event.going_out_settles_at``)."""

    @property
    def key(self) -> str:
        return f"event:{self.id}:run{self.run}"


@dataclass(frozen=True, slots=True)
class NominationInfo:
    """A place someone nominated to go out to (#57), while its nominator is in: a catalog
    restaurant's name, a place by name, or "Let Dinnerbell pick"."""

    id: int
    place: str
    by: PersonInfo
    dinnerbell_picks: bool = False


@dataclass(frozen=True, slots=True)
class ItemInfo:
    """A catalog item, or a free-text proposal (``id`` None) not yet in the catalog."""

    id: int | None
    name: str
    kind: ItemKind
    url: str | None = None
    order_url: str | None = None
    cuisines: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RosterEntry:
    member: PersonInfo
    status: Status
    guests: int = 0
    guest_needs: tuple[str, ...] = ()
    eat_from: time | None = None
    eat_until: time | None = None
    offers: tuple[RoleOffer, ...] = ()
    suggestions: tuple[str, ...] = ()
    note: str | None = None
    late: bool = False
    """They joined while voting (#76). Out (``status``) means the coordinator switched them off."""
    vote_counts: bool = False
    """A late joiner whose votes the coordinator counts."""
    away_until: date | None = None
    """Out because they're away (FR-63), until this day: show it, such as "away until Nov 12"."""
    going_out: bool = False
    """They have **I'll go out** on (#57), until the household knows whether it goes out."""


@dataclass(frozen=True, slots=True)
class ProposalInfo:
    id: int
    rank: int
    item: ItemInfo
    mode: Mode
    reasons: tuple[str, ...]
    source: ProposalSource
    proposed_by: PersonInfo | None = None
    voters: tuple[PersonInfo, ...] = ()
    """Everyone who voted for it, counted or not: votes are visible (FR-14)."""
    uncounted: tuple[int, ...] = ()
    """Voters whose votes don't count: late joiners, unless the coordinator says (#76). Show
    them marked, such as "Kim (late)", and leave them out of the count."""
    warnings: tuple[str, ...] = ()
    """Why it may not suit someone who joined late (#76), ready to show. They never say who."""
    tied: bool = False
    """It shares the most votes (at least one) with another covered pick, so the coordinator can
    choose it with **Break the tie** (#87)."""
    ways: tuple[Mode, ...] = ()
    """Pickup and delivery, when its place allows both (#178): the ways the coordinator can set
    it to while voting, or choose at the decision. Empty otherwise."""
    mode_chosen: bool = False
    """The coordinator or an admin set its way (#178), so it isn't asked again."""

    @property
    def way_open(self) -> bool:
        """Its way, pickup or delivery, is still to choose (#178)."""
        return bool(self.ways) and not self.mode_chosen

    @property
    def counted(self) -> tuple[PersonInfo, ...]:
        return tuple(p for p in self.voters if p.id not in self.uncounted)

    @property
    def not_counted(self) -> tuple[PersonInfo, ...]:
        return tuple(p for p in self.voters if p.id in self.uncounted)

    @property
    def votes(self) -> int:
        """The votes that count."""
        return len(self.counted)


@dataclass(frozen=True, slots=True)
class LateJoinerInfo:
    """Someone who joined while voting (#76), with the coordinator's two switches."""

    member: PersonInfo
    taking_part: bool = True
    vote_counts: bool = False


@dataclass(frozen=True, slots=True)
class ParticipantInfo:
    member: PersonInfo
    guests: int = 0
    late: bool = False
    """They joined while voting (#76)."""


@dataclass(frozen=True, slots=True)
class AssignmentInfo:
    role: AssignmentRole
    member: PersonInfo


@dataclass(frozen=True, slots=True)
class OfferInfo:
    """An offer (FR-4): who's making or getting what, how, by when, and how many seats are left.
    ``capacity`` is the spare servings; ``taken`` counts everyone in but the offerer, guests
    included (``domain.offers.seats_taken``). Guests' dietary needs are listed so whoever
    cooks or orders can plan."""

    offerer: PersonInfo
    item: ItemInfo
    mode: Mode
    at: datetime
    capacity: int
    taken: int
    dietary_notes: tuple[str, ...] = ()

    @property
    def seats_left(self) -> int:
        return max(self.capacity - self.taken, 0)

    @property
    def full(self) -> bool:
        return self.seats_left == 0

    @property
    def spare(self) -> str:
        """What's left, such as "3 servings", or "1 seat" going out (#57)."""
        return f"{self.seats_left} {spare_word(self.mode, self.seats_left)}"


@dataclass(frozen=True, slots=True)
class DecisionInfo:
    """FR-18: what was decided, with the head count and guests' dietary needs (FR-20)."""

    proposal: ProposalInfo
    meal_time: datetime
    head_count: int
    participants: tuple[ParticipantInfo, ...]
    assignments: tuple[AssignmentInfo, ...]
    dietary_notes: tuple[str, ...] = ()
    tie_note: str | None = None
    """How a tie for the most votes was broken (FR-16), such as "Tied; least recently eaten"."""
    roles_due_at: datetime | None = None
    """While set, the coordinator is choosing the role's mode and owner, and the automatic
    assignment waits until then (#87)."""
    assign_roles: bool = False
    """Show **Assign roles**: the role has no clear owner and someone is to choose (#87)."""


# Notifications --------------------------------------------------------------------------------


class _Notification:
    """Behavior every notification shares. Subclasses are frozen dataclasses with an ``event``."""

    __slots__ = ()
    kind: ClassVar[str]
    is_update: ClassVar[bool] = False
    message_suffix: ClassVar[str | None] = None
    thread_suffix: ClassVar[str | None] = None
    needs_thread: ClassVar[bool] = False
    """A reply that means nothing without the message it threads under. When that message
    never landed, the outbox closes the row unsent instead of posting it at the top level."""

    event: EventInfo

    @property
    def idempotency_key(self) -> str:
        return f"{self.event.key}:{self.kind}"

    @property
    def message_key(self) -> str | None:
        return None if self.message_suffix is None else f"{self.event.key}:{self.message_suffix}"

    @property
    def thread_key(self) -> str | None:
        return None if self.thread_suffix is None else f"{self.event.key}:{self.thread_suffix}"

    @property
    def recipient_id(self) -> int | None:
        """The member to message directly, or None for a channel post."""
        return None

    @property
    def household_id(self) -> int:
        return self.event.household_id

    @property
    def event_id(self) -> int | None:
        """The event the notification is about, or None for one about the household."""
        return self.event.id


@dataclass(frozen=True, slots=True)
class CallOpened(_Notification):
    """Call opens: a channel post mentioning every active member (``mentions``)."""

    kind: ClassVar[str] = "call_opened"
    message_suffix: ClassVar[str | None] = "call"
    event: EventInfo
    mentions: tuple[PersonInfo, ...]
    roster: tuple[RosterEntry, ...] = ()
    waiting_on: tuple[PersonInfo, ...] = ()
    head_count: int = 0
    nominations: tuple[NominationInfo, ...] = ()
    """While answers are open, the places nominated to go out to that count now (#57)."""
    at_home: int = 0
    """While answers are open on a call with a nomination, members in on time without
    **I'll go out** on (#57); guests and late joiners don't count."""
    going_out: int = 0
    """As ``at_home``, with **I'll go out** on."""


@dataclass(frozen=True, slots=True)
class CallUpdated(_Notification):
    """The call message's new state: roster, coordinator, deadlines, or the event's state."""

    kind: ClassVar[str] = "call_updated"
    is_update: ClassVar[bool] = True
    message_suffix: ClassVar[str | None] = "call"
    event: EventInfo
    roster: tuple[RosterEntry, ...] = ()
    waiting_on: tuple[PersonInfo, ...] = ()
    head_count: int = 0
    nominations: tuple[NominationInfo, ...] = ()
    """While answers are open, the places nominated to go out to that count now (#57)."""
    at_home: int = 0
    """While answers are open on a call with a nomination, members in on time without
    **I'll go out** on (#57); guests and late joiners don't count."""
    going_out: int = 0
    """As ``at_home``, with **I'll go out** on."""


@dataclass(frozen=True, slots=True)
class ResponseReminder(_Notification):
    """Response window closing: one direct message to a member who hasn't answered (FR-11)."""

    kind: ClassVar[str] = "response_reminder"
    event: EventInfo
    member: PersonInfo
    guest: bool = False
    """The member is a guest invited to the call (#38): In and Out only."""
    going_out: bool = False
    """The call has a nomination, so **I'll go out** is beside the role offers (#57). Never for a
    guest."""

    @property
    def idempotency_key(self) -> str:
        return f"{self.event.key}:{self.kind}:member{self.member.id}"

    @property
    def recipient_id(self) -> int | None:
        return self.member.id


@dataclass(frozen=True, slots=True)
class MaybeResolved(_Notification):
    """A maybe became out at the deadline; the member is told (FR-9)."""

    kind: ClassVar[str] = "maybe_resolved"
    event: EventInfo
    member: PersonInfo

    @property
    def idempotency_key(self) -> str:
        return f"{self.event.key}:{self.kind}:member{self.member.id}"

    @property
    def recipient_id(self) -> int | None:
        return self.member.id


@dataclass(frozen=True, slots=True)
class ProposalsReady(_Notification):
    """Proposals ready: a top-level channel post (#92) with a vote button per proposal, mentioning
    everyone who's in (``participants``)."""

    kind: ClassVar[str] = "proposals_ready"
    message_suffix: ClassVar[str | None] = "proposals"
    event: EventInfo
    proposals: tuple[ProposalInfo, ...]
    head_count: int = 0
    late: tuple[LateJoinerInfo, ...] = ()
    """Who joined late (#76), for the coordinator's switches."""
    participants: tuple[PersonInfo, ...] = ()
    """Everyone who's in, guests who are Slack users and late joiners included. Empty on rows
    queued before it existed."""
    shuffles_left: int = 0
    """Shuffles the coordinator may still use, and 0 when none would change anything (#87)."""
    shuffles: int | None = None
    """Shuffles used so far, which the Shuffle button carries so a second tap is refused (#330).
    None on rows queued before it existed: their button carries no count, and isn't checked."""


@dataclass(frozen=True, slots=True)
class ProposalsUpdated(_Notification):
    """The proposals message's new state: votes, added proposals, or voting closed."""

    kind: ClassVar[str] = "proposals_updated"
    is_update: ClassVar[bool] = True
    message_suffix: ClassVar[str | None] = "proposals"
    event: EventInfo
    proposals: tuple[ProposalInfo, ...]
    head_count: int = 0
    late: tuple[LateJoinerInfo, ...] = ()
    """Who joined late (#76), for the coordinator's switches."""
    participants: tuple[PersonInfo, ...] = ()
    """As on ``ProposalsReady``: an edit pings nobody, but it keeps the mentions in the text."""
    shuffles_left: int = 0
    """As on ``ProposalsReady``."""
    shuffles: int | None = None
    """As on ``ProposalsReady``."""


@dataclass(frozen=True, slots=True)
class DecisionMade(_Notification):
    """Decision made: a top-level channel post (#92) mentioning everyone who's in
    (``decision.participants``). ``locked_by`` is who locked it (FR-15), or None when the vote
    decided."""

    kind: ClassVar[str] = "decision_made"
    message_suffix: ClassVar[str | None] = "decision"
    event: EventInfo
    decision: DecisionInfo
    locked_by: PersonInfo | None = None


@dataclass(frozen=True, slots=True)
class DecisionUpdated(_Notification):
    """The decision message's new state: meal time, assignments, or done. ``locked_by`` is who
    locked it, as on ``DecisionMade``, so every edit can still say so."""

    kind: ClassVar[str] = "decision_updated"
    is_update: ClassVar[bool] = True
    message_suffix: ClassVar[str | None] = "decision"
    event: EventInfo
    decision: DecisionInfo
    locked_by: PersonInfo | None = None


@dataclass(frozen=True, slots=True)
class AssignmentMade(_Notification):
    """Assignment: one direct message to an assignee listing all their ``roles`` (FR-20), such
    as cooking and coordinating. ``assignment_id`` is the assignment that prompted it: at the
    decision, the member's first; later, the new one. The key names the member and that
    assignment, so a retried transition stores it once and a corrected assignment messages its
    new assignee."""

    kind: ClassVar[str] = "assignment_made"
    event: EventInfo
    assignment_id: int
    member: PersonInfo
    roles: tuple[AssignmentRole, ...]
    decision: DecisionInfo
    via: PersonInfo | None = None
    """For a guest without Slack (#38), the member who invited them, who gets the message."""
    assigned_by: PersonInfo | None = None
    """The coordinator who gave them the role without their offering for it (#87)."""
    was: str | None = None
    """The old place's name, when a change of place gave them the role (#219): this is their
    only message about the change."""

    @property
    def idempotency_key(self) -> str:
        return f"{self.event.key}:{self.kind}:member{self.member.id}:{self.assignment_id}"

    @property
    def recipient_id(self) -> int | None:
        return self.via.id if self.via is not None else self.member.id


@dataclass(frozen=True, slots=True)
class RolesToChoose(_Notification):
    """The decision left the role without a clear owner (#87): one direct message to the
    coordinator, who may switch the pick's mode and assign it until ``due_at``, when the
    automatic assignment stands."""

    kind: ClassVar[str] = "roles_to_choose"
    event: EventInfo
    member: PersonInfo
    decision: DecisionInfo
    due_at: datetime

    @property
    def idempotency_key(self) -> str:
        return f"{self.event.key}:{self.kind}:member{self.member.id}"

    @property
    def recipient_id(self) -> int | None:
        return self.member.id


@dataclass(frozen=True, slots=True)
class PicksShuffled(_Notification):
    """The coordinator shuffled the picks (#87): a short note threaded under the call message,
    naming them in plain words and mentioning no one. ``count`` keeps each shuffle its own row."""

    kind: ClassVar[str] = "picks_shuffled"
    thread_suffix: ClassVar[str | None] = "call"
    event: EventInfo
    by: PersonInfo
    replaced: int
    count: int
    participants: tuple[PersonInfo, ...] = ()
    """Everyone who's in, for the web app's push (spec 6.15). Empty on rows queued before it
    existed, which then push to no one."""

    @property
    def idempotency_key(self) -> str:
        return f"{self.event.key}:{self.kind}:{self.count}"


@dataclass(frozen=True, slots=True)
class CallAbandoned(_Notification):
    """Abandoned: the on-your-own channel post (spec 5.4)."""

    kind: ClassVar[str] = "call_abandoned"
    event: EventInfo
    reason: EndReason
    head_count: int = 0
    needs_unmet: bool = False
    """Nothing fit, and it was the dietary needs that ruled out what else would have: say so,
    without saying whose (#38)."""
    audience: tuple[PersonInfo, ...] = ()
    """The active members who were in or maybe, maybes the deadline turned out included: whom
    its push goes to (spec 6.15). Empty on rows queued before it existed."""
    catalog_empty: bool = False
    """The catalog had nothing active, so there was nothing to propose: say so (#517). False on
    rows queued before it existed."""


@dataclass(frozen=True, slots=True)
class EventCancelled(_Notification):
    """Called off (FR-56): a reply threaded under the call message. ``audience`` is who to
    mention: everyone who was in or maybe, plus the coordinator. ``participants`` (who was in)
    predates it. A call that was never posted sends none, and the outbox drops one whose call
    message never landed (``needs_thread``)."""

    kind: ClassVar[str] = "event_cancelled"
    thread_suffix: ClassVar[str | None] = "call"
    needs_thread: ClassVar[bool] = True
    event: EventInfo
    participants: tuple[PersonInfo, ...] = ()
    cancelled_by: PersonInfo | None = None
    note: str | None = None
    audience: tuple[PersonInfo, ...] | None = None
    """None only on rows queued before it existed; mention ``participants`` for those."""


@dataclass(frozen=True, slots=True)
class AssignmentCancelled(_Notification):
    """A decided call was called off, or an admin re-ran it (``event.replaced``): one direct
    message to each member assigned to cook, pick up, or order, so nobody shops or drives for
    nothing. ``roles`` are theirs. ``cancelled_by`` is who called it off or re-ran it."""

    kind: ClassVar[str] = "assignment_cancelled"
    event: EventInfo
    member: PersonInfo
    roles: tuple[AssignmentRole, ...]
    decision: DecisionInfo
    cancelled_by: PersonInfo | None = None
    note: str | None = None
    via: PersonInfo | None = None
    """For a guest without Slack (#38), the member who invited them, who gets the message."""

    @property
    def idempotency_key(self) -> str:
        return f"{self.event.key}:{self.kind}:member{self.member.id}"

    @property
    def recipient_id(self) -> int | None:
        return self.via.id if self.via is not None else self.member.id


@dataclass(frozen=True, slots=True)
class StartedCallCancelled(_Notification):
    """Someone else called off a call ``member`` started before it was ever posted, so there's
    no thread to reply in: one direct message to the starter instead."""

    kind: ClassVar[str] = "started_call_cancelled"
    event: EventInfo
    member: PersonInfo
    cancelled_by: PersonInfo
    note: str | None = None

    @property
    def idempotency_key(self) -> str:
        return f"{self.event.key}:{self.kind}:member{self.member.id}"

    @property
    def recipient_id(self) -> int | None:
        return self.member.id


@dataclass(frozen=True, slots=True)
class SlotScheduleInfo:
    """A slot's standing schedule (FR-1), as a schedule change shows it. Times are wall-clock
    times in the household time zone."""

    enabled: bool
    call_time: time
    response_minutes: int
    vote_minutes: int
    reminder_minutes: int
    meal_time: time
    modes: tuple[Mode, ...]


@dataclass(frozen=True, slots=True)
class ScheduleChanged:
    """A member changed a slot's standing schedule (FR-44): a channel post naming them, with
    what changed. It's about the household, not an event, so it has no ``event``; the outbox
    stores it with no event ID, and it holds back nothing. ``starts_on`` is the first day whose
    call follows the new schedule. ``kept_today_at`` is set when today's call keeps the old
    call time because the new one would have skipped it. ``change_id`` makes each change its
    own post, and matches the change's audit row."""

    kind: ClassVar[str] = "schedule_changed"
    is_update: ClassVar[bool] = False
    needs_thread: ClassVar[bool] = False
    household_id: int
    change_id: str
    slot: Slot
    changed_by: PersonInfo
    before: SlotScheduleInfo
    after: SlotScheduleInfo
    starts_on: date
    path: str
    kept_today_at: time | None = None

    @property
    def idempotency_key(self) -> str:
        return f"schedule:{self.slot.value}:{self.change_id}"

    @property
    def message_key(self) -> str | None:
        return None

    @property
    def thread_key(self) -> str | None:
        return None

    @property
    def recipient_id(self) -> int | None:
        return None

    @property
    def event_id(self) -> int | None:
        return None


@dataclass(frozen=True, slots=True)
class CallDiscarded(_Notification):
    """An admin discarded the call on a test instance (#60): one of its messages, the one whose
    ``message_key`` is ``target``, now says so. ``event`` is the call as it was; it's gone, so
    the outbox row refers to no event."""

    kind: ClassVar[str] = "call_discarded"
    is_update: ClassVar[bool] = True
    event: EventInfo
    target: str

    @property
    def idempotency_key(self) -> str:
        return f"{self.target}:{self.kind}"

    @property
    def message_key(self) -> str | None:
        return self.target

    @property
    def event_id(self) -> int | None:
        """None: the call is gone, so the outbox row refers to no event (as ``ScheduleChanged``)."""
        return None


@dataclass(frozen=True, slots=True)
class FeedbackReminder(_Notification):
    """Feedback reminder (FR-48): one direct message per done meal to a member who ate it and
    turned the reminder on. ``item`` names what they ate, and ``closes`` is the last day they
    can give feedback, in the household's time zone."""

    kind: ClassVar[str] = "feedback_reminder"
    event: EventInfo
    member: PersonInfo
    item: str
    closes: date

    @property
    def idempotency_key(self) -> str:
        return f"{self.event.key}:{self.kind}:member{self.member.id}"

    @property
    def recipient_id(self) -> int | None:
        return self.member.id


@dataclass(frozen=True, slots=True)
class OfferPosted(_Notification):
    """Offer posted (FR-4): a channel post with the offer, its roster, and join buttons. Its
    message is the event's only one, so it shares the call message's key (``…:call``): a
    call-off threads under it, and a discard on a test instance edits it."""

    kind: ClassVar[str] = "offer_posted"
    message_suffix: ClassVar[str | None] = "call"
    event: EventInfo
    offer: OfferInfo
    roster: tuple[RosterEntry, ...] = ()
    head_count: int = 0
    audience: tuple[PersonInfo, ...] = ()
    """The active members it's offered to: everyone but the offerer and those away that day,
    whom its push goes to (spec 6.15). Empty on rows queued before it existed."""


@dataclass(frozen=True, slots=True)
class OfferUpdated(_Notification):
    """The offer message's new state: who joined, seats left, closed, done, or called off."""

    kind: ClassVar[str] = "offer_updated"
    is_update: ClassVar[bool] = True
    message_suffix: ClassVar[str | None] = "call"
    event: EventInfo
    offer: OfferInfo
    roster: tuple[RosterEntry, ...] = ()
    head_count: int = 0


@dataclass(frozen=True, slots=True)
class OfferFull(_Notification):
    """Offer full: one direct message to whoever made it, once per offer, when the last seat goes."""

    kind: ClassVar[str] = "offer_full"
    event: EventInfo
    member: PersonInfo
    offer: OfferInfo

    @property
    def recipient_id(self) -> int | None:
        return self.member.id


@dataclass(frozen=True, slots=True)
class LateJoinChanged(_Notification):
    """The coordinator (``by``) switched a late joiner's taking part off or back on (#76): one
    direct message to ``member``. ``changed_at`` keeps each change its own row."""

    kind: ClassVar[str] = "late_join_changed"
    event: EventInfo
    member: PersonInfo
    taking_part: bool
    by: PersonInfo
    changed_at: datetime

    @property
    def idempotency_key(self) -> str:
        stamp = int(self.changed_at.timestamp() * 1_000_000)
        return f"{self.event.key}:{self.kind}:member{self.member.id}:{stamp}"

    @property
    def recipient_id(self) -> int | None:
        return self.member.id


@dataclass(frozen=True, slots=True)
class CoordinatingGiven(_Notification):
    """Someone (``by``) handed ``member`` coordinating, or an admin assigned it, before the
    decision, and that put them in (#154): one direct message, so being in isn't a surprise.
    ``at`` keeps each hand-off its own row."""

    kind: ClassVar[str] = "coordinating_given"
    event: EventInfo
    member: PersonInfo
    by: PersonInfo
    at: datetime
    late: bool = False
    """They joined late, as voting had started."""

    @property
    def idempotency_key(self) -> str:
        stamp = int(self.at.timestamp() * 1_000_000)
        return f"{self.event.key}:{self.kind}:member{self.member.id}:{stamp}"

    @property
    def recipient_id(self) -> int | None:
        return self.member.id


@dataclass(frozen=True, slots=True)
class CoordinatorPicked(_Notification):
    """Voting started with nobody coordinating, so Dinnerbell picked ``member``, who was in, at
    random (#179): one direct message a run, saying what a coordinator can do and how to hand
    it off. It reads right before or after the decision. Never sent to a guest."""

    kind: ClassVar[str] = "coordinator_picked"
    event: EventInfo
    member: PersonInfo
    choose_minutes: int = 15
    """How long they have to choose who does the role when the decision leaves it unclear
    (FR-61), the household's setting."""

    @property
    def idempotency_key(self) -> str:
        return f"{self.event.key}:{self.kind}:member{self.member.id}"

    @property
    def recipient_id(self) -> int | None:
        return self.member.id


@dataclass(frozen=True, slots=True)
class GoingOutNominated(_Notification):
    """Someone nominated a place to go out to (#57), and no other is live: one direct message to
    each member who's in without **I'll go out**, so they can turn it on. ``place`` is the
    place's name, or "Let Dinnerbell pick". ``back_at`` is when the nomination came back into
    play, its nominator in again, and keeps each return its own row; None when it's new."""

    kind: ClassVar[str] = "going_out_nominated"
    event: EventInfo
    member: PersonInfo
    by: PersonInfo
    place: str
    nomination_id: int
    back_at: datetime | None = None

    @property
    def idempotency_key(self) -> str:
        key = f"{self.event.key}:{self.kind}:{self.nomination_id}:member{self.member.id}"
        return key if self.back_at is None else f"{key}:{int(self.back_at.timestamp() * 1_000_000)}"

    @property
    def recipient_id(self) -> int | None:
        return self.member.id


@dataclass(frozen=True, slots=True)
class GoingOutNoPlace(_Notification):
    """More would go out, but no nominated place fits everyone who's in (#57): one direct
    message to each member who's in with **I'll go out** on, saying the household eats at home and why."""

    kind: ClassVar[str] = "going_out_no_place"
    event: EventInfo
    member: PersonInfo

    @property
    def idempotency_key(self) -> str:
        return f"{self.event.key}:{self.kind}:member{self.member.id}"

    @property
    def recipient_id(self) -> int | None:
        return self.member.id


@dataclass(frozen=True, slots=True)
class GoingOutAtHome(_Notification):
    """The call's last live nomination went, taken back or by its nominator answering Out or
    Maybe, or none was live when answers closed (#57): one direct message to each member who's
    in and whose **I'll go out** turned off. ``open`` is whether answers are still open, so
    they can nominate a place themselves. ``at`` keeps each time its own row."""

    kind: ClassVar[str] = "going_out_at_home"
    event: EventInfo
    member: PersonInfo
    at: datetime
    open: bool = True

    @property
    def idempotency_key(self) -> str:
        stamp = int(self.at.timestamp() * 1_000_000)
        return f"{self.event.key}:{self.kind}:member{self.member.id}:{stamp}"

    @property
    def recipient_id(self) -> int | None:
        return self.member.id


@dataclass(frozen=True, slots=True)
class GoingOutToChoose(_Notification):
    """The answers tied on going out (#57): one direct message to the coordinator, who chooses
    stay in or go out by ``due_at``. Otherwise the household goes out. ``picked`` is whether
    Dinnerbell picked them at random when answers closed: this says so, in place of a
    ``CoordinatorPicked``."""

    kind: ClassVar[str] = "going_out_to_choose"
    event: EventInfo
    member: PersonInfo
    due_at: datetime
    each_way: int
    picked: bool = False

    @property
    def idempotency_key(self) -> str:
        return f"{self.event.key}:{self.kind}:member{self.member.id}"

    @property
    def recipient_id(self) -> int | None:
        return self.member.id


@dataclass(frozen=True, slots=True)
class PlaceChanged(_Notification):
    """The coordinator, or an admin (``by``), changed the place after the decision, before the
    meal time (#219): one direct message to each person who's in and has no new role, whose
    ``AssignmentMade`` names the place instead, so nobody goes to the old one. ``was`` is the old
    place's name; ``at`` keeps each change its own row; ``ended_roles`` are the roles the new way
    took from ``member``, so they need no ``AssignmentEnded``."""

    kind: ClassVar[str] = "place_changed"
    event: EventInfo
    member: PersonInfo
    was: str
    decision: DecisionInfo
    by: PersonInfo
    at: datetime
    via: PersonInfo | None = None
    """For a guest without Slack (#38), the member who invited them, who gets the message."""
    ended_roles: tuple[AssignmentRole, ...] = ()

    @property
    def idempotency_key(self) -> str:
        stamp = int(self.at.timestamp() * 1_000_000)
        return f"{self.event.key}:{self.kind}:member{self.member.id}:{stamp}"

    @property
    def recipient_id(self) -> int | None:
        return self.via.id if self.via is not None else self.member.id


@dataclass(frozen=True, slots=True)
class MealTimeChanged(_Notification):
    """The coordinator, or an admin (``by``), changed a decided call's meal time while the meal
    was still ahead, by the old time or the new one (#439): one direct message to each person who's
    in, so nobody shows up at the old time. ``was`` is the old meal time; ``at`` keeps each change
    its own row. A newer one to the same person about the same call replaces one not sent yet."""

    kind: ClassVar[str] = "meal_time_changed"
    event: EventInfo
    member: PersonInfo
    was: datetime
    decision: DecisionInfo
    by: PersonInfo
    at: datetime
    via: PersonInfo | None = None
    """For a guest without Slack (#38), the member who invited them, who gets the message."""

    @property
    def idempotency_key(self) -> str:
        stamp = int(self.at.timestamp() * 1_000_000)
        return f"{self.event.key}:{self.kind}:member{self.member.id}:{stamp}"

    @property
    def recipient_id(self) -> int | None:
        return self.via.id if self.via is not None else self.member.id


@dataclass(frozen=True, slots=True)
class AssignmentEnded(_Notification):
    """The coordinator, or an admin (``by``), gave ``member``'s role to someone else, or switched
    the way of getting the meal, before the meal time (#154): one direct message, so nobody
    shops or drives for nothing. ``roles`` are the ones they no longer have; ``at`` keeps each
    change its own row."""

    kind: ClassVar[str] = "assignment_ended"
    event: EventInfo
    member: PersonInfo
    roles: tuple[AssignmentRole, ...]
    by: PersonInfo
    at: datetime
    via: PersonInfo | None = None
    """For a guest without Slack (#38), the member who invited them, who gets the message."""

    @property
    def idempotency_key(self) -> str:
        stamp = int(self.at.timestamp() * 1_000_000)
        return f"{self.event.key}:{self.kind}:member{self.member.id}:{stamp}"

    @property
    def recipient_id(self) -> int | None:
        return self.via.id if self.via is not None else self.member.id


@dataclass(frozen=True, slots=True)
class GuestInvited(_Notification):
    """A member invited a guest with Slack to a call (#38): one direct message to the guest,
    with In and Out buttons that name the run, like the reminder's. ``invited_at`` is when the
    invitation was made, so a guest invited again after being taken off gets a new message
    (#331); a new run's invitations (``call_context.guest_invitations``) leave it None, and the
    run keeps them apart."""

    kind: ClassVar[str] = "guest_invited"
    event: EventInfo
    member: PersonInfo
    invited_by: PersonInfo
    invited_at: datetime | None = None

    @property
    def idempotency_key(self) -> str:
        base = f"{self.event.key}:{self.kind}:member{self.member.id}"
        if self.invited_at is None:
            return base
        return f"{base}:{int(self.invited_at.timestamp() * 1_000_000)}"

    @property
    def recipient_id(self) -> int | None:
        return self.member.id


@dataclass(frozen=True, slots=True)
class GuestJoined:
    """Someone joined from the channel as a guest (#38 addendum): one direct message to each
    active admin (``admin``), with **Make member** and **Remove**. It's about the household, not
    an event, like ``ScheduleChanged``. ``via`` is ``slack`` or ``web``."""

    kind: ClassVar[str] = "guest_joined"
    is_update: ClassVar[bool] = False
    needs_thread: ClassVar[bool] = False
    household_id: int
    admin: PersonInfo
    guest: PersonInfo
    via: str
    unlinked: tuple[PersonInfo, ...] = ()
    """Members, not admins, with no Slack account yet, who the guest might really be."""
    slack_user_id: str = ""
    slack_email: str | None = None
    """The email Slack shares for the guest, so the admin can tell who they really are: anyone
    can take any display name."""
    slack_guest_account: bool = False

    @property
    def idempotency_key(self) -> str:
        return f"join:{self.guest.id}:admin{self.admin.id}"

    @property
    def message_key(self) -> str | None:
        return None

    @property
    def thread_key(self) -> str | None:
        return None

    @property
    def recipient_id(self) -> int | None:
        return self.admin.id

    @property
    def event_id(self) -> int | None:
        return None


@dataclass(frozen=True, slots=True)
class BadgeTier:
    """One badge a member holds at a tier, by name, so a message needs no lookup."""

    name: str
    tier: str


@dataclass(frozen=True, slots=True)
class BadgeNews:
    """What one member earned, in ``badges.news_order`` (highest tier, then rarest ladder). ``more``
    counts badges left off the list to keep the message short.
    ``rest`` are those badges, which a message that shows art for every badge may draw (#114); a
    post queued before it existed has none."""

    person: PersonInfo
    badges: tuple[BadgeTier, ...]
    more: int = 0
    rest: tuple[BadgeTier, ...] = ()


@dataclass(frozen=True, slots=True)
class BadgesEarned:
    """Badges earned when one call was marked done (FR-39): one channel post, thanking and
    mentioning each member (``news``, in name order, never by what they earned). It's about the
    household, not an event, like ``ScheduleChanged``. ``key`` is the lowest award ID in the post,
    which names it. ``more_people`` counts members left off to keep the post short; they are
    thanked without a mention."""

    kind: ClassVar[str] = "badges_earned"
    is_update: ClassVar[bool] = False
    needs_thread: ClassVar[bool] = False
    household_id: int
    key: int
    news: tuple[BadgeNews, ...]
    more_people: int = 0

    @property
    def idempotency_key(self) -> str:
        return f"badges:{self.key}"

    @property
    def message_key(self) -> str | None:
        return None

    @property
    def thread_key(self) -> str | None:
        return None

    @property
    def recipient_id(self) -> int | None:
        return None

    @property
    def event_id(self) -> int | None:
        return None


@dataclass(frozen=True, slots=True)
class ThanksGroup:
    """Members thanked for one way of pitching in (``kind``: ``cooked``, ``picked_up``,
    ``ordered``, or ``coordinated``), in name order. No numbers: a list of counts would let
    anyone rank by eye. ``more`` counts members left off to keep the post short."""

    kind: str
    people: tuple[PersonInfo, ...]
    more: int = 0


@dataclass(frozen=True, slots=True)
class MonthlyRecap:
    """The month in review (FR-40), posted once on the first days of the next month: household
    totals, then a thank-you to the members who pitched in, grouped by how (``thanks``, each
    group in name order, with no per-person numbers), then the badges earned. It has no ranking
    and no one's count, and holds nothing from preferences or feedback. About the household, like ``ScheduleChanged``.
    ``month`` is the first day of the month recapped."""

    kind: ClassVar[str] = "monthly_recap"
    is_update: ClassVar[bool] = False
    needs_thread: ClassVar[bool] = False
    household_id: int
    month: date
    meals: int
    cuisines: tuple[str, ...] = ()
    """Cuisines eaten that month, by name."""
    first_cuisines: tuple[str, ...] = ()
    """The ones the household had never eaten before the month."""
    new_items: int = 0
    new_item_names: tuple[str, ...] = ()
    thanks: tuple[ThanksGroup, ...] = ()
    badges: tuple[BadgeNews, ...] = ()
    more_badges: int = 0
    audience: tuple[PersonInfo, ...] = ()
    """Every active member when it was queued, for pushes (#507): the Slack post mentions nobody.
    Empty on rows queued before it existed."""

    @property
    def idempotency_key(self) -> str:
        return f"recap:{self.month:%Y-%m}"

    @property
    def message_key(self) -> str | None:
        return None

    @property
    def thread_key(self) -> str | None:
        return None

    @property
    def recipient_id(self) -> int | None:
        return None

    @property
    def event_id(self) -> int | None:
        return None


@dataclass(frozen=True, slots=True)
class RoleVacated(_Notification):
    """A guest left a decided call (#38: an admin removed them), or a member did (#331: an admin
    deactivated them), while assigned to cook, pick up, or order: one direct message to
    ``member``, the coordinator or, with none, each admin, to pick someone else. ``left`` is who
    left; ``roles`` are the ones nobody has now. ``at``, when they left, keeps each leaving its
    own row, such as a member deactivated, reactivated, and deactivated again on one run."""

    kind: ClassVar[str] = "role_vacated"
    event: EventInfo
    member: PersonInfo
    left: PersonInfo
    roles: tuple[AssignmentRole, ...]
    at: datetime | None = None

    @property
    def idempotency_key(self) -> str:
        base = f"{self.event.key}:{self.kind}:member{self.member.id}:left{self.left.id}"
        return base if self.at is None else f"{base}:{int(self.at.timestamp() * 1_000_000)}"

    @property
    def recipient_id(self) -> int | None:
        return self.member.id


@dataclass(frozen=True, slots=True)
class LinkNeeded:
    """A Slack account Dinnerbell can't link on its own (#38): one direct message to each
    active admin (``admin``). ``member`` holds the email the Slack account has; ``reason`` is
    ``join`` (they tried to join from the channel) or ``hourly`` (the email match found the Slack
    account linked to someone else already). About the household, like ``GuestJoined``."""

    kind: ClassVar[str] = "link_needed"
    is_update: ClassVar[bool] = False
    needs_thread: ClassVar[bool] = False
    household_id: int
    admin: PersonInfo
    member: PersonInfo
    slack_user_id: str
    slack_name: str
    reason: str
    slack_email: str | None = None
    """The email that matched: ``member``'s, which the Slack account has too."""
    member_is_admin: bool = False
    """An admin sets their own Slack member ID; a guest is never linked to one."""

    @property
    def idempotency_key(self) -> str:
        return f"link:{self.reason}:{self.member.id}:{self.slack_user_id}:admin{self.admin.id}"

    @property
    def message_key(self) -> str | None:
        return None

    @property
    def thread_key(self) -> str | None:
        return None

    @property
    def recipient_id(self) -> int | None:
        return self.admin.id

    @property
    def event_id(self) -> int | None:
        return None


Notification = Union[  # noqa: UP007 - a runtime union, used for isinstance checks and payload decoding
    CallOpened,
    CallUpdated,
    ResponseReminder,
    MaybeResolved,
    ProposalsReady,
    ProposalsUpdated,
    DecisionMade,
    DecisionUpdated,
    AssignmentMade,
    CallAbandoned,
    EventCancelled,
    AssignmentCancelled,
    StartedCallCancelled,
    ScheduleChanged,
    CallDiscarded,
    FeedbackReminder,
    OfferPosted,
    OfferUpdated,
    OfferFull,
    GuestInvited,
    GuestJoined,
    RoleVacated,
    LinkNeeded,
    LateJoinChanged,
    CoordinatingGiven,
    CoordinatorPicked,
    AssignmentEnded,
    PlaceChanged,
    MealTimeChanged,
    RolesToChoose,
    PicksShuffled,
    BadgesEarned,
    MonthlyRecap,
    GoingOutNominated,
    GoingOutToChoose,
    GoingOutNoPlace,
    GoingOutAtHome,
]
NOTIFICATION_TYPES: dict[str, type[Notification]] = {cls.kind: cls for cls in get_args(Notification)}
UPDATE_KINDS = frozenset(kind for kind, cls in NOTIFICATION_TYPES.items() if cls.is_update)


CALL_OFF_SUPERSEDES = frozenset(
    {
        AssignmentMade.kind,
        ResponseReminder.kind,
        RolesToChoose.kind,
        MaybeResolved.kind,
        CoordinatingGiven.kind,
        CoordinatorPicked.kind,
        AssignmentEnded.kind,
        PlaceChanged.kind,
        MealTimeChanged.kind,
        GoingOutNominated.kind,
        GoingOutToChoose.kind,
        GoingOutNoPlace.kind,
        GoingOutAtHome.kind,
        RoleVacated.kind,
    }
)
"""Direct messages a call-off makes wrong: "You're cooking" or "Are you in?" must never arrive
after "It's called off". The call-off closes these unsent, and the drainer checks again just
before sending one."""
SUPERSEDED_BY_CALL_OFF = "superseded by a call-off"
SUPERSEDED_BY_RERUN = "superseded by a re-run"
"""Why an admin's re-run closes the old run's direct messages in ``CALL_OFF_SUPERSEDES``."""

STEP_BOUND: dict[str, frozenset[EventState]] = {
    ResponseReminder.kind: frozenset({EventState.COLLECTING}),
    RolesToChoose.kind: frozenset({EventState.DECIDED}),
    CoordinatorPicked.kind: frozenset({EventState.VOTING, EventState.DECIDED}),
    GoingOutNominated.kind: frozenset({EventState.COLLECTING}),
    GoingOutToChoose.kind: frozenset({EventState.VOTING}),
}
"""Direct messages that only make sense in one step of the call, and the states that step is:
"Are you in?" once the call went to a vote, or "Assign roles" once it's done, is only confusing.
The drainer closes them unsent, just before sending one, once the call has left those states."""
SUPERSEDED_BY_PROGRESS = "superseded: the call moved on"
SUPERSEDED_BY_ROLE_MOVE = "superseded: the role moved on"
"""Why a drainer closes an ``AssignmentMade`` whose member has none of the roles it names any
more, before it went (#331)."""


# Delivery -------------------------------------------------------------------------------------


NULL_CHANNEL_ID = "null"
"""The channel ID in ``NullChannel``'s made-up message references. Never a real channel's."""


@dataclass(frozen=True, slots=True)
class MessageRef:
    """Where a channel put a message, for later updates and threading. Opaque to Dinnerbell."""

    channel_id: str
    message_id: str


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    ref: MessageRef | None


class Channel(Protocol):
    """A channel adapter (spec 13.4). ``channels/base.py`` re-exports it for adapters.

    ``deliver`` posts a new message: to the channel, or directly to ``recipient_id``. ``thread``
    is where to thread it, when the notification has a ``thread_key`` and that message exists.
    ``update`` edits the message at ``ref`` to show the notification's state. Either may raise;
    the outbox retries with backoff.
    """

    async def deliver(self, notification: Notification, *, thread: MessageRef | None = None) -> DeliveryResult: ...

    async def update(self, ref: MessageRef, notification: Notification) -> None: ...


# Payloads -------------------------------------------------------------------------------------


class PermanentDeliveryError(Exception):
    """Raised by a channel when retrying can't help, such as a deleted channel or a member who
    left the workspace. The outbox gives up on the row at once instead of retrying. ``code`` is
    the channel's own reason code, when it has one, and ``detail`` its explanation, when it gives
    one (Slack's ``response_metadata.messages``), cut short and safe to log."""

    def __init__(self, message: str = "", *, code: str | None = None, detail: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail


class ChannelUnavailable(Exception):
    """The channel can't be reached right now: an outage, a timeout, or a rate limit. The
    drainer gives the row back without counting the attempt and retries it with a capped
    backoff, and ends its pass at once, so an outage can't tie up a drain for minutes with one
    timeout per row. A row gives up only when it is too old (``services.outbox.MAX_AGE``)."""


class HeldDelivery(Exception):
    """The channel isn't ready for this notification yet, such as while its setup is broken.
    The drainer puts the row back without counting the attempt, and tries it again after
    ``retry_after`` seconds."""

    def __init__(self, message: str, *, retry_after: float) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PayloadError(ValueError):
    """An outbox payload that doesn't decode to its notification type."""


def to_payload(notification: Notification) -> dict[str, Any]:
    """The notification as JSON-ready data. ``from_payload(kind, ...)`` reverses it."""
    encoded: dict[str, Any] = _encode(notification)
    return encoded


def from_payload(kind: str, payload: dict[str, Any]) -> Notification:
    cls = NOTIFICATION_TYPES.get(kind)
    if cls is None:
        raise PayloadError(f"unknown notification kind {kind!r}")
    try:
        decoded: Notification = _decode(cls, payload)
    except (KeyError, TypeError, ValueError) as exc:
        raise PayloadError(f"bad {kind} payload: {exc}") from None
    return decoded


def _encode(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _encode(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if isinstance(value, tuple | list):
        return [_encode(v) for v in value]
    return value


_SCALARS: dict[Any, Any] = {
    datetime: datetime.fromisoformat,
    date: date.fromisoformat,
    time: time.fromisoformat,
}


def _optional(field: Any) -> bool:
    return field.default is not MISSING or field.default_factory is not MISSING


def _decode(tp: Any, data: Any) -> Any:
    origin = get_origin(tp)
    if origin in (Union, types.UnionType):
        options = [a for a in get_args(tp) if a is not type(None)]
        return None if data is None else _decode(options[0], data)
    if origin is tuple:
        return tuple(_decode(get_args(tp)[0], item) for item in data)
    if isinstance(tp, type) and is_dataclass(tp):
        if not isinstance(data, dict):
            raise TypeError(f"expected an object for {tp.__name__}")
        hints = get_type_hints(tp)
        # A field added later has a default, so rows written before it still decode; a field
        # without one must be there (KeyError, so the row fails safe).
        values = {
            f.name: _decode(hints[f.name], data[f.name]) for f in fields(tp) if f.name in data or not _optional(f)
        }
        return tp(**values)
    if isinstance(tp, type) and issubclass(tp, Enum):
        return tp(data)
    if tp in _SCALARS:
        return _SCALARS[tp](data)
    if tp in (int, str, bool, float) and isinstance(data, tp):
        return data
    raise TypeError(f"expected {tp}, got {type(data).__name__}")
