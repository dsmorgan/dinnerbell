# SPDX-License-Identifier: AGPL-3.0-or-later
"""The tools #400 adds, each through the use case the call page runs, as the member with a
member's role, and each a draft with **Confirm**, never an action at once:

- In private only, for the coordinator: **Start the vote now** and **Decide now**
  (``draft_close_window``, FR-56), and moving the decision time (``draft_decision_time``, #198).
- In any conversation: **I'll coordinate** (``draft_coordinate``), posting a call early, starting
  it first if there's none yet (``draft_post_call``, #59), and, for the guest's inviter only,
  taking a guest off the call (``draft_uninvite_guest``) and changing the dietary needs of a guest
  without Slack (``draft_guest_needs``, FR-57).

For each: the member who may gets a draft and Confirm does it, someone who may not is refused
(an admin included), and Confirm writes the use case's audit row with the member as the actor.

The household is the usual one (``tests.support.calls.furnish``): Alex (the admin), Sam, Kim, and
Lee. The assistant is on.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from dinnerbell.config import Settings
from dinnerbell.db.models import AssistantDraftRow
from dinnerbell.domain.assistant import AssistantSettings, Pseudonyms, slack_key
from dinnerbell.domain.catalog import TagKind
from dinnerbell.domain.events import (
    DECISION_TIME_MOVERS,
    EventRuleViolation,
    EventState,
    RoleOffer,
    Status,
    WindowMoved,
)
from dinnerbell.domain.guests import NEEDS_WHILE_OPEN, NOT_THE_INVITER, THEIR_OWN_NEEDS, GuestInput
from dinnerbell.domain.meals import Slot
from dinnerbell.services import call_admin, calls, coordinator, guests
from dinnerbell.services.assistant import admin, call_drafts, draft_log, drafts, tools
from dinnerbell.services.assistant.runtime import AssistantConfig
from dinnerbell.services.assistant.tools import ToolResult, ToolSession
from dinnerbell.services.database import Database, open_database
from tests.support.calls import OPENS, RESPOND_BY, House, dinner_id, furnish, make_house
from tests.support.clock import FakeClock
from tests.test_guests import add_guest

pytestmark = pytest.mark.anyio

CONFIGURED = AssistantConfig(key_set=True)
DINNER = {"slot": "dinner", "day": "today"}
DM = slack_key("D0KIM", "1790000000.000100")
THREAD = slack_key("C0HOUSE", "1790000000.000200")


@pytest.fixture
def settings_overrides() -> dict[str, Any]:
    return {"anthropic_api_key": "sk-ant-test-not-a-real-key"}


@pytest.fixture
async def database(migrated: Settings) -> AsyncIterator[Database]:
    database = open_database(migrated.async_database_url)
    yield database
    await database.close()


@pytest.fixture
async def house(database: Database, clock: FakeClock, migrated: Settings) -> AsyncIterator[House]:
    house = await furnish(await make_house(database.sessionmaker, clock, migrated.admin_email))
    async with house.sessionmaker() as db:
        await admin.update_assistant(db, CONFIGURED, house["Alex"], AssistantSettings(enabled=True), now=house.clock())
    yield house
    await house.close()


async def act(house: House, use_case: Any, *args: Any, **kwargs: Any) -> Any:
    async with house.sessionmaker() as db:
        return await use_case(db, *args, now=house.clock(), **kwargs)


async def tool(house: House, name: str, args: dict[str, Any], *, who: str, private: bool = True) -> ToolResult:
    member = house[who]
    session = ToolSession(key=DM if private else THREAD, pseudonyms=Pseudonyms().with_member(member.id))
    async with house.sessionmaker() as db:
        return await tools.run_tool(
            name, args, db=db, member=member, private=private, now=house.clock(), session=session
        )


def draft_id(result: ToolResult) -> int:
    assert not result.is_error, result.content
    assert result.content.startswith("Draft "), result.content  # a draft, never done at once
    return int(result.content.split()[1])


async def row(house: House, draft: int) -> AssistantDraftRow:
    async with house.sessionmaker() as db:
        found = await db.get(AssistantDraftRow, draft)
    assert found is not None
    return found


async def confirm(house: House, who: str, draft: int) -> Any:
    async with house.sessionmaker() as db:
        return await drafts.confirm_draft(db, house.clock, CONFIGURED, house[who], draft)


async def collecting(house: House, *, coordinator_name: str | None = "Kim") -> int:
    """Dinner is open for answers: Kim, Sam, and Lee are in, Sam offers to pick up, Alex hasn't
    answered, and Kim coordinates."""
    house.clock.now = OPENS
    await house.tick()
    event_id = await dinner_id(house)
    for name in ("Kim", "Sam", "Lee"):
        await act(house, calls.respond, house[name], event_id, Status.IN)
    await act(house, calls.offer_role, house["Sam"], event_id, RoleOffer.PICKUP, True)
    if coordinator_name is not None:
        await act(house, calls.claim_coordinator, house[coordinator_name], event_id)
    assert (await house.event(event_id)).state is EventState.COLLECTING
    return event_id


async def voting(house: House) -> int:
    """Alex, Sam, Kim, and Lee are in; it's voting, and Kim coordinates."""
    house.clock.now = OPENS
    await house.tick()
    event_id = await dinner_id(house)
    for name in ("Alex", "Sam", "Kim", "Lee"):
        await act(house, calls.respond, house[name], event_id, Status.IN)
    house.clock.now = RESPOND_BY
    await house.tick()
    assert (await house.event(event_id)).state is EventState.VOTING
    await act(house, call_admin.assign_coordinator, house["Alex"], event_id, house["Kim"].id)
    return event_id


