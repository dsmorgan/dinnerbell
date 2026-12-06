# SPDX-License-Identifier: AGPL-3.0-or-later
"""The assistant's drafts (spec 6.14, **Drafts**): making them, **Confirm**, and **Cancel**.

A draft tool checks what it can now and stores the draft with what **Confirm** will do, worked
out with the services' own rules (``domain.assistant_drafts``). Nothing else changes until the
member confirms. ``confirm_draft`` is what Confirm calls, from the web or Slack: it uses the
draft and runs the same service as the form, as ``tool_actor(member)``, in one transaction, so
a double Confirm can't post twice and a refusal leaves the draft as it was. The service checks
everything again, so a stale draft gets the service's own error and nothing changes.

A call action's draft (#251) comes from ``call_drafts``, which says what Confirm does and runs
its use case; ``store_action`` stores it. So does a draft of the member's own data (#253), from
``own_drafts``, a coordinating draft (#252), from ``coordinating``, and a catalog edit or a
meal-log draft (#254), from ``catalog_edits``.

A catalog draft's Confirm opens the web import preview, which only adds: the import re-plans
with ``add_only``, so an item that appeared meanwhile is left alone.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from dinnerbell.db.assistant import AssistantRepository
from dinnerbell.db.catalog import CatalogRepository
from dinnerbell.db.engine import write_transaction
from dinnerbell.db.events import EventRepository
from dinnerbell.db.meals import household_settings
from dinnerbell.db.repositories import HouseholdRepository, MemberRepository
from dinnerbell.domain.assistant_catalog import NOT_SHOWN, held_value
from dinnerbell.domain.assistant_coordinating import pick_words, plain, with_held, with_people
from dinnerbell.domain.assistant_drafts import (
    CALL_ACTIONS,
    CATALOG_AND_MEALS,
    COORDINATING,
    DRAFT_MINUTES,
    MAX_OPEN_DRAFTS,
    NAMES_PEOPLE,
    NOMINATIONS_LINES,
    OWN_DATA,
    PROPOSAL_CONFIRMED,
    CleanCatalog,
    Draft,
    DraftKind,
    Narrowing,
    OfferOutcome,
    OfferPlan,
    catalog_lines,
    clean_catalog,
    day_words,
    expires_at,
    nominations_change,
    offer_confirmed_text,
    offer_lines,
    offer_outcome,
    proposal_lines,
)
from dinnerbell.domain.catalog import CatalogItem, Mode, kind_for, name_key
from dinnerbell.domain.catalog_file import ParsedCatalog, parse_catalog
from dinnerbell.domain.catalog_import import ImportPlan
from dinnerbell.domain.events import (
    MODE_OFFER,
    Event,
    EventRuleViolation,
    EventState,
    Proposal,
    ProposalSource,
    Status,
    can_do,
    check_can_join_late,
    check_can_respond,
    check_cook_list,
    check_proposal_room,
    with_late_join,
    with_status,
)
from dinnerbell.domain.going_out import ALREADY_NOMINATED, check_eat_out, check_nomination_room
from dinnerbell.domain.going_out import live as nominations_live
from dinnerbell.domain.meals import Slot
from dinnerbell.domain.members import Member
from dinnerbell.domain.offers import OfferPath, check_capacity, offer_time
from dinnerbell.domain.schedule import slot_schedule
from dinnerbell.services import calls, lifecycle, offers, picks
from dinnerbell.services import catalog as catalog_service
from dinnerbell.services.assistant import (
    call_drafts,
    catalog_edits,
    coordinating,
    draft_log,
    going_out_drafts,
    own_drafts,
)
from dinnerbell.services.assistant.acting import ToolRefusal, tool_actor
from dinnerbell.services.assistant.call_drafts import ActionConfirmed, DraftSpec
from dinnerbell.services.assistant.candidates import Labeler, as_proposer, find_candidates
from dinnerbell.services.assistant.runtime import AssistantConfig, available
from dinnerbell.services.call_context import load
from dinnerbell.services.clock import Clock
from dinnerbell.services.errors import Forbidden, NotFound
from dinnerbell.services.offers import OfferInput, Posted
from dinnerbell.services.preferences import group_preferences
from dinnerbell.services.variety import household_today

log = logging.getLogger(__name__)

NO_SUCH_DRAFT = "That draft is gone. Ask the assistant again."
USED = "That draft was already confirmed or cancelled."
EXPIRED = "That draft expired. Ask the assistant again for a new one."
TURNED_OFF = "The assistant is turned off, so its drafts can't be confirmed."
"""Also while the operator's key is missing: the member can't tell that from the switch."""
TOO_MANY = f"The member has {MAX_OPEN_DRAFTS} drafts waiting already. Ask them to confirm or cancel those first."
NOT_A_CANDIDATE = (
    "That isn't one of this call's candidates in that mode. Call find_candidates, and draft only "
    "a name and mode it returns. Don't say why something isn't there: you don't know."
)
NOT_A_PICK = (
    "That can't join this call's vote in that mode. Offer it for another meal or day, or draft a proposal of "
    "a name and mode find_candidates returns. Don't say why: you don't know."
)
"""An offer that would join a vote as a pick the call's filters refuse: as ``NOT_A_CANDIDATE``,
it says nothing about whose stance or need it misses."""
MAX_ERRORS_SHOWN = 10
IMPORT_LINK_LIFETIME = timedelta(hours=24)
"""How long a confirmed catalog draft is kept, and its import link works: a link from Slack's
Confirm can sit there a while before the member opens it."""


class DraftUnavailable(EventRuleViolation):
    """A draft that can't be confirmed or cancelled now: used, expired, or the assistant is off."""

    code = "draft_unavailable"


