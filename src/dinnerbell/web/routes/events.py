# SPDX-License-Identifier: AGPL-3.0-or-later
"""Today and event pages: respond, coordinate, propose, vote, lock, mark done, call it off, close
a window now, and start a called-off call again (spec 11, FR-56).

Every action posts a small form. With HTMX it swaps the event's card in place; without it, it
redirects back to the page it came from. Admin overrides live under ``/events/{id}/admin/`` and
check for an admin here as well as in the service.

On a labeled instance (``config.is_test_instance``), such as test, an admin can also discard a
call, and a called-off call can start again at any time (#60). Elsewhere the discard pages
don't exist (404).
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import date, time
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse
from starlette.responses import Response

from dinnerbell.config import is_test_instance
from dinnerbell.domain.catalog import Mode
from dinnerbell.domain.events import (
    CALL_FINISHED,
    MAX_GUESTS,
    AssignmentRole,
    Details,
    EventRuleViolation,
    EventState,
    IllegalTransition,
    InvalidResponse,
    RoleOffer,
    StaleRun,
    Status,
    Window,
    WindowMoved,
    friendly,
)
from dinnerbell.domain.guests import GuestInput
from dinnerbell.domain.labels import (
    AWAY_CLEARED,
    DECISION_TIME_SHIFTS,
    EITHER_WAY_VALUE,
    MAYBE_GO_OUT,
    OFFER_WORDS,
    SHIFT_WORDS,
    choosing_ended,
    short_day,
)
from dinnerbell.domain.meals import PICK_SLOT, Slot
from dinnerbell.domain.members import InvalidMemberInput
from dinnerbell.domain.offers import MAX_CAPACITY
from dinnerbell.services import (
    activity,
    away,
    call_admin,
    calls,
    coordinator,
    discard,
    event_views,
    feedback,
    fun,
    going_out,
    guests,
    offers,
)
from dinnerbell.services.errors import Forbidden, NotFound
from dinnerbell.services.lifecycle import CallExists
from dinnerbell.web.auth import (
    AdminCSRFChecked,
    AdminPrincipal,
    Context,
    CSRFChecked,
    Database,
    GuestCSRFChecked,
    GuestOrMember,
    Principal,
)
from dinnerbell.web.context import AppContext
from dinnerbell.web.forms import BadFormValue, RowId, choice, iso_date, optional_int, parse_id
from dinnerbell.web.redirects import local_redirect
from dinnerbell.web.render import is_htmx, render
from dinnerbell.web.routes.pages import FEEDBACK_NOTICES, today_feedback, today_page

router = APIRouter()

Field = Annotated[str, Form(max_length=200)]
Many = Annotated[list[str] | None, Form()]
Run = Annotated[str, Form(max_length=20)]
"""The run of the call the card showed, so a card left open across a restart can't act on the
newer run. Required: every card that posts here writes it."""
STALE = "That can't happen anymore. Reload the page to see what changed."
RULE_ERRORS = (EventRuleViolation, InvalidResponse, BadFormValue, InvalidMemberInput, Forbidden)

# What a screen reader hears after a card's action works (#336) ----------------------------------
#
# The card swapped in carries it as data-announce, and app.js puts it in the page's status line,
# which is there before the swap, so it's announced once, politely. A refusal has its own alert
# instead. Each says what changed in a few words; the card shows the rest.

ANSWERED = {Status.IN.value: "You're in.", Status.MAYBE.value: "You're a maybe.", Status.OUT.value: "You're out."}
GUEST_ANSWERED = {Status.IN.value: "The guest is in.", Status.OUT.value: "The guest is out."}
WINDOW_CLOSED = {Window.RESPOND.value: "Answers closed.", Window.VOTE.value: "Voting closed."}
WINDOW_CLOSES = {Window.RESPOND.value: "Answers close", Window.VOTE.value: "Voting closes"}
SAVED = "Saved."
GOING_OUT_SAID = {True: "You'd go out.", False: "You'd eat at home."}


def going_out_said(view: event_views.EventView) -> str:
    """What turning **I'll go out** on or off did (#57)."""
    mine = view.mine
    if mine is not None and mine.going_out and mine.status is Status.MAYBE:
        return MAYBE_GO_OUT
    return GOING_OUT_SAID[mine is not None and mine.going_out]


NOMINATED = "Place nominated. You're in, and you'd go out."
CHOSEN_WAYS = {"out": "The household is going out.", "home": "The household is eating at home."}


def _offered(who: str, role: str, on: bool) -> str:
    """A role offer turned on or off: "You can cook." or "You no longer offer to cook.", or the
    same for a guest."""
    chosen = choice(RoleOffer, role)
    if chosen is None:
        return SAVED
    word = OFFER_WORDS[chosen]
    if who == "you":
        return f"You can {word}." if on else f"You no longer offer to {word}."
    return f"The guest can {word}." if on else f"The guest no longer offers to {word}."


def _away_said(back: str) -> str:
    """Away until…: "You're away until Wed, Nov 12.", the day they're back."""
    try:
        return f"You're away until {short_day(date.fromisoformat(back.strip()))}."
    except ValueError:
        return SAVED  # the action refuses it, so this is never heard


def _joined(guests: str) -> str:
    """Joining an offer, or saving its guests: "You're in, with 2 guests." """
    count = guests.strip()
    if not count.isdigit() or int(count) == 0:
        return ANSWERED[Status.IN.value]
    return f"You're in, with {int(count)} guest{'' if int(count) == 1 else 's'}."


Said = str | Callable[[event_views.EventView], str]
"""The words, or how to choose them from the card as the action left it, for words that depend
on what happened, not only on what was asked."""
STILL_OPEN = {
    Window.RESPOND.value: frozenset({EventState.SCHEDULED, EventState.COLLECTING}),
    Window.VOTE.value: frozenset({EventState.SCHEDULED, EventState.COLLECTING, EventState.VOTING}),
}
"""The states in which each window hasn't closed yet."""


