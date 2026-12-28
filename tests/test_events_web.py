# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Today page, event pages, and Admin > Schedule, through the browser's door: CSRF tokens,
Origin checks, HTMX swaps, and household isolation."""

from __future__ import annotations

import re
from datetime import timedelta
from html import unescape
from typing import Any

import httpx2
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from dinnerbell.config import Settings
from dinnerbell.db.models import (
    AuditRow,
    EventRow,
    HouseholdRow,
    OutboxRow,
    ProposalRow,
    ResponseRow,
    VoteRow,
)
from dinnerbell.services import lifecycle
from tests.conftest import csrf_from, invite, page, sign_in
from tests.support.clock import FakeClock
from tests.support.fake_oidc import FakeProvider
from tests.support.households import other_call, other_household
from tests.support.pages import inline_code
from tests.support.web import add_item, htmx, submit
from tests.test_architecture import audit_routes
from tests.test_auth_flow import member, rows

M2_PREFIXES = ("/events", "/admin/schedule", "/offers")


@pytest.fixture
def admin(client: TestClient, provider: FakeProvider) -> TestClient:
    sign_in(client, provider)
    add_item(client, "Siam Garden", cuisines="Thai")
    add_item(client, "Taqueria", cuisines="Mexican")
    return client


def sign_in_as(client: TestClient, provider: FakeProvider, email: str) -> None:
    client.cookies.clear()
    response = sign_in(client, provider, claims={"sub": f"sub-{email}", "email": email})
    assert response.status_code == 303, page(response)


def start(client: TestClient) -> int:
    response = submit(client, "/events", {"slot": "dinner", "day": "2026-10-22"})
    assert response.status_code == 303, page(response)
    return int(response.headers["location"].rsplit("/", 1)[1])


def tick(client: TestClient, clock: FakeClock) -> None:
    jobs = client.app.state.jobs  # type: ignore[attr-defined]
    client.portal.call(lifecycle.tick, jobs.sessionmaker, clock())  # type: ignore[union-attr]


def to_voting(client: TestClient, clock: FakeClock, event_id: int) -> None:
    """Admin is in and picks up; a guest they invite makes two; then responses close."""
    submit(client, f"/events/{event_id}/respond", {"status": "in"})
    submit(client, f"/events/{event_id}/offer", {"role": "pickup", "offered": "1"})
    submit(client, f"/events/{event_id}/guests", {"name": "Jo", "run": "1"})
    clock.advance(timedelta(minutes=90))
    tick(client, clock)


def proposal_ids(settings: Settings) -> list[int]:
    return [p.id for p in sorted(rows(settings, ProposalRow), key=lambda p: p.rank)]


# Pages and actions ------------------------------------------------------------------------------


def test_today_says_the_catalog_is_empty_until_something_is_active(admin: TestClient, migrated: Settings) -> None:
    """#517: with nothing active, every call ends with nothing to vote on."""
    engine = create_engine(migrated.sync_database_url)

    def card(active: bool | None = None) -> str | None:
        if active is not None:
            with engine.begin() as connection:
                connection.execute(text("UPDATE catalog_item SET active = :a"), {"a": active})
        found = re.search(r'<section [^>]*id="catalog-empty".*?</section>', page(admin.get("/")), re.S)
        return found[0] if found else None

    try:
        shown = card(active=False)
        assert shown is not None and "The catalog is empty</h2>" in shown
        assert 'href="/catalog"' in shown and 'href="/catalog/import"' in shown
        assert card(active=True) is None
    finally:
        engine.dispose()


def test_a_call_nothing_came_of_doesnt_blame_the_answers(
    admin: TestClient, migrated: Settings, clock: FakeClock
) -> None:
    """Regression (#517): it said nothing worked for everyone, when nobody had offered."""
    event_id = start(admin)
    submit(admin, f"/events/{event_id}/respond", {"status": "in"})
    submit(admin, f"/events/{event_id}/guests", {"name": "Jo", "run": "1"})
    clock.advance(timedelta(minutes=90))
    tick(admin, clock)
    html = page(admin.get(f"/events/{event_id}"))
    assert "Everyone's on their own: nobody who was in could cook, pick up, or order anything that fit." in html
    assert "nothing worked for everyone" not in html


