# SPDX-License-Identifier: AGPL-3.0-or-later
"""The **Assistant** page (ADR 0009, spec 6.14): one private conversation per member, its draft
cards with **Confirm** and **Cancel**, **Clear**, and the member's **Notes** (#446).

Every route here is a 404 unless the assistant answers this member: the operator's key, Admin's
switch, and an active member or admin (``runtime.available``). A guest is refused before that,
as on every member page.

Each form works without JavaScript. **Clear** asks first: with HTMX, in the browser's own
confirmation, and without it, on a page of its own (``/assistant/clear``). **Notes** opens the
member's notes as a sheet over the conversation where ``app.js`` runs, and is a link to the notes
page (``/assistant/notes``) where it doesn't. With HTMX, sending a message appends the exchange to the
conversation (or replaces it, at Conversation hours 0, when nothing is kept), and Confirm or
Cancel swaps the draft's card for its result, as **Undo** does a direct action's record (#374).
Where the browser can read a response as it
arrives, ``app.js`` asks for the reply as it's written instead (``web.assistant_stream``, #370).
A catalog draft's Confirm always loads the add-only import preview as a whole page. A reply shows
a small, safe subset of Markdown (``web.reply_markdown``, #284): escaped first, never linked,
never HTML. The member's own messages stay plain text.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Form, Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response, StreamingResponse

from dinnerbell.domain.assistant import web_key
from dinnerbell.domain.assistant_drafts import PROPOSAL_CONFIRMED, day_words, offer_confirmed_text
from dinnerbell.domain.assistant_memory import EXPERIENCE_DAYS, KEEP_FOR_DAYS, KIND_LABELS, MAX_FACT_CHARS, Fact
from dinnerbell.domain.events import EventRuleViolation, IllegalTransition, InvalidResponse, friendly
from dinnerbell.domain.labels import web_confirm
from dinnerbell.domain.members import Member
from dinnerbell.domain.offers import OfferPath
from dinnerbell.services import activity
from dinnerbell.services.assistant import direct, drafts, memory
from dinnerbell.services.assistant import history as web_history
from dinnerbell.services.assistant.call_drafts import ActionConfirmed
from dinnerbell.services.assistant.conversation import MAX_MESSAGE_CHARS, Assistant, Reply, at_cap_notice, converse
from dinnerbell.services.assistant.drafts import (
    CatalogReady,
    DraftUnavailable,
    DraftView,
    OfferConfirmed,
    ProposalConfirmed,
)
from dinnerbell.services.assistant.history import NOT_HERE, Shown, WebConversation
from dinnerbell.services.assistant.runtime import available
from dinnerbell.services.errors import Forbidden, NotFound
from dinnerbell.services.variety import household_today
from dinnerbell.web import assistant_stream
from dinnerbell.web.auth import Context, CSRFChecked, Database, Principal, SignedIn
from dinnerbell.web.context import AppContext
from dinnerbell.web.forms import RowId, parse_id
from dinnerbell.web.redirects import local_path, local_redirect
from dinnerbell.web.render import is_htmx, render
from dinnerbell.web.routes.catalog import draft_import_page

log = logging.getLogger(__name__)
router = APIRouter(prefix="/assistant")

MAX_FORM_CHARS = 20_000
"""The message field's limit on the server: well above the service's ``MAX_MESSAGE_CHARS``, even
with each line break sent as CRLF, so a long message gets the service's reply saying so, not a
bare 400. The textarea's ``maxlength`` is the service's limit."""
SEND_TIMEOUT_MS = 120_000
"""How long the page waits for a reply. A message can take several model calls, well past the
15 seconds base.html gives every other request."""
NOTICES = {
    "cleared": "Cleared. The conversation is gone, and its drafts are cancelled. What the assistant did stays done.",
}
NOTE_NOTICES = {
    "forgot": "Removed. The assistant won't read that note again.",
    "edited": "Saved. The assistant reads your note as you wrote it.",
}
"""What a note's **Remove** or **Save** did, shown with the notes: in the sheet, which opens with
it, or on the notes page."""
CLEAR_TITLE = "Clear this conversation?"
CLEAR_EFFECT = "It's deleted, and its drafts are cancelled. What the assistant did stays done."
"""What **Clear** asks before it deletes the conversation: in the browser's confirmation with
HTMX, and on ``/assistant/clear`` without it."""
FROM_NOTES = "notes"
"""A note's forms on the notes page send ``back`` with this, so their answer goes back there;
in the sheet, they go back to the Assistant page, which opens the sheet again."""
MAX_NOTE_FORM_CHARS = 2_000
"""A note's text field's limit on the server: well above ``MAX_FACT_CHARS``, so a long note gets
the service's reason, not a bare 400."""
SERVICE_REFUSALS = (EventRuleViolation, InvalidResponse, Forbidden)


