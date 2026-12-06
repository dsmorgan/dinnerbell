# SPDX-License-Identifier: AGPL-3.0-or-later
"""Drafts of the call actions a member takes in public anyway (#251, spec 6.14, **Tools**):
answering, joining late, voting and taking a vote back, suggesting a catalog item, taking or
giving up a role, turning **I'll go out** on or off (#57), taking back an offer, inviting a guest
and answering for one, and starting an ad-hoc call (FR-3).

Each draft function checks now what the use case would refuse, with the domain's own rule
checks and words, and returns a ``DraftSpec``: the change, and what **Confirm** does, in lines
worked out with the same rules (``domain.assistant_drafts``). ``drafts.store_action`` stores it.
``confirm`` is what **Confirm** runs, in ``drafts.confirm_draft``'s transaction after it used
the draft: the use case the web form or Slack button calls, which checks everything again.

None of these filter anything, so a refusal can say why: it's about the member's own answer
or the call's state, never anyone's stance. An answer that changes whether the call has a live
nomination (#57) messages people, so its card says so and it's never done at once. Nothing here
returns another member's answer, name, or vote. A guest is named only as the member wrote them,
and nothing stored about a guest, such as their dietary needs, goes back to the model. An offer
that stands in for a call gets a fixed refusal, since the service's names whoever made it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from dinnerbell.db.catalog import CatalogRepository
from dinnerbell.db.events import EventRepository
from dinnerbell.domain.assistant_coordinating import pick_words
from dinnerbell.domain.assistant_drafts import (
    JOINS_IN,
    JOINS_LATE,
    NOMINATIONS_LINES,
    ROLE_DOING,
    Draft,
    DraftKind,
    answer_lines,
    call_lines,
    coordinate_lines,
    day_words,
    go_out_lines,
    guest_answer_lines,
    guest_needs_lines,
    guest_off_lines,
    invite_lines,
    nominations_change,
    offer_off_lines,
    post_now_lines,
    role_lines,
    suggestion_lines,
    vote_lines,
)
from dinnerbell.domain.catalog import CatalogItem, Mode, TagKind, name_key
from dinnerbell.domain.events import (
    Details,
    Event,
    EventRuleViolation,
    EventState,
    Proposal,
    Response,
    RoleOffer,
    Status,
    check_ad_hoc_day,
    check_can_cancel,
    check_can_join_late,
    check_can_offer_role,
    check_can_post_now,
    check_can_respond,
    check_can_vote,
    check_claim_coordinator,
    check_details,
    check_restart,
    check_run,
    counts_vote,
    drops_coordinating,
    is_coordinator,
    late_vote_counts,
    with_coordinating,
    with_details,
    with_going_out,
    with_late_join,
    with_offer,
    with_status,
    with_usual_offers,
)
from dinnerbell.domain.going_out import check_can_go_out, live
from dinnerbell.domain.guests import (
    GuestInput,
    can_answer_for,
    check_can_change_guest_needs,
    check_can_invite,
    check_guest_input,
)
from dinnerbell.domain.labels import ILL_GO_OUT, MAYBE_GO_OUT
from dinnerbell.domain.meals import Slot
from dinnerbell.domain.members import InvalidMemberInput, Member
from dinnerbell.services import call_context as cc
from dinnerbell.services import calls, lifecycle
from dinnerbell.services import guests as guest_service
from dinnerbell.services.assistant.acting import ToolRefusal
from dinnerbell.services.call_context import CallContext, load
from dinnerbell.services.errors import NotFound

NO_SUCH_PROPOSAL = "That isn't one of this call's picks. Call look_up_call, and send a pick it returns."
NO_SUCH_ITEM = "The catalog has no active item by that name. Look it up with look_up_catalog_items."
NO_OPEN_OFFER = "The member has no open offer for that. Say so."
NOTHING_TO_DO = "That's how it is already, so there's nothing to draft. Say so."
NO_SUCH_GUEST = "The member has no guest by that name on this call to answer for. Say so, and don't guess at others."
TWO_OF_YOURS = (
    "The member invited more than one guest by that name to this call. Ask them to answer for those guests on "
    "the call's page."
)
"""Only about the member's own guests, so it tells the model nothing about anyone else's."""
SAME_NAME = "More than one saved guest has that name, so invite them on the call's page."
"""Shown on the card at Confirm, never to the model."""
NOT_YOUR_GUEST = (
    "The member invited no guest by that name to this call. Say so, and don't guess at who else is invited."
)
"""The same for a guest nobody invited and a housemate's guest: the model never learns who's invited."""
TWO_GUESTS = "The member invited more than one guest by that name to this call. Ask them to do that on the call's page."
CALLED_OFF_TO_POST = "That call was called off. To start it again, use draft_call."
POSTED_ALREADY = "That call is posted already, so there's nothing to draft. Say so."
OFFER_STANDS_IN = "An offer stands in for that call, so there's no call to start. Say so."
"""Not ``check_no_replacing_offer``'s words, which name the offerer."""


@dataclass(frozen=True, slots=True)
class DraftSpec:
    """A call action ready to store: its kind, what the use case needs, and what Confirm does."""

    kind: DraftKind
    payload: Mapping[str, Any]
    title: str
    lines: tuple[str, ...]
    event: Event | None
    """The call the draft acts on; None for an ad-hoc call that doesn't exist yet."""


@dataclass(frozen=True, slots=True)
class ActionConfirmed:
    """What a confirmed call action did: ``text`` for the member, and the call or offer it
    changed, for a link. A change to the member's own data (#253, ``own_drafts``) has no call:
    ``event_id`` is None, and ``link`` is where to see it, as (path, label)."""

    event_id: int | None
    text: str
    offer: bool = False
    link: tuple[str, str] | None = None
    told: str | None = None
    """``text`` with each person it names as ``person`` of their member ID, when it names anyone:
    what the conversation records (#363), with the conversation's labels, never a name."""