def test_start_a_call_and_respond(admin: TestClient, migrated: Settings) -> None:
    today = page(admin.get("/"))
    assert "Start a call" in today
    # With no call yet, a card says what's empty (#447).
    assert "<h2>No calls yet today</h2>" in today and "<h2>Today</h2>" not in today
    event_id = start(admin)
    html = page(admin.get(f"/events/{event_id}"))
    assert "Answer by" in html and "2:30 PM" in html  # opened at 13:00 Chicago, 90 minutes to answer
    card = htmx(admin, f"/events/{event_id}/respond", {"status": "in", "from": "today"})
    assert card.status_code == 200
    assert f'id="event-{event_id}"' in card.text and "<html" not in card.text
    assert re.search(r'aria-current="true">In<', card.text)
    plain = submit(admin, f"/events/{event_id}/respond", {"status": "maybe", "from": "today"})
    assert (plain.status_code, plain.headers["location"]) == (303, "/")
    elsewhere = submit(admin, f"/events/{event_id}/respond", {"status": "in", "from": "//evil"})
    assert elsewhere.headers["location"] == f"/events/{event_id}"  # never an open redirect
    (response,) = rows(migrated, ResponseRow)
    assert response.status == "in"
    assert f"/events/{event_id}" in admin.get("/").text


def test_in_turns_on_your_usual_offers_once(admin: TestClient, migrated: Settings) -> None:
    """#180: with Cook and Order on Preferences, In turns on I can cook and I'll order. One
    turned off stays off when you answer In again; Maybe turns nothing on."""
    submit(
        admin,
        "/preferences/settings",
        {"can_cook": "on", "can_order": "on", "reminders_form": "2", "send_reminders": "on"},
    )
    event_id = start(admin)

    def pressed(card: str) -> list[str]:
        return [unescape(label) for label in re.findall(r'aria-pressed="true">([^<]+)<', card)]

    assert pressed(htmx(admin, f"/events/{event_id}/respond", {"status": "maybe", "from": "today"}).text) == []
    card = htmx(admin, f"/events/{event_id}/respond", {"status": "in", "from": "today"}).text
    assert pressed(card) == ["I can cook", "I'll order"]
    (response,) = rows(migrated, ResponseRow)
    assert (response.offers_cook, response.offers_pickup, response.offers_order) == (True, False, True)

    submit(admin, f"/events/{event_id}/offer", {"role": "cook", "offered": "0"})
    card = htmx(admin, f"/events/{event_id}/respond", {"status": "in", "from": "today"}).text
    assert pressed(card) == ["I'll order"]
    assert pressed(page(admin.get(f"/events/{event_id}"))) == ["I'll order"]


def test_details_before_answering_turn_on_your_usual_offers(admin: TestClient, migrated: Settings) -> None:
    """#180: saving Details first counts you in, as In does, so your usual offers turn on."""
    submit(admin, "/preferences/settings", {"can_pickup": "on", "reminders_form": "2", "send_reminders": "on"})
    event_id = start(admin)
    submit(admin, f"/events/{event_id}/details", {"note": "Home by six"})
    (response,) = rows(migrated, ResponseRow)
    assert response.status == "in"
    assert (response.offers_cook, response.offers_pickup, response.offers_order) == (False, True, False)


def test_the_answers_are_one_toggle_in_slacks_order_apart_from_the_roles(admin: TestClient) -> None:
    """#149: In, Maybe, Out, in that order as in Slack, joined in a row of their own with the
    choice pressed, and the role offers in a separate row."""
    event_id = start(admin)
    card = htmx(admin, f"/events/{event_id}/respond", {"status": "maybe", "from": "today"}).text
    answers = re.search(r'<div class="segmented answer"[^>]*>(.*?)</div>', card, re.S)
    assert answers is not None
    labels = re.findall(r'class="button answer-option"( aria-current="true")?>(\w+)<', answers.group(1))
    assert labels == [("", "In"), (' aria-current="true"', "Maybe"), ("", "Out")]
    assert "aria-pressed" not in answers.group(1)  # one choice of three, not three toggles
    roles = re.search(r'<div class="button-row roles"[^>]*>(.*?)</div>', card, re.S)
    assert roles is not None and "I can cook" in roles.group(1) and "Maybe" not in roles.group(1)
    assert card.index("segmented answer") < card.index("button-row roles")


