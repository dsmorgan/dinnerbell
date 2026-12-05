# SPDX-License-Identifier: AGPL-3.0-or-later
"""Going out to eat (#57, ADR 0013): nominate a place, take a nomination back, and choose stay in
or go out after a tie. Answering **Go out** is ``calls.respond`` with ``going_out``; the count at
the deadline and the timeout are ``lifecycle``'s.

Every use case takes the call's lock, checks the rules there, and commits once, as the other call
use cases do (``call_context``).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from dinnerbell.db.catalog import CatalogRepository
from dinnerbell.db.events import NominationRepository, ResponseRepository
from dinnerbell.domain import notifications as note
from dinnerbell.domain.catalog import InvalidCatalogInput, ItemKind, Mode, TagKind, normalize_item_name
from dinnerbell.domain.events import EventRuleViolation, EventState, Proposal, ProposalSource, check_run
from dinnerbell.domain.going_out import (
    ALREADY_NOMINATED,
    DINNERBELL_PICKS_ALREADY,
    DINNERBELL_PICKS_LABEL,
    NO_SUCH_NOMINATION,
    NOMINATIONS_CLOSED,
    NOT_YOUR_NOMINATION,
    Nomination,
    check_can_choose,
    check_can_nominate,
    check_dine_in,
    check_nomination_room,
)
from dinnerbell.domain.guests import GuestAction
from dinnerbell.domain.members import Member
from dinnerbell.services import activity, lifecycle, picks
from dinnerbell.services import call_context as cc
from dinnerbell.services import guests as guest_rules
from dinnerbell.services.call_context import CallContext, load, locked_event, publish
from dinnerbell.services.errors import NotFound
from dinnerbell.services.preferences import group_preferences

NO_CUISINE = "Choose a cuisine for it, so variety and vetoes still work."


def place_name(ctx: CallContext, nomination: Nomination) -> str:
    """A nomination in words: the place's name, or "Let Dinnerbell pick"."""
    if nomination.dinnerbell_picks:
        return DINNERBELL_PICKS_LABEL
    if nomination.item_id is not None:
        item = ctx.items.get(nomination.item_id)
        return item.name if item is not None else "A removed place"
    return nomination.free_text or ""


def as_proposal(ctx: CallContext, nomination: Nomination) -> Proposal:
    """A nomination as the dine-in pick it would be, for the rules picks share."""
    return Proposal(
        0,
        ctx.event.id,
        Mode.DINE_IN,
        0,
        ProposalSource.MEMBER,
        item_id=nomination.item_id,
        free_text=nomination.free_text,
        free_cuisine_id=nomination.free_cuisine_id,
        proposed_by=nomination.member_id,
    )


def _free_name(free_text: str | None) -> str:
    try:
        return normalize_item_name(free_text or "")
    except InvalidCatalogInput as exc:
        raise EventRuleViolation(str(exc), code="invalid_name") from None


async def nominate(
    db: AsyncSession,
    actor: Member,
    event_id: int,
    *,
    item_id: int | None = None,
    free_text: str | None = None,
    cuisine_id: int | None = None,
    dinnerbell_picks: bool = False,
    run: int | None = None,
    now: datetime,
) -> Nomination:
    """Nominate a place to go out to (#57), while answers are open: a catalog restaurant marked
    dine-in (``item_id``), a place by name with its cuisine (``free_text``, ``cuisine_id``; a name
    the catalog has as a dine-in restaurant is that restaurant), or **Let Dinnerbell pick**
    (``dinnerbell_picks``). Like adding a pick (FR-13): the nominator must be in, a place must
    fit everyone who might eat, with the same refusal for a veto or a dietary need (FR-29), each
    place is nominated once, and each member nominates at most 3. Nominating answers the nominator
    **Go out**. Each member who answered **In, at home** gets one message about it."""
    async with locked_event(db, actor.household_id, event_id, now) as event:
        await guest_rules.gate(db, event, actor, GuestAction.PROPOSE)
        check_run(event, run)
        ctx = await load(db, event)
        mine = ctx.response_of(actor.id)
        check_can_nominate(event, actor, mine)
        live = ctx.live_nominations
        check_nomination_room(live, actor)
        candidate: Proposal | None = None
        if dinnerbell_picks:
            if any(n.dinnerbell_picks for n in live):
                raise EventRuleViolation(DINNERBELL_PICKS_ALREADY, code="already_nominated")
        else:
            candidate = await _candidate(db, ctx, actor, item_id, free_text, cuisine_id)
            where = picks.place(ctx, candidate)
            for other in live:
                if not other.dinnerbell_picks and picks.place(ctx, as_proposal(ctx, other)) == where:
                    name = place_name(ctx, other)
                    raise EventRuleViolation(ALREADY_NOMINATED.format(place=name), code="already_nominated")
            group = await group_preferences(db, actor.household_id, ctx.veto_people)
            checked = await lifecycle.as_catalog_item(db, ctx, candidate)
            problem = lifecycle.misfit(ctx, checked, group)
            if problem is not None:
                raise problem
        nomination = await NominationRepository(db).add(
            actor.household_id,
            event.id,
            actor.id,
            item_id=candidate.item_id if candidate is not None else None,
            free_text=candidate.free_text if candidate is not None and candidate.item_id is None else None,
            free_cuisine_id=candidate.free_cuisine_id if candidate is not None and candidate.item_id is None else None,
            dinnerbell_picks=dinnerbell_picks,
            now=now,
        )
        if mine is not None and not mine.going_out:  # nominating answers you Go out
            await ResponseRepository(db).save(actor.household_id, event.id, replace(mine, going_out=True), now)
        ctx = await load(db, event)
        await publish(db, ctx, cc.call_updated(ctx), *nominated(ctx, nomination), now=now)
        activity.action(
            db,
            "nominate",
            event,
            actor,
            item=ctx.items.get(nomination.item_id) if nomination.item_id is not None else nomination.free_text,
            item_id=nomination.item_id,
            dinnerbell_picks=dinnerbell_picks,
        )
        return nomination


