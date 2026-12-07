# SPDX-License-Identifier: AGPL-3.0-or-later
"""Slack interactions: buttons, modals, the App Home, and the slash command (spec section 10,
docs/channels.md "Interactions"). The command is ``/dinnerbell`` unless
``DINNERBELL_SLACK_COMMAND`` names another, such as ``/dinnerbell-test`` on a test instance.

Every handler acknowledges Slack first, inside its 3-second window, and does the work in a
tracked task. Before acting it checks the payload's workspace, where a button was pressed,
and that the Slack user is an active member (spec 13.5). Each action calls one service. The
services check every rule and scope every ID to the member's household, so a tampered value
can only name something the member could act on anyway.

Errors the services raise for people are shown back as ephemeral messages (or on the Home tab
when the button was there). Anything else is a bug: it's logged, and the member is told to try
again. Logs carry member and event IDs only (SEC-5), never a ``response_url``.

An answer or an offer tapped on the call message gets a Your answer card back: an ephemeral
showing the person's own choices (``messages.your_answer``). A tap on the card replaces it in
place through that tap's ``response_url``, and a tap on the reminder edits the reminder with
``chat.update``. A tap on the call message can't do either: its ``response_url`` would rewrite
the call for everyone, and Slack can't edit an ephemeral any other way, so it posts a new card.
Nothing about cards is stored; each is drawn from the person's response.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from enum import Enum
from typing import Any

from slack_bolt.async_app import AsyncApp
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dinnerbell import __version__
from dinnerbell.channels.slack import ids
from dinnerbell.channels.slack.api import SlackApi, SlackUnavailable, refusal, refused_blocks
from dinnerbell.channels.slack.blocks import (
    Directory,
    Mrkdwn,
    actions,
    as_mrkdwn,
    button,
    day_label,
    escape,
    instance_banner,
    link,
    local_clock,
    section,
    version_line,
    version_link,
    with_version_footer,
)
from dinnerbell.channels.slack.messages import (
    ROLE_PHRASES,
    CardGuest,
    Message,
    RenderContext,
    card_live,
    going_out_refusal,
    join_late_vote_prompt,
    labelled,
    posted_reply,
    reminder_message,
    schedule_reply,
    started_reply,
    your_answer,
    your_answer_text,
)
from dinnerbell.channels.slack.views import (
    ADJUST_BLOCKS,
    FormError,
    HomeLinks,
    InviteInput,
    NominationInput,
    ProposalInput,
    adjust_modal,
    adjust_opened,
    art_wanted,
    assign_modal,
    away_modal,
    cancel_modal,
    close_modal,
    decision_time_modal,
    details_modal,
    feedback_modal,
    going_out_card,
    going_out_modal,
    held_badges,
    home_view,
    invite_modal,
    log_modal,
    named_place_errors,
    nominate_modal,
    offer_modal,
    parse_adjust,
    parse_assign,
    parse_away,
    parse_cancel,
    parse_decision_time,
    parse_details,
    parse_feedback,
    parse_invite,
    parse_log,
    parse_nomination,
    parse_offer,
    parse_proposal,
    pick_modal,
    proposal_modal,
)
from dinnerbell.config import is_test_instance
from dinnerbell.domain import going_out as going_out_rules
from dinnerbell.domain import labels
from dinnerbell.domain.catalog import Mode
from dinnerbell.domain.events import (
    CHOOSING_GOING_OUT,
    GUESTS_DONT,
    LEAD_ROLE,
    MODE_ROLES,
    STALE_CALL,
    AssignmentRole,
    EventRuleViolation,
    EventState,
    IllegalTransition,
    InvalidResponse,
    JoinLateFirst,
    Response,
    RoleOffer,
    Status,
    Window,
    check_can_break_tie,
    check_can_cancel,
    check_can_choose_roles,
    check_can_close_window,
    check_can_lock,
    check_can_move_decision_time,
    check_can_respond,
    check_expected_window,
    check_run,
    friendly,
)
from dinnerbell.domain.feedback import InvalidFeedback
from dinnerbell.domain.guests import REFUSED, GuestAction
from dinnerbell.domain.labels import LATE_VOTE_NOTE
from dinnerbell.domain.meals import InvalidMeal, Slot
from dinnerbell.domain.members import Member, Role
from dinnerbell.domain.notifications import (
    DecisionInfo,
    GuestInvited,
    MessageRef,
    PermanentDeliveryError,
    PersonInfo,
    ResponseReminder,
)
from dinnerbell.domain.offers import OfferPath
from dinnerbell.logs import member_id_var, start_unit
from dinnerbell.services import (
    activity,
    away,
    calls,
    coordinator,
    discard,
    event_views,
    feedback,
    going_out,
    guests,
    meals,
    offers,
    outbox,
    slack_members,
    stats,
)
from dinnerbell.services import schedule as schedule_service
from dinnerbell.services.badge_art import held_list
from dinnerbell.services.badge_files import RETRY_PAUSES, BadgeFiles
from dinnerbell.services.clock import Clock
from dinnerbell.services.coordinator import Adjustment
from dinnerbell.services.errors import Forbidden, NotFound
from dinnerbell.services.event_views import EventView, TodayView
from dinnerbell.services.lifecycle import CallExists
from dinnerbell.services.offers import OfferForm, OfferInput
from dinnerbell.services.stats import MemberStats

log = logging.getLogger(__name__)

DEFAULT_COMMAND = "/dinnerbell"
ASSISTANT_OFF = "The assistant is turned off."
"""What a draft card's button says without the assistant (spec 6.14): nothing changes."""
SHOWN_ERRORS = (EventRuleViolation, InvalidResponse, InvalidFeedback, InvalidMeal, NotFound, Forbidden)
SLACK_ERRORS = (SlackUnavailable, PermanentDeliveryError)
UNKNOWN_USER = (
    "I don't know your Slack account yet. Sign in to Dinnerbell on the web with Slack once, "
    "or ask the admin to link you on the Members page."
)
INACTIVE = "Your Dinnerbell account is turned off. Ask the admin if that's a mistake."
JOIN_FIRST = "You're not in Dinnerbell yet. Open the Dinnerbell app's Home tab to join, or ask the admin."
"""What the commands that only link or describe the app (help, prefs, catalog, history, version)
answer someone Dinnerbell doesn't know. No URL, version, or schema revision."""
STALE = STALE_CALL
BROKEN = "That didn't work. Try again in a moment, or use the web."
OUT_OF_DATE = "That button is out of date. Try the latest message, or use the web."
WRONG_PLACE = "That button only works in the Dinnerbell channel."
WRONG_WORKSPACE = "This Dinnerbell belongs to another Slack workspace."
CONFIRM = {
    "respond_in": "You're in for {slot}. Thanks!",
    "respond_maybe": "Got it: you're a maybe for {slot}.",
    "respond_out": "Got it: you're out for {slot} this time.",
    ids.COORDINATE: "You're in, and coordinating {slot}. Thanks for steering!",
}
OFFERED = {
    RoleOffer.COOK: "Thanks! You're offering to cook. Tap again to take it back.",
    RoleOffer.PICKUP: "Thanks! You're offering to pick up. Tap again to take it back.",
    RoleOffer.ORDER: "Thanks! You're offering to order. Tap again to take it back.",
}
WITHDRAWN = {
    RoleOffer.COOK: "Got it: you're not offering to cook.",
    RoleOffer.PICKUP: "Got it: you're not offering to pick up.",
    RoleOffer.ORDER: "Got it: you're not offering to order.",
}
CALLED_OFF = "You called off {slot} for {day}."
CLOSED = {Window.RESPOND: "Responses are closed for {slot}.", Window.VOTE: "Voting is closed for {slot}."}
MOVED = "Voting now closes at {at}."
"""The reply to moving the decision time (#198); one moved into the past says ``CLOSED`` instead."""
MOVED_IN_TIE = "The decision time is now {at}."
"""The same while someone chooses after a tie on going out (#57); one moved into the past says
``labels.choosing_ended`` instead."""
VOTED = "Vote counted. Tap Vote again to take it back."
SHUFFLED = "Shuffled: {replaced} replaced. Everyone sees the new set."
ASSIGNED = "Assigned. {name} is told."
ASSIGNED_NOBODY = "Assigned."
WAY_SET: dict[Mode | None, str] = {
    Mode.PICKUP: "It's pickup if it wins.",
    Mode.DELIVERY: "It's delivery if it wins.",
    None: "It's either way again. If it wins, pickup or delivery gets chosen then.",
}
"""The reply to setting a takeout pick's way while voting (#178), or clearing it (#212)."""
ADJUSTED_NOTHING = "Nothing changed."
NOBODY_IN = "Nobody's in, so there's nobody to assign."
JOINED_LATE = "You're in for {slot}, joining late. {vote}"
ALREADY_IN = "You're in for {slot} already."
LATE_VOTED = "You're in for {slot}, joining late, and your vote is in. {vote} Tap Vote again to take it back."
"""``vote`` is ``labels.LATE_VOTE_NOTE`` for their answer now (``_late_vote``)."""
LATE_SWITCHED = {
    (ids.LateSwitch.TAKING_PART, True): "{name} is taking part again.",
    (ids.LateSwitch.TAKING_PART, False): "{name} is out for this call now, and they've been told.",
    (ids.LateSwitch.VOTE_COUNTS, True): "{name}'s vote counts now.",
    (ids.LateSwitch.VOTE_COUNTS, False): "{name}'s vote doesn't count now.",
}
UNVOTED = "Vote taken back."
GOING_OUT_SAID = {
    True: "You're in, and you'd go out. Thanks!",
    False: "You're in, at home. Thanks!",
}
"""The reply to **Go out** and **In, at home**, from when In was two buttons (#57)."""
WOULD_GO_OUT = {
    True: "Thanks! You'd go out. Tap again to take it back.",
    False: "Got it: you'd eat at home.",
}
"""Home's line for **I'll go out**, turned on or off (#57)."""
SWITCHED_OUT = "Thanks! You'd go out. To change that, tap Answer on the call."
"""The reply to **I'll go out** on the message about a nomination."""
NOMINATED = "Place nominated. You're in, and you'd go out."
TAKEN_BACK = "Nomination taken back. Your answer stays as it is."
CHOSEN = {True: "The household is going out.", False: "The household is eating at home."}
FEEDBACK_SAVED = "Thanks for the feedback! Only you see it."
FEEDBACK_NONE = "Got it: no feedback from you on this meal."
SETTLE_TIMEOUT_SECONDS = 10.0
Ack = Callable[..., Awaitable[None]]


SEEN_TRIGGERS = 2048
"""How many trigger IDs ``Recent`` keeps. The oldest go first, so memory stays bounded."""
SEEN_FOR = timedelta(minutes=10)
"""How long a trigger ID counts as seen. Slack redelivers within seconds of a reconnect."""
TOGGLE_PAUSE = timedelta(seconds=2)
"""A second tap of the same toggle button by the same person within this long is a double tap."""
DOUBLE_TAP = "Got it, that's already counted. Tap again in a moment to undo."
TRY_LATER = "Try again in a few minutes."
STRANGER_TAPS = 5
STRANGER_WINDOW = timedelta(minutes=5)
"""How often one Slack user Dinnerbell doesn't know can make the app answer them."""


class Recent:
    """In-memory and per process: the trigger IDs of interactions already taken, and the last time each
    person tapped each toggle. Slack redelivers an interaction after a reconnect with the same
    payload, so the same ``trigger_id``, and the shared Vote and offer buttons toggle: handling
    one twice would undo it. A restart loses all of it, which is fine: it only has to cover the
    seconds around a redelivery or a double tap. Past ``SEEN_TRIGGERS`` the oldest trigger ID is
    forgotten, so a redelivery of one that old would be handled again (it takes 2,048 other
    interactions, far longer than Slack waits to redeliver). An ID is recorded when handling
    starts, which also covers a concurrent redelivery, and forgotten if the handling fails, so a
    retry isn't taken for a duplicate."""

    def __init__(self) -> None:
        self.triggers: dict[str, datetime] = {}
        self.toggles: dict[tuple[str, str, str], datetime] = {}

    def trigger_seen(self, trigger: object, now: datetime) -> bool:
        """Whether this trigger ID was handled already. Remembers it if not."""
        if not isinstance(trigger, str) or not trigger:
            return False
        seen = self.triggers.get(trigger)
        if seen is not None and now - seen < SEEN_FOR:
            return True
        self.triggers.pop(trigger, None)
        self.triggers[trigger] = now
        while len(self.triggers) > SEEN_TRIGGERS:
            del self.triggers[next(iter(self.triggers))]  # dicts keep insertion order: the oldest
        return False

    def double_tap(self, user: str, action_id: str, value: object, now: datetime) -> bool:
        """Whether this person tapped this toggle a moment ago. Remembers the tap if not."""
        key = (user, action_id, str(value))
        last = self.toggles.get(key)
        if last is not None and now - last < TOGGLE_PAUSE:
            return True
        self.toggles = {k: t for k, t in self.toggles.items() if now - t < TOGGLE_PAUSE}
        self.toggles[key] = now
        return False

    def forget(self, trigger: object, tap: tuple[str, str, str] | None = None) -> None:
        """The handling failed: let a retry through."""
        if isinstance(trigger, str):
            self.triggers.pop(trigger, None)
        if tap is not None:
            self.toggles.pop(tap, None)


TOGGLES = frozenset({ids.VOTE, *ids.OFFER})
"""The buttons on a shared message that flip: a repeat undoes the first tap."""


@dataclass(frozen=True, slots=True)
class Source:
    """Who pressed something, and where: a channel or DM message, the Home tab, or a modal."""

    user_id: str
    channel_id: str | None = None
    home: bool = False


@dataclass(frozen=True, slots=True)
class Tap:
    """The message a button was on, from the payload's container: its ``ts``, whether it's an
    ephemeral, and the ``response_url`` Slack sent with the tap (checked by ``ids.response_url``).
    Never log the URL: it's a bearer capability for that message."""

    message_ts: str | None = None
    ephemeral: bool = False
    response_url: str | None = None
    thread_ts: str | None = None
    """The thread the message is in, when the container says so: where a reply in its place goes."""


@dataclass(frozen=True, slots=True)
class Reply:
    """A reply with a channel link or buttons, such as the one to starting a later day's call:
    ``message`` where the person acted, or ``notice``, plain words, on the Home tab, which
    shows replies as a line of text."""

    message: Message
    notice: str


class Published(Enum):
    """An action that published Home itself, inside its card lock, so ``_run`` doesn't again."""

    HOME = "home"


Done = str | Mrkdwn | Message | Reply | Published | None
"""What an action replies: a line of text (``Mrkdwn`` when it has a link), a message with a
channel link or buttons (never from Home), a ``Reply`` for both places, ``Published.HOME``, or
nothing."""


