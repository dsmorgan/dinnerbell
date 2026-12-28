# SPDX-License-Identifier: AGPL-3.0-or-later
"""Draining the notification outbox through a channel (spec 8, FR-34). docs/channels.md has
the contract an adapter implements.

Delivery is in outbox order per event, with two kinds of holding back:

- A post that creates a message (it has a message_key) holds back its event's later rows until
  it lands, so an update or a threaded reply never reaches a channel before its message.
  Direct messages and updates hold nothing back.
- Updates to one message never overtake each other: a newer update waits while an older one is
  in a channel's hands, and an older one is closed as superseded, unsent, once a newer exists.

While a household has the web app on (spec 6.15), a direct message to a member on **Web app**
is closed as skipped, unsent, before the channel sees it: skipped, not failed, so it never
counts in ``/healthz``'s failures. With the switch off, nothing is skipped, and if the switch
or the member can't be read, the message goes to the channel as if it were off.

A row is claimed and committed before the channel is called, and no transaction is held open
during the call, so two drainers never deliver the same row and a slow channel never blocks
writers.

Every night, ``prune`` deletes delivered and failed rows 90 days after their call finished, or,
for a row about no call, 90 days after it was delivered or failed (#340). It keeps each post
that created a channel's message, which later edits, threads, and the assistant read.
"""

from __future__ import annotations

import logging
import secrets
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dinnerbell.db.engine import write_transaction
from dinnerbell.db.events import AssignmentRepository, EventRepository
from dinnerbell.db.outbox import OutboxEntry, OutboxRepository
from dinnerbell.db.push import invited
from dinnerbell.db.repositories import MemberRepository
from dinnerbell.domain.events import AssignmentRole, EventState
from dinnerbell.domain.members import Member
from dinnerbell.domain.notifications import (
    CALL_OFF_SUPERSEDES,
    STEP_BOUND,
    SUPERSEDED_BY_CALL_OFF,
    SUPERSEDED_BY_PROGRESS,
    SUPERSEDED_BY_ROLE_MOVE,
    AssignmentMade,
    BadgesEarned,
    Channel,
    ChannelUnavailable,
    CoordinatorPicked,
    EventInfo,
    GoingOutNominated,
    GoingOutToChoose,
    GuestInvited,
    GuestJoined,
    HeldDelivery,
    LinkNeeded,
    MealTimeChanged,
    MessageRef,
    MonthlyRecap,
    Notification,
    PayloadError,
    PermanentDeliveryError,
    ProposalsReady,
    RolesToChoose,
    ScheduleChanged,
    from_payload,
)
from dinnerbell.domain.push import call_of, invitation_stale
from dinnerbell.services import call_context as cc
from dinnerbell.services import web_app
from dinnerbell.services.call_context import CallContext
from dinnerbell.services.clock import Clock

log = logging.getLogger(__name__)

