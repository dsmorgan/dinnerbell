# SPDX-License-Identifier: AGPL-3.0-or-later
"""The call lifecycle: open, remind, close responses and rank, decide, and mark done
(spec 5.1, 5.4, 7, 8).

The scheduler's tick calls ``tick`` every 30 seconds. ``tick`` opens each household's standing
calls once their time comes and asks every open event for the step it owes (``domain.events.
due_step``), applying steps until none is due. A restart or downtime past several deadlines is
caught up on the next tick, one transaction per step. Members' actions reuse ``decide`` (lock),
``finish`` (mark done), ``move_window`` (close now), and ``reopen`` (re-run and restart).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dinnerbell.db.catalog import CatalogRepository, ItemValues
from dinnerbell.db.engine import write_transaction
from dinnerbell.db.events import AssignmentRepository, EventRepository, ProposalRepository, ResponseRepository
from dinnerbell.db.meals import MealLogRepository, household_settings
from dinnerbell.db.repositories import HouseholdRepository, MemberRepository
from dinnerbell.domain import going_out as going_out_rules
from dinnerbell.domain import notifications as note
from dinnerbell.domain.catalog import DEFAULT_MEALS, CatalogItem, ItemKind, Mode
from dinnerbell.domain.events import (
    LAST_MINUTE,
    LEAD_ROLE,
    MAX_PROPOSALS,
    MIN_HEAD_COUNT,
    MODE_ROLES,
    WORK_ROLES,
    AssignmentRole,
    Coverage,
    EndReason,
    Event,
    EventRuleViolation,
    EventState,
    GoingOut,
    NamedRoles,
    Proposal,
    ProposalSource,
    ProposalTally,
    Step,
    TieHow,
    Window,
    assign_roles,
    call_ends_at,
    can_do,
    check_restart,
    check_run,
    check_window_change,
    clean_cancel_note,
    coordinator_candidates,
    counted_votes,
    decide_winner,
    decision_deadline,
    default_roles,
    drops_coordinating,
    head_count,
    lead_role,
    meal_time,
    needs_reminder,
    pick_coordinator,
    resolve_maybes,
    restarts_scheduled,
    roles_unclear,
    shifted_deadline,
    should_open_today,
    transition,
    voting_closes,
    way_unsettled,
)
from dinnerbell.domain.going_out import Nomination
from dinnerbell.domain.household import Household
from dinnerbell.domain.meals import MemberRef, Slot, TagRef
from dinnerbell.domain.members import Member
from dinnerbell.domain.offers import INSTEAD, replaces_call
from dinnerbell.domain.ranking import GroupPreferences, RankingSnapshot, RankItem, rank, ranking_seed
from dinnerbell.domain.schedule import (
    feedback_cap,
    proposal_count,
    roles_choice_minutes,
    slot_schedule,
    slot_schedules,
    temperature,
    weights,
)
from dinnerbell.services import activity, away, contributions, feedback, picks
from dinnerbell.services import call_context as cc
from dinnerbell.services.call_context import CallContext, load, locked_event, publish
from dinnerbell.services.common import audit, is_unique_violation
from dinnerbell.services.errors import NotFound
from dinnerbell.services.preferences import group_preferences, with_ratings
from dinnerbell.services.variety import household_today, last_eaten, variety_window

log = logging.getLogger(__name__)
MAX_STEPS = 10
"""More steps than any event can owe at once; a guard against a rule bug looping forever."""


class CallExists(EventRuleViolation):
    code = "call_exists"


class OfferedInstead(EventRuleViolation):
    """An offer to cook or go out stands in for that slot's call on that day (FR-5)."""

    code = "offered_instead"


async def replacing_offer(
    db: AsyncSession, household_id: int, slot: Slot, day: date, *, call_at: datetime | None = None
) -> Event | None:
    """The live offer, to cook or go out to eat, that replaces ``slot``'s call on ``day``, if there is one (FR-5):
    one for a time after the call opens, at ``call_at``, or else at the slot's call time that
    day (``replaces_call``)."""
    offers = await EventRepository(db).offers_for(household_id, slot, day)
    if not offers:
        return None
    if call_at is None:
        call_at = await slot_call_time(db, household_id, slot, day)
    return next((o for o in offers if replaces_call(o, call_at)), None)


async def slot_call_time(db: AsyncSession, household_id: int, slot: Slot, day: date) -> datetime:
    """When ``slot``'s call opens on ``day`` by the standing schedule, in UTC."""
    household = await HouseholdRepository(db).get(household_id)
    if household is None:  # pragma: no cover - events cascade with their household
        raise NotFound("No such household.")
    schedule = slot_schedules(await household_settings(db, household_id))[slot]
    return schedule.opens_at(day, ZoneInfo(household.timezone))


async def check_no_replacing_offer(db: AsyncSession, household_id: int, slot: Slot, day: date) -> None:
    """Refuse a call for ``slot`` on ``day`` while a live offer to cook or go out stands in for it (FR-5):
    starting one, starting a called-off one again, or an admin's re-run."""
    offer = await replacing_offer(db, household_id, slot, day)
    if offer is not None:
        offerer = await MemberRepository(db).get(household_id, offer.created_by) if offer.created_by else None
        who = offerer.display_name if offerer is not None else "Someone"
        doing = "going out for" if offer.decided_mode is Mode.DINE_IN else "cooking"
        raise OfferedInstead(
            f"{who} is {doing} {slot.value} that day, so there's no call. Join the offer instead, "
            "or ask them to call it off first."
        )


def _target(event: Event) -> str:
    return f"event:{event.id}"


# Opening ----------------------------------------------------------------------------------------


async def create_call(
    db: AsyncSession,
    household: Household,
    slot: Slot,
    day: date,
    *,
    opens_at: datetime,
    actor: Member | None,
    now: datetime,
    restart_any_time: bool = False,
) -> Event:
    """Add a call for ``slot`` on ``day`` and open it if its time has come. The caller commits.

    A member (``actor``) starting a call that was called off for that slot and day starts it
    again instead (``restart``, with ``restart_any_time`` as its ``any_time``). Raises
    CallExists if the household already has that call."""
    schedule = slot_schedule(await household_settings(db, household.id), slot)
    events = EventRepository(db)
    existing = await events.call_for(household.id, slot, day)
    if actor is not None and existing is None:  # ``restart`` checks a called-off one
        await check_no_replacing_offer(db, household.id, slot, day)
    if existing is not None:
        if existing.state is EventState.CANCELLED and actor is not None:
            return await restart(db, existing, actor=actor, now=now, any_time=restart_any_time)
        raise CallExists(f"There's already a {slot.value} call for that day.")
    try:
        event = await events.add(
            household_id=household.id,
            slot=slot,
            day=day,
            state=EventState.SCHEDULED,
            opens_at=opens_at,
            respond_deadline=opens_at + schedule.response_window,
            reminder_minutes=schedule.reminder_minutes,
            vote_minutes=schedule.vote_minutes,
            created_by=actor.id if actor else None,
            now=now,
        )
    except IntegrityError as exc:
        await db.rollback()
        if not is_unique_violation(exc):
            raise
        raise CallExists(f"There's already a {slot.value} call for that day.") from None
    if now >= opens_at:
        return await open_call(db, event, now, actor=actor)
    payload = {"slot": slot.value, "date": day.isoformat(), "opens_at": opens_at.isoformat()}
    await audit(db, household.id, actor, "event.scheduled", _target(event), payload, now)
    return event


async def open_call(db: AsyncSession, event: Event, now: datetime, *, actor: Member | None = None) -> Event:
    """Post ``event`` and open responses: the tick's ``Step.OPEN`` at the call's time, or a
    member posting it early (``calls.post_now``), whose payload keeps when it was due. Either
    way responses open now (``opens_at``), and the deadlines stay as scheduled."""
    early = event.opens_at if now < event.opens_at else None
    opened = replace(event, state=transition(event.state, EventState.COLLECTING), opens_at=min(event.opens_at, now))
    event = await EventRepository(db).save(opened, now)
    await away.apply_to_call(db, event, now)  # members away that day are out (FR-63)
    ctx = await load(db, event)
    await publish(db, ctx, cc.call_opened(ctx), *cc.guest_invitations(ctx), now=now)
    payload = {
        "slot": event.slot.value,
        "date": event.day.isoformat(),
        "respond_by": event.respond_deadline.isoformat(),
    }
    if early is not None:
        payload["scheduled_for"] = early.isoformat()
    await audit(db, event.household_id, actor, "event.opened", _target(event), payload, now)
    return event


