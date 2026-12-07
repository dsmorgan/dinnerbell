# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read models for the Today page and event pages (spec section 11, FR-37).

Permissions come from the same domain checks the use cases enforce, so a page never offers a
button whose action would be refused, and hiding a button is never the only protection.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from dinnerbell.db.events import EventRepository
from dinnerbell.db.repositories import HouseholdRepository
from dinnerbell.domain import events as rules
from dinnerbell.domain import going_out as going_out_rules
from dinnerbell.domain import labels, offers
from dinnerbell.domain import notifications as note
from dinnerbell.domain.away import Away
from dinnerbell.domain.catalog import MODE_ORDER, CatalogItem, Mode, Tag, TagKind, for_meal_first, meal_hint
from dinnerbell.domain.events import (
    LEAD_ROLE,
    MODE_ROLES,
    WORK_ROLES,
    AssignmentRole,
    Event,
    EventRuleViolation,
    EventState,
    GoingOut,
    Response,
    Window,
    default_roles,
    late_vote_counts,
)
from dinnerbell.domain.guests import (
    GuestAction,
    can_answer_for,
    check_can_change_guest_needs,
    check_can_invite,
    check_guest,
)
from dinnerbell.domain.labels import ROLE_WHO
from dinnerbell.domain.meals import MealLog, Slot
from dinnerbell.domain.members import Member
from dinnerbell.services import call_context as cc
from dinnerbell.services import going_out as going_out_service
from dinnerbell.services import guests as guest_rules
from dinnerbell.services import lifecycle
from dinnerbell.services.call_context import CallContext, load
from dinnerbell.services.errors import NotFound
from dinnerbell.services.variety import household_today


@dataclass(frozen=True, slots=True)
class Permissions:
    respond: bool = False
    claim: bool = False
    hand_off: bool = False
    vote: bool = False
    propose: bool = False
    lock: bool = False
    manage: bool = False
    mark_done: bool = False
    change_place: bool = False
    """Change the place after the decision (#219)."""
    correct_place: bool = False
    """Correct the place after **Mark done** (#220): an admin's, ``coordinator.correct_place``, while
    the meal is still in History."""
    admin: bool = False
    rerun: bool = False
    move_window: Window | None = None
    """The window an admin's **Admin** controls move (``call_admin.move_deadline``)."""
    move_vote: bool = False
    """Move the decision time while voting (#198): ``coordinator.move_decision_time``. The
    coordinator's and any admin's."""
    cancel: bool = False
    """Call it off (FR-56): ``calls.cancel_call``."""
    close_window: Window | None = None
    """The window Close now would close (``calls.close_window``): respond reads "Start the vote
    now", vote reads "Decide now". None when the actor can't, or once the window's deadline has
    passed."""
    restart: bool = False
    """Start a called-off call again (FR-56): ``calls.start_call`` for its slot and day."""
    post_now: bool = False
    """Post a scheduled call now instead of at its usual time (issue #59): ``calls.post_now``."""
    join: bool = False
    """Join an open offer that has a seat left (FR-4): ``offers.join``."""
    add_guest: bool = False
    """Bring one more guest to an open offer with a seat left: ``offers.add_guest``."""
    drop_guest: bool = False
    """Bring one guest fewer to an open offer (#149): ``offers.drop_guest``."""
    leave: bool = False
    """Drop out of an open offer they're in, unless it's theirs: ``offers.leave``."""
    invite: bool = False
    """Invite a guest to the call (#38): ``guests.invite``."""
    join_late: bool = False
    """Join while voting after missing the answers (#76): ``calls.join_late``. A vote or a pick
    from them joins them late too, once they say yes (``join_late=True``)."""
    late_roles: bool = False
    """Offer a role as a late joiner taking part, while voting (#76): ``calls.offer_role``."""
    switch_late: bool = False
    """Flip late joiners' switches (#76): ``calls.switch_late_joiner``."""
    shuffle: bool = False
    """Shuffle the picks (FR-61): ``coordinator.shuffle``. Only while a shuffle is left and would
    change something."""
    break_tie: bool = False
    """Choose among picks tied for the most votes (FR-16): ``coordinator.break_tie``."""
    choose_roles: bool = False
    """Switch the decided pick's mode and assign its roles (FR-61): ``coordinator.choose_roles``."""
    set_way: bool = False
    """Set takeout picks to pickup or delivery while voting (#178): ``coordinator.set_way``."""
    adjust: bool = False
    """**Adjust** in Slack (spec 5.7): the meal time, who does the role, and handing off, for the
    coordinator only: ``coordinator.adjust``."""
    nominate: bool = False
    """Nominate a place to go out to (#57): ``going_out.nominate``. A member who's in, while
    answers are open and the call has room."""
    go_out: bool = False
    """Turn **I'll go out** on or off (#57): ``calls.offer_going_out``, while the call has a live
    nomination."""
    choose_going_out: bool = False
    """Choose stay in or go out after a tie (#57): ``going_out.choose``."""