@dataclass(slots=True)
class _CardLock:
    """One person's card and reminder work on one call, one tap at a time. ``users`` counts the
    taps holding or waiting for it; the last one out drops it."""

    lock: asyncio.Lock
    users: int = 0


class Interactions:
    def __init__(
        self,
        api: SlackApi,
        *,
        sessionmaker: async_sessionmaker[AsyncSession],
        clock: Clock,
        base_url: str,
        channel_id: str,
        command: str = DEFAULT_COMMAND,
        instance_label: str = "",
        version: str = __version__,
        schema_revision: str,
        people: guests.SlackPeople | None = None,
        badge_files: BadgeFiles | None = None,
    ) -> None:
        self.api = api
        self.badge_files = badge_files
        self.people = people
        """Who may join from the channel (#38); None leaves joining to the web and the admin."""
        self.join_limiter = guests.JoinLimiter()
        self.stranger_limiter = guests.JoinLimiter(STRANGER_TAPS, STRANGER_WINDOW)
        """Per Slack user Dinnerbell doesn't know: how often the app answers them, so a loop of
        commands or Home opens can't spend the household's Slack rate limits."""
        self.recent = Recent()
        self.sessionmaker = sessionmaker
        self.clock = clock
        self.links = HomeLinks(base_url)
        self.channel_id = channel_id
        self.command = command
        """The slash command, as registered with Slack and named in replies."""
        self.instance_label = instance_label
        self.version = version
        """``Settings.version_label``, for ``version``, the help reply, and the Home footer."""
        self.schema_revision = schema_revision
        """The database's schema revision, read once at startup, for ``version``."""
        self.team_id: str | None = None
        """The workspace whose payloads are accepted. Until it's known, nothing is."""
        self.team_url = ""
        """The workspace's address, from ``auth.test``, for links to messages; empty until known."""
        self.tasks: set[asyncio.Task[None]] = set()
        self.dm_channels: dict[str, str] = {}
        """Slack user ID to the bot's DM with them, as conversations.open reported it."""
        self.card_locks: dict[tuple[str, int], _CardLock] = {}
        """Per (Slack user, event), while a tap holds or waits for it; see ``_card_lock``."""
        self.home_hint: Callable[[AsyncSession, Member], Awaitable[str | None]] | None = None
        """App Home's line about the optional assistant, when one is built (``SlackAssistant``)."""
        self.draft_tap: Callable[[Member, Source, str, object, Tap], Awaitable[Done]] | None = None
        """**Confirm** and **Cancel** on the assistant's draft cards, when it's built
        (``SlackAssistant.draft_tap``). Without it, a draft button says the assistant is off."""

    @property
    def any_time(self) -> bool:
        """On a test instance, a called-off call can start again at any time (#60)."""
        return is_test_instance(self.instance_label)

    # Wiring ------------------------------------------------------------------------------------

    def register(self, app: AsyncApp) -> None:
        """Route Slack's requests here. Bolt passes arguments by parameter name and can't call
        bound methods, so each route is a plain function."""

        async def link(ack: Ack) -> None:
            await ack()  # a link button opened the browser; there's nothing to do

        async def action(ack: Ack, body: dict[str, Any]) -> None:
            await ack()
            self._spawn(self._action(body))

        async def details(ack: Ack, body: dict[str, Any]) -> None:
            await self._submission(ack, body, "details")

        async def proposal(ack: Ack, body: dict[str, Any]) -> None:
            await self._submission(ack, body, "proposal")

        async def cancel(ack: Ack, body: dict[str, Any]) -> None:
            await self._submission(ack, body, "cancel")

        async def close(ack: Ack, body: dict[str, Any]) -> None:
            await self._submission(ack, body, "close")

        async def feedback_view(ack: Ack, body: dict[str, Any]) -> None:
            await self._submission(ack, body, "feedback")

        async def invite_view(ack: Ack, body: dict[str, Any]) -> None:
            await self._submission(ack, body, "invite")

        async def assign_view(ack: Ack, body: dict[str, Any]) -> None:
            await self._submission(ack, body, "assign")

        async def adjust_view(ack: Ack, body: dict[str, Any]) -> None:
            await self._submission(ack, body, "adjust")

        async def away_view(ack: Ack, body: dict[str, Any]) -> None:
            await self._submission(ack, body, "away")

        async def decision_time_view(ack: Ack, body: dict[str, Any]) -> None:
            await self._submission(ack, body, "decision_time")

        async def nominate_view(ack: Ack, body: dict[str, Any]) -> None:
            await self._submission(ack, body, "nominate")

        async def go_out_view(ack: Ack, body: dict[str, Any]) -> None:
            await self._submission(ack, body, "go_out")

        async def stay_in_view(ack: Ack, body: dict[str, Any]) -> None:
            await self._submission(ack, body, "stay_in")

        async def lock_view(ack: Ack, body: dict[str, Any]) -> None:
            await self._submission(ack, body, "lock")

        async def break_tie_view(ack: Ack, body: dict[str, Any]) -> None:
            await self._submission(ack, body, "break_tie")

        async def offer_view(ack: Ack, body: dict[str, Any]) -> None:
            await self._form_submission(ack, body, "offer")

        async def log_view(ack: Ack, body: dict[str, Any]) -> None:
            await self._form_submission(ack, body, "log")

        async def command(ack: Ack, body: dict[str, Any]) -> None:
            await self._command(ack, body)

        async def home_opened(body: dict[str, Any], event: dict[str, Any]) -> None:
            if event.get("tab") == "home" and self._team_ok(body.get("team_id")) and isinstance(event.get("user"), str):
                self._spawn(self._home(event["user"]))

        app.action(ids.LINK_PATTERN)(link)
        app.action(re.compile(r"^[a-z_]{1,40}(_[1-9])?$"))(action)
        app.view(ids.DETAILS_VIEW)(details)
        app.view(ids.PROPOSAL_VIEW)(proposal)
        app.view(ids.CANCEL_VIEW)(cancel)
        app.view(ids.CLOSE_VIEW)(close)
        app.view(ids.FEEDBACK_VIEW)(feedback_view)
        app.view(ids.INVITE_VIEW)(invite_view)
        app.view(ids.ASSIGN_VIEW)(assign_view)
        app.view(ids.ADJUST_VIEW)(adjust_view)
        app.view(ids.AWAY_VIEW)(away_view)
        app.view(ids.DECISION_TIME_VIEW)(decision_time_view)
        app.view(ids.NOMINATE_VIEW)(nominate_view)
        app.view(ids.GO_OUT_VIEW)(go_out_view)
        app.view(ids.STAY_IN_VIEW)(stay_in_view)
        app.view(ids.LOCK_VIEW)(lock_view)
        app.view(ids.BREAK_TIE_VIEW)(break_tie_view)
        app.view(ids.OFFER_VIEW)(offer_view)
        app.view(ids.LOG_VIEW)(log_view)
        app.command(self.command)(command)
        app.event("app_home_opened")(home_opened)

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        """Run ``work`` as its own task, with its own request ID and the ``slack`` channel on
        every line it logs, so one tap's lines group together (#75)."""
        context = contextvars.copy_context()
        context.run(start_unit, "slack")
        task = asyncio.get_running_loop().create_task(work, context=context)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def settle(self, limit: float = SETTLE_TIMEOUT_SECONDS) -> None:
        """Wait for work already acknowledged (and work it starts), for shutdown and tests.
        Gives up after ``limit`` seconds."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + limit
        while self.tasks and loop.time() < deadline:
            await asyncio.wait(set(self.tasks), timeout=deadline - loop.time())

    async def cancel_pending(self) -> None:
        """Cancel work still running after ``settle`` gave up, at shutdown."""
        pending = set(self.tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait(pending, timeout=1.0)

    # Checks ------------------------------------------------------------------------------------

    def _team_ok(self, team_id: object) -> bool:
        ok = self.team_id is not None and team_id == self.team_id
        if not ok:
            log.warning("slack payload from another workspace refused")
        return ok

    async def _member(self, source: Source) -> Member | None:
        """The active member or guest behind ``source``, or None after telling them why not.
        Someone in the channel whom Dinnerbell doesn't know is offered **Join Dinnerbell**
        instead, while joining from the channel is on (#38)."""
        async with self.sessionmaker() as db:
            member = await slack_members.member_for_slack_user(db, source.user_id)
        if member is None:
            log.info("slack user refused", extra={"member_id": None})
            await self._unknown(source)
            return None
        if not member.active:
            log.info("slack user refused", extra={"member_id": member.id})
            await self.tell(source, INACTIVE, member=None)
            return None
        member_id_var.set(member.id)  # on every line this tap logs from here on
        return member

    # Joining from the channel (#38, option A) ---------------------------------------------------

    async def _joinable(self) -> bool:
        if self.people is None:
            return False
        async with self.sessionmaker() as db:
            return await guests.joining_open(db)

    async def _unknown(self, source: Source) -> None:
        """Someone Dinnerbell doesn't know tapped, opened Home, or ran the command: offer to join,
        or say to ask the admin while joining is off. Each Slack user gets a few answers per window;
        after that they get none, so a loop of commands costs the app no Slack calls."""
        if not self.stranger_limiter.allow(source.user_id, self.clock()):
            log.info("slack user Dinnerbell doesn't know is over the limit")
            if source.home and self.stranger_limiter.first_refusal(source.user_id):
                # Once per window, so the tab isn't left blank. Further opens cost no Slack call.
                view = {"type": "home", "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": TRY_LATER}}]}
                try:
                    await self.api.publish_home(source.user_id, view)
                except SLACK_ERRORS as exc:
                    log.warning("slack reply failed", extra={"error": str(exc)})
            return
        if not await self._joinable():
            await self.tell(source, UNKNOWN_USER, member=None)
            return
        message = join_offer_message()
        try:
            if source.home:
                blocks = list(message.blocks)
                if self.instance_label:
                    blocks.insert(0, instance_banner(self.instance_label))
                view = with_version_footer({"type": "home", "blocks": blocks}, self.version, self.instance_label)
                await self.api.publish_home(source.user_id, view)
                return
            if source.channel_id is not None:
                try:
                    await self.api.ephemeral(source.channel_id, source.user_id, message.text, message.blocks)
                    return
                except SLACK_ERRORS:
                    pass  # not in that channel: a direct message instead
            await self.api.post(source.user_id, message.payload())
        except SLACK_ERRORS as exc:
            log.warning("slack reply failed", extra={"error": str(exc)})

    async def _join(self, source: Source) -> None:
        """**Join Dinnerbell**: check with Slack that this is a real person of the workspace in
        the channel, and join them as a guest (``guests.join``). Rate-limited per Slack user."""
        user, now = source.user_id, self.clock()
        refused: guests.NotJoinable | None = None
        person: guests.SlackPerson | guests.NotJoinable | None = None
        if not self.join_limiter.allow(user, now):
            if not self.join_limiter.first_refusal(user):
                return  # told once this window already; stay quiet
            refused = guests.NotJoinable.TOO_MANY
        elif self.people is None or not await self._joinable():
            refused = guests.NotJoinable.OFF
        else:
            person = await self.people.person(user)
            if isinstance(person, guests.NotJoinable):
                refused = person
        if refused is not None or not isinstance(person, guests.SlackPerson):
            reason = refused or guests.NotJoinable.UNAVAILABLE
            async with self.sessionmaker() as db:
                await guests.record_refusal(db, user, reason, via="slack", now=now)
            await self.tell(source, guests.JOIN_REFUSALS[reason], member=None)
            return
        try:
            async with self.sessionmaker() as db:
                joined = await guests.join(db, person, via="slack", now=now)
        except guests.JoinRefused as exc:
            await self.tell(source, str(exc), member=None)
            return
        await self.tell(
            Source(user, home=source.home) if source.home else source, JOINED[joined.joined_as], member=joined.member
        )
        if not source.home:
            try:
                await self.publish_home(user, joined.member)
            except SLACK_ERRORS as exc:
                log.warning("slack home publish failed", extra={"error": str(exc)})

    async def _is_their_dm(self, source: Source) -> bool:
        """True when ``source.channel_id`` is the bot's direct message with ``source.user_id``.
        Asks Slack once per user; any trouble asking counts as no."""
        user, channel = source.user_id, source.channel_id
        if user not in self.dm_channels:
            try:
                found = await self.api.dm_channel(user)
            except SLACK_ERRORS as exc:
                log.warning("slack dm check failed", extra={"error": str(exc)})
                return False
            if found is None:
                return False
            self.dm_channels[user] = found
        return self.dm_channels[user] == channel

    def _message_source(self, body: dict[str, Any]) -> Source | None:
        """Where a block action came from, or None if from somewhere it shouldn't be. A
        message's channel must be the household channel or look like a direct message; the
        caller then checks that a direct message is the bot's own with this user."""
        user = _get(body, "user", "id")
        if not isinstance(user, str):
            return None
        container = body.get("container") or {}
        if container.get("type") == "view":
            if _get(body, "view", "type") == "home":
                return Source(user, home=True)
            return None
        channel = container.get("channel_id") or _get(body, "channel", "id")
        if channel == self.channel_id or (ids.is_channel_id(channel) and str(channel).startswith("D")):
            return Source(user, channel_id=str(channel))
        return Source(user, channel_id=None)

    # Replies -----------------------------------------------------------------------------------

    async def tell(self, source: Source, text: str | Mrkdwn, *, member: Member | None) -> None:
        """Say something only ``source.user_id`` sees: on their Home tab if they were there,
        else an ephemeral message where they acted, else a direct message. Plain ``text`` is
        escaped, as service messages can quote what people typed; ``Mrkdwn`` is shown as it is."""
        try:
            if source.home:
                if member is None:  # nobody to draw a Home for: just the words
                    view = {
                        "type": "home",
                        "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": as_mrkdwn(text)}}],
                    }
                    await self.api.publish_home(source.user_id, view)
                    return
                await self.publish_home(source.user_id, member, notice=text)
                return
            safe = as_mrkdwn(text)
            if source.channel_id is not None:
                try:
                    await self.api.ephemeral(source.channel_id, source.user_id, safe)
                    return
                except SLACK_ERRORS:
                    pass  # not in that channel, for example; fall back to a direct message
            # Unlabelled, like ephemerals: it answers something the person just did in this app.
            await self.api.post(source.user_id, {"text": safe})
        except SLACK_ERRORS as exc:
            log.warning("slack reply failed", extra={"error": str(exc)})

    async def _reply(self, source: Source, message: Message, member: Member) -> None:
        """A private reply with blocks: an ephemeral in the household channel, where its
        buttons work, or else a direct message, where they work too."""
        try:
            if source.channel_id == self.channel_id:
                try:
                    await self.api.ephemeral(source.channel_id, source.user_id, message.text, message.blocks)
                    return
                except SLACK_ERRORS:
                    pass  # fall back to a direct message
            await self.api.post(source.user_id, message.payload())
        except SLACK_ERRORS as exc:
            log.warning("slack reply failed", extra={"error": str(exc), "member_id": member.id})

    async def publish_home(self, user_id: str, member: Member | None, notice: str | Mrkdwn | None = None) -> None:
        if member is None:
            view: dict[str, Any] = {
                "type": "home",
                "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": as_mrkdwn(notice or UNKNOWN_USER)}}],
            }
            if self.instance_label:
                view["blocks"].insert(0, instance_banner(self.instance_label))
        else:
            async with self.sessionmaker() as db:
                today = await event_views.today_view(db, member, now=self.clock(), any_time=self.any_time)
                awaiting = await feedback.awaiting(db, member, now=self.clock())
                badges = await self._badges(db, member)
                picks = await self._picks_links(db, member, today)
                hint = await self.home_hint(db, member) if self.home_hint and member.is_member else None
            fresh: set[str] = set()
            art = await self._badge_art(member, badges, fresh)
            picture = await self._badge_picture(member, badges, fresh)

            def build(art: dict[tuple[str, str], str], picture: str | None) -> dict[str, Any]:
                return home_view(
                    today,
                    self.links,
                    notice,
                    label=self.instance_label,
                    awaiting=awaiting,
                    guest=member.is_guest,
                    member_id=member.id,
                    badges=badges,
                    badge_art=art,
                    badge_composite=picture,
                    picks=picks,
                    assistant_hint=hint,
                )

            try:
                await self.api.publish_home(
                    user_id, with_version_footer(build(art, picture), self.version, self.instance_label)
                )
            except PermanentDeliveryError as exc:
                if not (art or picture) or self.badge_files is None or not refused_blocks(exc):
                    raise
                # Slack may refuse a file ID, such as one deleted in Slack, or one it hasn't
                # finished processing. A file uploaded just now gets up to two more tries after a pause,
                # with the cache untouched. Otherwise show the text instead, so Home still draws, and
                # only if that works forget the files, so the next view uploads again. If the text is
                # refused too, the art wasn't the cause, so the cache stays.
                extra: dict[str, Any] = {"member_id": member.id}
                log.warning(
                    "slack refused badge art (%s: %s)%s",
                    exc.code,
                    exc.detail,
                    "; retrying" if fresh else "",
                    extra=extra | refusal(exc),
                )
                for attempt, pause in enumerate(RETRY_PAUSES if fresh else (), 1):
                    await self.badge_files.pause(pause)
                    try:
                        await self.api.publish_home(
                            user_id, with_version_footer(build(art, picture), self.version, self.instance_label)
                        )
                    except PermanentDeliveryError as again:
                        if not refused_blocks(again):
                            raise
                        log.warning(
                            "slack refused badge art again (retry %d of %d: %s: %s)",
                            attempt,
                            len(RETRY_PAUSES),
                            again.code,
                            again.detail,
                            extra=extra | refusal(again),
                        )
                    else:
                        return
                shown = [*art.values(), *([picture] if picture else [])]
                await self.api.publish_home(
                    user_id, with_version_footer(build({}, None), self.version, self.instance_label)
                )
                await self.badge_files.forget(member.household_id, shown, cool=bool(fresh))
                return
            else:
                return
        await self.api.publish_home(user_id, with_version_footer(view, self.version, self.instance_label))

    async def _picks_links(self, db: AsyncSession, member: Member, today: TodayView) -> dict[int, str]:
        """Links to the picks post of each call voting on Home (#149), by event ID."""
        voting = [v.info for v in today.events if v.event.state is EventState.VOTING]
        if not voting or not self.team_url:
            return {}
        posts = await outbox.picks_posts(db, member.household_id, voting)
        links = {
            event_id: ids.permalink(self.team_url, ref.channel_id, ref.message_id) for event_id, ref in posts.items()
        }
        return {event_id: url for event_id, url in links.items() if url is not None}

    async def _badge_art(
        self, member: Member, badges: MemberStats | None, fresh: set[str]
    ) -> dict[tuple[str, str], str]:
        """The uploaded art for the badges Home shows, or none. It never raises or waits long."""
        if self.badge_files is None or badges is None:
            return {}
        return await self.badge_files.file_ids(member.household_id, art_wanted(badges), fresh)

    async def _badge_picture(self, member: Member, badges: MemberStats | None, fresh: set[str]) -> str | None:
        """The file of the member's composite badge picture (#114) if it is uploaded and has settled in
        Slack, else None: Home shows the small icons meanwhile. A missing or old picture starts being made
        in the background. It never raises or waits."""
        if self.badge_files is None or badges is None:
            return None
        held = held_list(held_badges(badges))
        return await self.badge_files.composite(member.household_id, member.id, held, fresh)

    @staticmethod
    async def _badges(db: AsyncSession, member: Member) -> MemberStats | None:
        """The member's own badges for Home, or None for a guest (no Stats) or if counting them
        fails: Home never breaks over a badge."""
        if not member.is_member:
            return None
        try:
            return await stats.my_stats(db, member)
        except Exception:
            log.exception("home badges failed", extra={"member_id": member.id})
            return None

    async def _run(self, source: Source, member: Member, work: Callable[[], Awaitable[Done]]) -> bool:
        """Run one action and report how it went. ``work`` returns what to reply (``Done``).
        False if it failed unexpectedly (the person is told to try again), True otherwise,
        including when a rule refused it."""
        notice: str | Mrkdwn | None = None
        ok = True
        try:
            done = await work()
            if done is Published.HOME:
                return True
            if isinstance(done, Reply):
                done = done.notice if source.home else done.message
            if isinstance(done, Message):
                await self._reply(source, done, member)
            else:
                notice = done
        except SHOWN_ERRORS as exc:
            notice = going_out_refusal(exc)
            activity.refused(exc, notice, member)
        except IllegalTransition as exc:
            lost = friendly(exc)
            notice = str(lost)
            activity.refused(lost, notice, member)
        except ids.BadValue:
            log.warning("slack action with a value this app didn't write", extra={"member_id": member.id})
            notice = OUT_OF_DATE
        except Exception:
            log.exception("slack action failed", extra={"member_id": member.id})
            notice = BROKEN
            ok = False
        if source.home:
            await self._republish_home(source, member, notice)
        elif notice:
            await self.tell(source, notice, member=member)
        return ok

    async def _republish_home(self, source: Source, member: Member, notice: str | Mrkdwn | None) -> None:
        """Home after a tap there, with ``notice`` at the top. A failure is logged, not raised:
        the tap itself is done."""
        try:
            await self.publish_home(source.user_id, member, notice)
        except Exception:
            log.exception("slack home publish failed", extra={"member_id": member.id})

    # Buttons -----------------------------------------------------------------------------------

    async def _action(self, body: dict[str, Any]) -> None:
        if not self._team_ok(_get(body, "team", "id")):
            return
        trigger = body.get("trigger_id")
        if self.recent.trigger_seen(trigger, self.clock()):
            log.info("slack action redelivered; ignored")
            return
        done = False
        try:
            done = await self._act(body)
        finally:
            if not done:  # it failed, so an immediate retry is not a duplicate
                self.recent.forget(trigger)

    async def _act(self, body: dict[str, Any]) -> bool:
        """Handle one button press. False if the handling failed, as opposed to being refused."""
        source = self._message_source(body)
        acts = body.get("actions")
        if source is None or not isinstance(acts, list) or len(acts) != 1 or not isinstance(acts[0], dict):
            log.warning("slack action payload refused")
            return True
        if acts[0].get("action_id") == ids.PICK_MENU:
            # A pick's link to the web opened the browser, so there's nothing to do. Slack's docs
            # don't describe the payload for that click, so no value counts too: no error for it.
            picked = _get(acts[0], "selected_option", "value")
            if picked is None or picked == ids.PICK_NOTHING:
                return True
        in_dm = source.channel_id is not None and source.channel_id != self.channel_id
        if (source.channel_id is None and not source.home) or (in_dm and not await self._is_their_dm(source)):
            log.warning("slack action from an unexpected channel refused")
            await self.tell(Source(source.user_id), WRONG_PLACE, member=None)
            return True
        if acts[0].get("action_id") == ids.JOIN_DINNERBELL:  # before _member: they aren't one yet
            if acts[0].get("value") == ids.JOIN_DINNERBELL:
                await self._join(source)
            return True
        member = await self._member(source)
        if member is None:
            return True
        action_id, value = acts[0].get("action_id"), acts[0].get("value")
        if action_id in ids.OVERFLOW_MENUS:
            value = _get(acts[0], "selected_option", "value")
        tap_key = (source.user_id, str(action_id), str(value))
        if action_id in TOGGLES and self.recent.double_tap(source.user_id, str(action_id), value, self.clock()):
            log.info("slack double tap ignored", extra={"member_id": member.id, "action": str(action_id)[:40]})
            await self.tell(source, DOUBLE_TAP, member=member)
            return True
        trigger = body.get("trigger_id")
        container = body.get("container") or {}
        tap = Tap(
            message_ts=ids.message_ts(container.get("message_ts")),
            ephemeral=container.get("is_ephemeral") is True,
            response_url=ids.response_url(body.get("response_url")),
            thread_ts=ids.message_ts(container.get("thread_ts")),
        )
        # Debug: the action's own line, or its refusal, says what came of it at info (#75).
        log.debug("slack action", extra={"member_id": member.id, "action": str(action_id)[:40]})

        async def work() -> Done:
            return await self._dispatch(member, source, str(action_id), value, trigger, tap)

        done = await self._run(source, member, work)
        if not done:
            self.recent.forget(None, tap_key)
        return done

    async def _dispatch(
        self, member: Member, source: Source, action_id: str, value: object, trigger: object, tap: Tap
    ) -> Done:
        if member.is_guest and action_id not in GUEST_TAPS:
            # Guests answer and offer roles; the services check again (#38).
            raise EventRuleViolation(GUESTS_DONT, code="guests_dont")
        if action_id in ids.GUEST_ACTIONS:
            return await self._guest_tap(member, source, action_id, value, tap)
        if action_id in ids.DRAFT_ACTIONS:
            if self.draft_tap is None:
                return ASSISTANT_OFF
            return await self.draft_tap(member, source, action_id, value, tap)
        if action_id == ids.INVITE_GUEST:
            return await self._open_invite(member, source, value, trigger)
        if action_id == ids.AWAY:
            return await self._open_away(member, source, value, trigger)
        if action_id in {ids.MAKE_MEMBER, ids.REMOVE_GUEST}:
            return await self._admin_guest(member, action_id, value)
        if action_id in ids.CARD_ACTIONS:
            return await self._card_tap(member, source, action_id, value, trigger, tap)
        if action_id == ids.NOMINATE:
            return await self._open_nominate(member, source, value, trigger)
        if action_id in ids.WITHDRAW_NOMINATIONS:
            return await self._withdraw_nomination(member, source, value, tap)
        if action_id == ids.SWITCH_GO_OUT:
            return await self._switch_go_out(member, value)
        if action_id in ids.CHOOSE_GOING_OUT:
            event_id, run = ids.parse_card(value)
            return await self._choose_going_out(member, event_id, ids.CHOOSE_GOING_OUT[action_id], run)
        if action_id == ids.ANSWER:
            await self._answer(member, source, value, tap)
            return None
        if action_id == ids.CALL_MENU:
            choice, event_id, run = ids.parse_menu(value)
            return await self._open_end(member, source, choice, event_id, run, trigger)
        if action_id == ids.CANCEL_CALL:
            choice, event_id, run = ids.parse_menu(value)
            if choice is not ids.MenuChoice.CANCEL:
                raise ids.BadValue("not a call-off value")
            return await self._open_end(member, source, choice, event_id, run, trigger)
        if action_id == ids.CALL_COORDINATE:
            return await self._coordinate(member, source, value, tap)
        if action_id == ids.JOIN_LATE:
            return await self._join_late(member, source, value, tap)
        if action_id == ids.LATE_MENU:
            return await self._switch_late(member, value)
        if action_id == ids.SET_WAY:
            return await self._set_way(member, value)
        if action_id == ids.PICK_MENU:
            if ids.is_way_value(value):
                return await self._set_way(member, value)
            await self._open_pick(member, source, value, trigger)
            return None
        if action_id == ids.POST_NOW:
            event_id, run = ids.parse_card(value)
            return await self._post_now(member, event_id, run)
        if action_id == ids.RESTART:
            event_id, run = ids.parse_card(value)
            return await self._restart(member, event_id, run)
        if action_id == ids.CLOSE_WINDOW:  # Slack asked them to confirm already
            window, event_id, run = ids.parse_window(value)
            return await self._close(member, event_id, window, run)
        if action_id == ids.FEEDBACK:
            return await self._open_feedback(member, source, value, trigger)
        if action_id in ids.OFFER_ACTIONS:
            return await self._offer_tap(member, action_id, value)
        if action_id == ids.MAKE_OFFER:
            if value != ids.MAKE_OFFER:
                raise ids.BadValue("not a make-offer value")
            return await self._open_offer(member, source, trigger)
        now = self.clock()
        async with self.sessionmaker() as db:
            if action_id in ids.RESPOND:
                event_id = ids.parse_event(value)
                await calls.respond(db, member, event_id, ids.RESPOND[action_id], now=now)
                return await self._confirm(db, member, source, event_id, action_id)
            if action_id in ids.OFFER:
                role = ids.OFFER[action_id]
                event_id = ids.parse_event(value)
                offered = await calls.toggle_role(db, member, event_id, role, now=now)
                if self._on_call_message(source):
                    await self._post_card(db, member, source, event_id)
                    return None
                return (OFFERED if offered else WITHDRAWN)[role]
            if action_id == ids.COORDINATE:
                event_id = ids.parse_event(value)
                await calls.claim_coordinator(db, member, event_id, now=now)
                return await self._confirm(db, member, source, event_id, action_id)
            if action_id == ids.VOTE:
                event_id, proposal_id = ids.parse_proposal(value)
                try:
                    voted = await calls.toggle_vote(db, member, event_id, proposal_id, now=now)
                except JoinLateFirst as exc:  # they missed the answers: ask first (#76)
                    view = await event_views.event_view(db, member, event_id, now=now)
                    prompt = join_late_vote_prompt(event_id, proposal_id, counts=view.late_vote_counts)
                    activity.refused(exc, prompt.text, member, event_id=event_id, action=action_id)
                    return prompt
                return VOTED if voted else UNVOTED
            if action_id == ids.JOIN_LATE_VOTE:  # they said yes to joining late (#76)
                event_id, proposal_id = ids.parse_proposal(value)
                await calls.vote(db, member, event_id, proposal_id, join_late=True, now=now)
                view = await event_views.event_view(db, member, event_id, now=now)
                return LATE_VOTED.format(slot=view.event.slot.value, vote=_late_vote(view))
            if action_id == ids.LOCK:
                event_id, proposal_id = ids.parse_proposal(value)
                await calls.lock(db, member, event_id, proposal_id, now=now)
                return None
            if action_id == ids.BREAK_TIE:
                event_id, proposal_id = ids.parse_proposal(value)
                await coordinator.break_tie(db, member, event_id, proposal_id, now=now)
                return None
            if action_id == ids.SHUFFLE:
                event_id, run, count = ids.parse_shuffle(value)
                shuffled = await coordinator.shuffle(db, member, event_id, run=run, shuffles=count, now=now)
                return SHUFFLED.format(replaced=shuffled.replaced)
            if action_id == ids.ASSIGN_ROLES:
                event_id, run = ids.parse_card(value)
                return await self._open_assign(db, member, source, event_id, run, trigger)
            if action_id == ids.ADJUST:
                event_id, run = ids.parse_card(value)
                return await self._open_adjust(db, member, source, event_id, run, trigger)
            if action_id == ids.MARK_DONE:
                await calls.mark_done(db, member, ids.parse_event(value), now=now)
                return "Marked done. Thanks!"
            if action_id in ids.START_CALL:
                slot = ids.parse_slot(value)
                if slot is not ids.START_CALL[action_id]:  # each button starts its own slot
                    raise ids.BadValue("slot doesn't match the button")
                day = await slack_members.today(db, member, now=now)
                await calls.start_call(db, member, slot, day, now=now, instance_label=self.instance_label)
                return f"Started the {slot.value} call. It's posted in the Dinnerbell channel."
            if action_id in {ids.DETAILS, ids.ADD_PROPOSAL}:
                return await self._open_modal(db, member, source, action_id, ids.parse_event(value), trigger)
        raise ids.BadValue("unknown action")

    async def _confirm(
        self,
        db: AsyncSession,
        member: Member,
        source: Source,
        event_id: int,
        action_id: str,
    ) -> str | None:
        """The answer to a tap that worked: a Your answer card on the call message, or a line of
        text on the Home tab and an older reminder, whose buttons don't name a run."""
        if self._on_call_message(source):
            await self._post_card(db, member, source, event_id)
            return None
        view = await event_views.event_view(db, member, event_id, now=self.clock())
        return CONFIRM[action_id].format(slot=view.event.slot.value)

    # The ⋯ beside a pick (#178, #214) ---------------------------------------------------------

    async def _set_way(self, member: Member, value: object) -> str:
        """A takeout pick's way, from the ⋯ beside it. The service checks who picked it, and the
        run the message showed."""
        mode, event_id, run, proposal_id, clears = ids.parse_way(value)
        async with self.sessionmaker() as db:
            await coordinator.set_way(db, member, event_id, proposal_id, mode, clears=clears, run=run, now=self.clock())
        return WAY_SET[mode]

    async def _open_pick(self, member: Member, source: Source, value: object, trigger: object) -> None:
        """**Lock this** or **Break the tie** from the ⋯ beside a pick: open the modal to confirm,
        for someone allowed to, on the run the message showed. Anyone else is told why not, with
        the rule's own words. The services check again on submit, under the event's lock."""
        choice, event_id, run, proposal_id = ids.parse_pick(value)
        if not isinstance(trigger, str) or not trigger:
            raise ids.BadValue("no trigger")
        async with self.sessionmaker() as db:
            view = await event_views.event_view(db, member, event_id, now=self.clock())
        check_run(view.event, run)
        if choice is ids.PickChoice.LOCK:
            check_can_lock(view.event, member)
        else:
            check_can_break_tie(view.event, member)
        pick = next((p.info for p in view.proposals if p.info.id == proposal_id), None)
        if pick is None:
            raise NotFound(calls.NO_SUCH_PROPOSAL)
        if choice is ids.PickChoice.BREAK_TIE and not pick.tied:
            raise EventRuleViolation(coordinator.NOT_TIED, code="not_tied")
        origin = ids.ViewOrigin(event_id, source.channel_id, home=source.home, run=run, proposal=proposal_id)
        await self.api.open_view(trigger, pick_modal(view, choice, pick.item.name, origin))

    # Joining late (#76) ------------------------------------------------------------------------

    async def _join_late(self, member: Member, source: Source, value: object, tap: Tap) -> str | None:
        """**I'm in (late)** for the run it was drawn for. In the channel, from the call message
        or a card, the reply is their Your answer card, where they can offer a role; on Home and
        anywhere else, a line."""
        event_id, run = ids.parse_card(value)
        async with self.sessionmaker() as db, self._card_lock(source.user_id, event_id):
            joined = await calls.join_late(db, member, event_id, run=run, now=self.clock())
            view = await event_views.event_view(db, member, event_id, now=self.clock())
            if self._on_call_message(source):
                await self._send_card(source, self._card(view, member, run=run), member, tap)
                return None
        return (JOINED_LATE if joined else ALREADY_IN).format(slot=view.event.slot.value, vote=_late_vote(view))

    async def _switch_late(self, member: Member, value: object) -> str:
        """A pick from the ⋯ beside a late joiner on the proposals message: the coordinator's
        switches. The service checks who picked it, and the run the message showed."""
        switch, on, event_id, run, member_id = ids.parse_late(value)
        part = switch is ids.LateSwitch.TAKING_PART
        async with self.sessionmaker() as db:
            await calls.switch_late_joiner(
                db,
                member,
                event_id,
                member_id,
                taking_part=on if part else None,
                vote_counts=None if part else on,
                run=run,
                now=self.clock(),
            )
            view = await event_views.event_view(db, member, event_id, now=self.clock())
        name = next((late.member.name for late in view.late if late.member.id == member_id), "They")
        return LATE_SWITCHED[(switch, on)].format(name=name)

    # Your answer cards and the reminder (spec section 10) --------------------------------------

    def _on_call_message(self, source: Source) -> bool:
        """Whether a tap was in the household channel, where the call message and cards are."""
        return not source.home and source.channel_id == self.channel_id

    def _context(self) -> RenderContext:
        """Cards and reminders mention nobody, so the directory is empty."""
        return RenderContext(self.links.base_url, Directory(), self.instance_label)

    def _card(self, view: EventView, member: Member, *, run: int | None = None, notice: str | None = None) -> Message:
        mine = tuple(CardGuest(g.person.id, g.person.name, g.answer, g.needs) for g in view.guests if g.answerable)
        return your_answer(
            view.info,
            view.mine,
            member.id,
            self._context(),
            run=run,
            notice=notice,
            guest=member.is_guest,
            can_invite=view.can.invite,
            guests=mine,
            not_for_you=view.not_for_me,
            away_line=view.away_line,
            away_end=view.away_end,
            going_out=going_out_card(view),
        )

    @contextlib.asynccontextmanager
    async def _card_lock(self, user: str, event_id: int) -> AsyncIterator[None]:
        """Run one tap's card or reminder work at a time per person and call, from reading their
        response through replacing or posting the card. Otherwise two quick taps could each read
        their own state and land in the other order, leaving the older one on screen. Locks
        exist only while a tap holds or waits for one, so there are at most as many as taps in
        flight."""
        key = (user, event_id)
        entry = self.card_locks.get(key)
        if entry is None:
            entry = self.card_locks[key] = _CardLock(asyncio.Lock())
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1
            if entry.users == 0:
                del self.card_locks[key]

    async def _post_card(
        self,
        db: AsyncSession,
        member: Member,
        source: Source,
        event_id: int,
        *,
        run: int | None = None,
        notice: str | None = None,
    ) -> None:
        """After a tap on the call message: a new card. Never through the tap's response_url,
        which belongs to the call message everyone sees. ``run`` is the run the tapped button
        named, if it named one; a card for an earlier run says the call moved on."""
        async with self._card_lock(source.user_id, event_id):
            view = await event_views.event_view(db, member, event_id, now=self.clock())
            await self._send_card(source, self._card(view, member, run=run, notice=notice), member)

    async def _answer(self, member: Member, source: Source, value: object, tap: Tap) -> None:
        """**Answer** on the call message: post the tapper's card for the run the message showed.
        It changes nothing itself; the card is where they choose."""
        event_id, run = ids.parse_card(value)
        if not self._on_call_message(source) or tap.ephemeral:
            raise ids.BadValue("Answer is drawn only on the call message")
        async with self.sessionmaker() as db:
            await self._post_card(db, member, source, event_id, run=run)

    async def _coordinate(self, member: Member, source: Source, value: object, tap: Tap) -> str | None:
        """**I'll coordinate** on the call message while voting: claim it for the run the
        message showed, so a message from before a restart can't claim the newer run (#54)."""
        event_id, run = ids.parse_card(value)
        if not self._on_call_message(source) or tap.ephemeral:
            raise ids.BadValue("I'll coordinate with a run is drawn only on the call message")
        async with self.sessionmaker() as db:
            await calls.claim_coordinator(db, member, event_id, run=run, now=self.clock())
            return await self._confirm(db, member, source, event_id, ids.COORDINATE)

    async def _send_card(self, source: Source, card: Message, member: Member, tap: Tap | None = None) -> None:
        """Replace the card ``tap`` was on, or post a new one when there's no card to replace,
        or Slack won't (its response_url lasts 30 minutes and 5 uses). Only an ephemeral in the
        household channel is ever replaced."""
        user, channel = source.user_id, source.channel_id
        if tap is not None and tap.ephemeral and tap.response_url is not None and self._on_call_message(source):
            try:
                await self.api.replace_original(tap.response_url, card.payload())
                return
            except SLACK_ERRORS as exc:
                log.info("slack card not replaced; posting a new one", extra={"error": str(exc)})
        try:
            if channel is None:
                raise PermanentDeliveryError("no channel to post the card in")  # pragma: no cover
            await self.api.ephemeral(channel, user, card.text, card.blocks)
        except SLACK_ERRORS as exc:
            log.warning("slack card not posted", extra={"error": str(exc), "member_id": member.id})
            try:
                await self.api.post(user, {"text": card.text})  # escaped already, and names nobody
            except SLACK_ERRORS as again:
                log.warning("slack reply failed", extra={"error": str(again)})

    async def _card_tap(
        self, member: Member, source: Source, action_id: str, value: object, trigger: object, tap: Tap
    ) -> str | Published | None:
        """A button on a Your answer card, a reminder, or App Home's call card: act on the run it
        names, then show the person where they stand on that same surface. A card or reminder
        for a call that has moved on says so instead of acting on what came after. Home is
        published inside the lock too, so two quick taps there land in order."""
        event_id, run = ids.parse_card(value)
        in_dm = source.channel_id is not None and not self._on_call_message(source)
        if not source.home and not in_dm and not tap.ephemeral:
            raise ids.BadValue("card buttons are drawn only on cards, reminders, and Home")
        async with self._card_lock(source.user_id, event_id):
            if source.home:
                notice = await self._home_card_tap(member, source, action_id, event_id, run, trigger)
                await self._republish_home(source, member, notice)
                return Published.HOME
            return await self._card_tap_locked(member, source, action_id, event_id, run, trigger, tap, in_dm=in_dm)

    async def _home_card_tap(
        self, member: Member, source: Source, action_id: str, event_id: int, run: int, trigger: object
    ) -> str | None:
        """A card button on App Home (#84): the same service call as on the card, for the run
        Home was drawn for. Returns the line Home shows above the new selection: what changed,
        or why nothing did, such as the call having moved on. A refusal is logged once, here,
        as on the card (#75)."""
        refusal: Exception | None = None
        said: str | None = None
        async with self.sessionmaker() as db:
            try:
                if action_id == ids.CARD_DETAILS:
                    return await self._card_details(db, member, source, event_id, run, trigger)
                said = await self._card_change(db, member, action_id, event_id, run)
            except SHOWN_ERRORS as exc:
                refusal = exc
            except IllegalTransition as exc:
                refusal = friendly(exc)
            view = await event_views.event_view(db, member, event_id, now=self.clock())
        if refusal is not None:
            moved_on = view.event.run != run or not card_live(view.info, view.mine)
            shown = going_out_refusal(refusal)
            _refused(refusal, shown, member, event_id, action_id, moved_on=moved_on)
            return shown
        return said or home_done(action_id, view.event.slot.value)

    async def _card_tap_locked(
        self,
        member: Member,
        source: Source,
        action_id: str,
        event_id: int,
        run: int,
        trigger: object,
        tap: Tap,
        *,
        in_dm: bool,
    ) -> str | None:
        notice: str | None = None
        refusal: Exception | None = None
        async with self.sessionmaker() as db:
            try:
                if action_id == ids.CARD_DETAILS:
                    return await self._card_details(db, member, source, event_id, run, trigger)
                said = await self._card_change(db, member, action_id, event_id, run)
                if said == labels.MAYBE_GO_OUT:  # the rest of what Home says, the card shows
                    notice = said
            except SHOWN_ERRORS as exc:
                notice, refusal = going_out_refusal(exc), exc
            except IllegalTransition as exc:
                notice, refusal = str(friendly(exc)), friendly(exc)
            view = await event_views.event_view(db, member, event_id, now=self.clock())
        moved_on = view.event.run != run or not card_live(view.info, view.mine)
        if refusal is not None and notice is not None:
            _refused(refusal, notice, member, event_id, action_id, moved_on=moved_on)
        if in_dm:
            return await self._update_reminder(view, member, source, tap, run, notice)
        if moved_on:
            # The card says only that the call moved on, so why the tap changed nothing goes in
            # a private line of its own (#74).
            await self._send_card(source, self._card(view, member, run=run), member, tap)
            return notice
        await self._send_card(source, self._card(view, member, run=run, notice=notice), member, tap)
        return None

    async def _card_change(
        self, db: AsyncSession, member: Member, action_id: str, event_id: int, run: int
    ) -> str | None:
        """Act on a card button. Returns what Home says about it, when that depends on more than
        the button: **I'm back** welcomes them back, or, before the window started, only says
        it's cleared (FR-63)."""
        now = self.clock()
        if action_id in ids.CARD_RESPOND:
            await calls.respond(db, member, event_id, ids.CARD_RESPOND[action_id], run=run, now=now)
            return None
        if action_id in ids.CARD_TOGGLE_GO_OUT:  # I'll go out (#57)
            with _going_out_words():
                on = ids.CARD_TOGGLE_GO_OUT[action_id]
                mine = await calls.offer_going_out(db, member, event_id, on, run=run, now=now)
            return labels.MAYBE_GO_OUT if on and _maybe(mine) else None
        if action_id in ids.CARD_GOING_OUT:  # from when In was two buttons (#57)
            out = ids.CARD_GOING_OUT[action_id]
            with _going_out_words():
                await calls.respond(db, member, event_id, Status.IN, going_out=out, run=run, now=now)
            return GOING_OUT_SAID[out]
        if action_id in ids.CARD_OFFER:
            await calls.offer_role(db, member, event_id, ids.CARD_OFFER[action_id], True, run=run, now=now)
        elif action_id in ids.CARD_WITHDRAW:
            await calls.offer_role(db, member, event_id, ids.CARD_WITHDRAW[action_id], False, run=run, now=now)
        elif action_id == ids.AWAY_BACK:  # about the member, not the call, so any run will do (FR-63)
            started = await away.back_on_call(db, member, event_id, now=now)
            return labels.AWAY_ENDED if started else labels.AWAY_CLEARED
        else:
            await calls.claim_coordinator(db, member, event_id, run=run, now=now)
        return None

    async def _card_details(
        self, db: AsyncSession, member: Member, source: Source, event_id: int, run: int, trigger: object
    ) -> str | None:
        """Details from a card or Home: the modal names the run it was drawn for, which saving
        checks again."""
        if not isinstance(trigger, str) or not trigger:
            raise ids.BadValue("no trigger")
        view = await event_views.event_view(db, member, event_id, now=self.clock())
        check_run(view.event, run)
        check_can_respond(view.event, member)
        origin = ids.ViewOrigin(event_id, source.channel_id, home=source.home, run=run)
        await self.api.open_view(trigger, details_modal(view, origin))
        return None

    async def _update_reminder(
        self, view: EventView, member: Member, source: Source, tap: Tap, run: int, notice: str | None
    ) -> str | None:
        """Edit the reminder that was tapped to show the answer, with ``chat.update``: it's an
        ordinary message, and the bot's own. ``_action`` checked that the DM is this member's.
        If it can't be edited, a line of text says what happened instead."""
        me = PersonInfo(member.id, member.display_name)
        reminder: ResponseReminder | GuestInvited = ResponseReminder(
            view.info, me, member.is_guest, going_out=going_out_card(view).can_go_out
        )
        if member.is_guest:  # their invitation, which has In and Out only (#38)
            inviter = next((g.invited_by for g in view.guests if g.person.id == member.id), None)
            reminder = GuestInvited(view.info, me, inviter or PersonInfo(0, "A member"))
        ctx = self._context()
        message = labelled(reminder_message(reminder, ctx, mine=view.mine, run=run), ctx)
        if source.channel_id is not None and tap.message_ts is not None:
            try:
                await self.api.update(MessageRef(source.channel_id, tap.message_ts), message.payload())
                return notice
            except SLACK_ERRORS as exc:
                log.warning("slack reminder not updated", extra={"error": str(exc), "member_id": member.id})
        return notice or your_answer_text(view.info, view.mine, run=run)  # tell() escapes it

    async def _open_modal(
        self, db: AsyncSession, member: Member, source: Source, action_id: str, event_id: int, trigger: object
    ) -> str | None:
        if not isinstance(trigger, str) or not trigger:
            raise ids.BadValue("no trigger")
        view = await event_views.event_view(db, member, event_id, now=self.clock())
        origin = ids.ViewOrigin(event_id, source.channel_id, home=source.home)
        if action_id == ids.DETAILS:
            if not view.can.respond:
                return "Responses are closed for this call."
            # Named for the run it was drawn for, so a save after a restart changes nothing.
            await self.api.open_view(trigger, details_modal(view, replace(origin, run=view.event.run)))
        else:
            if view.choosing_going_out:  # #57
                return going_out_refusal(EventRuleViolation(CHOOSING_GOING_OUT, code="choosing_going_out"))
            if not view.can.propose:
                return "You can add proposals only while voting is open."
            # Someone who isn't in is asked to join late on the modal, which names the run (#76).
            late = replace(origin, run=view.event.run) if view.can.join_late else origin
            await self.api.open_view(trigger, proposal_modal(view, late))
        return None

    # Starting a call and posting it now (issue #59) --------------------------------------------

    async def _post_now(self, member: Member, event_id: int, run: int | None) -> Reply:
        async with self.sessionmaker() as db:
            await calls.post_now(db, member, event_id, run=run, now=self.clock())
            view = await event_views.event_view(db, member, event_id, now=self.clock())
        event = view.event
        notice = f"The {event.slot.value} call for {day_label(event.day)} is posted in the Dinnerbell channel."
        return Reply(posted_reply(view.info, channel_id=self.channel_id, ctx=self._context()), notice)

    async def _restart(self, member: Member, event_id: int, run: int) -> Done:
        """**Start dinner again** where a call-off was told (#149): the same service as the web's
        and Home's, for the run the button was drawn for."""
        async with self.sessionmaker() as db:
            await calls.restart_call(
                db, member, event_id, run=run, now=self.clock(), instance_label=self.instance_label
            )
            today = await slack_members.today(db, member, now=self.clock())
            view = await event_views.event_view(db, member, event_id, now=self.clock(), any_time=self.any_time)
        return self._started(view, today)

    def _started(self, view: EventView, today: date) -> Message:
        """The reply to starting a call from the slash command: posted, or scheduled with
        **Post it now**. Home's start buttons start today's call, and reply with a line."""
        event = view.event
        return started_reply(view.info, event.opens_at, today=today, channel_id=self.channel_id, ctx=self._context())

    # Assign roles (FR-61) ----------------------------------------------------------------------

    async def _open_assign(
        self, db: AsyncSession, member: Member, source: Source, event_id: int, run: int, trigger: object
    ) -> str | None:
        """**Assign roles** on the decision message or the coordinator's direct message: open the
        modal for someone allowed to, on the run the button was drawn for. Anyone else is told why not."""
        if not isinstance(trigger, str) or not trigger:
            raise ids.BadValue("no trigger")
        view = await event_views.event_view(db, member, event_id, now=self.clock())
        check_run(view.event, run)
        if not view.can.choose_roles or view.roles is None:
            check_can_choose_roles(view.event, member)
            raise EventRuleViolation("Only the coordinator or an admin can assign roles.", code="not_coordinator")
        if not view.roles.people:  # Slack refuses a select with no options
            raise EventRuleViolation(NOBODY_IN, code="nobody_in")
        origin = ids.ViewOrigin(
            event_id,
            source.channel_id,
            home=source.home,
            run=run,
            place=view.event.decided_item_id,
            way=view.event.decided_mode,
        )
        await self.api.open_view(trigger, assign_modal(view, origin))
        return None

    async def _assign(self, member: Member, origin: ids.ViewOrigin, form: Any) -> str:
        event_id = origin.event_id
        async with self.sessionmaker() as db:
            told = await coordinator.choose_roles(
                db,
                member,
                event_id,
                mode=form.mode,
                member_id=form.member_id,
                pickup_id=form.pickup_id,
                run=origin.run,
                expect=coordinator.still_showing(origin.place, origin.way),
                now=self.clock(),
            )
            view = await event_views.event_view(db, member, event_id, now=self.clock())
        people = {p.id: p.name for p in view.members}
        names = [people.get(held.member_id, "They") for held in told]  # only those told
        if not names:
            return ASSIGNED_NOBODY
        joined = " and ".join(names)
        return ASSIGNED.format(name=joined) if len(names) == 1 else f"Assigned. {joined} are told."

    # Adjust (spec 5.7) ------------------------------------------------------------------------

    async def _open_adjust(
        self, db: AsyncSession, member: Member, source: Source, event_id: int, run: int, trigger: object
    ) -> str | None:
        """**Adjust** on the decision message, Home, or the role-vacated message: open the modal for
        the coordinator, on the run the button was drawn for. Anyone else, an admin too, is told
        why not: an admin's overrides are on the web."""
        if not isinstance(trigger, str) or not trigger:
            raise ids.BadValue("no trigger")
        # The rules Adjust saves with, with nothing to change: anyone who may not is told why.
        await coordinator.plan_adjustment(db, member, event_id, Adjustment(), opened=Adjustment(), run=run)
        view = await event_views.event_view(db, member, event_id, now=self.clock())
        if view.decision is None:  # pragma: no cover - plan_adjustment refuses a call that isn't decided
            raise EventRuleViolation("There's no decision to change.", code="not_decided")
        opened = adjust_opened(view)
        origin = ids.ViewOrigin(event_id, source.channel_id, home=source.home, run=run, opened=opened)
        await self.api.open_view(trigger, adjust_modal(view, origin))
        return None

    async def _adjust_errors(self, user: str, origin: ids.ViewOrigin, form: Adjustment) -> dict[str, str]:
        """Before the modal closes: a part of the Adjust the rules refuse, by the input block it
        shows under. It only reads. A refusal of the whole thing, or a call that changed since,
        is left to the save, which says why in a message, as other modals' saves do."""
        if origin.run is None or origin.opened is None:  # pragma: no cover - _submission refuses those
            return {}
        async with self.sessionmaker() as db:
            member = await slack_members.member_for_slack_user(db, user)
            if member is None or not member.active:
                return {}  # the save tells them
            try:
                await coordinator.plan_adjustment(
                    db, member, origin.event_id, form, opened=_opened(origin.opened), run=origin.run
                )
            except coordinator.AdjustmentRefused as exc:
                activity.refused(exc, str(exc), member, event_id=origin.event_id, action=ids.ADJUST_VIEW)
                return {ADJUST_BLOCKS[exc.part]: str(exc)}
            except (*SHOWN_ERRORS, IllegalTransition):
                return {}
        return {}

    async def _named_place_errors(
        self, user: str, event_id: int | None, form: NominationInput | ProposalInput | OfferInput
    ) -> dict[str, str]:
        """Before a modal that names a place to go out to closes: a place by name that needs its
        cuisine (#57). ``event_id`` is the call's, or None for an offer. It only reads; anything
        else is left to the save."""
        if form.free_text is None or form.cuisine_id is not None:
            return {}
        async with self.sessionmaker() as db:
            member = await slack_members.member_for_slack_user(db, user)
            if member is None or not member.active:
                return {}  # the save tells them
            try:
                now = self.clock()
                menus: EventView | OfferForm = (
                    await event_views.event_view(db, member, event_id, now=now)
                    if event_id is not None
                    else await offers.offer_form(db, member, now=now)
                )
            except (*SHOWN_ERRORS, IllegalTransition):
                return {}
        return named_place_errors(menus.places, menus.cuisine_tags, form.free_text, form.cuisine_id)

    async def _adjust(self, member: Member, origin: ids.ViewOrigin, form: Adjustment) -> str:
        event_id, run = origin.event_id, origin.run
        if run is None or origin.opened is None:  # pragma: no cover - _submission refuses those
            raise ids.BadValue("no run")
        opened = _opened(origin.opened)
        async with self.sessionmaker() as db:
            try:
                changed = await coordinator.adjust(db, member, event_id, form, opened=opened, run=run, now=self.clock())
            except coordinator.PartlyAdjusted as exc:  # saved some, then the rest was refused
                view = await event_views.event_view(db, member, event_id, now=self.clock())
                shown = f"{adjusted(exc.saved, view, opened)} The rest didn't change: {exc}"
                activity.refused(exc, shown, member, event_id=event_id, action=ids.ADJUST_VIEW)
                return shown
            view = await event_views.event_view(db, member, event_id, now=self.clock())
        return adjusted(changed, view, opened)

    # Going out (#57) ---------------------------------------------------------------------------

    async def _open_nominate(self, member: Member, source: Source, value: object, trigger: object) -> str | None:
        """**Nominate a place** on a card or Home: open the modal for the run it names, for someone
        who may nominate. Anyone else is told why not. Nominating checks it all again."""
        event_id, run = ids.parse_card(value)
        if not isinstance(trigger, str) or not trigger:
            raise ids.BadValue("no trigger")
        async with self.sessionmaker() as db:
            view = await event_views.event_view(db, member, event_id, now=self.clock())
        check_run(view.event, run)
        if not view.can.nominate:
            with _going_out_words():
                going_out_rules.check_can_nominate(view.event, member, view.mine)
            mine = sum(1 for n in view.nominations if n.mine)
            if mine >= going_out_rules.MAX_NOMINATIONS_PER_MEMBER:
                raise EventRuleViolation(going_out_rules.NOMINATED_ENOUGH, code="nominated_enough")
            raise EventRuleViolation(going_out_rules.TOO_MANY_NOMINATIONS, code="too_many_nominations")
        origin = ids.ViewOrigin(event_id, source.channel_id, home=source.home, run=run)
        await self.api.open_view(trigger, nominate_modal(view, origin))
        return None

    async def _nominate(
        self, member: Member, source: Source, event_id: int, form: NominationInput, run: int | None
    ) -> str | None:
        """The nominate modal's save. Opened from a card, a fresh card shows **I'll go out** on,
        with ``NOMINATED``, as ``_confirm`` does; from Home, Home is drawn again with it."""
        async with self.sessionmaker() as db:
            with _going_out_words():
                await going_out.nominate(
                    db,
                    member,
                    event_id,
                    item_id=form.item_id,
                    free_text=form.free_text,
                    cuisine_id=form.cuisine_id,
                    dinnerbell_picks=form.dinnerbell_picks,
                    run=run,
                    now=self.clock(),
                )
            if self._on_call_message(source):
                await self._post_card(db, member, source, event_id, notice=NOMINATED)
                return None
        return NOMINATED

    async def _withdraw_nomination(self, member: Member, source: Source, value: object, tap: Tap) -> Done:
        """**Take back** on a card or Home, for the run it names. On a card, the card is drawn
        again, as for any card tap; on Home, Home is."""
        event_id, run, nomination_id = ids.parse_nomination(value)
        on_card = self._on_call_message(source) and tap.ephemeral
        if not source.home and not on_card:
            raise ids.BadValue("Take back is drawn only on cards and Home")
        async with self._card_lock(source.user_id, event_id):
            notice: str | None = TAKEN_BACK
            refusal: Exception | None = None
            async with self.sessionmaker() as db:
                try:
                    with _going_out_words():
                        await going_out.withdraw(db, member, event_id, nomination_id, run=run, now=self.clock())
                except SHOWN_ERRORS as exc:
                    notice, refusal = str(exc), exc
                view = await event_views.event_view(db, member, event_id, now=self.clock())
            moved_on = view.event.run != run or view.event.state is not EventState.COLLECTING
            if refusal is not None and notice is not None:
                _refused(refusal, notice, member, event_id, ids.WITHDRAW_NOMINATION, moved_on=moved_on)
            if source.home:
                await self._republish_home(source, member, notice)
                return Published.HOME
            if moved_on:
                await self._send_card(source, self._card(view, member, run=run), member, tap)
                return notice
            await self._send_card(source, self._card(view, member, run=run, notice=notice), member, tap)
        return None

    async def _switch_go_out(self, member: Member, value: object) -> str:
        """**I'll go out** on the direct message about a nomination: turn it on, on the run the
        message named."""
        event_id, run = ids.parse_card(value)
        async with self.sessionmaker() as db:
            with _going_out_words():
                mine = await calls.offer_going_out(db, member, event_id, True, run=run, now=self.clock())
        return labels.MAYBE_GO_OUT if _maybe(mine) else SWITCHED_OUT

    async def _choose_going_out(self, member: Member, event_id: int, out: bool, run: int | None) -> str:
        """**Go out** or **Stay in** after a tie, from the coordinator's message, Home, or the ⋯'s
        confirmation, on the run it was drawn for."""
        async with self.sessionmaker() as db:
            with _going_out_words():
                await going_out.choose(db, member, event_id, out=out, run=run, now=self.clock())
        return CHOSEN[out]

    # Call it off and Close now (FR-56) ---------------------------------------------------------

    async def _open_end(
        self, member: Member, source: Source, choice: ids.MenuChoice, event_id: int, run: int, trigger: object
    ) -> str | None:
        """Open Call it off's modal, Close now's confirmation, or **Move the decision time**
        (#198), for someone allowed to, on the run of the call they tapped. Anyone else is told
        why not instead, with the rule's own words. The modal keeps the run, and the service
        checks it again on submit."""
        if not isinstance(trigger, str) or not trigger:
            raise ids.BadValue("no trigger")
        async with self.sessionmaker() as db:
            view = await event_views.event_view(db, member, event_id, now=self.clock())
        check_run(view.event, run)
        origin = ids.ViewOrigin(event_id, source.channel_id, home=source.home, run=run)
        if choice is ids.MenuChoice.CANCEL:
            check_can_cancel(view.event, member)
            await self.api.open_view(trigger, cancel_modal(view, origin))
        elif choice is ids.MenuChoice.MOVE:
            check_can_move_decision_time(view.event, member, now=self.clock())
            await self.api.open_view(trigger, decision_time_modal(view, origin))
        elif choice in GOING_OUT_CHOICES:  # after a tie (#57)
            with _going_out_words():
                going_out_rules.check_can_choose(view.event, member)
            await self.api.open_view(trigger, going_out_modal(view, GOING_OUT_CHOICES[choice], origin))
        else:
            window = check_can_close_window(view.event, member)
            # Past the window's deadline the call is advancing, so there's nothing to confirm.
            check_expected_window(view.event, window, window, now=self.clock())
            await self.api.open_view(trigger, close_modal(view, replace(origin, window=window)))
        return None

    async def _close(self, member: Member, event_id: int, window: Window, run: int | None) -> str:
        """Close ``window`` on ``run``: the window and run the member confirmed. The service
        checks both under the event's lock, so a confirmation that arrives after the call moved
        on, or a second one racing the first, closes nothing."""
        async with self.sessionmaker() as db:
            await calls.close_window(db, member, event_id, run=run, expected_window=window, now=self.clock())
            view = await event_views.event_view(db, member, event_id, now=self.clock())
        return CLOSED[window].format(slot=view.event.slot.value)

    async def _move_decision_time(self, member: Member, event_id: int, minutes: int, run: int | None) -> str:
        """Move the decision time ``minutes`` on ``run``, the run the modal was opened for. One
        moved into the past closes voting, as **Decide now** does, or, after a tie on going out
        (#57), ends the time to choose."""
        async with self.sessionmaker() as db:
            moved = await coordinator.move_decision_time(db, member, event_id, minutes, run=run, now=self.clock())
            view = await event_views.event_view(db, member, event_id, now=self.clock())
        ended = labels.choosing_ended(view.event) if moved.during_tie else None
        if ended is not None:
            return ended
        if view.event.state is not EventState.VOTING:
            return CLOSED[Window.VOTE].format(slot=view.event.slot.value)
        at = local_clock(moved.to, view.info.timezone)
        return (MOVED_IN_TIE if moved.during_tie else MOVED).format(
            at=f"{at} on {day_label(view.event.day)}" if view.info.early else at
        )

    async def _cancel(self, member: Member, event_id: int, reason: str | None, run: int | None) -> str:
        """Call off ``event_id``; ``run`` is the run the member saw, or None from the slash
        command, which names the call as it is now."""
        async with self.sessionmaker() as db:
            await calls.cancel_call(db, member, event_id, note=reason, run=run, now=self.clock())
            view = await event_views.event_view(db, member, event_id, now=self.clock())
        what = f"the {view.event.slot.value} offer" if view.event.is_offer else view.event.slot.value
        return CALLED_OFF.format(slot=what, day=day_label(view.event.day))

    # Feedback (FR-45 to FR-49) -----------------------------------------------------------------

    async def _open_feedback(self, member: Member, source: Source, value: object, trigger: object) -> str | None:
        """**How was it?** from the decision message, the reminder, or Home: open the feedback
        modal for the run the button names. The service says why not to anyone who didn't eat
        the meal, or after feedback has closed."""
        event_id, run = ids.parse_card(value)
        if not isinstance(trigger, str) or not trigger:
            raise ids.BadValue("no trigger")
        async with self.sessionmaker() as db:
            form = await feedback.form_for_event(db, member, event_id, run=run, now=self.clock())
        origin = ids.ViewOrigin(event_id, source.channel_id, home=source.home, run=run)
        await self.api.open_view(trigger, feedback_modal(form, origin))
        return None

    async def _give_feedback(self, member: Member, event_id: int, form: Any, run: int | None) -> str:
        if run is None:  # pragma: no cover - _submission refuses a feedback modal without a run
            raise ids.BadValue("no run")
        async with self.sessionmaker() as db:
            saved = await feedback.give_for_event(db, member, event_id, form, run=run, now=self.clock())
        return FEEDBACK_SAVED if saved is not None else FEEDBACK_NONE

    # Offers and logging a meal (FR-4, spec 5.2 and 5.6) ----------------------------------------

    async def _offer_tap(self, member: Member, action_id: str, value: object) -> str:
        """**Count me in**, **+1 guest**, or **Can't make it** on an offer, on the shared message or
        Home, for the run it names. The reply says where the member stands now."""
        event_id, run = ids.parse_card(value)
        use_case = {
            ids.JOIN_OFFER: offers.count_me_in,
            ids.ADD_GUEST: offers.add_guest,
            ids.DROP_GUEST: offers.drop_guest,
            ids.LEAVE_OFFER: offers.leave,
        }
        async with self.sessionmaker() as db:
            seat = await use_case[action_id](db, member, event_id, run=run, now=self.clock())
        return seat_reply(seat)

    async def _open_offer(self, member: Member, source: Source, trigger: object) -> str | None:
        if not isinstance(trigger, str) or not trigger:
            raise ids.BadValue("no trigger")
        async with self.sessionmaker() as db:
            form = await offers.offer_form(db, member, now=self.clock())
        await self.api.open_view(trigger, offer_modal(form, ids.FormOrigin(source.channel_id, home=source.home)))
        return None

    async def _open_log(self, member: Member, source: Source, trigger: object) -> Mrkdwn | None:
        if not isinstance(trigger, str) or not trigger:
            raise ids.BadValue("no trigger")
        async with self.sessionmaker() as db:
            today = await slack_members.today(db, member, now=self.clock())
            form = await meals.log_form(db, member, today=today)
        if not form.items:
            return Mrkdwn(
                f"The catalog is empty. Add something on {link(self.links.url('/catalog'), 'the catalog')} first."
            )
        await self.api.open_view(trigger, log_modal(form, ids.FormOrigin(source.channel_id, home=source.home)))
        return None

    async def _form_submission(self, ack: Callable[..., Awaitable[None]], body: dict[str, Any], kind: str) -> None:
        """The offer and log modals: check the fields before closing, then save."""
        user = _get(body, "user", "id")
        if not self._team_ok(_get(body, "team", "id")) or not isinstance(user, str):
            await ack()
            return
        view = body.get("view") or {}
        values = _get(view, "state", "values")
        try:
            origin = ids.FormOrigin.decode(view.get("private_metadata"))
            form: Any = parse_offer(values) if kind == "offer" else parse_log(values)
        except FormError as exc:
            await ack(response_action="errors", errors={exc.block_id: str(exc)})
            return
        except ids.BadValue:
            log.warning("slack modal with values this app didn't write")
            await ack()
            return
        if isinstance(form, OfferInput) and form.mode is Mode.DINE_IN:  # #57
            errors = await self._named_place_errors(user, None, form)
            if errors:
                await ack(response_action="errors", errors=errors)
                return
        await ack()
        source = Source(user, channel_id=origin.channel_id, home=origin.home)
        self._spawn_once(body, self._save_form(source, kind, form))

    async def _save_form(self, source: Source, kind: str, form: Any) -> bool:
        member = await self._member(source)
        if member is None:
            return True

        async def work() -> str:
            async with self.sessionmaker() as db:
                if kind == "offer":
                    return posted_offer_reply(await offers.post_offer(db, member, form, now=self.clock()))
                today = await slack_members.today(db, member, now=self.clock())
                meal = await meals.log_meal(db, member, form, today=today, now=self.clock())
            return f"Logged {meal.item_name} for {meal.slot.value} on {day_label(meal.day)}. Thanks!"

        return await self._run(source, member, work)

    def _spawn_once(self, body: dict[str, Any], saving: Coroutine[Any, Any, bool]) -> None:
        """Save a modal's submission unless Slack redelivered it (same ``trigger_id``): a second save
        would add a second offer or meal. A save that fails is forgotten, so a retry goes through."""
        trigger = body.get("trigger_id")
        if self.recent.trigger_seen(trigger, self.clock()):
            log.info("slack submission redelivered; ignored")
            saving.close()
            return

        async def once() -> None:
            done = False
            try:
                done = await saving
            finally:
                if not done:
                    self.recent.forget(trigger)

        self._spawn(once())

    # Away until… (FR-63) ----------------------------------------------------------------------

    async def _open_away(self, member: Member, source: Source, value: object, trigger: object) -> str | None:
        """**Away until…** on the call message, a card, a reminder, or Home: the modal for the day
        they're back, naming the call and run it was drawn for. Their window starts on that
        call's day, whatever its state now."""
        event_id, run = ids.parse_card(value)
        if not isinstance(trigger, str) or not trigger:
            raise ids.BadValue("no trigger")
        async with self.sessionmaker() as db:
            view = await event_views.event_view(db, member, event_id, now=self.clock())
        if view.event.is_offer:
            raise ids.BadValue("Away until is drawn only on calls")
        origin = ids.ViewOrigin(event_id, source.channel_id, home=source.home, run=run)
        await self.api.open_view(trigger, away_modal(view, origin))
        return None

    async def _away(self, member: Member, event_id: int, back: date) -> str:
        async with self.sessionmaker() as db:
            updated = await away.away_until(db, member, event_id, back, now=self.clock())
            today = await slack_members.today(db, member, now=self.clock())
        window = updated.away_now(today)
        if window is None:  # pragma: no cover - just set, and its last day hasn't passed
            return labels.AWAY_ENDED
        return f"{labels.away_status(window, today)}. {labels.AWAY_HINT}"

    # Guests (#38) ------------------------------------------------------------------------------

    async def _open_invite(self, member: Member, source: Source, value: object, trigger: object) -> str | None:
        """**Invite a guest** on a member's card or Home: the modal names the run, which inviting
        checks. A refusal is logged once with the call and the action, as a card tap's is."""
        event_id, run = ids.parse_card(value)
        if not isinstance(trigger, str) or not trigger:
            raise ids.BadValue("no trigger")
        async with self.sessionmaker() as db:
            view = await event_views.event_view(db, member, event_id, now=self.clock())
            try:
                check_run(view.event, run)
                if not view.can.invite:
                    raise EventRuleViolation("Invite guests while answers are open.", code="responses_closed")
            except EventRuleViolation as exc:
                moved_on = view.event.run != run or view.event.state is not EventState.COLLECTING
                _refused(exc, str(exc), member, event_id, ids.INVITE_GUEST, moved_on=moved_on)
                return str(exc)
            saved = await guests.saved_guests(db, member)
        origin = ids.ViewOrigin(event_id, source.channel_id, home=source.home, run=run)
        await self.api.open_view(trigger, invite_modal(view, saved, origin))
        return None

    async def _invite(self, member: Member, event_id: int, form: InviteInput, run: int | None) -> str:
        async with self.sessionmaker() as db:
            invited = await guests.invite(
                db, member, event_id, guest_id=form.guest_id, new_guest=form.new_guest, run=run, now=self.clock()
            )
        name = invited.guest.display_name
        if invited.guest.is_registered_guest:
            return f"{name} is invited, and gets a message to say whether they're in."
        return f"{name} is invited and counted in. Tap Answer on the call to answer or offer a role for them."

    async def _guest_tap(self, member: Member, source: Source, action_id: str, value: object, tap: Tap) -> str | None:
        """In, Out, or a role for a guest without Slack, on the card of the member answering
        for them. Like any card tap, it acts on the run the card names and redraws the card."""
        event_id, run, guest_id = ids.parse_guest(value)
        if not (self._on_call_message(source) and tap.ephemeral):
            raise ids.BadValue("guest buttons are drawn only on cards")
        async with self._card_lock(source.user_id, event_id):
            notice: str | None = None
            refusal: Exception | None = None
            async with self.sessionmaker() as db:
                try:
                    if action_id in ids.GUEST_RESPOND:
                        status = ids.GUEST_RESPOND[action_id]
                        await guests.answer_for(
                            db, member, event_id, guest_id, status=status, run=run, now=self.clock()
                        )
                    else:
                        offered = action_id in ids.GUEST_OFFER
                        role = (ids.GUEST_OFFER if offered else ids.GUEST_WITHDRAW)[action_id]
                        await guests.answer_for(
                            db, member, event_id, guest_id, role=role, offered=offered, run=run, now=self.clock()
                        )
                except SHOWN_ERRORS as exc:
                    notice, refusal = str(exc), exc
                except IllegalTransition as exc:
                    notice, refusal = str(friendly(exc)), friendly(exc)
                view = await event_views.event_view(db, member, event_id, now=self.clock())
            moved_on = view.event.run != run or view.event.state is not EventState.COLLECTING
            if refusal is not None and notice is not None:
                _refused(refusal, notice, member, event_id, action_id, moved_on=moved_on)
            if moved_on:
                await self._send_card(source, self._card(view, member, run=run), member, tap)
                return notice  # in a line of its own, as on a member's own card
            await self._send_card(source, self._card(view, member, run=run, notice=notice), member, tap)
        return None

    async def _email_of(self, db: AsyncSession, admin: Member, guest_id: int) -> str | None:
        """The email Slack shares for a guest who's a full member of the workspace, to make
        them a member with; None when Slack doesn't share one, or for a Slack guest account."""
        guest = next((g for g in await guests.guests_for_admin(db, admin) if g.id == guest_id), None)
        if guest is None or guest.slack_user_id is None or self.people is None:
            return None
        person = await self.people.person(guest.slack_user_id)
        if not isinstance(person, guests.SlackPerson) or not person.full_member:
            return None
        return person.email

    async def _admin_guest(self, member: Member, action_id: str, value: object) -> str | Mrkdwn:
        """**Make member** and **Remove** on an admin's message about a guest who joined."""
        guest_id = ids.parse_event(value)
        async with self.sessionmaker() as db:
            if action_id == ids.MAKE_MEMBER:
                email = await self._email_of(db, member, guest_id)
                if email is None:
                    return Mrkdwn(
                        NO_EMAIL.format(members=link(self.links.url("/admin/members#guests"), "the Members page"))
                    )
                promoted = await guests.promote(db, member, guest_id, Role.MEMBER, email=email, now=self.clock())
                return f"{promoted.display_name} is a member now."
            removed = await guests.remove(db, member, guest_id, now=self.clock())
        return f"Removed {removed.display_name}. They can't join from the channel again unless you add them back."

    # Modals ------------------------------------------------------------------------------------

    async def _submission(self, ack: Callable[..., Awaitable[None]], body: dict[str, Any], kind: str) -> None:
        """Check the form's own fields before closing the modal, so mistakes show next to the
        field. Rules that need the database run after; their errors come as a message. Adjust
        also reads the call first (a read, well inside Slack's 3 seconds), so a part its rules
        refuse shows next to that part, and nothing is saved."""
        user = _get(body, "user", "id")
        if not self._team_ok(_get(body, "team", "id")) or not isinstance(user, str):
            await ack()
            return
        view = body.get("view") or {}
        values = _get(view, "state", "values")
        try:
            origin = ids.ViewOrigin.decode(view.get("private_metadata"))
            if (origin.window is not None) != (kind == "close"):
                raise ids.BadValue("bad metadata")  # only Close now's confirmation names a window
            if origin.run is None and kind in NAMES_A_RUN:
                raise ids.BadValue("bad metadata")  # these name a run; Details and a join-late pick may
            if (origin.opened is not None) != (kind == "adjust"):
                raise ids.BadValue("bad metadata")  # only Adjust says what it opened with
            if (origin.proposal is not None) != (kind in CONFIRMS_A_PICK):
                raise ids.BadValue("bad metadata")  # only a pick's confirmation names a pick
            form: Any
            if kind == "close":
                form = origin.window
            elif kind in CONFIRMS_A_PICK:
                form = origin.proposal
            elif kind in CHOOSES_GOING_OUT:
                form = CHOOSES_GOING_OUT[kind]
            else:
                form = FORMS[kind](values)
        except FormError as exc:
            await ack(response_action="errors", errors={exc.block_id: str(exc)})
            return
        except ids.BadValue:
            log.warning("slack modal with values this app didn't write")
            await ack()
            return
        places = kind == "nominate" or (isinstance(form, ProposalInput) and form.mode is Mode.DINE_IN)
        if kind == "adjust" or places:  # their rules need the call, and show next to the field they refuse
            errors = await (
                self._adjust_errors(user, origin, form)
                if kind == "adjust"
                else self._named_place_errors(user, origin.event_id, form)
            )
            if errors:
                await ack(response_action="errors", errors=errors)
                return
        await ack()
        source = Source(user, channel_id=origin.channel_id, home=origin.home)
        self._spawn_once(body, self._save(source, origin, kind, form))

    async def _save(self, source: Source, origin: ids.ViewOrigin, kind: str, form: Any) -> bool:
        member = await self._member(source)
        if member is None:
            return True
        event_id = origin.event_id

        async def work() -> str | None:
            if kind == "close":
                return await self._close(member, event_id, form, origin.run)
            if kind == "cancel":
                return await self._cancel(member, event_id, form, origin.run)
            if kind == "decision_time":
                return await self._move_decision_time(member, event_id, form, origin.run)
            if kind == "feedback":
                return await self._give_feedback(member, event_id, form, origin.run)
            if kind == "invite":
                return await self._invite(member, event_id, form, origin.run)
            if kind == "assign":
                return await self._assign(member, origin, form)
            if kind == "adjust":
                return await self._adjust(member, origin, form)
            if kind == "away":
                return await self._away(member, event_id, form)
            if kind == "nominate":
                return await self._nominate(member, source, event_id, form, origin.run)
            if kind in CHOOSES_GOING_OUT:
                return await self._choose_going_out(member, event_id, form, origin.run)
            async with self.sessionmaker() as db:
                if kind == "details":
                    await calls.save_details(db, member, event_id, form, run=origin.run, now=self.clock())
                    return None
                if kind == "lock":
                    await calls.lock(db, member, event_id, form, run=origin.run, now=self.clock())
                    return None
                if kind == "break_tie":
                    await coordinator.break_tie(db, member, event_id, form, run=origin.run, now=self.clock())
                    return None
                await calls.add_proposal(
                    db,
                    member,
                    event_id,
                    form.mode,
                    item_id=form.item_id,
                    free_text=form.free_text,
                    cuisine_id=form.cuisine_id,
                    join_late=origin.run is not None,  # only the modal that asked names a run (#76)
                    run=origin.run,
                    now=self.clock(),
                )
                return None

        return await self._run(source, member, work)

    # App Home ----------------------------------------------------------------------------------

    async def _home(self, user: str) -> None:
        async with self.sessionmaker() as db:
            member = await slack_members.member_for_slack_user(db, user)
        try:
            if member is None:
                await self._unknown(Source(user, home=True))
            elif not member.active:
                await self.publish_home(user, None, INACTIVE)
            else:
                await self.publish_home(user, member)
        except SLACK_ERRORS as exc:
            log.warning("slack home publish failed", extra={"error": str(exc)})

    # The slash command -------------------------------------------------------------------------

    async def _command(self, ack: Callable[..., Awaitable[None]], body: dict[str, Any]) -> None:
        if not self._team_ok(body.get("team_id")):
            await ack(response_type="ephemeral", text=WRONG_WORKSPACE)
            return
        words = str(body.get("text") or "").split()
        sub, args = (words[0].lower(), words[1:]) if words else ("help", [])
        discards = sub == "discard" and is_test_instance(self.instance_label)  # #60: test only
        user, channel = body.get("user_id"), body.get("channel_id")
        if sub not in {"call", "cancel", "schedule", "offer", "log"} and not discards:
            text = JOIN_FIRST  # the app's URL and revision are for the household
            try:
                if not isinstance(user, str) or await self._known(user):
                    text = self.command_reply(sub)
            except Exception:
                log.exception("slack command lookup failed")
                text = BROKEN  # never the join reply: they may well be a member
            await ack(response_type="ephemeral", text=text)  # Slack waits 3 seconds
            return
        await ack()
        if isinstance(user, str):
            source = Source(user, channel_id=channel if ids.is_channel_id(channel) else None)
            if sub == "call":
                self._spawn(self._call(source, [word.lower() for word in args]))
            elif sub in {"offer", "log"}:
                self._spawn(self._form_command(source, sub, body.get("trigger_id")))
            elif sub == "schedule":
                self._spawn(self._schedule_command(source))
            elif sub == "discard":
                self._spawn(self._discard_command(source, [word.lower() for word in args]))
            else:
                self._spawn(self._cancel_command(source, args))

    async def _known(self, slack_user: str) -> bool:
        """Whether Dinnerbell has a member, active or not, for this Slack user."""
        async with self.sessionmaker() as db:
            return await slack_members.member_for_slack_user(db, slack_user) is not None

    def command_reply(self, sub: str) -> str:
        url = self.links.url
        match sub:
            case "prefs" | "preferences":
                return f"Set what you like and what you'd rather skip: <{url('/preferences')}|your preferences>."
            case "catalog":
                return f"Browse and add meals and restaurants: <{url('/catalog')}|the catalog>."
            case "history":
                return f"See what the household ate lately: <{url('/history')}|history>."
            case "version":
                return self.version_reply()
            case "discard":  # reached only on an unlabeled instance; see _command
                return DISCARD_REFUSED
            case _:
                help_text = HELP.format(command=self.command, today=url("/"))
                if is_test_instance(self.instance_label):
                    help_text += "\n" + DISCARD_HELP.format(command=self.command)
                return f"{help_text}\n{version_line(self.version, self.instance_label)}"

    def version_reply(self) -> str:
        """Which version, build, instance, and schema revision is answering. None of it is
        secret: /healthz shows the version and label, and the revision follows from the version.
        Still only the household gets it: someone Dinnerbell doesn't know gets ``JOIN_FIRST``."""
        line = version_line(self.version, self.instance_label)
        return f"{line} · database {escape(self.schema_revision)} · {version_link(self.version)}"

    async def _call(self, source: Source, args: list[str]) -> None:
        member = await self._member(source)
        if member is None:
            return

        async def work() -> Done:
            async with self.sessionmaker() as db:
                today = await slack_members.today(db, member, now=self.clock())
                slot, day, early = parse_call_args(args, today, command=self.command)
                try:
                    event = await calls.start_call(
                        db, member, slot, day, now=self.clock(), instance_label=self.instance_label
                    )
                except CallExists:
                    scheduled = await event_views.scheduled_call(db, member, slot, day) if early else None
                    if scheduled is None:
                        raise
                    event = scheduled  # posting a call that's scheduled already
                if not early:
                    return self._started(await event_views.event_view(db, member, event.id, now=self.clock()), today)
            return await self._post_now(member, event.id, None)

        await self._run(source, member, work)

    async def _form_command(self, source: Source, sub: str, trigger: object) -> None:
        """``offer`` and ``log``: open the modal, as **Make an offer** on Home does."""
        member = await self._member(source)
        if member is None:
            return

        async def work() -> str | Mrkdwn | None:
            if sub == "offer":
                return await self._open_offer(member, source, trigger)
            return await self._open_log(member, source, trigger)

        await self._run(source, member, work)

    async def _schedule_command(self, source: Source) -> None:
        """``schedule``: each slot's standing schedule, with a link to change it on the web
        (FR-44). Changing it happens on the web, where the whole form fits."""
        member = await self._member(source)
        if member is None:
            return

        async def work() -> str | None:
            async with self.sessionmaker() as db:
                schedules = await schedule_service.slot_schedules_for(db, member)
            reply = schedule_reply(schedules, self._context())
            try:
                if source.channel_id is None:
                    raise PermanentDeliveryError("no channel to reply in")
                await self.api.ephemeral(source.channel_id, source.user_id, reply.text, reply.blocks)
            except SLACK_ERRORS:  # not in that channel, for example: a direct message instead
                await self.api.post(source.user_id, reply.payload())
            return None

        await self._run(source, member, work)

    async def _cancel_command(self, source: Source, args: list[str]) -> None:
        """``cancel [breakfast|lunch|dinner] [day] [reason]``: call off that call, or today's only
        open one. Offers count too (#149): without a slot, the member's own open offers; with one,
        any open offer they may call off there, an admin's being anyone's. An open call they may
        call off comes first in its slot, as before offers counted."""
        member = await self._member(source)
        if member is None:
            return
        if member.is_guest:  # before looking anything up, so the reply says nothing about calls (#38)
            await self.tell(source, REFUSED[GuestAction.CALL_OFF], member=member)
            return

        async def work() -> str | None:
            async with self.sessionmaker() as db:
                today = await slack_members.today(db, member, now=self.clock())
                slot, day, reason = parse_cancel_args(args, today, command=self.command)
                on = day or today
                found = await event_views.calls_on(db, member, on)
                offered = await event_views.offers_on(db, member, on)
            when = "today" if on == today else f"on {day_label(on)}"
            # A call they may call off comes first in its slot; one they may not leaves the slot to
            # their offer, so `cancel lunch` reaches it (#149).
            open_calls = {e.slot for e in found if e.state.is_open and event_views.may_cancel(e, member)}
            offered = [event for event in offered if event.slot not in open_calls]
            if slot is not None:
                found = [event for event in found if event.slot is slot]
                theirs = [event for event in offered if event.slot is slot]
                if slot not in open_calls and theirs:
                    if len(theirs) > 1:
                        raise EventRuleViolation(MANY_OFFERS.format(slot=slot.value, when=when), code="many_offers")
                    found = theirs
                if not found:
                    raise EventRuleViolation(f"There's no {slot.value} call {when}.", code="no_call")
            else:
                # Without a slot, only their own offers: an admin names the slot to call off
                # someone else's (#149).
                mine = [event for event in offered if event.created_by == member.id]
                callable_off = [e for e in found if e.state.is_open and e.slot in open_calls]
                found = (callable_off + mine) or [e for e in found if e.state.is_open]
                if not found:
                    raise EventRuleViolation(NO_OPEN_CALL.format(when=when), code="no_call")
                if len(found) > 1:
                    named = "" if on == today else f" {on.isoformat()}"
                    slots = [s for s in Slot if any(event.slot is s for event in found)]  # in the order of the day
                    if len(slots) == 1:  # two offers in one slot
                        raise EventRuleViolation(MANY_OFFERS.format(slot=slots[0].value, when=when), code="many_offers")
                    return which_call(slots, when=when, command=self.command, day=named)
            return await self._cancel(member, found[0].id, reason, None)

        await self._run(source, member, work)

    async def _discard_command(self, source: Source, args: list[str]) -> None:
        """``discard [breakfast|lunch|dinner] [today|tomorrow|YYYY-MM-DD]``, on a test instance only (#60):
        discard that call, dinner today by default. The service checks for an admin."""
        member = await self._member(source)
        if member is None:
            return
        if member.is_guest:  # before looking anything up (#38)
            await self.tell(source, GUESTS_DONT, member=member)
            return

        async def work() -> str | None:
            async with self.sessionmaker() as db:
                today = await slack_members.today(db, member, now=self.clock())
                try:
                    slot, day, early = parse_call_args(args, today, command=self.command)
                    if early:  # `now` means nothing to a discard
                        raise EventRuleViolation(DISCARD_USAGE, code="usage")
                except EventRuleViolation:
                    raise EventRuleViolation(DISCARD_USAGE.format(command=self.command), code="usage") from None
                when = "today" if day == today else f"for {day_label(day)}"
                found = [event for event in await event_views.calls_on(db, member, day) if event.slot is slot]
                if not found:
                    raise EventRuleViolation(f"There's no {slot.value} call {when}.", code="no_call")
                await discard.discard_call(
                    db,
                    member.household_id,
                    found[0].id,
                    actor=member,
                    instance_label=self.instance_label,
                    now=self.clock(),
                )
            return f"Discarded the {slot.value} call {when}. Start a fresh one with `{self.command} call`."

        await self._run(source, member, work)