@dataclass(frozen=True, slots=True)
class DraftView:
    """A draft as an entry point shows it, on a card with **Confirm** and **Cancel**. Item
    names only, never a person's. With ``record``, a direct action's record instead (#374,
    ``direct.view``): **Done:**, its title, what it did in ``confirm_lines``, and **Undo** while
    ``undo``."""

    id: int
    kind: str
    title: str
    confirm_lines: tuple[str, ...]
    record: bool = False
    undo: bool = False
    """Whether the record's **Undo** still works."""
    undone: bool = False


FORMER_MEMBER = "a former member"


def view(draft: Draft, names: Mapping[int, str] | None = None) -> DraftView:
    """``draft`` for its member's card. A coordinating draft (#252), a catalog edit, or a meal-log
    draft (#254) names people by ``names``, the household's member IDs to their names: only its
    member sees the card, and it never goes to the model. A catalog edit's card also shows the
    item's link, order link, and notes as they were, which the model never reads."""
    if draft.kind not in NAMES_PEOPLE:
        return DraftView(id=draft.id, kind=draft.kind.value, title=draft.title, confirm_lines=draft.lines)
    known = names or {}
    before = draft.payload.get("before") if draft.kind is DraftKind.ITEM_EDIT else None
    shown = held_value(before if isinstance(before, Mapping) else {})

    def name(member_id: int) -> str:
        return known.get(member_id) or FORMER_MEMBER

    def card(text: str) -> str:
        return with_held(with_people(text, name), shown)

    lines = tuple(card(line) for line in draft.lines)
    return DraftView(id=draft.id, kind=draft.kind.value, title=card(draft.title), confirm_lines=lines)


async def names(db: AsyncSession, household_id: int) -> dict[int, str]:
    """The household's member IDs to their names, for ``view``."""
    return {m.id: m.display_name for m in await MemberRepository(db).list(household_id)}


def summary(draft: Draft, label: str, labeler: Callable[[int], str] | None = None) -> str:
    """What a draft tool tells the model: the draft's ID and what Confirm does, not its payload.
    A draft that names people names them by ``labeler``, the conversation's labels, and a held
    value reads as not shown."""
    title, lines = draft.title, draft.lines
    if draft.kind in NAMES_PEOPLE:
        to_label = labeler or (lambda _: "a member")

        def told(text: str) -> str:
            return with_held(with_people(text, to_label), lambda _: NOT_SHOWN)

        title, lines = told(title), tuple(told(line) for line in lines)
    return (
        f"Draft {draft.id} is waiting for {label} to confirm: {title}. Confirm will: {' '.join(lines)} "
        f"Dinnerbell shows the member Confirm and Cancel on it for {DRAFT_MINUTES} minutes. "
        "Nothing has changed yet, so don't say it's done."
    )


# Making drafts ----------------------------------------------------------------------------------


async def _store(
    db: AsyncSession,
    actor: Member,
    key: str,
    kind: DraftKind,
    payload: dict[str, Any],
    title: str,
    lines: tuple[str, ...],
    *,
    event: Event | None,
    now: datetime,
) -> Draft:
    repo = AssistantRepository(db)
    async with write_transaction(db):
        if await repo.waiting_drafts(actor.household_id, actor.id, now) >= MAX_OPEN_DRAFTS:
            raise ToolRefusal(TOO_MANY)
        draft = await repo.add_draft(
            actor.household_id,
            member_id=actor.id,
            conversation_key=key,
            kind=kind,
            payload=payload,
            title=title,
            lines=lines,
            event_id=event.id if event is not None else None,
            run=event.run if event is not None else None,
            now=now,
            expires_at=expires_at(now),
        )
        await db.commit()
    log.info("assistant drafted", extra={"member_id": actor.id, "kind": kind.value, "draft_id": draft.id})
    return draft


