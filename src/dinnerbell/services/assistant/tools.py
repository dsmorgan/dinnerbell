# SPDX-License-Identifier: AGPL-3.0-or-later
"""The assistant's tools and the one wrapper that runs them (spec 6.14, **Scope**).

Every tool runs as ``tool_actor(member)`` (``acting``): the member it's answering, with a
member's role even when they're an admin, so no admin-only branch in a service ever passes for
the assistant. Rules that match on the member's ID still apply. Tools call the same services as
the forms, and read household settings directly, never through an admin-only use case.

A tool returns text for the model: data, never instructions (the system prompt says so). A
tool marked ``private_only`` is offered only in a private conversation (the web page, a DM).
The first build's tools work in any conversation: look up catalog items, find candidates, and
draft a proposal, an offer, or catalog items, from a catalog file or from a menu link
(``menu_links``). So does looking up the meal log (``meal_history``, #264). The call actions
(#251, ``call_drafts``) do too: look up a call, and draft an answer, a vote, a suggestion, a
role, taking back an offer, inviting a guest or answering for one, or starting a call. The
member's own data (#253, ``own_drafts``) is private only: look up their levels on Preferences,
away days, dietary needs, **I can usually** (#278), and feedback, and draft a level, feedback on a
meal they ate, away days, dietary needs, or **I can usually**. So is
coordinating (#252, ``coordinating``): look up a call the member coordinates, and draft deciding
a pick, a shuffle, a change of plan, a hand-off, marking done, or calling off. Catalog edits and
the meal log (#254, ``catalog_edits``) work in any conversation: draft an edit of a catalog item,
or taking one off the catalog or putting it back; look up the meals the member logged; and draft
logging a meal, or editing or deleting one they logged. #400 adds, in any conversation, taking on
coordinating, posting a scheduled call early, and, for a guest the member invited, taking them off
the call or changing their dietary needs; and, in private, for the coordinator, closing a window
now and moving the decision time. Going out (#57) adds nominating a place or taking one back
(``going_out_drafts``), **I'll go out** beside the roles, dine_in as an offer's or a pick's mode,
what a call says about it, and, in private, for the coordinator, the choice after a tie. A draft
changes nothing until its member confirms it (``drafts.confirm_draft``).

In a private conversation, a draft that ``acts_directly`` allows acts at once instead (#374,
``direct``): an answer, a vote, a role, **I'll go out**, a suggestion, an answer for a guest, and the member's own
data that tightens or tells nobody. The tool returns that it's done, and the member gets a record
with **Undo**. A message acts at once ``MAX_DIRECT_ACTIONS`` times at most; after that, drafts.

While **Memory** is on, ``save_note`` saves a note the member asks for to their own record, in
any conversation (#434, ``notes``). It's not a draft and has no record: **Remove** on the
Assistant page is its undo. Each note it writes counts toward ``MAX_DIRECT_ACTIONS``, and a
message saves ``MAX_NOTES_PER_MESSAGE`` at most.

In any conversation, ``look_up_weather`` reads the local weather Dinnerbell already stored, if an
admin turned it on (#474, ``weather``). It never fetches.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from dinnerbell.config import is_test_instance
from dinnerbell.db.repositories import HouseholdRepository
from dinnerbell.domain.assistant import Pseudonyms, web_key
from dinnerbell.domain.assistant_drafts import MAX_DIRECT_ACTIONS, NAMES_PEOPLE, Draft, Narrowing, acts_directly
from dinnerbell.domain.assistant_memory import KINDS, MAX_FACT_CHARS, MAX_NOTES_PER_MESSAGE
from dinnerbell.domain.catalog import (
    ALLOWED_MODES,
    ITEM_MODE_ORDER,
    MODE_ORDER,
    CatalogRuleViolation,
    InvalidCatalogInput,
    ItemKind,
    Meal,
    Mode,
    name_key,
)
from dinnerbell.domain.events import EventRuleViolation, EventState, InvalidResponse, RoleOffer, Status
from dinnerbell.domain.feedback import COOK_NOTE_MAX, ISSUE_NOTE_MAX, FeedbackInput, InvalidFeedback, PlaceIssue, Rating
from dinnerbell.domain.labels import DECISION_TIME_SHIFTS
from dinnerbell.domain.meals import InvalidMeal, Slot
from dinnerbell.domain.members import InvalidMemberInput, Member
from dinnerbell.domain.offers import DEFAULT_CAPACITY
from dinnerbell.domain.preferences import LEVELS, InvalidPreference, Stance
from dinnerbell.services import catalog as catalog_service
from dinnerbell.services.assistant import (
    call_drafts,
    catalog_edits,
    coordinating,
    direct,
    drafts,
    going_out_drafts,
    housemates,
    notes,
    own_drafts,
    weather,
)
from dinnerbell.services.assistant.acting import ToolRefusal, tool_actor
from dinnerbell.services.assistant.call_drafts import DraftSpec
from dinnerbell.services.assistant.candidates import (
    CallRef,
    call_basics,
    everyones_answers,
    find_candidates,
    resolve_call,
)
from dinnerbell.services.assistant.drafts import DraftView, OfferRequest
from dinnerbell.services.assistant.meal_history import HistoryQuery, Order, eaten_items
from dinnerbell.services.assistant.menu_links import NOT_HERE, LinkCalls, draft_from_link
from dinnerbell.services.call_context import load
from dinnerbell.services.errors import Forbidden, NotFound
from dinnerbell.services.variety import household_today

log = logging.getLogger(__name__)

__all__ = ["TOOLS", "Tool", "ToolContext", "ToolInputError", "ToolResult", "ToolSession", "run_tool", "tool_actor"]

MAX_QUERY_LENGTH = 80
MAX_ITEMS = 25
"""The most items one lookup returns, so a broad query can't fill the request."""


MAX_CANDIDATES = 25
MAX_CATALOG_CHARS = 40_000
"""The most catalog file text one draft takes: far more than one answer's output can hold."""
CALL_SLOTS = ["", *(slot.value for slot in Slot)]
PICK_MODES = [m.value for m in ITEM_MODE_ORDER]
"""Every mode a pick or an offer can have: the ways to eat at home, and dine_in, going out (#57).
Changing the way of a decided home meal takes only the home ones (``WAYS``)."""
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_TIME = re.compile(r"\d{1,2}:\d{2}")


@dataclass
class ToolSession:
    """What one message's tools share: the conversation's key, its call (the thread's call, for
    a Slack thread rooted under a Dinnerbell post), its pseudonyms, which tools add to as they
    name members, and the drafts made so far, and the records of what acted at once (#374), for
    the reply."""

    key: str
    pseudonyms: Pseudonyms = field(default_factory=Pseudonyms)
    call_id: int | None = None
    drafts: list[DraftView] = field(default_factory=list)
    records: list[Draft] = field(default_factory=list)
    """What this message did at once (#374), oldest first: at most ``MAX_DIRECT_ACTIONS``."""
    links: LinkCalls | None = None
    """The fetch and the drafting call for menu links, from ``converse``. None outside a
    message, where ``draft_catalog_from_link`` refuses."""
    instance_label: str = ""
    """``AssistantConfig.instance_label``, for ``draft_call``'s restart rule (#60)."""
    message: str = ""
    """The member's message being answered, as the model sees it, for ``save_note``'s quote
    (#434). Empty outside a message, where ``save_note`` refuses."""
    notes_saved: int = 0
    """How many notes this message saved (#434): at most ``MAX_NOTES_PER_MESSAGE``."""

    @property
    def acted(self) -> int:
        """What this message did at once: its records and the notes it saved, together at most
        ``MAX_DIRECT_ACTIONS``."""
        return len(self.records) + self.notes_saved

    def label(self, member_id: int) -> str:
        self.pseudonyms = self.pseudonyms.with_member(member_id)
        return self.pseudonyms.label(member_id) or "a member"


@dataclass(frozen=True, slots=True)
class ToolContext:
    db: AsyncSession
    actor: Member
    """Always ``tool_actor`` of the member being answered."""
    private: bool
    now: datetime
    session: ToolSession


class ToolInputError(ToolRefusal):
    """The model sent input the tool can't use. The message goes back to the model."""


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    description: str
    input_schema: Mapping[str, Any]
    run: Callable[[ToolContext, Mapping[str, Any]], Awaitable[str]]
    private_only: bool = False
    memory_only: bool = False
    """Offered only while **Memory** is on (#367): housemates' Preferences, and saving a note
    the member asks for (#434)."""

    def definition(self) -> dict[str, Any]:
        """The tool as the Messages API takes it. Not strict: Anthropic compiles a request's strict
        schemas into one grammar, and this many tools make one too large, a 400 for every request.
        Every tool checks its own input instead (tests/test_assistant_tool_types.py breaks each field)."""
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": dict(self.input_schema),
        }


@dataclass(frozen=True, slots=True)
class ToolResult:
    content: str
    is_error: bool = False


def _text(raw: Mapping[str, Any], name: str, *, empty: bool = True) -> str:
    """``empty`` is False when an empty string can't fill the field, so the advice for a value
    of the wrong type doesn't suggest one; the use case refuses an empty one in its own words."""
    value = raw.get(name)
    if not isinstance(value, str):
        advice = "; send an empty string for any" if empty else ""
        raise ToolInputError(f"{name} must be a string{advice}.")
    if len(value) > MAX_QUERY_LENGTH:
        raise ToolInputError(f"{name} is at most {MAX_QUERY_LENGTH} characters.")
    return value.strip()


async def look_up_catalog_items(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    """Active catalog items whose name contains ``name`` and that have a tag containing ``tag``,
    in name order: name, kind, tags, modes, and meals. Never notes, links, cooks, or anything
    about people."""
    if set(raw) != {"name", "tag"}:
        raise ToolInputError("Send exactly two fields, name and tag.")
    name, tag = name_key(_text(raw, "name")), name_key(_text(raw, "tag"))
    data = await catalog_service.catalog(ctx.db, ctx.actor)
    tag_names = {t.id: t.name for t in data.tags}
    found = []
    for item in sorted(data.items, key=lambda i: (i.key, i.id)):
        names = sorted((tag_names[t] for t in item.tag_ids if t in tag_names), key=name_key)
        if not item.active or name not in item.key:
            continue
        if tag and not any(tag in name_key(t) for t in names):
            continue
        found.append(
            {
                "name": item.name,
                "kind": item.kind.value,
                "tags": names,
                "modes": [mode.value for mode in ITEM_MODE_ORDER if mode in item.modes],
                "meals": [meal.value for meal in Meal if meal in item.meals],
            }
        )
    return json.dumps({"items": found[:MAX_ITEMS], "more": len(found) > MAX_ITEMS}, ensure_ascii=False)


LOOK_UP_CATALOG_ITEMS = Tool(
    name="look_up_catalog_items",
    description=(
        "Look up the household's catalog of places and home meals. Call this whenever the member "
        "asks what's in the catalog, whether a place or dish is there, or what has a tag such as a "
        "cuisine or a dietary tag. Returns active items in name order, at most 25, with each item's "
        "name, kind (home or restaurant), tags, modes (cook, pickup, delivery, dine_in), and meals "
        "(breakfast, lunch, dinner); more is true when more items matched."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "Text the item's name contains, ignoring case. An empty string matches every name.",
            },
            "tag": {
                "type": "string",
                "description": "Text one of the item's tags contains, such as Thai or vegetarian. "
                "An empty string matches any tags.",
            },
        },
        "required": ["name", "tag"],
        "additionalProperties": False,
    },
    run=look_up_catalog_items,
)

# Meal history (#264) ----------------------------------------------------------------------------

HISTORY_KINDS = ["", *(kind.value for kind in (ItemKind.RESTAURANT, ItemKind.HOME))]
HISTORY_FIELDS = ("name", "tag", "kind", "since", "until", "order")


