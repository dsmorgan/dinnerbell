# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pushes for guests (#437), and the owner's rule: a guest never sees, or gets notified about, a
call they aren't invited to.

Every kind that pushes is tried with a guest in each of its audience's places, invited and not,
both when it's queued and when the drainer sends it. Then real calls: an invited guest's
invitation, role, decision, and change of place reach their devices, as a push that opens only
that call, and a guest taken off a call, or never invited, gets nothing about it."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import fields, replace
from datetime import time, timedelta

import pytest
from sqlalchemy import select, text

from dinnerbell.config import Settings
from dinnerbell.db.models import OutboxRow
from dinnerbell.db.outbox import PUSH_ONLY
from dinnerbell.domain import notifications as note
from dinnerbell.domain import push as rules
from dinnerbell.domain.catalog import Mode
from dinnerbell.domain.events import AssignmentRole, EventState, RoleOffer, Status
from dinnerbell.services import calls, coordinator, guests, push
from dinnerbell.services.database import Database, open_database
from dinnerbell.services.outbox import AS_LAST_HEARD, TIME_MOVED_ON
from tests.conftest import BASE_URL
from tests.support.calls import RESPOND_BY, House, furnish, make_house
from tests.support.clock import FakeClock
from tests.test_coordinator import act, add_guest, assigned, open_dinner, pick_ids, sent
from tests.test_push import FakeSender, a_call, device, drain, enqueue, pushed, queued, sql_time, switch
from tests.test_push_domain import SAMPLES

pytestmark = pytest.mark.anyio


@pytest.fixture
async def database(migrated: Settings) -> AsyncIterator[Database]:
    database = open_database(migrated.async_database_url)
    yield database
    await database.close()


@pytest.fixture
async def house(database: Database, clock: FakeClock, migrated: Settings) -> House:
    """Nobody has a Slack user, so every member is on the web app. Jo and Pat are guests without
    Slack, each with a device; Kim, a member, has one too."""
    house = await furnish(await make_house(database.sessionmaker, clock, migrated.admin_email))
    await switch(house, True)
    for name in ("Jo", "Pat"):
        await add_guest(house, name)
    for name in ("Jo", "Pat", "Kim"):
        await device(house, name)
    return house


async def invite_row(house: House, guest: str, event_id: int) -> None:
    """An invitation as ``guests.invite`` stores it, without its notifications."""
    async with house.sessionmaker() as db:
        await db.execute(
            text(
                "INSERT INTO invitation (household_id, event_id, guest_id, invited_by, created_at) "
                "VALUES (:h, :e, :g, :b, :t)"
            ),
            {
                "h": house.household.id,
                "e": event_id,
                "g": house[guest].id,
                "b": house["Kim"].id,
                "t": sql_time(house.clock()),
            },
        )
        await db.commit()


async def uninvite_row(house: House, guest: str) -> None:
    async with house.sessionmaker() as db:
        await db.execute(text("DELETE FROM invitation WHERE guest_id = :g"), {"g": house[guest].id})
        await db.commit()


async def another_call(house: House) -> int:
    """A second call, lunch the same day, that a guest may be invited to instead."""
    async with house.sessionmaker() as db:
        await db.execute(
            text(
                "INSERT INTO event (id, household_id, kind, slot, date, state, run, version, opens_at, "
                "respond_deadline, reminder_minutes, vote_minutes, created_at, updated_at) VALUES "
                "(2, :h, 'call', 'lunch', '2026-10-22', 'collecting', 1, 1, :t, :t, 15, 45, :t, :t)"
            ),
            {"h": house.household.id, "t": sql_time(house.clock())},
        )
        await db.commit()
    return 2


async def forget_queued(house: House) -> None:
    async with house.sessionmaker() as db:
        await db.execute(text("DELETE FROM push_queue"))
        await db.execute(text("DELETE FROM outbox"))
        await db.commit()


AUDIENCE_FIELDS = {"member", "mentions", "participants", "audience", "admin"}
"""The fields a notification's push audience comes from (``domain.push.audience``)."""