async def household_day(db: AsyncSession, household_id: int, now: datetime) -> tuple[date, ZoneInfo]:
    """The household's day at ``now``, and its time zone."""
    return await _today(db, household_id, now)


async def _today(db: AsyncSession, household_id: int, now: datetime) -> tuple[date, ZoneInfo]:
    household = await HouseholdRepository(db).get(household_id)
    if household is None:  # pragma: no cover - members cascade with their household
        raise NotFound("No such household.")
    return household_today(household, now), ZoneInfo(household.timezone)


async def draft_proposal(
    db: AsyncSession, actor: Member, key: str, event: Event, name: str, mode: Mode, *, label: Labeler, now: datetime
) -> Draft:
    """A proposal of one of ``event``'s candidates (``find_candidates``) in ``mode``, for
    ``actor``. Only a candidate can be drafted, so a vetoed or unmet item never gets this far,
    and the refusal says nothing about why."""
    found = await find_candidates(db, actor, event, Narrowing(mode=mode), label=label, now=now)
    match = next((c for c in found.found if name_key(c.item.name) == name_key(name)), None)
    if match is None or mode not in match.modes:
        raise ToolRefusal(NOT_A_CANDIDATE)
    ctx = found.ctx
    mine = ctx.response_of(actor.id)
    join_late = mine is None or not mine.is_in
    seen = mine
    if join_late:
        check_can_join_late(ctx.event, actor, mine)
        seen = with_late_join(mine, actor.id, now)
    check_proposal_room(ctx.proposals, actor)
    item = ctx.items[match.item.id]
    # A place to go out to needs nobody to do anything (#57).
    does = mode.home and can_do(item, mode, actor.id)
    volunteers = does and (seen is None or MODE_OFFER[mode] not in seen.offers)
    today, _ = await _today(db, actor.household_id, now)
    lines = proposal_lines(
        slot=ctx.event.slot,
        when=day_words(ctx.event.day, today),
        join_late=join_late,
        volunteers=volunteers,
        mode=mode,
    )
    payload = {"item_id": item.id, "mode": mode.value, "join_late": join_late}
    title = f"Propose {pick_words(item.name, mode)}"
    return await _store(db, actor, key, DraftKind.PROPOSAL, payload, title, lines, event=ctx.event, now=now)


@dataclass(frozen=True, slots=True)
class OfferRequest:
    """An offer the model asked for: an existing catalog item by name, and what ``post_offer``
    needs. ``at`` None means the slot's usual meal time."""

    name: str
    mode: Mode
    slot: Slot
    day: date
    at: time | None
    capacity: int


async def _offer_plan(
    db: AsyncSession,
    actor: Member,
    call: Event | None,
    item: CatalogItem,
    request: OfferRequest,
    *,
    today: date,
    zone: ZoneInfo,
    now: datetime,
    drafting: bool,
) -> OfferPlan:
    """What posting the offer will do, by ``post_offer``'s own rules (FR-5). For a join, it
    checks the place's pick as ``offers._attach`` does: refused, with the service's words, when
    the call has it in the same mode or someone else added it, and otherwise taken over in the
    offer's mode. ``drafting`` adds the refusal ``_attach`` gives a voter who isn't in, and, for
    a vote, ``NOT_A_PICK`` when the pick misses the call's filters, as a proposal draft does
    (ADR 0005); Confirm leaves both to the service. While answers are open, who's in can still
    change, so the filters wait for Confirm, and the draft says the same whoever answers (FR-29)."""
    schedule = slot_schedule(await household_settings(db, actor.household_id), request.slot)
    call_at = call.opens_at if call is not None else schedule.opens_at(request.day, zone)
    at = datetime.combine(request.day, request.at or schedule.meal_time, tzinfo=zone).astimezone(UTC)
    outcome = offer_outcome(call, request.mode, at, call_at)
    if call is not None and outcome is OfferOutcome.NOMINATE:
        if drafting:
            await _check_nomination(db, actor, call, item, now)
        return OfferPlan(outcome, call.id, call.run, call.state)
    if call is None or outcome is not OfferOutcome.JOIN:
        deadline = schedule.opens_at(request.day, zone) + schedule.response_window
        scheduled = schedule.enabled and (request.day > today or now < deadline)
        if call is None:
            return OfferPlan(outcome, scheduled=scheduled)
        return OfferPlan(outcome, call.id, call.run, call.state, scheduled=scheduled)
    ctx = await load(db, call)
    mine = ctx.response_of(actor.id)
    if drafting and call.state is EventState.VOTING and (mine is None or not mine.is_in):
        raise ToolRefusal(
            f"Voting has started on that {request.slot.value} call and the member isn't in it, so an offer "
            "can't join it."
        )
    candidate = Proposal(0, call.id, request.mode, 0, ProposalSource.MEMBER, item_id=item.id, proposed_by=actor.id)
    existing = picks.picked(ctx, candidate)
    if existing is not None and (existing.mode is request.mode or existing.proposed_by not in (None, actor.id)):
        raise picks.already_a_pick(ctx, existing)
    if drafting and call.state is EventState.VOTING:
        group = await group_preferences(db, actor.household_id, ctx.veto_people)
        if lifecycle.misfit(as_proposer(ctx, actor, now), candidate, group) is not None:
            raise ToolRefusal(NOT_A_PICK)
    return OfferPlan(outcome, call.id, call.run, call.state, takes_over=existing.mode if existing else None)