async def open_due_calls(db: AsyncSession, household: Household, now: datetime) -> list[Event]:
    """FR-2: post each enabled slot's standing call for today once its time has come
    (household time). Only today: a call is stale at midnight after its day, so opening
    yesterday's would post it only to expire it. The unique index on (household, slot, date)
    makes a double post impossible even if two ticks race.
    """
    opened: list[Event] = []
    for slot, schedule in slot_schedules(await household_settings(db, household.id)).items():
        # Check and create under the write lock, so an offer that replaces it, posted at the same moment
        # (``offers.post_offer`` takes it too) either sees the call or keeps it from opening.
        async with write_transaction(db):
            # The zone is read under the lock too, so a call never opens on a zone that
            # ``set-timezone`` changed since the tick began (#334).
            household = await HouseholdRepository(db).get(household.id) or household
            today = household_today(household, now)
            opens_at = schedule.opens_at(today, ZoneInfo(household.timezone))
            exists = await EventRepository(db).call_for(household.id, slot, today) is not None
            # An offer to cook or go out stands in for the call (FR-5). Called off before the response
            # deadline, it frees the slot, and the next tick posts the call after all.
            exists = exists or await replacing_offer(db, household.id, slot, today, call_at=opens_at) is not None
            due = should_open_today(
                enabled=schedule.enabled,
                opens_at=opens_at,
                respond_deadline=opens_at + schedule.response_window,
                now=now,
                exists=exists,
            )
            if not due:
                continue
            try:
                event = await create_call(db, household, slot, today, opens_at=opens_at, actor=None, now=now)
                activity.action(db, "opened", event, None, started=True)
                await db.commit()
                opened.append(event)
            except CallExists:
                await db.rollback()
    return opened


async def restart(
    db: AsyncSession, event: Event, *, actor: Member, run: int | None = None, now: datetime, any_time: bool = False
) -> Event:
    """FR-3 and FR-56: any member starts a called-off call again, as a fresh run of the same
    row (a slot has one call per date). They become its starter, and it starts with no
    coordinator. The re-run's too-late rule applies, unless ``any_time`` (a test instance, #60).
    ``run``, when given, is the run the actor saw (``check_run``). Takes the event's lock; the
    caller commits. Audited."""
    if not await EventRepository(db).lock(event.household_id, event.id, now):  # pragma: no cover - just read
        raise NotFound("No such call.")
    ctx = await load(db, event)  # re-read under the lock
    check_run(ctx.event, run)
    if ctx.event.state is not EventState.CANCELLED:
        raise CallExists(f"There's already a {event.slot.value} call for that day.")
    today = household_today(ctx.household, now)
    check_restart(ctx.event, today, now=now, too_late_after=ctx.too_late_for(today), any_time=any_time)
    await check_no_replacing_offer(db, event.household_id, event.slot, event.day)
    fresh = await reopen(db, ctx, today=today, now=now, started_by=actor)
    payload = {"from": EventState.CANCELLED.value, "run": fresh.run, "respond_by": fresh.respond_deadline.isoformat()}
    await audit(db, event.household_id, actor, "event.restarted", _target(event), payload, now)
    return fresh


async def reopen(
    db: AsyncSession, ctx: CallContext, *, today: date, now: datetime, started_by: Member | None = None
) -> Event:
    """Start ``ctx.event`` again with fresh windows from the current schedule: now, for today's
    call, or at the slot's call time for a later day (FR-3 timing). A later day's call that was
    posted early (``posted_before_its_day``) stays posted: it opens now, with that day's
    response deadline, as ``calls.post_now`` leaves it (issue #59). The caller holds the
    event's lock, checks ``check_rerun``, and audits.

    Responses stay; maybes the deadline turned out are maybes again. Proposals, votes, the
    decision, assignments, and who called it off are cleared. ``started_by``, when given (a
    member starting a called-off call again), becomes the starter, and the coordinator is
    cleared: whoever coordinated the call that was called off may not be around for this one.
    An admin re-run keeps both, except a guest who coordinated before guests stopped (#227): a
    call that ended then still names them. A guest taken off the call has no answer in the new run
    (#514), so nothing lists or mentions them; on the run they left, they stay Out. The run
    number goes up, so the channel posts a new call message and the reminder can go out once more.
    """
    event, household_id = ctx.event, ctx.event.household_id
    await ProposalRepository(db).clear(household_id, event.id)
    await AssignmentRepository(db).clear(household_id, event.id)
    invited = {guest.id for guest in ctx.guests}  # active ones: a removed guest keeps their invitation
    for answer in ctx.responses:
        if ctx.is_guest(answer.member_id) and answer.member_id not in invited:
            await ResponseRepository(db).delete(household_id, event.id, answer.member_id)
    await ResponseRepository(db).restore_maybes(household_id, event.id, now)
    schedule = ctx.schedule
    due = schedule.opens_at(event.day, ctx.zone) if event.day > today else now
    scheduled = restarts_scheduled(event, today, ctx.zone)
    opens_at = due if scheduled else now
    stays = started_by is None and event.coordinator_id is not None and not ctx.is_guest(event.coordinator_id)
    fresh = replace(
        event,
        state=transition(event.state, EventState.SCHEDULED if scheduled else EventState.COLLECTING),
        run=event.run + 1,
        created_by=started_by.id if started_by is not None else event.created_by,
        coordinator_id=event.coordinator_id if stays else None,
        opens_at=opens_at,
        respond_deadline=due + schedule.response_window,
        reminder_minutes=schedule.reminder_minutes,
        vote_minutes=schedule.vote_minutes,
        vote_deadline=None,
        reminder_sent_at=None,
        decided_item_id=None,
        decided_mode=None,
        meal_time=None,
        decided_at=None,
        end_reason=None,
        locked_by=None,
        ended_by=None,
        end_note=None,
        shuffles=0,
        shuffle_note=None,
        roles_due_at=None,
        tie_how=None,
        tie_by=None,
        going_out=None,
        going_out_due_at=None,
        going_out_by=None,
        going_out_tied=False,
    )
    fresh = await EventRepository(db).save(fresh, now)
    if not scheduled:  # a scheduled call is posted when the tick opens it
        await away.apply_to_call(db, fresh, now)  # away outs count in this run too (FR-63)
        opened = await load(db, fresh)
        await publish(db, opened, cc.call_opened(opened), *cc.guest_invitations(opened), now=now)
    return fresh


async def _open_scheduled(db: AsyncSession, event: Event, now: datetime) -> None:
    """The tick's ``Step.OPEN``. A call scheduled for a slot and day that a live offer now
    stands in for (FR-5) is called off quietly instead of posted next to it: it was never
    posted, so nobody is told. ``offers.post_offer`` replaces a scheduled call itself; this is
    the backstop for any other way one got scheduled. Audited as ``event.replaced_by_offer``."""
    offer = await replacing_offer(db, event.household_id, event.slot, event.day, call_at=event.opens_at)
    if offer is None:
        await open_call(db, event, now)
        return
    offerer = await MemberRepository(db).get(event.household_id, offer.created_by) if offer.created_by else None
    instead = INSTEAD[offer.decided_mode or Mode.COOK]
    note_text = clean_cancel_note(f"{offerer.display_name} {instead}") if offerer is not None else None
    ended = replace(
        event, state=transition(event.state, EventState.CANCELLED), ended_by=offer.created_by, end_note=note_text
    )
    await EventRepository(db).save(ended, now)
    payload = {"offer_id": offer.id, "from": event.state.value}
    await audit(db, event.household_id, None, "event.replaced_by_offer", _target(event), payload, now)


# Deadlines --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DeadlineMoved:
    """A deadline the coordinator or an admin moved, for the words that say so."""

    to: datetime
    during_tie: bool
    """Someone was choosing after a tie on going out (#57), so nobody was voting."""


async def move_window(
    db: AsyncSession, event: Event, window: Window, minutes: int | None, now: datetime
) -> tuple[datetime, datetime]:
    """Move the open ``window``'s deadline by ``minutes``, or to now when None, and update the
    messages that show it. Returns the old and new deadlines. The caller holds the event's
    lock, checks who may, audits, and calls ``advance`` after its commit, so a deadline moved
    into the past closes the window at once. Closing the response window now, by Close now or a
    shorter deadline that lands in the past, keeps the call's decision time for voting
    (``decision_deadline``), which ``_close_responses`` reads from ``vote_deadline``. A shorter
    deadline still ahead moves the decision time as much."""
    current = check_window_change(event, window)
    zone = (await load(db, event)).zone
    moved = shifted_deadline(current, minutes, now, latest=call_ends_at(event.day, zone))
    changes = {"respond_deadline": moved} if window is Window.RESPOND else {"vote_deadline": moved}
    if window is Window.RESPOND and moved <= now:  # closed now: the decision time stays (FR-56)
        changes["vote_deadline"] = decision_deadline(event)
    event = await EventRepository(db).save(replace(event, **changes), now)  # type: ignore[arg-type]
    ctx = await load(db, event)
    await publish(db, ctx, cc.call_updated(ctx), *([cc.proposals_updated(ctx)] if ctx.proposals else []), now=now)
    return current, moved


# Reminders --------------------------------------------------------------------------------------