async def _candidate(
    db: AsyncSession,
    ctx: CallContext,
    actor: Member,
    item_id: int | None,
    free_text: str | None,
    cuisine_id: int | None,
) -> Proposal:
    """The nominated place as a dine-in pick: a catalog item, or a name with its cuisine."""
    base = Proposal(0, ctx.event.id, Mode.DINE_IN, 0, ProposalSource.MEMBER, proposed_by=actor.id)
    if item_id is not None:
        item = ctx.items.get(item_id)
        if item is None:
            raise EventRuleViolation(
                "That isn't in the catalog anymore. Reload the page and try again.", code="not_in_catalog"
            )
        check_dine_in(item)
        return replace(base, item_id=item.id)
    name = _free_name(free_text)
    found = await CatalogRepository(db).item_by_name(ctx.event.household_id, ItemKind.RESTAURANT, name)
    if found is not None and found.active and Mode.DINE_IN in found.modes:
        return replace(base, item_id=found.id)
    tag = ctx.tags.get(cuisine_id) if cuisine_id is not None else None
    if tag is None or tag.kind is not TagKind.CUISINE:
        raise EventRuleViolation(NO_CUISINE, code="no_cuisine")
    return replace(base, free_text=name, free_cuisine_id=tag.id)


def nominated(ctx: CallContext, nomination: Nomination) -> list[note.Notification]:
    """One message to each household member who answered **In, at home**, other than the
    nominator, about ``nomination`` (#57). Guests' answers don't count toward going out."""
    info = cc.event_info(ctx)
    by, place = ctx.person(nomination.member_id), place_name(ctx, nomination)
    told: list[note.Notification] = []
    for response in ctx.responses:
        member = ctx.members.get(response.member_id)
        if member is None or not member.is_member or response.member_id == nomination.member_id:
            continue
        if response.is_in and not response.going_out and not response.late:
            told.append(note.GoingOutNominated(info, ctx.person(member.id), by, place, nomination.id))
    return told


async def withdraw(
    db: AsyncSession, actor: Member, event_id: int, nomination_id: int, *, run: int | None = None, now: datetime
) -> None:
    """Take back your own nomination while answers are open (#57). Your answer stays as it is.
    Taking back the call's last nomination turns every Go out back into **In, at home**: there's
    nowhere to go, and a later nomination then tells them, as it tells anyone in at home."""
    async with locked_event(db, actor.household_id, event_id, now) as event:
        await guest_rules.gate(db, event, actor, GuestAction.PROPOSE)
        check_run(event, run)
        ctx = await load(db, event)
        nomination = next((n for n in ctx.nominations if n.id == nomination_id), None)
        if nomination is None:
            raise NotFound(NO_SUCH_NOMINATION)
        if nomination.member_id != actor.id:
            raise EventRuleViolation(NOT_YOUR_NOMINATION, code="not_yours")
        if event.state is not EventState.COLLECTING:
            raise EventRuleViolation(NOMINATIONS_CLOSED, code="responses_closed")
        await NominationRepository(db).delete(actor.household_id, nomination.id)
        ctx = await load(db, event)
        if not ctx.nominations:
            answers = ResponseRepository(db)
            for response in ctx.responses:
                if response.going_out:
                    await answers.save(actor.household_id, event.id, replace(response, going_out=False), now)
            ctx = await load(db, event)
        await publish(db, ctx, cc.call_updated(ctx), now=now)
        activity.action(db, "withdraw_nomination", event, actor, item_id=nomination.item_id)


async def choose(
    db: AsyncSession, actor: Member, event_id: int, *, out: bool, run: int | None = None, now: datetime
) -> None:
    """After a tie (#57): the coordinator or any admin chooses stay in (``out`` False) or go out,
    while the wait lasts (``going_out.check_can_choose``). ``run``, when given, is the run the
    actor saw. Audited as ``event.going_out_chosen`` (``lifecycle.settle_going_out``)."""
    async with locked_event(db, actor.household_id, event_id, now) as event:
        await guest_rules.gate(db, event, actor, GuestAction.COORDINATE)
        check_run(event, run)
        capacity = check_can_choose(event, actor)
        await lifecycle.settle_going_out(db, event, now, out=out, actor=actor, capacity=capacity.value)