async def _offer_nominations(
    db: AsyncSession, actor: Member, call: Event | None, plan: OfferPlan, now: datetime
) -> str:
    """What an offer that joins a call as a pick does to its nominations (``nominations_change``,
    #57): it answers the offerer In, which can bring back their own. One that nominates says
    on every card that a first place messages people."""
    if call is None or plan.outcome is not OfferOutcome.JOIN:
        return ""
    ctx = await load(db, call)
    answer = with_status(ctx.response_of(actor.id), actor.id, Status.IN, now)
    return nominations_change(ctx.event, ctx.nominations, ctx.responses, answer)


async def _check_nomination(db: AsyncSession, actor: Member, call: Event, item: CatalogItem, now: datetime) -> None:
    """What ``going_out.add_nomination`` refuses for an offer to go out on a call taking answers
    (#57), besides a place that doesn't fit, which waits for Confirm: someone else's nomination of
    the same place, or too many. The offer answers its offerer In, which brings their own back,
    and takes the place of their own nomination of it."""
    ctx = await load(db, call)
    check_can_respond(ctx.event, actor)
    answer = with_status(ctx.response_of(actor.id), actor.id, Status.IN, now)
    live = nominations_live(ctx.nominations, [r for r in ctx.responses if r.member_id != actor.id] + [answer])
    before = ctx.live_nominations
    same = [n for n in live if n.item_id == item.id or name_key(n.free_text or "") == item.key]
    if any(n in before for n in same):
        raise EventRuleViolation(ALREADY_NOMINATED.format(place=item.name), code="already_nominated")
    check_nomination_room([n for n in live if n not in same], actor)


async def draft_offer(db: AsyncSession, actor: Member, key: str, request: OfferRequest, *, now: datetime) -> Draft:
    """An offer of an existing catalog item, never free text, checked now as ``post_offer``
    would check it, with what it will do to the slot's call that day (FR-5)."""
    today, zone = await _today(db, actor.household_id, now)
    item = await CatalogRepository(db).item_by_name(actor.household_id, kind_for(request.mode), request.name)
    if item is None or not item.active:
        raise ToolRefusal(
            "The catalog has no such item for that mode. Look it up with look_up_catalog_items; "
            "a new item needs a catalog draft first."
        )
    if request.mode is Mode.DINE_IN:  # any restaurant, marked or not (#57)
        check_eat_out(item)
    elif request.mode not in item.modes:
        raise EventRuleViolation(f"{item.name} isn't available by {request.mode.label.lower()}.", code="unavailable")
    check_cook_list(item, request.mode, actor, ask="Ask a cook to offer it")
    at = request.at
    if at is None:
        at = slot_schedule(await household_settings(db, actor.household_id), request.slot).meal_time
    moment = offer_time(request.day, at, zone=zone, today=today, now=now)
    capacity = check_capacity(request.capacity, request.mode)
    call = await EventRepository(db).call_for(actor.household_id, request.slot, request.day)
    plan = await _offer_plan(db, actor, call, item, request, today=today, zone=zone, now=now, drafting=True)
    when = day_words(request.day, today)
    lines = offer_lines(plan, slot=request.slot, when=when, mode=request.mode, item=item.name, capacity=capacity)
    change = await _offer_nominations(db, actor, call, plan, now)
    lines = (*lines, NOMINATIONS_LINES[change]) if change else lines
    local = moment.astimezone(zone)
    payload = {
        "item_id": item.id,
        "mode": request.mode.value,
        "slot": request.slot.value,
        "day": request.day.isoformat(),
        "at": f"{local:%H:%M}",
        "capacity": capacity,
        "plan": plan.to_json(),
        "nominations": change,
    }
    doing = request.mode.verb if request.mode.home else "go out to"
    if plan.outcome in (OfferOutcome.JOIN, OfferOutcome.NOMINATE):  # its time and servings are the call's
        title = f"Offer to {doing} {item.name} for {when}'s {request.slot.value} call"
    else:
        clock = f"{local:%I:%M %p}".lstrip("0")
        title = f"Offer to {doing} {item.name}, {request.slot.value} {when} at {clock}"
    return await _store(db, actor, key, DraftKind.OFFER, payload, title, lines, event=call, now=now)