DISCARD_HELP = (
    "• Test instance: `{command} discard` deletes today's dinner call and everything in it, so a fresh "
    "one can start. Add `breakfast`, `lunch`, or a day. Admins only."
)
DISCARD_REFUSED = "Discarding a call works only on a test instance."
DISCARD_USAGE = "Try `{command} discard`, `{command} discard lunch`, or `{command} discard dinner 2026-10-24`."
HELP = (
    "*Dinnerbell* helps the household decide what to eat.\n"
    "• `{command} call` starts a dinner call for today. Add `breakfast` or `lunch`, `tomorrow`, or a date "
    "like `2026-10-24`. A later day's call posts at its usual time that day; add `now` to post it now.\n"
    "• `{command} cancel` calls off today's call, or your offer. Add `breakfast`, `lunch`, or `dinner`, a day, "
    "and a reason, like `{command} cancel dinner Pizza at Grandma's`.\n"
    "• `{command} prefs` links to your preferences.\n"
    "• `{command} catalog` and `{command} history` link to the catalog and meal history.\n"
    "• `{command} version` says which version of Dinnerbell is answering.\n"
    "• `{command} schedule` shows when calls go out, with a link to change it.\n"
    "• `{command} offer` offers a meal you're making, getting, or going out to, with seats to spare. Lunch offers "
    "start as pickup at the usual lunch time.\n"
    "• `{command} log` records a meal the household ate outside Dinnerbell.\n"
    "Open the Dinnerbell app's Home tab for today's calls, or <{today}|the web app>."
)
CALL_USAGE = (
    "Try `{command} call`, `{command} call breakfast`, `{command} call lunch tomorrow`, "
    "`{command} call lunch tomorrow now`, or `{command} call dinner 2026-10-24`."
)
POST_WORDS = frozenset({"now", "early"})
"""Words in ``call`` that post a later day's call now instead of at its usual time (#59)."""
CANCEL_USAGE = (
    "Try `{command} cancel`, `{command} cancel lunch`, or `{command} cancel dinner tomorrow Pizza at Grandma's`."
)
NO_OPEN_CALL = "There's no open call or offer to call off {when}."
MANY_OFFERS = (
    "You can call off more than one {slot} offer {when}. "
    "Use Call it off on the one you mean, in the channel or on Home."
)
WHICH_CALL = "{open} are {all} open {when}. Which one? Try {tries}, and add a reason after it if you like."