def naming(notification: note.Notification, who: note.PersonInfo, event: note.EventInfo) -> note.Notification:
    """``notification`` about ``event``, with ``who`` in every place its audience comes from: its
    recipient, the people a channel post concerns, and a decision's participants."""

    def swap(name: str, value: object) -> object:
        if isinstance(value, note.EventInfo):
            return replace(event, state=value.state)
        if isinstance(value, note.DecisionInfo):
            return replace(value, participants=(note.ParticipantInfo(who),))
        if name not in AUDIENCE_FIELDS:
            return value
        if isinstance(value, note.PersonInfo):
            return who
        if isinstance(value, tuple):
            return (who,)
        return value

    return replace(notification, **{f.name: swap(f.name, getattr(notification, f.name)) for f in fields(notification)})  # type: ignore[type-var]


def variants(
    kind: str, guest: note.PersonInfo, inviter: note.PersonInfo, event: note.EventInfo
) -> list[note.Notification]:
    """Every way ``kind`` can concern ``guest``: as its recipient, and, for a message Slack sends
    whoever answers for a guest without Slack, as its subject with ``inviter`` as the recipient."""
    found = naming(SAMPLES[kind], guest, event)
    shapes = [found]
    if "via" in {f.name for f in fields(found)}:  # type: ignore[arg-type]
        shapes.append(replace(found, via=inviter))  # type: ignore[type-var]
    for shape in shapes:
        assert guest.id in rules.audience(shape), (kind, "the guest must be in its audience")
    return shapes


def person(house: House, name: str) -> note.PersonInfo:
    return note.PersonInfo(house[name].id, name)


async def guest_pushes(house: House, name: str) -> list[str]:
    """The kinds of push queued for ``name``'s devices, sent or not."""
    async with house.sessionmaker() as db:
        rows = await db.execute(
            text("SELECT o.kind FROM push_queue p JOIN outbox o ON o.id = p.outbox_id WHERE p.member_id = :m"),
            {"m": house[name].id},
        )
        return sorted(kind for (kind,) in rows)


# Every kind, invited or not ----------------------------------------------------------------------


@pytest.mark.parametrize("kind", sorted(rules.PUSHED_KINDS))
async def test_an_uninvited_guest_gets_no_push_of_any_kind(house: House, kind: str) -> None:
    """Jo is invited to nothing, Pat only to another call: neither gets a push about this one,
    whichever of its places names them, channel posts such as a call opening included."""
    event = await a_call(house)
    await invite_row(house, "Pat", await another_call(house))
    for guest in ("Jo", "Pat"):
        for shape in variants(kind, person(house, guest), person(house, "Kim"), event):
            await enqueue(house, shape)
            assert await guest_pushes(house, "Jo") == [] and await guest_pushes(house, "Pat") == []
            await forget_queued(house)  # so the next shape, with the same key, queues afresh


@pytest.mark.parametrize("kind", sorted(rules.PUSHED_KINDS))
async def test_an_invited_guest_gets_only_the_guest_kinds(house: House, kind: str) -> None:
    event = await a_call(house)
    await invite_row(house, "Jo", event.id)
    for shape in variants(kind, person(house, "Jo"), person(house, "Kim"), event):
        await enqueue(house, shape)
        assert await guest_pushes(house, "Jo") == ([kind] if kind in rules.GUEST_PUSHES else []), shape
        await forget_queued(house)


@pytest.mark.parametrize("kind", sorted(rules.GUEST_PUSHES))
async def test_a_guest_taken_off_the_call_before_it_goes_gets_nothing(house: House, kind: str) -> None:
    """The drainer reads the invitation again just before it sends."""
    event = await a_call(house, "decided" if kind in ("decision_made",) else "collecting")
    await invite_row(house, "Jo", event.id)
    await enqueue(house, naming(SAMPLES[kind], person(house, "Jo"), event))
    assert await guest_pushes(house, "Jo") == [kind]
    await uninvite_row(house, "Jo")
    sender = FakeSender()
    await drain(house, sender)
    assert sender.sent == []
    assert {error for name, _, error, _, _ in await queued(house) if name == "Jo"} == {push.NOT_WANTED}