def test_details_roles_and_coordinating(admin: TestClient, migrated: Settings) -> None:
    event_id = start(admin)
    for path, data in [
        ("offer", {"role": "cook", "offered": "1"}),
        ("offer", {"role": "cook", "offered": "0"}),
        ("offer", {"role": "order", "offered": "1"}),
        ("coordinate", {}),
        (
            "details",
            {
                "eat_from": "18:00",
                "eat_until": "19:30",
                "note": "<script>x</script>",
                "suggestion_text": "Pho",
            },
        ),
    ]:
        assert submit(admin, f"/events/{event_id}/{path}", data).status_code == 303, path
    html = admin.get(f"/events/{event_id}").text
    assert "&lt;script&gt;x&lt;/script&gt;" in html and "<script>x" not in html
    assert "Can order" in html and "guest" not in html.split("Who's in", 1)[1].split("</ul>", 1)[0]
    assert "Suggests Pho" in html and "You&#39;re coordinating." in html
    (response,) = rows(migrated, ResponseRow)
    assert (response.offers_cook, response.offers_order, response.guests) == (False, True, 0)
    # A page from before #240 posts a guest count and needs, which go unread (#240).
    old = htmx(admin, f"/events/{event_id}/details", {"guests": "lots", "guest_needs": "x", "note": "Old page"})
    assert old.status_code == 200
    (response,) = rows(migrated, ResponseRow)
    assert (response.guests, response.guest_needs, response.note) == (0, [], "Old page")
    bad_time = htmx(admin, f"/events/{event_id}/details", {"eat_from": "noon"})
    assert bad_time.status_code == 409 and "HH:MM" in page(bad_time)
    for path, data in [("respond", {"status": "hungry"}), ("offer", {"role": "juggle"}), ("hand-off", {})]:
        assert htmx(admin, f"/events/{event_id}/{path}", data).status_code == 409, path


def test_suggesting_from_the_catalog_offers_nothing_in_brackets(admin: TestClient) -> None:
    html = page(admin.get(f"/events/{start(admin)}"))
    assert '<select name="suggestion_item">\n          <option value="">[Nothing from the catalog]</option>' in html


def test_hand_off_asks_for_someone_and_needs_someone_to_hand_to(admin: TestClient) -> None:
    """#239: the menu starts on a bracketed choice the browser won't send, and with nobody else to
    take it, there's no form at all."""
    event_id = start(admin)
    submit(admin, f"/events/{event_id}/coordinate")
    assert f'action="/events/{event_id}/hand-off"' not in page(admin.get(f"/events/{event_id}"))
    invite(admin, "sam@example.com", "Sam")
    html = page(admin.get(f"/events/{event_id}"))
    form = html.split(f'action="/events/{event_id}/hand-off"')[1].split("</select>")[0]
    assert '<select name="member_id" required><option value="">[Choose someone]</option>' in form and ">Sam<" in form


def test_hand_off_from_the_page(admin: TestClient, provider: FakeProvider, migrated: Settings) -> None:
    invite(admin, "sam@example.com", "Sam")
    event_id = start(admin)
    submit(admin, f"/events/{event_id}/coordinate")
    sam = member(migrated, "sam@example.com").id
    assert "Hand off coordinating" in admin.get(f"/events/{event_id}").text
    assert submit(admin, f"/events/{event_id}/hand-off", {"member_id": str(sam)}).status_code == 303
    assert rows(migrated, EventRow)[0].coordinator_id == sam


def test_anyone_can_take_the_vote_in_hand_on_the_web(admin: TestClient, clock: FakeClock) -> None:
    """#149: while voting with nobody coordinating, the web offers I'll coordinate, as the call
    message and Home do."""
    event_id = start(admin)
    to_voting(admin, clock, event_id)
    assert "You're coordinating." in page(admin.get(f"/events/{event_id}"))  # voting picked the one member in (#179)
    submit(admin, f"/events/{event_id}/admin/coordinator", {"member_id": ""})  # an admin clears it
    html = admin.get(f"/events/{event_id}").text
    assert "No coordinator yet." in html and ">I&#39;ll coordinate</button>" in html
    claimed = htmx(admin, f"/events/{event_id}/coordinate", {})
    assert claimed.status_code == 200 and "You&#39;re coordinating." in claimed.text
    assert "coordinate</button>" not in claimed.text