async def audited(house: House, action: str, prefix: str = "event.") -> Any:
    found = [a for a in await house.audits(prefix) if a.action == action]
    assert found, action
    return found[-1]


# Start the vote now, and Decide now (FR-56) ----------------------------------------------------


async def test_the_coordinator_drafts_start_the_vote_now_and_confirm_opens_voting(house: House) -> None:
    event_id = await collecting(house)
    draft = draft_id(await tool(house, "draft_close_window", DINNER, who="Kim"))
    stored = await row(house, draft)
    assert (stored.kind, stored.title, stored.direct) == ("close", "Start the vote now: today's dinner call", False)
    assert stored.lines[0].startswith("Responses close for everyone now, and the vote on the proposals starts.")
    assert (await house.event(event_id)).state is EventState.COLLECTING  # nothing until Confirm

    done = await confirm(house, "Kim", draft)
    assert done.text == "Confirmed. Answers are closed for today's dinner call."
    assert (await house.event(event_id)).state is EventState.VOTING
    closed = await audited(house, "event.window_closed")
    assert closed.actor_member_id == house["Kim"].id
    assert closed.payload["window"] == "respond" and closed.payload["as"] == "coordinator"


async def test_the_coordinator_drafts_decide_now_and_confirm_decides(house: House) -> None:
    event_id = await voting(house)
    draft = draft_id(await tool(house, "draft_close_window", DINNER, who="Kim"))
    assert (await row(house, draft)).title == "Decide now: today's dinner call"
    await confirm(house, "Kim", draft)
    assert (await house.event(event_id)).state is EventState.DECIDED
    assert (await audited(house, "event.window_closed")).payload["window"] == "vote"


@pytest.mark.parametrize("who", ["Sam", "Alex"])
async def test_only_the_coordinator_closes_a_window_never_an_admin_through_the_assistant(
    house: House, who: str
) -> None:
    event_id = await collecting(house)
    result = await tool(house, "draft_close_window", DINNER, who=who)
    assert result == ToolResult("Only the coordinator or an admin can close it now.", is_error=True)
    assert (await house.event(event_id)).state is EventState.COLLECTING


