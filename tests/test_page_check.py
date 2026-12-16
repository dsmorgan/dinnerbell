# SPDX-License-Identifier: AGPL-3.0-or-later
"""A page left open keeps up (spec 6.15, section 11): the page's own check (#468), catching up on
coming back to the tab (#467), and catching up when a push arrives (#469).

``app.js`` runs in a fake browser (``tests/support/browser.js``); the service worker runs in
``tests/support/worker.js``."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from dinnerbell.config import Settings
from tests.conftest import page, sign_in
from tests.support.browser import NODE, Browser, needs_node
from tests.support.fake_oidc import FakeProvider
from tests.support.web import add_item, submit
from tests.test_events_web import start
from tests.test_sign_in_codes import admin_code, device, redeem
from tests.test_web_app import switch

CHANGED = "This page has changed."
CHECK = 60
"""Seconds between the page's checks."""
POLL = 45
"""Seconds between the cards' refreshes."""
MARK = "data-page-check"
CHANGED_MESSAGE = {"type": "dinnerbell:changed"}
WORKER = Path(__file__).parents[1] / "src" / "dinnerbell" / "web" / "worker" / "sw.js"


@pytest.fixture
def admin(client: TestClient, provider: FakeProvider) -> TestClient:
    sign_in(client, provider)
    add_item(client, "Siam Garden", cuisines="Thai")
    return client


def lunch(client: TestClient) -> int:
    response = submit(client, "/events", {"slot": "lunch", "day": "2026-10-22"})
    assert response.status_code == 303, page(response)
    return int(response.headers["location"].rsplit("/", 1)[1])


def checks(browser: Browser) -> list[int]:
    """The page's own checks still waiting for an answer."""
    return [i for i in browser.waiting if not browser.requests[i]["htmx"]]


def card_refreshes(browser: Browser) -> list[int]:
    return [i for i in browser.waiting if browser.requests[i]["htmx"]]


def answer_check(browser: Browser) -> None:
    (check,) = checks(browser)
    assert browser.requests[check]["method"] == "GET"
    browser.answer(check, browser.reach(check))


# Which pages check -------------------------------------------------------------------------------


def test_today_a_call_history_and_stats_check_and_the_rest_dont(admin: TestClient) -> None:
    event_id = start(admin)
    for path in ("/", f"/events/{event_id}", "/history", "/stats", "/stats/household"):
        assert MARK in admin.get(path).text, path
    for path in ("/preferences", "/catalog", "/schedule", "/admin/members", "/admin/web-app"):
        assert MARK not in admin.get(path).text, path
    # A form's answer is shown at the form's address, which isn't the page's own.
    refused = submit(admin, "/events", {"slot": "dinner", "day": "2001-01-01"})
    assert refused.status_code != 303 and MARK not in refused.text
    assert 'hasAttribute("data-page-check")' in admin.get("/static/app.js").text


# The page's check (#468) ------------------------------------------------------------------------


@needs_node
def test_a_new_call_appears_on_today_without_a_reload(admin: TestClient) -> None:
    with Browser(admin, "/") as today:
        den = today.page["den"]
        assert today.page["cards"] == [] and today.page["listening"]
        today.wait(CHECK - 1)
        assert today.waiting == []  # nothing changed yet, and no check before the minute
        event_id = start(admin)  # someone else starts a call
        today.wait(1)
        (check,) = checks(today)
        assert today.requests[check]["url"] == "/" and today.requests[check]["headers"]["Accept"] == "text/html"
        today.answer(check, today.reach(check))
        assert today.page["cards"] == [f"event-{event_id}"]
        assert today.page["changed"] == "" and today.page["status"] == ""  # quiet: nothing heard
        assert today.page["den"] == den is not None  # the den stayed, so he doesn't start over
        assert today.page["processed"] == 1  # HTMX wires up the new card
        today.wait(POLL)
        assert [today.requests[i]["url"] for i in card_refreshes(today)] == [f"/events/{event_id}/card?from=today"]


@needs_node
def test_an_unchanged_page_swaps_nothing(admin: TestClient) -> None:
    event_id = start(admin)
    with Browser(admin, "/") as today:
        today.wait(POLL)
        (refresh,) = card_refreshes(today)
        today.answer(refresh, today.reach(refresh))
        today.wait(CHECK - POLL)
        answer_check(today)
        assert today.page["processed"] == 0 and today.page["changed"] == ""
        # The card changes, which its own refresh shows: the page's check doesn't count it.
        assert submit(admin, f"/events/{event_id}/respond", {"status": "in"}).status_code == 303
        today.wait(CHECK)
        answer_check(today)
        assert today.page["processed"] == 0