@dataclass(frozen=True, slots=True)
class RolesChoice:
    """What the coordinator chooses from when assigning roles (FR-61): the pick's ways of getting
    it, who's in, who offered for each role, and whom to preselect."""

    mode: Mode
    modes: tuple[Mode, ...]
    people: tuple[note.PersonInfo, ...]
    offered: dict[AssignmentRole, tuple[int, ...]]
    """Who offered for each role, best first."""
    chosen: dict[Mode, dict[AssignmentRole, int]]
    """For each way, whom to preselect for each of its roles: whoever has the role now, or else
    the first volunteers (``default_roles``, #178)."""
    due_at: datetime | None = None
    """While set, the automatic assignment waits for the choice until then."""

    @property
    def lead(self) -> AssignmentRole:
        """The role "Who cooks" or "Who orders" names: the same for every way a place allows. A
        ``RolesChoice`` is only for a home way (``_roles_choice``)."""
        return LEAD_ROLE[self.mode]

    @property
    def lead_label(self) -> str:
        """The lead field's label: "Who cooks" or "Who orders", or "Who cooks or orders" when the
        place allows cooking and takeout both, since the field follows **How** (#178)."""
        ways = {*self.modes, self.mode}
        if Mode.COOK in ways and ways & {Mode.PICKUP, Mode.DELIVERY}:
            return "Who cooks or orders"
        return ROLE_WHO[self.lead]

    @property
    def pickup_hint(self) -> bool:
        """Say "Who picks up" counts only for pickup: the place also allows delivery."""
        return Mode.DELIVERY in self.modes

    @property
    def has_pickup(self) -> bool:
        """The place allows pickup, so there's a pickup person to choose (#178)."""
        return Mode.PICKUP in self.modes or self.mode is Mode.PICKUP

    def preselected(self, role: AssignmentRole, mode: Mode | None = None) -> int | None:
        return self.chosen.get(mode or self.mode, {}).get(role)


@dataclass(frozen=True, slots=True)
class GuestView:
    """A guest invited to the call, as the viewer sees them (#38). ``answerable`` when the
    viewer answers for them: a guest without Slack whom they invited, or any such guest for an
    admin."""

    person: note.PersonInfo
    registered: bool
    invited_by: note.PersonInfo | None
    answer: Response | None
    answerable: bool
    removable: bool
    needs: tuple[str, ...] = ()
    """The guest's dietary needs, by name: only for whoever answers for them or invited them."""
    needs_editable: bool = False
    """The viewer invited them and answers are open, so they can change the needs (FR-57, #400)."""
    need_ids: frozenset[int] = frozenset()
    """The guest's dietary needs, by tag ID, for the form that changes them."""


@dataclass(frozen=True, slots=True)
class NominationView:
    """A place someone nominated to go out to (#57), as the viewer sees it."""

    id: int
    place: str
    by: note.PersonInfo
    mine: bool
    dinnerbell_picks: bool = False


@dataclass(frozen=True, slots=True)
class ProposalView:
    info: note.ProposalInfo
    voted: bool
    not_for_me: bool = False
    """The viewer joined late and this pick misses their own vetoes or dietary needs (#76).
    Only they see it (FR-29)."""


