# SPDX-License-Identifier: AGPL-3.0-or-later
"""Whether the operator configured the assistant, and whether it answers a member."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from dinnerbell.config import Settings
from dinnerbell.db.meals import household_settings
from dinnerbell.domain import assistant
from dinnerbell.domain.members import Member


@dataclass(frozen=True, slots=True)
class AssistantConfig:
    """What the operator set: the key (only whether there is one) and the instance's label. The
    model is the household's setting (``AssistantSettings.model``, #389), read for each message."""

    key_set: bool
    instance_label: str = ""
    """``DINNERBELL_INSTANCE_LABEL``: on a test instance, an ad-hoc call's draft and Confirm lift
    the restart's too-late rule, as the web and Slack do (#60)."""

    @property
    def configured(self) -> bool:
        """The key is set, so Admin shows **Assistant** (ADR 0009)."""
        return self.key_set

    @classmethod
    def from_settings(cls, settings: Settings) -> AssistantConfig:
        return cls(
            key_set=settings.anthropic_api_key is not None,
            instance_label=settings.instance_label,
        )


async def memory_on(db: AsyncSession, config: AssistantConfig, household_id: int) -> bool:
    """Whether **Memory** works now, so members' assistants can read each other's Preferences
    (ADR 0012): the key, Admin's switch, and **Memory** itself."""
    return config.configured and assistant.assistant_settings(await household_settings(db, household_id)).remembers


async def available(db: AsyncSession, config: AssistantConfig, member: Member) -> bool:
    """Whether the assistant answers ``member``: the key, Admin's switch, and an active member
    or admin who isn't a guest. Everyone else gets no reply (spec 6.14, **Who**)."""
    if not config.configured or not member.is_member:
        return False
    stored = assistant.assistant_settings(await household_settings(db, member.household_id))
    return assistant.available(configured=config.configured, switch_on=stored.enabled, member=member)
