# SPDX-License-Identifier: AGPL-3.0-or-later
"""Logging meals and reading history (FR-30, FR-32, spec 5.6).

Any member logs a meal. Members edit and delete the meals they logged; the admin can change
any. Each log snapshots the item's cuisine tags and the participants, so later catalog or
member edits don't rewrite history. Editing a meal's item drops its feedback, and taking someone
off a meal drops theirs, since it was about a meal they no longer ate.

A call's meal keeps its place here: ``coordinator.correct_place`` is the one way to change it, since
the call, its messages, its counts, and its feedback all follow (#224). An edit or delete from a
form that showed the meal as it no longer is gets refused, so it can't put back what someone else
just changed.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from dinnerbell.db.catalog import CatalogRepository
from dinnerbell.db.engine import write_transaction
from dinnerbell.db.events import EventRepository
from dinnerbell.db.feedback import FeedbackRepository
from dinnerbell.db.meals import MealLogRepository
from dinnerbell.db.repositories import MemberRepository
from dinnerbell.domain.catalog import CatalogItem, TagKind
from dinnerbell.domain.events import Event, EventRuleViolation, check_can_correct_place
from dinnerbell.domain.meals import (
    CALL_PLACE_FIXED,
    MEAL_CHANGED,
    InvalidMeal,
    MealInput,
    MealLog,
    MemberRef,
    StaleMeal,
    TagRef,
    by_week,
    can_change,
    check_meal,
)
from dinnerbell.domain.members import Member
from dinnerbell.domain.pages import Page, page_of
from dinnerbell.services import contributions
from dinnerbell.services.common import audit, require_member
from dinnerbell.services.errors import Forbidden, NotFound

Expect = Callable[[], Awaitable[None]]
ONLY_YOURS = "You can change only meals you logged. Ask the admin to fix this one."

MEALS_PER_PAGE = 20
"""History's page size: a few weeks of dinners, short enough to scroll on a phone."""


@dataclass(frozen=True, slots=True)
class History:
    """One page of the meal log, grouped by week. A week can run on to the next page."""

    weeks: list[tuple[date, list[MealLog]]]
    page: Page


@dataclass(frozen=True, slots=True)
class LogForm:
    """What a form for logging a meal starts with: today in the household, the active catalog,
    and who can be ticked as having eaten."""

    today: date
    member_id: int
    items: tuple[CatalogItem, ...]
    people: tuple[MemberRef, ...]


@dataclass(frozen=True, slots=True)
class CallPlace:
    """A meal whose place belongs to its call (#224), for the form that shows it read-only.
    ``can_correct`` says the person looking can correct it from the call's page."""

    event_id: int
    can_correct: bool


async def log_form(db: AsyncSession, actor: Member, *, today: date) -> LogForm:
    require_member(actor)
    items = sorted((i for i in await CatalogRepository(db).items(actor.household_id) if i.active), key=lambda i: i.key)
    return LogForm(today, actor.id, tuple(items), tuple(await participant_choices(db, actor)))


async def get_meal(db: AsyncSession, actor: Member, meal_id: int) -> MealLog:
    require_member(actor)
    meal = await MealLogRepository(db).get(actor.household_id, meal_id)
    if meal is None:
        raise NotFound("No such meal.")
    return meal


async def participant_choices(db: AsyncSession, actor: Member, meal: MealLog | None = None) -> list[MemberRef]:
    """Who can be ticked as having eaten: active members, plus, when editing, everyone already
    on the meal, under the name they had then. Without the second group, editing a meal would
    silently drop a member who has since been deactivated."""
    require_member(actor)
    return sorted(
        (MemberRef(i, name) for i, name in (await _eligible(db, actor, meal)).items()), key=lambda m: m.name.casefold()
    )


async def _eligible(db: AsyncSession, actor: Member, meal: MealLog | None) -> dict[int, str]:
    kept = {ref.id: ref.name for ref in meal.participants} if meal is not None else {}
    # Members only: a guest (#38) is on a meal only from a call they were invited to.
    active = {m.id: m.display_name for m in await MemberRepository(db).list(actor.household_id) if m.is_member}
    return kept | active  # active members appear under their current name


async def _snapshots(
    db: AsyncSession, actor: Member, data: MealInput, today: date, editing: MealLog | None = None
) -> tuple[tuple[TagRef, ...], tuple[MemberRef, ...]]:
    catalog = CatalogRepository(db)
    item = await catalog.item(actor.household_id, data.item_id)
    eligible = await _eligible(db, actor, editing)
    check_meal(
        data,
        today=today,
        active_member_ids=eligible,
        item_exists=item is not None,
        original_day=editing.day if editing is not None else None,
    )
    tag_ids = item.tag_ids if item is not None else frozenset()
    cuisines = tuple(
        TagRef(tag.id, tag.name)
        for tag in await catalog.tags(actor.household_id)
        if tag.id in tag_ids and tag.kind is TagKind.CUISINE
    )
    participants = tuple(
        MemberRef(i, name)
        for i, name in sorted(eligible.items(), key=lambda pair: pair[1].casefold())
        if i in data.participant_ids
    )
    return cuisines, participants


def _payload(data: MealInput) -> dict[str, object]:
    return {
        "date": data.day.isoformat(),
        "slot": data.slot.value,
        "item_id": data.item_id,
        "participants": sorted(data.participant_ids),
    }