async def test_a_removed_guest_loses_their_devices_and_their_pushes(house: House) -> None:
    event = await a_call(house)
    await invite_row(house, "Jo", event.id)
    await enqueue(house, naming(SAMPLES["guest_invited"], person(house, "Jo"), event))
    async with house.sessionmaker() as db:
        await guests.remove(db, house["Alex"], house["Jo"].id, now=house.clock())
    assert "Jo" not in {name for name, *_ in await queued(house)}
    await enqueue(house, naming(SAMPLES["decision_made"], person(house, "Jo"), event))
    assert await guest_pushes(house, "Jo") == []


# Real calls --------------------------------------------------------------------------------------


async def drain_all(house: House, sender: FakeSender) -> None:
    """Pass after pass, as the scheduler runs it, until nothing more goes: one pass takes at most
    ``push.PER_DEVICE`` pushes for each device."""
    while (await drain(house, sender)).sent:
        pass


def shown(sender: FakeSender, subscription_id: int) -> list[dict[str, str]]:
    return [
        json.loads(body)["notification"]
        for target, body, *_ in sender.sent
        if target.subscription_id == subscription_id
    ]


async def test_a_guest_is_told_they_are_invited_and_the_link_opens_that_call(house: House) -> None:
    """Pat, without Slack, gets their invitation only as a push: the Slack outbox row closes at
    once. A call opening never reaches a guest, invited or not."""
    event_id = await open_dinner(house)
    assert await pushed(house, "call_opened") == ["Kim"]
    async with house.sessionmaker() as db:
        await guests.invite(db, house["Kim"], event_id, guest_id=house["Pat"].id, now=house.clock())
    assert await guest_pushes(house, "Pat") == ["guest_invited"] and await guest_pushes(house, "Jo") == []
    async with house.sessionmaker() as db:
        (row,) = await db.scalars(select(OutboxRow).where(OutboxRow.kind == "guest_invited"))
    assert row.delivered_at is not None and row.last_error == PUSH_ONLY  # Slack never sees it
    sender = FakeSender()
    await drain(house, sender)
    pats = [json.loads(body)["notification"] for target, body, *_ in sender.sent if b"invited" in body]
    (invitation,) = pats
    assert invitation["title"] == "Dinner: you're invited" and invitation["navigate"] == f"{BASE_URL}/events/{event_id}"
    assert "Kim" not in invitation["body"]


async def test_the_web_app_off_queues_no_guest_invitation_at_all(house: House) -> None:
    event_id = await open_dinner(house)
    await switch(house, False)
    async with house.sessionmaker() as db:
        await guests.invite(db, house["Kim"], event_id, guest_id=house["Pat"].id, now=house.clock())
    assert await sent(house, "guest_invited") == []


async def decided_with_guests(house: House) -> int:
    """Pat (invited by Lee, who's in) offers to pick up and gets it; Jo (invited by Alex, who's in)
    is in. Sam coordinates and locks Taqueria. Lee has a device too."""
    await device(house, "Lee")
    event_id = await open_dinner(house)
    for name in ("Alex", "Sam", "Lee"):
        await act(house, calls.respond, house[name], event_id, Status.IN)
    await act(house, guests.invite, house["Lee"], event_id, guest_id=house["Pat"].id)
    await act(house, guests.invite, house["Alex"], event_id, guest_id=house["Jo"].id)
    await act(house, calls.offer_role, house["Pat"], event_id, RoleOffer.PICKUP, True)
    await act(house, calls.claim_coordinator, house["Sam"], event_id)
    house.clock.now = RESPOND_BY
    await house.tick()
    await act(house, calls.lock, house["Sam"], event_id, (await pick_ids(house, event_id))["Taqueria"])
    assert (await house.event(event_id)).state is EventState.DECIDED
    assert assigned(await house.context(event_id))[AssignmentRole.PICKUP] == house["Pat"].id
    return event_id


