# SPDX-License-Identifier: AGPL-3.0-or-later
"""The assistant's memory (#367, ADR 0012, spec 6.14 **Memory**): the rollup that keeps short
facts from each member's own messages, what each member sees of their own, and the purge.

**The rollup.** While **Memory** is on, each member message a conversation keeps waits for the
rollup (``Turn.pending``). The purge job rolls a conversation up 15 minutes before its oldest
waiting message reaches Conversation hours, once 24,000 bytes wait, or as a last try once it's
past them (``domain.assistant_memory.due``). **Start over** moves a conversation with messages
waiting aside, and the purge job's next run gives it a last pass and deletes it. A pass makes
one model call for each member whose messages it takes, with **Admin > Assistant**'s rollup
model. That call sends the member's facts, what their Preferences hold, and their own messages,
in a private conversation with the replies around them as context only: never anyone else's
messages, and never a channel thread's replies, which can echo housemates' words. It's reserved and
settled like any call (``conversation.call_outside_message``), under that member. It's background
work, so it starts only while the month's spending, running calls' reservations included, plus
its own reservation stays below the cap (#391), and otherwise waits: it never pauses a member's
message, even while it runs.

The call runs outside any transaction. Then, under the write lock, its changes are kept only if
the switches are still on, the member is still active, and their facts are as the call read
them; otherwise their messages wait for the next run. ``domain.assistant_memory.check_changes``
drops any change that doesn't quote at least three words of the member's own message, says
what that message doesn't, reads as an instruction, names a fact that isn't theirs, or holds a
member label or a link, so a fact lands only in its author's record and says only what its
author said.

The assistant can also save a note during a message, when the member asks (#434, ``notes``). A
rollup that later reads the same message sees it among the member's facts, marked "asked to
keep", and may replace it with a near-copy, but never pushes it out past the limit.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dinnerbell.db.assistant import AssistantRepository
from dinnerbell.db.engine import write_transaction
from dinnerbell.db.meals import household_settings
from dinnerbell.db.memory import MemoryRepository
from dinnerbell.db.repositories import HouseholdRepository, MemberRepository
from dinnerbell.domain.assistant import Conversation, Turn, assistant_settings
from dinnerbell.domain.assistant_memory import (
    KEEP_FOR_DAYS,
    KINDS,
    MAX_FACT_CHARS,
    ROLLUP_PROMPT,
    ROLLUP_SCHEMA,
    STARTED_OVER,
    Change,
    Fact,
    check_changes,
    clean,
    due,
    edited_expiry,
    expiry,
    fact_problem,
    failed,
    pass_input,
    plan,
    rolled,
    taken,
)
from dinnerbell.domain.members import Member
from dinnerbell.services.assistant import housemates
from dinnerbell.services.assistant.conversation import Assistant, NoRoom, call_outside_message
from dinnerbell.services.assistant.runtime import AssistantConfig, available
from dinnerbell.services.errors import NotFound

log = logging.getLogger(__name__)

ROLLUP_SECONDS = 60.0
"""The most one member's rollup call runs, from the purge job."""
ROLLUP_MAX_TOKENS = 4_000
"""Each rollup call's ``max_tokens``: room for 20 facts' changes, and any thinking."""
NOT_HERE = "That page doesn't exist."


def rollup_request(model: str, text: str) -> dict[str, Any]:
    """One rollup call, as the Messages API's keyword arguments: the fixed prompt, one member's
    part of the pass, and the answer's JSON schema. No tools, no roster, no thinking asked for."""
    return {
        "model": model,
        "max_tokens": ROLLUP_MAX_TOKENS,
        "system": ROLLUP_PROMPT,
        "messages": [{"role": "user", "content": text}],
        "output_config": {"effort": "low", "format": {"type": "json_schema", "schema": dict(ROLLUP_SCHEMA)}},
    }