async def look_up_history(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    """What the household ate, per catalog item, from the meal log: name, kind, cuisines, tags,
    times eaten, the last day eaten, and the household's hint (FR-49), the one Catalog shows.
    Never who cooked, ordered, picked up, or ate, anyone's rating, issues, or notes, or anyone's
    pseudonym. Names and tags are catalog text: data for the model, never instructions."""
    _fields(raw, *HISTORY_FIELDS)
    today = await _today(ctx)
    kind = _enum(raw, "kind", HISTORY_KINDS)
    query = HistoryQuery(
        text=name_key(_text(raw, "name")),
        tag=name_key(_text(raw, "tag")),
        kind=ItemKind(kind) if kind else None,
        since=_day(raw, "since", today, required=False),
        until=_day(raw, "until", today, required=False),
        order=Order(_enum(raw, "order", [o.value for o in Order])),
    )
    if query.since and query.until and query.since > query.until:
        raise ToolInputError("since is on or before until.")
    found = await eaten_items(ctx.db, ctx.actor, query, today=today, limit=MAX_ITEMS)
    listed = [
        {
            "name": e.item.name,
            "kind": e.item.kind.value,
            "cuisines": list(e.cuisines),
            "tags": list(e.tags),
            "in_catalog": e.item.active,
            "times_eaten": e.times,
            "last_eaten": e.last.isoformat(),
            "hint": e.hint,
        }
        for e in found.items
    ]
    return json.dumps({"today": today.isoformat(), "items": listed, "more": found.more}, ensure_ascii=False)


LOOK_UP_HISTORY = Tool(
    name="look_up_history",
    description=(
        "Look up what the household has eaten, from its meal log. Call this whenever the member asks "
        "what the household has had, how often, when it last had something, the place it orders most, "
        "or the best place it's had. Returns at most 25 items with each item's name, kind (home or "
        "restaurant), cuisines, tags, in_catalog (false once it's taken off the catalog), times_eaten and "
        "last_eaten (YYYY-MM-DD) within the dates asked, and hint: the household's verdict from everyone's "
        "ratings and recent problems, the same words every member sees on the catalog, or null when there "
        "isn't one yet. A hint is the whole household's, never one person's: never guess "
        "who liked or disliked something. The log never says who ate, cooked, or ordered. today is today's "
        "date; more is true when more items matched. Order by most (most often first) or recent (most "
        "recent first)."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "Text the item's name contains, ignoring case. An empty string matches every name.",
            },
            "tag": {
                "type": "string",
                "description": "Text one of the item's cuisines or tags contains, such as Thai or pizza. "
                "An empty string matches any.",
            },
            "kind": {
                "type": "string",
                "enum": HISTORY_KINDS,
                "description": "restaurant, home, or an empty string for both.",
            },
            "since": {
                "type": "string",
                "description": "Count only meals on or after this day: today, tomorrow, or YYYY-MM-DD. "
                "An empty string for no start.",
            },
            "until": {
                "type": "string",
                "description": "Count only meals on or before this day: today, tomorrow, or YYYY-MM-DD. "
                "An empty string for no end.",
            },
            "order": {
                "type": "string",
                "enum": [o.value for o in Order],
                "description": "most for the most often eaten first, recent for the most recently eaten first.",
            },
        },
        "required": list(HISTORY_FIELDS),
        "additionalProperties": False,
    },
    run=look_up_history,
)

# Candidates and drafts --------------------------------------------------------------------------


def _fields(raw: Mapping[str, Any], *names: str) -> None:
    if set(raw) != set(names):
        raise ToolInputError(f"Send exactly these fields: {', '.join(names)}.")


def _enum(raw: Mapping[str, Any], name: str, allowed: list[str]) -> str:
    value = raw.get(name)
    if not isinstance(value, str) or value not in allowed:
        raise ToolInputError(f"{name} is one of {', '.join(repr(a) for a in allowed)}.")
    return value


def _whole(raw: Mapping[str, Any], name: str, low: int, high: int) -> int:
    value = raw.get(name)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ToolInputError(f"{name} is a whole number from {low} to {high}.")
    return value


def _day(raw: Mapping[str, Any], name: str, today: date, *, required: bool) -> date | None:
    """``today``, ``tomorrow``, or ``YYYY-MM-DD``; an empty string for none when allowed."""
    value = _text(raw, name, empty=not required).lower()
    if not value:
        if required:
            raise ToolInputError(f"{name} is today, tomorrow, or a date such as 2026-11-12.")
        return None
    if value == "today":
        return today
    if value == "tomorrow":
        return today + timedelta(days=1)
    if _DAY.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ToolInputError(f"{name} is today, tomorrow, or a date such as 2026-11-12.")


async def _today(ctx: ToolContext) -> date:
    household = await HouseholdRepository(ctx.db).get(ctx.actor.household_id)
    if household is None:  # pragma: no cover - members cascade with their household
        raise NotFound("No such household.")
    return household_today(household, ctx.now)


async def _call(ctx: ToolContext, raw: Mapping[str, Any], today: date, *, looking: bool = False) -> Any:
    slot = _enum(raw, "slot", CALL_SLOTS)
    ref = CallRef(slot=Slot(slot) if slot else None, day=_day(raw, "day", today, required=False))
    return await resolve_call(ctx.db, ctx.actor, ref, default_call_id=ctx.session.call_id, today=today, looking=looking)


CALL_PROPERTIES: dict[str, Any] = {
    "slot": {
        "type": "string",
        "enum": CALL_SLOTS,
        "description": "The call's meal, when the member names one. An empty string lets Dinnerbell use the "
        "conversation's call, or the only open one.",
    },
    "day": {
        "type": "string",
        "description": "The call's day when the member names one: today, tomorrow, or YYYY-MM-DD. An empty "
        "string for today with a slot, or for any day without one.",
    },
}


async def find_candidates_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    """Candidates for a voting call, the call's meal first and then other meals, each in name
    order, with the call's basics."""
    _fields(raw, "slot", "day", "not_eaten_in_days", "cuisine", "mode")
    today = await _today(ctx)
    event = await _call(ctx, raw, today)
    mode = _enum(raw, "mode", ["", *PICK_MODES])
    narrowing = Narrowing(
        not_eaten_in_days=_whole(raw, "not_eaten_in_days", 0, 3650),
        cuisine=_text(raw, "cuisine"),
        mode=Mode(mode) if mode else None,
    )
    found = await find_candidates(ctx.db, ctx.actor, event, narrowing, label=ctx.session.label, now=ctx.now)
    listed = [
        {
            "name": c.item.name,
            "kind": (ItemKind.HOME if Mode.COOK in c.modes else ItemKind.RESTAURANT).value,
            "modes": [m.value for m in c.modes],
            "for_this_meal": c.for_meal,
            "reasons": list(c.reasons),
        }
        for c in found.found
    ]
    return json.dumps(
        {
            "call": call_basics(found.ctx, today),
            "candidates": listed[:MAX_CANDIDATES],
            "more": len(listed) > MAX_CANDIDATES,
            "note": "Every candidate works for everyone who's in. Only these can be drafted as proposals.",
        },
        ensure_ascii=False,
    )


FIND_CANDIDATES = Tool(
    name="find_candidates",
    description=(
        "Find what the household could propose for a call that's voting: the places and home meals that "
        "pass every filter for everyone who's in, at most 25. Those for the call's meal come first, then "
        "those usually had at other meals (for_this_meal false), each in name order, with short reasons. "
        "It also gives the call's meal, day, state, meal time, and the roles someone offered. Call this "
        "before draft_proposal, and whenever the member asks what fits, what's new, or what they haven't "
        "had in a while. Before voting opens it returns an error: tell the member to ask again once voting "
        "opens. Narrow with not_eaten_in_days (0 for any), cuisine (text a cuisine contains, or an empty "
        "string), and mode (cook, pickup, delivery, dine_in, or an empty string). In a vote on "
        "where to go out, they're places, in dine_in. It never says why something is missing, and you mustn't guess."
    ),
    input_schema={
        "type": "object",
        "properties": {
            **CALL_PROPERTIES,
            "not_eaten_in_days": {
                "type": "integer",
                "description": "Only items not eaten in at least this many days. 0 for any.",
            },
            "cuisine": {
                "type": "string",
                "description": "Text a cuisine contains, such as Thai. An empty string for any.",
            },
            "mode": {
                "type": "string",
                "enum": ["", *PICK_MODES],
                "description": "Only this way of getting it. An empty string for any.",
            },
        },
        "required": ["slot", "day", "not_eaten_in_days", "cuisine", "mode"],
        "additionalProperties": False,
    },
    run=find_candidates_tool,
)


async def _keep(ctx: ToolContext, draft: Any) -> str:
    """The draft's card for its member, and its summary for the model: a coordinating card names
    people, and the summary gives the model their labels (#252)."""
    known = await drafts.names(ctx.db, ctx.actor.household_id) if draft.kind in NAMES_PEOPLE else {}
    ctx.session.drafts.append(drafts.view(draft, known))
    return drafts.summary(draft, ctx.session.label(ctx.actor.id), ctx.session.label)


async def draft_proposal_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, "slot", "day", "name", "mode")
    today = await _today(ctx)
    event = await _call(ctx, raw, today)
    mode = Mode(_enum(raw, "mode", PICK_MODES))
    name = _text(raw, "name", empty=False)
    draft = await drafts.draft_proposal(
        ctx.db, ctx.actor, ctx.session.key, event, name, mode, label=ctx.session.label, now=ctx.now
    )
    return await _keep(ctx, draft)


DRAFT_PROPOSAL = Tool(
    name="draft_proposal",
    description=(
        "Draft a proposal for the member: one of a voting call's candidates, by the name and in a mode "
        "find_candidates returned. Dinnerbell shows the member the draft with Confirm and Cancel, and nothing "
        "changes until they confirm. The draft says what Confirm does, such as joining late or taking the role "
        "the mode needs. Returns the draft's ID and what Confirm will do."
    ),
    input_schema={
        "type": "object",
        "properties": {
            **CALL_PROPERTIES,
            "name": {"type": "string", "description": "The candidate's name, exactly as find_candidates returned it."},
            "mode": {"type": "string", "enum": PICK_MODES, "description": "One of its modes."},
        },
        "required": ["slot", "day", "name", "mode"],
        "additionalProperties": False,
    },
    run=draft_proposal_tool,
)


async def draft_offer_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, "name", "mode", "slot", "day", "time", "spare_servings")
    today = await _today(ctx)
    at_text = _text(raw, "time")
    at: time | None = None
    if at_text:
        if not _TIME.fullmatch(at_text):
            raise ToolInputError("time is HH:MM on a 24-hour clock, such as 18:30, or an empty string.")
        try:
            at = time.fromisoformat(at_text.zfill(5))
        except ValueError:
            raise ToolInputError("time is HH:MM on a 24-hour clock, such as 18:30, or an empty string.") from None
    spare = _whole(raw, "spare_servings", 0, 20)
    request = OfferRequest(
        name=_text(raw, "name", empty=False),
        mode=Mode(_enum(raw, "mode", PICK_MODES)),
        slot=Slot(_enum(raw, "slot", [s.value for s in Slot])),
        day=_day(raw, "day", today, required=True) or today,
        at=at,
        capacity=spare or DEFAULT_CAPACITY,
    )
    return await _keep(ctx, await drafts.draft_offer(ctx.db, ctx.actor, ctx.session.key, request, now=ctx.now))