def _call_words(event: Event, today: date) -> tuple[str, str]:
    """The call's day and meal in words, such as ("today", "dinner")."""
    return day_words(event.day, today), event.slot.value


def _joined(ctx: CallContext, actor: Member, mine: Response | None, now: datetime) -> Response | None:
    """``actor``'s answer once they join late, if they need to and may (``check_can_join_late``,
    which raises otherwise), or None when they're in already."""
    if not check_can_join_late(ctx.event, actor, mine):
        return None
    return with_late_join(mine, actor.id, now)


def predicted_answer(
    ctx: CallContext, actor: Member, kind: DraftKind, payload: Mapping[str, Any], now: datetime
) -> Response | None:
    """The answer a call action leaves, by the rules its use case applies: ``respond``,
    ``offer_role``, ``offer_going_out``, ``save_details``, ``guests.answer_for``, or
    ``claim_coordinator``. None for an action that changes no answer. Under the call's lock,
    exactly what the use case will save."""
    whose = int(payload["guest_id"]) if kind is DraftKind.GUEST_ANSWER else actor.id
    mine = ctx.response_of(whose)
    if kind is DraftKind.ANSWER:
        return with_usual_offers(with_status(mine, whose, Status(str(payload["status"])), now), actor)
    if kind is DraftKind.ROLE:
        return with_offer(mine, whose, RoleOffer(str(payload["role"])), bool(payload["offered"]), now) or mine
    if kind is DraftKind.GO_OUT:
        going = with_going_out(mine, whose, bool(payload["on"]), now)
        if going is None:
            return mine
        return with_usual_offers(going, actor) if payload["on"] else going
    if kind is DraftKind.SUGGESTION:
        active = [i.id for i in ctx.items.values() if i.active]
        details = check_details(details_with(ctx, mine, whose, int(payload["item_id"])), active_item_ids=active)
        new = with_details(mine, whose, details, now)
        return new if mine is not None else with_usual_offers(new, actor)
    if kind is DraftKind.GUEST_ANSWER:
        if payload.get("status"):
            return with_status(mine, whose, Status(str(payload["status"])), now)
        role = RoleOffer(str(payload["role"]))
        return with_offer(mine, whose, role, bool(payload["offered"]), now) or mine
    if kind is DraftKind.COORDINATE:
        return with_coordinating(ctx.event, mine, whose, now)
    return None


def nominations_now(ctx: CallContext, actor: Member, kind: DraftKind, payload: Mapping[str, Any], now: datetime) -> str:
    """What a call action would do now to whether the call has a live nomination (#57,
    ``nominations_change``), which messages people."""
    if payload.get("join_late"):
        return ""
    changed = predicted_answer(ctx, actor, kind, payload, now)
    return nominations_change(ctx.event, ctx.nominations, ctx.responses, changed)


def saying_nominations(spec: DraftSpec, change: str) -> DraftSpec:
    """``spec`` with ``change`` in its payload, so it's never done at once (``acts_directly``), and
    a line on its card that says who hears. ``change`` is ``nominations_change``'s."""
    lines = (*spec.lines, NOMINATIONS_LINES[change]) if change else spec.lines
    return replace(spec, payload={**spec.payload, "nominations": change}, lines=lines)


def check_nominations(payload: Mapping[str, Any], change: str) -> None:
    """**Confirm**'s check that a draft messages nobody its card didn't say it would (#57):
    ``change`` is what it does to the call's nominations now. A draft from before this rule has
    no ``nominations``, and confirms as it did."""
    if change and "nominations" in payload and change != payload["nominations"]:
        raise EventRuleViolation(NOMINATIONS_CHANGED, code="stale_draft")


def _with_nominations(ctx: CallContext, actor: Member, spec: DraftSpec, now: datetime) -> DraftSpec:
    return saying_nominations(spec, nominations_now(ctx, actor, spec.kind, spec.payload, now))


# Answers and joining late ------------------------------------------------------------------------


async def answer(
    db: AsyncSession, actor: Member, event: Event, status: Status, *, today: date, now: datetime
) -> DraftSpec:
    """In, out, or maybe (``calls.respond``) while answers are open. An In while voting is
    joining late (``calls.join_late``); anything else then gets ``respond``'s refusal."""
    ctx = await load(db, event)
    event = ctx.event
    mine = ctx.response_of(actor.id)
    when, slot = _call_words(event, today)
    if event.state is EventState.VOTING and status is Status.IN:
        if _joined(ctx, actor, mine, now) is None:
            raise ToolRefusal(NOTHING_TO_DO)
        lines = answer_lines(status, slot=event.slot, when=when, join_late=True, vote_counts=late_vote_counts(mine))
        title = f"Join {when}'s {slot} call late"
        return DraftSpec(DraftKind.ANSWER, {"status": status.value, "join_late": True}, title, lines, event)
    check_can_respond(event, actor)
    if mine is not None and mine.status is status and mine.away_until is None:
        raise ToolRefusal(NOTHING_TO_DO)
    base = with_status(mine, actor.id, status, now)
    coordinating = drops_coordinating(event, base)
    lines = answer_lines(
        status,
        slot=event.slot,
        when=when,
        usual_offers=with_usual_offers(base, actor).offers != base.offers,
        withdraws_roles=status is Status.OUT and mine is not None and bool(mine.offers),
        coordinating=coordinating,
    )
    word = {Status.IN: "In", Status.OUT: "Out", Status.MAYBE: "Maybe"}[status]
    title = f"Answer {word} for {when}'s {slot} call"
    payload = {"status": status.value, "join_late": False, "coordinating": coordinating}
    return _with_nominations(ctx, actor, DraftSpec(DraftKind.ANSWER, payload, title, lines, event), now)