@dataclass(frozen=True)
class EventView:
    event: Event
    info: note.EventInfo
    roster: tuple[note.RosterEntry, ...]
    waiting_on: tuple[note.PersonInfo, ...]
    head_count: int
    mine: Response | None
    my_suggestion_ids: tuple[int, ...]
    my_suggestion_texts: tuple[str, ...]
    proposals: tuple[ProposalView, ...]
    decision: note.DecisionInfo | None
    can: Permissions
    members: tuple[note.PersonInfo, ...]
    coordinators: tuple[note.PersonInfo, ...]
    """``members`` without the guests: who can be handed coordinating, or assigned it (#227)."""
    dietary_tags: tuple[Tag, ...]
    cuisine_tags: tuple[Tag, ...]
    items: tuple[CatalogItem, ...]
    offer: note.OfferInfo | None = None
    """The offer, when the event is one (FR-4)."""
    guests: tuple[GuestView, ...] = ()
    """Guests invited to the call (#38). The page lists each once, on the roster (#238):
    ``guest`` marks a roster entry and carries its controls, and ``unanswered_guests`` are the
    ones with no answer yet."""
    guest_ids: frozenset[int] = frozenset()
    """Every guest with an answer on the roster, invited or not anymore: one taken off the call,
    removed, or switched off keeps their answer, and the roster still marks them a guest
    (#238)."""
    invitable: tuple[note.PersonInfo, ...] = ()
    """Saved guests the viewer could invite: only for a member who may invite (#38)."""
    hand_off_to: tuple[note.PersonInfo, ...] = ()
    """Whom the viewer could hand coordinating to, as ``calls.handoff_target`` allows: another
    active member, not switched off, and once it's decided, someone who's in. Empty for anyone
    but the coordinator, so the web's hand-off form shows only when someone can take it (#239)."""
    late: tuple[note.LateJoinerInfo, ...] = ()
    """Who joined late (#76), with the coordinator's switches."""
    shuffles_left: int = 0
    """Shuffles a call has left (FR-61); 0 when none would change anything."""
    roles: RolesChoice | None = None
    """What **Assign roles** offers, for someone who may use it."""
    meal: MealLog | None = None
    """The meal a done call logged, which **Change the plan** corrects from (#224)."""
    away: Away | None = None
    """The viewer's away window, while it's upcoming or under way (FR-63)."""
    away_line: str | None = None
    """Its status line, such as "Away until Wed, Nov 12" (``labels.away_status``)."""
    away_end: str | None = None
    """The button that ends it: **I'm back**, or **Clear** before it starts."""
    nominations: tuple[NominationView, ...] = ()
    """The places nominated to go out to that count now: their nominators are in (#57)."""
    places: going_out_rules.PlacesToEat = going_out_rules.NO_PLACES
    """The catalog's restaurants, marked **Go out** first, for **Nominate a place** and, while the
    household goes out, **Add a place** (#57)."""
    going_out_count: going_out_rules.GoingOutCount | None = None
    """While answers are open on a call with a nomination, members in on time each way so far
    (#57): at home against going out. None otherwise."""
    going_out_tie: going_out_rules.GoingOutCount | None = None
    """The count that tied, while the coordinator or an admin chooses (#57)."""
    restarts_scheduled: bool = False
    """Starting this called-off call again schedules it for its day, instead of opening it now
    (``lifecycle.reopen``)."""

    @property
    def going_out(self) -> bool:
        """The answers said the household goes out (#57): the vote is among places to eat at."""
        return self.event.going_out is GoingOut.OUT

    @property
    def choosing_going_out(self) -> bool:
        """The answers tied on going out, and the coordinator or an admin is choosing (#57)."""
        return self.event.choosing_going_out and self.event.state is EventState.VOTING

    @property
    def tie_breaker(self) -> note.PersonInfo | None:
        """Who'd break a tie on going out if answers closed now (#57): the coordinator, if they're
        in. A maybe is out when answers close, and so stops coordinating."""
        who = self.info.coordinator
        is_in = who is not None and any(r.member.id == who.id and r.status is rules.Status.IN for r in self.roster)
        return who if is_in else None

    @property
    def way_pending(self) -> bool:
        """Pickup or delivery was still the coordinator's to choose (#178), now or when the call
        was called off. Once their time to choose ends, the way stands, chosen or not."""
        pending = self.event.roles_due_at is not None
        return pending and self.decision is not None and self.decision.proposal.way_open

    @property
    def late_vote_counts(self) -> bool:
        """Whether the viewer's vote would count at once if they joined late (``late_vote_counts``)."""
        return late_vote_counts(self.mine)

    @property
    def id(self) -> int:
        return self.event.id

    def guest(self, person_id: int) -> GuestView | None:
        """The guest ``person_id`` is on this call, or None for a household member (#238)."""
        return next((g for g in self.guests if g.person.id == person_id), None)

    @property
    def unanswered_guests(self) -> tuple[GuestView, ...]:
        """Invited guests with no answer yet, which the roster doesn't list (#238). Only a guest
        with Slack can be one: a guest without is in once invited."""
        return tuple(g for g in self.guests if g.answer is None)

    @property
    def first_back_day(self) -> date:
        """The earliest day **Away until…** can name: the day after the call's (FR-63)."""
        return self.event.day + timedelta(days=1)

    @property
    def work_roles(self) -> tuple[AssignmentRole, ...]:
        """The roles the decided way of getting the meal has (#178), for changing who does them."""
        mode = self.event.decided_mode
        return MODE_ROLES[mode] if mode is not None else ()

    def meal_hint(self, item: CatalogItem) -> str | None:
        """ "usually dinner" beside an item that isn't for the call's meal (#72). ``items`` lists
        those last, and still offers them: people know better than the catalog."""
        return meal_hint(item, self.event.slot.meal)

    @property
    def not_for_me(self) -> tuple[str, ...]:
        """The picks that don't fit the viewer, a late joiner, by name (#76): for their eyes only."""
        return tuple(p.info.item.name for p in self.proposals if p.not_for_me)

    @property
    def picked_item_ids(self) -> frozenset[int]:
        """Catalog items that are picks already, which the Add a proposal list marks (#77)."""
        return frozenset(p.info.item.id for p in self.proposals if p.info.item.id is not None)