DRAFT_OFFER = Tool(
    name="draft_offer",
    description=(
        "Draft an offer for the member: they cook, pick up, or order something already in the catalog, or go out "
        "to any restaurant in it (dine_in), for a meal on a day, with servings or seats to spare. Use an "
        "item's name exactly as look_up_catalog_items returned it; "
        "something new needs draft_catalog_items first. Dinnerbell shows the member the draft with Confirm and "
        "Cancel, and nothing changes until they confirm. The draft says what Confirm does: join an open call as "
        "a pick or a nomination, replace a scheduled call, keep the day's call from opening, or stand on its own."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The catalog item's name."},
            "mode": {"type": "string", "enum": PICK_MODES, "description": "How it comes."},
            "slot": {"type": "string", "enum": [s.value for s in Slot], "description": "The meal."},
            "day": {"type": "string", "description": "today, tomorrow, or YYYY-MM-DD."},
            "time": {
                "type": "string",
                "description": "When it's ready, HH:MM on a 24-hour clock. An empty string for the meal's usual time.",
            },
            "spare_servings": {
                "type": "integer",
                "description": "How many others it feeds or seats, guests included, 1 to 20. 0 for the usual 3.",
            },
        },
        "required": ["name", "mode", "slot", "day", "time", "spare_servings"],
        "additionalProperties": False,
    },
    run=draft_offer_tool,
)


async def draft_catalog_items_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, "catalog_file")
    text = raw.get("catalog_file")
    if not isinstance(text, str) or not text.strip():
        raise ToolInputError("catalog_file is the catalog file's text.")
    if len(text) > MAX_CATALOG_CHARS:
        raise ToolInputError(f"catalog_file is at most {MAX_CATALOG_CHARS:,} characters. Draft fewer items at once.")
    return await _keep(ctx, await drafts.draft_catalog_items(ctx.db, ctx.actor, ctx.session.key, text, now=ctx.now))


DRAFT_CATALOG_ITEMS = Tool(
    name="draft_catalog_items",
    description=(
        "Draft new catalog items for the member, as a Dinnerbell catalog file: YAML starting with version: 1, "
        "then restaurants and home_meals lists. A restaurant has name, cuisine (a list), and optionally tags, "
        "modes (pickup, delivery, dine_in), meals (breakfast, lunch, dinner), url, "
        "order_url, and notes; a home meal has "
        "name, cuisine, and optionally tags, meals, servings, url, and notes. Leave out cooks and active. "
        "Items the catalog has already are dropped and listed. Dinnerbell shows the member the draft with "
        "Confirm, which opens the import preview; nothing changes until they import it there."
    ),
    input_schema={
        "type": "object",
        "properties": {"catalog_file": {"type": "string", "description": "The catalog file's text."}},
        "required": ["catalog_file"],
        "additionalProperties": False,
    },
    run=draft_catalog_items_tool,
)


MAX_LINK_CHARS = 2_048
LINK_KINDS = ["", *(kind.value for kind in (ItemKind.RESTAURANT, ItemKind.HOME))]


async def draft_catalog_from_link_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, "url", "kind")
    url = raw.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ToolInputError("url is the link the member gave, starting with https://.")
    if len(url) > MAX_LINK_CHARS:
        raise ToolInputError(f"url is at most {MAX_LINK_CHARS:,} characters.")
    kind = _enum(raw, "kind", LINK_KINDS)
    if ctx.session.links is None:
        raise ToolRefusal(NOT_HERE)
    drafted = await draft_from_link(
        ctx.db,
        ctx.actor,
        ctx.session.key,
        ctx.session.links,
        url.strip(),
        ItemKind(kind) if kind else None,
        label=ctx.session.label(ctx.actor.id),
        now=ctx.now,
    )
    ctx.session.drafts.append(drafted.view)
    return drafted.summary


DRAFT_CATALOG_FROM_LINK = Tool(
    name="draft_catalog_from_link",
    description=(
        "Draft new catalog items from a web page the member links to, such as a restaurant's menu or a recipe. "
        "Call this when the member gives a link and wants what's on it in the catalog. Dinnerbell reads the page "
        "itself and drafts the items in a separate step; you never see the page. Items the catalog has already "
        "are dropped and listed. Returns how many items the draft adds, the ones left out, and the draft's ID, "
        "or why the page couldn't be read. Dinnerbell shows the member the draft's items with Confirm, which "
        "opens the import preview; nothing changes until they import it there."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "description": "The link exactly as the member wrote it, starting with https://.",
            },
            "kind": {
                "type": "string",
                "enum": LINK_KINDS,
                "description": "restaurant for a place to eat, home for a recipe, or an empty string when unsure.",
            },
        },
        "required": ["url", "kind"],
        "additionalProperties": False,
    },
    run=draft_catalog_from_link_tool,
)


# Call actions (#251) -----------------------------------------------------------------------------


def _flag(raw: Mapping[str, Any], name: str) -> bool:
    value = raw.get(name)
    if not isinstance(value, bool):
        raise ToolInputError(f"{name} is true or false.")
    return value


ANSWER_WORDS = {"in": Status.IN, "out": Status.OUT, "maybe": Status.MAYBE}
GO_OUT_ROLE = "go_out"
"""**I'll go out** (#57), which sits beside the role offers: not a role, and never a guest's."""
ROLE_NAMES = {"cook": RoleOffer.COOK, "pickup": RoleOffer.PICKUP, "order": RoleOffer.ORDER}


async def look_up_call_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    """A call's basics, the member's own answer, while it's in progress who coordinates and
    everyone's answers (``everyones_answers``), and, once voting opens, its picks with whether
    the member votes for each. Nobody else's vote or suggestions, and no tally of votes. A call with
    places nominated to go out to (#57) says what its page shows everyone: who nominated what, by
    label, the count each way so far, and after a tie, who chooses (``going_out_drafts.state``)."""
    _fields(raw, "slot", "day")
    today = await _today(ctx)
    loaded = await load(ctx.db, await _call(ctx, raw, today, looking=True))
    mine = loaded.response_of(ctx.actor.id)
    suggested = [
        loaded.items[s.item_id].name
        for s in loaded.suggestions
        if s.member_id == ctx.actor.id and s.item_id is not None and s.item_id in loaded.items
    ]
    you = {
        "answer": mine.status.value if mine is not None else "none",
        "late": bool(mine and mine.late),
        "roles": [name for name, role in ROLE_NAMES.items() if mine is not None and role in mine.offers],
        "go_out": bool(mine and mine.going_out),
        "suggestions": suggested,
    }
    found: dict[str, Any] = {"call": call_basics(loaded, today), "you": you}
    if loaded.event.state.is_open:
        coordinator = loaded.event.coordinator_id
        found["coordinator"] = ctx.session.label(coordinator) if coordinator is not None else "nobody yet"
    if (everyone := everyones_answers(loaded, label=ctx.session.label)) is not None:
        found["everyone"] = everyone
    outing = going_out_drafts.state(loaded, ctx.actor, label=ctx.session.label)
    if outing is not None:
        found["going_out"] = outing
    unsettled = loaded.event.state in {EventState.SCHEDULED, EventState.COLLECTING}
    if not unsettled and not loaded.event.choosing_going_out:  # a tie hides them, as on the page (#57)
        found["picks"] = [
            {
                "pick": p.id,
                "name": call_drafts.pick_name(loaded, p),
                "mode": p.mode.value,
                "you_voted": ctx.actor.id in loaded.votes.get(p.id, []),
            }
            for p in loaded.picks
        ]
    return json.dumps(found, ensure_ascii=False)


LOOK_UP_CALL = Tool(
    name="look_up_call",
    description=(
        "Look up a call: its meal, day, state, meal time, and the roles someone offered; the member's own answer "
        "(in, out, maybe, or none), whether they joined late, the roles they offered, go_out (their I'll go out), "
        "and their suggestions; while the call is in progress, who coordinates, and everyone: which members, the one "
        "asking included, are in, with the roles each offered, maybe, or out, who hasn't answered yet, how many "
        "guests are in (never who), and how many are eating in all; going_out: the places "
        "nominated, by whom (counts is false while its nominator isn't in), and the count "
        "each way so far, then a tie with who chooses and by when, or what came of it; and, once voting opens, its "
        "picks, each with a number for draft_vote, a name (one a member "
        "typed reads as a member's own idea), a mode, and whether the member votes for each. Call this before "
        "draft_vote, and whenever the member asks where they stand or who's in: answers change, so look again each "
        "time. It never says how anyone else voted."
    ),
    input_schema={
        "type": "object",
        "properties": dict(CALL_PROPERTIES),
        "required": ["slot", "day"],
        "additionalProperties": False,
    },
    run=look_up_call_tool,
)


async def _keep_action(ctx: ToolContext, spec: DraftSpec) -> str:
    """Do ``spec`` at once, in a private conversation when ``acts_directly`` allows and the
    message hasn't acted ``MAX_DIRECT_ACTIONS`` times (#374); otherwise, or when acting at once
    would tell someone new (``direct.DraftInstead``), store it as a draft, and say why."""
    why = ""
    if ctx.private and acts_directly(spec.kind, spec.payload):
        if ctx.session.acted < MAX_DIRECT_ACTIONS:
            try:
                record = await direct.act(ctx.db, ctx.actor, ctx.session.key, spec, now=ctx.now)
            except direct.DraftInstead as instead:  # it would tell someone new, found under the lock
                why = instead.reason
                if instead.nominations:
                    spec = call_drafts.saying_nominations(spec, instead.nominations)
            else:
                ctx.session.records.append(record)
                ctx.session.drafts.append(direct.view(record, ctx.now))
                return direct.summary(record, ctx.session.label(ctx.actor.id))
        else:
            why = direct.OVER_THE_LIMIT.format(most=MAX_DIRECT_ACTIONS)
    told = await _keep(ctx, await drafts.store_action(ctx.db, ctx.actor, ctx.session.key, spec, now=ctx.now))
    return f"{told} {why}" if why else told


async def draft_answer_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, "slot", "day", "answer")
    today = await _today(ctx)
    event = await _call(ctx, raw, today)
    status = ANSWER_WORDS[_enum(raw, "answer", list(ANSWER_WORDS))]
    return await _keep_action(ctx, await call_drafts.answer(ctx.db, ctx.actor, event, status, today=today, now=ctx.now))


def at_once(drafts_instead: str = "") -> str:
    """How a call action's tool describes acting at once (#374), with what still drafts."""
    instead = f", except {drafts_instead}, which is a draft" if drafts_instead else ""
    return (
        f" In a private conversation, Dinnerbell does it at once and shows the member a record with Undo{instead}; "
        "in a shared thread, it's a draft with Confirm and Cancel, and nothing changes until they confirm. The "
        "result says which."
    )


DRAFT_ANSWER = Tool(
    name="draft_answer",
    description=(
        "Answer a call for the member: in, out, or maybe, while answers are open. While the call is voting, in "
        "means joining late; out and maybe aren't possible then."
        + at_once(
            "joining late, an out that ends their coordinating, any answer that lets the call's answers close early, "
            "or any that ends the last nomination or brings back the only one"
        )
    ),
    input_schema={
        "type": "object",
        "properties": {
            **CALL_PROPERTIES,
            "answer": {"type": "string", "enum": list(ANSWER_WORDS), "description": "The member's answer."},
        },
        "required": ["slot", "day", "answer"],
        "additionalProperties": False,
    },
    run=draft_answer_tool,
)


async def draft_vote_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, "slot", "day", "pick", "name", "mode", "vote")
    today = await _today(ctx)
    event = await _call(ctx, raw, today)
    mode = _enum(raw, "mode", ["", *PICK_MODES])
    handle = _whole(raw, "pick", 0, 2**62)
    spec = await call_drafts.vote(
        ctx.db,
        ctx.actor,
        event,
        _text(raw, "name", empty=bool(handle)),
        Mode(mode) if mode else None,
        handle=handle,
        voting=_flag(raw, "vote"),
        today=today,
        now=ctx.now,
    )
    return await _keep_action(ctx, spec)