def which_call(slots: Sequence[Slot], *, when: str, command: str, day: str) -> str:
    """``cancel`` without a slot, when more than one call is open on that day: "Lunch and dinner
    are both open today. Which one? Try `/dinnerbell cancel lunch` or `/dinnerbell cancel
    dinner`, …". ``slots`` are in the order of the day; ``day`` is " 2026-10-23" for a later day."""
    names = [slot.value for slot in slots]
    tries = [f"`{command} cancel {name}{day}`" for name in names]
    return WHICH_CALL.format(
        open=_series(names, "and").capitalize(),
        all="both" if len(names) == 2 else "all",
        when=when,
        tries=_series(tries, "or"),
    )


def _late_vote(view: EventView) -> str:
    """How a late joiner's vote counts, from their answer now (#76)."""
    return LATE_VOTE_NOTE[view.mine is not None and view.mine.vote_counts]


def _series(words: Sequence[str], joiner: str) -> str:
    """ "a or b", or "a, b, or c"."""
    if len(words) < 3:
        return f" {joiner} ".join(words)
    return f"{', '.join(words[:-1])}, {joiner} {words[-1]}"


_ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
FORMS: dict[str, Callable[[Any], Any]] = {
    "details": parse_details,
    "proposal": parse_proposal,
    "cancel": parse_cancel,
    "feedback": parse_feedback,
    "invite": parse_invite,
    "assign": parse_assign,
    "adjust": parse_adjust,
    "away": parse_away,
    "decision_time": parse_decision_time,
    "nominate": parse_nomination,
}
"""Each modal's form parser, by kind. The confirmations of Close now and ``CONFIRMS_A_PICK`` have
no fields."""
CONFIRMS_A_PICK = frozenset({"lock", "break_tie"})
"""The modals that confirm Lock this or Break the tie, whose metadata names the pick (#214)."""
CHOOSES_GOING_OUT = {"go_out": True, "stay_in": False}
"""The confirmations of **Go out** and **Stay in** from the call's ⋯ after a tie (#57): whether each
goes out. They have no fields."""
GOING_OUT_CHOICES = {ids.MenuChoice.GO_OUT: True, ids.MenuChoice.STAY_IN: False}
NAMES_A_RUN = frozenset(
    {
        "cancel",
        "close",
        "feedback",
        "assign",
        "adjust",
        "away",
        "decision_time",
        "nominate",
        *CHOOSES_GOING_OUT,
        *CONFIRMS_A_PICK,
    }
)
"""The modals whose metadata names the run they were opened for."""