@needs_node
def test_a_page_in_use_says_it_changed_and_swaps_once_free(admin: TestClient) -> None:
    with Browser(admin, "/") as today:
        today.wait(CHECK - 20)
        today.touch("h1")  # a tap on the page, 20 seconds before the check
        event_id = start(admin)
        today.wait(20)
        answer_check(today)
        assert today.page["cards"] == []  # not under them
        assert today.page["changed"].startswith(CHANGED)
        today.wait(1)
        assert today.page["status"] == CHANGED  # the status line says it once
        today.wait(POLL - 20 - 1 - 1)
        assert today.page["cards"] == []
        today.wait(5)  # 45 seconds after the tap, nothing holds the page
        assert today.page["cards"] == [f"event-{event_id}"]
        assert today.page["changed"] == ""


@needs_node
def test_an_open_form_holds_the_page_until_it_closes(admin: TestClient) -> None:
    with Browser(admin, "/") as today:
        today.expand("details.today-action")  # Start a call, opened
        event_id = start(admin)
        today.wait(CHECK)
        answer_check(today)
        assert today.page["changed"].startswith(CHANGED) and today.page["cards"] == []
        today.wait(CHECK)
        answer_check(today)  # still changed: the line stays, and isn't said again
        assert today.page["changed"].startswith(CHANGED) and today.page["cards"] == []
        today.expand("details.today-action", open=False)
        today.wait(5)
        assert today.page["cards"] == [f"event-{event_id}"] and today.page["changed"] == ""


@needs_node
def test_refresh_swaps_at_once_and_focuses_the_page(admin: TestClient) -> None:
    with Browser(admin, "/") as today:
        today.expand("details.today-action")
        event_id = start(admin)
        today.wait(CHECK)
        answer_check(today)
        today.click("page-changed-refresh")
        assert today.page["cards"] == [f"event-{event_id}"]
        assert today.page["changed"] == "" and today.page["focused"] == "content"


@needs_node
def test_a_form_the_server_sent_open_doesnt_hold_the_page(admin: TestClient) -> None:
    """History opens Log a meal while nothing is logged: that isn't someone using the page."""
    with Browser(admin, "/history") as history:
        assert "No meals logged yet" in history.page["text"]
        meal = {"day": "2026-10-21", "slot": "dinner", "item_id": "1", "participant_ids": "1"}
        logged = submit(admin, "/history/meals", meal)
        assert logged.status_code == 303, page(logged)
        history.wait(CHECK)
        answer_check(history)
        assert "No meals logged yet" not in history.page["text"] and "Siam Garden" in history.page["text"]
        assert history.page["changed"] == ""


@needs_node
def test_hidden_tabs_dont_check(admin: TestClient) -> None:
    start(admin)
    with Browser(admin, "/history") as history:
        history.hide()
        history.wait(5 * CHECK)
        assert history.waiting == []


@needs_node
def test_a_failed_check_waits_twice_as_long(admin: TestClient) -> None:
    with Browser(admin, "/stats") as stats:
        stats.wait(CHECK)
        (check,) = checks(stats)
        stats.drop(check)
        stats.wait(CHECK)
        assert checks(stats) == []
        stats.wait(CHECK)
        answer_check(stats)  # it works again: back to once a minute
        stats.wait(CHECK)
        assert len(checks(stats)) == 1


@needs_node
def test_a_signed_out_page_goes_to_sign_in(admin: TestClient, provider: FakeProvider) -> None:
    with Browser(admin, "/history") as history:
        admin.cookies.clear()
        history.wait(CHECK)
        answer_check(history)
        assert history.went_to == "reload"
    sign_in(admin, provider)
    with Browser(admin, "/") as today:
        admin.cookies.clear()  # Today signed out is the sign-in page, at the same address
        today.wait(CHECK)
        answer_check(today)
        assert today.went_to == "reload"


# Coming back to the tab (#467) ------------------------------------------------------------------


@needs_node
def test_coming_back_after_30_seconds_catches_up_at_once(admin: TestClient) -> None:
    event_id = start(admin)
    with Browser(admin, "/") as today:
        today.wait(10)
        today.hide()
        today.wait(30)
        assert today.waiting == []
        today.show()
        assert [today.requests[i]["url"] for i in card_refreshes(today)] == [f"/events/{event_id}/card?from=today"]
        assert [today.requests[i]["url"] for i in checks(today)] == ["/"]
        today.serve()
        today.wait(POLL - 1)
        assert today.waiting == []
        today.wait(1)  # the usual pace, from coming back
        assert len(card_refreshes(today)) == 1