DRAFT_VOTE = Tool(
    name="draft_vote",
    description=(
        "Vote for one of a voting call's picks for the member, or take their vote back. Send the pick's "
        "number from look_up_call, or 0 with a name and mode the member gave. Someone who isn't in joins late "
        "first, as a draft." + at_once("joining late first")
    ),
    input_schema={
        "type": "object",
        "properties": {
            **CALL_PROPERTIES,
            "pick": {"type": "integer", "description": "The pick's number from look_up_call, or 0 to use name."},
            "name": {"type": "string", "description": "With pick 0, the pick's name. An empty string otherwise."},
            "mode": {
                "type": "string",
                "enum": ["", *PICK_MODES],
                "description": "The pick's mode, or an empty string when only one pick has that name.",
            },
            "vote": {"type": "boolean", "description": "true to vote for it, false to take the vote back."},
        },
        "required": ["slot", "day", "pick", "name", "mode", "vote"],
        "additionalProperties": False,
    },
    run=draft_vote_tool,
)


async def draft_suggestion_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, "slot", "day", "name")
    today = await _today(ctx)
    event = await _call(ctx, raw, today)
    spec = await call_drafts.suggestion(
        ctx.db, ctx.actor, event, _text(raw, "name", empty=False), today=today, now=ctx.now
    )
    return await _keep_action(ctx, spec)


DRAFT_SUGGESTION = Tool(
    name="draft_suggestion",
    description=(
        "Suggest a catalog item the member would like for a call, while answers are open, by its name "
        "exactly as look_up_catalog_items returned it. A member suggests up to 3."
        + at_once("one that lets the call's answers close early")
    ),
    input_schema={
        "type": "object",
        "properties": {**CALL_PROPERTIES, "name": {"type": "string", "description": "The catalog item's name."}},
        "required": ["slot", "day", "name"],
        "additionalProperties": False,
    },
    run=draft_suggestion_tool,
)


async def draft_role_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, "slot", "day", "role", "offer")
    today = await _today(ctx)
    event = await _call(ctx, raw, today)
    name, on = _enum(raw, "role", [*ROLE_NAMES, GO_OUT_ROLE]), _flag(raw, "offer")
    if name == GO_OUT_ROLE:
        spec = await call_drafts.go_out(ctx.db, ctx.actor, event, on=on, today=today, now=ctx.now)
    else:
        spec = await call_drafts.role(ctx.db, ctx.actor, event, ROLE_NAMES[name], offered=on, today=today, now=ctx.now)
    return await _keep_action(ctx, spec)


DRAFT_ROLE = Tool(
    name="draft_role",
    description=(
        'Put the member down for a role on a call, such as "put me down for pickup", or take them off one: cook, '
        "pickup, or order; or go_out, their I'll go out, while answers are open and a place is nominated. Taking one "
        "counts them in. While the call is voting, someone who isn't in joins late first, as a draft."
        + at_once("joining late first, letting the call's answers close early, or bringing back the only nomination")
    ),
    input_schema={
        "type": "object",
        "properties": {
            **CALL_PROPERTIES,
            "role": {"type": "string", "enum": [*ROLE_NAMES, GO_OUT_ROLE], "description": "The role."},
            "offer": {"type": "boolean", "description": "true to take it, false to give it up."},
        },
        "required": ["slot", "day", "role", "offer"],
        "additionalProperties": False,
    },
    run=draft_role_tool,
)


async def draft_take_back_offer_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, "slot", "day")
    today = await _today(ctx)
    slot = _enum(raw, "slot", CALL_SLOTS)
    offer = await call_drafts.own_offer(
        ctx.db, ctx.actor, Slot(slot) if slot else None, _day(raw, "day", today, required=False), today=today
    )
    return await _keep_action(ctx, await call_drafts.offer_off(ctx.db, ctx.actor, offer, today=today))


DRAFT_TAKE_BACK_OFFER = Tool(
    name="draft_take_back_offer",
    description=(
        "Draft taking back an offer the member made, which calls it off. Only the member's own offers. With "
        "several open, it says which and you ask. Dinnerbell shows the member the draft with Confirm and Cancel, "
        "and nothing changes until they confirm."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "slot": {
                "type": "string",
                "enum": CALL_SLOTS,
                "description": "The offer's meal, or an empty string for the member's only open offer.",
            },
            "day": {
                "type": "string",
                "description": "The offer's day: today, tomorrow, or YYYY-MM-DD. An empty string for today with a "
                "slot, or for any day without one.",
            },
        },
        "required": ["slot", "day"],
        "additionalProperties": False,
    },
    run=draft_take_back_offer_tool,
)


MAX_NEEDS = 5
GUEST_ANSWERS = {"": None, "in": Status.IN, "out": Status.OUT}
GUEST_ROLES = {"": None, **ROLE_NAMES}


def _names(raw: Mapping[str, Any], name: str) -> list[str]:
    value = raw.get(name)
    if not isinstance(value, list) or len(value) > MAX_NEEDS or not all(isinstance(v, str) for v in value):
        raise ToolInputError(f"{name} is a list of at most {MAX_NEEDS} strings.")
    if any(len(v) > MAX_QUERY_LENGTH for v in value):
        raise ToolInputError(f"Each of {name} is at most {MAX_QUERY_LENGTH} characters.")
    return [v.strip() for v in value if v.strip()]


async def draft_invite_guest_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, "slot", "day", "name", "needs")
    today = await _today(ctx)
    event = await _call(ctx, raw, today)
    name = _text(raw, "name", empty=False)
    if not name:
        raise ToolInputError("name is the guest's name, as the member wrote it.")
    spec = await call_drafts.invite_guest(ctx.db, ctx.actor, event, name, _names(raw, "needs"), today=today)
    return await _keep_action(ctx, spec)


DRAFT_INVITE_GUEST = Tool(
    name="draft_invite_guest",
    description=(
        "Draft inviting a guest to a call while answers are open: the household's saved guest with that exact "
        "name, or a new guest. Use the name exactly as the member wrote it; never make one up. A new guest can "
        "have dietary needs the member named, from the household's dietary tags. A guest without Slack is in at "
        "once, and the member answers for them. Dinnerbell shows the member the draft with Confirm and Cancel, "
        "and nothing changes until they confirm."
    ),
    input_schema={
        "type": "object",
        "properties": {
            **CALL_PROPERTIES,
            "name": {"type": "string", "description": "The guest's name, as the member wrote it."},
            "needs": {
                "type": "array",
                "items": {"type": "string"},
                "description": "A new guest's dietary needs the member named, such as vegetarian. Empty for none.",
            },
        },
        "required": ["slot", "day", "name", "needs"],
        "additionalProperties": False,
    },
    run=draft_invite_guest_tool,
)


async def draft_guest_answer_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, "slot", "day", "name", "answer", "role", "offer")
    today = await _today(ctx)
    event = await _call(ctx, raw, today)
    status = GUEST_ANSWERS[_enum(raw, "answer", list(GUEST_ANSWERS))]
    chosen = GUEST_ROLES[_enum(raw, "role", list(GUEST_ROLES))]
    if (status is None) == (chosen is None):
        raise ToolInputError("Send an answer or a role, not both: the other is an empty string.")
    spec = await call_drafts.guest_answer(
        ctx.db,
        ctx.actor,
        event,
        _text(raw, "name", empty=False),
        status=status,
        offered_role=chosen,
        offered=_flag(raw, "offer"),
        today=today,
        now=ctx.now,
    )
    return await _keep_action(ctx, spec)


DRAFT_GUEST_ANSWER = Tool(
    name="draft_guest_answer",
    description=(
        "Answer for a guest the member invited who isn't on Slack: in or out, or a role (cook, pickup, "
        "or order) taken or given up for them. Use the guest's name as the member wrote it. Only the member who "
        "invited a guest answers for them." + at_once("one that lets the call's answers close early")
    ),
    input_schema={
        "type": "object",
        "properties": {
            **CALL_PROPERTIES,
            "name": {"type": "string", "description": "The guest's name, as the member wrote it."},
            "answer": {
                "type": "string",
                "enum": list(GUEST_ANSWERS),
                "description": "in or out, or an empty string when this is a role.",
            },
            "role": {
                "type": "string",
                "enum": list(GUEST_ROLES),
                "description": "A role for the guest, or an empty string when this is an answer.",
            },
            "offer": {"type": "boolean", "description": "For a role: true to take it, false to give it up."},
        },
        "required": ["slot", "day", "name", "answer", "role", "offer"],
        "additionalProperties": False,
    },
    run=draft_guest_answer_tool,
)


async def draft_call_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, "slot", "day")
    today = await _today(ctx)
    slot = Slot(_enum(raw, "slot", [s.value for s in Slot]))
    day = _day(raw, "day", today, required=True) or today
    any_time = is_test_instance(ctx.session.instance_label)
    spec = await call_drafts.start_call(ctx.db, ctx.actor, slot, day, today=today, now=ctx.now, any_time=any_time)
    return await _keep_action(ctx, spec)


DRAFT_CALL = Tool(
    name="draft_call",
    description=(
        "Draft starting a call for a meal on a day, today or up to a week ahead, when the member wants one that "
        "isn't scheduled, or starting a called-off one again. Today's opens at once; a later day's opens at the "
        "usual time. Dinnerbell shows the member the draft with Confirm and Cancel, and nothing changes until "
        "they confirm."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "slot": {"type": "string", "enum": [s.value for s in Slot], "description": "The meal."},
            "day": {"type": "string", "description": "today, tomorrow, or YYYY-MM-DD."},
        },
        "required": ["slot", "day"],
        "additionalProperties": False,
    },
    run=draft_call_tool,
)


# Gaps #400 fills, in any conversation: claiming coordinating, posting a call early, and the
# member's own guests -----------------------------------------------------------------------------

DRAFTS = " Dinnerbell shows the member the draft with Confirm and Cancel, and nothing changes until they confirm."


async def draft_coordinate_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, "slot", "day")
    today = await _today(ctx)
    event = await _call(ctx, raw, today)
    return await _keep_action(ctx, await call_drafts.coordinate(ctx.db, ctx.actor, event, today=today, now=ctx.now))


DRAFT_COORDINATE = Tool(
    name="draft_coordinate",
    description=(
        "Draft the member taking on coordinating a call nobody coordinates, as I'll coordinate does, while "
        "answers or the vote are open. It puts them in, or, while voting, joins them late first." + DRAFTS
    ),
    input_schema={
        "type": "object",
        "properties": dict(CALL_PROPERTIES),
        "required": ["slot", "day"],
        "additionalProperties": False,
    },
    run=draft_coordinate_tool,
)


async def draft_nomination_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, *NOMINATION_FIELDS)
    today = await _today(ctx)
    event = await _call(ctx, raw, today)
    picks, taking_back = _flag(raw, "dinnerbell_picks"), _flag(raw, "take_back")
    name, cuisine = _text(raw, "name", empty=picks or taking_back), _text(raw, "cuisine")
    number = _whole(raw, "nomination", 0, 2**62)
    if taking_back:
        if cuisine:
            raise ToolInputError(going_out_drafts.NO_CUISINE_TO_TAKE_BACK)
        spec = await going_out_drafts.take_back(
            ctx.db, ctx.actor, event, number=number, name=name, dinnerbell_picks=picks, today=today
        )
    elif number:
        raise ToolInputError("nomination is only for taking one back; send 0 to nominate a place.")
    else:
        spec = await going_out_drafts.nominate(
            ctx.db, ctx.actor, event, name=name, cuisine=cuisine, dinnerbell_picks=picks, today=today
        )
    return await _keep_action(ctx, spec)