async def test_invited_guests_get_the_decision_and_their_role(house: House) -> None:
    await decided_with_guests(house)
    assert await guest_pushes(house, "Pat") == ["assignment_made", "decision_made", "guest_invited"]
    assert await guest_pushes(house, "Jo") == ["decision_made", "guest_invited"]
    sender = FakeSender()
    await drain_all(house, sender)
    titles = {n["title"] for target, body, *_ in sender.sent for n in [json.loads(body)["notification"]]}
    assert "Dinner: you're picking up" in titles and "Dinner is decided" in titles
    assert "Dinner: your guest is picking up" in titles  # Lee hears it too, as Slack tells Lee


async def test_a_guest_hears_a_change_of_place_even_when_slack_tells_nobody(house: House) -> None:
    """Slack tells Pat's inviter, Lee, that Pat no longer picks up, and Pat's push says so too. Slack
    tells Jo's inviter nothing, since Alex is in and knows; Jo's push still says the plan changed."""
    event_id = await decided_with_guests(house)
    shown_place = (await house.event(event_id)).decided_item_id
    await act(
        house,
        coordinator.change_place,
        house["Sam"],
        event_id,
        opened_item_id=shown_place,
        item_id=house.items["Sam's Tacos"].id,
        mode=Mode.COOK,
    )
    assert "place_changed" in await guest_pushes(house, "Pat") and "place_changed" in await guest_pushes(house, "Jo")
    async with house.sessionmaker() as db:
        rows = list(await db.scalars(select(OutboxRow).where(OutboxRow.kind == "place_changed")))
    by_member = {from_member(r): r.last_error for r in rows}
    assert by_member[house["Jo"].id] == PUSH_ONLY  # Slack never sees Jo's
    assert by_member[house["Pat"].id] is None  # Slack tells Lee
    sender = FakeSender()
    await drain_all(house, sender)
    moved = [json.loads(b)["notification"] for _, b, *_ in sender.sent if b"moved to" in b]
    assert any(n["body"].endswith("You're no longer picking up.") for n in moved)


async def test_only_guests_invited_and_in_hear_a_changed_meal_time(house: House) -> None:
    """#439: Pat and Jo are in, and their inviters are too, so Slack tells neither guest and their
    pushes carry it alone. Ro, invited by Kim, answered Out; Kim never answered. Neither hears."""
    ro = await add_guest(house, "Ro")
    ros = await device(house, "Ro")
    await device(house, "Lee")
    event_id = await open_dinner(house)
    for name in ("Alex", "Sam", "Lee"):
        await act(house, calls.respond, house[name], event_id, Status.IN)
    await act(house, guests.invite, house["Lee"], event_id, guest_id=house["Pat"].id)
    await act(house, guests.invite, house["Alex"], event_id, guest_id=house["Jo"].id)
    await act(house, guests.invite, house["Kim"], event_id, guest_id=ro.id)
    await act(house, calls.respond, ro, event_id, Status.OUT)
    await act(house, calls.offer_role, house["Pat"], event_id, RoleOffer.PICKUP, True)
    await act(house, calls.claim_coordinator, house["Sam"], event_id)
    house.clock.now = RESPOND_BY
    await house.tick()
    await act(house, calls.lock, house["Sam"], event_id, (await pick_ids(house, event_id))["Taqueria"])
    await act(house, calls.set_meal_time, house["Sam"], event_id, time(19, 0))
    assert await pushed(house, "meal_time_changed") == ["Jo", "Lee", "Pat"]
    async with house.sessionmaker() as db:
        rows = list(await db.scalars(select(OutboxRow).where(OutboxRow.kind == "meal_time_changed")))
    by_member = {from_member(r): r.last_error for r in rows}
    members, guests_only = {house[n].id: None for n in ("Alex", "Lee")}, {house[n].id: PUSH_ONLY for n in ("Pat", "Jo")}
    assert by_member == members | guests_only  # Alex has no device: Slack only
    sender = FakeSender()
    await drain_all(house, sender)
    (pats,) = [n for n in shown(sender, await device(house, "Pat")) if "moved to" in n["title"]]
    assert pats["title"] == "Dinner moved to 7:00 PM" and pats["navigate"] == f"{BASE_URL}/events/{event_id}"
    assert pats["body"] == "Taqueria, picked up. It was 6:30 PM."
    assert all("moved to" not in n["title"] for n in shown(sender, ros))