def _moved(window: str, shift: str, *, tied: bool = False) -> Callable[[event_views.EventView], str]:
    """A deadline moved: "Voting closes 15 minutes later.", or "Voting closed." once the call is
    past it: an admin's close now, or an earlier time that has already passed, which closes the
    window at once. ``tied`` when it moved while someone chose after a tie on going out (#57), with
    nobody voting: "The decision time is 15 minutes later.", or where the household is eating once
    an earlier time ends the choice."""

    def words(view: event_views.EventView) -> str:
        if window not in STILL_OPEN:
            return SAVED  # the action refuses it, so this is never heard
        if tied and (ended := choosing_ended(view.event)) is not None:
            return ended
        if shift == "close" or view.event.state not in STILL_OPEN[window]:
            return WINDOW_CLOSED[window]
        if shift not in SHIFT_WORDS:
            return SAVED
        return f"{'The decision time is' if tied else WINDOW_CLOSES[window]} {SHIFT_WORDS[shift]}."

    return words


def _late(joining: bool, done: str, words: str) -> Said:
    """``done`` after joining late, such as "You joined late and voted.", only if the viewer is a
    late joiner now; otherwise ``words``."""

    def chosen(view: event_views.EventView) -> str:
        late = joining and view.mine is not None and view.mine.late
        return done if late else words

    return chosen


def _any_time(context: AppContext) -> bool:
    """Whether a called-off call may start again at any time: on a test instance only (#60)."""
    return is_test_instance(context.settings.instance_label)


def _back(event_id: int, came_from: str) -> Response:
    """Where a form posted without HTMX returns: Today or the event page, never anywhere else."""
    return local_redirect("/") if came_from == "today" else local_redirect("/events/{}", event_id)


async def _card(
    request: Request,
    principal: Principal,
    context: AppContext,
    db: Database,
    event_id: int,
    *,
    came_from: str,
    error: str | None = None,
    status_code: int | None = None,
    announce: Said | None = None,
) -> Response:
    """The event's card for HTMX, or the event page with the error for a plain form post.
    An error is a 409 unless ``status_code`` says otherwise. ``announce`` is what a screen reader
    hears once the card is swapped in (#336), only after an action that worked: the words, or how
    to choose them from the card."""
    view = await event_views.event_view(
        db, principal.member, event_id, now=context.clock(), any_time=_any_time(context)
    )
    status = status_code or (409 if error else 200)
    page = {"v": view, "from_page": came_from, "error": error}
    if is_htmx(request):
        words = announce(view) if callable(announce) else announce
        page |= {"announce": words} | await _den_update(request, principal, context, db, came_from, event_id)
        if came_from == "today":
            page |= await today_feedback(db, principal, [view], context.clock())
        return await render(request, "_event.html", page, status_code=status)
    page |= {"from_page": "event"} | await _event_den(principal, context, db, event_id)
    return await render(request, "event.html", page, status_code=status)


async def _event_den(principal: Principal, context: AppContext, db: Database, event_id: int) -> dict[str, object]:
    """The den on a call's own page (#241), following that call: ``den`` for ``event.html``, or
    nothing with fun mode off. Badges flip on Today only."""
    if not principal.member.fun_mode:
        return {}
    return {"den": await fun.den(db, principal.member, principal.household, now=context.clock(), event_id=event_id)}


async def _den_update(
    request: Request, principal: Principal, context: AppContext, db: Database, came_from: str, event_id: int
) -> dict[str, object]:
    """A card swapped in brings the den's state along (#153), out of band, so the den follows
    the call as cards change: ``den_oob`` for ``_event.html``. On Today, he follows the next
    open call; on the call's own page, that call (#241). Nothing with fun mode off."""
    if not principal.member.fun_mode or not is_htmx(request):
        return {}
    follow = None if came_from == "today" else event_id
    return {"den_oob": await fun.den(db, principal.member, principal.household, now=context.clock(), event_id=follow)}


async def _celebrating(
    request: Request,
    principal: Principal,
    db: Database,
    event_id: int,
    kind: fun.Celebrate,
    response: Response,
) -> Response:
    """Celebrate for the member who just decided or finished the call (#153), on Today or the
    call's own page, wherever the den is (#241): an ``HX-Trigger`` that ``fun.js`` plays. Only on
    a card swapped in after success (never a 409, a stale run, or a redirect), and only with
    their fun mode on. Everyone else sees the quiet caption the den's state carries."""
    if response.status_code != 200 or not is_htmx(request):
        return response
    payload = await fun.celebration(db, principal.member, event_id, kind)
    if payload is not None:
        response.headers["HX-Trigger"] = json.dumps({"dinnerbell:celebrate": payload}, ensure_ascii=True)
    return response


Action = Callable[[], Awaitable[object]]


async def _run(
    request: Request,
    principal: Principal,
    context: AppContext,
    db: Database,
    event_id: int,
    came_from: str,
    action: Action,
    *,
    said: Said,
) -> Response:
    """Run a card's action, and swap in the card: with ``said`` for a screen reader when it works
    (#336), or with the reason it refused."""
    try:
        await action()
    except (StaleRun, WindowMoved) as exc:
        _refused(request, principal, exc, STALE, event_id=event_id)
        return await _card(request, principal, context, db, event_id, came_from=came_from, error=STALE)
    except RULE_ERRORS as exc:
        _refused(request, principal, exc, str(exc), event_id=event_id)
        return await _card(request, principal, context, db, event_id, came_from=came_from, error=str(exc))
    except IllegalTransition as exc:
        error = STALE if exc.current.is_open else CALL_FINISHED
        _refused(request, principal, friendly(exc), error, event_id=event_id)
        return await _card(request, principal, context, db, event_id, came_from=came_from, error=error)
    if is_htmx(request):
        return await _card(request, principal, context, db, event_id, came_from=came_from, announce=said)
    return _back(event_id, came_from)