NOMINATION_FIELDS = ("slot", "day", "name", "cuisine", "dinnerbell_picks", "take_back", "nomination")
DRAFT_NOMINATION = Tool(
    name="draft_nomination",
    description=(
        "Draft nominating a place to go out to, while answers are open and the member is in: any catalog "
        "restaurant, a new one with its cuisine, or, with dinnerbell_picks, Let Dinnerbell pick. With take_back, "
        "draft taking back the member's own." + DRAFTS
    ),
    input_schema={
        "type": "object",
        "properties": {
            **CALL_PROPERTIES,
            "name": {"type": "string", "description": "The place, or empty."},
            "cuisine": {"type": "string", "description": "A new place's, or empty."},
            "dinnerbell_picks": {"type": "boolean", "description": "With name empty."},
            "take_back": {"type": "boolean"},
            "nomination": {"type": "integer", "description": "With take_back, its number, or 0 to use name."},
        },
        "required": list(NOMINATION_FIELDS),
        "additionalProperties": False,
    },
    run=draft_nomination_tool,
)


async def draft_post_call_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, "slot", "day")
    today = await _today(ctx)
    slot = Slot(_enum(raw, "slot", [s.value for s in Slot]))
    day = _day(raw, "day", today, required=True) or today
    return await _keep_action(ctx, await call_drafts.post_call(ctx.db, ctx.actor, slot, day, today=today, now=ctx.now))


DRAFT_POST_CALL = Tool(
    name="draft_post_call",
    description=(
        "Draft posting a call now instead of at its usual time, such as tomorrow's lunch tonight. With no call for "
        "that day yet, the draft starts one and posts it. Answers open at once; the deadlines keep that day's "
        "times. To start a call that opens at the usual time, or one called off again, use draft_call." + DRAFTS
    ),
    input_schema={
        "type": "object",
        "properties": {
            "slot": {"type": "string", "enum": [s.value for s in Slot], "description": "The meal."},
            "day": {"type": "string", "description": "today, tomorrow, or YYYY-MM-DD."},
        },
        "required": ["slot", "day"],
        "additionalProperties": False,
    },
    run=draft_post_call_tool,
)


async def draft_uninvite_guest_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, "slot", "day", "name")
    today = await _today(ctx)
    event = await _call(ctx, raw, today)
    spec = await call_drafts.uninvite_guest(ctx.db, ctx.actor, event, _text(raw, "name", empty=False), today=today)
    return await _keep_action(ctx, spec)


DRAFT_UNINVITE_GUEST = Tool(
    name="draft_uninvite_guest",
    description=(
        "Draft taking a guest the member invited off a call while answers are open. Only the member's own guests, "
        "by the name the member wrote." + DRAFTS
    ),
    input_schema={
        "type": "object",
        "properties": {
            **CALL_PROPERTIES,
            "name": {"type": "string", "description": "The guest's name, as the member wrote it."},
        },
        "required": ["slot", "day", "name"],
        "additionalProperties": False,
    },
    run=draft_uninvite_guest_tool,
)


async def draft_guest_needs_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, "slot", "day", "name", "add", "remove")
    today = await _today(ctx)
    event = await _call(ctx, raw, today)
    name = _text(raw, "name", empty=False)
    add, remove = _names(raw, "add"), _names(raw, "remove")
    spec = await call_drafts.guest_needs(ctx.db, ctx.actor, event, name, add, remove, today=today)
    return await _keep_action(ctx, spec)


DRAFT_GUEST_NEEDS = Tool(
    name="draft_guest_needs",
    description=(
        "Draft adding dietary needs to a guest the member invited to a call, or taking some off, while answers are "
        "open, by the names of the household's dietary tags. Only the member's own guests, by the name the member "
        "wrote. A guest with Slack changes their own. It changes the saved guest's needs for every call they're "
        "in. You never see a guest's needs, so don't guess at them." + DRAFTS
    ),
    input_schema={
        "type": "object",
        "properties": {
            **CALL_PROPERTIES,
            "name": {"type": "string", "description": "The guest's name, as the member wrote it."},
            "add": {"type": "array", "items": {"type": "string"}, "description": "Needs to add. Empty for none."},
            "remove": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Needs to take off. Empty for none.",
            },
        },
        "required": ["slot", "day", "name", "add", "remove"],
        "additionalProperties": False,
    },
    run=draft_guest_needs_tool,
)


# The member's own data, in private only (#253) --------------------------------------------------

PRIVATE_ONLY = (
    "That works only in a private conversation: a direct message with Dinnerbell, or the Assistant page on the "
    "web. Tell the member to ask there."
)
"""``run_tool`` offers a private-only tool nowhere else, so the model never sees this; it's the
tool's own check, in case it's ever reached another way."""
LEVEL_NAMES = list(LEVELS)
RATING_NAMES = ["", *(r.value for r in Rating)]
ISSUE_NAMES = [i.value for i in PlaceIssue]
OWN = "The member's own only, and only when they ask. "
CONFIRMS = " Nothing changes until the member confirms the draft."
AT_ONCE = " Dinnerbell does it at once and shows the member a record with Undo. The result says what changed."


def at_once_unless(drafts_instead: str) -> str:
    """How an own-data tool describes acting at once (#374), with what still drafts."""
    return (
        f" Dinnerbell does it at once and shows the member a record with Undo, except {drafts_instead}, which is a "
        "draft the member confirms. The result says which."
    )


def _private(ctx: ToolContext) -> None:
    if not ctx.private:
        raise ToolRefusal(PRIVATE_ONLY)


def _note(raw: Mapping[str, Any], name: str, most: int) -> str:
    """A note the member wrote, or empty. As the feedback form takes up to twice ``most``, the
    service refuses a longer note once it's trimmed, in its own words."""
    value = raw.get(name)
    if not isinstance(value, str):
        raise ToolInputError(f"{name} must be a string; send an empty string for none.")
    if len(value) > most * 2:
        raise ToolInputError(f"{name} is at most {most} characters.")
    return value


async def look_up_my_preferences_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _private(ctx)
    _fields(raw, "name")
    found = await own_drafts.my_levels(ctx.db, ctx.actor, _text(raw, "name"), today=await _today(ctx))
    return json.dumps(found, ensure_ascii=False)


LOOK_UP_MY_PREFERENCES = Tool(
    name="look_up_my_preferences",
    description=(
        OWN + "Look up the member's levels on Preferences (veto, or -2 to 2; 0 is no opinion) for tags and catalog "
        "items, and their away days (first, last, back: YYYY-MM-DD, or null). With a name, every tag and item whose "
        "name contains it; with an empty string, only those they set. from_your_ratings: what their own ratings did "
        "to their score, or null. Also their dietary_needs, the household's dietary_tags they pick from, and "
        "can_usually: whether they usually cook, pick up, and order."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "Text the name contains, or an empty string.",
            }
        },
        "required": ["name"],
        "additionalProperties": False,
    },
    run=look_up_my_preferences_tool,
    private_only=True,
)


async def draft_preference_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _private(ctx)
    _fields(raw, "what", "name", "level")
    what = _enum(raw, "what", list(own_drafts.WHAT))
    name = _text(raw, "name", empty=False)
    level = Stance.parse(_enum(raw, "level", LEVEL_NAMES))
    spec = await own_drafts.stance_draft(ctx.db, ctx.actor, what, name, level, today=await _today(ctx))
    return await _keep_action(ctx, spec)


DRAFT_PREFERENCE = Tool(
    name="draft_preference",
    description=(
        OWN + 'Set one of the member\'s levels on Preferences, such as "veto mushrooms": on a tag or catalog item, '
        "by its name as look_up_my_preferences or look_up_catalog_items returned it."
        + at_once_unless("lifting a veto, or a level on an item their own ratings move")
    ),
    input_schema={
        "type": "object",
        "properties": {
            "what": {
                "type": "string",
                "enum": list(own_drafts.WHAT),
                "description": "An empty string for whichever has that name.",
            },
            "name": {"type": "string", "description": "The name."},
            "level": {"type": "string", "enum": LEVEL_NAMES, "description": "-2 dislike to 2 love."},
        },
        "required": ["what", "name", "level"],
        "additionalProperties": False,
    },
    run=draft_preference_tool,
    private_only=True,
)


async def look_up_my_feedback_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _private(ctx)
    _fields(raw, "name")
    return json.dumps(await own_drafts.my_meals(ctx.db, ctx.actor, _text(raw, "name"), now=ctx.now), ensure_ascii=False)


LOOK_UP_MY_FEEDBACK = Tool(
    name="look_up_my_feedback",
    description=(
        OWN + "Look up meals the member ate that still take their feedback (open 7 days), newest first, each with "
        "a meal number for draft_feedback, and yours: their feedback so far, or null. cook_to_thank is true for a "
        "home meal someone else cooked. Call it before draft_feedback."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "Text the name contains, or an empty string.",
            }
        },
        "required": ["name"],
        "additionalProperties": False,
    },
    run=look_up_my_feedback_tool,
    private_only=True,
)


async def draft_feedback_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _private(ctx)
    _fields(raw, "meal", "rating", "went_wrong", "what_went_wrong", "thank_cook", "cook_note")
    rating = _enum(raw, "rating", RATING_NAMES)
    wrong = raw.get("went_wrong")
    if not isinstance(wrong, list) or not all(isinstance(w, str) and w in ISSUE_NAMES for w in wrong):
        raise ToolInputError(f"went_wrong is a list of {', '.join(ISSUE_NAMES)}; empty for none.")
    data = FeedbackInput(
        rating=Rating(rating) if rating else None,
        place_issues=frozenset(PlaceIssue(w) for w in wrong),
        issue_note=_note(raw, "what_went_wrong", ISSUE_NOTE_MAX) or None,
        cook_thanks=_flag(raw, "thank_cook"),
        cook_note=_note(raw, "cook_note", COOK_NOTE_MAX) or None,
    )
    meal = _whole(raw, "meal", 1, 2**62)
    return await _keep_action(ctx, await own_drafts.feedback_draft(ctx.db, ctx.actor, meal, data, now=ctx.now))


DRAFT_FEEDBACK = Tool(
    name="draft_feedback",
    description=(
        OWN + "Give the member's feedback on a meal from look_up_my_feedback, every part optional. It replaces "
        "theirs, so keep what they didn't change from yours; all empty takes it back."
        + at_once_unless(
            "their first feedback on a meal, and feedback that thanks the cook, leaves them a note, or replaces either"
        )
    ),
    input_schema={
        "type": "object",
        "properties": {
            "meal": {"type": "integer", "description": "The meal's number from look_up_my_feedback."},
            "rating": {
                "type": "string",
                "enum": RATING_NAMES,
                "description": "An empty string for none.",
            },
            "went_wrong": {
                "type": "array",
                "items": {"type": "string", "enum": ISSUE_NAMES},
                "description": "A restaurant's problems.",
            },
            "what_went_wrong": {
                "type": "string",
                "description": f"For other, the member's words, at most {ISSUE_NOTE_MAX} characters, or empty.",
            },
            "thank_cook": {"type": "boolean", "description": "Only with cook_to_thank."},
            "cook_note": {
                "type": "string",
                "description": f"With thank_cook, the member's words, at most {COOK_NOTE_MAX} characters, or empty.",
            },
        },
        "required": ["meal", "rating", "went_wrong", "what_went_wrong", "thank_cook", "cook_note"],
        "additionalProperties": False,
    },
    run=draft_feedback_tool,
    private_only=True,
)


async def draft_away_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _private(ctx)
    _fields(raw, "first", "last", "clear")
    today = await _today(ctx)
    clear = _flag(raw, "clear")
    first = _day(raw, "first", today, required=not clear)
    last = _day(raw, "last", today, required=not clear)
    if clear and (first or last):
        raise ToolInputError("To clear the away days, send empty strings for first and last.")
    spec = await own_drafts.away_draft(ctx.db, ctx.actor, first, last, clear=clear, today=today)
    return await _keep_action(ctx, spec)