async def _remind(db: AsyncSession, event: Event, now: datetime) -> None:
    """FR-11: one direct message to each active member who hasn't answered, once per call run."""
    ctx = await load(db, event)
    info = cc.event_info(ctx)
    # Members, and registered guests invited to the call (#38); guests' reminders have In and Out only.
    people = [*ctx.active_members, *(g for g in ctx.guests if g.is_registered_guest)]
    members = sorted(people, key=lambda m: m.display_name.casefold())
    nominated = bool(ctx.live_nominations)  # the reminder has I'll go out (#57)
    reminders = [
        note.ResponseReminder(info, ctx.person(m.id), m.is_guest, going_out=nominated and not m.is_guest)
        for m in members
        if needs_reminder(m, ctx.response_of(m.id))
    ]
    await publish(db, ctx, *reminders, now=now)
    await EventRepository(db).save(replace(event, reminder_sent_at=now), now)


# Closing responses ------------------------------------------------------------------------------


def rank_item(ctx: CallContext, item: CatalogItem) -> RankItem:
    return RankItem(
        id=item.id,
        name=item.name,
        modes=item.modes,
        tag_ids=item.tag_ids,
        cuisine_ids=frozenset(ctx.cuisine_ids(item.tag_ids)),
        cook_ids=item.cook_ids,
        meals=item.meals,
    )


def guest_needs(ctx: CallContext) -> frozenset[int]:
    """``CallContext.guest_needs``: what every pick must meet for the guests who might eat."""
    return ctx.guest_needs


def suggester_ids(ctx: CallContext) -> dict[int, tuple[int, ...]]:
    """Who suggested each catalog item for the call and counts for ranking (FR-28): members
    whose stances apply, each credited once, in the order they suggested it."""
    who = ctx.veto_people
    found: dict[int, dict[int, None]] = {}
    for suggestion in ctx.suggestions:
        if suggestion.item_id is not None and suggestion.member_id in who:
            found.setdefault(suggestion.item_id, {})[suggestion.member_id] = None
    return {item: tuple(by_member) for item, by_member in found.items()}


async def ranking_snapshot(
    db: AsyncSession,
    ctx: CallContext,
    group: GroupPreferences,
    *,
    taken: frozenset[int] = frozenset(),
    shuffle: int = 0,
) -> RankingSnapshot:
    """Spec section 7's inputs for this call, as of the call's date. ``taken`` holds the items
    that are picks already, which ranking leaves out (#77). The seed is this run's, so ranking
    the run again gives the same picks and a restart draws again (#78). ``shuffle`` is the
    coordinator's shuffle count (#87): each shuffle draws with the next seed.

    ``group`` is the ``group_preferences`` of ``ctx.veto_people``; ranking scores items with each
    of them's ratings added to their own scores, and shows the household's hints (FR-55)."""
    household_id, day = ctx.event.household_id, ctx.event.day
    window = await variety_window(db, household_id, day)
    who = ctx.veto_people
    return RankingSnapshot(
        items=tuple(rank_item(ctx, item) for item in ctx.items.values() if item.active),
        preferences=await with_ratings(db, household_id, who, group, day=day, cap=feedback_cap(ctx.settings)),
        coverage=ctx.coverage,
        weights=weights(ctx.settings),
        window_days=window.days,
        meal=ctx.event.slot.meal,
        guest_needs=guest_needs(ctx),
        default_modes=ctx.schedule.modes,
        recent_items={i.item_id: i.days_since for i in window.items},
        recent_cuisines={c.tag_id: c.days_since for c in window.cuisines},
        last_eaten_days={i: max((day - d).days, 0) for i, d in (await last_eaten(db, household_id)).items()},
        suggesters={i: tuple(ctx.name(m) for m in ids) for i, ids in suggester_ids(ctx).items()},
        member_names={m.id: m.display_name for m in ctx.members.values()},
        cuisine_names={t.id: t.name for t in ctx.tags.values()},
        limit=proposal_count(ctx.settings),
        taken=taken,
        temperature=temperature(ctx.settings),
        seed=ranking_seed(household_id, ctx.event.id, ctx.event.run, shuffle),
        hints=await feedback.hints_on(db, household_id, day),
    )


async def _close_responses(db: AsyncSession, event: Event, now: datetime) -> None:
    """The response deadline: rank with everyone who might eat, turn maybes out, then abandon
    (fewer than two, or nothing fits) or open voting and tell the maybes they can still join
    late. Picks that offers added while responses were open (FR-5) stay if they still fit, after
    the ranked ones; ranking leaves their places out and still proposes its usual number (#77).
    Before the deadline, because everyone answered (FR-56), the deadline moves to now first, as
    when the coordinator closes the window: voting opens at once, and still closes at the call's
    decision time (``voting_closes``). Maybes that closing early cut short get a counting vote
    if they join late (``resolve_maybes``). A coordinator who was still a maybe is out now
    (#154). Voting picks a member who's in to coordinate when nobody does by then (#179,
    ``pick_coordinator``).

    A call with a nomination counts who's in on time, at home against going out (#57,
    ``going_out.count``). More going out: the picks are places to go out to, decided at once
    when there's only one. More at home: the call goes on as usual. A tie keeps both sets while
    the coordinator or an admin chooses (``going_out.settle``)."""
    kept = decision_deadline(event)  # before the response deadline moves
    # Early: everyone answered, or Close now moved the deadline and kept the decision time.
    early = now < event.respond_deadline or event.vote_deadline is not None
    if now < event.respond_deadline:
        moved = {"window": Window.RESPOND.value, "from": event.respond_deadline.isoformat(), "to": now.isoformat()}
        event = await EventRepository(db).save(replace(event, respond_deadline=now), now)
        await audit(db, event.household_id, None, "event.everyone_answered", _target(event), moved, now)
    ctx = await load(db, event)
    vote_deadline = voting_closes(event, kept, ctx.zone)
    event = replace(event, vote_deadline=None)  # until voting opens, if it does
    group = await group_preferences(db, event.household_id, ctx.veto_people)
    nominations = ctx.live_nominations  # before maybes turn out: a nominator is in, never a maybe
    attached = await _keep_attached(db, ctx, group, now)
    taken = frozenset(p.item_id for p in attached if p.item_id is not None)
    snapshot = await ranking_snapshot(db, ctx, group, taken=taken)
    ranked = rank(snapshot)[: max(MAX_PROPOSALS - len(attached), 0)]  # FR-13: at most 10 picks in all
    resolved = resolve_maybes(ctx.responses, early=early)
    for response in resolved:
        await ResponseRepository(db).save(event.household_id, event.id, response, now)
        if drops_coordinating(event, response):  # a maybe coordinator is out now, so isn't one (#154)
            event = await cc.release_coordinator(db, event, None, why="maybe", now=now, update=False)
    if head_count(ctx.responses) < MIN_HEAD_COUNT:  # maybes never count toward the head count
        await abandon(db, event, EndReason.TOO_FEW, now)
        return
    if not nominations:  # I'll go out with nothing live to go to is at home, and hears so
        await cc.stay_home_unless_nominated(db, event, None, now, why="closed", answers_open=False)
    outing: GoingOut | None = None
    places: list[Proposal] = []
    if nominations:
        counted = going_out_rules.count((await load(db, event)).responses, ctx.members)  # maybes are out now
        places = await going_out_places(db, ctx, group, nominations, snapshot)
        outing = counted.outcome
        if outing is GoingOut.TIED and not ranked and not attached:
            outing = GoingOut.OUT  # nothing fits at home, so there's nothing to choose
        if outing is not GoingOut.HOME and not places:
            outing = GoingOut.NO_PLACE  # no place fits everyone, so the household stays in, and hears why
        tally = {"home": counted.home, "out": counted.out, "outcome": outing.value, "places": len(places)}
        await audit(db, event.household_id, None, "event.going_out_counted", _target(event), tally, now)
    if outing is GoingOut.OUT:
        for offered in attached:  # an offer's pick is for eating at home
            await _drop_pick(db, ctx, offered, now)
        attached, ranked = [], []
    elif not ranked and not attached:
        # Would anything have fit without the dietary needs? Then they're why nothing did.
        unmet = bool(snapshot.guest_needs) and bool(rank(replace(snapshot, guest_needs=frozenset())))
        await abandon(db, event, EndReason.NO_COVERAGE, now, needs_unmet=unmet, catalog_empty=not snapshot.items)
        return
    proposals = ProposalRepository(db)
    for position, offered in enumerate(attached, start=len(ranked) + 1):
        await proposals.set_rank(event.household_id, offered.id, position)  # after the ranked picks
    for position, choice in enumerate(ranked, start=1):
        await proposals.add(
            household_id=event.household_id,
            event_id=event.id,
            item_id=choice.item_id,
            mode=choice.mode,
            rank=position,
            score=choice.score,
            reasons=choice.reasons,
            source=ProposalSource.SYSTEM,
            now=now,
        )
    stored: list[Proposal] = []
    if outing in (GoingOut.OUT, GoingOut.TIED):
        first = len(ranked) + len(attached) + 1
        stored = [await _add_place(db, event, place, rank=n, now=now) for n, place in enumerate(places, start=first)]
    picked = pick_coordinator(event, ctx.responses, ctx.members)  # after the maybes are out (#179)
    coordinator = event.coordinator_id if picked is None else picked
    tied = outing is GoingOut.TIED
    meal = meal_time(ctx.responses, day=event.day, zone=ctx.zone, default=ctx.schedule.meal_time, not_before=now)
    wait = roles_choice_minutes(ctx.settings)
    voting = replace(
        event,
        state=transition(event.state, EventState.VOTING),
        vote_deadline=vote_deadline,
        coordinator_id=coordinator,
        going_out=outing,
        going_out_tied=tied,
        going_out_due_at=going_out_rules.choice_due(now, wait_minutes=wait, meal=meal, vote_deadline=vote_deadline)
        if tied
        else None,
    )
    voting = await EventRepository(db).save(voting, now)
    ctx = await load(db, voting)
    # Only now: their message offers I'm in (late), which a call that ended can't take (#149).
    info = cc.event_info(ctx)
    await publish(db, ctx, *(note.MaybeResolved(info, ctx.person(r.member_id)) for r in resolved), now=now)
    single = outing is GoingOut.OUT and len(stored) == 1
    if outing is GoingOut.NO_PLACE:
        await publish(db, ctx, *going_out_no_place(ctx), now=now)
    if tied:
        await publish(db, ctx, *going_out_to_choose(ctx, picked=picked is not None), now=now)
    elif not single:
        await publish(db, ctx, cc.proposals_ready(ctx), now=now)
    await publish(db, ctx, cc.call_updated(ctx), now=now)
    payload: dict[str, object] = {
        "proposals": [{"item_id": r.item_id, "mode": r.mode.value, "score": r.score} for r in ranked]
    }
    if outing is not None:
        payload["going_out"] = outing.value
    await audit(db, event.household_id, None, "event.voting", _target(event), payload, now)
    if picked is not None:
        await _coordinator_picked(db, ctx, picked, now, tell=not tied)  # a tie's message says both
    if single:  # one place in all: decided at once (#57)
        await decide(db, voting, now, locked=stored[0], only_place=True)