async def test_a_later_meal_time_replaces_a_push_not_sent_yet(house: House) -> None:
    """Changed to 7:00 PM, then a minute later to 7:30 PM, before the drainer ran: Lee and Pat get
    one push each, about 7:30 PM."""
    event_id = await decided_with_guests(house)
    await act(house, calls.set_meal_time, house["Sam"], event_id, time(19, 0))
    house.clock.now += timedelta(minutes=1)
    await act(house, calls.set_meal_time, house["Sam"], event_id, time(19, 30))
    sender = FakeSender()
    await drain_all(house, sender)
    for name in ("Lee", "Pat"):
        moved = [(n["title"], n["body"]) for n in shown(sender, await device(house, name)) if "moved to" in n["title"]]
        # It was 6:30 PM as far as they know: nobody heard 7:00 PM.
        assert moved == [("Dinner moved to 7:30 PM", "Taqueria, picked up. It was 6:30 PM.")], name
    async with house.sessionmaker() as db:
        closed = await db.execute(
            text(
                "SELECT p.last_error FROM push_queue p JOIN outbox o ON o.id = p.outbox_id "
                "WHERE o.kind = 'meal_time_changed' AND p.sent_at IS NULL"
            )
        )
        assert {error for (error,) in closed} == {TIME_MOVED_ON}


async def test_a_meal_time_changed_back_before_its_push_went_pushes_nothing(house: House) -> None:
    """6:30 PM to 7:00 PM and back before the drainer ran: no device ever showed 7:00 PM, so
    nobody gets "moved to 6:30 PM". Pat's push-only rows close too."""
    event_id = await decided_with_guests(house)
    await act(house, calls.set_meal_time, house["Sam"], event_id, time(19, 0))
    house.clock.now += timedelta(minutes=1)
    await act(house, calls.set_meal_time, house["Sam"], event_id, time(18, 30))
    sender = FakeSender()
    await drain_all(house, sender)
    for name in ("Lee", "Pat", "Jo"):
        assert not [n for n in shown(sender, await device(house, name)) if "moved to" in n["title"]], name
    async with house.sessionmaker() as db:
        closed = await db.execute(
            text(
                "SELECT p.last_error FROM push_queue p JOIN outbox o ON o.id = p.outbox_id "
                "WHERE o.kind = 'meal_time_changed' AND p.member_id = :m ORDER BY p.id"
            ),
            {"m": house["Pat"].id},
        )
        assert [error for (error,) in closed] == [TIME_MOVED_ON, AS_LAST_HEARD]


async def test_when_the_inviter_changes_the_time_their_guest_hears_by_push(house: House) -> None:
    """Alex invited Jo and changes the time, so nobody needs to tell Alex about Jo: Jo's message
    is a push only, with the new time. Pat's inviter, Lee, is in and hears it, so Pat's is a push
    only too."""
    event_id = await decided_with_guests(house)
    await act(house, calls.set_meal_time, house["Alex"], event_id, time(19, 0))
    async with house.sessionmaker() as db:
        rows = list(await db.scalars(select(OutboxRow).where(OutboxRow.kind == "meal_time_changed")))
    by_member = {from_member(r): r for r in rows}
    for guest in ("Jo", "Pat"):
        row = by_member[house[guest].id]
        found = note.from_payload(row.kind, row.payload)
        assert isinstance(found, note.MealTimeChanged) and found.via is None, guest
        assert row.last_error == PUSH_ONLY, guest
    assert house["Alex"].id not in by_member  # whoever changed it hears nothing
    sender = FakeSender()
    await drain_all(house, sender)
    (jos,) = [n for n in shown(sender, await device(house, "Jo")) if "moved to" in n["title"]]
    assert jos["title"] == "Dinner moved to 7:00 PM"