def test_vote_lock_and_mark_done(admin: TestClient, clock: FakeClock, migrated: Settings) -> None:
    event_id = start(admin)
    to_voting(admin, clock, event_id)
    html = page(admin.get(f"/events/{event_id}"))
    assert "Proposals" in html and "Lock this" in html and "New to the household." in html
    first, second = proposal_ids(migrated)
    voted = htmx(admin, f"/events/{event_id}/proposals/{first}/vote", {})
    assert voted.status_code == 200 and "1 vote</span>" in voted.text
    assert '<li class="chip voter you">admin<span class="visually-hidden"> (you)</span></li>' in voted.text
    htmx(admin, f"/events/{event_id}/proposals/{first}/unvote", {})
    assert rows(migrated, VoteRow) == []
    added = htmx(admin, f"/events/{event_id}/proposals", {"mode": "pickup", "free_text": "Pho Place", "cuisine_id": ""})
    assert added.status_code == 409 and "Choose a cuisine" in added.text
    assert htmx(admin, f"/events/{event_id}/proposals", {"mode": "teleport"}).status_code == 409
    assert htmx(admin, f"/events/{event_id}/proposals", {"mode": "pickup"}).status_code == 409
    locked = htmx(admin, f"/events/{event_id}/proposals/{second}/lock", {})
    assert locked.status_code == 200 and "Eating at" in locked.text and "Picking up: admin" in page(locked)
    assert htmx(admin, f"/events/{event_id}/meal-time", {"at": "19:15"}).status_code == 200
    assert "7:15 PM" in admin.get(f"/events/{event_id}").text
    assert htmx(admin, f"/events/{event_id}/meal-time", {"at": ""}).status_code == 409
    assert htmx(admin, f"/events/{event_id}/assignments", {"role": "chef"}).status_code == 409
    malformed = htmx(admin, f"/events/{event_id}/assignments", {"role": "pickup", "member_id": "abc"})
    assert malformed.status_code == 409 and "Choose someone" in malformed.text  # not a silent unassign
    assert "Picking up: admin" in page(malformed)
    assert htmx(admin, f"/events/{event_id}/assignments", {"role": "pickup", "member_id": ""}).status_code == 200
    assert "done? This ends the meal and adds it to the history." in admin.get(f"/events/{event_id}").text
    done = htmx(admin, f"/events/{event_id}/done", {})
    assert "Dinner was at" in page(done) and "Eating at" not in page(done)  # #512
    assert done.status_code == 200 and "Done" in done.text
    assert htmx(admin, f"/events/{event_id}/done", {}).status_code == 409  # already done: shown, not a 500


def test_adding_a_catalog_proposal(admin: TestClient, clock: FakeClock, migrated: Settings) -> None:
    from dinnerbell.db.models import CatalogItemRow

    event_id = start(admin)
    to_voting(admin, clock, event_id)
    add_item(admin, "Late Night", cuisines="Thai")  # added after ranking, so not yet proposed
    late = next(i.id for i in rows(migrated, CatalogItemRow) if i.name == "Late Night")
    form = admin.get(f"/events/{event_id}").text
    assert "the one to pick it up, cook it, or order it" in form  # whoever adds a pick does it (#74)
    assert "Siam Garden (already proposed)</option>" in form and "Late Night</option>" in form  # #77
    response = htmx(admin, f"/events/{event_id}/proposals", {"mode": "pickup", "item_id": str(late)})
    assert response.status_code == 200 and "Added by admin." in page(response)
    assert "Late Night (already proposed)</option>" in response.text
    assert late in {p.item_id for p in rows(migrated, ProposalRow)}


def test_starting_a_call_reports_problems(admin: TestClient) -> None:
    start(admin)
    again = submit(admin, "/events", {"slot": "dinner", "day": "2026-10-22"})
    assert again.status_code == 409 and "already a dinner call" in page(again)
    assert submit(admin, "/events", {"slot": "brunch", "day": "2026-10-22"}).status_code == 409
    assert submit(admin, "/events", {"slot": "lunch", "day": "soon"}).status_code == 409


def test_today_folds_start_a_call_and_make_an_offer_until_one_fails(admin: TestClient) -> None:
    """#177: each form is folded under a line that says what it does, and opens on its own error.
    The menu has Admin and Schedule, so Today doesn't repeat them."""
    html = page(admin.get("/"))
    folds = re.findall(r'<details class="card today-action"( open)?>\s*<summary><h2>([^<]+)</h2><span', html)
    assert folds == [("", "Start a call"), ("", "Make an offer")]
    # Each form's button says what its heading says (#447).
    assert '<button type="submit" class="button primary block">Start a call</button>' in html
    assert '<button type="submit" class="button primary block">Make an offer</button>' in html
    assert "Start the call" not in html and "Post the offer" not in html
    assert "vote on it" in html and "so others can join" in html
    assert html.count('href="/admin/members"') == 1 and html.count('href="/schedule"') == 1  # the menu's
    start(admin)
    again = page(submit(admin, "/events", {"slot": "dinner", "day": "2026-10-22"}))
    folds = re.findall(r'<details class="card today-action"( open)?>\s*<summary><h2>([^<]+)</h2>', again)
    assert folds == [(" open", "Start a call"), ("", "Make an offer")]
    assert re.search(r"Start a call</h2>.*?</summary>\s*<p [^>]*role=\"alert\">[^<]*already a dinner call", again, re.S)


