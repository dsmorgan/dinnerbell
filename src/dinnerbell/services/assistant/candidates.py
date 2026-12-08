# SPDX-License-Identifier: AGPL-3.0-or-later
"""Which call a tool means, and the candidates for a voting call (spec 6.14, **Tools**).

``find_candidates`` is a read-only use case over ranking's hard filters. It answers only while
a call is voting: the people whose vetoes apply are fixed then, so asking before and after a
housemate answers reveals nothing (FR-29). It runs the filters as ranking does, with the member
asking counted as able to take the role a pick needs, because adding a pick volunteers them for
it (``calls.add_proposal``). Candidates come back in name order, with reasons built only from
variety, novelty, suggestions, the default mode, volunteer fit, and meal fit, from a snapshot
that names people by the conversation's pseudonyms. Nothing says what the filters removed.

Household settings are read directly, through the call's context, never through an admin-only
use case such as ``schedule.ranking_settings``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from dinnerbell.db.events import EventRepository
from dinnerbell.domain.assistant_drafts import (
    Candidate,
    Narrowing,
    candidate_reasons,
    day_words,
    narrowed,
    reasons_snapshot,
)
from dinnerbell.domain.catalog import Mode, name_key
from dinnerbell.domain.events import (
    Event,
    EventKind,
    EventRuleViolation,
    EventState,
    GoingOut,
    RoleOffer,
    Status,
    check_can_join_late,
    check_not_choosing_going_out,
    check_pick_mode,
    with_late_join,
)
from dinnerbell.domain.meals import Slot
from dinnerbell.domain.members import Member
from dinnerbell.domain.ranking import RankingSnapshot, candidates
from dinnerbell.services.assistant.acting import ToolRefusal
from dinnerbell.services.call_context import CallContext, load
from dinnerbell.services.lifecycle import ranking_snapshot, suggester_ids
from dinnerbell.services.preferences import group_preferences

TOOL_STATES = frozenset({EventState.COLLECTING, EventState.VOTING})
"""The calls a tool picks when the member names none: open for answers or votes."""
LOOK_UP_STATES = TOOL_STATES | {EventState.DECIDED}
"""Those ``look_up_call`` picks from: "who's in tonight?" is asked after the decision too."""
NOT_VOTING = (
    "That call isn't voting yet, and candidates come only once voting opens. "
    "Tell the member to ask again then. Don't guess at what will fit."
)
CALL_ENDED = (
    "That call is past voting, so there's nothing to propose for it. Say so, and don't guess at what would have fit."
)
NO_OPEN_CALL = "No call is open for answers or votes right now. Say so, and don't guess at one."
NO_CALL_TO_LOOK_UP = "No posted call is in progress. Say so, and don't guess at one."
ABOUT_AN_OFFER = (
    "This conversation is about an offer, not a call, and no tool looks up who joined an offer. Say that its message "
    "and its page show who joined. If the member means a call, call again with its slot and day."
)
STATE_WORDS = {EventState.COLLECTING: "collecting answers", EventState.VOTING: "voting"}
ROLE_WORDS = (("cook", RoleOffer.COOK), ("pick up", RoleOffer.PICKUP), ("order", RoleOffer.ORDER))

Labeler = Callable[[int], str]
"""The conversation's pseudonym for a member ID, added to its map if they're new."""


@dataclass(frozen=True, slots=True)
class CallRef:
    """The call a member named: a slot, a day, both, or neither."""

    slot: Slot | None = None
    day: date | None = None


def _describe(event: Event, today: date) -> str:
    state = STATE_WORDS.get(event.state, event.state.label.lower())
    return f"{event.slot.value} on {event.day.isoformat()} ({day_words(event.day, today)}, {state})"


async def resolve_call(
    db: AsyncSession,
    actor: Member,
    ref: CallRef,
    *,
    default_call_id: int | None,
    today: date,
    looking: bool = False,
) -> Event:
    """The call a tool means (spec 6.14): the one the member names, then the conversation's
    call, then the only call open for answers or votes. With several open, ``ToolRefusal`` asks
    the model to ask which, listing them. ``looking`` is for ``look_up_call``: a decided call counts
    too, and under an offer's post it refuses, so nobody reads another meal's answers as the offer's."""
    events = EventRepository(db)
    household_id = actor.household_id
    if ref.slot is not None:
        day = ref.day or today
        call = await events.call_for(household_id, ref.slot, day)
        if call is None:
            raise ToolRefusal(f"There's no {ref.slot.value} call on {day.isoformat()} ({day_words(day, today)}).")
        return call
    if default_call_id is not None and (ref.day is None or looking):
        about = await events.get(household_id, default_call_id)
        if about is not None and about.kind is not EventKind.CALL and looking:
            raise ToolRefusal(ABOUT_AN_OFFER)  # "who's in today?" too: only a meal says they mean a call
        if about is not None and about.kind is EventKind.CALL and ref.day is None:
            return about
    states = LOOK_UP_STATES if looking else TOOL_STATES
    found = [
        e
        for e in await events.for_today(household_id, today)
        if e.kind is EventKind.CALL and e.state in states and (ref.day is None or e.day == ref.day)
    ]
    if len(found) == 1:
        return found[0]
    if not found:
        raise ToolRefusal(NO_CALL_TO_LOOK_UP if looking else NO_OPEN_CALL)
    listed = "; ".join(_describe(e, today) for e in found)
    if looking:
        raise ToolRefusal(
            f"Several calls are in progress: {listed}. If what the member said fits only one, such as a vote for the "
            "one that's voting, call again with its slot and day. Otherwise ask which one they mean."
        )
    raise ToolRefusal(
        f"Several calls are open: {listed}. Ask the member which one they mean, then call again with its slot and day."
    )