DRAFT_AWAY = Tool(
    name="draft_away",
    description=(
        OWN + "Set the member's away days, first and last day included, replacing theirs; calls then answer them "
        'Out. Or clear them, as "I\'m back" does.' + at_once_unless("a change that lets a call's answers close early")
    ),
    input_schema={
        "type": "object",
        "properties": {
            "first": {
                "type": "string",
                "description": "today, tomorrow, or YYYY-MM-DD; empty to clear.",
            },
            "last": {
                "type": "string",
                "description": "today, tomorrow, or YYYY-MM-DD; empty to clear.",
            },
            "clear": {"type": "boolean", "description": "true to clear them."},
        },
        "required": ["first", "last", "clear"],
        "additionalProperties": False,
    },
    run=draft_away_tool,
    private_only=True,
)


async def draft_dietary_needs_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _private(ctx)
    _fields(raw, "add", "remove")
    add, remove = _names(raw, "add"), _names(raw, "remove")
    return await _keep_action(ctx, await own_drafts.needs_draft(ctx.db, ctx.actor, add, remove))


DRAFT_DIETARY_NEEDS = Tool(
    name="draft_dietary_needs",
    description=(
        OWN + "Add dietary needs to the member's, or take some off, by the names of the household's "
        "dietary tags, as look_up_my_preferences returns them in dietary_tags. Every meal they're in or maybe for "
        "then fits their needs. A name that isn't a dietary tag can't be a need." + at_once_unless("taking one off")
    ),
    input_schema={
        "type": "object",
        "properties": {
            "add": {"type": "array", "items": {"type": "string"}, "description": "Needs to add. Empty for none."},
            "remove": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Needs to take off. Empty for none.",
            },
        },
        "required": ["add", "remove"],
        "additionalProperties": False,
    },
    run=draft_dietary_needs_tool,
    private_only=True,
)
CAN_USUALLY_CHANGES = {"": None, "on": True, "off": False}


async def draft_can_usually_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _private(ctx)
    _fields(raw, "cook", "pick_up", "order")
    changes = {name: CAN_USUALLY_CHANGES[_enum(raw, name, list(CAN_USUALLY_CHANGES))] for name in raw}
    return await _keep_action(ctx, await own_drafts.can_usually_draft(ctx.db, ctx.actor, changes))


CAN_USUALLY_PROPERTY = {"type": "string", "enum": list(CAN_USUALLY_CHANGES), "description": "on, off, or empty."}
DRAFT_CAN_USUALLY = Tool(
    name="draft_can_usually",
    description=(
        OWN + 'Set the member\'s "I can usually" on Preferences: whether they usually cook, pick up, and order. '
        "Answering In on a call turns on those offers for it." + AT_ONCE
    ),
    input_schema={
        "type": "object",
        "properties": {"cook": CAN_USUALLY_PROPERTY, "pick_up": CAN_USUALLY_PROPERTY, "order": CAN_USUALLY_PROPERTY},
        "required": ["cook", "pick_up", "order"],
        "additionalProperties": False,
    },
    run=draft_can_usually_tool,
    private_only=True,
)


# Housemates' Preferences, in private and only with Memory on (#367) -----------------------------


async def look_up_housemates_preferences_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _private(ctx)
    _fields(raw, "member", "name")
    who = _text(raw, "member")
    wanted = None
    if who:
        wanted = catalog_edits.labeled(ctx.session.pseudonyms, who)
        if wanted is None or wanted == ctx.actor.id:
            raise ToolRefusal(NO_SUCH_HOUSEMATE)
    found = await housemates.preferences(ctx.db, ctx.actor, _text(raw, "name"), wanted, ctx.session.label)
    if wanted is not None and not found["housemates"]:
        raise ToolRefusal(NO_SUCH_HOUSEMATE)
    return json.dumps(found, ensure_ascii=False)


NO_SUCH_HOUSEMATE = (
    "That isn't a housemate on the roster. Use another active member's label, such as Member 2, or an empty "
    "string for every housemate; the member's own are in look_up_my_preferences."
)
LOOK_UP_HOUSEMATES_PREFERENCES = Tool(
    name="look_up_housemates_preferences",
    description=(
        "Look up housemates' Preferences: for each other active member, by label, the tags and catalog items they "
        "set a level on (veto, or -2 to 2) whose names contain name, or all they set with an empty string; their "
        "dietary_needs; and can_usually: whether they usually cook, pick up, and order. Read these first for a "
        "question about what a housemate likes or would eat, before Memory. Never their ratings, feedback, or away "
        "days. Never say whose stance kept a pick out of a call."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "member": {"type": "string", "description": "A housemate's label, such as Member 2, or an empty string."},
            "name": {"type": "string", "description": "Text the name contains, or an empty string."},
        },
        "required": ["member", "name"],
        "additionalProperties": False,
    },
    run=look_up_housemates_preferences_tool,
    private_only=True,
    memory_only=True,
)


# A note the member asks to save, only with Memory on (#434) -------------------------------------

MAX_QUOTE_CHARS = 4_000
"""As long as a message can be (``conversation.MAX_MESSAGE_CHARS``)."""
NO_MESSAGE = "save_note works only while answering a member's message."
TOO_MANY_NOTES = (
    f"Not saved: a message saves at most {MAX_NOTES_PER_MESSAGE} notes. Tell the member to ask for the rest in "
    "another message."
)
DID_ENOUGH = (
    f"Not saved: this message did {MAX_DIRECT_ACTIONS} things at once already. Tell the member to ask again in "
    "another message."
)


def _string(raw: Mapping[str, Any], name: str, most: int) -> str:
    value = raw.get(name)
    if not isinstance(value, str):
        raise ToolInputError(f"{name} must be a string.")
    if len(value) > most:
        raise ToolInputError(f"{name} is at most {most} characters.")
    return value


async def save_note_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, "kind", "text", "quote")
    kind = _enum(raw, "kind", list(KINDS))
    text = _string(raw, "text", MAX_FACT_CHARS)
    quote = _string(raw, "quote", MAX_QUOTE_CHARS)
    if not ctx.session.message:
        raise ToolRefusal(NO_MESSAGE)
    if ctx.session.notes_saved >= MAX_NOTES_PER_MESSAGE:
        raise ToolRefusal(TOO_MANY_NOTES)
    if ctx.session.acted >= MAX_DIRECT_ACTIONS:
        raise ToolRefusal(DID_ENOUGH)
    done = await notes.save_note(
        ctx.db, ctx.actor, ctx.session.key, kind=kind, text=text, quote=quote, message=ctx.session.message, now=ctx.now
    )
    if done.refused:
        raise ToolRefusal(done.told)
    if done.wrote:
        ctx.session.notes_saved += 1
    return done.told


SAVE_NOTE = Tool(
    name="save_note",
    description=(
        "Save one note about the member you're answering, in their own notes, only when they ask you to remember or "
        "save something about their own tastes or habits; never when they don't ask. It's saved at once, and they "
        "see, edit, and remove it on the Assistant page. Never for what Preferences can hold (a level on a tag or "
        "catalog item, a dietary need, or I can usually): use the own-data tools for those. kind: like, dislike, "
        "usual (what they usually order, cook, or eat), experience (how a meal went), belief (a religious or "
        "ethical rule they keep), or routine. text: one short phrase without a subject, in their words lightly "
        f'reworded, such as "avoids raw fish", at most {MAX_FACT_CHARS} characters, about them alone, with no '
        "names, labels, links, or medical reasons. quote: at least three exact words of their newest message that "
        "say it. The result says whether it's saved, and if not, why."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": list(KINDS), "description": "What the note is."},
            "text": {"type": "string", "description": f"The note, at most {MAX_FACT_CHARS} characters."},
            "quote": {"type": "string", "description": "The member's exact words that say it."},
        },
        "required": ["kind", "text", "quote"],
        "additionalProperties": False,
    },
    run=save_note_tool,
    memory_only=True,
)


# Coordinating, in private only (#252) -----------------------------------------------------------

COORDINATOR = "The call's coordinator's only; the service refuses anyone else. "
WAYS = ["", *(m.value for m in MODE_ORDER)]
"""The ways to switch a home meal to: going out has no way to change, and nothing changes to it (#57)."""
WHO = "A label such as Member 2, from look_up_coordinating or the conversation, or an empty string."
MAX_REASON = 280
"""Twice a call-off reason's 140 characters: ``clean_cancel_note`` cuts it to those."""


async def _coordinated(ctx: ToolContext, raw: Mapping[str, Any], today: date) -> Any:
    slot = _enum(raw, "slot", CALL_SLOTS)
    ref = CallRef(slot=Slot(slot) if slot else None, day=_day(raw, "day", today, required=False))
    return await coordinating.coordinated_call(ctx.db, ctx.actor, ref, default_call_id=ctx.session.call_id, today=today)


def _who(raw: Mapping[str, Any], name: str) -> str:
    return _text(raw, name)


def _way(raw: Mapping[str, Any]) -> Mode | None:
    way = _enum(raw, "way", WAYS)
    return Mode(way) if way else None


async def look_up_coordinating_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _private(ctx)
    _fields(raw, "slot", "day")
    today = await _today(ctx)
    event = await _coordinated(ctx, raw, today)
    found = await coordinating.look_up(ctx.db, ctx.actor, event, label=ctx.session.label, today=today)
    return json.dumps(found, ensure_ascii=False)


LOOK_UP_COORDINATING = Tool(
    name="look_up_coordinating",
    description=(
        COORDINATOR + "Look up a call the member coordinates: who's in, as labels, with the roles each offered; "
        "guests_in; while voting, each pick's number, name, mode, and whether it's tied, and shuffles_left; once "
        "decided, the decision: name, mode, ways the place allows, meal_time, who has each role, and whether you "
        "wait on the coordinator to choose roles; and going_out, as look_up_call's. Never anyone's vote or a tally. "
        "Call it before the other coordinating drafts."
    ),
    input_schema={
        "type": "object",
        "properties": dict(CALL_PROPERTIES),
        "required": ["slot", "day"],
        "additionalProperties": False,
    },
    run=look_up_coordinating_tool,
    private_only=True,
)


async def draft_decide_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _private(ctx)
    _fields(raw, "slot", "day", "pick", "name", "mode", "break_tie", "way", "lead", "pickup")
    today = await _today(ctx)
    event = await _coordinated(ctx, raw, today)
    mode = _enum(raw, "mode", ["", *PICK_MODES])
    roles = coordinating.Roles(way=_way(raw), lead=_who(raw, "lead"), pickup=_who(raw, "pickup"))
    handle = _whole(raw, "pick", 0, 2**62)
    spec = await coordinating.decide(
        ctx.db,
        ctx.actor,
        event,
        handle=handle,
        name=_text(raw, "name", empty=bool(handle)),
        mode=Mode(mode) if mode else None,
        tie=_flag(raw, "break_tie"),
        roles=roles,
        labels=ctx.session.pseudonyms,
        label=ctx.session.label,
        today=today,
    )
    return await _keep_action(ctx, spec)


DRAFT_DECIDE = Tool(
    name="draft_decide",
    description=(
        COORDINATOR + 'Draft deciding a voting call on one pick now, such as "lock the taco place": a lock, or with '
        "break_tie, breaking a tie between tied picks. Send the pick's number from look_up_coordinating, or 0 with "
        "a name and mode. Optionally assign its roles too: way, lead (who cooks or orders), and pickup (who picks "
        "up), each by label; empty for the first volunteer, or for dine_in." + CONFIRMS
    ),
    input_schema={
        "type": "object",
        "properties": {
            **CALL_PROPERTIES,
            "pick": {"type": "integer", "description": "The pick's number, or 0 to use name."},
            "name": {"type": "string", "description": "With pick 0, the pick's name. Otherwise empty."},
            "mode": {"type": "string", "enum": ["", *PICK_MODES], "description": "The pick's mode, or empty."},
            "break_tie": {"type": "boolean", "description": "true to break a tie, false to lock."},
            "way": {"type": "string", "enum": WAYS, "description": "Switch the way, or empty to keep it."},
            "lead": {"type": "string", "description": WHO},
            "pickup": {"type": "string", "description": WHO},
        },
        "required": ["slot", "day", "pick", "name", "mode", "break_tie", "way", "lead", "pickup"],
        "additionalProperties": False,
    },
    run=draft_decide_tool,
    private_only=True,
)