GUEST_TAPS = frozenset(
    {
        *ids.CARD_RESPOND,
        *ids.CARD_OFFER,
        *ids.CARD_WITHDRAW,
        ids.CARD_COORDINATE,
        ids.ANSWER,
        ids.CALL_COORDINATE,
        ids.COORDINATE,
        *ids.RESPOND,
        *ids.OFFER,
        ids.MARK_DONE,
    }
)
"""Buttons that reach a service when a guest taps them (#38): answering and the roles. So do **I'll
coordinate** and **Mark done**, which the channel's messages show to everyone: the service refuses
them, and says why (``domain.guests.REFUSED``, #227). Everything else is refused here, before any
service runs; the services refuse it again."""
JOINED = {
    guests.JoinedAs.GUEST: (
        "Welcome to Dinnerbell! You're in as a guest. When a member invites you to a meal, you'll get a "
        "message here, and you can say whether you're in."
    ),
    guests.JoinedAs.MEMBER: "Welcome! Your Slack account is now linked to your Dinnerbell membership.",
    guests.JoinedAs.ALREADY: "You're in Dinnerbell already.",
}


NO_EMAIL = (
    "Slack doesn't share their email, or they're a Slack guest, so make them a member on {members}, with their email."
)
JOIN_OFFER = (
    "You're not in Dinnerbell yet. Join as a guest: household members can then invite you to meals, "
    "and the admin can make you a member."
)