def test_rule_errors_show_on_the_page_without_htmx(admin: TestClient, clock: FakeClock) -> None:
    event_id = start(admin)
    to_voting(admin, clock, event_id)
    late = submit(admin, f"/events/{event_id}/respond", {"status": "out"})
    assert late.status_code == 409 and "Responses are closed" in page(late) and "<html" in late.text


# Admin overrides --------------------------------------------------------------------------------


def test_admin_overrides_from_the_page(admin: TestClient, clock: FakeClock, migrated: Settings) -> None:
    event_id = start(admin)
    assert "+15 min" in admin.get(f"/events/{event_id}").text
    submit(admin, f"/events/{event_id}/admin/deadline", {"window": "respond", "shift": "plus30"})
    assert rows(migrated, EventRow)[0].respond_deadline == clock.now + timedelta(minutes=120)
    assert (
        htmx(admin, f"/events/{event_id}/admin/deadline", {"window": "respond", "shift": "sideways"}).status_code == 409
    )
    submit(admin, f"/events/{event_id}/admin/coordinator", {"member_id": str(member(migrated, "admin@example.com").id)})
    assert rows(migrated, EventRow)[0].coordinator_id is not None
    submit(admin, f"/events/{event_id}/admin/coordinator", {"member_id": ""})
    assert rows(migrated, EventRow)[0].coordinator_id is None
    cancelled = htmx(admin, f"/events/{event_id}/cancel", {"run": "1"})
    assert cancelled.status_code == 200 and "Called off by admin." in cancelled.text
    again = htmx(admin, f"/events/{event_id}/cancel", {"run": "1"})
    assert again.status_code == 409 and "This call already finished." in again.text  # shown, not a 500
    rerun = htmx(admin, f"/events/{event_id}/admin/rerun", {})
    assert rerun.status_code == 200 and rows(migrated, EventRow)[0].run == 2
    actions = [a.action for a in rows(migrated, AuditRow) if a.action.startswith("event.")]
    assert actions[-5:] == [
        "event.deadline_moved",
        "event.coordinator_assigned",
        "event.coordinator_assigned",
        "event.cancelled",
        "event.rerun",
    ]


def test_members_cannot_use_admin_overrides(admin: TestClient, provider: FakeProvider, migrated: Settings) -> None:
    invite(admin, "sam@example.com", "Sam")
    event_id = start(admin)
    sign_in_as(admin, provider, "sam@example.com")
    html = admin.get(f"/events/{event_id}").text
    assert "+15 min" not in html and "/admin/" not in html
    before = len(rows(migrated, AuditRow))
    for path, data in [
        ("deadline", {"window": "respond", "shift": "close"}),
        ("rerun", {}),
        ("coordinator", {"member_id": ""}),
    ]:
        assert submit(admin, f"/events/{event_id}/admin/{path}", data).status_code == 403, path
    assert rows(migrated, EventRow)[0].state == "collecting"
    assert len(rows(migrated, AuditRow)) == before
    assert admin.get("/admin/schedule").status_code == 403


# Admin > Ranking -------------------------------------------------------------------------------


def ranking_form(**changes: Any) -> dict[str, Any]:
    form: dict[str, Any] = {
        "proposal_count": "3",
        "variety_window_days": "7",
        "temperature": "1",
        "roles_choice_minutes": "15",
        "feedback": "2",
    }
    form |= {f"weight_{n}": v for n, v in (("soft_preference", "1"), ("cuisine_variety", "3"), ("novelty", "1"))}
    form |= {f"weight_{n}": v for n, v in (("suggested", "2"), ("default_mode", "1"), ("volunteer_fit", "1"))}
    return form | changes


