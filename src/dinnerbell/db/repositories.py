# SPDX-License-Identifier: AGPL-3.0-or-later
"""Data access. Repositories translate between rows and domain entities.

Only the services layer calls these, and only services commit.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import object_session

from dinnerbell.db.engine import SLACK_OFF
from dinnerbell.db.models import AuditRow, HouseholdRow, MemberRow, SessionRow, new_public_id
from dinnerbell.domain.away import Away
from dinnerbell.domain.household import Household
from dinnerbell.domain.members import Capabilities, ColorMode, Member, NotifyVia, Role
from dinnerbell.domain.sessions import UNKNOWN_DEVICE


@dataclass(frozen=True, slots=True)
class StoredSession:
    token_hash: str
    member: Member
    household: Household
    expires_at: datetime
    last_seen: datetime


@dataclass(frozen=True, slots=True)
class DeviceSession:
    """One of a member's sessions as Preferences lists it (spec 6.15). ``token_hash`` stays in
    the services layer, which only compares it with the current session's."""

    public_id: str
    device: str
    token_hash: str
    created_at: datetime
    last_seen: datetime


@dataclass(frozen=True, slots=True)
class AuditEntry:
    """An audit row as Admin > Health lists it (#339): who did what to what, and when. Never
    the payload, which can hold emails, Slack IDs, or a stranger's sign-in details."""

    id: int
    actor_member_id: int | None
    action: str
    target: str | None
    created_at: datetime


def _household(row: HouseholdRow) -> Household:
    return Household(id=row.id, name=row.name, timezone=row.timezone)


def to_member(row: MemberRow) -> Member:
    session = object_session(row)
    return Member(
        id=row.id,
        household_id=row.household_id,
        display_name=row.display_name,
        email=row.email,
        role=Role(row.role),
        capabilities=Capabilities(row.can_cook, row.can_pickup, row.can_order),
        active=row.active,
        oidc_subject=row.oidc_subject,
        slack_user_id=row.slack_user_id,
        slack_off=session is not None and bool(session.info.get(SLACK_OFF)),
        slack_link_locked=row.slack_link_locked,
        mute_dm_reminders=row.mute_dm_reminders,
        feedback_reminder=row.feedback_reminder,
        dietary_needs=frozenset(int(t) for t in row.dietary_needs or []),
        join_refused=row.join_refused,
        slack_email=row.slack_email,
        slack_guest_account=row.slack_guest_account,
        fun_mode=row.fun_mode,
        fun_seen_award=row.fun_seen_award,
        color_mode=ColorMode(row.color_mode),
        notify_via=NotifyVia(row.notify_via) if row.notify_via else None,
        away=Away(row.away_first, row.away_last) if row.away_first and row.away_last else None,
        code_signed_in_at=row.code_signed_in_at,
        signed_in_with_code_at=row.signed_in_with_code_at,
    )


class HouseholdRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def first(self) -> Household | None:
        row = await self._session.scalar(select(HouseholdRow).order_by(HouseholdRow.id).limit(1))
        return None if row is None else _household(row)

    async def get(self, household_id: int) -> Household | None:
        row = await self._session.get(HouseholdRow, household_id)
        return None if row is None else _household(row)

    async def all(self) -> list[Household]:
        rows = await self._session.scalars(select(HouseholdRow).order_by(HouseholdRow.id))
        return [_household(row) for row in rows]

    async def update_settings(self, household_id: int, settings: dict[str, Any]) -> None:
        """Replace the settings JSON. Callers merge their keys into the current settings first."""
        await self._session.execute(
            update(HouseholdRow)
            .where(HouseholdRow.id == household_id)
            .values(settings=settings)
            .execution_options(synchronize_session=False)
        )

    async def set_timezone(self, household_id: int, timezone: str) -> None:
        await self._session.execute(
            update(HouseholdRow)
            .where(HouseholdRow.id == household_id)
            .values(timezone=timezone)
            .execution_options(synchronize_session=False)
        )

    async def rename(self, household_id: int, name: str) -> None:
        await self._session.execute(
            update(HouseholdRow)
            .where(HouseholdRow.id == household_id)
            .values(name=name)
            .execution_options(synchronize_session=False)
        )

    async def create(
        self, name: str, timezone: str, now: datetime, settings: dict[str, Any] | None = None
    ) -> Household:
        row = HouseholdRow(name=name, timezone=timezone, settings=dict(settings or {}), created_at=now)
        self._session.add(row)
        await self._session.flush()
        return _household(row)


class MemberRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, household_id: int, member_id: int) -> Member | None:
        row = await self._row(household_id, member_id)
        return None if row is None else to_member(row)

    async def _row(self, household_id: int, member_id: int) -> MemberRow | None:
        return await self._session.scalar(
            select(MemberRow).where(MemberRow.household_id == household_id, MemberRow.id == member_id)
        )

    async def list(self, household_id: int) -> list[Member]:
        rows = await self._session.scalars(
            select(MemberRow)
            .where(MemberRow.household_id == household_id)
            .order_by(MemberRow.active.desc(), func.lower(MemberRow.display_name), MemberRow.id)
        )
        return [to_member(row) for row in rows]

    async def repoint_dietary_need(self, household_id: int, source_id: int, target_id: int) -> None:
        """After a tag merge, members' and guests' own dietary needs that named ``source_id`` name
        ``target_id`` (#298)."""
        rows = select(MemberRow).where(MemberRow.household_id == household_id).execution_options(populate_existing=True)
        for row in await self._session.scalars(rows):
            needs = {int(t) for t in row.dietary_needs or []}
            if source_id in needs:
                row.dietary_needs = sorted((needs - {source_id}) | {target_id})
        await self._session.flush()

    async def by_email(self, household_id: int, email: str) -> Member | None:
        row = await self._session.scalar(
            select(MemberRow).where(MemberRow.household_id == household_id, MemberRow.email == email)
        )
        return None if row is None else to_member(row)

    async def guest_ids(self, household_id: int) -> frozenset[int]:
        """Every guest's ID, active or not."""
        found = await self._session.scalars(
            select(MemberRow.id).where(MemberRow.household_id == household_id, MemberRow.role == "guest")
        )
        return frozenset(found)

    async def guest_by_slack_email(self, household_id: int, email: str) -> Member | None:
        """An active guest who joined with ``email`` as their Slack email (#38)."""
        row = await self._session.scalar(
            select(MemberRow).where(
                MemberRow.household_id == household_id,
                MemberRow.role == "guest",
                MemberRow.active.is_(True),
                MemberRow.slack_email == email,
            )
        )
        return None if row is None else to_member(row)

    async def guests_by_slack_email(self, household_id: int, email: str) -> tuple[Member, ...]:
        """Every guest, active or not, whose Slack email is ``email`` (#360), oldest first."""
        rows = await self._session.scalars(
            select(MemberRow)
            .where(MemberRow.household_id == household_id, MemberRow.role == "guest", MemberRow.slack_email == email)
            .order_by(MemberRow.id)
        )
        return tuple(to_member(row) for row in rows)

    async def by_subject(self, household_id: int, subject: str) -> Member | None:
        row = await self._session.scalar(
            select(MemberRow).where(MemberRow.household_id == household_id, MemberRow.oidc_subject == subject)
        )
        return None if row is None else to_member(row)

    async def by_slack_user_id(self, household_id: int, slack_user_id: str) -> Member | None:
        row = await self._session.scalar(
            select(MemberRow).where(MemberRow.household_id == household_id, MemberRow.slack_user_id == slack_user_id)
        )
        return None if row is None else to_member(row)

    async def count_active_admins(self, household_id: int) -> int:
        count = await self._session.scalar(
            select(func.count())
            .select_from(MemberRow)
            .where(MemberRow.household_id == household_id, MemberRow.active.is_(True), MemberRow.role == "admin")
        )
        return int(count or 0)

    async def add(
        self,
        *,
        household_id: int,
        display_name: str,
        email: str,
        role: Role,
        capabilities: Capabilities,
        now: datetime,
    ) -> Member:
        row = MemberRow(
            household_id=household_id,
            display_name=display_name,
            email=email,
            role=role.value,
            can_cook=capabilities.can_cook,
            can_pickup=capabilities.can_pickup,
            can_order=capabilities.can_order,
            mute_dm_reminders=False,
            feedback_reminder=False,
            fun_mode=True,
            fun_seen_award=0,
            color_mode=ColorMode.AUTO.value,
            active=True,
            created_at=now,
            updated_at=now,
        )
        self._session.add(row)
        await self._session.flush()
        return to_member(row)

    async def add_guest(
        self,
        *,
        household_id: int,
        display_name: str,
        dietary_needs: frozenset[int],
        now: datetime,
        slack_user_id: str | None = None,
        slack_guest_account: bool = False,
    ) -> Member:
        """A guest (#38): no email, no capabilities, and a Slack user only if they have one."""
        row = MemberRow(
            household_id=household_id,
            display_name=display_name,
            email=None,
            slack_user_id=slack_user_id,
            role=Role.GUEST.value,
            can_cook=False,
            can_pickup=False,
            can_order=False,
            mute_dm_reminders=False,
            feedback_reminder=False,
            fun_mode=True,
            fun_seen_award=0,
            color_mode=ColorMode.AUTO.value,
            active=True,
            dietary_needs=sorted(dietary_needs),
            join_refused=False,
            slack_guest_account=slack_guest_account,
            created_at=now,
            updated_at=now,
        )
        self._session.add(row)
        await self._session.flush()
        return to_member(row)

    async def raise_fun_seen_award(self, household_id: int, member_id: int, award_id: int, now: datetime) -> bool:
        """Move the member's den badge marker (#153) up to ``award_id``, never down, in one
        statement, so two devices racing can't move it back. Whether it moved."""
        result = await self._session.execute(
            update(MemberRow)
            .where(
                MemberRow.household_id == household_id,
                MemberRow.id == member_id,
                MemberRow.fun_seen_award < award_id,
            )
            .values(fun_seen_award=award_id, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        return bool(getattr(result, "rowcount", 0))

    async def update(self, household_id: int, member_id: int, now: datetime, **values: Any) -> Member:
        row = await self._row(household_id, member_id)
        if row is None:
            raise LookupError(member_id)
        for name, value in values.items():
            if isinstance(value, frozenset):
                value = sorted(value)  # dietary needs, stored as a JSON list
            setattr(row, name, value.value if isinstance(value, StrEnum) else value)  # Role, ColorMode
        row.updated_at = now
        await self._session.flush()
        return to_member(row)


class SessionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(
        self,
        *,
        token_hash: str,
        member: Member,
        now: datetime,
        expires_at: datetime,
        device: str = UNKNOWN_DEVICE,
    ) -> None:
        """Add a session with a new random public ID, never derived from the token."""
        self._session.add(
            SessionRow(
                id=token_hash,
                household_id=member.household_id,
                member_id=member.id,
                created_at=now,
                expires_at=expires_at,
                last_seen=now,
                public_id=new_public_id(),
                device=device,
            )
        )
        await self._session.flush()

    async def for_member(self, household_id: int, member_id: int, now: datetime) -> list[DeviceSession]:
        """The member's unexpired sessions, the most recently seen first."""
        result = await self._session.scalars(
            select(SessionRow)
            .where(
                SessionRow.household_id == household_id,
                SessionRow.member_id == member_id,
                SessionRow.expires_at > now,
            )
            .order_by(SessionRow.last_seen.desc(), SessionRow.created_at.desc(), SessionRow.public_id)
        )
        return [
            DeviceSession(
                public_id=row.public_id,
                device=row.device,
                token_hash=row.id,
                created_at=row.created_at,
                last_seen=row.last_seen,
            )
            for row in result
        ]

    async def delete_device(self, household_id: int, member_id: int, public_id: str) -> str | None:
        """Delete the member's session named ``public_id``. Returns its token hash, or None if the
        member has no such session."""
        result = await self._session.execute(
            delete(SessionRow)
            .where(
                SessionRow.household_id == household_id,
                SessionRow.member_id == member_id,
                SessionRow.public_id == public_id,
            )
            .returning(SessionRow.id)
        )
        token_hash = result.scalar_one_or_none()
        return None if token_hash is None else str(token_hash)

    async def get(self, token_hash: str) -> StoredSession | None:
        result = await self._session.execute(
            select(SessionRow, MemberRow, HouseholdRow)
            .join(MemberRow, MemberRow.id == SessionRow.member_id)
            .join(HouseholdRow, HouseholdRow.id == SessionRow.household_id)
            .where(SessionRow.id == token_hash)
        )
        found = result.first()
        if found is None:
            return None
        session_row, member_row, household_row = found
        return StoredSession(
            token_hash=session_row.id,
            member=to_member(member_row),
            household=_household(household_row),
            expires_at=session_row.expires_at,
            last_seen=session_row.last_seen,
        )

    async def touch(self, token_hash: str, *, now: datetime, expires_at: datetime) -> None:
        await self._session.execute(
            update(SessionRow).where(SessionRow.id == token_hash).values(last_seen=now, expires_at=expires_at)
        )

    async def delete(self, token_hash: str) -> None:
        await self._session.execute(delete(SessionRow).where(SessionRow.id == token_hash))

    async def delete_for_member(self, member_id: int) -> int:
        """Delete every session of the member. Returns how many there were."""
        result = await self._session.execute(delete(SessionRow).where(SessionRow.member_id == member_id))
        return int(getattr(result, "rowcount", 0) or 0)

    async def delete_expired(self, now: datetime) -> int:
        result = await self._session.execute(delete(SessionRow).where(SessionRow.expires_at <= now))
        return int(getattr(result, "rowcount", 0) or 0)


class AuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record(
        self,
        *,
        household_id: int,
        actor_member_id: int | None,
        action: str,
        target: str | None,
        payload: dict[str, Any],
        now: datetime,
    ) -> None:
        self._session.add(
            AuditRow(
                household_id=household_id,
                actor_member_id=actor_member_id,
                action=action,
                target=target,
                payload=payload,
                created_at=now,
            )
        )
        await self._session.flush()

    async def has_recent(self, household_id: int, action: str, since: datetime, **payload: str | None) -> bool:
        """Whether an audit row with ``action`` since ``since`` has every ``payload`` field (text, or None for
        missing or null) equal. The database filters, so the cost doesn't grow with the rows in that hour."""
        conditions = [
            AuditRow.payload[key].as_string().is_(None) if value is None else AuditRow.payload[key].as_string() == value
            for key, value in payload.items()
        ]
        found = await self._session.scalar(
            select(AuditRow.id)
            .where(
                AuditRow.household_id == household_id,
                AuditRow.created_at >= since,
                AuditRow.action == action,
                *conditions,
            )
            .limit(1)
        )
        return found is not None

    async def delete_older(self, action: str, before: datetime) -> int:
        """Delete the rows with exactly this ``action`` made before ``before``; returns how many."""
        result = await self._session.execute(
            delete(AuditRow).where(AuditRow.action == action, AuditRow.created_at < before)
        )
        return int(getattr(result, "rowcount", 0) or 0)

    async def delete_action(self, household_id: int, action: str) -> int:
        """Delete every row of the household with exactly this ``action``, for ``scrub-test``;
        returns how many."""
        result = await self._session.execute(
            delete(AuditRow).where(AuditRow.household_id == household_id, AuditRow.action == action)
        )
        return int(getattr(result, "rowcount", 0) or 0)

    async def redact(self, household_id: int, prefixes: tuple[str, ...], payload: dict[str, Any]) -> int:
        """Replace the payload of every audit row whose action starts with one of ``prefixes``,
        and a target naming a Slack user, for ``scrub-test``. Returns how many changed."""
        rows = list(
            await self._session.scalars(
                select(AuditRow).where(
                    AuditRow.household_id == household_id,
                    or_(*(AuditRow.action.startswith(prefix) for prefix in prefixes)),
                )
            )
        )
        changed = 0
        for row in rows:
            target = "slack:redacted" if (row.target or "").startswith("slack:") else row.target
            if row.payload != payload or row.target != target:
                row.payload, row.target = dict(payload), target
                changed += 1
        await self._session.flush()
        return changed

    async def redact_about(
        self, household_id: int, actions: tuple[str, ...], targets: set[str], payload: dict[str, Any]
    ) -> int:
        """Replace the payload of every audit row with one of ``actions`` about one of
        ``targets``, for ``scrub-test``. Returns how many changed."""
        if not targets:
            return 0
        rows = await self._session.scalars(
            select(AuditRow).where(
                AuditRow.household_id == household_id,
                AuditRow.action.in_(actions),
                AuditRow.target.in_(sorted(targets)),
            )
        )
        changed = 0
        for row in rows:
            if row.payload != payload:
                row.payload = dict(payload)
                changed += 1
        await self._session.flush()
        return changed

    async def recent(self, household_id: int, limit: int) -> list[AuditEntry]:
        """The household's newest ``limit`` rows, newest first, without their payloads. The
        ``(household_id, created_at)`` index orders them, so the cost doesn't grow with the table."""
        found = await self._session.execute(
            select(AuditRow.id, AuditRow.actor_member_id, AuditRow.action, AuditRow.target, AuditRow.created_at)
            .where(AuditRow.household_id == household_id)
            .order_by(AuditRow.created_at.desc(), AuditRow.id.desc())
            .limit(limit)
        )
        return [AuditEntry(*row) for row in found]

    async def latest(self, household_id: int, target: str) -> tuple[str, dict[str, Any]] | None:
        """The newest audit row about ``target``, as (action, payload), or None."""
        row = await self._session.scalar(
            select(AuditRow)
            .where(AuditRow.household_id == household_id, AuditRow.target == target)
            .order_by(AuditRow.id.desc())
            .limit(1)
        )
        return None if row is None else (row.action, dict(row.payload))