@dataclass(frozen=True, slots=True)
class Outcome:
    """What a draft card shows after Confirm or Cancel."""

    text: str
    ok: bool
    link: tuple[str, str] | None = None
    """(href, label): where the result is, such as the call."""


def _assistant(request: Request) -> Assistant | None:
    """What ``converse`` needs, from the composition root: None when there's no key."""
    built: Assistant | None = getattr(request.app.state, "assistant", None)
    return built


async def _require(request: Request, db: Database, principal: Principal) -> Assistant:
    """The assistant, or a 404 when it doesn't answer this member."""
    assistant = _assistant(request)
    if assistant is None or not await available(db, assistant.config, principal.member):
        raise NotFound(NOT_HERE)
    return assistant


def _normalized(text: str) -> str:
    """A browser sends each line break in a textarea as CRLF; count it as the one it is."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


async def _notes(
    db: Database, assistant: Assistant, principal: Principal, now: datetime, note: NoteForm | None, notice: str | None
) -> dict[str, Any]:
    """What the notes need, in the sheet and on the notes page: the member's own notes (#367),
    the note **Edit**'s form shows, if any (#380), and what **Remove** or **Save** just did."""
    return {
        "memory": await memory.my_memory(db, assistant.config, principal.member, now),
        "note": note,
        "note_notice": notice,
        "kind_labels": KIND_LABELS,
        "keep_for": KEEP_FOR_DAYS,
        "experience_days": EXPERIENCE_DAYS,
        "max_fact_chars": MAX_FACT_CHARS,
    }


async def _fresh_notes(db: AsyncSession, assistant: Assistant, principal: Principal, now: datetime) -> dict[str, Any]:
    """The notes as a reply leaves them (#496), or nothing when they can't be read, such as when
    an admin turned the assistant off just now. The reply is stored and paid for by then, so it
    shows either way, and the page keeps the notes it has."""
    try:
        return await _notes(db, assistant, principal, now, None, None)
    except Exception:
        log.warning("could not read the notes after a reply", exc_info=True, extra={"member_id": principal.member.id})
        return {}


async def _page(
    request: Request,
    context: AppContext,
    db: Database,
    principal: Principal,
    *,
    conversation: WebConversation | None = None,
    latest: tuple[Shown, ...] = (),
    notice: str | None = None,
    outcome: Outcome | None = None,
    note: NoteForm | None = None,
    note_notice: str | None = None,
    status_code: int = 200,
) -> Response:
    """The whole page. ``latest`` is an exchange the page shows once, after ``conversation``:
    one the service didn't keep, such as at Conversation hours 0 or a message at the cap.
    ``note`` is the note being edited, if any, in place of its row; with it, or with
    ``note_notice``, the notes sheet opens as the page loads."""
    assistant = await _require(request, db, principal)
    member, now = principal.member, context.clock()
    if conversation is None:
        conversation = await web_history.web_conversation(db, assistant.config, member, now)
    turns = (*conversation.turns, *latest)
    records, cards = await _cards(db, member, turns, now)
    page: dict[str, Any] = {
        "conversation": conversation,
        "turns": turns,
        "records": records,
        "drafts": cards,
        "notice": notice,
        "outcome": outcome,
        "cap_notice": await at_cap_notice(db, assistant.config, member, now),
        "clear_confirm": web_confirm(CLEAR_TITLE, CLEAR_EFFECT),
        "send_timeout": SEND_TIMEOUT_MS,
        "max_chars": MAX_MESSAGE_CHARS,
        **await _notes(db, assistant, principal, now, note, note_notice),
    }
    return await render(request, "assistant.html", page, status_code=status_code)


