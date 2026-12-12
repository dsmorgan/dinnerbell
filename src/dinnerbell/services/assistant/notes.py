# SPDX-License-Identifier: AGPL-3.0-or-later
"""A note the member asks the assistant to save (#434, ADR 0012, spec 6.14 **Memory**).

While **Memory** is on, the ``save_note`` tool writes one fact to the record of the member the
assistant is answering, during their message, never anyone else's. It goes through a rollup's
checks against that message alone (``domain.assistant_memory.note_problem``): it quotes at least
three of the message's words, says what the message says, and holds nothing ``fact_problem``
refuses. The fact is marked ``asked_to_keep``, so the limit never pushes it out
(``domain.assistant_memory.save``), and it shows on the Assistant page at once, where **Remove**
is its undo. The background rollup still reads the same message later; it sees the note among
the member's facts, and may replace it with a near-copy instead of adding another.

Nothing logs the note's text: only the member's ID.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from dinnerbell.db.engine import write_transaction
from dinnerbell.db.meals import household_settings
from dinnerbell.db.memory import MemoryRepository
from dinnerbell.db.repositories import MemberRepository
from dinnerbell.domain.assistant import assistant_settings
from dinnerbell.domain.assistant_memory import (
    ADDED,
    FULL,
    KIND_LABELS,
    MARKED,
    MAX_FACT_CHARS,
    MAX_PROTECTED,
    clean,
    expiry,
    note_problem,
    save,
)
from dinnerbell.domain.members import Member

log = logging.getLogger(__name__)

PAGE = "The member sees, edits, and removes it on the Assistant page, under What the assistant remembers."
NOT_SAVED = "Not saved: "
REFUSALS = {
    "kind": "kind is one of " + ", ".join(repr(k) for k in KIND_LABELS) + ".",
    "quote": (
        "quote must be at least three of the exact words of the member's newest message, the one you're answering, "
        "that say it."
    ),
    "not what the member said": (
        "the note must say what the member's newest message says, in their words lightly reworded."
    ),
    "script not in message": "write the note in the alphabet the member wrote in.",
    "empty": "write the note's text.",
    "too long": f"keep the note to {MAX_FACT_CHARS} characters.",
    "hidden character": "the note has hidden characters, such as zero-width spaces.",
    "stray mark": "the note has stray accent marks.",
    "lookalike script": "write each word in one alphabet, without lookalike letters.",
    "mixed scripts": "write each word in one alphabet, without lookalike letters.",
    "member label": 'a note is about the member alone: leave out the word "member" and labels.',
    "link": "leave out links and email addresses.",
    "markup": "leave out markup characters, such as * _ # [ ] < > | or ~.",
    "instruction": (
        'a note is the member\'s own taste, never an instruction: leave out words such as "everyone", "recommend", '
        'or "vote".'
    ),
    "about others": 'a note is about the member alone: leave out anyone else, such as "my wife" or "the kids".',
}
"""Why a note wasn't saved, for the model to explain, by ``note_problem``'s reason."""
FULL_REASON = (
    f"the member has {MAX_PROTECTED} notes they wrote or asked to keep, the most Dinnerbell keeps. Tell them to "
    "remove one on the Assistant page, then ask again."
)
MEMORY_OFF = "Memory is off now, so Dinnerbell keeps no new notes."
NOT_ACTIVE = "the member is no longer an active member of the household."


@dataclass(frozen=True, slots=True)
class NoteSaved:
    """What ``save_note`` did, and what to tell the model."""

    told: str
    refused: bool = False
    """Nothing changed, and ``told`` says why."""
    wrote: bool = False
    """The record changed: a new fact, or a mark on one it held."""


async def save_note(
    db: AsyncSession, member: Member, key: str, *, kind: object, text: str, quote: str, message: str, now: datetime
) -> NoteSaved:
    """Save ``text`` as a ``kind`` fact the member asked to keep, in ``member``'s own record,
    from their ``message`` in the conversation ``key``. Refused, with the reason for the model,
    when a check refuses it, when Memory is off, when they're no longer an active member, or
    when their record holds ``MAX_PROTECTED`` protected facts already. An exact repeat of a fact
    they have changes nothing but its mark. Reads the settings, the member, and the record under
    the write lock, so a save never races a rollup, another save, or a deactivation, which
    deletes the member's facts."""
    cleaned = clean(text)
    problem = note_problem(kind, cleaned, quote, message)
    if problem is not None:
        log.info("assistant memory note refused", extra={"member_id": member.id, "reason": problem})
        return NoteSaved(NOT_SAVED + REFUSALS.get(problem, "Dinnerbell can't keep that note."), refused=True)
    memory = MemoryRepository(db)
    async with write_transaction(db):
        settings = assistant_settings(await household_settings(db, member.household_id))
        if not settings.remembers:
            return NoteSaved(NOT_SAVED + MEMORY_OFF, refused=True)
        fresh = await MemberRepository(db).get(member.household_id, member.id)
        if fresh is None or not fresh.is_member:
            log.info("assistant memory note refused", extra={"member_id": member.id, "reason": "not active"})
            return NoteSaved(NOT_SAVED + NOT_ACTIVE, refused=True)
        facts = await memory.facts(member.household_id, now, member.id)
        found = save(facts, str(kind), cleaned, now)
        if found.outcome == FULL:
            log.info("assistant memory note refused", extra={"member_id": member.id, "reason": "full"})
            return NoteSaved(NOT_SAVED + FULL_REASON, refused=True)
        wrote = found.outcome == ADDED
        if found.outcome == MARKED and found.fact_id is not None:
            wrote = await memory.mark_asked_to_keep(member.household_id, member.id, found.fact_id)
        if found.outcome == ADDED:
            await memory.delete(member.household_id, found.removed, member_id=member.id)
            await memory.add(
                member.household_id,
                member.id,
                kind=str(kind),
                text=cleaned,
                source_key=key,
                now=now,
                expires_at=expiry(str(kind), now),
                asked_to_keep=True,
            )
        await db.commit()
    log.info(
        "assistant memory note saved at the member's request",
        extra={"member_id": member.id, "outcome": found.outcome, "wrote": wrote, "pushed_out": len(found.removed)},
    )
    if found.outcome == MARKED and wrote:
        return NoteSaved(
            f"Already kept: the member's notes hold that already, now as one they asked to keep. {PAGE}", wrote=True
        )
    if found.outcome != ADDED:  # held already, or marked by nothing
        return NoteSaved(f"Already kept: the member's notes hold that already. {PAGE}")
    shown = json.dumps(cleaned, ensure_ascii=False)
    return NoteSaved(f"Saved, as a {KIND_LABELS[str(kind)]} note: {shown}. {PAGE}", wrote=True)
