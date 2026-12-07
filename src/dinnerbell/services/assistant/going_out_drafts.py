# SPDX-License-Identifier: AGPL-3.0-or-later
"""Going out through the assistant (#57, ADR 0013, spec 6.14): what a call says about it, and
drafts that nominate a place and take back the member's own nomination. **I'll go out** is
``call_drafts.go_out``, and the choice after a tie ``coordinating.choose_out``. An offer to go out,
and adding a place to a vote among places, are ``drafts``'.

Both are always drafts: the first place nominated, and the last one taken back, message people.
Each draft function checks now what its use case would refuse, except whether the place fits
everyone who might eat. While answers are open, who's in can still change, so that waits for
**Confirm**, and the draft says the same whoever answers (FR-29), as an offer's does.

Everyone on the call sees who nominated what and the count each way, on its page and in its
message, so the model reads them too, with people as the conversation's labels. A place a member
typed reads as ``FREE_TEXT_PICK`` with its cuisine, as a typed pick does: its text can carry anything.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from dinnerbell.db.catalog import CatalogRepository
from dinnerbell.domain.assistant_coordinating import clock, plain
from dinnerbell.domain.assistant_drafts import (
    Draft,
    DraftKind,
    day_words,
    nominate_lines,
    nomination_off_lines,
    nomination_words,
)
from dinnerbell.domain.catalog import InvalidCatalogInput, ItemKind, Tag, TagKind, name_key, normalize_item_name
from dinnerbell.domain.events import Event, EventRuleViolation, EventState, GoingOut, is_coordinator
from dinnerbell.domain.going_out import (
    ALREADY_NOMINATED,
    DINNERBELL_PICKS_ALREADY,
    NOMINATIONS_CLOSED,
    STAYING_IN_NOTE,
    Nomination,
    check_can_nominate,
    check_eat_out,
    check_nomination_room,
    count,
)
from dinnerbell.domain.labels import DINNERBELL_PICKS, EATING_OUT, GO_OUT, ILL_GO_OUT, STAY_IN
from dinnerbell.domain.members import Member
from dinnerbell.services import going_out
from dinnerbell.services.assistant.acting import ToolRefusal
from dinnerbell.services.assistant.call_drafts import FREE_TEXT_PICK, ActionConfirmed, DraftSpec, drafted_call
from dinnerbell.services.call_context import CallContext, load

Labeler = Callable[[int], str]

ONE_WAY = "Send a name, or dinnerbell_picks true with an empty name, not both and not neither."
NEEDS_A_CUISINE = (
    "The catalog has no restaurant by that name, so it needs its cuisine, one of the household's: {known}. Ask the "
    "member if they haven't said."
)
NO_CUISINE_TO_TAKE_BACK = "To take a nomination back, leave cuisine empty."
NONE_OF_YOURS = (
    "The member has no nomination like that on this call. They can take back only their own. Call look_up_call for "
    "which are theirs."
)
WHICH_OF_YOURS = "The member nominated more than one place. Ask which to take back, then send its name or number."
MORE_AT_HOME = "More of those in would eat at home, so the household stays in."
CHOSE_HOME = "The answers tied, and the coordinator or an admin chose to stay in."
CHOSE_OUT = "The answers tied, and the coordinator or an admin chose to go out."
WAITED_OUT = "The answers tied, and nobody chose in time, so the household goes out."


# What a call says about going out ---------------------------------------------------------------


def place(ctx: CallContext, nomination: Nomination) -> dict[str, Any]:
    """A nomination's place as the model may see it: a catalog restaurant's name, **Let
    Dinnerbell pick**, or ``FREE_TEXT_PICK`` with the cuisine its nominator chose."""
    if nomination.dinnerbell_picks:
        return {"name": DINNERBELL_PICKS}
    item = ctx.items.get(nomination.item_id) if nomination.item_id is not None else None
    if item is not None:
        return {"name": item.name}
    tag = ctx.tags.get(nomination.free_cuisine_id) if nomination.free_cuisine_id is not None else None
    return {"name": FREE_TEXT_PICK, "cuisine": tag.name if tag is not None else ""}


def state(ctx: CallContext, actor: Member, *, label: Labeler) -> dict[str, Any] | None:
    """What the call's page and message show everyone about going out (#57), or None when there's
    nothing: while answers are open, the places nominated, who nominated each, and the count each
    way so far, with the member's own that don't count while they aren't in; after a tie, who
    chooses and by when; and once it's settled, whether the household goes out, and why it
    stays in. Nothing for a call that was called off or abandoned: it goes nowhere."""
    event = ctx.event
    if event.is_offer or event.state in {EventState.SCHEDULED, EventState.CANCELLED, EventState.ABANDONED}:
        return None
    if event.state is EventState.COLLECTING:
        live = {n.id for n in ctx.live_nominations}
        shown = [n for n in ctx.nominations if n.id in live or n.member_id == actor.id]
        if not shown:
            return None
        tally = count(ctx.responses, ctx.members)
        return {
            "nominations": [
                {
                    "nomination": n.id,
                    **place(ctx, n),
                    "by": label(n.member_id),
                    "yours": n.member_id == actor.id,
                    "counts": n.id in live,
                }
                for n in shown
            ],
            "so_far": {"would_go_out": tally.out, "would_eat_at_home": tally.home},
        }
    if event.going_out is None:
        return None
    if event.choosing_going_out:
        due = event.going_out_settles_at
        chooser = event.coordinator_id
        return {
            "result": f"The answers tied. The household waits for a choice: {GO_OUT} or {STAY_IN}.",
            "coordinator": label(chooser) if chooser is not None else "nobody",
            "who_chooses": "the coordinator, or any admin on the call's page or in Slack",
            "you_can_choose_here": is_coordinator(event, actor),
            "choose_by": clock(due.astimezone(ctx.zone).time()) if due is not None else None,
            "if_nobody_chooses": "the household goes out",
        }
    return {"result": _settled(event)}


def _settled(event: Event) -> str:
    if event.going_out is GoingOut.NO_PLACE:
        return STAYING_IN_NOTE
    if event.going_out is GoingOut.HOME:
        return CHOSE_HOME if event.going_out_tied else MORE_AT_HOME
    if event.going_out_tied:
        return CHOSE_OUT if event.going_out_by is not None else WAITED_OUT
    return EATING_OUT


# Nominating --------------------------------------------------------------------------------------


def _cuisine(ctx: CallContext, wanted: str) -> Tag:
    cuisines = sorted((t for t in ctx.tags.values() if t.kind is TagKind.CUISINE), key=lambda t: t.key)
    found = next((t for t in cuisines if t.key == name_key(wanted)), None)
    if found is None:
        raise ToolRefusal(NEEDS_A_CUISINE.format(known=", ".join(t.name for t in cuisines) or "none"))
    return found


def _typed_key(nomination: Nomination) -> str:
    return name_key(nomination.free_text or "")


async def nominate(
    db: AsyncSession,
    actor: Member,
    event: Event,
    *,
    name: str,
    cuisine: str,
    dinnerbell_picks: bool,
    today: date,
) -> DraftSpec:
    """Nominating a place (``going_out.nominate``), by its rules: the member is in, answers are
    open, each place once, and at most 3 each. ``name`` is a catalog restaurant, or a new place
    with its ``cuisine``; with ``dinnerbell_picks``, **Let Dinnerbell pick**."""
    if bool(name) is dinnerbell_picks:
        raise ToolRefusal(ONE_WAY)
    ctx = await load(db, event)
    event = ctx.event
    mine = ctx.response_of(actor.id)
    check_can_nominate(event, actor, mine)
    live = ctx.live_nominations
    payload: dict[str, Any] = {"item_id": None, "free_text": None, "cuisine_id": None}
    shown: str | None = None
    if dinnerbell_picks:
        if any(n.dinnerbell_picks for n in live):
            raise EventRuleViolation(DINNERBELL_PICKS_ALREADY, code="already_nominated")
    else:
        try:
            typed = normalize_item_name(name)
        except InvalidCatalogInput as exc:
            raise EventRuleViolation(str(exc), code="invalid_name") from None
        item = await CatalogRepository(db).item_by_name(actor.household_id, ItemKind.RESTAURANT, typed)
        if item is not None:
            check_eat_out(item)
            payload["item_id"], shown = item.id, plain(item.name)
            same = any(n.item_id == item.id or _typed_key(n) == item.key for n in live)
        else:
            payload["free_text"], shown = typed, plain(typed)
            payload["cuisine_id"] = _cuisine(ctx, cuisine).id
            same = any(_typed_key(n) == name_key(typed) for n in live)
        if same:
            raise EventRuleViolation(ALREADY_NOMINATED.format(place=shown), code="already_nominated")
    check_nomination_room(live, actor)
    when, slot = day_words(event.day, today), event.slot
    turns_on = mine is not None and not mine.going_out
    lines = nominate_lines(shown, slot=slot, when=when, turns_on=turns_on, first=not live)
    title = f"Nominate {shown}" if shown else DINNERBELL_PICKS
    payload |= {"dinnerbell_picks": dinnerbell_picks, "name": shown, "first": not live}
    return DraftSpec(DraftKind.NOMINATE, payload, f"{title} for {when}'s {slot.value} call", lines, event)


def _check_open(event: Event) -> None:
    """A nomination comes back only while answers are open, as ``withdraw`` checks."""
    if event.is_offer or event.state is not EventState.COLLECTING:
        raise EventRuleViolation(NOMINATIONS_CLOSED, code="responses_closed")


async def take_back(
    db: AsyncSession, actor: Member, event: Event, *, number: int, name: str, dinnerbell_picks: bool, today: date
) -> DraftSpec:
    """Taking back the member's own nomination (``going_out.withdraw``), by its number from
    ``look_up_call``, its name, or as their **Let Dinnerbell pick**, or their only one. Someone
    else's and none at all get the same refusal."""
    ctx = await load(db, event)
    event = ctx.event
    _check_open(event)
    found = [n for n in ctx.nominations if n.member_id == actor.id]
    if number:
        found = [n for n in found if n.id == number]
    elif dinnerbell_picks:
        found = [n for n in found if n.dinnerbell_picks]
    elif name:
        found = [
            n for n in found if not n.dinnerbell_picks and name_key(going_out.place_name(ctx, n)) == name_key(name)
        ]
    if not found:
        raise ToolRefusal(NONE_OF_YOURS)
    if len(found) > 1:
        raise ToolRefusal(WHICH_OF_YOURS)
    nomination = found[0]
    shown: str | None = None
    if not nomination.dinnerbell_picks:
        shown = place(ctx, nomination)["name"]
        if shown == FREE_TEXT_PICK and name and not number:
            shown = " ".join(name.split())  # the member's own words, in this conversation already
        shown = plain(shown)
    when, slot = day_words(event.day, today), event.slot
    last = _ends_the_last(ctx, nomination.id)
    lines = nomination_off_lines(shown, slot=slot, when=when, last=last)
    payload = {"nomination_id": nomination.id, "name": shown, "last": last}
    title = f"Take back {nomination_words(shown)} for {when}'s {slot.value} call"
    return DraftSpec(DraftKind.NOMINATION_OFF, payload, title, lines, event)