def _opened(opened: ids.Opened) -> Adjustment:
    return Adjustment(
        opened.meal_time,
        opened.assignee_id,
        opened.coordinator_id,
        opened.mode,
        opened.pickup_id,
        item_id=opened.item_id,
    )


SWITCHED = {Mode.COOK: "It's home-cooked now.", Mode.PICKUP: "It's pickup now.", Mode.DELIVERY: "It's delivery now."}
"""Adjust's reply when it switched the way of getting the meal (#154)."""


def _place_said(decision: DecisionInfo) -> list[str]:
    """Adjust's reply when it changed the place (#219): the place and the way, and any role the
    way has that nobody does yet, since nothing stopped the change for it. While the coordinator
    is choosing, that's what the choosing is for."""
    proposal = decision.proposal
    said = [f"It's {proposal.item.name}, {proposal.mode.label.lower()}, now."]
    held = {a.role for a in decision.assignments}
    empty = [ROLE_PHRASES[role] for role in MODE_ROLES[proposal.mode] if role not in held]
    if empty and decision.roles_due_at is None:
        said.append(f"Nobody is {' or '.join(empty)} yet.")
    return said


def adjusted(changed: Adjustment, view: EventView, opened: Adjustment | None = None) -> str:
    """The reply to an Adjust: what changed, in plain words (``tell`` escapes them). A role whose
    person is the same as ``opened`` showed, in the same way, goes unsaid (#178)."""
    if changed.empty:
        return ADJUSTED_NOTHING
    names = {p.id: p.name for p in view.members}
    said: list[str] = []
    if changed.meal_time is not None and view.decision is not None:
        said.append(f"The meal time is {local_clock(view.decision.meal_time, view.info.timezone)}.")
    if changed.place_asked and view.decision is not None:
        said += _place_said(view.decision)
    if changed.mode is not None:
        said.append(SWITCHED[changed.mode])
    if (changed.assignee_id is not None or changed.pickup_id is not None) and view.roles is not None:
        same_way = changed.mode is None
        doing: dict[int, list[str]] = {}
        lead = changed.assignee_id
        if lead is not None and not (same_way and opened is not None and opened.assignee_id == lead):
            doing[lead] = [ROLE_PHRASES[LEAD_ROLE[view.roles.mode]]]
        pickup = changed.pickup_id if view.roles.mode is Mode.PICKUP else None  # #178
        if pickup is not None and not (same_way and opened is not None and opened.pickup_id == pickup):
            doing.setdefault(pickup, []).append(ROLE_PHRASES[AssignmentRole.PICKUP])
        lines = [f"{names.get(who, 'They')} is {' and '.join(roles)}" for who, roles in doing.items()]
        if lines:
            said.append(f"{' and '.join(lines)}, and {'is' if len(lines) == 1 else 'they are'} told.")
    if changed.coordinator_id is not None:
        said.append(f"{names.get(changed.coordinator_id, 'They')} is coordinating now, and is told.")
    return " ".join(["Saved.", *said])