async def test_a_call_off_closes_a_meal_time_push_not_sent_yet(house: House) -> None:
    event_id = await decided_with_guests(house)
    await act(house, calls.set_meal_time, house["Sam"], event_id, time(19, 0))
    await act(house, calls.cancel_call, house["Sam"], event_id)
    sender = FakeSender()
    await drain_all(house, sender)
    assert not [
        n for name in ("Lee", "Pat", "Jo") for n in shown(sender, await device(house, name)) if "moved" in n["title"]
    ]
    closed = {error for name, _, error, sent_, _ in await queued(house) if name == "Pat" and not sent_}
    assert note.SUPERSEDED_BY_CALL_OFF in closed


def from_member(row: OutboxRow) -> int:
    found = note.from_payload(row.kind, row.payload)
    assert isinstance(found, note.PlaceChanged | note.MealTimeChanged)
    return found.member.id


async def test_a_guest_taken_off_before_the_decision_hears_nothing_after(house: House) -> None:
    """Pat is invited, then taken off while answers are open. The decision, and Pat's queued
    invitation, never reach Pat; Jo, still invited, gets the decision."""
    event_id = await open_dinner(house)
    for name in ("Alex", "Sam", "Lee"):
        await act(house, calls.respond, house[name], event_id, Status.IN)
    await act(house, calls.offer_role, house["Alex"], event_id, RoleOffer.PICKUP, True)
    await act(house, guests.invite, house["Kim"], event_id, guest_id=house["Pat"].id)
    await act(house, guests.invite, house["Lee"], event_id, guest_id=house["Jo"].id)
    await act(house, guests.uninvite, house["Kim"], event_id, house["Pat"].id)
    await act(house, calls.claim_coordinator, house["Sam"], event_id)
    house.clock.now = RESPOND_BY
    await house.tick()
    await act(house, calls.lock, house["Sam"], event_id, (await pick_ids(house, event_id))["Taqueria"])
    assert (await house.event(event_id)).state is EventState.DECIDED
    assert await guest_pushes(house, "Pat") == ["guest_invited"]  # queued before Pat was taken off
    assert "decision_made" in await guest_pushes(house, "Jo")
    sender = FakeSender()
    await drain_all(house, sender)
    pats = await device(house, "Pat")
    assert shown(sender, pats) == []
    assert {error for name, _, error, _, _ in await queued(house) if name == "Pat"} == {push.NOT_WANTED}


async def test_an_invitation_push_never_arrives_after_the_call_off(house: House) -> None:
    """Pat is invited and in when Alex calls the call off before the drainer runs: Pat's
    invitation closes unsent, and the call off reaches Pat."""
    event_id = await open_dinner(house)
    await act(house, guests.invite, house["Kim"], event_id, guest_id=house["Pat"].id)
    await act(house, calls.cancel_call, house["Alex"], event_id)
    assert await guest_pushes(house, "Pat") == ["event_cancelled", "guest_invited"]
    sender = FakeSender()
    await drain_all(house, sender)
    titles = [n["title"] for n in shown(sender, await device(house, "Pat"))]
    assert titles == ["Dinner is called off"]
    closed = {error for name, _, error, sent_, _ in await queued(house) if name == "Pat" and not sent_}
    assert closed == {note.SUPERSEDED_BY_CALL_OFF}


@pytest.mark.parametrize(
    ("state", "run", "stale"),
    [
        (EventState.COLLECTING, 2, None),
        (EventState.VOTING, 2, rules.MOVED_ON),
        (EventState.DECIDED, 2, rules.MOVED_ON),
        (EventState.ABANDONED, 2, rules.MOVED_ON),
        (EventState.CANCELLED, 2, note.SUPERSEDED_BY_CALL_OFF),
        (EventState.COLLECTING, 3, rules.STARTED_AGAIN),
        (None, None, rules.STARTED_AGAIN),
    ],
)
def test_an_invitation_goes_only_while_answers_are_open_on_its_run(
    state: EventState | None, run: int | None, stale: str | None
) -> None:
    invitation = SAMPLES["guest_invited"]
    assert isinstance(invitation, note.GuestInvited) and invitation.event.run == 2
    assert rules.invitation_stale(invitation.event, state, run) == stale
