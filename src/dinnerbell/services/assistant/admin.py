# SPDX-License-Identifier: AGPL-3.0-or-later
"""Admin > Assistant (ADR 0009): the switch, the model (#389), the monthly cap, Conversation
hours, Memory, and the month's usage. Admins only, and only while the operator has configured
the assistant. Every change is audited (SEC-9). The assistant's tools never call these."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from dinnerbell.db.assistant import AssistantRepository
from dinnerbell.db.engine import write_transaction
from dinnerbell.db.meals import household_settings
from dinnerbell.db.memory import MemoryRepository
from dinnerbell.db.repositories import AuditRepository, HouseholdRepository, MemberRepository
from dinnerbell.domain.assistant import (
    DEFAULT_MODEL,
    MODEL_KEY,
    MODELS,
    AssistantSettings,
    assistant_settings,
    check_assistant_settings,
    month_key,
    settings_to_json,
)
from dinnerbell.domain.members import Member
from dinnerbell.services.assistant.conversation import least_call_micros, least_private_call_micros
from dinnerbell.services.assistant.runtime import AssistantConfig
from dinnerbell.services.common import audit, require_admin
from dinnerbell.services.errors import NotFound

log = logging.getLogger(__name__)

NO_SUCH_MEMBER = "There's no member with that ID."

ADMINS_ONLY = "Only the household admin can change the assistant's settings."
NOT_CONFIGURED = "The assistant isn't set up on this server."
FORMER_MEMBER = "A former member"


@dataclass(frozen=True, slots=True)
class MemberUsage:
    name: str
    micros: int


@dataclass(frozen=True, slots=True)
class MemberFacts:
    member_id: int
    name: str
    facts: int


@dataclass(frozen=True, slots=True)
class AssistantAdmin:
    """What Admin > Assistant shows."""

    settings: AssistantSettings
    month: str
    """The calendar month in the household's time zone, such as ``2026-11``."""
    spent_micros: int
    """Spent and reserved this month: what counts toward the cap."""
    by_member: tuple[MemberUsage, ...]
    least_call_micros: int = 0
    """What the smallest private message's first call reserves with the household's model and
    roster (``conversation.least_private_call_micros``). A cap below it answers no
    private message."""
    least_channel_call_micros: int = 0
    """The same for a message in a channel thread, which offers fewer tools. A cap below it
    answers no message at all."""
    memory: tuple[MemberFacts, ...] = ()
    """How many facts the assistant's memory keeps for each member who has any (#367)."""

    @property
    def facts(self) -> int:
        return sum(m.facts for m in self.memory)

    @property
    def cap_below_one_call(self) -> bool:
        return self.least_call_micros > self.settings.cap_micros

    @property
    def cap_below_any_call(self) -> bool:
        return self.least_channel_call_micros > self.settings.cap_micros

    @property
    def left_micros(self) -> int:
        """What's left under the cap this month; never below zero."""
        return max(0, self.settings.cap_micros - self.spent_micros)

    @property
    def left_below_one_call(self) -> bool:
        """Whether what's left can't cover the smallest private message's first call, though the
        whole cap can, so private messages wait for next month or a higher cap (#362)."""
        return not self.cap_below_one_call and self.least_call_micros > self.left_micros

    @property
    def left_below_any_call(self) -> bool:
        """Whether what's left can't cover a channel thread's smallest message either, though the
        whole cap can: no message fits until next month or a higher cap."""
        # Not left_below_one_call: with a cap between the channel and private minimums, private
        # messages never fit (the settings alert), but channel threads still wait only for next month.
        return not self.cap_below_any_call and self.least_channel_call_micros > self.left_micros


def _require(config: AssistantConfig, actor: Member) -> None:
    require_admin(actor, ADMINS_ONLY)
    if not config.configured:
        raise NotFound(NOT_CONFIGURED)


async def assistant_admin(db: AsyncSession, config: AssistantConfig, actor: Member, *, now: datetime) -> AssistantAdmin:
    _require(config, actor)
    household = await HouseholdRepository(db).get(actor.household_id)
    if household is None:  # pragma: no cover - members cascade with their household
        raise NotFound("No such household.")
    month = month_key(now, ZoneInfo(household.timezone))
    repo = AssistantRepository(db)
    members = await MemberRepository(db).list(household.id)
    names = {m.id: m.display_name for m in members}
    settings = assistant_settings(await household_settings(db, household.id))
    counts = await MemoryRepository(db).counts(household.id)
    return AssistantAdmin(
        settings=settings,
        month=month,
        spent_micros=await repo.month_total(household.id, month),
        by_member=tuple(
            MemberUsage(names.get(member_id, FORMER_MEMBER) if member_id is not None else FORMER_MEMBER, micros)
            for member_id, micros in await repo.by_member(household.id, month)
        ),
        least_call_micros=least_private_call_micros(settings.model, members, memory=settings.remembers),
        least_channel_call_micros=least_call_micros(
            settings.model, private=False, members=members, memory=settings.remembers
        ),
        memory=tuple(
            MemberFacts(member_id, names.get(member_id, FORMER_MEMBER), count)
            for member_id, count in sorted(counts.items(), key=lambda item: (names.get(item[0], ""), item[0]))
        ),
    )