@dataclass(frozen=True)
class TodayView:
    today: date
    events: list[EventView]
    slots: tuple[Slot, ...]
    held: frozenset[Slot] = frozenset()
    """Slots whose call today a live offer to cook or go out stands in for (FR-5, ``replaces_call``)."""

    @property
    def current(self) -> list[EventView]:
        """Calls that are posted or over: today's, and any posted for another day."""
        return [v for v in self.events if v.event.state is not EventState.SCHEDULED]

    @property
    def upcoming(self) -> list[EventView]:
        """Calls scheduled and not posted yet, soonest first (issue #59)."""
        return [v for v in self.events if v.event.state is EventState.SCHEDULED]


def _allowed(check: Callable[[], object]) -> bool:
    try:
        check()
    except EventRuleViolation:
        return False
    return True


def _can_hand_to(ctx: CallContext, actor: Member, target: Member) -> bool:
    """The checks ``calls.handoff_target`` makes, so the menu offers only whom it accepts."""

    def check() -> None:
        rules.check_handoff(ctx.event, actor, target)
        rules.check_coordinator_in(ctx.event, ctx.response_of(target.id))

    return _allowed(check)


def _window(event: Event) -> Window | None:
    if event.state is EventState.COLLECTING:
        return Window.RESPOND
    return Window.VOTE if event.state is EventState.VOTING else None