async def test_a_close_drafted_before_the_deadline_never_closes_the_next_window(house: House) -> None:
    """Answers closed after the draft, here by an admin's Close now, so Confirm would close the vote
    instead: the window drafted goes to the use case, which refuses."""
    event_id = await collecting(house)
    draft = draft_id(await tool(house, "draft_close_window", DINNER, who="Kim"))
    await act(house, calls.close_window, house["Alex"], event_id)
    assert (await house.event(event_id)).state is EventState.VOTING
    with pytest.raises(WindowMoved):
        await confirm(house, "Kim", draft)
    assert (await house.event(event_id)).state is EventState.VOTING


# Moving the decision time (#198) ---------------------------------------------------------------


async def test_the_coordinator_drafts_moving_the_decision_time_and_confirm_moves_it(house: House) -> None:
    event_id = await voting(house)
    before = (await house.event(event_id)).vote_deadline
    assert before is not None
    draft = draft_id(await tool(house, "draft_decision_time", DINNER | {"move": "plus15"}, who="Kim"))
    stored = await row(house, draft)
    assert stored.kind == "decision_time"
    assert stored.title == "Move the decision time for today's dinner 15 minutes later"
    assert stored.lines == ["The decision time moves from 5:15 PM to 5:30 PM, and the call's messages show it."]
    assert (await house.event(event_id)).vote_deadline == before

    done = await confirm(house, "Kim", draft)
    assert done.text == "Confirmed. The decision time for today's dinner call is 5:30 PM."
    assert (await house.event(event_id)).vote_deadline == before + timedelta(minutes=15)
    moved = await audited(house, "event.deadline_moved")
    assert moved.actor_member_id == house["Kim"].id and moved.payload["as"] == "coordinator"


async def test_an_earlier_decision_time_says_it_can_close_voting(house: House) -> None:
    await voting(house)
    draft = draft_id(await tool(house, "draft_decision_time", DINNER | {"move": "minus15"}, who="Kim"))
    assert (await row(house, draft)).lines[-1].startswith("If the new time has already passed, voting closes now")


async def test_a_decision_time_moved_into_the_past_says_voting_is_closed(house: House) -> None:
    event_id = await voting(house)
    vote_by = (await house.event(event_id)).vote_deadline
    assert vote_by is not None
    house.clock.now = vote_by - timedelta(minutes=10)
    draft = draft_id(await tool(house, "draft_decision_time", DINNER | {"move": "minus15"}, who="Kim"))
    assert (await confirm(house, "Kim", draft)).text == "Confirmed. Voting is closed for today's dinner call."
    assert (await house.event(event_id)).state is EventState.DECIDED


@pytest.mark.parametrize("who", ["Sam", "Alex"])
async def test_only_the_coordinator_moves_the_decision_time(house: House, who: str) -> None:
    await voting(house)
    result = await tool(house, "draft_decision_time", DINNER | {"move": "plus30"}, who=who)
    assert result == ToolResult(DECISION_TIME_MOVERS, is_error=True)


async def test_a_decision_time_moved_since_the_draft_is_refused(house: House) -> None:
    event_id = await voting(house)
    draft = draft_id(await tool(house, "draft_decision_time", DINNER | {"move": "plus15"}, who="Kim"))
    await act(house, coordinator.move_decision_time, house["Kim"], event_id, 30)
    moved = (await house.event(event_id)).vote_deadline
    with pytest.raises(EventRuleViolation, match="moved since the draft"):
        await confirm(house, "Kim", draft)
    assert (await house.event(event_id)).vote_deadline == moved


# I'll coordinate ------------------------------------------------------------------------------