def call_basics(ctx: CallContext, today: date) -> dict[str, Any]:
    """What the model learns about a call (spec 6.14, **Data sent**): its meal, day, state, meal
    time, and which roles someone who's in offered. No names, no answers, no head count."""
    event = ctx.event
    offered = set().union(*(r.offers for r in ctx.participants if r.member_id in ctx.members))
    at = event.meal_time.astimezone(ctx.zone).time() if event.meal_time else ctx.schedule.meal_time
    return {
        "meal": event.slot.value,
        "day": event.day.isoformat(),
        "when": day_words(event.day, today),
        "state": STATE_WORDS.get(event.state, event.state.label.lower()),
        "meal_time": f"{at:%H:%M}",
        "roles_offered": [words for words, role in ROLE_WORDS if role in offered],
    }


def everyones_answers(ctx: CallContext, *, label: Labeler) -> dict[str, Any] | None:
    """Who's in, maybe, and out on a call in progress, who hasn't answered while answers are open,
    and how many are eating, as its page and its Slack message show every member (ADR 0009 as
    amended). Members go by label, and guests only as a count. No notes, eating times, away days,
    dietary needs, suggestions, or votes. None once the call is over, since ``look_up_history`` never
    says who ate, and, as on the page, for a call that isn't posted yet with nobody in. A member
    deactivated after the meal time, whom the call keeps (#331), is still in."""
    event = ctx.event
    if not event.state.is_open or (event.state is EventState.SCHEDULED and not ctx.head_count):
        return None
    kept = {r.member_id for r in ctx.participants if r.member_id in ctx.members and not ctx.is_guest(r.member_id)}
    labels = {m: label(m) for m in sorted(kept | {m.id for m in ctx.active_members})}
    members = sorted(labels, key=lambda m: int(labels[m].split()[-1]))  # by label, as the model reads them
    given = {r.member_id: r for r in ctx.responses}
    answered = [given[m] for m in members if m in given]

    def who(status: Status) -> list[str]:
        return [labels[r.member_id] for r in answered if r.status is status and not r.taken_off]

    found: dict[str, Any] = {
        "in": [
            {
                "who": labels[r.member_id],
                "roles": [words for words, role in ROLE_WORDS if role in r.offers],
                "joined_late": r.late,
            }
            for r in answered
            if r.is_in
        ],
        "maybe": who(Status.MAYBE),
        "out": who(Status.OUT),
        "guests_in": sum(r.guests + ctx.is_guest(r.member_id) for r in ctx.participants),
        "eating": ctx.head_count,
    }
    if taken_off := [labels[r.member_id] for r in answered if r.taken_off]:
        found["joined_late_not_taking_part"] = taken_off
    if event.state is EventState.COLLECTING:
        found["no_answer_yet"] = [labels[m] for m in members if m not in given]
    return found