async def _notes_page(
    request: Request,
    context: AppContext,
    db: Database,
    principal: Principal,
    *,
    note: NoteForm | None = None,
    notice: str | None = None,
    status_code: int = 200,
) -> Response:
    """The notes on a page of their own (#446): where **Notes** goes without JavaScript."""
    assistant = await _require(request, db, principal)
    page = await _notes(db, assistant, principal, context.clock(), note, notice)
    return await render(request, "assistant_notes.html", page, status_code=status_code)


def _note_form(edit: str) -> NoteForm | None:
    """**Edit**'s form for the note ``?edit=`` names (#380). Anything else, such as someone
    else's note, shows the notes as they are."""
    fact_id = parse_id(edit)
    return NoteForm(fact_id) if fact_id is not None else None


@router.get("")
async def assistant_page(
    request: Request, principal: SignedIn, context: Context, db: Database, notice: str = "", edit: str = ""
) -> Response:
    """The page. ``?edit=`` names one of the member's notes to show **Edit**'s form for, in the
    sheet, which then opens as the page loads, as it does with a note's notice."""
    return await _page(
        request,
        context,
        db,
        principal,
        notice=NOTICES.get(notice),
        note=_note_form(edit),
        note_notice=NOTE_NOTICES.get(notice),
    )


@router.get("/notes")
async def notes_page(
    request: Request, principal: SignedIn, context: Context, db: Database, notice: str = "", edit: str = ""
) -> Response:
    """**Notes** without JavaScript (#446): the member's notes, with **Edit** and **Remove**."""
    return await _notes_page(request, context, db, principal, note=_note_form(edit), notice=NOTE_NOTICES.get(notice))


@router.get("/clear")
async def clear_page(request: Request, principal: SignedIn, context: Context, db: Database) -> Response:
    """**Clear** without JavaScript (#446): what it deletes, and the button that does it. With
    HTMX, **Clear** asks in the browser's confirmation instead and never comes here."""
    assistant = await _require(request, db, principal)
    notes = await memory.my_memory(db, assistant.config, principal.member, context.clock())
    page = {"clear_title": CLEAR_TITLE, "clear_effect": CLEAR_EFFECT, "memory_on": notes.on}
    return await render(request, "assistant_clear.html", page)


async def _cards(
    db: AsyncSession, member: Member, turns: Sequence[Shown], now: datetime
) -> tuple[dict[int, DraftView], list[DraftView]]:
    """The direct actions' records (#374) by ID, for the log to show where their entries are, and
    the cards after the log: drafts still waiting, and records no entry shows whose **Undo**
    still works, such as at Conversation hours 0, oldest first."""
    key = web_key(member.id)
    records = {r.id: r for r in await direct.records(db, member, key, now)}
    shown = {t.record for t in turns if t.record is not None}
    loose = [r for r in records.values() if r.id not in shown and r.undo]
    waiting = await drafts.waiting(db, member, key, now)
    return records, sorted([*waiting, *loose], key=lambda d: d.id)


def _kept(after: WebConversation, asked: str, reply: Reply) -> bool:
    """Whether the service kept this exchange, so the page shows it after a reload."""
    return after.turns[-2:] == (Shown(True, asked), Shown(False, reply.text))


@router.post("")
async def send(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    message: Annotated[str, Form(max_length=MAX_FORM_CHARS)] = "",
) -> Response:
    """Send a message. With HTMX, the reply comes back as the exchange to add to the page.
    Without it, a kept exchange redirects to the page, so a reload doesn't send it again; one
    the service didn't keep shows on the page this once."""
    assistant = await _require(request, db, principal)
    member = principal.member
    text = _normalized(message).strip()
    if assistant_stream.wants_stream(request):
        return await _streamed(request, context, db, principal, assistant, text)
    before = await web_history.web_conversation(db, assistant.config, member, context.clock())
    reply = await converse(db, assistant, member, web_key(member.id), private=True, text=text)
    if reply is None:
        if text:  # turned off just now: a 404, as every route here is, so the box keeps the text
            raise NotFound(NOT_HERE)
        return Response(status_code=204) if is_htmx(request) else local_redirect("/assistant")
    exchange = (Shown(True, text), Shown(False, reply.text))
    if is_htmx(request):
        cards: tuple[DraftView, ...] | list[DraftView] = reply.drafts
        if not before.keeps_history:  # the exchange replaces what's shown, so keep the waiting cards
            _, cards = await _cards(db, member, (), context.clock())
        notes = await _fresh_notes(db, assistant, principal, context.clock())
        response = await render(request, "_assistant_exchange.html", {"turns": exchange, "drafts": cards, **notes})
        if not before.keeps_history:
            response.headers["HX-Reswap"] = "innerHTML"
        return response
    after = await web_history.web_conversation(db, assistant.config, member, context.clock())
    if before.keeps_history and _kept(after, text, reply):
        return local_redirect("/assistant#ask")
    return await _page(request, context, db, principal, conversation=before, latest=exchange)