@pytest.mark.parametrize("private", [True, False])
async def test_a_member_drafts_taking_on_coordinating_and_confirm_puts_them_in(house: House, private: bool) -> None:
    """Alex, an admin, hasn't answered, and gets a member's rights. Even in private it's a draft:
    it tells everyone, and has no undo."""
    event_id = await collecting(house, coordinator_name=None)
    draft = draft_id(await tool(house, "draft_coordinate", DINNER, who="Alex", private=private))
    stored = await row(house, draft)
    assert (stored.kind, stored.direct) == ("coordinate", False)
    assert "Coordinating puts you in." in stored.lines
    assert (await house.event(event_id)).coordinator_id is None

    done = await confirm(house, "Alex", draft)
    assert done.text == "Confirmed. You coordinate today's dinner call."
    assert (await house.event(event_id)).coordinator_id == house["Alex"].id
    mine = (await house.context(event_id)).response_of(house["Alex"].id)
    assert mine is not None and mine.is_in
    assert (await audited(house, "event.coordinator_claimed")).actor_member_id == house["Alex"].id


async def test_taking_on_coordinating_is_refused_once_the_members_answer_changed_since_the_draft(
    house: House,
) -> None:
    """Lee is in when the card says coordinating keeps them as they are; answering Out after it
    would make Confirm put them back in, which the card never said."""
    event_id = await collecting(house, coordinator_name=None)
    draft = draft_id(await tool(house, "draft_coordinate", DINNER, who="Lee"))
    assert (await row(house, draft)).payload == {"state": "collecting", "joins": "", "nominations": ""}
    await act(house, calls.respond, house["Lee"], event_id, Status.OUT)
    with pytest.raises(EventRuleViolation, match="changed since the draft"):
        await confirm(house, "Lee", draft)
    assert (await house.event(event_id)).coordinator_id is None


async def test_taking_on_coordinating_is_refused_while_someone_coordinates(house: House) -> None:
    await collecting(house)
    result = await tool(house, "draft_coordinate", DINNER, who="Lee")
    assert result == ToolResult("Someone is already coordinating. They can hand it off to you.", is_error=True)
    assert (await tool(house, "draft_coordinate", DINNER, who="Kim")) == ToolResult(
        call_drafts.NOTHING_TO_DO, is_error=True
    )


# Posting a call early (#59) ------------------------------------------------------------------


async def test_a_member_drafts_posting_tomorrows_call_now_and_confirm_posts_it(house: House) -> None:
    tomorrow = house.clock().date() + timedelta(days=1)
    event = await act(house, calls.start_call, house["Kim"], Slot.LUNCH, tomorrow)
    assert event.state is EventState.SCHEDULED
    args = {"slot": "lunch", "day": "tomorrow"}
    draft = draft_id(await tool(house, "draft_post_call", args, who="Sam", private=False))
    stored = await row(house, draft)
    assert (stored.kind, stored.title) == ("post_now", "Post tomorrow's lunch call now")
    assert (await house.event(event.id)).state is EventState.SCHEDULED

    done = await confirm(house, "Sam", draft)
    assert done.text == "Confirmed. Tomorrow's lunch call is posted."
    assert (await house.event(event.id)).state is EventState.COLLECTING
    opened = await audited(house, "event.opened")
    assert opened.actor_member_id == house["Sam"].id and "scheduled_for" in opened.payload
    again = await tool(house, "draft_post_call", args, who="Sam")
    assert again == ToolResult(call_drafts.POSTED_ALREADY, is_error=True)


async def test_posting_a_call_that_doesnt_exist_yet_starts_it_and_posts_it(house: House) -> None:
    """As the web's **Post now** and ``/dinnerbell call lunch tomorrow now`` do: no call is
    started first."""
    house.clock.now = OPENS
    tomorrow = house.clock().date() + timedelta(days=1)
    args = {"slot": "lunch", "day": "tomorrow"}
    draft = draft_id(await tool(house, "draft_post_call", args, who="Sam", private=False))
    stored = await row(house, draft)
    assert (stored.kind, stored.title, stored.event_id) == ("call", "Start and post tomorrow's lunch call now", None)
    assert stored.lines[0] == "It starts a lunch call for tomorrow and posts it now, so answers open at once."
    assert stored.payload == {"slot": "lunch", "day": tomorrow.isoformat(), "post_now": True}

    done = await confirm(house, "Sam", draft)
    assert done.text == "Confirmed. The lunch call for tomorrow is started and posted."
    event = await house.event(done.event_id)
    assert (event.slot, event.day, event.state) == (Slot.LUNCH, tomorrow, EventState.COLLECTING)
    assert (await audited(house, "event.opened")).actor_member_id == house["Sam"].id