BATCH = 100
LEASE = timedelta(minutes=5)
"""How long a claim lasts. A drainer that dies mid-delivery frees its row after this."""
MAX_ATTEMPTS = 8
"""How many times a row may fail for its own reasons. An unavailable channel doesn't count."""
MAX_AGE = timedelta(hours=24)
"""How long after its newest content was queued a row may still be sent: its creation, or the
latest update merged into it (``updated_at``). An older row is closed as failed, not sent late:
a day-old reminder or "dinner is ready" does more harm than good."""
EXPIRED = "expired: queued more than 24 hours ago, not sent late"
FIRST_RETRY = timedelta(seconds=30)
LONGEST_RETRY = timedelta(hours=1)
LONGEST_OUTAGE_RETRY = timedelta(minutes=5)
"""The longest a row waits between tries while the channel is unavailable, so a recovered
channel gets its backlog within minutes."""
NO_MESSAGE = "no message to update"
NO_THREAD = "no message to thread under"
MIN_HOLD = timedelta(seconds=5)
"""The shortest a held row waits, even if the channel asks for less."""
SUPERSEDED = "superseded by a newer update"
TOLD_AGAIN = "superseded by a newer message"
"""Why a drainer closes a ``GoingOutNominated`` (#57) or a ``MealTimeChanged`` (#439) when its
member has a newer one for the call."""
TOLD_ONCE = (GoingOutNominated, MealTimeChanged)
"""Direct messages that only the newest one to a member about a call is worth sending: one about
going out (#57), and a meal time changed again before the earlier message went (#439)."""
COORDINATORS_OWN = (CoordinatorPicked, RolesToChoose, GoingOutToChoose)
"""Direct messages about what's the coordinator's to do: each closes unsent once its member
doesn't coordinate any more (#179, #515)."""
AS_LAST_HEARD = "superseded: the meal time is back to what they last heard"
"""Why a drainer closes a ``MealTimeChanged`` whose new time is the one its member last heard,
such as after a change and its undoing before either went (#439)."""
TIME_MOVED_ON = "superseded: the meal time changed again"
"""Why a drainer closes a ``MealTimeChanged`` whose new time isn't the call's any more (#514).
Whoever changed it since gets no message of their own, so there may be no newer one to them."""
INVITATION_GONE = "superseded: they're not invited any more"
"""Why a drainer closes a direct message to a guest once they're taken off its call, or removed (#514)."""
TAKEN_BACK = "superseded: every badge in it was taken back"
SKIPPED_WEB_APP = "skipped: the member gets the web app, not Slack"
KEEP_FOR = timedelta(days=90)
"""How long delivered and failed rows stay after their call finished, or, for a row about no
call, after it was delivered or failed (#340)."""
PRUNE_CALLS = 20
"""Calls pruned in one transaction: each has tens of rows, so a batch holds the write lock briefly."""
PRUNE_ROWS = 500
"""Rows about no call deleted in one transaction."""


async def picks_posts(db: AsyncSession, household_id: int, events: list[EventInfo]) -> dict[int, MessageRef]:
    """Where each of ``events``' picks post landed in the channel, by event ID, once it's
    delivered (#149): App Home links it while the call is voting. The key names the run, so a
    post from before a restart isn't linked."""
    repo = OutboxRepository(db)
    found: dict[int, MessageRef] = {}
    for event in events:
        ref = await repo.message_ref(household_id, f"{event.key}:{ProposalsReady.message_suffix}")
        if ref is not None:
            found[event.id] = ref
    return found


async def call_for_post(db: AsyncSession, household_id: int, ref: MessageRef) -> int | None:
    """The call a delivered Dinnerbell post at ``ref`` is about, such as a call message or a
    reminder, or None. The assistant uses it as a Slack thread's default call (spec 6.14)."""
    return await OutboxRepository(db).event_for_message(household_id, ref)


async def prune(
    sessionmaker: async_sessionmaker[AsyncSession],
    now: datetime,
    *,
    calls_per_batch: int = PRUNE_CALLS,
    rows_per_batch: int = PRUNE_ROWS,
) -> int:
    """Delete delivered and failed rows ``KEEP_FOR`` after their call finished (done, abandoned,
    or called off), and rows about no call ``KEEP_FOR`` after they were delivered or failed.
    Each post that created a channel's message stays, so its message can still be edited, and
    so does a delivered ``link_needed`` message, so the admins aren't asked twice. Rows waiting
    for delivery always stay, and so does every row of a call that has one. Idempotent; each
    batch is its own short transaction. Returns how many rows it deleted."""
    before = now - KEEP_FOR
    async with sessionmaker() as db:
        if not await OutboxRepository(db).anything_to_prune(before):
            return 0  # the usual night: no write lock for nothing
    removed = 0
    while True:
        async with sessionmaker() as db, write_transaction(db):
            calls, rows = await OutboxRepository(db).prune_calls(before, calls_per_batch)
            await db.commit()
        removed += rows
        if calls < calls_per_batch:
            break
    while True:
        async with sessionmaker() as db, write_transaction(db):
            rows = await OutboxRepository(db).prune_loose(before, rows_per_batch)
            await db.commit()
        removed += rows
        if rows < rows_per_batch:
            break
    return removed


