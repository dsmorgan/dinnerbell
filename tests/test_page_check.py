# SPDX-License-Identifier: AGPL-3.0-or-later
"""A page left open keeps up (spec 6.15, section 11): the page's own check (#468), catching up on
coming back to the tab (#467), and catching up when a push arrives (#469).

``app.js`` runs in a fake browser (``tests/support/browser.js``); the service worker runs in
``tests/support/worker.js``."""

from __future__ import annotations

import json
import re
import subprocess
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from dinnerbell.config import Settings
from tests.conftest import page, sign_in
from tests.support.browser import NODE, Browser, needs_node
from tests.support.clock import FakeClock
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


def lunch(client: TestClient, day: str = "2026-10-22") -> int:
    """A lunch call: today's posts at once; a later day's waits under Coming up."""
    response = submit(client, "/events", {"slot": "lunch", "day": day})
    assert response.status_code == 303, page(response)
    return int(response.headers["location"].rsplit("/", 1)[1])


def checks(browser: Browser) -> list[int]:
    """The page's own checks still waiting for an answer."""
    return [i for i in browser.waiting if not browser.requests[i]["htmx"]]


def card_refreshes(browser: Browser) -> list[int]:
    return [i for i in browser.waiting if browser.requests[i]["htmx"]]


def answer_check(browser: Browser) -> None:
    """The page's check reaches the app, and the answer comes back as ``fetch`` gets it: after any
    redirect."""
    (check,) = checks(browser)
    assert browser.requests[check]["method"] == "GET"
    browser.answer(check, browser.reach(check, follow=True))


# Which pages check -------------------------------------------------------------------------------


def test_today_a_call_history_and_stats_check_and_the_rest_dont(admin: TestClient) -> None:
    event_id = start(admin)
    for path in ("/", f"/events/{event_id}", "/history", "/stats", "/stats/household", "/stats/recap"):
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
        assert today.page["cards"] == [] and checks(today) == []
        today.wait(5)  # 45 seconds after the tap, nothing holds the page
        answer_check(today)  # what waited 25 seconds is fetched again before it's swapped in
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
    with Browser(admin, "/") as today:
        today.expand("details.today-action")
        lunch(admin)
        today.wait(CHECK)
        answer_check(today)
        today.touch("#page-changed-refresh")  # a click that doesn't focus the button, as in Safari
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


def period_in(html: str) -> str:
    found = re.search(r'<div id="den-state"[^>]* data-period="([a-z]+)"', html)
    assert found
    return found.group(1)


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


def guest_on_a_phone(client: TestClient, provider: FakeProvider) -> tuple[TestClient, int]:
    """The admin signs in, turns the web app on, and adds a guest, who signs in with a code."""
    sign_in(client, provider)
    switch(client, True)
    assert submit(client, "/admin/guests", {"display_name": "Robin"}).status_code == 303
    guest_id = int(re.findall(r'id="guest-(\d+)"', client.get("/admin/members").text)[-1])
    return redeem(device(client), admin_code(client, guest_id)), guest_id


@needs_node
def test_a_guests_page_never_shows_a_call_they_arent_invited_to(
    client: TestClient, provider: FakeProvider, migrated: Settings
) -> None:
    guest, guest_id = guest_on_a_phone(client, provider)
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


# What a swap keeps (review of #473) --------------------------------------------------------------


@needs_node
def test_a_late_swap_keeps_the_newer_card_and_the_card_itself(admin: TestClient) -> None:
    """A page held since its check doesn't swap in what it fetched then: a card's refresh, or the
    member's own save, may be newer. It fetches the page again, and keeps every open card in place."""
    event_id = start(admin)
    card = f"event-{event_id}"
    with Browser(admin, "/") as today:
        today.wait(POLL)
        today.serve()
        today.wait(5)
        today.touch("h1")  # 50 s: holds the page until 95 s
        other = lunch(admin)
        today.wait(10)  # 60 s: the check finds the new call, and waits
        answer_check(today)
        assert today.page["changed"].startswith(CHANGED)
        assert submit(admin, f"/events/{event_id}/respond", {"status": "in"}).status_code == 303
        today.wait(30)  # 90 s: the card's refresh shows the answer
        today.serve()
        polled = today.page["card_text"][card]
        kept = today.page["serials"][card]
        assert polled != "" and checks(today) == []
        today.wait(5)  # 95 s: free, but what waited is 35 seconds old
        answer_check(today)
        assert set(today.page["cards"]) == {card, f"event-{other}"}
        assert today.page["card_text"][card] == polled  # never back to how it was at 60 s
        assert today.page["serials"][card] == kept  # the same card: a save on its way still lands