async def store_action(db: AsyncSession, actor: Member, key: str, spec: DraftSpec, *, now: datetime) -> Draft:
    """Store a call action ``call_drafts`` drafted and checked, against its call, or a draft of
    the member's own data from ``own_drafts``, which has none."""
    payload = dict(spec.payload)
    return await _store(db, actor, key, spec.kind, payload, spec.title, spec.lines, event=spec.event, now=now)


async def draft_catalog_items(db: AsyncSession, actor: Member, key: str, text: str, *, now: datetime) -> Draft:
    """New catalog items from ``text``, in the catalog file format. Entries naming an item the
    catalog has are dropped and listed, and ``cooks`` and ``active`` are stripped; the draft
    holds the cleaned file."""
    parsed = parse_catalog(text)
    if parsed.errors:
        shown = "; ".join(str(e) for e in parsed.errors[:MAX_ERRORS_SHOWN])
        raise ToolRefusal(f"That isn't a valid catalog file: {shown}. Fix it and try again.")
    draft, _ = await draft_parsed_catalog(db, actor, key, parsed, now=now)
    return draft


LINK_NOT_IMPORTABLE = "The items read from that page can't be imported. Add them on the Catalog page instead."


async def draft_parsed_catalog(
    db: AsyncSession, actor: Member, key: str, parsed: ParsedCatalog, *, now: datetime, from_page: bool = False
) -> tuple[Draft, CleanCatalog]:
    """A catalog draft of ``parsed``, which has no errors: entries the catalog has are dropped
    and listed, and ``cooks`` and ``active`` are stripped. ``from_page`` is True for entries a
    drafting call read from a web page: then a file the import refuses gets a fixed refusal,
    because the import's errors quote the file, and the page wrote it."""
    items = await CatalogRepository(db).items(actor.household_id)
    clean = clean_catalog(parsed, items)
    if not clean.added:
        raise ToolRefusal(f"The catalog has all of those already: {', '.join(clean.dropped)}. Nothing to add.")
    plan = await catalog_service.preview_import(db, actor.household_id, clean.text, add_only=True)
    if not plan.ok:
        if from_page:
            raise ToolRefusal(LINK_NOT_IMPORTABLE)
        shown = "; ".join(str(e) for e in plan.errors[:MAX_ERRORS_SHOWN])
        raise ToolRefusal(f"That file can't be imported: {shown}. Fix it and try again.")
    count = len(clean.added)
    title = f"Add {count} {'item' if count == 1 else 'items'} to the catalog"
    payload = {"content": clean.text, "added": list(clean.added), "dropped": list(clean.dropped)}
    lines = catalog_lines(clean)
    return await _store(db, actor, key, DraftKind.CATALOG, payload, title, lines, event=None, now=now), clean


async def waiting(db: AsyncSession, member: Member, key: str, now: datetime) -> list[DraftView]:
    """``member``'s drafts in the conversation ``key`` that still wait for Confirm, oldest first,
    for an entry point that draws the conversation again."""
    found = await AssistantRepository(db).drafts_waiting(member.household_id, member.id, key, now)
    known = await names(db, member.household_id) if any(d.kind in NAMES_PEOPLE for d in found) else {}
    return [view(d, known) for d in found]


# Confirm and Cancel -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ProposalConfirmed:
    event_id: int
    proposal: Proposal


@dataclass(frozen=True, slots=True)
class OfferConfirmed:
    posted: Posted


@dataclass(frozen=True, slots=True)
class CatalogReady:
    """What an entry point needs to open the web import preview for a catalog draft. It signs
    ``sha256``, ``fingerprint``, and ``member_id`` as the import preview does, marks the token
    add-only, and applies with ``apply_import(..., add_only=True)``."""

    content: str
    plan: ImportPlan
    sha256: str
    fingerprint: str
    member_id: int
    add_only: bool = True