def retry_delay(attempts: int) -> timedelta:
    """30 s, 1 min, 2 min, ... doubling after each failed attempt, at most an hour."""
    delay: timedelta = FIRST_RETRY * 2 ** max(attempts - 1, 0)
    return min(delay, LONGEST_RETRY)


def outage_delay(age: timedelta) -> timedelta:
    """How long a row waits after the channel was unavailable: a quarter of its age, at least
    30 seconds and at most 5 minutes. It grows with the outage, but doesn't need an attempt
    count, because an outage doesn't use up attempts."""
    return min(max(age / 4, FIRST_RETRY), LONGEST_OUTAGE_RETRY)


def asked_wait(exc: BaseException) -> timedelta:
    """How long the channel asked to wait, from a numeric ``retry_after`` (seconds) on the
    exception, such as Slack's Retry-After. Zero when it didn't ask; at most an hour."""
    seconds = getattr(exc, "retry_after", None)
    if isinstance(seconds, bool) or not isinstance(seconds, int | float) or not seconds > 0:
        return timedelta(0)
    return timedelta(seconds=min(float(seconds), LONGEST_RETRY.total_seconds()))


@dataclass
class DrainResult:
    delivered: int = 0
    retrying: int = 0
    failed: int = 0
    superseded: int = 0
    held: int = 0
    skipped: int = 0
    """Direct messages closed unsent because their member is on the web app (spec 6.15)."""
    stopped: bool = False
    """The channel was unavailable, so the pass ended early."""


async def drain(
    sessionmaker: async_sessionmaker[AsyncSession], channel: Channel, clock: Clock, *, limit: int = BATCH
) -> DrainResult:
    """Deliver what's due, oldest first. Safe to run concurrently with itself, in this process
    or another, though the scheduler also serializes its own drains (``scheduler.runner``)."""
    result = DrainResult()
    async with sessionmaker() as db:
        repo = OutboxRepository(db)
        blocked: set[int] = set()
        switched_off: set[int] = set()  # households whose web app switch this pass found off
        guests: dict[int, frozenset[int]] = {}  # each household's guests, read once a pass
        for entry in await repo.due(limit, clock()):
            if not await _may_send(repo, entry, blocked, clock()):
                continue
            token = secrets.token_hex(16)
            now = clock()
            claimed = await repo.claim(entry.id, token, now=now, until=now + LEASE)
            # Deliver the row as claimed, not as listed: an update may have coalesced into it
            # since. Updates never coalesce into a claimed row, so this read is final for this
            # attempt; a correction may still trim a badge post, which a retry reads anew.
            current = await repo.get(entry.id) if claimed else None
            await db.commit()
            settled = current is not None and await _deliver(
                db, channel, current, token, clock, result, switched_off, guests
            )
            if result.stopped:
                break
            if not settled and entry.creates_message and entry.event_id is not None:
                blocked.add(entry.event_id)
    return result


async def _may_send(repo: OutboxRepository, entry: OutboxEntry, blocked: set[int], now: datetime) -> bool:
    """Whether ``entry`` may go now. A post that creates a message holds back its event's later
    rows until it lands; direct messages and other posts hold nothing back. An update also waits
    while an earlier update to the same message is in a channel's hands."""
    if entry.event_id is not None:
        if entry.event_id in blocked:
            return False
        first = await repo.first_pending_post(entry.household_id, entry.event_id)
        if first is not None and first < entry.id:  # an earlier message post is waiting or out
            blocked.add(entry.event_id)
            return False
    return not (entry.is_update and await repo.older_update_in_flight(entry, now))