# Votes -------------------------------------------------------------------------------------------


FREE_TEXT_PICK = "a member's own idea"
"""How a pick typed as free text reads to the model, by its ``pick`` handle: its text is what a
member wrote, and can carry anything, such as someone's name."""


def pick_name(ctx: CallContext, pick: Proposal) -> str:
    """A pick as the model may see it: its catalog item's name, or ``FREE_TEXT_PICK``."""
    if pick.item_id is not None and pick.item_id in ctx.items:
        return ctx.items[pick.item_id].name
    return FREE_TEXT_PICK


PICK_CHANGED = "The picks changed since the draft, so nothing changed. Ask the assistant for a new draft."


def pick_payload(pick: Proposal) -> dict[str, Any]:
    """How a vote or decide draft names its pick: the pick's ID, and the catalog item it was, so
    Confirm can tell the pick is still the one the card named (``check_same_pick``, #330)."""
    return {"proposal_id": pick.id, "item_id": pick.item_id}


def check_same_pick(ctx: CallContext, payload: Mapping[str, Any]) -> Proposal:
    """The pick a vote or decide draft names, refused with ``PICK_CHANGED`` unless the call still
    has it, naming the same catalog item (#330). A shuffle or a re-run replaces picks, and the
    draft card names a place, so Confirm must never act on another one. A free-text pick, with no
    item, may since have become an offer's item for the same place (``take_over``). A draft
    written before ``item_id`` was in it is checked by ID alone, as it was."""
    pick = ctx.proposal(int(payload["proposal_id"]))
    item_id = payload.get("item_id")
    if pick is None or (item_id is not None and pick.item_id != int(item_id)):
        raise EventRuleViolation(PICK_CHANGED, code="stale_draft")
    return pick


def find_pick(ctx: CallContext, handle: int, name: str, mode: Mode | None) -> tuple[Proposal, str]:
    """The pick ``handle`` names (``look_up_call``'s ``pick``), or else the one pick with that
    name and mode, with how the draft names it: the name the member gave for a free-text pick
    found by name, since those are their own words, and ``FREE_TEXT_PICK`` otherwise."""
    if handle:
        found = [p for p in ctx.picks if p.id == handle]
    else:
        found = [
            p
            for p in ctx.picks
            if name_key(cc.item_info(ctx, p).name) == name_key(name) and (mode is None or p.mode is mode)
        ]
    if len(found) != 1:
        raise ToolRefusal(NO_SUCH_PROPOSAL)
    pick = found[0]
    shown = pick_name(ctx, pick)
    if shown == FREE_TEXT_PICK and not handle:
        shown = " ".join(name.split())
    return pick, shown


async def vote(
    db: AsyncSession,
    actor: Member,
    event: Event,
    name: str,
    mode: Mode | None,
    *,
    handle: int = 0,
    voting: bool,
    today: date,
    now: datetime,
) -> DraftSpec:
    """A vote for one of the call's picks (``calls.vote``), or taking it back (``calls.unvote``).
    Someone who isn't in joins late first, as the button that asks them does (``join_late``);
    a coordinator who isn't in votes without joining, as they always could. A call that isn't
    voting, or waits for a choice on going out (#57), gets ``check_can_vote``'s refusal before any
    pick is looked up, so it never says which picks a call has."""
    ctx = await load(db, event)
    event = ctx.event
    mine = ctx.response_of(actor.id)
    if event.state is not EventState.VOTING or event.choosing_going_out:
        check_can_vote(event, actor, mine)
    pick, item = find_pick(ctx, handle, name, mode)
    voted = actor.id in ctx.votes.get(pick.id, [])
    seen, join_late = mine, False
    already_in = (mine is not None and mine.is_in) or (actor.active and is_coordinator(event, actor))
    if voting and not already_in:
        seen = _joined(ctx, actor, mine, now)
        join_late = seen is not None
    check_can_vote(event, actor, seen)
    if voted is voting:
        raise ToolRefusal(NOTHING_TO_DO)
    lines = vote_lines(item, pick.mode, vote=voting, join_late=join_late, vote_counts=counts_vote(seen))
    label = pick_words(item, pick.mode)
    title = f"Vote for {label}" if voting else f"Take back your vote for {label}"
    payload = {**pick_payload(pick), "vote": voting, "join_late": join_late, "name": item}
    return DraftSpec(DraftKind.VOTE, payload, title, lines, event)


# Suggestions -------------------------------------------------------------------------------------


async def _item(db: AsyncSession, actor: Member, name: str) -> CatalogItem:
    found = [i for i in await CatalogRepository(db).items(actor.household_id) if i.active and i.key == name_key(name)]
    if len(found) != 1:
        raise ToolRefusal(NO_SUCH_ITEM)
    return found[0]


def details_with(ctx: CallContext, mine: Response | None, member_id: int, add: int) -> Details:
    """The member's Details with ``add`` among their suggestions, everything else as it is."""
    theirs = [s for s in ctx.suggestions if s.member_id == member_id]
    return Details(
        eat_from=mine.eat_from if mine else None,
        eat_until=mine.eat_until if mine else None,
        suggestion_item_ids=(*(s.item_id for s in theirs if s.item_id is not None), add),
        suggestion_texts=tuple(s.free_text for s in theirs if s.free_text),
        note=mine.note if mine else None,
    )


