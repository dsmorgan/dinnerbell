# SPDX-License-Identifier: AGPL-3.0-or-later
"""Going out to eat (#57, ADR 0013): nominate a place, take a nomination back, and choose stay in
or go out after a tie. **I'll go out** is ``calls.offer_going_out``; the count at the deadline and
the timeout are ``lifecycle``'s. An offer to go out on a call taking answers (``offers.post_offer``)
nominates too (``add_nomination``).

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
from dinnerbell.domain.events import (
    Event,
    EventRuleViolation,
    EventState,
    Proposal,
    ProposalSource,
    Status,
    check_can_respond,
    check_run,
    with_status,
    with_usual_offers,
)
from dinnerbell.domain.going_out import (
    ALREADY_NOMINATED,
    DINNERBELL_PICKS_ALREADY,
    NO_SUCH_NOMINATION,
    NOMINATIONS_CLOSED,
    NOT_YOUR_NOMINATION,
    Nomination,
    check_can_choose,
    check_can_nominate,
    check_eat_out,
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
    return cc.nomination_place(ctx, nomination)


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
    """Nominate a place to go out to (#57), while answers are open: a catalog restaurant
    (``item_id``), marked dine-in or not; a place by name (``free_text``), with its cuisine
    (``cuisine_id``) unless the catalog has a restaurant by that name, which it then is; or **Let
    Dinnerbell pick** (``dinnerbell_picks``). Like adding a pick (FR-13): the nominator must be
    in, a place must fit everyone who might eat, with the same refusal for a veto or a dietary
    need (FR-29), each place is nominated once, and each member nominates at most 3. Nominating
    turns on the nominator's **I'll go out**."""
    async with locked_event(db, actor.household_id, event_id, now) as event:
        await guest_rules.gate(db, event, actor, GuestAction.PROPOSE)
        check_run(event, run)
        ctx, nomination = await add_nomination(
            db,
            event,
            actor,
            item_id=item_id,
            free_text=free_text,
            cuisine_id=cuisine_id,
            dinnerbell_picks=dinnerbell_picks,
            now=now,
        )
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


async def add_nomination(
    db: AsyncSession,
    event: Event,
    actor: Member,
    *,
    item_id: int | None = None,
    free_text: str | None = None,
    cuisine_id: int | None = None,
    dinnerbell_picks: bool = False,
    join: bool = False,
    now: datetime,
) -> tuple[CallContext, Nomination]:
    """``nominate``'s checks, writes, and messages, for a caller that holds the call's lock and
    commits. ``join``, for an offer to go out, answers the actor In first, as an offer that
    becomes a pick does; a refusal rolls that back with everything else. Returns the call as it is
    now, and the nomination."""
    ctx = await load(db, event)
    before = ctx.live_nominations
    if join:
        check_can_respond(event, actor)
        answer = with_usual_offers(with_status(ctx.response_of(actor.id), actor.id, Status.IN, now), actor)
        await ResponseRepository(db).save(actor.household_id, event.id, answer, now)
        ctx = await load(db, event)
    mine = ctx.response_of(actor.id)
    check_can_nominate(event, actor, mine)
    live = ctx.live_nominations
    candidate: Proposal | None = None
    if dinnerbell_picks:
        if any(n.dinnerbell_picks for n in live):
            raise EventRuleViolation(DINNERBELL_PICKS_ALREADY, code="already_nominated")
    else:
        candidate = await _candidate(db, ctx, actor, item_id, free_text, cuisine_id)
        where = picks.place(ctx, candidate)
        for other in live:
            if other.dinnerbell_picks or picks.place(ctx, as_proposal(ctx, other)) != where:
                continue
            if other in before:
                raise EventRuleViolation(
                    ALREADY_NOMINATED.format(place=place_name(ctx, other)), code="already_nominated"
                )
            # Their own, which this offer's In brought back: the offer takes its place.
            await NominationRepository(db).delete(actor.household_id, other.id)
            live = [n for n in live if n.id != other.id]
        group = await group_preferences(db, actor.household_id, ctx.veto_people)
        problem = lifecycle.misfit(ctx, await lifecycle.as_catalog_item(db, ctx, candidate), group)
        if problem is not None:
            raise problem
    check_nomination_room(live, actor)
    named = candidate is not None and candidate.item_id is None
    nomination = await NominationRepository(db).add(
        actor.household_id,
        event.id,
        actor.id,
        item_id=candidate.item_id if candidate is not None else None,
        free_text=candidate.free_text if candidate is not None and named else None,
        free_cuisine_id=candidate.free_cuisine_id if candidate is not None and named else None,
        dinnerbell_picks=dinnerbell_picks,
        now=now,
    )
    if mine is not None and not mine.going_out:  # nominating turns on I'll go out
        await ResponseRepository(db).save(actor.household_id, event.id, replace(mine, going_out=True), now)
    ctx = await load(db, event)
    # Only the first place messages people; later ones show in the call message's silent edit.
    told = nominated(ctx, nomination) if not before else []
    await publish(db, ctx, cc.call_updated(ctx), *told, now=now)
    return ctx, nomination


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
        check_eat_out(item)
        return replace(base, item_id=item.id)
    name = _free_name(free_text)
    found = await CatalogRepository(db).item_by_name(ctx.event.household_id, ItemKind.RESTAURANT, name)
    if found is not None:
        check_eat_out(found)
        return replace(base, item_id=found.id)
    tag = ctx.tags.get(cuisine_id) if cuisine_id is not None else None
    if tag is None or tag.kind is not TagKind.CUISINE:
        raise EventRuleViolation(NO_CUISINE, code="no_cuisine")
    return replace(base, free_text=name, free_cuisine_id=tag.id)


def nominated(ctx: CallContext, nomination: Nomination) -> list[note.Notification]:
    """One message to each household member who's in without **I'll go out**, other than the
    nominator, about ``nomination``, the call's only live one (#57). Guests' answers don't count toward going out."""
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
    Taking back the call's last live nomination turns off everyone's **I'll go out**, and tells
    each of them (``call_context.stay_home_unless_nominated``): there's nowhere to go,
    and a later nomination then tells them, as it tells anyone in at home."""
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
        ctx = await cc.stay_home_unless_nominated(db, event, actor, now, why="withdrawn")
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