async def draft_shuffle_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _private(ctx)
    _fields(raw, "slot", "day")
    today = await _today(ctx)
    event = await _coordinated(ctx, raw, today)
    return await _keep_action(ctx, await coordinating.shuffle(ctx.db, ctx.actor, event, today=today))


DRAFT_SHUFFLE = Tool(
    name="draft_shuffle",
    description=COORDINATOR + "Draft shuffling a voting call's picks, at most 3 times a call." + CONFIRMS,
    input_schema={
        "type": "object",
        "properties": dict(CALL_PROPERTIES),
        "required": ["slot", "day"],
        "additionalProperties": False,
    },
    run=draft_shuffle_tool,
    private_only=True,
)


async def draft_plan_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _private(ctx)
    _fields(raw, "slot", "day", "meal_time", "place", "way", "lead", "pickup")
    today = await _today(ctx)
    event = await _coordinated(ctx, raw, today)
    at_text = _text(raw, "meal_time")
    at: time | None = None
    if at_text:
        if not _TIME.fullmatch(at_text):
            raise ToolInputError("meal_time is HH:MM on a 24-hour clock, such as 19:00, or an empty string.")
        try:
            at = time.fromisoformat(at_text.zfill(5))
        except ValueError:
            raise ToolInputError("meal_time is HH:MM on a 24-hour clock, such as 19:00, or an empty string.") from None
    request = coordinating.PlanRequest(
        meal_time=at, place=_text(raw, "place"), way=_way(raw), lead=_who(raw, "lead"), pickup=_who(raw, "pickup")
    )
    spec = await coordinating.plan(
        ctx.db,
        ctx.actor,
        event,
        request,
        labels=ctx.session.pseudonyms,
        label=ctx.session.label,
        today=today,
        now=ctx.now,
    )
    return await _keep_action(ctx, spec)


DRAFT_PLAN = Tool(
    name="draft_plan",
    description=(
        COORDINATOR + "Draft changing a decided call's plan, as Adjust does: the meal time, the place (a catalog "
        "name), the way (cook, pickup, delivery), and who does each role by label: lead cooks or orders, pickup "
        "picks up. Empty strings leave a part as it is." + CONFIRMS
    ),
    input_schema={
        "type": "object",
        "properties": {
            **CALL_PROPERTIES,
            "meal_time": {"type": "string", "description": "HH:MM on a 24-hour clock, or empty."},
            "place": {"type": "string", "description": "A catalog item's name, or empty."},
            "way": {"type": "string", "enum": WAYS, "description": "The way, or empty."},
            "lead": {"type": "string", "description": WHO},
            "pickup": {"type": "string", "description": WHO},
        },
        "required": ["slot", "day", "meal_time", "place", "way", "lead", "pickup"],
        "additionalProperties": False,
    },
    run=draft_plan_tool,
    private_only=True,
)


async def draft_hand_off_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _private(ctx)
    _fields(raw, "slot", "day", "to")
    today = await _today(ctx)
    event = await _coordinated(ctx, raw, today)
    spec = await coordinating.hand_off(
        ctx.db,
        ctx.actor,
        event,
        _text(raw, "to", empty=False),
        labels=ctx.session.pseudonyms,
        today=today,
    )
    return await _keep_action(ctx, spec)


DRAFT_HAND_OFF = Tool(
    name="draft_hand_off",
    description=COORDINATOR + "Draft handing off coordinating a call to another member, by label." + CONFIRMS,
    input_schema={
        "type": "object",
        "properties": {**CALL_PROPERTIES, "to": {"type": "string", "description": "A label such as Member 2."}},
        "required": ["slot", "day", "to"],
        "additionalProperties": False,
    },
    run=draft_hand_off_tool,
    private_only=True,
)


async def draft_mark_done_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _private(ctx)
    _fields(raw, "slot", "day")
    today = await _today(ctx)
    event = await _coordinated(ctx, raw, today)
    return await _keep_action(ctx, await coordinating.mark_done(ctx.db, ctx.actor, event, today=today, now=ctx.now))


DRAFT_MARK_DONE = Tool(
    name="draft_mark_done",
    description="Draft marking a decided meal done, from its meal time on." + CONFIRMS,
    input_schema={
        "type": "object",
        "properties": dict(CALL_PROPERTIES),
        "required": ["slot", "day"],
        "additionalProperties": False,
    },
    run=draft_mark_done_tool,
    private_only=True,
)


async def draft_call_off_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _private(ctx)
    _fields(raw, "slot", "day", "reason")
    today = await _today(ctx)
    event = await _coordinated(ctx, raw, today)
    reason = raw.get("reason")
    if not isinstance(reason, str) or len(reason) > MAX_REASON:
        raise ToolInputError("reason is the member's own words, at most 140 characters, or an empty string.")
    return await _keep_action(ctx, await coordinating.call_off(ctx.db, ctx.actor, event, reason, today=today))


DRAFT_CALL_OFF = Tool(
    name="draft_call_off",
    description=(
        "Draft calling off a call: the coordinator's, or an ad-hoc call's starter until it's decided. Everyone in "
        "it is told." + CONFIRMS
    ),
    input_schema={
        "type": "object",
        "properties": {
            **CALL_PROPERTIES,
            "reason": {"type": "string", "description": "The member's own reason, or empty."},
        },
        "required": ["slot", "day", "reason"],
        "additionalProperties": False,
    },
    run=draft_call_off_tool,
    private_only=True,
)


async def draft_close_window_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _private(ctx)
    _fields(raw, "slot", "day")
    today = await _today(ctx)
    event = await _coordinated(ctx, raw, today)
    return await _keep_action(ctx, await coordinating.close_window(ctx.db, ctx.actor, event, today=today, now=ctx.now))


DRAFT_CLOSE_WINDOW = Tool(
    name="draft_close_window",
    description=(
        COORDINATOR + "Draft closing a call's open window now: while answers are open, Start the vote now, which "
        "closes answers and opens voting, or, with fewer than two in, ends the call; while voting, Decide now, "
        "which closes voting so the votes so far decide. Everyone sees it." + CONFIRMS
    ),
    input_schema={
        "type": "object",
        "properties": dict(CALL_PROPERTIES),
        "required": ["slot", "day"],
        "additionalProperties": False,
    },
    run=draft_close_window_tool,
    private_only=True,
)
DECISION_MOVES = list(DECISION_TIME_SHIFTS)


async def draft_decision_time_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _private(ctx)
    _fields(raw, "slot", "day", "move")
    today = await _today(ctx)
    event = await _coordinated(ctx, raw, today)
    move = _enum(raw, "move", DECISION_MOVES)
    spec = await coordinating.decision_time(ctx.db, ctx.actor, event, move, today=today, now=ctx.now)
    return await _keep_action(ctx, spec)


DRAFT_DECISION_TIME = Tool(
    name="draft_decision_time",
    description=(
        COORDINATOR + "Draft moving a voting call's decision time: plus15 or plus30 minutes later, or minus15 "
        "minutes earlier, one move at a time, never past 23:59. Earlier can close voting at once, or, after a tie "
        "on going out, end the time to choose, so the household goes out. To close voting now, use draft_close_window."
        + CONFIRMS
    ),
    input_schema={
        "type": "object",
        "properties": {
            **CALL_PROPERTIES,
            "move": {"type": "string", "enum": DECISION_MOVES, "description": "How far to move it."},
        },
        "required": ["slot", "day", "move"],
        "additionalProperties": False,
    },
    run=draft_decision_time_tool,
    private_only=True,
)


async def draft_going_out_choice_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _private(ctx)
    _fields(raw, "slot", "day", "choice")
    today = await _today(ctx)
    event = await _coordinated(ctx, raw, today)
    out = OUT_CHOICES[_enum(raw, "choice", list(OUT_CHOICES))]
    return await _keep_action(ctx, await coordinating.choose_out(ctx.db, ctx.actor, event, out=out, today=today))


OUT_CHOICES = {"go_out": True, "stay_in": False}
DRAFT_GOING_OUT_CHOICE = Tool(
    name="draft_going_out_choice",
    description=(
        COORDINATOR + "When a call's answers tied on going out, draft the choice for the household." + CONFIRMS
    ),
    input_schema={
        "type": "object",
        "properties": {
            **CALL_PROPERTIES,
            "choice": {"type": "string", "enum": list(OUT_CHOICES)},
        },
        "required": ["slot", "day", "choice"],
        "additionalProperties": False,
    },
    run=draft_going_out_choice_tool,
    private_only=True,
)


# Catalog edits and the meal log, in any conversation (#254) ---------------------------------------

ITEM_KINDS = ["", ItemKind.RESTAURANT.value, ItemKind.HOME.value]
MEAL_NAMES = [m.value for m in Meal]
CLEARABLE = ["url", "order_url", "notes", "servings"]
ON_CATALOG = {"": None, "off": False, "back": True}
MAX_LIST = 10
MAX_NOTES_CHARS = 1_000
MAX_EDIT_LINK = 500
"""The longest link a catalog edit takes: its card shows the new link whole, in Slack too, and a
longer one goes on the Catalog page."""
LABELS = "By label, such as Member 2."
KEEP = "Empty keeps it."
ITEM_FIELDS = ("name", "kind")
ITEM_PROPERTIES: dict[str, Any] = {
    "name": {"type": "string"},
    "kind": {"type": "string", "enum": ITEM_KINDS, "description": "Empty for either."},
}


def _strings(raw: Mapping[str, Any], name: str) -> tuple[str, ...]:
    value = raw.get(name)
    if not isinstance(value, list) or len(value) > MAX_LIST or not all(isinstance(v, str) for v in value):
        raise ToolInputError(f"{name} is a list of at most {MAX_LIST} strings.")
    if any(len(v) > MAX_QUERY_LENGTH for v in value):
        raise ToolInputError(f"Each of {name} is at most {MAX_QUERY_LENGTH} characters.")
    return tuple(v.strip() for v in value if v.strip())


def _choices(raw: Mapping[str, Any], name: str, allowed: list[str]) -> frozenset[str]:
    chosen = _strings(raw, name)
    if not set(chosen) <= set(allowed):
        raise ToolInputError(f"{name} holds only {', '.join(allowed)}.")
    return frozenset(chosen)


def _long(raw: Mapping[str, Any], name: str, most: int) -> str:
    value = raw.get(name)
    if not isinstance(value, str) or len(value) > most:
        raise ToolInputError(f"{name} is a string of at most {most:,} characters; empty to keep it.")
    return value


def _item_kind(raw: Mapping[str, Any]) -> ItemKind | None:
    kind = _enum(raw, "kind", ITEM_KINDS)
    return ItemKind(kind) if kind else None


def _named(raw: Mapping[str, Any], what: str = "the item's name") -> str:
    name = _text(raw, "name", empty=False)
    if not name:
        raise ToolInputError(f"name is {what}, as look_up_catalog_items returns it.")
    return name


def _list_of(description: str = "", enum: list[str] | None = None) -> dict[str, Any]:
    items: dict[str, Any] = {"type": "string", "enum": enum} if enum else {"type": "string"}
    return {"type": "array", "items": items, **({"description": description} if description else {})}


RESTAURANT_MODES = [m.value for m in ITEM_MODE_ORDER if m in ALLOWED_MODES[ItemKind.RESTAURANT]]
EDIT_FIELDS = (
    *ITEM_FIELDS,
    "catalog",
    "new_name",
    "modes",
    "meals",
    "add_tags",
    "remove_tags",
    "add_cooks",
    "remove_cooks",
    "url",
    "order_url",
    "notes",
    "servings",
    "clear",
)