def test_ranking_page_saves_and_audits(admin: TestClient, migrated: Settings) -> None:
    html = admin.get("/admin/schedule").text
    assert 'name="weight_cuisine_variety" value="3"' in html and 'href="/schedule"' in html
    assert "dinner_call_time" not in html  # call times moved to the Schedule page
    assert submit(admin, "/admin/schedule", ranking_form()).status_code == 303
    assert [a for a in rows(migrated, AuditRow) if a.action == "household.ranking_updated"] == []  # no change
    assert 'name="temperature" value="1"' in html
    changes = {"weight_novelty": "2.5", "variety_window_days": "10", "temperature": "0.5"}
    saved = submit(admin, "/admin/schedule", ranking_form(**changes))
    assert (saved.status_code, saved.headers["location"]) == (303, "/admin/schedule?notice=saved")
    assert "Ranking saved" in admin.get("/admin/schedule?notice=saved").text
    settings = rows(migrated, HouseholdRow)[0].settings
    assert settings["ranking_weights"]["novelty"] == 2.5 and settings["variety_window_days"] == 10
    assert settings["ranking_temperature"] == 0.5
    assert settings["slots"]["dinner"]["call_time"] == "15:00"  # untouched
    (audit,) = [a for a in rows(migrated, AuditRow) if a.action == "household.ranking_updated"]
    assert set(audit.payload) == {"ranking_weights", "variety_window_days", "ranking_temperature"}
    assert audit.payload["ranking_temperature"] == {"from": 1.0, "to": 0.5}
    assert 'name="temperature" value="0.5"' in admin.get("/admin/schedule").text


def test_feedback_is_set_on_the_ranking_page_and_audited(admin: TestClient, migrated: Settings) -> None:
    """FR-55: Feedback is 0 (off), 1, or 2; a new household starts at 2, the default."""
    html = admin.get("/admin/schedule").text
    assert '<option value="2" selected>2</option>' in html and '<option value="0">0 (off)</option>' in html
    assert submit(admin, "/admin/schedule", ranking_form(feedback="0")).status_code == 303
    assert rows(migrated, HouseholdRow)[0].settings["feedback_cap"] == 0
    (audit,) = [a for a in rows(migrated, AuditRow) if a.action == "household.ranking_updated"]
    assert audit.payload == {"feedback_cap": {"from": 2, "to": 0}}
    assert '<option value="0" selected>0 (off)</option>' in admin.get("/admin/schedule").text
    for bad, message in (("3", "Feedback is 0 (off) to 2."), ("-1", "Feedback is 0 (off) to 2."), ("x", "whole")):
        response = submit(admin, "/admin/schedule", ranking_form(feedback=bad))
        assert response.status_code == 400 and message in page(response), bad
    assert rows(migrated, HouseholdRow)[0].settings["feedback_cap"] == 0


def test_saving_the_ranking_page_untouched_changes_nothing_even_with_long_values(
    admin: TestClient, migrated: Settings
) -> None:
    """The form shows a value in full, so saving it as shown isn't a change (``:g`` rounded to 6 digits)."""
    long = {"weight_novelty": "2.123456789", "temperature": "0.1234567891"}
    submit(admin, "/admin/schedule", ranking_form(**long))
    html = admin.get("/admin/schedule").text
    assert 'name="weight_novelty" value="2.123456789"' in html and 'name="temperature" value="0.1234567891"' in html
    assert submit(admin, "/admin/schedule", ranking_form(**long)).status_code == 303
    assert len([a for a in rows(migrated, AuditRow) if a.action == "household.ranking_updated"]) == 1


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"weight_novelty": "11"}, "Weights run"),
        ({"weight_novelty": "nan"}, "must be a number"),
        ({"weight_novelty": "x"}, "must be a number"),
        ({"proposal_count": "9"}, "proposals"),
        ({"proposal_count": ""}, "Enter the number of proposals"),
        ({"variety_window_days": "0"}, "variety window"),
        ({"temperature": "3.5"}, "Randomness runs from 0 to 3."),
        ({"temperature": "-1"}, "Randomness runs from 0 to 3."),
        ({"temperature": "inf"}, "Randomness must be a number."),
    ],
)
def test_ranking_page_rejects_bad_values(admin: TestClient, changes: dict[str, Any], message: str) -> None:
    response = submit(admin, "/admin/schedule", ranking_form(**changes))
    assert response.status_code == 400 and message in page(response)
    for name, value in changes.items():  # what the admin typed is still there
        if value:
            assert f'value="{value}"' in response.text, name


# Security ---------------------------------------------------------------------------------------


