# SPDX-License-Identifier: AGPL-3.0-or-later
"""Contribution and badge data access (FR-38, FR-39). Inserts ignore a duplicate instead of
failing, so recording the same call twice, or two at once, is safe and says how many rows were new."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from dinnerbell.db.models import BadgeAwardRow, ContributionRow
from dinnerbell.domain.badges import Announcement, Award, BadgeKey, Tier
from dinnerbell.domain.contributions import Credit, Kind


class ContributionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(
        self,
        household_id: int,
        credits: Iterable[Credit],
        *,
        day: date,
        now: datetime,
        event_id: int | None = None,
        meal_id: int | None = None,
    ) -> list[Credit]:
        """Record ``credits`` for one call or one meal; return the ones that were new."""
        added: list[Credit] = []
        for credit in credits:
            statement = (
                insert(ContributionRow)
                .values(
                    household_id=household_id,
                    member_id=credit.member_id,
                    kind=credit.kind.value,
                    day=day,
                    event_id=event_id,
                    meal_id=meal_id,
                    item_id=credit.item_id,
                    created_at=now,
                )
                .on_conflict_do_nothing()
            )
            if (await self._session.execute(statement)).rowcount:  # type: ignore[attr-defined]
                added.append(credit)
        return added

    async def counted(self, household_id: int, event_id: int) -> bool:
        """Whether the call has any counts: false for one that hasn't been counted, which
        ``ensure_backfilled`` counts on the next start."""
        found = await self._session.scalar(
            select(ContributionRow.id)
            .where(ContributionRow.household_id == household_id, ContributionRow.event_id == event_id)
            .limit(1)
        )
        return found is not None

    async def credited(self, household_id: int, event_id: int, kind: Kind) -> set[int]:
        """Who has ``kind`` counted for the call."""
        rows = await self._session.scalars(
            select(ContributionRow.member_id).where(
                ContributionRow.household_id == household_id,
                ContributionRow.event_id == event_id,
                ContributionRow.kind == kind.value,
            )
        )
        return set(rows)

    async def item_credits(self, household_id: int, event_id: int) -> list[tuple[int, int]]:
        """The call's ``added_item`` counts: who, and for which item."""
        rows = await self._session.execute(
            select(ContributionRow.member_id, ContributionRow.item_id).where(
                ContributionRow.household_id == household_id,
                ContributionRow.event_id == event_id,
                ContributionRow.kind == Kind.ADDED_ITEM.value,
            )
        )
        return [(member_id, item_id) for member_id, item_id in rows if item_id is not None]

    async def move_item_credit(self, household_id: int, item_id: int, event_id: int, day: date) -> None:
        """Hang the item's ``added_item`` count on another call that chose it, keeping the count, for
        a correction of the place that takes it off the call it was on (#220)."""
        await self._session.execute(
            update(ContributionRow)
            .where(
                ContributionRow.household_id == household_id,
                ContributionRow.kind == Kind.ADDED_ITEM.value,
                ContributionRow.item_id == item_id,
            )
            .values(event_id=event_id, day=day)
        )

    async def remove(self, household_id: int, event_id: int, kind: Kind, member_ids: Iterable[int]) -> int:
        """Delete the call's ``kind`` counts for ``member_ids``, for a correction after the meal
        (#162). Returns how many rows."""
        result = await self._session.execute(
            delete(ContributionRow).where(
                ContributionRow.household_id == household_id,
                ContributionRow.event_id == event_id,
                ContributionRow.kind == kind.value,
                ContributionRow.member_id.in_(list(member_ids)),
            )
        )
        return int(result.rowcount)  # type: ignore[attr-defined]

    async def on_event(self, household_id: int, event_id: int) -> dict[Kind, list[int]]:
        """The call's counts: who has each kind, by member ID."""
        rows = await self._session.execute(
            select(ContributionRow.kind, ContributionRow.member_id)
            .where(ContributionRow.household_id == household_id, ContributionRow.event_id == event_id)
            .order_by(ContributionRow.kind, ContributionRow.member_id)
        )
        found: dict[Kind, list[int]] = {}
        for kind, member_id in rows:
            found.setdefault(Kind(kind), []).append(member_id)
        return found

    async def feedback_on(self, household_id: int, meal_id: int) -> list[int]:
        """Who has ``gave_feedback`` counted for the meal."""
        rows = await self._session.scalars(
            select(ContributionRow.member_id)
            .where(
                ContributionRow.household_id == household_id,
                ContributionRow.kind == Kind.GAVE_FEEDBACK.value,
                ContributionRow.meal_id == meal_id,
            )
            .order_by(ContributionRow.member_id)
        )
        return list(rows)

    async def remove_feedback(self, household_id: int, meal_id: int, member_ids: Iterable[int]) -> int:
        """Delete ``member_ids``' ``gave_feedback`` counts for the meal, for feedback an edit of
        the meal deleted. Returns how many rows."""
        result = await self._session.execute(
            delete(ContributionRow).where(
                ContributionRow.household_id == household_id,
                ContributionRow.kind == Kind.GAVE_FEEDBACK.value,
                ContributionRow.meal_id == meal_id,
                ContributionRow.member_id.in_(list(member_ids)),
            )
        )
        return int(result.rowcount)  # type: ignore[attr-defined]

    async def remove_meal(self, household_id: int, event_id: int | None, meal_id: int) -> int:
        """Delete every count the call and its meal hold, for a meal deleted from History. Returns
        how many rows."""
        source = ContributionRow.meal_id == meal_id
        if event_id is not None:
            source = source | (ContributionRow.event_id == event_id)
        result = await self._session.execute(
            delete(ContributionRow).where(ContributionRow.household_id == household_id, source)
        )
        return int(result.rowcount)  # type: ignore[attr-defined]

    async def counts(self, household_id: int, member_id: int) -> dict[Kind, int]:
        rows = await self._session.execute(
            select(ContributionRow.kind, func.count())
            .where(ContributionRow.household_id == household_id, ContributionRow.member_id == member_id)
            .group_by(ContributionRow.kind)
        )
        return {Kind(kind): n for kind, n in rows}

    async def days(self, household_id: int, member_id: int, kinds: Iterable[Kind]) -> set[date]:
        rows = await self._session.scalars(
            select(ContributionRow.day)
            .where(
                ContributionRow.household_id == household_id,
                ContributionRow.member_id == member_id,
                ContributionRow.kind.in_([k.value for k in kinds]),
            )
            .distinct()
        )
        return set(rows)

    async def totals(self, household_id: int) -> dict[Kind, int]:
        """Each kind counted across the household. Nobody's own count is in it."""
        rows = await self._session.execute(
            select(ContributionRow.kind, func.count())
            .where(ContributionRow.household_id == household_id)
            .group_by(ContributionRow.kind)
        )
        return {Kind(kind): n for kind, n in rows}

    async def between(
        self, household_id: int, start: date, end: date, kinds: Iterable[Kind]
    ) -> dict[tuple[int, Kind], int]:
        """Each member's count of each of ``kinds`` on days from ``start`` up to, not including,
        ``end``, for the monthly recap."""
        rows = await self._session.execute(
            select(ContributionRow.member_id, ContributionRow.kind, func.count())
            .where(
                ContributionRow.household_id == household_id,
                ContributionRow.kind.in_([k.value for k in kinds]),
                ContributionRow.day >= start,
                ContributionRow.day < end,
            )
            .group_by(ContributionRow.member_id, ContributionRow.kind)
        )
        return {(member_id, Kind(kind)): n for member_id, kind, n in rows}

    async def gave_feedback(self, household_id: int, member_id: int, meal_id: int) -> bool:
        """Whether the member's feedback on ``meal_id`` has counted already, so saving it again
        counts nothing new (``contributions.record_feedback``)."""
        found = await self._session.scalar(
            select(ContributionRow.id)
            .where(
                ContributionRow.household_id == household_id,
                ContributionRow.member_id == member_id,
                ContributionRow.kind == Kind.GAVE_FEEDBACK.value,
                ContributionRow.meal_id == meal_id,
            )
            .limit(1)
        )
        return found is not None

    async def clear_feedback(self, household_id: int) -> int:
        """Delete the household's ``gave_feedback`` counts, for ``scrub-test``: they say who gave
        feedback, as the feedback rows do. Returns how many rows."""
        result = await self._session.execute(
            delete(ContributionRow).where(
                ContributionRow.household_id == household_id, ContributionRow.kind == Kind.GAVE_FEEDBACK.value
            )
        )
        return int(result.rowcount)  # type: ignore[attr-defined]

    async def members(self, household_id: int) -> list[int]:
        """Everyone with at least one contribution."""
        rows = await self._session.scalars(
            select(ContributionRow.member_id).where(ContributionRow.household_id == household_id).distinct()
        )
        return sorted(rows)