async def _streamed(
    request: Request, context: AppContext, db: Database, principal: Principal, assistant: Assistant, text: str
) -> Response:
    """``send``, with the reply shown as the model writes it (``web.assistant_stream``). What's
    stored, and the exchange and cards it ends with, are what the HTMX response would have."""
    member = principal.member
    if not text:
        return Response(status_code=204)
    before = await web_history.web_conversation(db, assistant.config, member, context.clock())
    pending = await render(request, "_assistant_pending.html", {"t": Shown(True, text)}, fragment=True)
    # The answer gets its own session, and the request's holds nothing while the reply streams.
    await db.close()
    stream = assistant_stream.WebStream()

    async def answer() -> tuple[Reply, Sequence[DraftView], dict[str, Any]] | None:
        async with context.sessionmaker() as own:
            reply = await converse(own, assistant, member, web_key(member.id), private=True, text=text, stream=stream)
            if reply is None:
                return None
            cards: Sequence[DraftView] = reply.drafts
            if not before.keeps_history:  # the exchange replaces what's shown, so keep the waiting cards
                _, cards = await _cards(own, member, (), context.clock())
            return reply, cards, await _fresh_notes(own, assistant, principal, context.clock())

    async def done(result: tuple[Reply, Sequence[DraftView], dict[str, Any]]) -> str:
        reply, cards, notes = result
        exchange = {"turns": (Shown(False, reply.text),), "drafts": cards, **notes}
        shown = await render(request, "_assistant_exchange.html", exchange, fragment=True)
        return bytes(shown.body).decode()

    answers: assistant_stream.Answers = request.app.state.web_answers
    task = answers.start(answer(), stream, member.id)
    body = assistant_stream.events(
        stream, task, bytes(pending.body).decode(), replace=not before.keeps_history, done=done
    )
    return StreamingResponse(body, media_type=assistant_stream.STREAM_TYPE, headers=assistant_stream.STREAM_HEADERS)


@router.post("/start-over")
async def start_over(request: Request, principal: CSRFChecked, context: Context, db: Database) -> Response:
    """**Clear** (#446, **Start over** before it): delete the conversation and cancel its drafts.
    HTMX asked first, and loads the page afresh (``HX-Redirect``), so nothing of the old
    conversation stays in it; the plain form post, from ``/assistant/clear``, redirects."""
    assistant = await _require(request, db, principal)
    await web_history.start_over(db, assistant.config, principal.member, context.clock())
    if is_htmx(request):
        return Response(headers={"HX-Redirect": local_path("/assistant?notice=cleared")})
    return local_redirect("/assistant?notice=cleared")


# Draft cards ------------------------------------------------------------------------------------


def _confirmed(
    principal: Principal, context: AppContext, result: ProposalConfirmed | OfferConfirmed | ActionConfirmed
) -> Outcome:
    if isinstance(result, ActionConfirmed):
        if result.event_id is None:  # the member's own data (#253): no call to open
            return Outcome(result.text, True, result.link)
        label = "Open the offer" if result.offer else "Open the call"
        return Outcome(result.text, True, (f"/events/{result.event_id}", label))
    if isinstance(result, ProposalConfirmed):
        return Outcome(PROPOSAL_CONFIRMED, True, (f"/events/{result.event_id}", "Open the call"))
    posted = result.posted
    when = day_words(posted.day, household_today(principal.household, context.clock()))
    text = offer_confirmed_text(posted.path, item=posted.item_name, slot=posted.slot, when=when, mode=posted.mode)
    joined = posted.path in (OfferPath.ATTACH, OfferPath.NOMINATE)
    label = "Open the call" if joined else "Open the offer"
    return Outcome(text, True, (f"/events/{posted.event_id}", label))