async def update_assistant(
    db: AsyncSession, config: AssistantConfig, actor: Member, values: AssistantSettings, *, now: datetime
) -> bool:
    """Save Admin > Assistant, keeping the household's other settings. Audited as
    ``household.assistant_updated`` with each change's old and new value. Lowering Conversation
    hours deletes the conversations already past the new limit at once (spec 6.14, **History**).
    Returns whether anything changed."""
    _require(config, actor)
    check_assistant_settings(values)
    async with write_transaction(db):
        stored = await household_settings(db, actor.household_id)
        before = settings_to_json(assistant_settings(stored))
        after = settings_to_json(values)
        changed = {key: {"from": before[key], "to": value} for key, value in after.items() if before[key] != value}
        if not changed:
            return False
        await HouseholdRepository(db).update_settings(actor.household_id, stored | after)
        await delete_expired(db, actor.household_id, values.conversation_hours, now)
        await audit(
            db,
            actor.household_id,
            actor,
            "household.assistant_updated",
            f"household:{actor.household_id}",
            changed,
            now,
        )
        await db.commit()
    return True


def expiry_cutoff(hours: int, now: datetime) -> datetime | None:
    """The last-message time at or before which a conversation is past ``hours``; None at 0,
    when every conversation is."""
    return None if hours == 0 else now - timedelta(hours=hours)


async def delete_expired(db: AsyncSession, household_id: int, hours: int, now: datetime) -> int:
    """Delete the conversations whose last message is ``hours`` or more ago (all of them at 0),
    in the caller's transaction."""
    return await AssistantRepository(db).delete_idle(household_id, expiry_cutoff(hours, now))


async def clear_memory(
    db: AsyncSession, config: AssistantConfig, actor: Member, member_id: int | None, *, now: datetime
) -> int:
    """**Clear memory** (#367): delete every fact the assistant's memory keeps about the member
    ``member_id``, or about everyone when it's None, whether Memory is on or off. Audited as
    ``household.assistant_memory_cleared`` with the member, or ``all``, and how many facts went,
    never their text. Returns how many."""
    _require(config, actor)
    async with write_transaction(db):
        if member_id is not None and await MemberRepository(db).get(actor.household_id, member_id) is None:
            raise NotFound(NO_SUCH_MEMBER)
        removed = await MemoryRepository(db).delete_all(actor.household_id, member_id)
        target = f"member:{member_id}" if member_id is not None else f"household:{actor.household_id}"
        payload = {"member": member_id if member_id is not None else "all", "facts": removed}
        await audit(db, actor.household_id, actor, "household.assistant_memory_cleared", target, payload, now)
        await db.commit()
    return removed


async def seed_model(db: AsyncSession, household_id: int, named: str | None, *, now: datetime) -> str | None:
    """Keep the model a household ran on before Admin > Assistant chose it (#389). When the
    household's settings have no model yet, store ``named``, what the retired
    ``DINNERBELL_ASSISTANT_MODEL`` names, if it's in ``MODELS``, else ``DEFAULT_MODEL``. Audited as
    ``bootstrap.assistant_model_set`` with no actor. Returns the model it stored, or None when the
    household had one already. Safe to run on every start."""
    async with write_transaction(db):
        stored = await household_settings(db, household_id)
        if MODEL_KEY in stored:
            return None
        known = named in MODELS
        model = named if named is not None and known else DEFAULT_MODEL
        await HouseholdRepository(db).update_settings(household_id, stored | {MODEL_KEY: model})
        source = "environment" if known else "default"
        await AuditRepository(db).record(
            household_id=household_id,
            actor_member_id=None,
            action="bootstrap.assistant_model_set",
            target=f"household:{household_id}",
            payload={"model": model, "from": source},
            now=now,
        )
        await db.commit()
    if named is not None and not known:  # never the value: it could be anything
        log.warning(
            "DINNERBELL_ASSISTANT_MODEL names no model Dinnerbell has prices for, so the assistant uses %s; "
            "choose another on Admin > Assistant",
            model,
            extra={"household_id": household_id},
        )
    else:
        log.info("set the assistant's model", extra={"household_id": household_id, "model": model, "from": source})
    return model