def _offer_permissions(ctx: CallContext, actor: Member, now: datetime) -> Permissions:
    """What ``actor`` may do with an offer: the same checks ``offers`` and ``calls`` make."""
    event, mine = ctx.event, ctx.response_of(actor.id)
    seats = offers.seats_left(event, ctx.responses) > 0
    open_to_them = _allowed(lambda: offers.check_can_join(event, actor))
    inside = mine is not None and mine.is_in
    return Permissions(
        join=open_to_them and seats and not inside,
        add_guest=open_to_them and seats,
        drop_guest=open_to_them and inside and mine is not None and mine.guests > 0,
        leave=inside and _allowed(lambda: offers.check_can_leave(event, actor)),
        mark_done=_allowed(lambda: rules.check_can_mark_done(event, actor, mine, now=now)),
        admin=actor.active and actor.is_admin,
        cancel=_allowed(lambda: rules.check_can_cancel(event, actor)),
    )


def _guest_permissions(base: Permissions, ctx: CallContext, actor: Member) -> Permissions:
    """``base`` cut down to what ``domain.guests`` lets an invited guest do (#38): answer, which
    takes the role offers with it. A guest never joins late, or switches (#76)."""
    answers = _allowed(lambda: check_guest(ctx.event, actor, GuestAction.ANSWER, invited=ctx.invited(actor.id)))
    return Permissions(respond=base.respond and answers)


def permissions(ctx: CallContext, actor: Member, today: date, now: datetime, *, any_time: bool = False) -> Permissions:
    """What ``actor`` may do. ``any_time``, on a test instance only (#60), lifts the too-late
    rule for starting a called-off call again, as ``calls.start_call`` does there. A guest gets
    only what ``domain.guests`` allows them (#38)."""
    if actor.is_guest:
        return _guest_permissions(_member_permissions(ctx, actor, today, now, any_time=any_time), ctx, actor)
    return _member_permissions(ctx, actor, today, now, any_time=any_time)


def _member_permissions(
    ctx: CallContext, actor: Member, today: date, now: datetime, *, any_time: bool = False
) -> Permissions:
    if ctx.event.is_offer:
        return _offer_permissions(ctx, actor, now)
    event, mine = ctx.event, ctx.response_of(actor.id)
    admin = actor.active and actor.is_admin
    return Permissions(
        respond=_allowed(lambda: rules.check_can_respond(event, actor, invited=ctx.invited(actor.id))),
        claim=_allowed(lambda: rules.check_claim_coordinator(event, actor, mine=mine)),
        hand_off=rules.is_coordinator(event, actor) and event.state.is_open and event.state is not EventState.SCHEDULED,
        vote=_allowed(lambda: rules.check_can_vote(event, actor, mine)),
        propose=_allowed(lambda: rules.check_can_propose(event, actor)),
        lock=_allowed(lambda: rules.check_can_lock(event, actor)),
        manage=_allowed(lambda: rules.check_can_manage_decision(event, actor)),
        mark_done=_allowed(lambda: rules.check_can_mark_done(event, actor, mine, now=now)),
        change_place=_allowed(lambda: rules.check_can_change_place(event, actor)),
        correct_place=ctx.meal is not None and _allowed(lambda: rules.check_can_correct_place(event, actor)),
        admin=admin,
        rerun=admin
        and _allowed(lambda: rules.check_rerun(event, today, now=now, too_late_after=ctx.too_late_for(today))),
        move_window=_window(event) if admin else None,
        move_vote=_allowed(lambda: rules.check_can_move_decision_time(event, actor, now=now)),
        cancel=_allowed(lambda: rules.check_can_cancel(event, actor)),
        close_window=_closable(event, actor, now),
        restart=actor.active and _allowed(lambda: _check_restart(ctx, today, now, any_time)),
        post_now=event.state is EventState.SCHEDULED
        and _allowed(lambda: rules.check_can_post_now(event, actor, now=now)),
        invite=_allowed(lambda: check_can_invite(event, actor)),
        join_late=_joins_late(event, actor, mine),
        late_roles=mine is not None
        and mine.late
        and _allowed(lambda: rules.check_can_offer_role(event, actor, mine))
        and event.state is EventState.VOTING,
        switch_late=_allowed(lambda: rules.check_can_switch_late(event, actor)),
        shuffle=bool(cc.shuffles_left(ctx)) and _allowed(lambda: rules.check_can_shuffle(event, actor)),
        break_tie=bool(cc.tied_ids(ctx)) and _allowed(lambda: rules.check_can_break_tie(event, actor)),
        choose_roles=event.state is EventState.DECIDED and _allowed(lambda: rules.check_can_choose_roles(event, actor)),
        adjust=_allowed(lambda: rules.check_can_adjust(event, actor)),
        set_way=event.state is EventState.VOTING
        and any(p.ways for p in cc.proposals(ctx))
        and _allowed(lambda: rules.check_can_set_way(event, actor)),
        nominate=_allowed(lambda: _check_nominate(ctx, actor)),
        go_out=_allowed(lambda: rules.check_can_respond(event, actor, invited=ctx.invited(actor.id)))
        and _allowed(lambda: going_out_rules.check_can_go_out(actor, ctx.live_nominations)),
        choose_going_out=_allowed(lambda: going_out_rules.check_can_choose(event, actor)),
    )