def join_offer_message() -> Message:
    text = JOIN_OFFER
    join = button("Join Dinnerbell", ids.JOIN_DINNERBELL, ids.JOIN_DINNERBELL, style="primary")
    return Message(text, [section(text), actions(join, block_id="join")])


def seat_reply(seat: offers.Seat) -> str:
    """Where a member stands on an offer after a tap on it."""
    left = "It's full now." if seat.seats_left == 0 else f"{seat.seats_left} spare."
    if seat.offerer:
        guests = f", with {seat.guests} guest{'' if seat.guests == 1 else 's'}" if seat.guests else ""
        return f"It's your offer, so you're in{guests}. {left}"
    if not seat.joined:
        return f"Got it: you're not joining {seat.item_name}. {left}"
    guests = f" with {seat.guests} guest{'' if seat.guests == 1 else 's'}" if seat.guests else ""
    return f"You're in for {seat.item_name}{guests}. {left} To drop out, tap Can't make it."


def posted_offer_reply(posted: offers.Posted) -> str:
    slot, day = posted.slot.value, day_label(posted.day)
    if posted.path is OfferPath.NOMINATE:
        return (
            f"The {slot} call for {day} is taking answers, so {posted.item_name} is nominated on it now. You're in, "
            "and you'd go out. Thanks!"
        )
    if posted.path is OfferPath.ATTACH and posted.mode is Mode.DINE_IN:
        return (
            f"The household is going out for {slot} on {day}, so {posted.item_name} is one of the places to vote on "
            "now. Thanks!"
        )
    if posted.path is OfferPath.ATTACH:
        return (
            f"The {slot} call for {day} is open, so {posted.item_name} is a proposal on it now, and you're in to "
            "make it happen. Thanks!"
        )
    if posted.path is OfferPath.REPLACE:
        return f"Posted your {slot} offer for {day}. It replaces the {slot} call scheduled for that day. Thanks!"
    return f"Posted your {slot} offer for {day} in the Dinnerbell channel. Thanks for sharing!"