def going_out_to_choose(ctx: CallContext, *, picked: bool) -> list[note.Notification]:
    """The coordinator's message after a tie on going out (#57), or once they're given the call while
    it waits (#515), which also says so if Dinnerbell just ``picked`` them to coordinate. With
    nobody coordinating, none: any admin can still choose on the call's page, and the wait runs
    out to going out."""
    event = ctx.event
    member = ctx.members.get(event.coordinator_id) if event.coordinator_id is not None else None
    due = event.going_out_settles_at
    if member is None or not member.active or due is None:
        return []
    counted = going_out_rules.count(ctx.responses, ctx.members)
    each_way = max(counted.home, counted.out)  # someone deactivated since the tie leaves one side short
    return [note.GoingOutToChoose(cc.event_info(ctx), ctx.person(member.id), due, each_way, picked=picked)]


async def going_out_places(
    db: AsyncSession,
    ctx: CallContext,
    group: GroupPreferences,
    nominations: list[Nomination],
    snapshot: RankingSnapshot,
) -> list[Proposal]:
    """The places a household going out chooses among (#57), as unsaved proposals in dine-in
    mode: each nominated place that still fits everyone who might eat, as an added pick must
    (FR-13, FR-29), one per place, then, when anyone asked Dinnerbell to pick, ranked dine-in
    places drawn as section 7 draws (the same filters), at most ``MAX_PROPOSALS`` in all."""
    places: list[Proposal] = []
    seen: set[tuple[str, str]] = set()
    for nomination in nominations:
        if nomination.dinnerbell_picks:
            continue
        who = ctx.name(nomination.member_id)
        candidate = Proposal(
            0,
            ctx.event.id,
            Mode.DINE_IN,
            0,
            ProposalSource.MEMBER,
            item_id=nomination.item_id,
            free_text=nomination.free_text,
            free_cuisine_id=nomination.free_cuisine_id,
            reasons=(f"Nominated by {who}.",),
            proposed_by=nomination.member_id,
            mode_chosen=True,
        )
        checked = await as_catalog_item(db, ctx, candidate)
        where = picks.place(ctx, checked)
        if where in seen or misfit(ctx, checked, group) is not None:
            continue
        seen.add(where)
        places.append(candidate)
    if any(n.dinnerbell_picks for n in nominations):
        taken = frozenset(item.id for item in ctx.items.values() if (item.kind, item.key) in seen)
        drawn = rank(replace(snapshot, modes=(Mode.DINE_IN,), taken=taken))
        places += [
            Proposal(
                0,
                ctx.event.id,
                Mode.DINE_IN,
                0,
                ProposalSource.SYSTEM,
                item_id=choice.item_id,
                score=choice.score,
                reasons=choice.reasons,
            )
            for choice in drawn
        ]
    return places[:MAX_PROPOSALS]


async def _add_place(db: AsyncSession, event: Event, place: Proposal, *, rank: int, now: datetime) -> Proposal:
    return await ProposalRepository(db).add(
        household_id=event.household_id,
        event_id=event.id,
        item_id=place.item_id,
        free_text=place.free_text,
        free_cuisine_id=place.free_cuisine_id,
        mode=Mode.DINE_IN,
        rank=rank,
        score=place.score,
        reasons=place.reasons,
        source=place.source,
        proposed_by=place.proposed_by,
        mode_chosen=True,
        now=now,
    )


async def settle_going_out(
    db: AsyncSession,
    event: Event,
    now: datetime,
    *,
    out: bool,
    actor: Member | None = None,
    capacity: str | None = None,
) -> None:
    """End a tie on going out (#57): ``out`` keeps the places and drops the picks for home, and
    otherwise the other way round. ``actor`` chose, as coordinator or admin (``capacity``), or
    None when the wait ran out, which goes out. The caller holds the lock.

    Going out takes only places that still fit everyone who's in: a veto or a dietary need can
    have changed during the wait. With none, an actor's **Go out** is refused (``NO_PLACE_FITS``),
    and a wait that ran out stays in, telling whoever would go out why. One place that fits is
    decided at once. Otherwise the vote opens on what's left, with at least
    ``SETTLED_VOTE_MINUTES`` to vote (``_vote_time_after``). Each dropped pick is audited as
    ``event.pick_dropped``; the choice as ``event.going_out_chosen``, and logged as
    ``going_out_chosen``. Never raises for the scheduler."""
    ctx = await load(db, event)
    group = await group_preferences(db, event.household_id, ctx.veto_people)
    places = [p for p in ctx.proposals if not p.mode.home]
    fitting = [p for p in places if misfit(ctx, await as_catalog_item(db, ctx, p), group, settled=True) is None]
    outcome = GoingOut.OUT if out else GoingOut.HOME
    if out and not fitting:
        if actor is not None:
            raise EventRuleViolation(going_out_rules.NO_PLACE_FITS, code="no_place_fits")
        outcome = GoingOut.NO_PLACE
    going = outcome is GoingOut.OUT
    # Going out keeps the places that fit; staying in keeps the picks for home.
    dropped = [p for p in ctx.proposals if (p not in fitting if going else not p.mode.home)]
    for proposal in dropped:
        await _drop_pick(db, ctx, proposal, now)
    kept = [p for p in ctx.proposals if p not in dropped]
    for position, proposal in enumerate(kept, start=1):
        await ProposalRepository(db).set_rank(event.household_id, proposal.id, position)
    settled = replace(
        event,
        going_out=outcome,
        going_out_due_at=None,
        going_out_by=actor.id if actor is not None else None,
    )
    settled = await EventRepository(db).save(settled, now)
    payload = {
        "out": going,
        "outcome": outcome.value,
        "by": actor.id if actor is not None else None,
        "as": capacity,
        "dropped": len(dropped),
    }
    await audit(db, event.household_id, actor, "event.going_out_chosen", _target(event), payload, now)
    activity.action(db, "going_out_chosen", event, actor, out=going, capacity=capacity, waited_out=actor is None)
    if going and len(kept) == 1:
        ctx = await load(db, settled)
        await publish(db, ctx, cc.call_updated(ctx), now=now)
        await decide(db, settled, now, locked=kept[0], only_place=True)
        return
    settled = await _vote_time_after(db, settled, now, actor=actor, capacity=capacity)
    ctx = await load(db, settled)
    if outcome is GoingOut.NO_PLACE:
        await publish(db, ctx, *going_out_no_place(ctx), now=now)
    await publish(db, ctx, cc.proposals_ready(ctx), cc.call_updated(ctx), now=now)


SETTLED_VOTE_MINUTES = 15
"""The least time to vote after a tie on going out settles (#57): the wait to choose can run to
the decision time, which would leave no vote at all, as on a short breakfast call."""