async def _card(
    request: Request,
    context: AppContext,
    db: Database,
    principal: Principal,
    draft_id: int,
    outcome: Outcome,
    *,
    status_code: int,
    before: DraftView | None = None,
) -> Response:
    """The draft's card after Confirm or Cancel, for HTMX, or the page with the outcome on top.
    A draft the service refused but left waiting keeps its buttons, with the refusal on it. A used
    one keeps the title it had ``before`` (#363), with the outcome under it."""
    if not is_htmx(request):
        return await _page(request, context, db, principal, outcome=outcome, status_code=status_code)
    still = await _waiting(db, context, principal, draft_id)
    page = {"draft_id": draft_id, "d": still, "used": before, "outcome": outcome}
    return await render(request, "_assistant_draft.html", page, status_code=status_code)


async def _waiting(db: Database, context: AppContext, principal: Principal, draft_id: int) -> DraftView | None:
    """The member's draft ``draft_id`` on its card, while it still waits for Confirm."""
    member = principal.member
    waiting = await drafts.waiting(db, member, web_key(member.id), context.clock())
    return next((d for d in waiting if d.id == draft_id), None)


def _refused(request: Request, principal: Principal, exc: BaseException, shown: str, draft_id: int) -> Outcome:
    activity.refused(exc, shown, principal.member, path=request.url.path, draft_id=draft_id)
    return Outcome(shown, False)


@router.post("/drafts/{draft_id}/confirm")
async def confirm(
    request: Request, principal: CSRFChecked, context: Context, db: Database, draft_id: RowId
) -> Response:
    """**Confirm**: run the draft through the same service as the form. A catalog draft opens
    the add-only import preview; anything else shows the service's result, or its refusal as
    it is, on the card."""
    assistant = await _require(request, db, principal)
    before = await _waiting(db, context, principal, draft_id)
    try:
        result = await drafts.confirm_draft(db, context.clock, assistant.config, principal.member, draft_id)
    except (NotFound, DraftUnavailable) as exc:
        outcome = _refused(request, principal, exc, str(exc), draft_id)
        return await _card(request, context, db, principal, draft_id, outcome, status_code=409)
    except IllegalTransition as exc:
        outcome = _refused(request, principal, friendly(exc), str(friendly(exc)), draft_id)
        return await _card(request, context, db, principal, draft_id, outcome, status_code=409)
    except SERVICE_REFUSALS as exc:
        outcome = _refused(request, principal, exc, str(exc), draft_id)
        return await _card(request, context, db, principal, draft_id, outcome, status_code=409)
    if isinstance(result, CatalogReady):
        return await draft_import_page(request, context, principal, result)
    outcome = _confirmed(principal, context, result)
    return await _card(request, context, db, principal, draft_id, outcome, status_code=200, before=before)


@router.post("/drafts/{draft_id}/cancel")
async def cancel(request: Request, principal: CSRFChecked, context: Context, db: Database, draft_id: RowId) -> Response:
    await _require(request, db, principal)
    before = await _waiting(db, context, principal, draft_id)
    try:
        await drafts.cancel_draft(db, context.clock, principal.member, draft_id)
    except (NotFound, DraftUnavailable, Forbidden) as exc:
        outcome = _refused(request, principal, exc, str(exc), draft_id)
        return await _card(request, context, db, principal, draft_id, outcome, status_code=409)
    outcome = Outcome("Cancelled. Nothing changed.", True)
    return await _card(request, context, db, principal, draft_id, outcome, status_code=200, before=before)


# Direct actions' records (#374) ----------------------------------------------------------------


@router.post("/records/{record_id}/undo")
async def undo(request: Request, principal: CSRFChecked, context: Context, db: Database, record_id: RowId) -> Response:
    """**Undo** on something the assistant did at once: its inverse, through the same service as
    the form. The record's card shows what Undo did, or its refusal, and loses **Undo** once used."""
    assistant = await _require(request, db, principal)
    try:
        done = await direct.undo(db, context.clock, assistant.config, principal.member, record_id)
    except (NotFound, DraftUnavailable) as exc:
        outcome = _refused(request, principal, exc, str(exc), record_id)
        return await _record_card(request, context, db, principal, record_id, outcome, status_code=409)
    except IllegalTransition as exc:
        outcome = _refused(request, principal, friendly(exc), str(friendly(exc)), record_id)
        return await _record_card(request, context, db, principal, record_id, outcome, status_code=409)
    except SERVICE_REFUSALS as exc:
        outcome = _refused(request, principal, exc, str(exc), record_id)
        return await _record_card(request, context, db, principal, record_id, outcome, status_code=409)
    link = done.link or ((f"/events/{done.event_id}", "Open the call") if done.event_id is not None else None)
    outcome = Outcome(done.text, True, link)
    return await _record_card(request, context, db, principal, record_id, outcome, status_code=200)