def parse_call_args(args: list[str], today: date, *, command: str = DEFAULT_COMMAND) -> tuple[Slot, date, bool]:
    """``call [breakfast|lunch|dinner] [today|tomorrow|YYYY-MM-DD] [now|early]``, in any order. Dinner
    today by default. The flag is whether to post a later day's call now (#59)."""
    slot, day, early = Slot.DINNER, today, False
    for word in args:
        if word in {s.value for s in Slot}:
            slot = Slot(word)
        elif word in POST_WORDS:
            early = True
        elif word == "today":
            day = today
        elif word == "tomorrow":
            day = today + timedelta(days=1)
        else:
            try:
                day = date.fromisoformat(word)
            except ValueError:
                raise EventRuleViolation(CALL_USAGE.format(command=command), code="usage") from None
    return slot, day, early


def parse_cancel_args(
    args: list[str], today: date, *, command: str = DEFAULT_COMMAND
) -> tuple[Slot | None, date | None, str | None]:
    """``cancel [breakfast|lunch|dinner] [today|tomorrow|YYYY-MM-DD] [reason]``: the slot and the day, in
    either order, then the reason, which keeps its case. Only the first slot and the first day
    count, so after ``dinner`` a reason can start with "lunch". Slack escapes ``&``, ``<``, and ``>`` in a
    command's text; the reason gets them back, and is escaped again wherever it's shown."""
    slot: Slot | None = None
    day: date | None = None
    rest = list(args)
    while rest:
        word = rest[0].lower()
        if slot is None and word in {s.value for s in Slot}:
            slot = Slot(word)
        elif day is None and word in {"today", "tomorrow"}:
            day = today if word == "today" else today + timedelta(days=1)
        elif day is None and _ISO_DAY.fullmatch(word):
            try:
                day = date.fromisoformat(word)
            except ValueError:
                raise EventRuleViolation(CANCEL_USAGE.format(command=command), code="usage") from None
        else:
            break
        rest.pop(0)
    reason = " ".join(rest).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    return slot, day, reason or None


def _maybe(mine: Response | None) -> bool:
    return mine is not None and mine.status is Status.MAYBE


def home_done(action_id: str, slot: str) -> str:
    """The line Home shows after a card button there worked (#84), as its older buttons did."""
    if action_id in ids.CARD_TOGGLE_GO_OUT:
        return WOULD_GO_OUT[ids.CARD_TOGGLE_GO_OUT[action_id]]
    if action_id in ids.CARD_GOING_OUT:
        return GOING_OUT_SAID[ids.CARD_GOING_OUT[action_id]]
    if action_id in ids.CARD_RESPOND:
        return CONFIRM[ids.ACTION_FOR_STATUS[ids.CARD_RESPOND[action_id]]].format(slot=slot)
    if action_id in ids.CARD_OFFER:
        return OFFERED[ids.CARD_OFFER[action_id]]
    if action_id in ids.CARD_WITHDRAW:
        return WITHDRAWN[ids.CARD_WITHDRAW[action_id]]
    return CONFIRM[ids.COORDINATE].format(slot=slot)


def _get(data: object, *path: str) -> object:
    for key in path:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


@contextlib.contextmanager
def _going_out_words() -> Iterator[None]:
    """Around a going-out action (#57): a refusal shows ``GOING_OUT_REFUSALS``' line for its code,
    the shared codes too, with the code kept for the log."""
    try:
        yield
    except EventRuleViolation as exc:
        shown = going_out_refusal(exc, going_out_action=True)
        if shown == str(exc):
            raise
        raise EventRuleViolation(shown, code=exc.code) from None


def _refused(exc: Exception, notice: str, member: Member, event_id: int, action_id: str, *, moved_on: bool) -> None:
    """Log a refused tap on a card or reminder once (#74, #75), saying whether the call had
    moved on, when the card shows only that and the refusal follows in a line of its own."""
    activity.refused(exc, notice, member, event_id=event_id, action=action_id, moved_on=moved_on or None)