@needs_node
def test_a_save_makes_a_waiting_page_fetch_again(admin: TestClient) -> None:
    """Refresh right after a save: the waiting page may not show it, so it's fetched first."""
    with Browser(admin, "/") as today:
        today.expand("details.today-action")
        start(admin)
        today.wait(CHECK)
        answer_check(today)
        assert today.page["changed"].startswith(CHANGED)
        today._do("save_done")  # a save on the page worked
        today.click("page-changed-refresh")
        assert today.page["changed"].startswith(CHANGED) and len(checks(today)) == 1
        answer_check(today)
        assert today.page["changed"] == "" and len(today.page["cards"]) == 1


@needs_node
def test_a_draft_in_a_folded_form_holds_the_page_and_survives(admin: TestClient) -> None:
    with Browser(admin, "/") as today:
        today.type_in("input[name=free_text]", "Tacos al pastor")  # in Make an offer, folded away
        event_id = start(admin)
        today.wait(CHECK)
        answer_check(today)
        assert today.page["changed"].startswith(CHANGED) and today.page["cards"] == []
        form = today.page["serials"]["details"]  # the last <details> on Today: Make an offer
        today.click("page-changed-refresh")  # asked for: what didn't change stays, draft and all
        assert today.page["cards"] == [f"event-{event_id}"]
        assert today.page["values"] == {"free_text": "Tacos al pastor"}
        assert today.page["serials"]["details"] == form  # the same form, not a copy


@needs_node
def test_a_new_den_state_alone_changes_in_place(admin: TestClient, clock: FakeClock) -> None:
    """The den's state changes with the time of day: it replaces the old one in place, with no line
    and no swap, even while the page is in use."""
    with Browser(admin, "/") as today:
        before = today.page["den_state"]
        assert before is not None
        today.wait(CHECK - 10)
        today.touch("h1")
        clock.advance(timedelta(hours=6))
        today.wait(10)
        answer_check(today)
        after = today.page["den_state"]
        assert after["serial"] != before["serial"] and after["period"] != before["period"]
        assert today.page["changed"] == "" and today.page["processed"] == 0


@needs_node
def test_a_card_refresh_in_flight_delays_the_swap_quietly(admin: TestClient) -> None:
    """Coming back runs the cards' refresh and the page's check together: a refresh still on its
    way only delays the swap a moment, without saying the page changed."""
    event_id = start(admin)
    with Browser(admin, "/") as today:
        today.wait(10)
        today.hide()
        other = lunch(admin)
        today.wait(31)
        today.show()
        answer_check(today)  # the page answers before the card's refresh
        assert today.page["changed"] == "" and today.page["cards"] == [f"event-{event_id}"]
        today.serve()
        today.wait(1)
        assert set(today.page["cards"]) == {f"event-{event_id}", f"event-{other}"}
        assert today.page["changed"] == "" and today.page["status"] == ""


@needs_node
def test_focus_on_refresh_holds_the_page_and_goes_to_the_page(admin: TestClient) -> None:
    with Browser(admin, "/") as today:
        today.expand("details.today-action")
        start(admin)
        today.wait(CHECK)
        answer_check(today)
        today.expand("details.today-action", open=False)
        today.key("page-changed-refresh")  # a keyboard user tabs to Refresh
        today.wait(3 * 5)
        assert today.page["changed"].startswith(CHANGED)  # not taken away under their focus
        assert today.page["focused"] == "page-changed-refresh"
        today.wait(3 * 60 - 10)  # as in a card, focus holds for 3 minutes after the last key, then
        assert len(checks(today)) == 1  # what waited is fetched again
        today.serve()
        today.wait(1)
        assert today.page["changed"] == "" and len(today.page["cards"]) == 1
        assert today.page["focused"] == "content"  # the line went, and focus with it to the page


@needs_node
def test_a_quiet_swap_keeps_focus_by_id_and_the_scroll(admin: TestClient) -> None:
    meal = {"day": "2026-10-21", "slot": "dinner", "item_id": "1", "participant_ids": "1"}
    assert submit(admin, "/history/meals", meal).status_code == 303
    with Browser(admin, "/history") as history:
        (first,) = re.findall(r'id="(meal-\d+)"', admin.get("/history").text)
        history.scroll(640)
        history.point(first)  # a tap put focus there, so it doesn't hold the page
        assert submit(admin, "/history/meals", meal | {"day": "2026-10-20"}).status_code == 303
        history.wait(CHECK)
        answer_check(history)
        assert history.page["changed"] == "" and history.page["processed"] == 1
        assert history.page["focused"] == first  # the new copy of it
        assert history.page["scrolled_to"] == [0, 640]