def as_proposer(ctx: CallContext, actor: Member, now: datetime) -> CallContext:
    """``ctx`` as ``calls.add_proposal`` would see it while adding ``actor``'s pick: joined late
    if they aren't in and may, and offering every role, since adding a pick volunteers them for
    the one it needs (``picks.volunteer``). A late joiner's own stances never filter (#76), so
    the people whose vetoes apply don't change. Someone who can't take part counts as they are."""
    mine = ctx.response_of(actor.id)
    joined = mine
    if mine is None or not mine.is_in:
        try:
            check_can_join_late(ctx.event, actor, mine)
        except EventRuleViolation:
            return ctx
        joined = with_late_join(mine, actor.id, now)
    if joined is None:  # pragma: no cover - joining late always answers
        return ctx
    offering = replace(joined, offers=joined.offers | {RoleOffer.COOK, RoleOffer.PICKUP, RoleOffer.ORDER})
    others = [r for r in ctx.responses if r.member_id != actor.id]
    return replace(ctx, responses=[*others, offering])


def places_to_vote_on(snapshot: RankingSnapshot) -> RankingSnapshot:
    """``snapshot`` for a vote among places to go out to (#57): every restaurant, marked **Dine
    in** or not, as **Add a place** allows, and only to go out to."""
    items = tuple(i if Mode.COOK in i.modes else replace(i, modes=i.modes | {Mode.DINE_IN}) for i in snapshot.items)
    return replace(snapshot, items=items, modes=(Mode.DINE_IN,))


@dataclass(frozen=True, slots=True)
class Candidates:
    ctx: CallContext
    found: tuple[Candidate, ...]
    """The call's meal first, then other meals, each in name order."""


async def find_candidates(
    db: AsyncSession, actor: Member, event: Event, narrowing: Narrowing, *, label: Labeler, now: datetime
) -> Candidates:
    """The candidates for ``event`` that ``actor`` could propose, narrowed by ``narrowing``.
    Read-only. Raises ``ToolRefusal`` unless the call is voting: one text for a call that
    hasn't reached voting, another for one past it. While a tie on going out waits for a choice
    (#57), nobody adds a pick, so it's refused, and once the household goes out, the candidates are
    the places it could go to. Candidates for the call's meal come first,
    then those usually had at other meals, each group in name order."""
    if event.kind is not EventKind.CALL or event.state is not EventState.VOTING:
        early = event.state in {EventState.SCHEDULED, EventState.COLLECTING}
        raise ToolRefusal(NOT_VOTING if early else CALL_ENDED)
    ctx = await load(db, event)
    if ctx.event.state is not EventState.VOTING:  # pragma: no cover - read again just now
        raise ToolRefusal(NOT_VOTING)
    check_not_choosing_going_out(ctx.event)
    if narrowing.mode is not None:
        check_pick_mode(ctx.event, narrowing.mode)
    group = await group_preferences(db, actor.household_id, ctx.veto_people)
    taken = frozenset(p.item_id for p in ctx.proposals if p.item_id is not None)
    snapshot = await ranking_snapshot(db, ctx, group, taken=taken)
    if ctx.event.going_out is GoingOut.OUT:
        snapshot = places_to_vote_on(snapshot)
    proposer = as_proposer(ctx, actor, now)
    filters = replace(snapshot, coverage=proposer.coverage, guest_needs=proposer.guest_needs)
    suggested = suggester_ids(ctx)
    people = {m for ids in suggested.values() for m in ids} | set(snapshot.coverage.cooks)
    clean = reasons_snapshot(snapshot, labels={m: label(m) for m in sorted(people)}, suggesters=suggested)
    found: list[Candidate] = []
    for for_meal in (True, False):
        pairs = narrowed(
            candidates(filters, for_meal=for_meal),
            narrowing,
            last_eaten_days=snapshot.last_eaten_days,
            cuisine_names=snapshot.cuisine_names,
        )
        for item, modes in pairs.values():
            reasons = candidate_reasons(item, modes, clean, for_meal=for_meal)
            found.append(Candidate(item=item, modes=modes, reasons=reasons, for_meal=for_meal))
    found.sort(key=lambda c: (not c.for_meal, name_key(c.item.name), c.item.id))
    return Candidates(ctx=ctx, found=tuple(found))