def _check_nominate(ctx: CallContext, actor: Member) -> None:
    """What ``going_out.nominate`` checks before the place itself."""
    going_out_rules.check_can_nominate(ctx.event, actor, ctx.response_of(actor.id))
    going_out_rules.check_nomination_room(ctx.live_nominations, actor)


def _nominations(ctx: CallContext, actor: Member) -> tuple[NominationView, ...]:
    return tuple(
        NominationView(
            n.id,
            going_out_service.place_name(ctx, n),
            ctx.person(n.member_id),
            mine=n.member_id == actor.id,
            dinnerbell_picks=n.dinnerbell_picks,
        )
        for n in ctx.live_nominations
    )


def _joins_late(event: Event, actor: Member, mine: Response | None) -> bool:
    try:
        return rules.check_can_join_late(event, actor, mine)
    except EventRuleViolation:
        return False


def _closable(event: Event, actor: Member, now: datetime) -> Window | None:
    """The window Close now would close, while its deadline is still ahead. From the deadline
    until the scheduler's next tick moves the call on, the service refuses to close it
    (``check_expected_window``), so the button would only say the call moved on."""
    try:
        window = rules.check_can_close_window(event, actor)
        rules.check_expected_window(event, window, window, now=now)
    except EventRuleViolation:
        return None
    return window


def _check_restart(ctx: CallContext, today: date, now: datetime, any_time: bool) -> None:
    """What ``calls.start_call`` checks before it starts a called-off call again."""
    rules.check_ad_hoc_day(ctx.event.day, today)
    rules.check_restart(ctx.event, today, now=now, too_late_after=ctx.too_late_for(today), any_time=any_time)


def _needs(ctx: CallContext, guest: Member) -> tuple[str, ...]:
    return tuple(sorted((ctx.tags[t].name for t in guest.dietary_needs if t in ctx.tags), key=str.casefold))


def _guest_views(ctx: CallContext, actor: Member) -> tuple[GuestView, ...]:
    if ctx.event.is_offer:
        return ()
    found: list[GuestView] = []
    collecting = ctx.event.state is EventState.COLLECTING
    for guest in ctx.guests:
        inviter = ctx.invitations.get(guest.id)
        editable = _allowed(functools.partial(check_can_change_guest_needs, ctx.event, actor, guest, inviter))
        shows_needs = editable or can_answer_for(guest, actor, inviter)
        found.append(
            GuestView(
                person=ctx.person(guest.id),
                registered=guest.is_registered_guest,
                invited_by=ctx.person(inviter) if inviter is not None else None,
                answer=ctx.response_of(guest.id),
                answerable=collecting and can_answer_for(guest, actor, inviter),
                removable=collecting and actor.is_member and (actor.is_admin or inviter == actor.id),
                needs=_needs(ctx, guest) if shows_needs else (),
                needs_editable=editable,
                need_ids=guest.dietary_needs if editable else frozenset(),
            )
        )
    return tuple(found)