@needs_node
def test_focus_stays_on_a_card_the_swap_moves(admin: TestClient) -> None:
    """Moving a kept card to its new place blurs what's in it; the swap puts focus back."""
    first, later = (lunch(admin, day) for day in ("2026-10-23", "2026-10-24"))
    with Browser(admin, "/") as today:
        assert today.page["cards"] == [f"event-{first}", f"event-{later}"]  # both under Coming up
        card, button = f"event-{later}", f"event-{later}-post-now"
        today.wait(20)  # so the hold runs out between the cards' refreshes
        today.key(button)
        serial = today.page["serials"][card]
        assert submit(admin, f"/events/{later}/post-now", {"run": "1"}).status_code == 303
        for _ in range(3 * 60 // 5 - 1):  # the app answers at once, while focus holds the page
            today.wait(5)
            today.serve()
        assert today.page["changed"].startswith(CHANGED) and today.page["cards"] == [f"event-{first}", card]
        today.wait(5)  # the hold runs out, so what waited is fetched again
        today.serve()
        assert today.page["changed"] == ""
        assert today.page["cards"] == [card, f"event-{first}"]  # posted, so it moved up
        assert today.page["focused"] == button and today.page["serials"][card] == serial


@needs_node
def test_a_check_that_takes_too_long_gives_up_and_waits_longer(admin: TestClient) -> None:
    with Browser(admin, "/stats") as stats:
        stats.wait(CHECK)
        (check,) = checks(stats)
        stats.wait(15)
        assert stats.requests[check]["aborted"]
        stats.wait(CHECK - 15)
        assert checks(stats) == []  # twice as long: the next at 180 s
        stats.wait(CHECK)
        assert len(checks(stats)) == 1


@needs_node
def test_a_redirected_check_loads_the_page_again(client: TestClient, provider: FakeProvider) -> None:
    """``fetch`` follows a redirect and says so: even when it lands on a page that checks, it isn't
    this page any more. A guest's /stats/household goes to their /stats."""
    guest, _ = guest_on_a_phone(client, provider)
    with Browser(guest, "/stats", address="/stats/household") as stats:
        stats.wait(CHECK)
        (check,) = checks(stats)
        response = stats.reach(check, follow=True)
        assert response.history and MARK in response.text
        stats.answer(check, response)
        assert stats.went_to == "reload"


@needs_node
def test_a_draft_folded_in_a_card_doesnt_hold_the_page(admin: TestClient) -> None:
    """The swap keeps open cards in place, drafts and all, so only a folded draft outside them
    holds the page."""
    event_id = start(admin)
    with Browser(admin, "/") as today:
        today.type_in("input[name=eat_from]", "18:30")  # the card's Details, folded
        other = lunch(admin)
        today.wait(POLL)
        today.serve()  # the card's refresh: unchanged, so the draft stays
        today.wait(CHECK - POLL)
        answer_check(today)
        assert set(today.page["cards"]) == {f"event-{event_id}", f"event-{other}"}
        assert today.page["changed"] == "" and today.page["values"] == {"eat_from": "18:30"}


@needs_node
def test_the_line_is_said_after_a_saves_words_and_not_once_its_gone(admin: TestClient) -> None:
    with Browser(admin, "/") as today:
        today.expand("details.today-action")
        start(admin)
        today.wait(CHECK)
        today.said("You're in.")
        answer_check(today)
        assert today.page["changed"].startswith(CHANGED)
        today.wait(1)
        assert today.page["status"] == "You're in."  # not cut off
        today.wait(1.1)
        assert today.page["status"] == CHANGED  # 2 seconds later
    with Browser(admin, "/") as today:
        today.expand("details.today-action")
        lunch(admin)
        today.wait(CHECK)
        today.said("You're in.")
        answer_check(today)
        today.click("page-changed-refresh")  # the line goes before its turn to be said
        today.wait(3)
        assert today.page["changed"] == "" and today.page["status"] != CHANGED


@needs_node
def test_a_check_doesnt_put_back_an_older_den_state(admin: TestClient, clock: FakeClock) -> None:
    """A card's swap that brought the den's state after the check set out has the newer one."""
    event_id = start(admin)
    with Browser(admin, "/") as today:
        before = today.page["den_state"]
        assert before is not None
        clock.advance(timedelta(hours=4))
        today.message(CHANGED_MESSAGE)  # the cards' refresh and the page's check, together
        (check,) = checks(today)
        (refresh,) = card_refreshes(today)
        older = today.reach(check, follow=True)  # the page, newer than the load
        clock.advance(timedelta(hours=4))
        today.answer(refresh, today.reach(refresh))  # the card, newer still, brings the den's state
        newer = today.page["den_state"]
        today.answer(check, older)
        assert today.page["den_state"] == newer
        assert len({before["period"], newer["period"], period_in(older.text)}) == 3
        assert f"event-{event_id}" in today.page["cards"]