def m2_posts(client: TestClient) -> list[str]:
    paths = [
        route.path
        for route in audit_routes(client.app.routes)[0]  # type: ignore[attr-defined]
        if isinstance(route, APIRoute) and "POST" in route.methods and route.path.startswith(M2_PREFIXES)
    ]
    return [re.sub(r"\{[^}]+\}", "1", path) for path in paths]


def snapshot(settings: Settings) -> tuple[int, ...]:
    models = (EventRow, ResponseRow, ProposalRow, VoteRow, OutboxRow, AuditRow)
    return (*(len(rows(settings, m)) for m in models), rows(settings, EventRow)[0].version)


@pytest.fixture
def voting(admin: TestClient, clock: FakeClock, migrated: Settings) -> Settings:
    event_id = start(admin)
    assert event_id == 1
    to_voting(admin, clock, event_id)
    return migrated


def test_every_m2_post_route_is_enumerated(client: TestClient) -> None:
    # #87 added shuffle, break-tie, and roles; #177 the ranking reset; #178 way; #196 away and back;
    # #198 the decision time; #219 the place; #220 correcting the place; #57 go out, nominate, withdraw, and going out;
    # #400 a guest's needs
    assert len(m2_posts(client)) == 46


def test_every_admin_override_checks_for_an_admin_in_the_web_layer(client: TestClient) -> None:
    from dinnerbell.web.auth import require_admin_csrf

    admin_paths = [r for r in audit_routes(client.app.routes)[0] if "/admin/" in r.path or r.path.startswith("/admin")]  # type: ignore[attr-defined]
    assert {r.path for r in admin_paths} >= {
        "/events/{event_id}/admin/deadline",
        "/events/{event_id}/admin/rerun",
        "/events/{event_id}/admin/coordinator",
        "/events/{event_id}/admin/place",
        "/admin/schedule",
        "/admin/schedule/skip",
    }
    for route in admin_paths:
        if "POST" in route.methods:
            assert require_admin_csrf in {d.call for d in route.dependant.dependencies}, route.path


def test_every_m2_post_refuses_a_missing_or_wrong_csrf_token(client: TestClient, voting: Settings) -> None:
    before = snapshot(voting)
    body = {"status": "out", "slot": "dinner", "day": "2026-10-22", "mode": "pickup", "item_id": "1", "role": "cook"}
    for path in m2_posts(client):
        # Discarding exists only on a test instance; elsewhere it's a 404 before any other check.
        # tests/test_discard.py checks its CSRF token on one.
        refused = 404 if path.endswith("/admin/discard") else 403
        assert client.post(path, data=body).status_code == refused, path
        assert client.post(path, data=body | {"csrf_token": "0" * 64}).status_code == refused, path
        assert client.post(path, data=body, headers={"X-CSRF-Token": "nope"}).status_code == refused, path
    assert snapshot(voting) == before


def test_every_m2_post_refuses_a_foreign_origin(client: TestClient, voting: Settings) -> None:
    before = snapshot(voting)
    token = csrf_from(client)
    for path in m2_posts(client):
        response = client.post(path, data={"csrf_token": token}, headers={"Origin": "https://evil.example"})
        assert response.status_code == 403, path
    assert snapshot(voting) == before


def test_another_households_call_is_not_found(admin: TestClient, migrated: Settings) -> None:
    ids = other_household(migrated)
    theirs = other_call(migrated, ids)
    event, proposal = theirs["event"], theirs["proposal"]
    assert admin.get(f"/events/{event}").status_code == 404
    before = snapshot_other(migrated, event)
    for path in m2_posts(admin):
        if path in {"/events", "/offers"} or path.startswith("/admin"):
            continue
        real = path.replace("/events/1", f"/events/{event}").replace("/proposals/1/", f"/proposals/{proposal}/")
        data = {"status": "in", "role": "cook", "offered": "1", "mode": "pickup", "item_id": str(ids["item"])}
        data |= {"window": "vote", "shift": "close", "member_id": "", "at": "19:00"}
        response = submit(admin, real, data)
        assert response.status_code == 404, real
    assert snapshot_other(migrated, event) == before
    assert event_not_listed(admin, event)


def snapshot_other(settings: Settings, event_id: int) -> tuple[Any, ...]:
    event = next(e for e in rows(settings, EventRow) if e.id == event_id)
    their = [r for r in rows(settings, ResponseRow) if r.event_id == event_id]
    votes = [v for v in rows(settings, VoteRow) if v.event_id == event_id]
    return (event.state, event.version, event.coordinator_id, len(their), len(votes))