@needs_node
def test_coming_back_sooner_does_nothing_more(admin: TestClient) -> None:
    start(admin)
    with Browser(admin, "/") as today:
        today.hide()
        today.wait(29)
        today.show()
        assert today.waiting == []


@needs_node
def test_coming_back_leaves_a_card_in_use_alone(admin: TestClient) -> None:
    event_id = start(admin)
    with Browser(admin, "/") as today:
        today.touch(f"#event-{event_id}")
        today.hide()
        today.wait(31)
        today.show()
        assert card_refreshes(today) == []  # tapped 31 seconds ago: still in use
        assert len(checks(today)) == 1


# A push arriving (#469) --------------------------------------------------------------------------


@needs_node
def test_a_push_catches_up_a_tab_that_shows(admin: TestClient) -> None:
    event_id = start(admin)
    with Browser(admin, f"/events/{event_id}") as call:
        call.message({"type": "something else"})
        assert call.waiting == []
        call.message(CHANGED_MESSAGE)
        assert [call.requests[i]["url"] for i in card_refreshes(call)] == [f"/events/{event_id}/card?from=event"]
        assert [call.requests[i]["url"] for i in checks(call)] == [f"/events/{event_id}"]


@needs_node
def test_a_push_to_a_hidden_tab_waits_until_it_shows(admin: TestClient) -> None:
    event_id = start(admin)
    with Browser(admin, "/") as today:
        today.hide()
        today.message(CHANGED_MESSAGE)
        assert today.waiting == []
        today.wait(2)
        today.show()  # only 2 seconds away, but a push came
        assert len(card_refreshes(today)) == 1 and len(checks(today)) == 1
        today.serve()
        today.hide()
        today.wait(2)
        today.show()  # nothing since
        assert today.waiting == []
        assert f"event-{event_id}" in today.page["cards"]


def run_worker(payload: Any) -> dict[str, Any]:
    assert NODE is not None, "This test runs sw.js, so it needs Node on the path."
    result = subprocess.run(  # noqa: S603  (Node, and files of ours)
        [NODE, str(Path(__file__).parent / "support" / "worker.js"), str(WORKER), json.dumps(payload)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    told: dict[str, Any] = json.loads(result.stdout)
    return told


@needs_node
def test_the_worker_tells_every_open_tab_and_nothing_more() -> None:
    note = {"title": "Dinner is decided", "body": "Siam Garden at 6:30 PM", "navigate": "/events/1"}
    told = run_worker({"web_push": 8030, "notification": note})
    assert told["shown"] == ["Dinner is decided"]
    assert told["messages"] == [CHANGED_MESSAGE, CHANGED_MESSAGE]  # two tabs open
    assert told["asked"] == {"type": "window", "includeUncontrolled": True}
    assert "Siam Garden" not in json.dumps(told["messages"])


# Guests (#437) ----------------------------------------------------------------------------------


@needs_node
def test_a_guests_page_never_shows_a_call_they_arent_invited_to(
    client: TestClient, provider: FakeProvider, migrated: Settings
) -> None:
    sign_in(client, provider)
    switch(client, True)
    assert submit(client, "/admin/guests", {"display_name": "Robin"}).status_code == 303
    guest_id = int(re.findall(r'id="guest-(\d+)"', client.get("/admin/members").text)[-1])
    guest = redeem(device(client), admin_code(client, guest_id))
    assert MARK in guest.get("/").text and MARK in guest.get("/stats").text and MARK not in guest.get("/me").text
    with Browser(guest, "/") as today:
        dinner = start(client)
        other = lunch(client)
        invited = submit(client, f"/events/{dinner}/guests", {"guest_id": str(guest_id), "run": "1"})
        assert invited.status_code == 303, page(invited)
        today.wait(CHECK)
        answer_check(today)
        assert today.page["cards"] == [f"event-{dinner}"]
        assert "Lunch" not in today.page["text"] and f"event-{other}" not in str(today.state)
    with Browser(guest, f"/events/{dinner}") as call:
        removed = submit(client, f"/events/{dinner}/guests/{guest_id}/remove")
        assert removed.status_code == 303, page(removed)
        call.wait(CHECK)
        answer_check(call)  # a 404 now: the check stops, and the page shows what it showed
        assert call.went_to is None and call.page["cards"] == [f"event-{dinner}"]
        call.serve()
        call.wait(5 * CHECK)
        assert checks(call) == []