Confirmed = ProposalConfirmed | OfferConfirmed | CatalogReady | ActionConfirmed


async def _mine(db: AsyncSession, member: Member, draft_id: int) -> Draft:
    """``member``'s draft, or NotFound: someone else's draft looks the same as none."""
    if not member.is_member:
        raise Forbidden("Only active members can confirm drafts.")
    draft = await AssistantRepository(db).draft(member.household_id, draft_id)
    if draft is None or draft.member_id != member.id:
        raise NotFound(NO_SUCH_DRAFT)
    return draft


def _check_usable(draft: Draft, now: datetime) -> None:
    if draft.used_at is not None:
        raise DraftUnavailable(USED)
    if draft.expired(now):
        raise DraftUnavailable(EXPIRED)


async def _use(
    db: AsyncSession,
    draft: Draft,
    member: Member,
    now: datetime,
    *,
    confirmed: bool = True,
    keep_until: datetime | None = None,
) -> None:
    """Use the draft in the caller's write transaction, or raise why it can't be: a Confirm, or
    a Cancel with ``confirmed`` False. ``keep_until`` keeps it past its 30 minutes, as a
    confirmed catalog draft is kept for its import link."""
    repo = AssistantRepository(db)
    used = await repo.use_draft(
        member.household_id, draft.id, member.id, now, confirmed=confirmed, keep_until=keep_until
    )
    if not used:
        latest = await AssistantRepository(db).draft(member.household_id, draft.id)
        if latest is None:  # pragma: no cover - deleted between the read and the write
            raise NotFound(NO_SUCH_DRAFT)
        _check_usable(latest, now)
        raise DraftUnavailable(USED)  # pragma: no cover - use_draft found it unusable


async def confirm_draft(
    db: AsyncSession, clock: Clock, config: AssistantConfig, member: Member, draft_id: int
) -> Confirmed:
    """**Confirm** on ``member``'s draft: use it, and run the service the form or button runs,
    as ``tool_actor(member)``, in one transaction. A refusal from the service comes through
    unchanged and leaves the draft unused. Raises NotFound for a draft that isn't the member's,
    and ``DraftUnavailable`` for one used or expired, or while the assistant isn't available:
    the key and Admin's switch must both be set (``runtime.available``).

    Once it's confirmed, the draft's conversation records it with the result (#363,
    ``draft_log``), so the page and the model's next request know; a refusal records nothing."""
    now = clock()
    draft = await _mine(db, member, draft_id)
    if draft.direct:  # a direct action's record (#374): its action used it, and Undo is its own
        raise NotFound(NO_SUCH_DRAFT)
    _check_usable(draft, now)
    if not await available(db, config, member):
        raise DraftUnavailable(TURNED_OFF)
    result = await _confirm(db, config.instance_label, tool_actor(member), draft, now)
    await _record(db, member, draft, result, now)
    return result


Check = Callable[[], Awaitable[None]]


async def confirm_direct(db: AsyncSession, actor: Member, draft: Draft, now: datetime, *, check: Check) -> Confirmed:
    """Run a direct action's record through its draft's Confirm (#374, ``direct.act``), as
    ``actor``, ``tool_actor`` of its member: the same use case and checks, using it in that use
    case's transaction. ``check`` runs in that transaction too, once the record is used and
    before the use case: what it reads can't change before the use case commits, and what it
    raises rolls everything back. A refusal leaves the record unused, for ``act`` to delete."""
    return await _confirm(db, "", actor, draft, now, check=check)


CATALOG_CONFIRMED = "Nothing is added until the items are imported from the preview."
"""What the conversation records of a catalog draft's Confirm, which only opens the preview, or,
in Slack, links it."""


async def _record(db: AsyncSession, member: Member, draft: Draft, result: Confirmed | None, now: datetime) -> None:
    """Add the draft's entry to its conversation (``draft_log``): ``result`` is Confirm's, or None
    for Cancel. The draft is used already, so a failure here is logged, never raised: an error
    for something that happened would invite the member to do it again."""
    try:
        outcome = "" if result is None else await _told(db, member, result, now)
        await draft_log.record_use(db, member, draft, confirmed=result is not None, outcome=outcome, now=now)
    except Exception:
        log.exception("assistant draft entry not kept", extra={"member_id": member.id, "draft_id": draft.id})