def event_not_listed(client: TestClient, event_id: int) -> bool:
    return f'/events/{event_id}"' not in client.get("/").text


def test_m2_pages_have_no_inline_script_or_style(admin: TestClient, clock: FakeClock) -> None:
    event_id = start(admin)
    pages_seen = [
        admin.get("/"),
        admin.get(f"/events/{event_id}"),
        admin.get("/admin/schedule"),
        admin.get("/admin/members"),
    ]
    to_voting(admin, clock, event_id)
    pages_seen.append(admin.get(f"/events/{event_id}"))
    for response in pages_seen:
        assert response.status_code == 200
        assert inline_code(response.text)[1] == []


def test_malformed_event_ids_are_not_found(admin: TestClient) -> None:
    for bad in ("0", "-1", "abc", "9" * 25):
        assert admin.get(f"/events/{bad}").status_code == 404, bad
    assert submit(admin, "/events/999/respond", {"status": "in"}).status_code == 404


def test_signed_out_visitors_are_sent_to_sign_in(client: TestClient) -> None:
    response = client.get("/events/1")
    assert response.status_code == 303 and response.headers["location"] == "/"


def test_htmx_errors_swap_in_place(admin: TestClient) -> None:
    event_id = start(admin)
    response = admin.post(
        f"/events/{event_id}/respond",
        data={"status": "sideways"},
        headers={"HX-Request": "true", "X-CSRF-Token": csrf_from(admin)},
    )
    assert response.status_code == 409 and "Pick in, out, or maybe." in page(response)
    assert isinstance(response, httpx2.Response)  # the test client's, which is httpx2 once installed


def test_open_cards_refresh_themselves(admin: TestClient, clock: FakeClock, migrated: Settings) -> None:
    """A Today page left open shows voting start and the decision without a reload."""
    event_id = start(admin)
    today = admin.get("/").text
    assert f'data-poll="/events/{event_id}/card?from=today"' in today
    card = admin.get(f"/events/{event_id}/card?from=today", headers={"HX-Request": "true"})
    assert card.status_code == 200 and "<html" not in card.text and f'id="event-{event_id}"' in card.text
    assert 'name="from" value="today"' in card.text
    sneaky = admin.get(f"/events/{event_id}/card?from=//evil").text
    assert 'name="from" value="event"' in sneaky  # anything else is the event page
    to_voting(admin, clock, event_id)
    assert "data-poll" in admin.get("/").text
    first = proposal_ids(migrated)[0]
    submit(admin, f"/events/{event_id}/proposals/{first}/lock")
    assert "data-poll" in admin.get("/").text  # decided: Mark done appears at meal time
    submit(admin, f"/events/{event_id}/done")
    assert "data-poll" not in admin.get(f"/events/{event_id}").text  # done: nothing left to wait for
    later = submit(admin, "/events", {"slot": "lunch", "day": "2026-10-24"})
    later_id = int(later.headers["location"].rsplit("/", 1)[1])
    assert f'data-poll="/events/{later_id}/card' in admin.get(f"/events/{later_id}").text  # scheduled: opening shows
    assert admin.get("/events/999/card").status_code == 404
    script = admin.get("/static/app.js").text
    assert "data-poll" in script and "details[open]" in script and "document.hidden" in script
    assert ".htmx-request" in script  # Safari doesn't focus a tapped button, so check for a request in flight


def test_another_households_card_is_not_found(admin: TestClient, migrated: Settings) -> None:
    theirs = other_call(migrated, other_household(migrated))
    assert admin.get(f"/events/{theirs['event']}/card").status_code == 404


@pytest.mark.parametrize(
    ("current", "shown"), [("done", "This call already finished."), ("voting", "That can&#39;t happen anymore.")]
)
def test_an_action_that_lost_a_race_says_so(
    admin: TestClient, monkeypatch: pytest.MonkeyPatch, current: str, shown: str
) -> None:
    from dinnerbell.domain.events import EventState, IllegalTransition
    from dinnerbell.services import calls

    event_id = start(admin)

    async def lost(*args: object, **kwargs: object) -> None:
        raise IllegalTransition(EventState(current), EventState.DONE)

    monkeypatch.setattr(calls, "mark_done", lost)
    response = htmx(admin, f"/events/{event_id}/done", {})
    assert response.status_code == 409 and shown in response.text