async def _record_card(
    request: Request,
    context: AppContext,
    db: Database,
    principal: Principal,
    record_id: int,
    outcome: Outcome,
    *,
    status_code: int,
) -> Response:
    """The record's card after **Undo**, for HTMX, or the page with the outcome on top. A record
    that's gone, or someone else's, gets an empty card with the outcome."""
    if not is_htmx(request):
        return await _page(request, context, db, principal, outcome=outcome, status_code=status_code)
    member = principal.member
    found = await direct.records(db, member, web_key(member.id), context.clock())
    record = next((r for r in found if r.id == record_id), None)
    if record is None:
        record = DraftView(id=record_id, kind="", title="", confirm_lines=(), record=True)
    page = {"r": record, "outcome": outcome}
    return await render(request, "_assistant_record.html", page, status_code=status_code)


# Memory (#367, #380) ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class NoteForm:
    """**Edit**'s form for one note, in place of its row (#380): empty values show the note as
    stored; a refused save shows what the member sent, with why."""

    fact_id: int
    text: str | None = None
    kind: str | None = None
    keep: str = ""
    error: str | None = None


@router.post("/memory/{fact_id}/edit")
async def edit_fact(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    fact_id: RowId,
    text: Annotated[str, Form(max_length=MAX_NOTE_FORM_CHARS)] = "",
    kind: Annotated[str, Form(max_length=40)] = "",
    keep: Annotated[str, Form(max_length=10)] = "",
    back: Annotated[str, Form(max_length=10)] = "",
) -> Response:
    """**Save** an edit of one of the member's own notes. A refused edit shows the form again,
    filled in, with why; someone else's note, or one that's gone, is a 404 and changes nothing.
    ``back`` says where the form was: the notes page, or the sheet on the Assistant page."""
    assistant = await _require(request, db, principal)
    try:
        await memory.edit_my_fact(
            db,
            assistant.config,
            principal.member,
            fact_id,
            kind=kind,
            text=text,
            keep_days=parse_id(keep),
            now=context.clock(),
        )
    except memory.EditRefused as exc:
        note = NoteForm(fact_id, text=text, kind=kind, keep=keep, error=str(exc))
        if back == FROM_NOTES:
            return await _notes_page(request, context, db, principal, note=note, status_code=400)
        return await _page(request, context, db, principal, note=note, status_code=400)
    if back == FROM_NOTES:
        return local_redirect("/assistant/notes?notice=edited#fact-{}", fact_id)
    return local_redirect("/assistant?notice=edited#fact-{}", fact_id)


def _beside(facts: Sequence[Fact], fact_id: int) -> int | None:
    """The note to come back to after ``fact_id`` is removed: the one after it, or else the one
    before it, so the list opens where the member was. None when it was the last, or isn't one
    of theirs."""
    ids = [f.id for f in facts]
    if fact_id not in ids:
        return None
    at = ids.index(fact_id)
    rest = ids[at + 1 :] or ids[:at][-1:]
    return rest[0] if rest else None


@router.post("/memory/{fact_id}/remove")
async def remove_fact(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    fact_id: RowId,
    back: Annotated[str, Form(max_length=10)] = "",
) -> Response:
    """**Remove** one of the member's own notes. Someone else's, or one that's gone, changes
    nothing. The answer goes back where the form was, as **Save**'s does, at the note beside the
    one removed."""
    assistant = await _require(request, db, principal)
    shown = await memory.my_memory(db, assistant.config, principal.member, context.clock())
    beside = _beside(shown.facts, fact_id)
    await memory.remove_my_fact(db, assistant.config, principal.member, fact_id)
    where = "/assistant/notes?notice=forgot" if back == FROM_NOTES else "/assistant?notice=forgot"
    if beside is None:
        return local_redirect(where)
    return local_redirect(where + "#fact-{}", beside)
