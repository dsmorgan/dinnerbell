# SPDX-License-Identifier: AGPL-3.0-or-later
"""Deleting conversations once Admin's Conversation hours pass (spec 6.14, **History**) and
drafts once they expire (**Drafts**), settling reservations a stopped process left (**Cost
cap**), and forgetting conversations and drafts for ``scrub-test``."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dinnerbell.db.assistant import AssistantRepository
from dinnerbell.db.engine import write_transaction
from dinnerbell.db.meals import household_settings
from dinnerbell.db.memory import MemoryRepository
from dinnerbell.db.repositories import HouseholdRepository
from dinnerbell.domain.assistant import ENABLED_KEY, MEMORY_KEY, assistant_settings
from dinnerbell.services.assistant.admin import delete_expired, expiry_cutoff
from dinnerbell.services.assistant.conversation import MESSAGE_SECONDS
from dinnerbell.services.assistant.memory import ROLLUP_SECONDS

STALE_RESERVATION = timedelta(seconds=max(MESSAGE_SECONDS, ROLLUP_SECONDS)) + timedelta(minutes=5)
"""How old a reservation must be before ``settle_stale_reservations`` settles it: longer than any
call can run, a message's or a rollup's, plus a margin for waiting on the write lock to settle."""


async def settle_stale_reservations(sessionmaker: async_sessionmaker[AsyncSession], now: datetime) -> int:
    """Settle every household's reservations older than ``STALE_RESERVATION`` at their reservation
    (#391). Only a process stopped mid-call, by a crash or a kill, leaves one: the call may have
    billed, so its worst case stays spent, but it stops holding the cap as a running call, which
    would keep the assistant busy. Idempotent. Returns how many."""
    before = now - STALE_RESERVATION
    async with sessionmaker() as db:
        households = await HouseholdRepository(db).all()
    settled = 0
    for household in households:
        async with sessionmaker() as db:
            repo = AssistantRepository(db)
            if not await repo.any_stale_reservations(household.id, before):
                continue  # nothing to settle, so no write lock
            async with write_transaction(db):
                settled += await repo.settle_stale(household.id, before, now)
                await db.commit()
    return settled


async def purge_idle_conversations(sessionmaker: async_sessionmaker[AsyncSession], now: datetime) -> int:
    """Delete every household's conversations whose last message is Conversation hours ago or
    more, whether or not the assistant is on. Idempotent. Returns how many it deleted."""
    async with sessionmaker() as db:
        households = await HouseholdRepository(db).all()
    removed = 0
    for household in households:
        async with sessionmaker() as db:
            hours = assistant_settings(await household_settings(db, household.id)).conversation_hours
            if not await AssistantRepository(db).any_idle(household.id, expiry_cutoff(hours, now)):
                continue  # nothing to delete, so no write lock
            async with write_transaction(db):
                hours = assistant_settings(await household_settings(db, household.id)).conversation_hours
                removed += await delete_expired(db, household.id, hours, now)
                await db.commit()
    return removed


async def purge_expired_drafts(sessionmaker: async_sessionmaker[AsyncSession], now: datetime) -> int:
    """Delete every household's drafts that expired by ``now``, confirmed or not. Idempotent.
    Returns how many it deleted."""
    async with sessionmaker() as db:
        households = await HouseholdRepository(db).all()
    removed = 0
    for household in households:
        async with sessionmaker() as db:
            repo = AssistantRepository(db)
            if not await repo.any_expired_drafts(household.id, now):
                continue  # nothing to delete, so no write lock
            async with write_transaction(db):
                removed += await repo.delete_drafts(household.id, now)
                await db.commit()
    return removed


@dataclass(frozen=True, slots=True)
class Forgotten:
    was_on: bool
    conversations: int
    drafts: int
    facts: int = 0


async def forget_for_test(db: AsyncSession, household_id: int) -> Forgotten:
    """For ``scrub-test``, in its transaction: turn Admin's Assistant and Memory switches off and
    delete every conversation, draft, and memory fact (#367). Says whether the assistant was on
    and how many of each went. Usage rows stay: they hold member IDs and token counts, no text."""
    stored = await household_settings(db, household_id)
    was_on = assistant_settings(stored).enabled
    off = {key: False for key in (ENABLED_KEY, MEMORY_KEY) if key in stored}
    if off:
        await HouseholdRepository(db).update_settings(household_id, stored | off)
    repo = AssistantRepository(db)
    conversations = await repo.delete_idle(household_id, None)
    drafts = await repo.delete_drafts(household_id, None)
    return Forgotten(was_on, conversations, drafts, await MemoryRepository(db).delete_all(household_id))