async def _deliver(
    db: AsyncSession,
    channel: Channel,
    entry: OutboxEntry,
    token: str,
    clock: Clock,
    result: DrainResult,
    switched_off: set[int],
    guests: dict[int, frozenset[int]],
) -> bool:
    """Deliver one claimed row. True once it's settled: delivered, superseded, skipped, or given up."""
    repo = OutboxRepository(db)
    try:
        notification = from_payload(entry.kind, entry.payload)
    except PayloadError as exc:
        log.error("undeliverable notification", extra=_about(entry))
        await _record_failure(db, entry, token, str(exc), clock, result, final=True)
        return True
    if entry.is_update and await repo.newer_update_exists(entry):
        # A later update carries newer state; sending this one could only overwrite it.
        await repo.delivered(entry.id, token, now=clock(), ref=None, note=SUPERSEDED)
        await db.commit()
        result.superseded += 1
        log.info("notification closed", extra=_about(entry, note=SUPERSEDED))
        return True
    current = await as_it_stands(db, notification)
    if isinstance(current, TOLD_ONCE) and await repo.newer_to_member(entry, current.member.id):
        current = TOLD_AGAIN  # one message about going out (#57), or the latest meal time (#439)
    if isinstance(current, MealTimeChanged):
        current = as_last_heard(
            current, await repo.earlier_to_member(entry, current.member.id, knows=current.recipient_id)
        )
    if not isinstance(current, str) and await _uninvited(db, entry, current, guests):
        current = INVITATION_GONE
    if isinstance(current, str):
        # Called off (or started again) since this row was queued, perhaps while a drainer held
        # it and the channel failed or held it: "You're cooking" must not follow "It's off".
        # Likewise "Are you in?" must not follow the call's move to a vote.
        await repo.delivered(entry.id, token, now=clock(), ref=None, note=current)
        await db.commit()
        result.superseded += 1
        log.info("notification closed", extra=_about(entry, note=current))
        return True
    notification = current
    on_web_app = await _skipped(db, entry, notification, switched_off)
    if on_web_app is not None:
        await repo.delivered(entry.id, token, now=clock(), ref=None, note=SKIPPED_WEB_APP)
        await db.commit()
        result.skipped += 1
        # A member nobody has linked to Slack may not know they get nothing outside the web pages.
        # Without Slack, that's everyone, as expected (#503).
        unlinked = on_web_app.slack_user_id is None and not on_web_app.slack_off
        level = logging.WARNING if unlinked else logging.INFO
        log.log(level, "notification closed", extra=_about(entry, note=SKIPPED_WEB_APP, recipient_id=on_web_app.id))
        return True
    if clock() - entry.updated_at > MAX_AGE:
        log.error("notification expired", extra=_about(entry, attempts=entry.attempts))
        await _record_failure(db, entry, token, EXPIRED, clock, result, final=True)
        return True
    try:
        ref, skipped = await _send(repo, channel, entry, notification)
    except HeldDelivery as exc:
        until = clock() + max(asked_wait(exc), MIN_HOLD)
        released = await repo.release(entry.id, token, until=until, note=f"{type(exc).__name__}: {exc}")
        await db.commit()
        if released:
            result.held += 1
        else:
            log.warning("outbox claim expired during delivery", extra=_about(entry))
        return False
    except ChannelUnavailable as exc:
        # An outage isn't this row's fault: give the claim back without counting the attempt,
        # so the row outlasts the outage (until MAX_AGE) instead of using up its attempts.
        result.stopped = True
        age = clock() - entry.updated_at
        until = clock() + max(outage_delay(age), asked_wait(exc))
        released = await repo.release(entry.id, token, until=until, note=f"{type(exc).__name__}: {exc}")
        await db.commit()
        if released:
            result.retrying += 1
            log.warning("notification delivery failed, channel unavailable", extra=_about(entry))
        else:
            log.warning("outbox claim expired during delivery", extra=_about(entry))
        return False
    except Exception as exc:
        # A permanent error won't get better with retries. Otherwise retry until the last
        # attempt; the claim already counted this one.
        final = isinstance(exc, PermanentDeliveryError) or entry.attempts >= MAX_ATTEMPTS
        error = f"{type(exc).__name__}: {exc}"
        await _record_failure(db, entry, token, error, clock, result, final=final, at_least=asked_wait(exc))
        return final
    note = (NO_MESSAGE if notification.is_update else NO_THREAD) if skipped else None
    if not await repo.delivered(entry.id, token, now=clock(), ref=ref, note=note):
        log.warning("outbox claim expired during delivery", extra=_about(entry))
    await db.commit()
    result.delivered += 1
    where = {"channel_id": ref.channel_id, "message_ts": ref.message_id} if ref is not None else {}
    log.info("notification delivered", extra=_about(entry, note=note, **where))
    return True