async def log_meal(db: AsyncSession, actor: Member, data: MealInput, *, today: date, now: datetime) -> MealLog:
    require_member(actor)
    cuisines, participants = await _snapshots(db, actor, data, today)
    meal_id = await MealLogRepository(db).add(
        household_id=actor.household_id,
        day=data.day,
        slot=data.slot,
        item_id=data.item_id,
        cuisines=cuisines,
        participants=participants,
        logged_by=actor.id,
        now=now,
    )
    await audit(db, actor.household_id, actor, "meal.logged", f"meal:{meal_id}", _payload(data), now)
    await db.commit()
    return await get_meal(db, actor, meal_id)


async def _changeable(db: AsyncSession, actor: Member, meal_id: int) -> MealLog:
    meal = await get_meal(db, actor, meal_id)
    if not can_change(actor, meal):
        raise Forbidden(ONLY_YOURS)
    return meal


def _check_shown(meal: MealLog, shown: str) -> None:
    """Refuse a form that showed ``meal`` as it no longer is. ``shown`` is its ``form_stamp``. A page
    from before the stamp (#224) sends none, and goes on as it did."""
    if shown and shown != meal.form_stamp:
        raise StaleMeal(MEAL_CHANGED)


async def _call_of(db: AsyncSession, meal: MealLog) -> Event | None:
    """The call that owns ``meal``'s place. None for a meal logged by hand, and for an offer's: an
    offer can't be corrected (``check_can_correct_place``), so its meal's item stays editable here,
    the only way to fix it."""
    if meal.event_id is None:
        return None
    event = await EventRepository(db).get(meal.household_id, meal.event_id)
    return None if event is None or event.is_offer else event


async def call_place(db: AsyncSession, actor: Member, meal: MealLog) -> CallPlace | None:
    """What the edit form says about a place it can't change: None when it can change it."""
    event = await _call_of(db, meal)
    if event is None:
        return None
    try:
        check_can_correct_place(event, actor)
    except EventRuleViolation:
        return CallPlace(event.id, can_correct=False)
    return CallPlace(event.id, can_correct=True)


async def update_meal(
    db: AsyncSession,
    actor: Member,
    meal_id: int,
    data: MealInput,
    *,
    today: date,
    now: datetime,
    shown: str = "",
    expect: Expect | None = None,
) -> MealLog:
    """Save an edit. ``shown`` is the ``form_stamp`` the form showed. It holds the write lock from
    reading the meal to saving, the one lock ``locked_event`` also takes first, so a correction of
    the place (#220) can't commit between the check and the write. ``expect`` runs first under
    the lock, and its writes commit with the edit or roll back with a refusal: the assistant's
    **Confirm** uses its draft there (#254)."""
    async with write_transaction(db):
        if expect is not None:
            await expect()
        existing = await _changeable(db, actor, meal_id)
        _check_shown(existing, shown)
        if data.item_id != existing.item_id and await _call_of(db, existing) is not None:
            raise InvalidMeal(CALL_PLACE_FIXED)
        cuisines, participants = await _snapshots(db, actor, data, today, editing=existing)
        await MealLogRepository(db).update(
            actor.household_id,
            meal_id,
            day=data.day,
            slot=data.slot,
            item_id=data.item_id,
            cuisines=cuisines,
            participants=participants,
            now=now,
        )
        # Feedback was about the meal as it was: a different item makes all of it wrong, and someone
        # taken off the meal didn't eat it. ``meal.updated`` audits only the number removed (FR-49);
        # whose counts went is in ``meal.contributions_recounted``.
        keep = None if data.item_id != existing.item_id else {p.id for p in participants}
        dropped = await FeedbackRepository(db).prune(actor.household_id, meal_id, keep)
        await contributions.take_back_feedback(db, actor, existing, keep, now=now)
        payload = _payload(data) | ({"feedback_removed": dropped} if dropped else {})
        await audit(db, actor.household_id, actor, "meal.updated", f"meal:{meal_id}", payload, now)
        await db.commit()
    return await get_meal(db, actor, meal_id)


async def delete_meal(
    db: AsyncSession, actor: Member, meal_id: int, *, now: datetime, shown: str = "", expect: Expect | None = None
) -> None:
    """Delete a meal. ``shown``, ``expect``, and the lock are as in ``update_meal``. Its feedback
    counts go with it, and so does every count of its call or offer, along with each badge tier
    their members no longer reach (``contributions.take_back_meal``)."""
    async with write_transaction(db):
        if expect is not None:
            await expect()
        meal = await _changeable(db, actor, meal_id)
        _check_shown(meal, shown)
        await contributions.take_back_meal(db, actor, meal, now=now)
        await MealLogRepository(db).delete(actor.household_id, meal_id)
        payload: dict[str, object] = {
            "date": meal.day.isoformat(),
            "slot": meal.slot.value,
            "item_id": meal.item_id,
            "logged_by": meal.logged_by,
        }
        await audit(db, actor.household_id, actor, "meal.deleted", f"meal:{meal_id}", payload, now)
        await db.commit()


async def history(db: AsyncSession, actor: Member, *, page: int = 1) -> History:
    """Meals by week, newest first, ``MEALS_PER_PAGE`` meals per page. Page numbers count from 1;
    one past either end shows the nearest page that exists."""
    require_member(actor)
    repo = MealLogRepository(db)
    shown = page_of(page, await repo.count(actor.household_id), MEALS_PER_PAGE)
    meals = await repo.newest(actor.household_id, offset=shown.offset, limit=shown.size)
    return History(weeks=by_week(meals), page=shown)


async def history_page_of(db: AsyncSession, actor: Member, meal: MealLog) -> int:
    """The History page that lists ``meal``, so a redirect after a change lands on it."""
    require_member(actor)
    return await MealLogRepository(db).newer_than(actor.household_id, meal) // MEALS_PER_PAGE + 1