async def _told(db: AsyncSession, member: Member, result: Confirmed, now: datetime) -> str:
    """Confirm's result as the conversation records it: the card's words, with each person as
    ``person`` of their member ID (``ActionConfirmed.told``), never a name."""
    if isinstance(result, ProposalConfirmed):
        return PROPOSAL_CONFIRMED
    if isinstance(result, OfferConfirmed):
        posted = result.posted
        today, _ = await _today(db, member.household_id, now)
        when = day_words(posted.day, today)
        item = plain(posted.item_name)
        return offer_confirmed_text(posted.path, item=item, slot=posted.slot, when=when, mode=posted.mode)
    if isinstance(result, ActionConfirmed):
        return result.told if result.told is not None else plain(result.text)
    return CATALOG_CONFIRMED


async def _confirm(
    db: AsyncSession, instance_label: str, actor: Member, draft: Draft, now: datetime, *, check: Check | None = None
) -> Confirmed:
    """Run the draft's Confirm as ``actor``, ``tool_actor`` of its member. ``instance_label`` is
    ``AssistantConfig``'s, for an ad-hoc call's restart rule. ``check``, for a direct action,
    runs in the use case's transaction once the draft is used."""
    if draft.kind is DraftKind.PROPOSAL:
        return await _confirm_proposal(db, actor, draft, now)
    if draft.kind is DraftKind.OFFER:
        return await _confirm_offer(db, actor, draft, now)
    if draft.kind in CALL_ACTIONS:
        return await _confirm_action(db, actor, draft, now, instance_label=instance_label, check=check)
    if draft.kind in OWN_DATA:

        async def use() -> None:
            await _use(db, draft, actor, now)
            if check is not None:
                await check()

        return await own_drafts.confirm(db, actor, draft, now=now, use=use)
    if draft.kind in COORDINATING:
        today, _ = await _today(db, actor.household_id, now)

        async def use_it() -> None:
            await _use(db, draft, actor, now)

        return await coordinating.confirm(db, actor, draft, today=today, now=now, use=use_it)
    if draft.kind in CATALOG_AND_MEALS:
        today, _ = await _today(db, actor.household_id, now)

        async def use_now() -> None:
            await _use(db, draft, actor, now)

        return await catalog_edits.confirm(db, actor, draft, today=today, now=now, use=use_now)
    return await _confirm_catalog(db, actor, draft, now)


async def _confirm_action(
    db: AsyncSession, actor: Member, draft: Draft, now: datetime, *, instance_label: str, check: Check | None = None
) -> ActionConfirmed:
    today, _ = await _today(db, actor.household_id, now)
    if draft.kind is DraftKind.CALL:  # ``start_call`` takes the write lock itself, and uses the draft in it

        async def use() -> None:
            await _use(db, draft, actor, now)

        return await call_drafts.confirm_call(
            db, actor, draft, today=today, now=now, use=use, instance_label=instance_label
        )
    async with write_transaction(db):
        await _use(db, draft, actor, now)
        if check is not None:
            await check()
        # The use case locks the call in this transaction, then commits the draft's use with its
        # change, or rolls both back (``call_drafts.confirm``, ``going_out_drafts.confirm``).
        if draft.kind in going_out_drafts.KINDS:
            return await going_out_drafts.confirm(db, actor, draft, today=today, now=now)
        return await call_drafts.confirm(db, actor, draft, today=today, now=now)


async def _confirm_proposal(db: AsyncSession, actor: Member, draft: Draft, now: datetime) -> ProposalConfirmed:
    if draft.event_id is None:  # pragma: no cover - every proposal draft names its call
        raise NotFound(NO_SUCH_DRAFT)
    payload = draft.payload
    async with write_transaction(db):
        await _use(db, draft, actor, now)
        # ``add_proposal`` locks the call in this transaction, then commits the draft's use with
        # the proposal, or rolls both back.
        proposal = await calls.add_proposal(
            db,
            actor,
            draft.event_id,
            Mode(str(payload["mode"])),
            item_id=int(payload["item_id"]),
            join_late=bool(payload["join_late"]),
            run=draft.run,
            now=now,
        )
    return ProposalConfirmed(draft.event_id, proposal)