def _about(entry: OutboxEntry, **more: object) -> dict[str, object]:
    """A delivery line's fields (#75): the row, its call, its kind, and ``more``. A posted
    message's ``channel_id`` and ``message_ts`` (Slack's ``ts``) match the line to the message."""
    fields = {"outbox_id": entry.id, "event_id": entry.event_id, "kind": entry.kind, **more}
    return {key: value for key, value in fields.items() if value is not None}


async def _uninvited(
    db: AsyncSession, entry: OutboxEntry, notification: Notification, guests: dict[int, frozenset[int]]
) -> bool:
    """Whether ``notification`` is a direct message to a guest about a call they're not on any more:
    taken off it, or removed by an admin (#514). They hear nothing more about it, as with pushes
    (#437). ``guests`` keeps each household's guests for the pass, so a member's message reads
    nothing about them. A message to a member about their guest goes by the member."""
    recipient = notification.recipient_id
    if recipient is None or notification.is_update or call_of(notification) is None:
        return False
    if entry.household_id not in guests:
        guests[entry.household_id] = await MemberRepository(db).guest_ids(entry.household_id)
    if recipient not in guests[entry.household_id]:
        return False
    return not await invited(db, entry.household_id, recipient, notification)


async def _skipped(
    db: AsyncSession, entry: OutboxEntry, notification: Notification, switched_off: set[int]
) -> Member | None:
    """The member ``notification`` is a direct message to, when it's to skip because they're on
    **Web app** while their household has the web app on (spec 6.15); otherwise None. Channel
    posts and updates are never skipped.

    A switch found off stays off for the rest of the pass (``switched_off``), so a pass with it
    off reads one setting and nothing else. A switch found on is read again for each message, so
    turning it off mid-pass sends the rest. If either read fails, the message goes to the channel,
    as if the switch were off: a lost reminder is worse than a Slack message the member didn't
    want."""
    recipient = notification.recipient_id
    household_id = entry.household_id
    if recipient is None or notification.is_update or household_id in switched_off:
        return None
    try:
        if not await web_app.web_app_enabled(db, household_id):
            switched_off.add(household_id)
            return None
        member = await MemberRepository(db).get(household_id, recipient)
    except Exception:
        log.warning(
            "web app switch or member unreadable; sending as if it were off",
            extra=_about(entry, recipient_id=recipient),
            exc_info=True,
        )
        await db.rollback()
        return None
    return member if member is not None and web_app.slack_skips(member) else None