def _invitable(ctx: CallContext, actor: Member) -> tuple[note.PersonInfo, ...]:
    if not _allowed(lambda: check_can_invite(ctx.event, actor)):
        return ()
    saved = [m for m in ctx.members.values() if m.is_guest and m.active and not ctx.invited(m.id)]
    return tuple(ctx.person(m.id) for m in sorted(saved, key=lambda m: m.display_name.casefold()))


def _roles_choice(ctx: CallContext) -> RolesChoice | None:
    """The decided pick's ways of getting it and the people to assign, for **Assign roles**."""
    event = ctx.event
    item = ctx.items.get(event.decided_item_id) if event.decided_item_id is not None else None
    if event.is_offer or item is None or event.decided_mode is None or not event.decided_mode.home:
        return None
    modes = tuple(m for m in MODE_ORDER if m in item.modes)
    people = [ctx.members[r.member_id] for r in ctx.participants if r.member_id in ctx.members]
    holders = {a.role: a.member_id for a in ctx.assignments}
    chosen: dict[Mode, dict[AssignmentRole, int]] = {}
    for way in dict.fromkeys((*modes, event.decided_mode)):
        lead = holders.get(LEAD_ROLE[way])
        pickup = holders.get(AssignmentRole.PICKUP) if way is Mode.PICKUP else None
        chosen[way] = default_roles(way, ctx.coverage, item.cook_ids, lead=lead, pickup=pickup)
    return RolesChoice(
        mode=event.decided_mode,
        modes=modes,
        people=tuple(ctx.person(m.id) for m in sorted(people, key=lambda m: m.display_name.casefold()) if m.active),
        offered={role: ctx.coverage.volunteers(event.decided_mode, role, item.cook_ids) for role in WORK_ROLES},
        chosen=chosen,
        due_at=event.roles_due_at,
    )


def view(ctx: CallContext, actor: Member, today: date, now: datetime, *, any_time: bool = False) -> EventView:
    # Who can be assigned a role: members, and guests invited to the call.
    by_name = sorted([*ctx.active_members, *ctx.guests], key=lambda m: m.display_name.casefold())
    mine = [s for s in ctx.suggestions if s.member_id == actor.id]
    tags = sorted(ctx.tags.values(), key=lambda t: t.key)
    active = sorted((i for i in ctx.items.values() if i.active), key=lambda i: i.key)
    voting = ctx.event.state is EventState.VOTING
    return EventView(
        event=ctx.event,
        info=cc.event_info(ctx),
        roster=cc.roster(ctx),
        waiting_on=cc.waiting_on(ctx),
        head_count=ctx.head_count,
        mine=ctx.response_of(actor.id),
        my_suggestion_ids=tuple(s.item_id for s in mine if s.item_id is not None),
        my_suggestion_texts=tuple(s.free_text for s in mine if s.free_text is not None),
        proposals=tuple(
            ProposalView(
                cc.proposal_info(ctx, p),
                actor.id in ctx.votes.get(p.id, []),
                not_for_me=voting and not cc.fits_late_joiner(ctx, p, actor.id),
            )
            for p in ctx.picks
        ),
        decision=cc.decision_info(ctx),
        can=permissions(ctx, actor, today, now, any_time=any_time),
        members=tuple(ctx.person(m.id) for m in by_name),
        coordinators=tuple(ctx.person(m.id) for m in by_name if not m.is_guest),
        dietary_tags=tuple(t for t in tags if t.kind is TagKind.DIETARY),
        cuisine_tags=tuple(t for t in tags if t.kind is TagKind.CUISINE),
        items=tuple(for_meal_first(active, ctx.event.slot.meal)),  # for the call's meal first (#72)
        offer=cc.offer_info(ctx) if ctx.event.is_offer else None,
        guests=_guest_views(ctx, actor),
        guest_ids=frozenset(r.member_id for r in ctx.responses if ctx.is_guest(r.member_id)),
        invitable=_invitable(ctx, actor),
        hand_off_to=tuple(ctx.person(m.id) for m in by_name if _can_hand_to(ctx, actor, m)),
        late=cc.late_joiners(ctx),
        shuffles_left=cc.shuffles_left(ctx),
        roles=_roles_choice(ctx) if ctx.event.state is EventState.DECIDED else None,
        meal=ctx.meal,
        nominations=_nominations(ctx, actor) if not ctx.event.is_offer else (),
        places=going_out_rules.places_to_eat(active),
        going_out_count=cc.going_out_so_far(ctx),
        going_out_tie=cc.going_out_tie(ctx),
        restarts_scheduled=rules.restarts_scheduled(ctx.event, today, ctx.zone),
        # The viewer as the call read them, so a window they just set or ended shows (FR-63).
        **_away(ctx.members.get(actor.id, actor), today),
    )