def _award(row: BadgeAwardRow) -> Award:
    return Award(
        id=row.id,
        household_id=row.household_id,
        member_id=row.member_id,
        badge=BadgeKey(row.badge_key),
        tier=Tier(row.tier),
        awarded_at=row.awarded_at,
        announcement=Announcement(row.announcement),
        announced_at=row.announced_at,
        event_id=row.event_id,
    )


class BadgeRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(
        self,
        household_id: int,
        member_id: int,
        badge: BadgeKey,
        tier: Tier,
        *,
        now: datetime,
        announcement: Announcement,
        event_id: int | None = None,
    ) -> Award | None:
        """Record the award; None when the member already had it, which is how it stays once."""
        statement = (
            insert(BadgeAwardRow)
            .values(
                household_id=household_id,
                member_id=member_id,
                badge_key=badge.value,
                tier=tier.value,
                event_id=event_id,
                awarded_at=now,
                announcement=announcement.value,
            )
            .on_conflict_do_nothing()
            .returning(BadgeAwardRow.id)
        )
        award_id = (await self._session.execute(statement)).scalar_one_or_none()
        if award_id is None:
            return None
        return Award(award_id, household_id, member_id, badge, tier, now, announcement, None, event_id)

    async def revoke(self, household_id: int, member_id: int, badge: BadgeKey, tier: Tier) -> Award | None:
        """Delete the member's award of ``badge`` at ``tier``, and return it; None when they don't
        hold it. A pending award goes before it's announced, so its post is never sent."""
        row = await self._session.scalar(
            select(BadgeAwardRow).where(
                BadgeAwardRow.household_id == household_id,
                BadgeAwardRow.member_id == member_id,
                BadgeAwardRow.badge_key == badge.value,
                BadgeAwardRow.tier == tier.value,
            )
        )
        if row is None:
            return None
        award = _award(row)
        await self._session.execute(delete(BadgeAwardRow).where(BadgeAwardRow.id == row.id))
        return award

    async def clear(self, household_id: int, badges: Iterable[BadgeKey]) -> int:
        """Delete the household's awards of ``badges``, for ``scrub-test``. Returns how many rows."""
        result = await self._session.execute(
            delete(BadgeAwardRow).where(
                BadgeAwardRow.household_id == household_id, BadgeAwardRow.badge_key.in_([b.value for b in badges])
            )
        )
        return int(result.rowcount)  # type: ignore[attr-defined]

    async def for_member(self, household_id: int, member_id: int) -> list[Award]:
        rows = await self._session.scalars(
            select(BadgeAwardRow)
            .where(BadgeAwardRow.household_id == household_id, BadgeAwardRow.member_id == member_id)
            .order_by(BadgeAwardRow.awarded_at, BadgeAwardRow.id)
        )
        return [_award(r) for r in rows]

    async def recent(self, household_id: int, limit: int, *, hide: Iterable[int] = ()) -> list[Award]:
        """The newest awards in the household, newest first, leaving out ``hide``'s. Quiet awards
        (``skipped``: the backfill, a lowered threshold) are not news, so they are left out."""
        rows = await self._session.scalars(
            select(BadgeAwardRow)
            .where(
                BadgeAwardRow.household_id == household_id,
                BadgeAwardRow.announcement != Announcement.SKIPPED.value,
                BadgeAwardRow.member_id.not_in(list(hide)),
            )
            .order_by(BadgeAwardRow.awarded_at.desc(), BadgeAwardRow.id.desc())
            .limit(limit)
        )
        return [_award(r) for r in rows]

    async def earned_between(self, household_id: int, start: datetime, end: datetime) -> list[Award]:
        """Awards made from ``start`` up to, not including, ``end`` that the household hears about:
        not the quiet ones (``skipped``). Oldest first."""
        rows = await self._session.scalars(
            select(BadgeAwardRow)
            .where(
                BadgeAwardRow.household_id == household_id,
                BadgeAwardRow.awarded_at >= start,
                BadgeAwardRow.awarded_at < end,
                BadgeAwardRow.announcement != Announcement.SKIPPED.value,
            )
            .order_by(BadgeAwardRow.awarded_at, BadgeAwardRow.id)
        )
        return [_award(r) for r in rows]

    async def count(self, household_id: int) -> int:
        n = await self._session.scalar(
            select(func.count()).select_from(BadgeAwardRow).where(BadgeAwardRow.household_id == household_id)
        )
        return int(n or 0)

    async def pending(self, household_id: int) -> list[Award]:
        """Awards the channel hasn't been told about, oldest first."""
        rows = await self._session.scalars(
            select(BadgeAwardRow)
            .where(
                BadgeAwardRow.household_id == household_id,
                BadgeAwardRow.announcement == Announcement.PENDING.value,
            )
            .order_by(BadgeAwardRow.awarded_at, BadgeAwardRow.id)
        )
        return [_award(r) for r in rows]

    async def mark_announced(self, household_id: int, award_ids: Iterable[int], now: datetime) -> int:
        """Mark pending awards announced; those already announced or skipped stay as they are,
        so a post that is retried or runs twice announces each badge once."""
        result = await self._session.execute(
            update(BadgeAwardRow)
            .where(
                BadgeAwardRow.household_id == household_id,
                BadgeAwardRow.id.in_(list(award_ids)),
                BadgeAwardRow.announcement == Announcement.PENDING.value,
            )
            .values(announcement=Announcement.ANNOUNCED.value, announced_at=now)
        )
        return int(result.rowcount)  # type: ignore[attr-defined]

    async def mark_skipped(self, household_id: int, award_ids: Iterable[int]) -> int:
        """Mark pending awards skipped: the channel will never be told. Those already announced
        or skipped stay as they are."""
        result = await self._session.execute(
            update(BadgeAwardRow)
            .where(
                BadgeAwardRow.household_id == household_id,
                BadgeAwardRow.id.in_(list(award_ids)),
                BadgeAwardRow.announcement == Announcement.PENDING.value,
            )
            .values(announcement=Announcement.SKIPPED.value)
        )
        return int(result.rowcount)  # type: ignore[attr-defined]

    async def skip_all_pending(self, household_id: int) -> int:
        """Mark every pending award skipped, for ``scrub-test``: a copy of production must not
        announce what production hadn't yet. Returns how many."""
        result = await self._session.execute(
            update(BadgeAwardRow)
            .where(
                BadgeAwardRow.household_id == household_id,
                BadgeAwardRow.announcement == Announcement.PENDING.value,
            )
            .values(announcement=Announcement.SKIPPED.value)
        )
        return int(result.rowcount)  # type: ignore[attr-defined]