async def suggestion(
    db: AsyncSession, actor: Member, event: Event, name: str, *, today: date, now: datetime
) -> DraftSpec:
    """A catalog item added to the member's suggestions (``calls.save_details``), while answers
    are open. A suggestion has no filter: ranking weighs it, and the vote's filters still apply."""
    ctx = await load(db, event)
    event = ctx.event
    check_can_respond(event, actor)
    item = await _item(db, actor, name)
    mine = ctx.response_of(actor.id)
    if any(s.member_id == actor.id and s.item_id == item.id for s in ctx.suggestions):
        raise ToolRefusal(NOTHING_TO_DO)
    active = [i.id for i in ctx.items.values() if i.active]
    check_details(details_with(ctx, mine, actor.id, item.id), active_item_ids=active)
    when, slot = _call_words(event, today)
    lines = suggestion_lines(item.name, slot=event.slot, when=when, counts_in=mine is None)
    title = f"Suggest {item.name} for {when}'s {slot} call"
    spec = DraftSpec(DraftKind.SUGGESTION, {"item_id": item.id, "name": item.name}, title, lines, event)
    return _with_nominations(ctx, actor, spec, now)


# Roles -------------------------------------------------------------------------------------------


async def role(
    db: AsyncSession, actor: Member, event: Event, offered_role: RoleOffer, *, offered: bool, today: date, now: datetime
) -> DraftSpec:
    """Offering a role, or giving it up (``calls.offer_role``). While voting, someone who isn't in
    joins late first, in the same use case (``offer_role``'s ``join_late``), as a late joiner may
    then offer one."""
    ctx = await load(db, event)
    event = ctx.event
    mine = ctx.response_of(actor.id)
    seen, join_late = mine, False
    if offered and event.state is EventState.VOTING and (mine is None or not mine.is_in):
        seen = _joined(ctx, actor, mine, now)
        join_late = seen is not None
    check_can_offer_role(event, actor, seen)
    has = seen is not None and offered_role in seen.offers
    if has is offered:
        raise ToolRefusal(NOTHING_TO_DO)
    when, slot = _call_words(event, today)
    lines = role_lines(
        offered_role,
        offered=offered,
        slot=event.slot,
        when=when,
        join_late=join_late,
        vote_counts=late_vote_counts(mine),
        counts_in=offered and not join_late and (seen is None or seen.status is Status.OUT),
    )
    doing = ROLE_DOING[offered_role]
    title = f"Offer to {doing} for {when}'s {slot} call" if offered else f"Stop offering to {doing}"
    payload = {"role": offered_role.value, "offered": offered, "join_late": join_late}
    return _with_nominations(ctx, actor, DraftSpec(DraftKind.ROLE, payload, title, lines, event), now)


# I'll go out (#57) -------------------------------------------------------------------------------


async def go_out(db: AsyncSession, actor: Member, event: Event, *, on: bool, today: date, now: datetime) -> DraftSpec:
    """Turning **I'll go out** on or off (``calls.offer_going_out``), while answers are open, by
    its rules: on needs a live nomination, counting the member's own if this counts them in."""
    ctx = await load(db, event)
    event = ctx.event
    check_can_respond(event, actor)
    mine = ctx.response_of(actor.id)
    going = with_going_out(mine, actor.id, on, now)
    if going is None:
        raise ToolRefusal(NOTHING_TO_DO)
    usual = with_usual_offers(going, actor) if on else going
    if on:
        others = [r for r in ctx.responses if r.member_id != actor.id]
        check_can_go_out(actor, live(ctx.nominations, [*others, usual]))
    when, slot = _call_words(event, today)
    lines = go_out_lines(
        on=on,
        slot=event.slot,
        when=when,
        counts_in=on and going.is_in and (mine is None or not mine.is_in),
        maybe=going.status is Status.MAYBE,
        usual_offers=usual.offers != going.offers,
    )
    title = f"Turn {'on' if on else 'off'} {ILL_GO_OUT} for {when}'s {slot} call"
    return _with_nominations(ctx, actor, DraftSpec(DraftKind.GO_OUT, {"on": on}, title, lines, event), now)


# Taking back an offer ----------------------------------------------------------------------------


async def own_offer(db: AsyncSession, actor: Member, slot: Slot | None, day: date | None, *, today: date) -> Event:
    """The member's own open offer for ``slot`` on ``day``, either of which may be None for any.
    With several, ``ToolRefusal`` lists them and asks which."""
    events = EventRepository(db)
    if slot is not None:
        found = await events.offers_for(actor.household_id, slot, day or today)
    else:
        found = [e for e in await events.for_today(actor.household_id, today) if day is None or e.day == day]
    mine = [e for e in found if e.is_offer and e.created_by == actor.id and e.state.is_open]
    if len(mine) == 1:
        return mine[0]
    if not mine:
        raise ToolRefusal(NO_OPEN_OFFER)
    listed = "; ".join(f"{e.slot.value} on {e.day.isoformat()} ({day_words(e.day, today)})" for e in mine)
    raise ToolRefusal(
        f"The member has several open offers: {listed}. Ask which, then call again with its slot and day."
    )


async def offer_off(db: AsyncSession, actor: Member, offer: Event, *, today: date) -> DraftSpec:
    """Taking back the member's own offer: calling it off as its offerer (``calls.cancel_call``)."""
    ctx = await load(db, offer)
    check_can_cancel(ctx.event, actor)
    item = ctx.items.get(offer.decided_item_id) if offer.decided_item_id is not None else None
    name = item.name if item is not None else "your offer"
    when, slot = _call_words(offer, today)
    title = f"Take back your {slot} offer of {name} for {when}"
    return DraftSpec(DraftKind.OFFER_OFF, {}, title, offer_off_lines(item=name, slot=offer.slot, when=when), offer)


# Guests (#38) ------------------------------------------------------------------------------------