async def _vote_time_after(
    db: AsyncSession, event: Event, now: datetime, *, actor: Member | None, capacity: str | None
) -> Event:
    """Give the vote at least ``SETTLED_VOTE_MINUTES`` after a tie settles, never past the meal
    time or the day's last minute. A later decision time stays. A move is audited as
    ``event.deadline_moved``, as the coordinator's is (FR-61), with ``why`` "going_out"."""
    ctx = await load(db, event)
    current = event.vote_deadline
    if current is None:  # pragma: no cover - voting always has a decision time
        return event
    meal = meal_time(ctx.responses, day=event.day, zone=ctx.zone, default=ctx.schedule.meal_time, not_before=now)
    latest = min(meal, call_ends_at(event.day, ctx.zone) - LAST_MINUTE)
    wanted = min(now + timedelta(minutes=SETTLED_VOTE_MINUTES), latest)
    if wanted <= current:
        return event
    moved = await EventRepository(db).save(replace(event, vote_deadline=wanted), now)
    payload = {
        "window": Window.VOTE.value,
        "from": current.isoformat(),
        "to": wanted.isoformat(),
        "as": capacity,
        "why": "going_out",
    }
    await audit(db, event.household_id, actor, "event.deadline_moved", _target(event), payload, now)
    activity.action(db, "move_deadline", event, actor, window=Window.VOTE.value, to=wanted.isoformat(), why="going_out")
    return moved


def going_out_no_place(ctx: CallContext) -> list[note.Notification]:
    """Each household member who's in on time with **I'll go out** on hears that no nominated place fits
    everyone who's in, so the household eats at home (#57)."""
    info = cc.event_info(ctx)
    told: list[note.Notification] = []
    for response in ctx.responses:
        member = ctx.members.get(response.member_id)
        if member is not None and member.is_member and member.active and response.is_in and response.going_out:
            told.append(note.GoingOutNoPlace(info, ctx.person(member.id)))
    return told


async def _settle_due(db: AsyncSession, event: Event, now: datetime) -> None:
    """``Step.SETTLE_GOING_OUT``: nobody chose after a tie in time, so the household goes out."""
    await settle_going_out(db, event, now, out=True)


async def _drop_pick(db: AsyncSession, ctx: CallContext, proposal: Proposal, now: datetime) -> None:
    """Drop a pick the call can't decide any more, audited as ``event.pick_dropped``, without
    saying why."""
    await ProposalRepository(db).delete(ctx.event.household_id, proposal.id)
    payload = {"proposal_id": proposal.id, "item_id": proposal.item_id, "mode": proposal.mode.value}
    await audit(db, ctx.event.household_id, None, "event.pick_dropped", _target(ctx.event), payload, now)


async def _coordinator_picked(
    db: AsyncSession, ctx: CallContext, member_id: int, now: datetime, *, tell: bool = True
) -> None:
    """Tell the member voting picked to coordinate (#179), unless another message does, audit it as
    ``event.coordinator_picked`` with whom it picked among, and log it. They were in already, so
    picking them changes no answer (``with_coordinating``). The pick commits with the move to
    voting, under the call's lock, so it happens once a run, and never over a claim."""
    event = ctx.event
    among = coordinator_candidates(ctx.responses, ctx.members)
    if tell:
        told = note.CoordinatorPicked(cc.event_info(ctx), ctx.person(member_id), roles_choice_minutes(ctx.settings))
        await publish(db, ctx, told, now=now)
    payload = {"member_id": member_id, "among": among, "run": event.run}
    await audit(db, event.household_id, None, "event.coordinator_picked", _target(event), payload, now)
    activity.action(db, "coordinator_picked", event, None, to_member_id=member_id, among=len(among))


async def _keep_attached(db: AsyncSession, ctx: CallContext, group: GroupPreferences, now: datetime) -> list[Proposal]:
    """Picks offers added while responses were open (FR-5) that can still be decided. Each passed
    every check when it was offered, but since then people who answered may veto it or bring a
    guest it doesn't suit, its offerer may have said out, or its item may have left the catalog.
    Those go, as ranking would never propose them (FR-29). Audited as ``event.pick_dropped``,
    without saying why."""
    kept: list[Proposal] = []
    for proposal in ctx.proposals:
        offerer = ctx.response_of(proposal.proposed_by) if proposal.proposed_by is not None else None
        if offerer is None or not offerer.is_in or misfit(ctx, proposal, group) is not None:
            await _drop_pick(db, ctx, proposal, now)
        else:
            kept.append(proposal)
    return kept


async def _close_offer(db: AsyncSession, event: Event, now: datetime) -> None:
    """An offer's time: it stops taking people and it's on (FR-4). Nobody else joining doesn't
    end it: whoever made it still eats. Going out to a restaurant marks it dine-in, as a call's
    decision does (#57)."""
    closed = replace(event, state=transition(event.state, EventState.DECIDED), decided_at=now)
    closed = await EventRepository(db).save(closed, now)
    ctx = await load(db, closed)
    item = ctx.items.get(event.decided_item_id) if event.decided_item_id is not None else None
    if item is not None and event.decided_mode is Mode.DINE_IN:
        await mark_dine_in(db, event.household_id, item, now, from_offer=event.id)
    await publish(db, ctx, cc.offer_updated(ctx), now=now)
    payload = {"head_count": ctx.head_count}
    await audit(db, event.household_id, None, "event.offer_closed", _target(event), payload, now)


async def _close(db: AsyncSession, event: Event, now: datetime) -> None:
    if event.is_offer:
        await _close_offer(db, event, now)
    else:
        await _close_responses(db, event, now)


async def expire(db: AsyncSession, event: Event, now: datetime) -> None:
    """End a call it's too late to finish (``EndReason.MISSED``), quietly: no new channel post
    and no direct messages. A call that was posted gets its messages updated to show it ended;
    a scheduled call that never opened sends nothing (FR-2)."""
    posted = event.state is not EventState.SCHEDULED
    ended = replace(event, state=transition(event.state, EventState.ABANDONED), end_reason=EndReason.MISSED)
    ended = await EventRepository(db).save(ended, now)
    if posted:
        ctx = await load(db, ended)
        await publish(
            db, ctx, cc.message_updated(ctx), *([cc.proposals_updated(ctx)] if ctx.proposals else []), now=now
        )
    payload = {"reason": EndReason.MISSED.value, "from": event.state.value}
    await audit(db, event.household_id, None, "event.abandoned", _target(event), payload, now)


async def abandon(
    db: AsyncSession,
    event: Event,
    reason: EndReason,
    now: datetime,
    *,
    needs_unmet: bool = False,
    catalog_empty: bool = False,
) -> None:
    """Spec 5.4: the on-your-own message. Nothing is assigned or logged. ``needs_unmet`` says
    the dietary needs of who was eating ruled out everything else that would have fit, and ``catalog_empty`` that the
    catalog had nothing active to propose (#517)."""
    ended = replace(event, state=transition(event.state, EventState.ABANDONED), end_reason=reason)
    ended = await EventRepository(db).save(ended, now)
    ctx = await load(db, ended)
    abandoned = cc.call_abandoned(ctx, reason, needs_unmet=needs_unmet, catalog_empty=catalog_empty)
    await publish(db, ctx, abandoned, now=now)
    await publish(db, ctx, cc.call_updated(ctx), *([cc.proposals_updated(ctx)] if ctx.proposals else []), now=now)
    await audit(db, event.household_id, None, "event.abandoned", _target(event), {"reason": reason.value}, now)


# Deciding ---------------------------------------------------------------------------------------


DOESNT_FIT = "That doesn't work for everyone who's in tonight."
"""The one message for any veto or guest dietary need. It never names the tag, the item's
vetoed attribute, or how many people object, so a proposer can't probe proposal by proposal to
learn who vetoed what (FR-29)."""


NO_COVERAGE = "no_coverage"
"""``misfit``'s code when nobody who's in can take the pick's role (FR-17)."""


def misfit(
    ctx: CallContext, proposal: Proposal, group: GroupPreferences, *, settled: bool = False
) -> EventRuleViolation | None:
    """Why ``proposal`` can't be decided for this call (FR-17, FR-28), as the refusal to raise,
    or None if it can.

    Private reasons (vetoes and guests' dietary needs) all give ``DOESNT_FIT``, coded
    ``doesnt_fit``. Coverage and availability reasons stay specific, because they reveal
    nothing private.

    ``settled`` checks a pick that exists already, as a decision does: the needs of guests that
    late joiners bring warn on it instead of ruling it out (``call_context.late_warnings``, #76).
    A pick being added or drawn is held to them, as to any guest's.
    """
    needs = ctx.settled_guest_needs if settled else guest_needs(ctx)
    if proposal.item_id is not None:
        item = ctx.items.get(proposal.item_id)
        if item is None or not item.active:
            return EventRuleViolation("That isn't in the catalog anymore.", code="not_in_catalog")
        if group.vetoes(rank_item(ctx, item)) or not needs <= item.tag_ids:
            return EventRuleViolation(DOESNT_FIT, code="doesnt_fit")
        # Any restaurant someone named will do to go out to: deciding on it marks it dine-in
        # (``mark_dine_in``). Dinnerbell draws only from the marked ones (#57).
        named_out = (
            proposal.mode is Mode.DINE_IN
            and item.kind is ItemKind.RESTAURANT
            and proposal.source is not ProposalSource.SYSTEM
        )
        if proposal.mode not in item.modes and not named_out:
            return unavailable(item, proposal.mode)
        cooks = item.cook_ids
    else:
        # A new item's only known tag is its cuisine, so it can't show it meets a dietary need.
        if proposal.free_cuisine_id in group.vetoed_tags or needs:
            return EventRuleViolation(DOESNT_FIT, code="doesnt_fit")
        cooks = frozenset()
    return uncovered(ctx.coverage, proposal.mode, cooks)