async def as_it_stands(db: AsyncSession, notification: Notification) -> Notification | str:
    """``notification`` as it's true now, just before a drainer sends it, or why it's no longer
    worth sending. One check answers both, so what goes is what was checked.

    A row in ``CALL_OFF_SUPERSEDES`` is overtaken when its call was called off or has started a
    newer run since it was queued; a row in ``STEP_BOUND``, also when the call has left the states
    its step is in. A row in ``COORDINATORS_OWN`` also when its member no longer coordinates, or
    when what it asks them to choose is settled (#515), and a ``MealTimeChanged`` also when the time
    it names isn't the call's any more (#514). A guest's invitation goes only while answers are open
    on its run (``push.invitation_stale``). Whether a guest is still invited is each drainer's own
    check (``_uninvited`` here). A ``BadgesEarned`` row is overtaken once a
    correction took back every badge of every member it names (``announcements.take_back``), as
    revision 0028 deletes one: members counted in ``more_people`` alone aren't a post.

    An ``AssignmentMade`` names only the roles its member still has (#331), so a hand-off of
    coordinating, or a pickup gone to someone else, still leaves them told what they do. With none
    left, it's overtaken: a retry must never say "You're picking up" after "You're off it". A
    ``GoingOutNominated`` names a live place, if it's still for its member (#57, ``_nominated``).
    Anything else goes unchanged. The push drainer (``services.push``) follows the same rules for
    a direct message."""
    if isinstance(notification, BadgesEarned):
        return notification if notification.news else TAKEN_BACK
    if isinstance(notification, GuestInvited):
        return await _invitation(db, notification)
    if notification.kind not in CALL_OFF_SUPERSEDES and notification.kind not in STEP_BOUND:
        return notification
    if isinstance(
        notification, ScheduleChanged | GuestJoined | LinkNeeded | MonthlyRecap
    ):  # pragma: no cover - not one the sets above name
        return notification
    event = await EventRepository(db).get(notification.event.household_id, notification.event.id)
    if event is None or event.run != notification.event.run:
        return SUPERSEDED_BY_CALL_OFF
    if event.state is EventState.CANCELLED and notification.kind in CALL_OFF_SUPERSEDES:
        return SUPERSEDED_BY_CALL_OFF
    steps = STEP_BOUND.get(notification.kind)
    if steps is not None and event.state not in steps:
        return SUPERSEDED_BY_CALL_OFF if event.state is EventState.CANCELLED else SUPERSEDED_BY_PROGRESS
    if isinstance(notification, COORDINATORS_OWN) and event.coordinator_id != notification.recipient_id:
        return SUPERSEDED_BY_PROGRESS  # they handed it off, said out, or were deactivated since (#179, #515)
    if isinstance(notification, MealTimeChanged) and event.meal_time != notification.decision.meal_time:
        return TIME_MOVED_ON
    if isinstance(notification, RolesToChoose) and event.roles_due_at is None:
        return SUPERSEDED_BY_PROGRESS  # the roles are chosen (#515)
    if isinstance(notification, GoingOutToChoose) and not event.choosing_going_out:
        return SUPERSEDED_BY_PROGRESS  # the tie is settled (#515)
    if isinstance(notification, GoingOutNominated):
        return _nominated(await cc.load(db, event), notification) or SUPERSEDED_BY_PROGRESS
    if isinstance(notification, AssignmentMade) and notification.roles:
        held = await _roles_held(db, notification)
        return replace(notification, roles=held) if held else SUPERSEDED_BY_ROLE_MOVE
    return notification


async def _invitation(db: AsyncSession, notification: GuestInvited) -> GuestInvited | str:
    """``notification``, or why it's no longer worth sending: answers closed, the call was called
    off, or it started again (#437, #514)."""
    info = notification.event
    event = await EventRepository(db).get(info.household_id, info.id)
    stale = invitation_stale(info, event.state if event else None, event.run if event else None)
    return notification if stale is None else stale