async def _confirm_offer(db: AsyncSession, actor: Member, draft: Draft, now: datetime) -> OfferConfirmed:
    payload = draft.payload
    mode = Mode(str(payload["mode"]))
    data = OfferInput(
        slot=Slot(str(payload["slot"])),
        day=date.fromisoformat(str(payload["day"])),
        mode=mode,
        at=time.fromisoformat(str(payload["at"])),
        capacity=int(payload["capacity"]),
        item_id=int(payload["item_id"]),
    )
    promised = OfferPlan.from_json(payload["plan"])
    request = OfferRequest("", mode, data.slot, data.day, data.at, data.capacity)

    async def expect(call: Event | None, path: OfferPath) -> None:
        """Still what the card said: the same outcome on the same run of the same call, in the
        same state, taking over the same pick, and messaging nobody new about the places nominated
        (#57). Then use the draft."""
        today, zone = await _today(db, actor.household_id, now)
        item = await CatalogRepository(db).item(actor.household_id, int(payload["item_id"]))
        if item is None:  # pragma: no cover - an item is taken off the catalog, never deleted
            raise NotFound(NO_SUCH_DRAFT)
        plan = await _offer_plan(db, actor, call, item, request, today=today, zone=zone, now=now, drafting=False)
        if not promised.same(plan):
            when = day_words(data.day, today)
            line = offer_lines(plan, slot=data.slot, when=when, mode=mode, item=item.name, capacity=data.capacity)[0]
            raise EventRuleViolation(
                f"That changed since the draft. Now: {line} Ask the assistant for a new draft.", code="stale_draft"
            )
        call_drafts.check_nominations(payload, await _offer_nominations(db, actor, call, plan, now))
        await _use(db, draft, actor, now)

    posted = await offers.post_offer(db, actor, data, now=now, expect=expect)
    return OfferConfirmed(posted)


async def _confirm_catalog(db: AsyncSession, actor: Member, draft: Draft, now: datetime) -> CatalogReady:
    """Open the preview, unless the import can't run or would add nothing now: then the draft
    stays unused, with nothing to show."""
    content = str(draft.payload["content"])
    async with write_transaction(db):
        plan = await catalog_service.preview_import(db, actor.household_id, content, add_only=True)
        if not plan.ok:
            raise EventRuleViolation(
                "The catalog changed, so that draft can't be imported now. Ask the assistant for a new one.",
                code="stale_draft",
            )
        if not plan.items_to_create:
            raise EventRuleViolation("The catalog has all of those now, so there's nothing to add.", code="stale_draft")
        await _use(db, draft, actor, now, keep_until=now + IMPORT_LINK_LIFETIME)
        await db.commit()
    return CatalogReady(
        content=content,
        plan=plan,
        sha256=catalog_service.content_digest(content),
        fingerprint=plan.fingerprint(),
        member_id=actor.id,
    )


async def cancel_draft(db: AsyncSession, clock: Clock, member: Member, draft_id: int) -> None:
    """**Cancel** on ``member``'s draft: it can't be confirmed afterward. Works with the
    assistant turned off too. Raises as ``confirm_draft`` does for a draft that isn't theirs, or
    is used or expired. Its conversation records it, as Confirm's does."""
    now = clock()
    draft = await _mine(db, member, draft_id)
    if draft.direct:
        raise NotFound(NO_SUCH_DRAFT)
    _check_usable(draft, now)
    async with write_transaction(db):
        await _use(db, draft, member, now, confirmed=False)
        await db.commit()
    log.info("assistant draft cancelled", extra={"member_id": member.id, "draft_id": draft.id})
    await _record(db, member, draft, None, now)


async def ready_for_import(
    db: AsyncSession, config: AssistantConfig, member: Member, draft_id: int, *, now: datetime
) -> CatalogReady:
    """The import preview for ``member``'s catalog draft that Confirm used, re-planned add-only
    against the catalog now: for the web link a Slack Confirm gives (``CatalogReady``'s import,
    reached by a GET). Only a confirmed draft opens it: a draft its member cancelled, or **Start
    over** cancelled, never does, whatever link names it. Anything else raises NotFound, the same
    for each: someone else's draft, one waiting, cancelled, or gone, another kind, a guest or
    inactive member, the assistant not available, or kept past ``IMPORT_LINK_LIFETIME`` (the
    purge may not have run yet)."""
    repo = AssistantRepository(db)
    draft = await repo.draft(member.household_id, draft_id) if member.is_member else None
    if draft is None or draft.member_id != member.id or draft.kind is not DraftKind.CATALOG:
        raise NotFound(NO_SUCH_DRAFT)
    if draft.used_at is None or draft.confirmed_at is None:
        raise NotFound(NO_SUCH_DRAFT)
    if draft.expired(now):
        raise NotFound(NO_SUCH_DRAFT)
    if not await available(db, config, member):
        raise NotFound(NO_SUCH_DRAFT)
    content = str(draft.payload["content"])
    plan = await catalog_service.preview_import(db, member.household_id, content, add_only=True)
    return CatalogReady(
        content=content,
        plan=plan,
        sha256=catalog_service.content_digest(content),
        fingerprint=plan.fingerprint(),
        member_id=member.id,
    )