async def _needs(db: AsyncSession, actor: Member, names: Sequence[str]) -> dict[int, str]:
    """The dietary tags ``names`` name, by ID, with the tags' own names."""
    tags = [t for t in await CatalogRepository(db).tags(actor.household_id) if t.kind is TagKind.DIETARY]
    found: dict[int, str] = {}
    for wanted in names:
        tag = next((t for t in tags if name_key(t.name) == name_key(wanted)), None)
        if tag is None:
            known = ", ".join(sorted((t.name for t in tags), key=name_key)) or "none"
            raise ToolRefusal(f"Dietary needs are the household's dietary tags: {known}.")
        found[tag.id] = tag.name
    return found


async def invite_guest(
    db: AsyncSession, actor: Member, event: Event, name: str, needs: Sequence[str], *, today: date
) -> DraftSpec:
    """Inviting a guest by the name the member wrote, while answers are open (``guests.invite``).
    The draft is the same whether the household has a saved guest by that name, and whether one
    is invited already or has Slack: the model must not learn who housemates invited. Only a
    guest the member invited themselves gets ``NOTHING_TO_DO``. Confirm picks the saved guest
    or a new one (``confirm``), and the card shows the service's refusal, such as a guest
    someone else invited already."""
    ctx = await load(db, event)
    event = ctx.event
    check_can_invite(event, actor)
    typed = " ".join(name.split())
    named = await _needs(db, actor, needs)
    dietary = [t.id for t in await CatalogRepository(db).tags(actor.household_id) if t.kind is TagKind.DIETARY]
    check_guest_input(GuestInput(typed, frozenset(named)), dietary_tag_ids=dietary)
    mine = [g for g in _invited_by(ctx, actor) if g.display_name.casefold() == typed.casefold()]
    if mine:
        raise ToolRefusal(NOTHING_TO_DO)
    when, slot = _call_words(event, today)
    lines = invite_lines(typed, needs=named.values(), slot=event.slot, when=when)
    payload = {"name": typed, "needs": sorted(named)}
    return DraftSpec(DraftKind.GUEST, payload, f"Invite {typed} to {when}'s {slot} call", lines, event)


def _invited_by(ctx: CallContext, actor: Member) -> list[Member]:
    """The guests ``actor`` invited to ``ctx``'s call."""
    return [g for g in ctx.members.values() if g.is_guest and ctx.invitations.get(g.id, -1) == actor.id]


async def guest_answer(
    db: AsyncSession,
    actor: Member,
    event: Event,
    name: str,
    *,
    status: Status | None,
    offered_role: RoleOffer | None,
    offered: bool,
    today: date,
    now: datetime,
) -> DraftSpec:
    """In or out, or a role, for a guest the member invited who has no Slack
    (``guests.answer_for``). Only their inviter answers for them through the assistant: an
    admin's power to answer for anyone's guest is never a tool's."""
    ctx = await load(db, event)
    event = ctx.event
    typed = " ".join(name.split())
    # Only the member's own guests without Slack are candidates, so every other guest, a
    # housemate's or one with Slack, looks the same as no guest at all.
    found = [
        g
        for g in _invited_by(ctx, actor)
        if can_answer_for(g, actor, ctx.invitations[g.id]) and g.display_name.casefold() == typed.casefold()
    ]
    if not found:
        raise ToolRefusal(NO_SUCH_GUEST)
    if len(found) > 1:
        raise ToolRefusal(TWO_OF_YOURS)
    guest = found[0]
    check_can_respond(event, guest, invited=True)
    current = ctx.response_of(guest.id)
    if status is not None:
        if current is not None and current.status is status:
            raise ToolRefusal(NOTHING_TO_DO)
    elif offered_role is not None and with_offer(current, guest.id, offered_role, offered, now) in (None, current):
        raise ToolRefusal(NOTHING_TO_DO)
    when, _ = _call_words(event, today)
    lines = guest_answer_lines(
        typed,
        status=status,
        role=offered_role,
        offered=offered,
        withdraws_roles=status is Status.OUT and current is not None and bool(current.offers),
        slot=event.slot,
        when=when,
    )
    if status is not None:
        title = f"Answer {status.value.capitalize()} for {typed}"
    else:
        doing = ROLE_DOING[offered_role or RoleOffer.COOK]
        title = f"Offer {typed} to {doing}" if offered else f"Stop offering {typed} to {doing}"
    payload = {
        "guest_id": guest.id,
        "name": typed,
        "status": status.value if status else None,
        "role": offered_role.value if offered_role else None,
        "offered": offered,
    }
    return DraftSpec(DraftKind.GUEST_ANSWER, payload, title, lines, event)


def _own_guest(ctx: CallContext, actor: Member, name: str, *, without_slack: bool = False) -> Member:
    """The one guest the member invited to this call by ``name``. Every other guest, invited by a
    housemate or by nobody, reads as ``NOT_YOUR_GUEST``. With ``without_slack``, so does the
    member's own guest with Slack, as in ``guest_answer``."""
    typed = " ".join(name.split()).casefold()
    mine = (g for g in _invited_by(ctx, actor) if not (without_slack and g.is_registered_guest))
    found = [g for g in mine if g.display_name.casefold() == typed]
    if not found:
        raise ToolRefusal(NOT_YOUR_GUEST)
    if len(found) > 1:
        raise ToolRefusal(TWO_GUESTS)
    return found[0]


async def uninvite_guest(db: AsyncSession, actor: Member, event: Event, name: str, *, today: date) -> DraftSpec:
    """Taking a guest the member invited off the call while answers are open (``guests.uninvite``).
    Only the inviter: an admin's power to take off anyone's guest is never a tool's."""
    ctx = await load(db, event)
    event = ctx.event
    check_can_invite(event, actor)
    guest, typed = _own_guest(ctx, actor, name), " ".join(name.split())
    when, slot = _call_words(event, today)
    lines = guest_off_lines(typed, slot=event.slot, when=when)
    payload = {"guest_id": guest.id, "name": typed}
    return DraftSpec(DraftKind.GUEST_OFF, payload, f"Take {typed} off {when}'s {slot} call", lines, event)