async def draft_catalog_edit_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, *EDIT_FIELDS)
    change = catalog_edits.ItemEdit(
        name=_text(raw, "new_name"),
        modes=frozenset(Mode(m) for m in _choices(raw, "modes", RESTAURANT_MODES)),
        meals=frozenset(Meal(m) for m in _choices(raw, "meals", MEAL_NAMES)),
        add_tags=_strings(raw, "add_tags"),
        remove_tags=_strings(raw, "remove_tags"),
        add_cooks=_strings(raw, "add_cooks"),
        remove_cooks=_strings(raw, "remove_cooks"),
        url=_long(raw, "url", MAX_EDIT_LINK),
        order_url=_long(raw, "order_url", MAX_EDIT_LINK),
        notes=_long(raw, "notes", MAX_NOTES_CHARS),
        servings=_whole(raw, "servings", 0, 100),
        clear=_choices(raw, "clear", CLEARABLE),
    )
    on = ON_CATALOG[_enum(raw, "catalog", list(ON_CATALOG))]
    name, kind = _named(raw), _item_kind(raw)
    if on is None:
        spec = await catalog_edits.edit_item(ctx.db, ctx.actor, name, kind, change, labels=ctx.session.pseudonyms)
    elif change != catalog_edits.ItemEdit():
        raise ToolInputError(catalog_edits.ACTIVE_ALONE)
    else:
        spec = await catalog_edits.item_active(ctx.db, ctx.actor, name, kind, active=on)
    return await _keep_action(ctx, spec)


DRAFT_CATALOG_EDIT = Tool(
    name="draft_catalog_edit",
    description=(
        "Draft editing a catalog item, such as making it delivery only, or taking it off the catalog or putting "
        "it back. Send only what changes; empty keeps the rest. The card shows each change." + CONFIRMS
    ),
    input_schema={
        "type": "object",
        "properties": {
            **ITEM_PROPERTIES,
            "catalog": {
                "type": "string",
                "enum": list(ON_CATALOG),
                "description": "off hides it and keeps its history; back undoes that. Then send no other change.",
            },
            "new_name": {"type": "string"},
            "modes": _list_of("A restaurant's ways, replacing them.", RESTAURANT_MODES),
            "meals": _list_of("Replacing them.", MEAL_NAMES),
            "add_tags": _list_of(),
            "remove_tags": _list_of(),
            "add_cooks": _list_of(LABELS),
            "remove_cooks": _list_of(LABELS),
            "url": {"type": "string"},
            "order_url": {"type": "string"},
            "notes": {"type": "string", "description": "Replacing them."},
            "servings": {"type": "integer", "description": "0 keeps them."},
            "clear": _list_of("What to remove.", CLEARABLE),
        },
        "required": list(EDIT_FIELDS),
        "additionalProperties": False,
    },
    run=draft_catalog_edit_tool,
)

MEAL_DAY = "today, yesterday, or YYYY-MM-DD"


def _meal_day(raw: Mapping[str, Any], name: str, today: date, *, empty: bool) -> date | None:
    if _text(raw, name, empty=empty).lower() == "yesterday":
        return today - timedelta(days=1)
    try:
        return _day(raw, name, today, required=False)
    except ToolInputError:
        raise ToolInputError(f"{name} is {MEAL_DAY}.") from None


async def look_up_my_meals_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, "name")
    today = await _today(ctx)
    found = await catalog_edits.my_meals(
        ctx.db, ctx.actor, _text(raw, "name"), private=ctx.private, label=ctx.session.label, today=today
    )
    return json.dumps(found, ensure_ascii=False)


LOOK_UP_MY_MEALS = Tool(
    name="look_up_my_meals",
    description=(
        "Look up the meals the member logged in History, the ones they can edit or delete, newest first: each "
        "meal's number, day, slot, name, from_a_call (its place can't change), and, in private, people who ate, "
        "as labels."
    ),
    input_schema={
        "type": "object",
        "properties": {"name": {"type": "string", "description": "Text the name contains, or empty."}},
        "required": ["name"],
        "additionalProperties": False,
    },
    run=look_up_my_meals_tool,
)

MEAL_FIELDS = ("meal", "delete", "day", "slot", *ITEM_FIELDS, "add_people", "remove_people")


async def draft_meal_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    _fields(raw, *MEAL_FIELDS)
    today = await _today(ctx)
    meal, delete = _whole(raw, "meal", 0, 2**62), _flag(raw, "delete")
    slot = _enum(raw, "slot", CALL_SLOTS)
    change = catalog_edits.MealChange(
        day=_meal_day(raw, "day", today, empty=bool(meal)),
        slot=Slot(slot) if slot else None,
        name=_text(raw, "name", empty=bool(meal)),
        kind=_item_kind(raw),
        add_people=_strings(raw, "add_people"),
        remove_people=_strings(raw, "remove_people"),
    )
    labels = ctx.session.pseudonyms
    if meal:
        spec = await catalog_edits.change_meal(
            ctx.db, ctx.actor, meal, change, delete=delete, labels=labels, today=today
        )
    else:
        if delete or change.remove_people or change.day is None or change.slot is None or not change.name:
            raise ToolInputError(catalog_edits.NEW_MEAL)
        spec = await catalog_edits.log_meal(
            ctx.db,
            ctx.actor,
            change.name,
            change.kind,
            slot=change.slot,
            day=change.day,
            people=change.add_people,
            labels=labels,
            today=today,
        )
    return await _keep_action(ctx, spec)


DRAFT_MEAL = Tool(
    name="draft_meal",
    description=(
        "Draft logging a meal had without a call, such as takeout last night, in History; or editing or deleting "
        "one from look_up_my_meals. Send only what changes; empty keeps the rest." + CONFIRMS
    ),
    input_schema={
        "type": "object",
        "properties": {
            "meal": {"type": "integer", "description": "The meal's number, or 0 to log a new one."},
            "delete": {"type": "boolean", "description": "true deletes it; then send no changes."},
            "day": {"type": "string", "description": f"{MEAL_DAY}."},
            "slot": {"type": "string", "enum": CALL_SLOTS},
            "name": {"type": "string", "description": "A catalog item."},
            "kind": ITEM_PROPERTIES["kind"],
            "add_people": _list_of(f"Who ate. {LABELS} A new meal without any is the member's alone."),
            "remove_people": _list_of(LABELS),
        },
        "required": list(MEAL_FIELDS),
        "additionalProperties": False,
    },
    run=draft_meal_tool,
)


# Local weather (#474) -----------------------------------------------------------------------------


async def look_up_weather_tool(ctx: ToolContext, raw: Mapping[str, Any]) -> str:
    """The local weather as Dinnerbell last stored it. Reads only: never fetches or writes."""
    if raw:
        raise ToolInputError("Send no fields: an empty object.")
    return json.dumps(await weather.look_up(ctx.db, ctx.actor, ctx.now), ensure_ascii=False)


LOOK_UP_WEATHER = Tool(
    name="look_up_weather",
    description=(
        "Look up the household's local weather, as Dinnerbell last updated it every 1 to 3 hours; calling this "
        "never fetches new weather. When local weather is off, it says so. When it's on: place, the place's name; "
        "updated, when the weather last arrived, in household time; age_minutes; stale, true when that's over 6 "
        "hours old; refreshes_failing_since, when Dinnerbell can't reach the weather service; current conditions; "
        "today and tomorrow, each with its condition, high, low, chance and total of precipitation, sunrise, and "
        "sunset, or null; and hours_ahead, each hour not yet over, with its day, time (HH:MM, household time), "
        "condition, temperature, and chance of precipitation. Temperatures come in c and f, wind in kmh and mph, "
        "and precipitation in mm and in; units, imperial or metric, says which to answer in."
    ),
    input_schema={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    run=look_up_weather_tool,
)


TOOLS: tuple[Tool, ...] = (
    LOOK_UP_CATALOG_ITEMS,
    LOOK_UP_HISTORY,
    FIND_CANDIDATES,
    DRAFT_PROPOSAL,
    DRAFT_OFFER,
    DRAFT_CATALOG_ITEMS,
    DRAFT_CATALOG_FROM_LINK,
    LOOK_UP_CALL,
    DRAFT_ANSWER,
    DRAFT_VOTE,
    DRAFT_SUGGESTION,
    DRAFT_ROLE,
    DRAFT_NOMINATION,
    DRAFT_TAKE_BACK_OFFER,
    DRAFT_INVITE_GUEST,
    DRAFT_GUEST_ANSWER,
    DRAFT_CALL,
    DRAFT_POST_CALL,
    DRAFT_COORDINATE,
    DRAFT_UNINVITE_GUEST,
    DRAFT_GUEST_NEEDS,
    LOOK_UP_MY_PREFERENCES,
    DRAFT_PREFERENCE,
    LOOK_UP_MY_FEEDBACK,
    DRAFT_FEEDBACK,
    DRAFT_AWAY,
    DRAFT_DIETARY_NEEDS,
    DRAFT_CAN_USUALLY,
    LOOK_UP_HOUSEMATES_PREFERENCES,
    SAVE_NOTE,
    LOOK_UP_COORDINATING,
    DRAFT_DECIDE,
    DRAFT_SHUFFLE,
    DRAFT_PLAN,
    DRAFT_HAND_OFF,
    DRAFT_MARK_DONE,
    DRAFT_CALL_OFF,
    DRAFT_CLOSE_WINDOW,
    DRAFT_DECISION_TIME,
    DRAFT_GOING_OUT_CHOICE,
    DRAFT_CATALOG_EDIT,
    LOOK_UP_MY_MEALS,
    DRAFT_MEAL,
    LOOK_UP_WEATHER,
)
"""Every tool, in the order requests list them. Later tools come in follow-up issues."""


def tools_for(private: bool, *, memory: bool = False) -> tuple[Tool, ...]:
    """The tools a conversation offers: private-only ones only in ``private``, and housemates'
    Preferences and ``save_note`` only with ``memory`` (#367, #434)."""
    return tuple(tool for tool in TOOLS if (private or not tool.private_only) and (memory or not tool.memory_only))


REFUSALS = (
    ToolRefusal,
    Forbidden,
    NotFound,
    EventRuleViolation,
    InvalidResponse,
    InvalidCatalogInput,
    InvalidMemberInput,
    InvalidFeedback,
    InvalidPreference,
    CatalogRuleViolation,
    InvalidMeal,
)
"""Refusals whose message is safe to send back: written for the person, or for the model."""


async def run_tool(
    name: str,
    raw: object,
    *,
    db: AsyncSession,
    member: Member,
    private: bool,
    now: datetime,
    session: ToolSession | None = None,
    memory: bool = False,
) -> ToolResult:
    """Run the tool ``name`` for the model, as ``tool_actor(member)``, with the member as stored
    now: an earlier call in the same message can have changed them, such as the **I can usually**
    that an In turns into offers. A tool this conversation isn't offered, bad input, and a refusal
    from a service come back as error results for the model to read, never as exceptions.
    ``session`` is the message's; a lone call gets one for the member's web conversation.
    ``memory`` is whether **Memory** is on (#367), for the tools only it offers."""
    tool = next((t for t in tools_for(private, memory=memory) if t.name == name), None)
    if tool is None:
        return ToolResult(f"There's no tool named {name[:40]!r} here.", is_error=True)
    if not isinstance(raw, Mapping):
        return ToolResult("Send the tool's input as an object.", is_error=True)
    shared = session or ToolSession(key=web_key(member.id), pseudonyms=Pseudonyms().with_member(member.id))
    try:
        actor = await own_drafts.fresh(db, member)
        ctx = ToolContext(db=db, actor=actor, private=private, now=now, session=shared)
        return ToolResult(await tool.run(ctx, raw))
    except REFUSALS as exc:
        return ToolResult(str(exc) or "That isn't allowed.", is_error=True)
    except Exception:
        log.exception("assistant tool failed", extra={"tool": tool.name, "member_id": member.id})
        return ToolResult("That didn't work. Don't try it again.", is_error=True)