def unavailable(item: CatalogItem, mode: Mode) -> EventRuleViolation:
    """The refusal for a pick the catalog says can't be had ``mode``'s way."""
    why = f"isn't available by {mode.label.lower()}" if mode.home else f"isn't marked {mode.label} in the catalog"
    return EventRuleViolation(f"{item.name} {why}.", code="unavailable")


def uncovered(coverage: Coverage, mode: Mode, cooks: frozenset[int]) -> EventRuleViolation | None:
    """Why nobody who's in can get a pick ``mode``'s way (FR-17), or None if someone can."""
    if coverage.covers(mode, cooks):
        return None
    return EventRuleViolation(f"Nobody who's in offered to {mode.verb} for that.", code=NO_COVERAGE)


async def as_catalog_item(db: AsyncSession, ctx: CallContext, proposal: Proposal) -> Proposal:
    """A free-text proposal as the catalog item of the same name, when one exists, so its tags
    and item vetoes are checked before it can win; otherwise the proposal unchanged."""
    if proposal.item_id is not None:
        return proposal
    kind = ItemKind.HOME if proposal.mode is Mode.COOK else ItemKind.RESTAURANT
    item = await CatalogRepository(db).item_by_name(ctx.event.household_id, kind, proposal.free_text or "")
    return proposal if item is None else replace(proposal, item_id=item.id)


async def catalog_free_text(db: AsyncSession, ctx: CallContext, proposal: Proposal, now: datetime) -> CatalogItem:
    """FR-13: a free-text proposal becomes a catalog item when it wins. It's for the call's meal
    and the default meals (#72), since it was proposed for this one."""
    household_id = ctx.event.household_id
    kind = ItemKind.HOME if proposal.mode is Mode.COOK else ItemKind.RESTAURANT
    repo = CatalogRepository(db)
    name = proposal.free_text or "Untitled"
    item = await repo.item_by_name(household_id, kind, name)
    if item is None:
        tags = frozenset({proposal.free_cuisine_id}) if proposal.free_cuisine_id is not None else frozenset()
        values = ItemValues(
            kind=kind,
            name=name,
            modes=frozenset({proposal.mode}),
            meals=DEFAULT_MEALS | {ctx.event.slot.meal},
            tag_ids=tags,
            cook_ids=frozenset(),
            url=None,
            order_url=None,
            notes=None,
            default_servings=None,
            active=True,
        )
        item = await repo.add_item(household_id, values, created_by=proposal.proposed_by, now=now)
        payload = {"name": name, "kind": kind.value, "from_proposal": proposal.id}
        await audit(db, household_id, None, "catalog.item_created", f"item:{item.id}", payload, now)
    # One pick per place (#77). Defensive: a call can hold a pick for this item besides the
    # free text only from 0.5.0 or earlier, since adding either one now refuses the other.
    if not any(p.item_id == item.id for p in ctx.proposals):
        await ProposalRepository(db).link_item(household_id, proposal.id, item.id)
    return item


async def mark_dine_in(
    db: AsyncSession, household_id: int, item: CatalogItem, now: datetime, **why: int
) -> CatalogItem:
    """Going out to ``item`` turns on its **Go out** (#57), so **Let Dinnerbell pick** can draw it.
    Audited as ``catalog.mode_added``, with what it came ``from``, unless it's on already."""
    if Mode.DINE_IN in item.modes:
        return item
    values = _values(item, modes=item.modes | {Mode.DINE_IN})
    item = await CatalogRepository(db).update_item(household_id, item.id, values, now)
    payload = {"mode": Mode.DINE_IN.value, **why}
    await audit(db, household_id, None, "catalog.mode_added", f"item:{item.id}", payload, now)
    return item


def _values(item: CatalogItem, *, modes: frozenset[Mode]) -> ItemValues:
    """``item``'s stored fields, with ``modes`` instead of its own."""
    return ItemValues(
        kind=item.kind,
        name=item.name,
        modes=modes,
        meals=item.meals,
        tag_ids=item.tag_ids,
        cook_ids=item.cook_ids,
        url=item.url,
        order_url=item.order_url,
        notes=item.notes,
        default_servings=item.default_servings,
        active=item.active,
    )


NO_ONE_CHOSEN = "Pick who will {verb}."
ROLE_VERB = {AssignmentRole.COOK: "cook it", AssignmentRole.ORDER: "order it", AssignmentRole.PICKUP: "pick it up"}
COOK_LIST_NAMED = "{item} has a cook list, and someone you named isn't on it."
"""Names nobody: only the assistant names roles with a lock, and its model never sees a name."""


def named_roles(
    ctx: CallContext, item: CatalogItem, mode: Mode, named: NamedRoles
) -> tuple[Mode, dict[AssignmentRole, int]]:
    """The way and who does each of its roles, as the coordinator named them with a lock (#252),
    checked as **Assign roles** checks them: a way the place allows, each person named an active
    member or guest who's in and able to do it (FR-17), and someone for every role the way needs,
    the first volunteer where nobody was named. ``pickup`` counts only for a pickup."""
    way = named.mode or mode
    if way not in item.modes:
        raise unavailable(item, way)
    pickup = named.pickup if way is Mode.PICKUP else None
    for who in (named.lead, pickup):
        if who is None:
            continue
        target = ctx.members.get(who)
        if target is None or not target.active:
            raise NotFound("No such member.")
        response = ctx.response_of(who)
        if response is None or not response.is_in:
            raise EventRuleViolation("Pick someone who's in.", code="not_in")
        if not can_do(item, way, who):
            raise EventRuleViolation(COOK_LIST_NAMED.format(item=item.name), code="cook_list")
    roles = default_roles(way, ctx.coverage, item.cook_ids, lead=named.lead, pickup=pickup)
    for role in MODE_ROLES[way]:
        if role not in roles:
            raise EventRuleViolation(NO_ONE_CHOSEN.format(verb=ROLE_VERB[role]), code="no_one_chosen")
    return way, {role: who for role, who in roles.items() if role in WORK_ROLES}