async def test_a_start_and_post_whose_post_is_refused_still_records_the_start(
    house: House, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``start_call`` commits before ``post_now`` runs, as on the web. A refusal to post leaves the
    call started, so Confirm still returns, and the conversation records the start and why it
    didn't post."""
    house.clock.now = OPENS
    tomorrow = house.clock().date() + timedelta(days=1)
    draft = draft_id(await tool(house, "draft_post_call", {"slot": "lunch", "day": "tomorrow"}, who="Sam"))

    async def refuse(*args: Any, **kwargs: Any) -> Any:
        raise EventRuleViolation("It's too late to post this call.", code="too_late")

    recorded: list[str] = []
    record_use = draft_log.record_use

    async def spy(*args: Any, **kwargs: Any) -> bool:
        recorded.append(kwargs["outcome"])
        return await record_use(*args, **kwargs)

    monkeypatch.setattr(calls, "post_now", refuse)
    monkeypatch.setattr(draft_log, "record_use", spy)
    done = await confirm(house, "Sam", draft)
    said = "Started the lunch call for tomorrow; it posts at the usual time because it's too late to post this call."
    assert done.text == said and recorded == [said]
    event = await house.event(done.event_id)
    assert (event.slot, event.day, event.state) == (Slot.LUNCH, tomorrow, EventState.SCHEDULED)


async def test_a_start_and_post_is_refused_once_a_member_started_the_call(house: House) -> None:
    house.clock.now = OPENS
    tomorrow = house.clock().date() + timedelta(days=1)
    draft = draft_id(await tool(house, "draft_post_call", {"slot": "lunch", "day": "tomorrow"}, who="Sam"))
    started = await act(house, calls.start_call, house["Kim"], Slot.LUNCH, tomorrow)
    with pytest.raises(EventRuleViolation, match="There's a lunch call for that day now"):
        await confirm(house, "Sam", draft)
    assert (await house.event(started.id)).state is EventState.SCHEDULED
    assert (await row(house, draft)).used_at is None


async def test_a_start_and_post_is_refused_once_the_scheduler_posted_the_call(house: House) -> None:
    """Ten minutes before today's dinner opens, there's no call yet; the tick then makes and
    posts it, so the draft's start would be a second call."""
    house.clock.now = OPENS - timedelta(minutes=10)
    draft = draft_id(await tool(house, "draft_post_call", DINNER, who="Sam"))
    assert (await row(house, draft)).kind == "call"
    house.clock.now = OPENS
    await house.tick()
    event_id = await dinner_id(house)
    with pytest.raises(EventRuleViolation, match="There's a dinner call for that day now"):
        await confirm(house, "Sam", draft)
    opened = [a for a in await house.audits("event.") if a.action == "event.opened"]
    assert [a.actor_member_id for a in opened] == [None] and (await house.event(event_id)).run == 1


async def test_a_start_and_post_for_today_starts_it_and_posting_changes_nothing_more(house: House) -> None:
    """Today's call opens as it starts, so ``post_now`` finds it posted."""
    house.clock.now = OPENS - timedelta(minutes=10)
    draft = draft_id(await tool(house, "draft_post_call", DINNER, who="Sam"))
    stored = await row(house, draft)
    assert (stored.title, stored.lines[0]) == (
        "Start and post today's dinner call now",
        "It starts today's dinner call now, and Dinnerbell posts it.",
    )
    done = await confirm(house, "Sam", draft)
    assert done.text == "Confirmed. The dinner call for today is started and posted."
    assert (await house.event(done.event_id)).state is EventState.COLLECTING
    opened = [a for a in await house.audits("event.") if a.action == "event.opened"]
    assert [a.actor_member_id for a in opened] == [house["Sam"].id]  # the start's, and no second


async def test_posting_a_called_off_call_points_to_draft_call(house: House) -> None:
    house.clock.now = OPENS
    tomorrow = house.clock().date() + timedelta(days=1)
    event = await act(house, calls.start_call, house["Kim"], Slot.LUNCH, tomorrow)
    await act(house, calls.cancel_call, house["Kim"], event.id)
    result = await tool(house, "draft_post_call", {"slot": "lunch", "day": "tomorrow"}, who="Sam")
    assert result == ToolResult(call_drafts.CALLED_OFF_TO_POST, is_error=True)


async def test_posting_a_call_the_scheduler_posted_since_the_draft_changes_nothing_more(house: House) -> None:
    """Confirm takes ``post_now``'s path, which finds the call posted and leaves it as it is."""
    house.clock.now = OPENS
    friday = house.clock().date() + timedelta(days=1)
    event = await act(house, calls.start_call, house["Kim"], Slot.DINNER, friday)
    house.clock.now = datetime(2026, 10, 23, 19, 50, tzinfo=UTC)  # ten minutes before Friday's dinner opens
    draft = draft_id(await tool(house, "draft_post_call", DINNER, who="Sam"))
    house.clock.now = datetime(2026, 10, 23, 20, 0, tzinfo=UTC)
    await house.tick()
    assert (await house.event(event.id)).state is EventState.COLLECTING

    done = await confirm(house, "Sam", draft)
    assert done.text == "Confirmed. Today's dinner call is posted."
    assert (await house.event(event.id)).state is EventState.COLLECTING
    opened = [a for a in await house.audits("event.") if a.action == "event.opened"]
    assert [a.actor_member_id for a in opened] == [None]  # the scheduler's, and no other


# A guest the member invited ---------------------------------------------------------------------


async def invited(house: House, who: str = "Kim", needs: frozenset[int] = frozenset()) -> tuple[int, int]:
    """``who`` invites Jo, a new guest without Slack, to dinner while answers are open."""
    event_id = await collecting(house)
    found = await act(house, guests.invite, house[who], event_id, new_guest=GuestInput("Jo", needs))
    return event_id, found.guest.id


async def test_the_inviter_drafts_taking_their_guest_off_and_confirm_does(house: House) -> None:
    event_id, jo = await invited(house)
    draft = draft_id(await tool(house, "draft_uninvite_guest", DINNER | {"name": "jo"}, who="Kim", private=False))
    stored = await row(house, draft)
    assert (stored.kind, stored.title) == ("guest_off", "Take jo off today's dinner call")  # as Kim wrote it
    assert jo in (await house.context(event_id)).invitations

    done = await confirm(house, "Kim", draft)
    assert done.text == "Confirmed. jo is off today's dinner call."
    assert jo not in (await house.context(event_id)).invitations
    off = await audited(house, "event.guest_uninvited")
    assert off.actor_member_id == house["Kim"].id and off.payload == {"guest_id": jo}


@pytest.mark.parametrize("who", ["Sam", "Alex"])
async def test_only_the_inviter_takes_a_guest_off_never_an_admin_through_the_assistant(house: House, who: str) -> None:
    event_id, jo = await invited(house)
    result = await tool(house, "draft_uninvite_guest", DINNER | {"name": "Jo"}, who=who)
    assert result == ToolResult(call_drafts.NOT_YOUR_GUEST, is_error=True)  # as for a guest nobody invited
    assert jo in (await house.context(event_id)).invitations


async def test_the_inviter_drafts_a_guests_dietary_needs_and_confirm_saves_them(house: House) -> None:
    """Even in private it's a draft: needs are hard constraints. Jo's stored needs never go to the
    model: the result names only what Kim asked to add."""
    vegan = await house.tag("Vegan", TagKind.DIETARY)
    veg = await house.tag("Vegetarian", TagKind.DIETARY)
    event_id, jo = await invited(house, needs=frozenset({vegan.id}))
    args = DINNER | {"name": "Jo", "add": ["vegetarian"], "remove": []}
    result = await tool(house, "draft_guest_needs", args, who="Kim")
    draft = draft_id(result)
    assert "Vegan" not in result.content and "Vegetarian" in result.content
    stored = await row(house, draft)
    assert (stored.kind, stored.title, stored.direct) == ("guest_needs", "Change Jo's dietary needs", False)
    assert stored.lines[0] == "It adds Vegetarian to Jo's dietary needs. A need they have already stays."

    done = await confirm(house, "Kim", draft)
    assert done.text == "Confirmed. Jo's dietary needs are saved."
    guest = (await house.context(event_id)).members[jo]
    assert guest.dietary_needs == {vegan.id, veg.id}
    saved = await audited(house, "guest.updated", prefix="guest.")
    assert saved.actor_member_id == house["Kim"].id and saved.target == f"member:{jo}"
    assert saved.payload == {"name": "Jo", "dietary_needs": sorted([vegan.id, veg.id]), "by": "inviter"}


@pytest.mark.parametrize("who", ["Sam", "Alex"])
async def test_only_the_inviter_changes_a_guests_needs_never_an_admin_through_the_assistant(
    house: House, who: str
) -> None:
    await house.tag("Vegetarian", TagKind.DIETARY)
    await invited(house)
    args = DINNER | {"name": "Jo", "add": ["Vegetarian"], "remove": []}
    result = await tool(house, "draft_guest_needs", args, who=who)
    assert result == ToolResult(call_drafts.NOT_YOUR_GUEST, is_error=True)


async def test_a_guests_needs_are_refused_once_answers_close(house: House) -> None:
    veg = await house.tag("Vegetarian", TagKind.DIETARY)
    event_id, jo = await invited(house)
    args = DINNER | {"name": "Jo", "add": ["Vegetarian"], "remove": []}
    draft = draft_id(await tool(house, "draft_guest_needs", args, who="Kim"))
    await act(house, calls.close_window, house["Kim"], event_id)
    assert (await house.event(event_id)).state is EventState.VOTING
    assert await tool(house, "draft_guest_needs", args, who="Kim") == ToolResult(NEEDS_WHILE_OPEN, is_error=True)
    with pytest.raises(EventRuleViolation, match=re.escape(NEEDS_WHILE_OPEN)):  # the draft from before
        await confirm(house, "Kim", draft)
    assert veg.id not in (await house.context(event_id)).members[jo].dietary_needs


async def test_a_guests_needs_changed_since_the_draft_are_refused(house: House) -> None:
    veg = await house.tag("Vegetarian", TagKind.DIETARY)
    vegan = await house.tag("Vegan", TagKind.DIETARY)
    event_id, jo = await invited(house)
    args = DINNER | {"name": "Jo", "add": ["Vegetarian"], "remove": []}
    draft = draft_id(await tool(house, "draft_guest_needs", args, who="Kim"))
    await act(house, guests.update_guest, house["Alex"], jo, GuestInput("Jo", frozenset({vegan.id})))
    with pytest.raises(EventRuleViolation, match="changed since the draft"):
        await confirm(house, "Kim", draft)
    assert (await house.context(event_id)).members[jo].dietary_needs == {vegan.id}
    assert veg.id not in (await house.context(event_id)).members[jo].dietary_needs


async def test_the_inviter_is_refused_for_a_guest_with_slack(house: House) -> None:
    """A guest with Slack keeps sole control of their own needs, as of their own answers. The
    assistant's refusal reads as for no guest at all, so the model never learns who has Slack;
    the service says why, as the call page does."""
    veg = await house.tag("Vegetarian", TagKind.DIETARY)
    event_id = await collecting(house)
    pat = await add_guest(house, "Pat", slack="U07PAT")
    await act(house, guests.invite, house["Kim"], event_id, guest_id=pat.id)
    args = DINNER | {"name": "Pat", "add": ["Vegetarian"], "remove": []}
    result = await tool(house, "draft_guest_needs", args, who="Kim")
    assert result == ToolResult(call_drafts.NOT_YOUR_GUEST, is_error=True)
    with pytest.raises(EventRuleViolation) as refused:
        await act(house, guests.set_invited_guest_needs, house["Kim"], event_id, pat.id, frozenset({veg.id}))
    assert str(refused.value) == THEIR_OWN_NEEDS
    assert (await house.context(event_id)).members[pat.id].dietary_needs == frozenset()


async def tomorrows_lunch(house: House) -> int:
    """Tomorrow's lunch, posted now so it takes answers."""
    tomorrow = house.clock().date() + timedelta(days=1)
    event = await act(house, calls.start_call, house["Sam"], Slot.LUNCH, tomorrow)
    await act(house, calls.post_now, house["Sam"], event.id)
    return int(event.id)


async def test_the_inviter_is_refused_while_a_call_the_guest_is_in_is_voting(house: House) -> None:
    """Jo is in tonight's dinner, which is voting; Kim invites Jo to tomorrow's lunch too, and
    can't change Jo's needs there until dinner is decided: its picks fit Jo's needs as they were."""
    veg = await house.tag("Vegetarian", TagKind.DIETARY)
    dinner, jo = await invited(house)
    lunch = await tomorrows_lunch(house)
    await act(house, guests.invite, house["Kim"], lunch, guest_id=jo)
    await act(house, calls.close_window, house["Kim"], dinner)
    assert (await house.event(dinner)).state is EventState.VOTING
    with pytest.raises(EventRuleViolation, match="while a call Jo is in is voting, so Vegetarian is still off"):
        await act(house, guests.set_invited_guest_needs, house["Kim"], lunch, jo, frozenset({veg.id}))
    assert (await house.context(lunch)).members[jo].dietary_needs == frozenset()


async def test_a_guests_new_needs_refresh_every_call_taking_answers_they_are_in(house: House) -> None:
    veg = await house.tag("Vegetarian", TagKind.DIETARY)
    dinner, jo = await invited(house)
    lunch = await tomorrows_lunch(house)
    await act(house, guests.invite, house["Kim"], lunch, guest_id=jo)
    house.clock.advance(timedelta(minutes=1))
    await act(house, guests.set_invited_guest_needs, house["Kim"], dinner, jo, frozenset({veg.id}))
    refreshed = {e.event_id for e in await house.outbox() if e.kind == "call_updated" and e.updated_at == house.clock()}
    assert refreshed == {dinner, lunch}


async def test_the_service_refuses_a_member_who_didnt_invite_the_guest(house: House) -> None:
    """``guests.set_invited_guest_needs`` itself, as the call page calls it: an admin who didn't
    invite the guest is refused there too, and changes them on Admin > Members instead."""
    veg = await house.tag("Vegetarian", TagKind.DIETARY)
    event_id, jo = await invited(house)
    for who in ("Sam", "Alex"):
        with pytest.raises(EventRuleViolation) as refused:
            await act(house, guests.set_invited_guest_needs, house[who], event_id, jo, frozenset({veg.id}))
        assert str(refused.value) == NOT_THE_INVITER
    await act(house, guests.set_invited_guest_needs, house["Kim"], event_id, jo, frozenset({veg.id}))
    assert (await house.context(event_id)).members[jo].dietary_needs == {veg.id}