def _away(viewer: Member, today: date) -> dict[str, Any]:
    away = viewer.away_now(today)
    if away is None:
        return {}
    return {"away": away, "away_line": labels.away_status(away, today), "away_end": labels.away_end(away, today)}


async def today_for(db: AsyncSession, actor: Member, *, now: datetime) -> date:
    """Today's date in the actor's household."""
    return await _today(db, actor, now)


async def _today(db: AsyncSession, actor: Member, now: datetime) -> date:
    household = await HouseholdRepository(db).get(actor.household_id)
    if household is None:  # pragma: no cover - members cascade with their household
        raise NotFound("No such household.")
    return household_today(household, now)


async def event_view(
    db: AsyncSession, actor: Member, event_id: int, *, now: datetime, any_time: bool = False
) -> EventView:
    """``any_time``: see ``permissions``. A guest sees only calls they're invited to (#38)."""
    await guest_rules.check_event_visible(db, actor, event_id)
    event = await EventRepository(db).get(actor.household_id, event_id)
    if event is None:
        raise NotFound(cc.NO_SUCH_CALL)
    return view(await load(db, event), actor, await _today(db, actor, now), now, any_time=any_time)


async def calls_on(db: AsyncSession, actor: Member, day: date) -> list[Event]:
    """The actor's household's calls on ``day``, in slot order, open or not."""
    events = EventRepository(db)
    found = [await events.call_for(actor.household_id, slot, day) for slot in Slot]
    return [event for event in found if event is not None]


def may_cancel(event: Event, actor: Member) -> bool:
    """Whether ``actor`` may call off ``event`` now (FR-56): ``calls.cancel_call``'s rule."""
    return _allowed(functools.partial(rules.check_can_cancel, event, actor))


async def offers_on(db: AsyncSession, actor: Member, day: date) -> list[Event]:
    """The open offers on ``day`` that ``actor`` may call off (#149): their own, or any for an
    admin, in slot order, so ``/dinnerbell cancel`` finds them as well as calls."""
    events = EventRepository(db)
    found: list[Event] = []
    for slot in Slot:
        for event in await events.offers_for(actor.household_id, slot, day):
            if event.state.is_open and may_cancel(event, actor):
                found.append(event)
    return found


async def scheduled_call(db: AsyncSession, actor: Member, slot: Slot, day: date) -> Event | None:
    """The actor's household's call for ``slot`` on ``day`` if it's scheduled and not posted
    yet, for starting a call with "post it now" when it exists already (issue #59)."""
    event = await EventRepository(db).call_for(actor.household_id, slot, day)
    return event if event is not None and event.state is EventState.SCHEDULED else None


async def today_view(db: AsyncSession, actor: Member, *, now: datetime, any_time: bool = False) -> TodayView:
    """``any_time``: see ``permissions``."""
    today = await _today(db, actor, now)
    events = await EventRepository(db).for_today(actor.household_id, today)
    if actor.is_guest:  # only the calls they're invited to (#38)
        invited = set(await guest_rules.invited_events(db, actor)) if actor.active else set()
        events = [e for e in events if e.id in invited]
    held = {
        e.slot
        for e in events
        if e.is_offer
        and e.day == today
        and offers.replaces_call(e, await lifecycle.slot_call_time(db, actor.household_id, e.slot, today))
    }
    return TodayView(
        today=today,
        events=[view(await load(db, event), actor, today, now, any_time=any_time) for event in events],
        slots=tuple(Slot),
        held=frozenset(held),
    )