async def guest_needs(
    db: AsyncSession, actor: Member, event: Event, name: str, add: Sequence[str], remove: Sequence[str], *, today: date
) -> DraftSpec:
    """Changing the dietary needs of a guest the member invited, while answers are open
    (``guests.set_invited_guest_needs``, FR-57, #400): needs to add and to take off, by the
    household's dietary tags. Always a draft: needs are hard constraints, and they change the
    saved guest for every call. Nothing the model reads holds the guest's stored needs (ADR
    0009): the lines say only what the member asked to change, and the payload, which keeps the
    needs as they were for Confirm's check, never goes to the model. A guest with Slack, who
    changes their own needs, reads as no guest of the member's at all, as in ``guest_answer``:
    the model never learns who has Slack."""
    ctx = await load(db, event)
    event = ctx.event
    guest, typed = _own_guest(ctx, actor, name, without_slack=True), " ".join(name.split())
    check_can_change_guest_needs(event, actor, guest, ctx.invitations.get(guest.id))
    added, removed = await _needs(db, actor, add), await _needs(db, actor, remove)
    if not added and not removed:
        raise ToolRefusal("Name at least one dietary need to add or take off.")
    if set(added) & set(removed):
        raise ToolRefusal("A need can't be both added and taken off. Ask which the member means.")
    lines = guest_needs_lines(typed, add=added.values(), remove=removed.values())
    payload = {
        "guest_id": guest.id,
        "name": typed,
        "before": sorted(guest.dietary_needs),
        "add": sorted(added),
        "remove": sorted(removed),
    }
    return DraftSpec(DraftKind.GUEST_NEEDS, payload, f"Change {typed}'s dietary needs", lines, event)


# Claiming coordinating, and posting a call early (#400) ------------------------------------------


async def coordinate(db: AsyncSession, actor: Member, event: Event, *, today: date, now: datetime) -> DraftSpec:
    """**I'll coordinate** (``calls.claim_coordinator``): the member coordinates the call, which
    puts them in, or, while voting, joins them late first. Always a draft: the call's messages
    tell everyone, and nothing takes it back but a hand-off."""
    ctx = await load(db, event)
    event = ctx.event
    if is_coordinator(event, actor):
        raise ToolRefusal(NOTHING_TO_DO)
    check_claim_coordinator(event, actor, mine=ctx.response_of(actor.id))
    joins = _coordinate_joins(ctx, actor)
    when, slot = _call_words(event, today)
    lines = coordinate_lines(slot=event.slot, when=when, joins=joins)
    payload = {"state": event.state.value, "joins": joins}
    spec = DraftSpec(DraftKind.COORDINATE, payload, f"Coordinate {when}'s {slot} call", lines, event)
    return _with_nominations(ctx, actor, spec, now)  # In can bring back their own nomination (#57)


def _coordinate_joins(ctx: CallContext, actor: Member) -> str:
    """How claiming coordinating puts the member in, as the card says: not at all when they're
    in already, by answering In while answers are open, or by joining late while voting."""
    mine = ctx.response_of(actor.id)
    if mine is not None and mine.is_in:
        return ""
    return JOINS_LATE if ctx.event.state is EventState.VOTING else JOINS_IN


async def post_call(db: AsyncSession, actor: Member, slot: Slot, day: date, *, today: date, now: datetime) -> DraftSpec:
    """Posting a call early (``calls.post_now``, #59), such as tomorrow's lunch the evening
    before. With no call for that day yet, the draft starts one and posts it at once, as the
    web's **Post now** and Slack's ``/dinnerbell call ... now`` do (``start_call``'s rules,
    then ``post_now``). Always a draft: it posts to the channel."""
    event = await EventRepository(db).call_for(actor.household_id, slot, day)
    if event is None:
        spec = await start_call(db, actor, slot, day, today=today, now=now)
        when = day_words(day, today)
        lines = call_lines(slot=slot, when=when, now=day == today, restart=False, post_now=True)
        payload = {**spec.payload, "post_now": True}
        return DraftSpec(DraftKind.CALL, payload, f"Start and post {when}'s {slot.value} call now", lines, None)
    if event.state is EventState.CANCELLED:
        raise ToolRefusal(CALLED_OFF_TO_POST)
    if not check_can_post_now(event, actor, now=now):
        raise ToolRefusal(POSTED_ALREADY)
    when = day_words(day, today)
    lines = post_now_lines(slot=slot, when=when)
    return DraftSpec(DraftKind.POST_NOW, {}, f"Post {when}'s {slot.value} call now", lines, event)


# Ad-hoc calls (FR-3) -----------------------------------------------------------------------------


async def start_call(
    db: AsyncSession, actor: Member, slot: Slot, day: date, *, today: date, now: datetime, any_time: bool = False
) -> DraftSpec:
    """An ad-hoc call for ``slot`` on ``day`` (``calls.start_call``), or the called-off one
    started again, by ``start_call``'s rules. ``any_time``, on a test instance (#60), lifts the
    too-late rule for a restart, as ``start_call``'s ``instance_label`` does."""
    check_ad_hoc_day(day, today)
    existing = await EventRepository(db).call_for(actor.household_id, slot, day)
    if existing is not None:
        ctx = await load(db, existing)
        check_restart(ctx.event, today, now=now, too_late_after=ctx.too_late_for(today), any_time=any_time)
    try:
        await lifecycle.check_no_replacing_offer(db, actor.household_id, slot, day)
    except lifecycle.OfferedInstead:
        raise ToolRefusal(OFFER_STANDS_IN) from None
    when = day_words(day, today)
    restart = existing is not None
    lines = call_lines(slot=slot, when=when, now=day == today, restart=restart)
    title = f"Start the {slot.value} call for {when} again" if restart else f"Start a {slot.value} call for {when}"
    return DraftSpec(DraftKind.CALL, {"slot": slot.value, "day": day.isoformat()}, title, lines, existing)