async def decide(
    db: AsyncSession,
    event: Event,
    now: datetime,
    *,
    locked: Proposal | None = None,
    actor: Member | None = None,
    tie_chosen: bool = False,
    named: NamedRoles | None = None,
    only_place: bool = False,
) -> None:
    """FR-15 and FR-16: decide the call, by ``locked`` or by the vote, and assign roles.
    ``only_place`` says ``locked`` is the one place a household going out had (#57), decided at
    once, with nobody locking it.
    ``tie_chosen`` says ``locked`` is the coordinator's choice among tied picks (#87), not a lock.
    Abandons the call when no proposal can be covered (spec 5.4).

    ``named``, with ``locked``, is the roles the coordinator chose with it (#252), checked as
    **Assign roles** checks them (``named_roles``): the decision takes them at once, so nobody is
    asked to choose and one set of messages goes out, and a refusal decides nothing.

    When the winning pick's roles have no clear owner, or its way of getting it is still open (a
    place with pickup and delivery whose way nobody set during the vote, #178), and someone
    coordinates, the coordinator is asked to choose (FR-61): the automatic assignment waits until
    they do, or until the household's time to choose runs out (``assign_due_roles``)."""
    ctx = await load(db, event)
    # First, before anything is written: a call whose day is over can't be decided. A lock says
    # so; the vote deadline ends the call quietly instead. Only a meal time off the day shows it,
    # since ``meal_time`` keeps a decision made on the day on that day (#215).
    meal = meal_time(ctx.responses, day=event.day, zone=ctx.zone, default=ctx.schedule.meal_time, not_before=now)
    if meal.astimezone(ctx.zone).date() != event.day:
        if locked is not None and not only_place:  # the scheduler's only place expires quietly instead
            raise EventRuleViolation("It's too late to decide: this call's day is over.", code="too_late")
        await expire(db, event, now)
        return
    group = await group_preferences(db, event.household_id, ctx.veto_people)
    # Check free text as the catalog item it will become, if one by that name exists by now.
    checked = {p.id: await as_catalog_item(db, ctx, p) for p in ctx.proposals}
    tie: TieHow | None = None
    tie_by: int | None = None
    if locked is not None:
        problem = misfit(ctx, checked.get(locked.id, locked), group, settled=True)
        if problem is not None:
            raise problem
        winner = locked
        if tie_chosen and actor is not None:
            tie, tie_by = TieHow.CHOSE, actor.id
    else:
        counted = counted_votes(ctx.votes, ctx.responses)  # a late joiner's only if the coordinator says (#76)
        eaten = await last_eaten(db, event.household_id)
        tallies = [
            ProposalTally(
                p.id,
                p.rank,
                misfit(ctx, checked[p.id], group, settled=True) is None,
                counted.get(p.id, frozenset()),
                days_since_eaten=_days_since(event, eaten, checked[p.id]),
            )
            for p in ctx.proposals
        ]
        admins = frozenset(m.id for m in ctx.active_members if m.is_admin)
        chosen = decide_winner(tallies, coordinator_id=event.coordinator_id, admin_ids=admins)
        found = ctx.proposal(chosen.tally.id) if chosen is not None else None
        if chosen is None or found is None:
            await abandon(db, event, EndReason.NO_COVERAGE, now)
            return
        winner, tie, tie_by = found, chosen.tie, chosen.by
    item = ctx.items[winner.item_id] if winner.item_id is not None else await catalog_free_text(db, ctx, winner, now)
    if winner.mode is Mode.DINE_IN:
        item = await mark_dine_in(db, event.household_id, item, now, from_proposal=winner.id)
    unasked: frozenset[int] = frozenset()
    locked_mode = winner.mode
    offered: dict[AssignmentRole, tuple[int, ...]] = {}
    if named is not None and locked is not None and winner.mode.home:  # going out has no roles (#57)
        mode, named_holders = named_roles(ctx, item, winner.mode, named)
        if mode is not winner.mode:
            await ProposalRepository(db).set_mode(event.household_id, winner.id, mode)
            winner = replace(winner, mode=mode, mode_chosen=True)
        roles = dict(named_holders)
        if event.coordinator_id is not None:
            roles[AssignmentRole.COORDINATOR] = event.coordinator_id
        offered = {role: ctx.coverage.volunteers(mode, role, item.cook_ids) for role in named_holders}
        by = actor.id if actor is not None else None
        unasked = frozenset(who for role, who in named_holders.items() if who not in offered[role] and who != by)
        asking = False
    else:
        roles = assign_roles(winner.mode, ctx.coverage, item.cook_ids, event.coordinator_id)
        coordinator_member = ctx.members.get(event.coordinator_id) if event.coordinator_id is not None else None
        # The coordinator chooses when the roles have no clear owner, or the way is still open (#178).
        unsettled = roles_unclear(winner.mode, ctx.coverage, item.cook_ids) or way_unsettled(winner, item.modes)
        asking = coordinator_member is not None and coordinator_member.active and unsettled
    # The choice never outlasts the time to choose, nor the meal itself.
    due = min(now + timedelta(minutes=roles_choice_minutes(ctx.settings)), meal) if asking else None
    if asking:  # the role waits for the coordinator's choice
        roles = {role: who for role, who in roles.items() if role is AssignmentRole.COORDINATOR}
    decided = replace(
        event,
        state=transition(event.state, EventState.DECIDED),
        decided_item_id=item.id,
        decided_mode=winner.mode,
        meal_time=meal,
        decided_at=now,
        locked_by=actor.id if locked is not None and actor is not None and not tie_chosen else None,
        roles_due_at=due,
        tie_how=tie,
        tie_by=tie_by,
    )
    decided = await EventRepository(db).save(decided, now)
    repo = AssignmentRepository(db)
    assigned = [await repo.assign(event.household_id, event.id, role, who, now) for role, who in roles.items()]
    assigner = actor if unasked else None
    await _announce_decision(
        db, decided, assigned_ids=[a.id for a in assigned], now=now, asking=asking, unasked=unasked, by=assigner
    )
    payload = {
        "how": "only_place" if only_place else "tie_break" if tie_chosen else "locked" if locked else "vote",
        "roles_named": named is not None and locked is not None and winner.mode.home,
        "proposal_id": winner.id,
        "item_id": item.id,
        "mode": winner.mode.value,
        "meal_time": meal.isoformat(),
        "assignments": {role.value: who for role, who in roles.items()},
        "tie": tie.value if tie is not None else None,
        "roles_pending": asking,
    }
    await audit(db, event.household_id, actor if locked else None, "event.decided", _target(event), payload, now)
    if named is not None and locked is not None and actor is not None and winner.mode.home:  # as Assign roles does
        await _roles_chosen(db, decided, actor, item, roles, locked_mode, offered, now=now)


def _days_since(event: Event, eaten: dict[int, date], proposal: Proposal) -> int | None:
    """Whole days from when the household last ate the pick's place to the call's day, or None
    if it never has (FR-16's least recently eaten rule)."""
    last = eaten.get(proposal.item_id) if proposal.item_id is not None else None
    return None if last is None else max((event.day - last).days, 0)


async def _roles_chosen(
    db: AsyncSession,
    event: Event,
    actor: Member,
    item: CatalogItem,
    roles: dict[AssignmentRole, int],
    was: Mode,
    offered: dict[AssignmentRole, tuple[int, ...]],
    *,
    now: datetime,
) -> None:
    """The audit row and log line ``coordinator.choose_roles`` writes, for roles chosen with a
    lock (#252): ``event.roles_assigned`` and ``assign_roles``, with the way it switched from."""
    mode = event.decided_mode or was
    role_led = LEAD_ROLE[mode]
    lead = roles.get(role_led)
    payload: dict[str, object] = {
        "role": role_led.value,
        "member_id": lead,
        "mode": mode.value,
        "switched_from": was.value if mode is not was else None,
        "volunteered": lead in offered.get(role_led, ()),
        "assignments": {role.value: who for role, who in roles.items() if role in WORK_ROLES},
        "dropped": [],
    }
    await audit(db, event.household_id, actor, "event.roles_assigned", _target(event), payload, now)
    ctx = await load(db, event)
    lead_member = ctx.members.get(lead) if lead is not None else None
    activity.action(
        db,
        "assign_roles",
        event,
        actor,
        role=role_led.value,
        to_member_id=lead,
        to_member=lead_member.display_name if lead_member is not None else None,
        pickup_member_id=roles.get(AssignmentRole.PICKUP),
        switched=mode is not was,
        volunteered=lead in offered.get(role_led, ()),
        item=item,
        item_id=item.id,
        mode=mode,
    )


async def _announce_decision(
    db: AsyncSession,
    event: Event,
    *,
    assigned_ids: list[int],
    now: datetime,
    asking: bool = False,
    unasked: frozenset[int] = frozenset(),
    by: Member | None = None,
) -> None:
    ctx = await load(db, event)
    decision = cc.decision_info(ctx)
    if decision is None:  # pragma: no cover - decide() always stores a winner and a meal time
        return
    first: dict[int, int] = {}  # one direct message per member, keyed by their first assignment
    for a in sorted(ctx.assignments, key=lambda a: a.id):
        if a.id in assigned_ids:
            first.setdefault(a.member_id, a.id)
    if asking:  # the coordinator's message below says they coordinate
        first.pop(event.coordinator_id or 0, None)
    if decision.proposal.mode is Mode.DINE_IN:
        # Going out has only a coordinator, who's in (#154), so the decision's post and push tell them (#57).
        first = {}
    assigner = ctx.person(by.id) if by is not None else None
    dms = [
        cc.assignment_made(ctx, member_id, assignment_id, decision, assigner if member_id in unasked else None)
        for member_id, assignment_id in first.items()
    ]
    ask = cc.roles_to_choose(ctx, decision, event.roles_due_at) if asking and event.roles_due_at else None
    await publish(db, ctx, note.DecisionMade(cc.event_info(ctx), decision, cc.locked_by(ctx)), *dms, now=now)
    if ask is not None:
        await publish(db, ctx, ask, now=now)
    await publish(db, ctx, cc.proposals_updated(ctx), cc.call_updated(ctx), now=now)


async def assign_due_roles(db: AsyncSession, event: Event, now: datetime) -> None:
    """The coordinator's time to choose roles ran out (FR-61, ``Step.ASSIGN_ROLES``): the automatic
    assignment stands, as it would have at the decision, in the way the pick has now. The first
    volunteers take the roles (``default_roles``), and each is told once. Audited as
    ``event.roles_assigned`` with ``by`` None."""
    ctx = await load(db, event)
    mode, item = event.decided_mode, ctx.items.get(event.decided_item_id) if event.decided_item_id else None
    cleared = await EventRepository(db).save(replace(event, roles_due_at=None), now)
    roles = default_roles(mode, ctx.coverage, item.cook_ids) if mode is not None and item is not None else {}
    had = {a.role: a.member_id for a in ctx.assignments}
    repo = AssignmentRepository(db)
    first: dict[int, int] = {}  # one message per person, keyed by their first new assignment
    for role, who in roles.items():
        if had.get(role) != who:
            first.setdefault(who, (await repo.assign(event.household_id, event.id, role, who, now)).id)
    ctx = await load(db, cleared)
    decision = cc.decision_info(ctx)
    messages: list[note.Notification] = [*cc.decision_updated(ctx), cc.call_updated(ctx)]
    if decision is not None:
        messages += [cc.assignment_made(ctx, who, assignment_id, decision) for who, assignment_id in first.items()]
    await publish(db, ctx, *messages, now=now)
    lead = lead_role(mode)
    payload = {
        "role": lead.value if lead is not None else None,
        "member_id": roles.get(lead) if lead is not None else None,
        "assignments": {role.value: who for role, who in roles.items()},
    }
    await audit(db, event.household_id, None, "event.roles_assigned", _target(event), payload | {"by": None}, now)


# Done -------------------------------------------------------------------------------------------