def as_last_heard(
    notification: MealTimeChanged, earlier: Iterable[tuple[dict[str, Any], bool]]
) -> MealTimeChanged | str:
    """``notification`` saying the time its member last heard as ``was`` (#439), or why it's no
    longer worth sending. ``earlier`` is each earlier message of its kind about its call, oldest
    first, that was to them, with whether it reached them: on one path, Slack or a device, so each
    path says what that path told them. It also has the ones to others about a change they made
    themselves, which count as reaching them: they know the time they set (#514).

    They start out knowing the oldest one's ``was``, and then each one that reached them names the
    time they know. One whose ``was`` isn't the time the message before it named follows a change
    nobody was messaged about, because they made it: they knew that ``was``. Messages about another
    run don't count. When the time they know is the one this message names, nothing changed for
    them: it closes unsent, so a change and its undoing before either went tell nobody. It assumes
    one instance (the supported setup): a message another process is still sending doesn't count
    yet."""
    told: list[tuple[MealTimeChanged, bool]] = []
    for payload, reached in earlier:
        try:
            found = from_payload(MealTimeChanged.kind, payload)
        except PayloadError:  # pragma: no cover - a row this drainer wrote
            continue
        if isinstance(found, MealTimeChanged) and found.event.run == notification.event.run:
            told.append((found, reached))
    told.append((notification, False))
    last = before = told[0][0].was
    for found, reached in told:
        if found.was != before:
            last = found.was
        before = found.decision.meal_time
        if reached:
            last = before
    if last == notification.decision.meal_time:
        return AS_LAST_HEARD
    return replace(notification, was=last)


def _nominated(ctx: CallContext, notification: GoingOutNominated) -> GoingOutNominated | None:
    """``notification`` as it's true now (#57): unchanged while its nomination is live, and about
    the earliest live one once its own was taken back or its nominator isn't in, since a later
    place messages nobody itself. None when none is live, that one is its member's own, or the
    member isn't in at home any more (``call_context.hears_nominations``)."""
    if not cc.hears_nominations(ctx, notification.member.id):
        return None
    live = ctx.live_nominations
    if any(n.id == notification.nomination_id for n in live):
        return notification
    first = min(live, key=lambda n: n.id, default=None)
    if first is None or first.member_id == notification.member.id:
        return None
    by, place = ctx.person(first.member_id), cc.nomination_place(ctx, first)
    return replace(notification, by=by, place=place, nomination_id=first.id)


async def _roles_held(db: AsyncSession, notification: AssignmentMade) -> tuple[AssignmentRole, ...]:
    """The roles ``notification`` names that its member still has, in its order."""
    event = notification.event
    assignments = await AssignmentRepository(db).for_event(event.household_id, event.id)
    theirs = {a.role for a in assignments if a.member_id == notification.member.id}
    return tuple(role for role in notification.roles if role in theirs)


async def _send(
    repo: OutboxRepository, channel: Channel, entry: OutboxEntry, notification: Notification
) -> tuple[MessageRef | None, bool]:
    """Call the channel. Returns the new message's ref, and whether the row had no message to
    update or, for a reply that ``needs_thread``, none to thread under."""
    if notification.is_update:
        target = await repo.message_ref(entry.household_id, entry.message_key or "")
        if target is None:
            return None, True  # the post failed for good, or the channel keeps no refs
        await channel.update(target, notification)
        return None, False
    thread = await repo.message_ref(entry.household_id, entry.thread_key) if entry.thread_key else None
    if thread is None and notification.needs_thread:
        return None, True
    delivered = await channel.deliver(notification, thread=thread)
    return delivered.ref, False


async def _record_failure(
    db: AsyncSession,
    entry: OutboxEntry,
    token: str,
    error: str,
    clock: Clock,
    result: DrainResult,
    *,
    final: bool,
    at_least: timedelta = timedelta(0),
) -> None:
    now = clock()
    attempts = entry.attempts
    wait = min(max(retry_delay(attempts), at_least), LONGEST_RETRY)
    retry_at: datetime | None = None if final else now + wait
    await OutboxRepository(db).failed(entry.id, token, error=error, retry_at=retry_at, now=now)
    await db.commit()
    if final:
        result.failed += 1
        log.error("notification delivery gave up", extra=_about(entry, attempts=attempts))
    else:
        result.retrying += 1
        log.warning("notification delivery failed", extra=_about(entry, attempts=attempts))