async def confirm_call(
    db: AsyncSession,
    actor: Member,
    draft: Draft,
    *,
    today: date,
    now: datetime,
    use: Callable[[], Awaitable[None]],
    instance_label: str = "",
) -> ActionConfirmed:
    """**Confirm** on an ad-hoc call: ``calls.start_call``, which takes the write lock itself and
    runs ``use`` in its transaction before it starts the call, after checking the call is still
    what the card said: a called-off call's run, or, for a new call, that none exists now, so a
    card that says it starts a call never restarts one someone started and called off meanwhile.
    A refusal leaves the draft unused. ``instance_label`` is ``start_call``'s, from the config."""
    slot, day = Slot(str(draft.payload["slot"])), date.fromisoformat(str(draft.payload["day"]))

    async def expect() -> None:
        events = EventRepository(db)
        if draft.event_id is not None:
            event = await events.get(actor.household_id, draft.event_id)
            if event is None:
                raise NotFound(cc.NO_SUCH_CALL)
            check_run(event, draft.run)
        elif await events.call_for(actor.household_id, slot, day) is not None:
            raise EventRuleViolation(
                f"There's a {slot.value} call for that day now. Ask the assistant for a new draft.", code="stale_draft"
            )
        await use()

    event = await calls.start_call(db, actor, slot, day, now=now, expect=expect, instance_label=instance_label)
    when = day_words(day, today)
    if draft.payload.get("post_now"):
        # The call exists now, as on the web. A refusal to post leaves it started, so the result
        # still says so, and the conversation records the start (``drafts._record``).
        try:
            await calls.post_now(db, actor, event.id, run=event.run, now=now)
        except EventRuleViolation as exc:
            reason = str(exc).rstrip(".")
            reason = reason[:1].lower() + reason[1:]
            text = f"Started the {slot.value} call for {when}; it posts at the usual time because {reason}."
            return ActionConfirmed(event.id, text)
        return ActionConfirmed(event.id, f"Confirmed. The {slot.value} call for {when} is started and posted.")
    return ActionConfirmed(event.id, f"Confirmed. The {slot.value} call for {when} is started.")


NOMINATIONS_CHANGED = (
    "The places nominated to go out to changed since the draft, so this would message people now. Nothing changed. "
    "Ask the assistant for a new draft."
)
CHANGED_SINCE = "That changed since the draft. Ask the assistant for a new draft."


async def _confirm_guest_needs(
    db: AsyncSession, actor: Member, event: Event, payload: Mapping[str, Any], *, now: datetime
) -> ActionConfirmed:
    """A guest's needs, only while they're as the draft showed them: someone else may have
    changed them since, such as the guest or an admin, and the card's "from" would be wrong."""
    guest_id, name = int(payload["guest_id"]), str(payload["name"])
    guest = (await load(db, event)).members.get(guest_id)
    if guest is None or sorted(guest.dietary_needs) != list(payload["before"]):
        raise EventRuleViolation(CHANGED_SINCE, code="stale_draft")
    needs = (guest.dietary_needs | {int(n) for n in payload["add"]}) - {int(n) for n in payload["remove"]}
    try:
        await guest_service.set_invited_guest_needs(db, actor, event.id, guest_id, needs, now=now)
    except InvalidMemberInput as exc:  # such as a dietary tag deleted since: the card shows it
        raise EventRuleViolation(str(exc), code="invalid_guest") from None
    return ActionConfirmed(event.id, f"Confirmed. {name}'s dietary needs are saved.")


# Confirm -----------------------------------------------------------------------------------------


async def drafted_call(db: AsyncSession, actor: Member, draft: Draft) -> Event:
    """The call ``draft`` was made against, in the same run (``check_run``)."""
    if draft.event_id is None:  # pragma: no cover - every call action names its call
        raise NotFound(cc.NO_SUCH_CALL)
    event = await EventRepository(db).get(actor.household_id, draft.event_id)
    if event is None:
        raise NotFound(cc.NO_SUCH_CALL)
    check_run(event, draft.run)
    return event