async def finish(db: AsyncSession, event: Event, now: datetime, *, actor: Member | None = None) -> None:
    """FR-21: mark the call done and log the meal, linked by ``event_id``, at most once."""
    if event.roles_due_at is not None:  # marking done ends the coordinator's time to choose: the automatic one stands
        await assign_due_roles(db, event, now)
        event = await EventRepository(db).get(event.household_id, event.id) or event
    ctx = await load(db, event)
    done = await EventRepository(db).save(
        replace(event, state=transition(event.state, EventState.DONE), done_at=now), now
    )
    meals = MealLogRepository(db)
    item = ctx.items.get(event.decided_item_id) if event.decided_item_id is not None else None
    if item is not None and await meals.for_event(event.household_id, event.id) is None:
        cuisines = meal_cuisines(ctx, item)
        people = sorted((MemberRef(r.member_id, ctx.name(r.member_id)) for r in ctx.participants), key=_by_name)
        await meals.add(
            household_id=event.household_id,
            day=event.day,
            slot=event.slot,
            item_id=item.id,
            cuisines=cuisines,
            participants=tuple(people),
            logged_by=None,
            now=now,
            event_id=event.id,
        )
    noted = activity.mark(db)
    try:
        async with db.begin_nested():  # a failure here undoes only its own counts
            await contributions.record_done(db, done, now=now)
    except Exception:
        # Counting must never block Mark done. The next start counts this call (``ensure_backfilled``).
        activity.rewind(db, noted)  # and its log lines would say what the savepoint took back
        log.exception("counting contributions failed", extra={"event_id": done.id})
    ctx = await load(db, done)
    reminders = feedback.reminders(ctx, item.name) if item is not None else []  # FR-48: only those who asked
    await publish(db, ctx, *cc.decision_updated(ctx), cc.message_updated(ctx), *reminders, now=now)
    await audit(db, event.household_id, actor, "event.done", _target(event), {"item_id": event.decided_item_id}, now)


def meal_cuisines(ctx: CallContext, item: CatalogItem) -> tuple[TagRef, ...]:
    """The cuisine snapshot a meal of ``item`` logs."""
    return tuple(TagRef(t, ctx.tags[t].name) for t in sorted(ctx.cuisine_ids(item.tag_ids)))


def _by_name(ref: MemberRef) -> str:
    return ref.name.casefold()


# The tick ---------------------------------------------------------------------------------------

Handler = Callable[[AsyncSession, Event, datetime], Awaitable[object]]


async def _decide_by_vote(db: AsyncSession, event: Event, now: datetime) -> None:
    await decide(db, event, now)


async def _mark_done(db: AsyncSession, event: Event, now: datetime) -> None:
    await finish(db, event, now)


HANDLERS: dict[Step, Handler] = {
    Step.EXPIRE: expire,
    Step.OPEN: _open_scheduled,
    Step.REMIND: _remind,
    Step.CLOSE_RESPONSES: _close,
    Step.CLOSE_VOTING: _decide_by_vote,
    Step.ASSIGN_ROLES: assign_due_roles,
    Step.SETTLE_GOING_OUT: _settle_due,
    Step.MARK_DONE: _mark_done,
}


STEP_LINES = {
    EventState.COLLECTING: "opened",
    EventState.VOTING: "voting",
    EventState.DECIDED: "decided",
    EventState.DONE: "done",
    EventState.ABANDONED: "abandoned",
    EventState.CANCELLED: "replaced_by_offer",
}
"""Each step's log line, by the state it leaves the call in (#75)."""


async def _log_step(db: AsyncSession, step: Step, before: Event) -> None:
    """One line for the step the scheduler (or a deadline moved to now) just took: the
    transition, with why a call ended and what it decided."""
    after = await EventRepository(db).get(before.household_id, before.id)
    if after is None:  # pragma: no cover - the step holds the event's lock
        return
    if step is Step.EXPIRE:
        name = "stale_closed"
    elif before.is_offer and after.state is EventState.DECIDED:
        name = "offer_closed"
    elif after.state is before.state:
        name = "reminded" if step is Step.REMIND else step.value
    else:
        name = STEP_LINES.get(after.state, step.value)
    item_id = after.decided_item_id if after.state is EventState.DECIDED else None
    item = await CatalogRepository(db).item(after.household_id, item_id) if item_id is not None else None
    end_reason = after.end_reason.value if after.end_reason is not None else None
    activity.action(
        db,
        name,
        before,
        None,
        after=after.state,
        item=item,
        item_id=item_id,
        mode=after.decided_mode if item_id is not None else None,
        step=step.value,
        end_reason=end_reason,
    )


@dataclass
class Attempt:
    """The step ``advance`` is taking, for a failure's log line. None while it works out which
    step is due, so a failure there never names the step before it."""

    step: Step | None = None


async def advance(
    db: AsyncSession, household_id: int, event_id: int, now: datetime, *, attempt: Attempt | None = None
) -> list[Step]:
    """Apply every step ``event_id`` owes at ``now``, each in its own transaction.

    The cheap read first means an event with nothing due costs no write. A call that's gone
    (discarded) owes nothing. ``attempt``, when given, holds the step being taken, so after a
    failure it names the step that failed, or None if none was under way.
    """
    applied: list[Step] = []
    for _ in range(MAX_STEPS):
        if attempt is not None:
            attempt.step = None
        current = await EventRepository(db).get(household_id, event_id)
        if current is None or await cc.due(db, current, now) is None:
            break
        try:
            async with locked_event(db, household_id, event_id, now) as event:
                step = await cc.due(db, event, now)
                if step is not None:
                    if attempt is not None:
                        attempt.step = step
                    await HANDLERS[step](db, event, now)
                    await _log_step(db, step, event)
        except NotFound:
            if await EventRepository(db).get(household_id, event_id) is None:
                break  # discarded since the read, on a test instance (#60): nothing is owed
            raise
        if step is None:  # pragma: no cover - another worker took the step between the read and the lock
            break
        applied.append(step)
    return applied


FAILURE_LOG_INTERVAL = timedelta(hours=1)
"""How often the tick logs a call whose step keeps failing, after the first failure (#142)."""


@dataclass
class FailureLog:
    """Throttles a repeated failure's log line (#142): each call's first failure logs at once,
    then at most once per ``FAILURE_LOG_INTERVAL``, each line with its traceback and
    ``failures``, the number of failures since the last line. Call ``failed`` from inside the
    ``except`` block. The scheduler keeps one per kind of failure for the life of the process,
    so a restart logs the next failure at once again. A call that recovers, or is no longer
    open, is forgotten. With ``key`` None, the line names no call: use one key, such as 0, for
    a failure that isn't any one call's.
    """

    message: str = "could not advance call"
    level: int = logging.ERROR
    key: str | None = "event_id"
    logged_at: dict[int, datetime] = field(default_factory=dict)
    unlogged: dict[int, int] = field(default_factory=dict)

    def failed(self, event_id: int, now: datetime, **fields: object) -> None:
        last = self.logged_at.get(event_id)
        if last is not None and now - last < FAILURE_LOG_INTERVAL:
            self.unlogged[event_id] = self.unlogged.get(event_id, 0) + 1
            return
        self.logged_at[event_id] = now
        failures = self.unlogged.pop(event_id, 0) + 1
        named = {} if self.key is None else {self.key: event_id}
        log.log(self.level, self.message, exc_info=True, extra={**named, **fields, "failures": failures})

    def recovered(self, event_id: int) -> None:
        self.logged_at.pop(event_id, None)
        self.unlogged.pop(event_id, None)

    def keep_only(self, event_ids: set[int]) -> None:
        for event_id in set(self.logged_at) - event_ids:
            self.recovered(event_id)


async def tick(
    sessionmaker: async_sessionmaker[AsyncSession], now: datetime, *, failures: FailureLog | None = None
) -> list[Step]:
    """One scheduler tick for every household. Safe to run twice, late, or concurrently.

    A failure is logged and rolled back, so the next step's commit can't carry its half-done
    writes, and one household or call failing never stops the others. A call that fails on
    every tick is logged as ``failures`` allows: pass the scheduler's own ``FailureLog`` to
    throttle it. Without one, every failure is logged.
    """
    failures = failures if failures is not None else FailureLog()
    async with sessionmaker() as db:
        households = await HouseholdRepository(db).all()
    applied: list[Step] = []
    seen: set[int] = set()
    for household in households:
        async with sessionmaker() as db:
            try:
                await open_due_calls(db, household, now)
            except Exception:
                await db.rollback()
                log.exception("could not open calls", extra={"household_id": household.id})
            try:
                event_ids = await EventRepository(db).open_ids(household.id)
            except Exception:
                await db.rollback()
                log.exception("could not list calls", extra={"household_id": household.id})
                continue
            for event_id in event_ids:
                seen.add(event_id)
                attempt = Attempt()
                try:
                    applied += await advance(db, household.id, event_id, now, attempt=attempt)
                except Exception:
                    await db.rollback()
                    failures.failed(event_id, now, step=None if attempt.step is None else attempt.step.value)
                else:
                    failures.recovered(event_id)
    failures.keep_only(seen)
    return applied