def _refused(request: Request, principal: Principal, exc: Exception, shown: str, **extra: object) -> None:
    """Log a refusal once, with what the member saw (#75)."""
    activity.refused(exc, shown, principal.member, path=request.url.path, **extra)


# Pages ------------------------------------------------------------------------------------------


@router.get("/events/{event_id}")
async def event_page(
    request: Request, principal: GuestOrMember, context: Context, db: Database, event_id: RowId, notice: str = ""
) -> Response:
    """A call's page. ``notice`` is what saving **How was it?** says in its section (#489)."""
    view = await event_views.event_view(
        db, principal.member, event_id, now=context.clock(), any_time=_any_time(context)
    )
    meal = await feedback.event_meal(db, principal.member, event_id, now=context.clock())
    said = FEEDBACK_NOTICES.get(notice)
    page = {"v": view, "from_page": "event", "meal_feedback": meal, "feedback_notice": said}
    return await render(request, "event.html", page | await _event_den(principal, context, db, event_id))


@router.get("/events/{event_id}/card")
async def event_card(
    request: Request,
    principal: GuestOrMember,
    context: Context,
    db: Database,
    event_id: RowId,
    came_from: Annotated[str, Query(alias="from", max_length=10)] = "",
) -> Response:
    """The event's card alone, for pages that refresh open calls in place (see app.js)."""
    view = await event_views.event_view(
        db, principal.member, event_id, now=context.clock(), any_time=_any_time(context)
    )
    page: dict[str, object] = {"v": view, "from_page": "today" if came_from == "today" else "event"}
    page |= await _den_update(request, principal, context, db, came_from, event_id)
    if came_from == "today":
        page |= await today_feedback(db, principal, [view], context.clock())
    return await render(request, "_event.html", page)


@router.post("/events")
async def start_call(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    slot: Field = Slot.DINNER.value,
    day: Field = "",
    post_now: Field = "",
) -> Response:
    """FR-3: an ad-hoc call for a slot and date. A later day's call posts at that day's usual
    time, or now with ``post_now`` (issue #59)."""
    try:
        chosen = choice(Slot, slot)
        if chosen is None:
            raise BadFormValue(PICK_SLOT)
        when = iso_date(day, "Enter the date as YYYY-MM-DD.")
        try:
            event = await calls.start_call(
                db, principal.member, chosen, when, now=context.clock(), instance_label=context.settings.instance_label
            )
        except CallExists:
            scheduled = await event_views.scheduled_call(db, principal.member, chosen, when) if post_now else None
            if scheduled is None:
                raise
            event = scheduled  # posting a call that's scheduled already, as /dinnerbell call ... now does
    except RULE_ERRORS as exc:
        _refused(request, principal, exc, str(exc))
        return await _today_error(request, principal, context, db, start_error=str(exc))
    if post_now:
        # The call exists now, so a refusal shows on its card rather than as a failed start.
        member = principal.member
        try:
            await calls.post_now(db, member, event.id, run=event.run, now=context.clock())
        except RULE_ERRORS as exc:
            _refused(request, principal, exc, str(exc), event_id=event.id)
            return await _card(request, principal, context, db, event.id, came_from="event", error=str(exc))
    return local_redirect("/events/{}", event.id)


async def _today_error(
    request: Request, principal: Principal, context: AppContext, db: Database, **errors: str
) -> Response:
    """Today again, with a form's error (``start_error`` or ``offer_error``), as a 409."""
    now = context.clock()
    view = await event_views.today_view(db, principal.member, now=now, any_time=_any_time(context))
    form = await offers.offer_form(db, principal.member, now=now)
    page = await today_page(db, principal, view, now) | {"offer_form": form} | errors
    return await render(request, "today.html", page, status_code=409)


# Responding -------------------------------------------------------------------------------------