async def confirm(db: AsyncSession, actor: Member, draft: Draft, *, today: date, now: datetime) -> ActionConfirmed:
    """Run the use case ``draft`` stands for, as ``actor``, who is ``tool_actor`` of its member.
    The caller holds the write lock and used the draft in it; the use case locks the call in
    the same transaction and commits both, or rolls both back. A draft for another run of the
    call gets ``check_run``'s refusal first, as a stale Slack card does. A role that joins late
    first does so inside ``offer_role``'s lock, so a refusal rolls back the late join too."""
    event = await drafted_call(db, actor, draft)
    run, payload = draft.run, draft.payload
    when, slot = _call_words(event, today)
    if "nominations" in payload and draft.kind is not DraftKind.COORDINATE:  # which checks its own first
        check_nominations(payload, nominations_now(await load(db, event), actor, draft.kind, payload, now))
    if draft.kind is DraftKind.ANSWER:
        status = Status(str(payload["status"]))
        if payload.get("join_late"):
            if await calls.join_late(db, actor, event.id, run=run, now=now):
                return ActionConfirmed(event.id, f"Confirmed. You joined {when}'s {slot} call late.")
            return ActionConfirmed(event.id, f"You're in {when}'s {slot} call already, so nothing changed.")
        await calls.respond(db, actor, event.id, status, run=run, now=now)
        word = {Status.IN: "in for", Status.OUT: "out of", Status.MAYBE: "a maybe for"}[status]
        return ActionConfirmed(event.id, f"Confirmed. You're {word} {when}'s {slot} call.")
    if draft.kind is DraftKind.VOTE:
        proposal_id, name = check_same_pick(await load(db, event), payload).id, str(payload["name"])
        if payload.get("vote"):
            await calls.vote(db, actor, event.id, proposal_id, join_late=bool(payload.get("join_late")), now=now)
            return ActionConfirmed(event.id, f"Confirmed. Your vote for {name} is in.")
        await calls.unvote(db, actor, event.id, proposal_id, now=now)
        return ActionConfirmed(event.id, f"Confirmed. You took back your vote for {name}.")
    if draft.kind is DraftKind.SUGGESTION:
        ctx = await load(db, event)
        details = details_with(ctx, ctx.response_of(actor.id), actor.id, int(payload["item_id"]))
        await calls.save_details(db, actor, event.id, details, run=run, now=now)
        return ActionConfirmed(event.id, f"Confirmed. {payload['name']} is one of your suggestions.")
    if draft.kind is DraftKind.ROLE:
        chosen, offered = RoleOffer(str(payload["role"])), bool(payload["offered"])
        late = bool(payload.get("join_late"))
        await calls.offer_role(db, actor, event.id, chosen, offered, join_late=late, run=run, now=now)
        doing = ROLE_DOING[chosen]
        done = f"You're down to {doing}" if offered else f"You're no longer down to {doing}"
        return ActionConfirmed(event.id, f"Confirmed. {done} for {when}'s {slot} call.")
    if draft.kind is DraftKind.GO_OUT:
        on = bool(payload["on"])
        answer = await calls.offer_going_out(db, actor, event.id, on, run=run, now=now)
        maybe = f" {MAYBE_GO_OUT}" if on and answer is not None and answer.status is Status.MAYBE else ""
        return ActionConfirmed(
            event.id, f"Confirmed. {ILL_GO_OUT} is {'on' if on else 'off'} for {when}'s {slot} call.{maybe}"
        )
    if draft.kind is DraftKind.OFFER_OFF:
        await calls.cancel_call(db, actor, event.id, run=run, now=now)
        return ActionConfirmed(event.id, "Confirmed. Your offer is called off.", offer=True)
    if draft.kind is DraftKind.GUEST:
        name = str(payload["name"])
        needs = frozenset(int(n) for n in payload.get("needs", []))
        saved = [g for g in await guest_service.saved_guests(db, actor) if g.display_name.casefold() == name.casefold()]
        if len(saved) > 1:
            raise EventRuleViolation(SAME_NAME, code="same_name")
        guest_id = saved[0].id if saved else None
        new_guest = None if guest_id is not None else GuestInput(name, needs)
        try:
            await guest_service.invite(
                db,
                actor,
                event.id,
                guest_id=guest_id,
                new_guest=new_guest,
                run=run,
                now=now,
            )
        except InvalidMemberInput as exc:  # such as a dietary tag deleted since: the card shows it
            raise EventRuleViolation(str(exc), code="invalid_guest") from None
        return ActionConfirmed(event.id, f"Confirmed. {name} is invited to {when}'s {slot} call.")
    if draft.kind is DraftKind.GUEST_ANSWER:
        name, raw_status, raw_role = str(payload["name"]), payload.get("status"), payload.get("role")
        guest_status = Status(str(raw_status)) if raw_status else None
        guest_role = RoleOffer(str(raw_role)) if raw_role else None
        await guest_service.answer_for(
            db,
            actor,
            event.id,
            int(payload["guest_id"]),
            status=guest_status,
            role=guest_role,
            offered=bool(payload["offered"]),
            run=run,
            now=now,
        )
        return ActionConfirmed(event.id, f"Confirmed. {name}'s answer for {when}'s {slot} call is saved.")
    if draft.kind is DraftKind.GUEST_OFF:
        await guest_service.uninvite(db, actor, event.id, int(payload["guest_id"]), now=now)
        return ActionConfirmed(event.id, f"Confirmed. {payload['name']} is off {when}'s {slot} call.")
    if draft.kind is DraftKind.GUEST_NEEDS:
        return await _confirm_guest_needs(db, actor, event, payload, now=now)
    if draft.kind is DraftKind.COORDINATE:
        ctx = await load(db, event)
        if ctx.event.state.value != payload["state"]:
            raise EventRuleViolation(CHANGED_SINCE, code="stale_draft")
        if not is_coordinator(ctx.event, actor):  # if they claimed it meanwhile, claiming again changes nothing
            if _coordinate_joins(ctx, actor) != payload["joins"]:
                raise EventRuleViolation(CHANGED_SINCE, code="stale_draft")
            check_claim_coordinator(ctx.event, actor, mine=ctx.response_of(actor.id))  # its reason comes first
            check_nominations(payload, nominations_now(ctx, actor, draft.kind, payload, now))
        await calls.claim_coordinator(db, actor, event.id, run=run, now=now)
        return ActionConfirmed(event.id, f"Confirmed. You coordinate {when}'s {slot} call.")
    if draft.kind is DraftKind.POST_NOW:
        posted = await calls.post_now(db, actor, event.id, run=run, now=now)
        if posted.state is EventState.SCHEDULED:  # pragma: no cover - post_now opens it or refuses
            raise EventRuleViolation(CHANGED_SINCE, code="stale_draft")
        return ActionConfirmed(event.id, f"Confirmed. {when.capitalize()}'s {slot} call is posted.")
    raise NotFound(cc.NO_SUCH_CALL)  # pragma: no cover - CALL_ACTIONS names every kind above