def _answer(content: Sequence[Any]) -> object:
    """The rollup's JSON answer, from its text blocks joined, or None when it isn't JSON."""
    text = "".join(str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text")
    try:
        return json.loads(text)
    except ValueError:
        log.warning("assistant memory rollup answered without JSON")
        return None


@dataclass
class Pass:
    """What one run rolled up: members whose facts it changed, and messages that wait still."""

    changed: int = 0
    waiting: int = 0


async def roll_up(
    db: AsyncSession,
    assistant: Assistant,
    household_id: int,
    key: str,
    *,
    last: bool = False,
    seconds: float = ROLLUP_SECONDS,
) -> Pass:
    """One pass over the conversation ``key``: each member's waiting messages it takes, one call
    for each member, each within ``seconds``. With ``last``, its last try before it's deleted, it
    takes them whatever a failure put off. Idempotent: a message rolled up stops waiting, so a
    second run finds nothing. A failed call puts its messages off, and after ``MAX_TRIES``
    failures they stop waiting (``domain.assistant_memory.failed``), so a call that keeps failing
    on the same messages, as a cut-off or refused answer does, never retries without end."""
    result = Pass()
    settings = assistant_settings(await household_settings(db, household_id))
    stored = await AssistantRepository(db).conversation(household_id, key)
    if not assistant.config.configured or not settings.remembers or stored is None:
        return result
    household = await HouseholdRepository(db).get(household_id)
    if household is None:  # pragma: no cover - conversations cascade with their household
        return result
    by_label = {f"Member {n}": member_id for member_id, n in stored.pseudonyms.numbers.items()}
    now = assistant.clock()
    batch = taken(stored) if last else taken(stored, now)
    for author in dict.fromkeys(t.author for t in batch if t.author is not None):
        mine = [t for t in batch if t.author == author]
        member = await MemberRepository(db).get(household_id, by_label.get(author, 0))
        if member is None or not member.is_member:
            await _done(db, household_id, key, mine, None, (), (), assistant.clock())  # nobody to remember them for
            continue
        zone = ZoneInfo(household.timezone)
        if await _one(db, assistant, member, zone, stored, author, mine, settings.rollup_model, seconds):
            result.changed += 1
        else:
            result.waiting += len(mine)
    return result


async def _one(
    db: AsyncSession,
    assistant: Assistant,
    member: Member,
    zone: ZoneInfo,
    stored: Conversation,
    author: str,
    mine: Sequence[Turn],
    model: str,
    seconds: float,
) -> bool:
    """Roll up ``member``'s messages ``mine``. Returns whether they're done."""
    household_id = member.household_id
    now = assistant.clock()
    facts = await MemoryRepository(db).facts(household_id, now, member.id)
    held = json.dumps(await housemates.summary(db, member), ensure_ascii=False)
    part = pass_input(stored.turns, author, mine, facts, held, replies=stored.private)
    request = rollup_request(model, part.text)
    try:
        reply = await call_outside_message(db, assistant, member, zone, request, seconds=seconds)
    except NoRoom:
        log.debug("assistant memory waits for room under the cap", extra={"member_id": member.id})
        return False
    if reply is None or reply.stop_reason not in ("end_turn", "stop_sequence"):
        log.warning("assistant memory rollup failed", extra={"member_id": member.id})
        await _failed(db, household_id, stored.key, mine, member, assistant.clock())
        return False
    checked = check_changes(_answer(reply.content), part.messages, facts)
    if checked.dropped:
        log.info("assistant memory changes dropped", extra={"member_id": member.id, **checked.dropped})
    done = await _done(db, household_id, stored.key, mine, member, facts, checked.changes, assistant.clock())
    if done:
        log.info("assistant memory rolled up", extra={"member_id": member.id, "changes": len(checked.changes)})
    else:  # a Remove or another pass meanwhile: the call is paid, so it counts as a try
        await _failed(db, household_id, stored.key, mine, member, assistant.clock())
    return done


async def _done(
    db: AsyncSession,
    household_id: int,
    key: str,
    mine: Sequence[Turn],
    member: Member | None,
    facts: Sequence[Fact],
    changes: Sequence[Change],
    now: datetime,
) -> bool:
    """Under the write lock: apply ``changes`` to ``member``'s facts, if the switches are on,
    they're active, and their facts are still ``facts``, and mark ``mine`` rolled up. With no
    ``member``, only mark them. Returns whether it did."""
    repo, memory = AssistantRepository(db), MemoryRepository(db)
    async with write_transaction(db):
        settings = assistant_settings(await household_settings(db, household_id))
        stored = await repo.conversation(household_id, key)
        if not settings.remembers or stored is None:
            return False
        if member is not None:
            fresh = await MemberRepository(db).get(household_id, member.id)
            if fresh is None or not fresh.is_member:
                return False
            current = await memory.facts(household_id, now, member.id)
            if [(f.id, f.kind, f.text, f.by_member, f.asked_to_keep) for f in current] != [
                (f.id, f.kind, f.text, f.by_member, f.asked_to_keep) for f in facts
            ]:
                log.info("assistant memory changed during a rollup; it waits", extra={"member_id": member.id})
                return False
            applied = plan(current, changes, now)
            await memory.delete(household_id, applied.removed, member_id=member.id)
            for fact_id, (kind, text) in applied.replaced.items():
                await memory.replace(
                    household_id, fact_id, kind=kind, text=text, source_key=key, now=now, expires_at=expiry(kind, now)
                )
            for kind, text in applied.added:
                await memory.add(
                    household_id, member.id, kind=kind, text=text, source_key=key, now=now, expires_at=expiry(kind, now)
                )
        kept = Conversation(
            key=stored.key,
            private=stored.private,
            owner_member_id=stored.owner_member_id,
            pseudonyms=stored.pseudonyms,
            turns=rolled(stored.turns, mine),
            last_message_at=stored.last_message_at,
        )
        await repo.save_conversation(household_id, kept, now)
        await db.commit()
    return True


async def _failed(
    db: AsyncSession, household_id: int, key: str, mine: Sequence[Turn], member: Member, now: datetime
) -> None:
    """Under the write lock: count a failed try on ``mine`` and put them off, or stop them waiting
    after ``MAX_TRIES``, logging how many."""
    repo = AssistantRepository(db)
    async with write_transaction(db):
        stored = await repo.conversation(household_id, key)
        if stored is None:
            return
        turns, given_up = failed(stored.turns, mine, now)
        kept = Conversation(
            key=stored.key,
            private=stored.private,
            owner_member_id=stored.owner_member_id,
            pseudonyms=stored.pseudonyms,
            turns=turns,
            last_message_at=stored.last_message_at,
        )
        await repo.save_conversation(household_id, kept, now)
        await db.commit()
    if given_up:
        log.warning(
            "assistant memory messages given up after failed rollups", extra={"member_id": member.id, "count": given_up}
        )


async def roll_up_due(sessionmaker: async_sessionmaker[AsyncSession], assistant: Assistant | None) -> int:
    """For the purge job, before it deletes anything: roll up every conversation that's due
    (``domain.assistant_memory.due``), in every household with **Memory** on. A conversation past
    Conversation hours gets this one last try and is deleted after it either way. A conversation
    a member started over (``STARTED_OVER``) gets its last try now and is deleted, in every
    household, Memory on or off. Idempotent. Returns how many members' facts it changed."""
    async with sessionmaker() as db:
        households = await HouseholdRepository(db).all()
    changed = 0
    for household in households:
        for run in (_started_over, _due):
            try:
                async with sessionmaker() as db:
                    changed += await run(db, assistant, household.id)
            except Exception:  # one household's failure never stops the next one's
                log.exception("assistant memory rollup failed for a household")
    return changed


async def _due(db: AsyncSession, assistant: Assistant | None, household_id: int) -> int:
    """``roll_up_due`` for one household, but for what members started over."""
    if assistant is None or not assistant.config.configured:
        return 0
    settings = assistant_settings(await household_settings(db, household_id))
    if not settings.remembers:
        return 0
    changed = 0
    now = assistant.clock()
    for conversation in await AssistantRepository(db).conversations(household_id):
        if conversation.key.startswith(STARTED_OVER) or not due(conversation, now, settings.conversation_hours):
            continue
        last = conversation.expired(now, settings.conversation_hours)
        result = await roll_up(db, assistant, household_id, conversation.key, last=last)
        changed += result.changed
        if result.waiting and last:
            log.warning("assistant memory messages deleted before the rollup", extra={"count": result.waiting})
    return changed


async def _started_over(db: AsyncSession, assistant: Assistant | None, household_id: int) -> int:
    """**Start over**'s last pass (#367): each conversation a member started over gets one try,
    with a pass's full time, while the assistant and Memory are on, and is then deleted, rolled
    up or not, even when its pass raises, so a copy never outlives this run. Returns how many
    members' facts it changed."""
    repo = AssistantRepository(db)
    gone = [c for c in await repo.conversations(household_id) if c.key.startswith(STARTED_OVER)]
    changed = 0
    for conversation in gone:
        try:
            if assistant is not None and assistant.config.configured:
                result = await roll_up(db, assistant, household_id, conversation.key, last=True)
                changed += result.changed
                if result.waiting:
                    log.warning("assistant memory messages deleted before the rollup", extra={"count": result.waiting})
        except Exception:
            log.exception("assistant memory pass after Start over failed; the conversation is deleted unrolled")
            await db.rollback()
        finally:
            async with write_transaction(db):
                await repo.delete_conversation(household_id, conversation.key)
                await db.commit()
    return changed


async def purge_expired_facts(sessionmaker: async_sessionmaker[AsyncSession], now: datetime) -> int:
    """Delete every household's facts that expired by ``now``, whether Memory is on or not.
    Idempotent. Returns how many."""
    async with sessionmaker() as db:
        households = await HouseholdRepository(db).all()
    removed = 0
    for household in households:
        async with sessionmaker() as db:
            memory = MemoryRepository(db)
            if not await memory.any_expired(household.id, now):
                continue
            async with write_transaction(db):
                removed += await memory.delete_expired(household.id, now)
                await db.commit()
    return removed


# What a member sees ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MyMemory:
    """The Assistant page's **What the assistant remembers**: the member's own facts, newest
    first, and whether Memory is on."""

    facts: tuple[Fact, ...]
    on: bool


async def my_memory(db: AsyncSession, config: AssistantConfig, member: Member, now: datetime) -> MyMemory:
    """``member``'s own facts, never anyone else's. NotFound while the assistant doesn't answer
    them, as on every Assistant route."""
    if not await available(db, config, member):
        raise NotFound(NOT_HERE)
    settings = assistant_settings(await household_settings(db, member.household_id))
    facts = await MemoryRepository(db).facts(member.household_id, now, member.id)
    return MyMemory(tuple(sorted(facts, key=lambda f: (f.written_at, f.id), reverse=True)), settings.memory)


async def remove_my_fact(db: AsyncSession, config: AssistantConfig, member: Member, fact_id: int) -> bool:
    """**Remove** one of ``member``'s own facts. Returns whether it removed one: a fact that's
    gone, or someone else's, is left alone. Not audited, as a member's own Preferences aren't."""
    return await remove_my_facts(db, config, member, [fact_id]) > 0


async def remove_my_facts(db: AsyncSession, config: AssistantConfig, member: Member, fact_ids: Sequence[int]) -> int:
    """**Remove selected** (#380): delete those of ``fact_ids`` that are ``member``'s own, and
    leave anyone else's alone. Returns how many it removed. Not audited, as **Remove** isn't."""
    if not await available(db, config, member):
        raise NotFound(NOT_HERE)
    async with write_transaction(db):
        removed = await MemoryRepository(db).delete(member.household_id, set(fact_ids), member_id=member.id)
        await db.commit()
    if removed:
        log.info("assistant memory facts removed by their member", extra={"member_id": member.id, "count": removed})
    return removed


NOTE_GONE = "That note is gone."


async def _mine(memory: MemoryRepository, member: Member, fact_id: int, now: datetime) -> Fact | None:
    """``member``'s own fact ``fact_id``, or None when it's gone, expired, or someone else's."""
    return next((f for f in await memory.facts(member.household_id, now, member.id) if f.id == fact_id), None)


class EditRefused(Exception):
    """A member's edit of a fact that its checks refuse. The message is safe to show."""


EDIT_REFUSALS = {
    "empty": "Write the note first.",
    "too long": f"Keep the note to {MAX_FACT_CHARS} characters.",
    "hidden character": "Take out the hidden characters, such as zero-width spaces.",
    "stray mark": "Take out the stray accent marks.",
    "lookalike script": "Write each word in one alphabet, without lookalike letters.",
    "mixed scripts": "Write each word in one alphabet, without lookalike letters.",
    "member label": 'Leave out the word "member": a note is about you.',
    "link": "Leave out links and email addresses.",
    "markup": "Leave out markup characters, such as * _ # [ ] < > | or ~.",
    "instruction": 'Write about your own tastes, not an instruction: leave out words such as "everyone" or "vote".',
    "about others": 'Write only about yourself: leave out words such as "my wife" or "the kids".',
}
"""What a refused edit says, by ``fact_problem``'s reason."""


async def edit_my_fact(
    db: AsyncSession,
    config: AssistantConfig,
    member: Member,
    fact_id: int,
    *,
    kind: str,
    text: str,
    keep_days: int | None,
    now: datetime,
) -> None:
    """**Edit** one of ``member``'s own facts (#380): its text, its kind, and, for an
    experience, how long it's kept (``edited_expiry``). The text goes through the checks a
    rollup's fact does (``fact_problem``: length, hidden and lookalike characters, markup, a
    member label, a link, instruction words, and words about others), but not the quote,
    ``grounded``, and script checks, which tie a rollup's fact to the message it cites: here
    the member is the author, so the edit is their own words. The fact keeps its place under
    ``MAX_FACTS``, since an edit adds nothing, and is marked as theirs (``Fact.by_member``),
    no longer as one they asked to keep (``Fact.asked_to_keep``, #434).
    Raises ``EditRefused`` with what to fix, and NotFound for a fact that's gone or someone
    else's, changing nothing. Works with Memory off, as **Remove** does. Not audited, as
    **Remove** isn't."""
    if not await available(db, config, member):
        raise NotFound(NOT_HERE)
    memory = MemoryRepository(db)
    if not await _mine(memory, member, fact_id, now):  # first, so someone else's is a 404 whatever the text
        raise NotFound(NOTE_GONE)
    cleaned = clean(text)
    if kind not in KINDS:
        raise EditRefused("Choose what kind of note it is.")
    if keep_days is not None and keep_days not in KEEP_FOR_DAYS:
        raise EditRefused("Choose how long to keep the note.")
    # A rollup's checks on the text, without the quote and grounded ones that tie its fact to a
    # cited message: the member is the author here, so the edit is their own words.
    problem = fact_problem(cleaned)
    if problem is not None:
        raise EditRefused(EDIT_REFUSALS.get(problem, "Dinnerbell can't keep that note."))
    async with write_transaction(db):
        fact = await _mine(memory, member, fact_id, now)
        if fact is None:  # removed meanwhile
            raise NotFound(NOTE_GONE)
        expires_at = edited_expiry(fact, kind, keep_days, now)
        await memory.edit(
            member.household_id, member.id, fact_id, kind=kind, text=cleaned, now=now, expires_at=expires_at
        )
        await db.commit()
    log.info("assistant memory fact edited by its member", extra={"member_id": member.id})