@router.post("/events/{event_id}/respond")
async def respond(
    request: Request,
    principal: GuestCSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    status: Field = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """In, Maybe, or Out."""

    async def action() -> None:
        chosen = choice(Status, status)
        if chosen is None:
            raise BadFormValue("Pick in, out, or maybe.")
        await calls.respond(db, principal.member, event_id, chosen, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said=ANSWERED.get(status, SAVED))


# Going out (#57) --------------------------------------------------------------------------------


@router.post("/events/{event_id}/go-out")
async def offer_going_out(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    offered: Field = "1",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """Turn **I'll go out** on (``offered`` "1") or off, beside the role offers."""
    on = offered == "1"

    async def action() -> None:
        await calls.offer_going_out(db, principal.member, event_id, on, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said=going_out_said)


@router.post("/events/{event_id}/nominate")
async def nominate(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    item_id: Field = "",
    free_text: Field = "",
    cuisine_id: Field = "",
    dinnerbell_picks: Field = "",
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """Nominate a place to go out to: a restaurant from the catalog, a place by name, or **Let
    Dinnerbell pick**. It turns on your **I'll go out**."""
    seen = parse_id(run)
    if seen is None:
        return await _malformed(request, principal, context, db, event_id, came_from)
    picks = dinnerbell_picks == "1"

    async def action() -> None:
        item = parse_id(item_id)
        if not picks and item is None and not free_text.strip():
            raise BadFormValue("Pick a place from the catalog, type a name, or let Dinnerbell pick.")
        await going_out.nominate(
            db,
            principal.member,
            event_id,
            item_id=None if picks else item,
            free_text=None if picks or item is not None else free_text,
            cuisine_id=parse_id(cuisine_id),
            dinnerbell_picks=picks,
            run=seen,
            now=context.clock(),
        )

    return await _run(request, principal, context, db, event_id, came_from, action, said=NOMINATED)


@router.post("/events/{event_id}/nominations/{nomination_id}/withdraw")
async def withdraw_nomination(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    nomination_id: RowId,
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """Take back your own nomination while answers are open. Your answer stays."""
    seen = parse_id(run)
    if seen is None:
        return await _malformed(request, principal, context, db, event_id, came_from)

    async def action() -> None:
        await going_out.withdraw(db, principal.member, event_id, nomination_id, run=seen, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said="Nomination taken back.")


@router.post("/events/{event_id}/going-out")
async def choose_going_out(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    way: Field = "",
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """After a tie, the coordinator or an admin chooses: ``way`` is "out" or "home"."""
    seen = parse_id(run)
    if seen is None or way not in CHOSEN_WAYS:
        return await _malformed(request, principal, context, db, event_id, came_from)
    out = way == "out"

    async def action() -> None:
        await going_out.choose(db, principal.member, event_id, out=out, run=seen, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said=CHOSEN_WAYS[way])


@router.post("/events/{event_id}/offer")
async def offer(
    request: Request,
    principal: GuestCSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    role: Field = "",
    offered: Field = "1",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    async def action() -> None:
        chosen = choice(RoleOffer, role)
        if chosen is None:
            raise BadFormValue("Pick cooking, picking up, or ordering.")
        await calls.offer_role(db, principal.member, event_id, chosen, offered == "1", now=context.clock())

    said = _offered("you", role, offered == "1")
    return await _run(request, principal, context, db, event_id, came_from, action, said=said)


def _wall_time(value: str, message: str) -> time | None:
    text = value.strip()
    if not text:
        return None
    try:
        return time.fromisoformat(text)
    except ValueError:
        raise BadFormValue(message) from None


@router.post("/events/{event_id}/details")
async def details(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    eat_from: Field = "",
    eat_until: Field = "",
    suggestion_item: Field = "",
    suggestion_text: Field = "",
    note: Annotated[str, Form(max_length=400)] = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """FR-8: an eat window, a suggestion, and a note. A page from before #240 also posts a guest
    count and guests' needs, which go unread: guests come by invitation."""

    async def action() -> None:
        item = parse_id(suggestion_item)
        parsed = Details(
            eat_from=_wall_time(eat_from, "Enter the earliest time as HH:MM."),
            eat_until=_wall_time(eat_until, "Enter the latest time as HH:MM."),
            suggestion_item_ids=(item,) if item is not None else (),
            suggestion_texts=(suggestion_text,) if suggestion_text.strip() else (),
            note=note,
        )
        await calls.save_details(db, principal.member, event_id, parsed, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said="Details saved.")


# Away until… (FR-63) ----------------------------------------------------------------------------


@router.post("/events/{event_id}/away")
async def away_until(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    back: Field = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """**Away until…**: away from the call's day through the day before ``back``."""

    async def action() -> None:
        day = iso_date(back, "Pick the day you're back.")
        await away.away_until(db, principal.member, event_id, day, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said=_away_said(back))


@router.post("/events/{event_id}/back")
async def im_back(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """**I'm back**, or **Clear**, on a call's card: the member's window ends now."""

    async def action() -> None:
        await away.back_on_call(db, principal.member, event_id, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said=AWAY_CLEARED)


# Coordinating -----------------------------------------------------------------------------------


@router.post("/events/{event_id}/coordinate")
async def coordinate(
    request: Request,
    principal: GuestCSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """**I'll coordinate**. Open to a guest only so that a page left open hears why not (#227)."""

    async def action() -> None:
        await calls.claim_coordinator(db, principal.member, event_id, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said="You're coordinating.")


def _member_id(value: str) -> int:
    member_id = parse_id(value)
    if member_id is None:
        raise BadFormValue("Choose someone.")
    return member_id


@router.post("/events/{event_id}/hand-off")
async def hand_off(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    member_id: Field = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    async def action() -> None:
        await calls.hand_off(db, principal.member, event_id, _member_id(member_id), now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said="Coordinating handed off.")


# Proposals and votes ----------------------------------------------------------------------------


@router.post("/events/{event_id}/proposals")
async def add_proposal(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    mode: Field = "",
    item_id: Field = "",
    free_text: Field = "",
    cuisine_id: Field = "",
    join_late: Field = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """FR-13: a catalog item, or a new place or dish by name with its cuisine. ``join_late`` is
    "1" from a form that asked someone who isn't in to join late first (#76)."""

    async def action() -> None:
        chosen = choice(Mode, mode)
        if chosen is None:
            raise BadFormValue("Pick cook, pickup, or delivery.")
        item = parse_id(item_id)
        if item is None and not free_text.strip():
            raise BadFormValue("Pick something from the catalog or type a name.")
        await calls.add_proposal(
            db,
            principal.member,
            event_id,
            chosen,
            item_id=item,
            free_text=None if item is not None else free_text,
            cuisine_id=parse_id(cuisine_id),
            join_late=join_late == "1",
            now=context.clock(),
        )

    said = _late(join_late == "1", "You joined late and added a proposal.", "Proposal added.")
    return await _run(request, principal, context, db, event_id, came_from, action, said=said)


ProposalUseCase = Callable[..., Awaitable[None]]


async def _on_proposal(
    request: Request,
    principal: Principal,
    context: AppContext,
    db: Database,
    event_id: int,
    proposal_id: int,
    came_from: str,
    use_case: ProposalUseCase,
    *,
    said: Said,
) -> Response:
    async def action() -> None:
        await use_case(db, principal.member, event_id, proposal_id, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said=said)


@router.post("/events/{event_id}/proposals/{proposal_id}/vote")
async def vote(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    proposal_id: RowId,
    join_late: Field = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """FR-14. ``join_late`` is "1" from the button that asked someone who isn't in to join late
    and vote (#76)."""

    async def action() -> None:
        late = join_late == "1"
        await calls.vote(db, principal.member, event_id, proposal_id, join_late=late, now=context.clock())

    said = _late(join_late == "1", "You joined late and voted.", "Voted.")
    return await _run(request, principal, context, db, event_id, came_from, action, said=said)


@router.post("/events/{event_id}/proposals/{proposal_id}/unvote")
async def unvote(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    proposal_id: RowId,
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    return await _on_proposal(
        request, principal, context, db, event_id, proposal_id, came_from, calls.unvote, said="Vote removed."
    )


@router.post("/events/{event_id}/proposals/{proposal_id}/lock")
async def lock(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    proposal_id: RowId,
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """FR-15: the coordinator or an admin; the service checks which."""
    response = await _on_proposal(
        request, principal, context, db, event_id, proposal_id, came_from, calls.lock, said="Locked in."
    )
    return await _celebrating(request, principal, db, event_id, "decided", response)


# The coordinator's powers (FR-16, FR-61) -------------------------------------------------------


@router.post("/events/{event_id}/shuffle")
async def shuffle_picks(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    run: Run = "",
    shuffles: Annotated[str, Form(max_length=4)] = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """**Shuffle picks**: the coordinator or an admin, on the run the page showed, at the shuffle
    count it showed (``shuffles``, #330), so a second tap, or a page left open across someone
    else's shuffle, shuffles nothing. A form without the count, from a page loaded before it was
    in the form, isn't checked."""
    seen = parse_id(run)
    count = int(shuffles) if shuffles.isascii() and shuffles.isdigit() else None
    if seen is None or (shuffles and count is None):
        return await _malformed(request, principal, context, db, event_id, came_from)

    async def action() -> None:
        await coordinator.shuffle(db, principal.member, event_id, run=seen, shuffles=count, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said="Proposals shuffled.")


@router.post("/events/{event_id}/proposals/{proposal_id}/break-tie")
async def break_tie(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    proposal_id: RowId,
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """**Break the tie**: choose this pick among those tied for the most votes."""
    seen = parse_id(run)
    if seen is None:
        return await _malformed(request, principal, context, db, event_id, came_from)

    async def action() -> None:
        await coordinator.break_tie(db, principal.member, event_id, proposal_id, run=seen, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said="Tie broken.")


@router.post("/events/{event_id}/proposals/{proposal_id}/way")
async def set_way(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    proposal_id: RowId,
    mode: Field = "",
    clears: Field = "",
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """Set a takeout pick to pickup or delivery while voting (#178), or, with ``mode=either``,
    clear it back to not chosen (#212). A clear names the way it clears (``clears``), so a tap on
    a page that shows a way someone has changed since is refused, not applied."""
    seen = parse_id(run)
    if seen is None:
        return await _malformed(request, principal, context, db, event_id, came_from)

    async def action() -> None:
        if mode == EITHER_WAY_VALUE:
            chosen, cleared = None, choice(Mode, clears)
            if cleared is None:
                raise BadFormValue("Pick pickup or delivery.")
        else:
            chosen, cleared = choice(Mode, mode), None
            if chosen is None or clears:
                raise BadFormValue("Pick pickup or delivery.")
        await coordinator.set_way(
            db, principal.member, event_id, proposal_id, chosen, clears=cleared, run=seen, now=context.clock()
        )

    said = "Way cleared." if mode == EITHER_WAY_VALUE else f"{mode.capitalize()} chosen."
    return await _run(request, principal, context, db, event_id, came_from, action, said=said)


@router.post("/events/{event_id}/decision-time")
async def move_decision_time(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    shift: Field = "",
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """Move the decision time while voting (#198): the coordinator or an admin. An admin's
    own controls are under **Admin** (``move_deadline``)."""
    seen = parse_id(run)
    if seen is None:
        return await _malformed(request, principal, context, db, event_id, came_from)

    tied = False

    async def action() -> None:
        nonlocal tied
        minutes = DECISION_TIME_SHIFTS.get(shift)
        if minutes is None:
            raise BadFormValue("Pick how to move the decision time.")
        moved = await coordinator.move_decision_time(
            db, principal.member, event_id, minutes, run=seen, now=context.clock()
        )
        tied = moved.during_tie

    def said(view: event_views.EventView) -> str:
        return _moved(Window.VOTE.value, shift, tied=tied)(view)

    return await _run(request, principal, context, db, event_id, came_from, action, said=said)


@router.post("/events/{event_id}/roles")
async def choose_roles(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    mode: Field = "",
    member_id: Field = "",
    pickup_id: Field = "",
    shown_item: Field = "",
    shown_way: Field = "",
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """**Assign roles**: the decided pick's mode, who cooks or orders it, and who picks it up
    (#178). ``shown_item`` and ``shown_way`` are the place and way the
    page showed (#219), so a page left open can't put roles on a place changed since; a page
    drawn before it sent them isn't held to them."""
    seen = parse_id(run)
    if seen is None or (shown_item and parse_id(shown_item) is None):
        return await _malformed(request, principal, context, db, event_id, came_from)

    async def action() -> None:
        chosen = choice(Mode, mode)
        if chosen is None:
            raise BadFormValue("Choose how to get it.")
        await coordinator.choose_roles(
            db,
            principal.member,
            event_id,
            mode=chosen,
            member_id=_member_id(member_id) if member_id else None,
            pickup_id=_member_id(pickup_id) if pickup_id else None,
            run=seen,
            expect=coordinator.still_showing(parse_id(shown_item), choice(Mode, shown_way)),
            now=context.clock(),
        )

    return await _run(request, principal, context, db, event_id, came_from, action, said="Roles assigned.")


# Joining late (#76) -----------------------------------------------------------------------------


@router.post("/events/{event_id}/join-late")
async def join_late(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """**I'm in (late)**: join while voting, after missing the answers, on the run the page showed."""
    seen = parse_id(run)
    if seen is None:
        return await _malformed(request, principal, context, db, event_id, came_from)

    async def action() -> None:
        await calls.join_late(db, principal.member, event_id, run=seen, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said="You joined late.")


@router.post("/events/{event_id}/late/{member_id}")
async def switch_late_joiner(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    member_id: RowId,
    switch: Field = "",
    on: Field = "",
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """The coordinator's switches for a late joiner: ``switch`` is ``part`` (taking part) or
    ``vote`` (vote counts), and ``on`` is "1" or "0", on the run the page showed. The service
    checks who may."""
    seen = parse_id(run)
    if seen is None:
        return await _malformed(request, principal, context, db, event_id, came_from)

    async def action() -> None:
        if switch not in {"part", "vote"} or on not in {"0", "1"}:
            raise BadFormValue("Pick taking part or vote counts, on or off.")
        value = on == "1"
        await calls.switch_late_joiner(
            db,
            principal.member,
            event_id,
            member_id,
            taking_part=value if switch == "part" else None,
            vote_counts=value if switch == "vote" else None,
            run=seen,
            now=context.clock(),
        )

    said = ("Taking part" if switch == "part" else "Vote counts") + (" on." if on == "1" else " off.")
    return await _run(request, principal, context, db, event_id, came_from, action, said=said)


# After the decision -----------------------------------------------------------------------------


@router.post("/events/{event_id}/meal-time")
async def meal_time(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    at: Field = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    async def action() -> None:
        wall = _wall_time(at, "Enter the meal time as HH:MM.")
        if wall is None:
            raise BadFormValue("Enter the meal time as HH:MM.")
        await calls.set_meal_time(db, principal.member, event_id, wall, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said="Meal time saved.")


@router.post("/events/{event_id}/place")
async def change_place(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    item_id: Field = "",
    new_place: Field = "",
    mode: Field = "",
    cuisine_id: Field = "",
    opened_item: Field = "",
    opened_way: Field = "",
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """**Change the plan**: the place, the way to get it, or both, once a call is decided (#219).
    ``opened_item`` and ``opened_way`` are the place and way the page showed, and ``run`` its run,
    so a page left open can't write over a newer change. A page drawn before it sent the way isn't
    held to it."""
    seen, shown = parse_id(run), parse_id(opened_item)
    if seen is None or shown is None or any(value and parse_id(value) is None for value in (item_id, cuisine_id)):
        return await _malformed(request, principal, context, db, event_id, came_from)

    async def action() -> None:
        await coordinator.change_place(
            db,
            principal.member,
            event_id,
            item_id=parse_id(item_id),
            name=new_place.strip() or None,
            cuisine_id=parse_id(cuisine_id),
            mode=choice(Mode, mode),
            opened_item_id=shown,
            opened_mode=choice(Mode, opened_way),
            run=seen,
            now=context.clock(),
        )

    return await _run(request, principal, context, db, event_id, came_from, action, said="Plan changed.")


@router.post("/events/{event_id}/assignments")
async def assignment(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    role: Field = "",
    member_id: Field = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """The coordinator picks who does a role; the admin can also correct it after the meal."""

    async def action() -> None:
        chosen = choice(AssignmentRole, role)
        if chosen is None:
            raise BadFormValue("Pick a role.")
        who = _member_id(member_id) if member_id else None
        await calls.change_assignment(db, principal.member, event_id, chosen, who, now=context.clock())

    said = "Role assigned." if member_id else "Role cleared."
    return await _run(request, principal, context, db, event_id, came_from, action, said=said)


@router.post("/events/{event_id}/done")
async def done(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    async def action() -> None:
        await calls.mark_done(db, principal.member, event_id, now=context.clock())

    response = await _run(request, principal, context, db, event_id, came_from, action, said="Marked done.")
    return await _celebrating(request, principal, db, event_id, "done", response)


# Calling it off and closing early (FR-56) -------------------------------------------------------

Reason = Annotated[str, Form(max_length=400)]
"""A call-off reason. The service cuts it to 140 characters rather than refusing a longer one."""
WindowField = Annotated[str, Form(max_length=10)]
"""The window Close now's button closes (``respond`` or ``vote``), so a confirmation that arrives
after the call moved on, or races another, closes nothing. Required, like ``run``."""


async def _malformed(
    request: Request, principal: Principal, context: AppContext, db: Database, event_id: int, came_from: str
) -> Response:
    """A post missing a field the card always writes, or with one it never writes: a 400 with
    the fresh card and the reload message. Only a plain (no-JavaScript) post shows that body:
    HTMX drops 4xx responses other than 409 (``responseHandling`` in ``base.html``), so the page
    shows its "Not saved. Reload the page." banner instead."""
    return await _card(request, principal, context, db, event_id, came_from=came_from, error=STALE, status_code=400)


@router.post("/events/{event_id}/cancel")
async def cancel(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    reason: Reason = "",
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """Call it off: the coordinator, the starter until it's decided, or an admin; the service checks which."""
    seen = parse_id(run)
    if seen is None:
        return await _malformed(request, principal, context, db, event_id, came_from)

    async def action() -> None:
        await calls.cancel_call(db, principal.member, event_id, note=reason or None, run=seen, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said="Called off.")


@router.post("/events/{event_id}/close")
async def close(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    run: Run = "",
    window: WindowField = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """Close now ("Start the vote now" or "Decide now"): the coordinator or an admin. ``window``
    is the one the card offered to close; the service refuses if another is open by now."""
    seen, expected = parse_id(run), choice(Window, window)
    if seen is None or expected is None:
        return await _malformed(request, principal, context, db, event_id, came_from)

    async def action() -> None:
        member = principal.member
        await calls.close_window(db, member, event_id, run=seen, expected_window=expected, now=context.clock())

    said = WINDOW_CLOSED.get(window, SAVED)
    return await _run(request, principal, context, db, event_id, came_from, action, said=said)


@router.post("/events/{event_id}/post-now")
async def post_now(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """Post a scheduled call now instead of at its usual time (issue #59): any member."""
    seen = parse_id(run)
    if seen is None:
        return await _malformed(request, principal, context, db, event_id, came_from)

    async def action() -> None:
        await calls.post_now(db, principal.member, event_id, run=seen, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said="Call posted.")


@router.post("/events/{event_id}/restart")
async def restart(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """Start a called-off call again: any member, until the usual meal time plus two hours, or at
    any time on a test instance."""
    seen = parse_id(run)
    if seen is None:
        return await _malformed(request, principal, context, db, event_id, came_from)

    async def action() -> None:
        label = context.settings.instance_label
        await calls.restart_call(db, principal.member, event_id, run=seen, now=context.clock(), instance_label=label)

    return await _run(request, principal, context, db, event_id, came_from, action, said="Call started again.")


# Offers (FR-4, FR-5) ----------------------------------------------------------------------------


@router.post("/offers")
async def make_offer(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    slot: Field = "",
    day: Field = "",
    mode: Field = "",
    at: Field = "",
    capacity: Field = "",
    item_id: Field = "",
    free_text: Field = "",
    cuisine_id: Field = "",
) -> Response:
    """Post an offer. One for a slot whose call is open joins that call as a pick, or, to go out,
    as a nomination (FR-5), so the page that follows is the call's."""
    try:
        chosen_slot, chosen_mode = choice(Slot, slot), choice(Mode, mode)
        if chosen_slot is None or chosen_mode is None:
            raise BadFormValue("Pick the meal and how it arrives.")
        when = _wall_time(at, "Enter the time as HH:MM.")
        if when is None:
            raise BadFormValue("Enter the time as HH:MM.")
        seats = optional_int(capacity, f"Enter a whole number from 1 to {MAX_CAPACITY} for what you can spare.")
        item = parse_id(item_id)
        data = offers.OfferInput(
            slot=chosen_slot,
            day=iso_date(day, "Enter the date as YYYY-MM-DD."),
            mode=chosen_mode,
            at=when,
            capacity=seats if seats is not None else 0,
            item_id=item,
            free_text=free_text or None,  # with an item too, the service refuses, as Slack's form does
            cuisine_id=parse_id(cuisine_id),
        )
        posted = await offers.post_offer(db, principal.member, data, now=context.clock())
    except RULE_ERRORS as exc:
        _refused(request, principal, exc, str(exc))
        return await _today_error(request, principal, context, db, offer_error=str(exc))
    return local_redirect("/events/{}", posted.event_id)


@router.post("/events/{event_id}/join")
async def join_offer(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    guests: Field = "0",
    guest_needs: Many = None,
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """Join an offer, or change how many guests you bring and what they need (FR-4, FR-8)."""
    seen = parse_id(run)
    if seen is None:
        return await _malformed(request, principal, context, db, event_id, came_from)

    async def action() -> None:
        count = optional_int(guests, f"Guests is a whole number from 0 to {MAX_GUESTS}.") or 0
        needs = frozenset(i for v in guest_needs or [] if (i := parse_id(v)) is not None)
        member = principal.member
        await offers.join(db, member, event_id, guests=count, guest_needs=needs, run=seen, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said=_joined(guests))


@router.post("/events/{event_id}/leave")
async def leave_offer(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """Drop out of an offer, with any guests."""
    seen = parse_id(run)
    if seen is None:
        return await _malformed(request, principal, context, db, event_id, came_from)

    async def action() -> None:
        await offers.leave(db, principal.member, event_id, run=seen, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said="You're out.")


# Guests (#38) -----------------------------------------------------------------------------------

GuestNeeds = Annotated[list[str] | None, Form()]


@router.post("/events/{event_id}/guests")
async def invite_guest(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    guest_id: Field = "",
    name: Field = "",
    needs: GuestNeeds = None,
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """Invite a saved guest, or a new one by name with their dietary needs: any member, while
    answers are open. Guests can't reach this route."""
    seen = parse_id(run)
    if seen is None:
        return await _malformed(request, principal, context, db, event_id, came_from)

    async def action() -> None:
        saved = parse_id(guest_id)
        new = None if saved is not None else GuestInput(name, _ids(needs))
        await guests.invite(
            db, principal.member, event_id, guest_id=saved, new_guest=new, run=seen, now=context.clock()
        )

    return await _run(request, principal, context, db, event_id, came_from, action, said="Guest invited.")


@router.post("/events/{event_id}/guests/{guest_id}/answer")
async def answer_for_guest(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    guest_id: RowId,
    status: Field = "",
    role: Field = "",
    offered: Field = "1",
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """In, Out, or a role for a guest without Slack: whoever invited them, or an admin."""
    seen = parse_id(run)
    if seen is None:
        return await _malformed(request, principal, context, db, event_id, came_from)

    async def action() -> None:
        answer, chosen = choice(Status, status), choice(RoleOffer, role)
        if (answer is None) == (chosen is None):
            raise BadFormValue("Pick in or out, or a role.")
        await guests.answer_for(
            db,
            principal.member,
            event_id,
            guest_id,
            status=answer,
            role=chosen,
            offered=offered == "1",
            run=seen,
            now=context.clock(),
        )

    said = GUEST_ANSWERED.get(status, SAVED) if status else _offered("guest", role, offered == "1")
    return await _run(request, principal, context, db, event_id, came_from, action, said=said)


@router.post("/events/{event_id}/guests/{guest_id}/needs")
async def guest_needs(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    guest_id: RowId,
    needs: GuestNeeds = None,
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """A guest's dietary needs, changed by whoever invited them while answers are open (FR-57,
    #400). An admin changes any guest's on Admin > Members."""
    seen = parse_id(run)
    if seen is None:
        return await _malformed(request, principal, context, db, event_id, came_from)

    async def action() -> None:
        member = principal.member
        await guests.set_invited_guest_needs(db, member, event_id, guest_id, _ids(needs), run=seen, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said="Dietary needs saved.")


@router.post("/events/{event_id}/guests/{guest_id}/remove")
async def uninvite_guest(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    guest_id: RowId,
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    async def action() -> None:
        await guests.uninvite(db, principal.member, event_id, guest_id, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said="Guest taken off the call.")


def _ids(values: list[str] | None) -> frozenset[int]:
    return frozenset(i for v in values or [] if (i := parse_id(v)) is not None)


# Admin overrides (FR-6, spec 5.7) ---------------------------------------------------------------

DEADLINE_SHIFTS: dict[str, int | None] = {**DECISION_TIME_SHIFTS, "close": None}


@router.post("/events/{event_id}/admin/deadline")
async def move_deadline(
    request: Request,
    principal: AdminCSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    window: Field = "",
    shift: Field = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    tied = False

    async def action() -> None:
        nonlocal tied
        chosen = choice(Window, window)
        if chosen is None or shift not in DEADLINE_SHIFTS:
            raise BadFormValue("Pick a window and how to move it.")
        moved = await call_admin.move_deadline(
            db, principal.member, event_id, chosen, DEADLINE_SHIFTS[shift], now=context.clock()
        )
        tied = moved.during_tie

    def said(view: event_views.EventView) -> str:
        return _moved(window, shift, tied=tied)(view)

    return await _run(request, principal, context, db, event_id, came_from, action, said=said)


@router.post("/events/{event_id}/admin/rerun")
async def rerun(
    request: Request,
    principal: AdminCSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    async def action() -> None:
        await call_admin.rerun(db, principal.member, event_id, now=context.clock())

    return await _run(request, principal, context, db, event_id, came_from, action, said="Call started over.")


@router.post("/events/{event_id}/admin/place")
async def correct_place(
    request: Request,
    principal: AdminCSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    item_id: Field = "",
    new_place: Field = "",
    mode: Field = "",
    cuisine_id: Field = "",
    opened_item: Field = "",
    opened_way: Field = "",
    run: Run = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    """**Change the plan** on a done call: an admin corrects where it ate, or how they got it
    (#220). ``opened_item``, ``opened_way``, and ``run`` are what the page showed, as when changing
    the place before done."""
    seen, shown = parse_id(run), parse_id(opened_item)
    if seen is None or shown is None or any(value and parse_id(value) is None for value in (item_id, cuisine_id)):
        return await _malformed(request, principal, context, db, event_id, came_from)

    async def action() -> None:
        await coordinator.correct_place(
            db,
            principal.member,
            event_id,
            item_id=parse_id(item_id),
            name=new_place.strip() or None,
            cuisine_id=parse_id(cuisine_id),
            mode=choice(Mode, mode),
            opened_item_id=shown,
            opened_mode=choice(Mode, opened_way),
            run=seen,
            now=context.clock(),
        )

    return await _run(request, principal, context, db, event_id, came_from, action, said="Plan corrected.")


@router.post("/events/{event_id}/admin/coordinator")
async def assign_coordinator(
    request: Request,
    principal: AdminCSRFChecked,
    context: Context,
    db: Database,
    event_id: RowId,
    member_id: Field = "",
    came_from: Annotated[str, Form(alias="from", max_length=10)] = "",
) -> Response:
    async def action() -> None:
        who = _member_id(member_id) if member_id else None
        await call_admin.assign_coordinator(db, principal.member, event_id, who, now=context.clock())

    said = "Coordinator assigned." if member_id else "Coordinator cleared."
    return await _run(request, principal, context, db, event_id, came_from, action, said=said)


# Discarding a call, on a test instance only (#60) ------------------------------------------------


async def labeled_instance_only(context: Context) -> None:
    """On an unlabeled instance these routes don't exist: 404, before the admin check."""
    if not is_test_instance(context.settings.instance_label):
        raise NotFound("That page doesn't exist.")


TEST_ONLY = [Depends(labeled_instance_only)]
ROW_LABELS = {
    "vote": "Votes",
    "proposal": "Proposals",
    "suggestion": "Suggestions",
    "response": "Answers",
    "assignment": "Assignments",
    "invitation": "Guest invitations",
    "meal_log": "Meal log entries",
    "feedback": "Feedback on the meal",
}


@router.get("/events/{event_id}/admin/discard", dependencies=TEST_ONLY)
async def discard_page(
    request: Request, principal: AdminPrincipal, context: Context, db: Database, event_id: RowId
) -> Response:
    """Confirm discarding a call, with what it would delete."""
    found = await discard.preview(db, principal.member.household_id, event_id)
    rows = [(ROW_LABELS.get(table, table), count) for table, count in found.rows.items()]
    return await render(request, "event_discard.html", {"p": found, "rows": rows})


@router.post("/events/{event_id}/admin/discard", dependencies=TEST_ONLY)
async def discard_call(principal: AdminCSRFChecked, context: Context, db: Database, event_id: RowId) -> Response:
    await discard.discard_call(
        db,
        principal.member.household_id,
        event_id,
        actor=principal.member,
        instance_label=context.settings.instance_label,
        now=context.clock(),
    )
    return RedirectResponse("/", status_code=303)