def _ends_the_last(ctx: CallContext, nomination_id: int) -> bool:
    """Whether the nomination is the call's only live one, so taking it back messages people."""
    return [n.id for n in ctx.live_nominations] == [nomination_id]


# Confirm ----------------------------------------------------------------------------------------

TELLS_NOW = (
    "The places nominated changed since the draft, so this would message people now. Nothing changed. Ask the "
    "assistant for a new draft."
)

KINDS = frozenset({DraftKind.NOMINATE, DraftKind.NOMINATION_OFF})


async def confirm(db: AsyncSession, actor: Member, draft: Draft, *, today: date, now: datetime) -> ActionConfirmed:
    """Run ``nominate`` or ``withdraw`` as ``actor``, ``tool_actor`` of the draft's member. The
    caller holds the write lock and used the draft in it. Refused when it
    would message people and the card didn't say so, since who else nominated can change."""
    event = await drafted_call(db, actor, draft)
    payload, run = draft.payload, draft.run
    when, slot = day_words(event.day, today), event.slot.value
    ctx = await load(db, event)
    shown = payload.get("name")
    if draft.kind is DraftKind.NOMINATE:
        check_can_nominate(ctx.event, actor, ctx.response_of(actor.id))  # its reason comes first
        if not ctx.live_nominations and not payload["first"]:
            raise EventRuleViolation(TELLS_NOW, code="stale_draft")
        nomination = await going_out.nominate(
            db,
            actor,
            event.id,
            item_id=payload["item_id"],
            free_text=payload["free_text"],
            cuisine_id=payload["cuisine_id"],
            dinnerbell_picks=bool(payload["dinnerbell_picks"]),
            run=run,
            now=now,
        )
        did = "Dinnerbell will pick places to go out to" if nomination.dinnerbell_picks else f"{shown} is nominated"
        return ActionConfirmed(event.id, f"Confirmed. {did} for {when}'s {slot} call, and {ILL_GO_OUT} is on for you.")
    _check_open(ctx.event)
    if _ends_the_last(ctx, int(payload["nomination_id"])) and not payload["last"]:
        raise EventRuleViolation(TELLS_NOW, code="stale_draft")
    await going_out.withdraw(db, actor, event.id, int(payload["nomination_id"]), run=run, now=now)
    return ActionConfirmed(event.id, f"Confirmed. You took back {nomination_words(shown)} on {when}'s {slot} call.")
