# SPDX-License-Identifier: AGPL-3.0-or-later
"""Feedback on the web (spec 5.9, 11, FR-45 to FR-49, FR-55): History and the event page take
feedback, the catalog shows the household's hint for an item, the cook sees thank-yous and
notes, and nobody ever sees who gave which rating or what went wrong."""

from __future__ import annotations

import re
from datetime import timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from dinnerbell.config import Settings
from dinnerbell.db.models import FeedbackRow, MealLogRow, ProposalRow
from tests.conftest import csrf_from, invite, page, sign_in
from tests.support.clock import FakeClock
from tests.support.fake_oidc import FakeProvider
from tests.support.web import add_item, htmx, submit
from tests.test_auth_flow import member, rows
from tests.test_catalog_web import item_row
from tests.test_events_web import ranking_form, sign_in_as, start, tick
from tests.test_history import log

SAM, KIM = "sam@example.com", "kim@example.com"


@pytest.fixture
def household(client: TestClient, provider: FakeProvider, migrated: Settings) -> dict[str, int]:
    """The admin, Sam, and Kim; Siam Garden, a restaurant; and Tacos, a home meal Sam cooks."""
    sign_in(client, provider)
    invite(client, SAM, "Sam", can_cook=True)
    invite(client, KIM, "Kim")
    sam = member(migrated, SAM).id
    add_item(client, "Siam Garden", cuisines="Thai")
    add_item(client, "Tacos", kind="home", cuisines="Mexican", cook_ids=[str(sam)])
    return {
        "admin": member(migrated, "admin@example.com").id,
        "sam": sam,
        "kim": member(migrated, KIM).id,
        "siam": item_row(migrated, "Siam Garden").id,
        "tacos": item_row(migrated, "Tacos").id,
    }


def meal_id(settings: Settings, item_id: int) -> int:
    return next(m.id for m in rows(settings, MealLogRow) if m.item_id == item_id)


def give(client: TestClient, meal: int, **answers: object) -> httpx.Response:
    """Post the form as a browser does: one rating is always checked, "[No answer]" at first."""
    return submit(client, f"/history/meals/{meal}/feedback", {"rating": ""} | answers)


def test_feedback_from_history_and_an_edit_replaces_it(
    client: TestClient, household: dict[str, int], migrated: Settings
) -> None:
    log(client, household["siam"], [household["admin"], household["kim"]])
    siam = meal_id(migrated, household["siam"])
    history = page(client.get("/history"))
    # One button, beside Edit and Delete, not also in the feedback (#177).
    assert history.count(f'href="/history/meals/{siam}/feedback"') == 1 and "How was it?" in history

    form = page(client.get(f"/history/meals/{siam}/feedback"))
    assert 'name="rating"' in form and 'name="place_issues"' in form and 'name="issue_note"' in form
    assert 'name="cook_thanks"' not in form
    # app.css hides the box until Other is checked, unless it holds text (:placeholder-shown).
    assert '<fieldset class="field issues">' in form and 'class="field compact issue-note"' in form
    assert re.search(r'<input type="text" name="issue_note" maxlength="200" placeholder="[^"]+"', form)
    # The five ratings, lowest first, then "[No answer]", which starts checked.
    values = re.findall(r'name="rating" value="([a-z]*)"', form)
    assert values == ["hated", "disliked", "fine", "liked", "loved", ""]
    assert 'name="rating" value="" checked' in form and "<span>[No answer]</span>" in form
    saved = give(client, siam, rating="liked", place_issues=["cold", "late", "bogus"], issue_note=" No forks ")
    assert saved.status_code == 303 and saved.headers["location"] == f"/history?notice=feedback&meal={siam}#meal-{siam}"
    (row,) = rows(migrated, FeedbackRow)
    # Text in "What went wrong?" checks Other, as a note to the cook checks the thank-you.
    assert (row.rating, row.place_issues, row.issue_note, row.mode) == (
        "liked",
        ["cold", "late", "other"],
        "No forks",
        None,
    )
    history = page(client.get("/history?notice=feedback"))
    assert "Thanks for the feedback!" in history
    assert "Your feedback: Liked it. Late, Cold, Other: “No forks”" in history
    assert "Change your feedback" in history and history.count(f'href="/history/meals/{siam}/feedback"') == 1
    form = page(client.get(f"/history/meals/{siam}/feedback"))
    assert 'value="liked" checked' in form and 'value="cold" checked' in form and 'value="other" checked' in form
    assert 'value="No forks"' in form

    assert give(client, siam, rating="fine", place_issues=["other"]).status_code == 303
    (row,) = rows(migrated, FeedbackRow)
    assert (row.rating, row.place_issues, row.issue_note) == ("fine", ["other"], None)
    assert "Your feedback: It was fine. Other." in page(client.get("/history"))
    taken_back = give(client, siam, rating="")
    assert taken_back.headers["location"] == f"/history?notice=no_feedback&meal={siam}#meal-{siam}"
    assert rows(migrated, FeedbackRow) == []


def test_a_post_without_a_rating_is_refused_and_saves_nothing(
    client: TestClient, household: dict[str, int], migrated: Settings
) -> None:
    """The form always posts a rating. A post without one, such as from a form opened before one
    rating that posts "food", is refused, so it can't take back the member's rating."""
    log(client, household["siam"], [household["admin"]])
    siam = meal_id(migrated, household["siam"])
    give(client, siam, rating="liked", issue_note="No forks")
    for stale in ({"food": "fine", "place": "", "place_issues": ["cold"]}, {}):
        refused = submit(client, f"/history/meals/{siam}/feedback", stale)
        assert refused.status_code == 400 and "Request refused" in page(refused)
    (row,) = rows(migrated, FeedbackRow)
    assert (row.rating, row.place_issues, row.issue_note) == ("liked", ["other"], "No forks")


def test_the_form_follows_the_meal_and_the_rules(
    client: TestClient, provider: FakeProvider, household: dict[str, int], migrated: Settings, clock: FakeClock
) -> None:
    log(client, household["tacos"], [household["admin"], household["kim"]])
    tacos = meal_id(migrated, household["tacos"])
    form = page(client.get(f"/history/meals/{tacos}/feedback"))
    # A logged meal has no cook on record, so there's nobody to thank; no place for a home meal.
    assert 'name="rating"' in form and 'name="place_issues"' not in form and 'name="issue_note"' not in form
    assert 'name="cook_thanks"' not in form
    refused = give(client, tacos, rating="loved", issue_note="Cold")
    assert refused.status_code == 400 and "What went wrong is only for restaurants." in page(refused)
    assert 'value="loved" checked' in page(refused)
    too_long = give(client, tacos, issue_note="x" * 201)
    assert too_long.status_code == 400 and "200 characters" in page(too_long)
    assert rows(migrated, FeedbackRow) == []

    sign_in_as(client, provider, SAM)  # Sam didn't eat it
    assert "How was it?" not in page(client.get("/history"))
    denied = client.get(f"/history/meals/{tacos}/feedback")
    assert denied.status_code == 403 and "Only people who ate this meal" in page(denied)
    assert give(client, tacos, rating="hated").status_code == 403
    assert client.get("/history/meals/999/feedback").status_code == 404

    sign_in_as(client, provider, KIM)
    clock.advance(timedelta(days=8))
    closed = client.get(f"/history/meals/{tacos}/feedback")
    assert closed.status_code == 403 and "has closed" in page(closed)
    assert "How was it?" not in page(client.get("/history"))
    assert rows(migrated, FeedbackRow) == []


COUNT = re.compile(
    r"\b\d+\s*(hated|didn|disliked|fine|liked|loved|late|cold|wrong order|other)\b|\u00d7", re.IGNORECASE
)
"""A count of a rating or an issue, which could name the one person who gave it (FR-49)."""


def item_entry(html: str, item_id: int) -> str:
    match = re.search(rf'<li class="item[^"]*" id="item-{item_id}">(.*?)</li>', html, re.S)
    assert match, f"item {item_id} not listed"
    return match.group(1)


def test_the_catalog_shows_the_hint_and_never_who_or_the_other_text(
    client: TestClient, provider: FakeProvider, household: dict[str, int], migrated: Settings
) -> None:
    log(client, household["siam"], [household["admin"], household["kim"]])
    siam = meal_id(migrated, household["siam"])
    sign_in_as(client, provider, KIM)
    issues = ["late", "cold", "wrong_order", "other"]
    give(client, siam, rating="hated", place_issues=issues, issue_note="Soggy Qz8")
    assert "Your feedback: Hated it. Wrong order, Late, Cold, Other: “Soggy Qz8”" in page(client.get("/history"))

    # The admin, looking at an item only Kim rated, sees only the most important issue: one
    # person's rating gives no verdict, and the Other text is never shown.
    client.cookies.clear()
    sign_in(client, provider)
    pages = {
        "list": item_entry(page(client.get("/catalog")), household["siam"]),
        "item": page(client.get(f"/catalog/items/{household['siam']}")),
        "history": page(client.get("/history")),
    }
    for name in ("list", "item"):
        assert '<p class="small item-feedback">A recent wrong order</p>' in pages[name], name
    assert "item-feedback" not in pages["history"]
    for name, html in pages.items():
        assert "hated" not in html.lower() and "Qz8" not in html, name
        assert COUNT.search(html) is None, name

    sign_in_as(client, provider, KIM)
    give(client, siam, rating="loved", place_issues=["cold"])
    client.cookies.clear()
    sign_in(client, provider)
    give(client, siam, rating="liked")  # the admin ate it too: two people, both positive
    entry = item_entry(page(client.get("/catalog")), household["siam"])
    assert "Well liked · recently cold" in entry and COUNT.search(entry) is None
    item = page(client.get(f"/catalog/items/{household['siam']}"))
    assert "Well liked · recently cold" in item and COUNT.search(item) is None


def test_feedback_posts_check_csrf_and_origin(
    client: TestClient, household: dict[str, int], migrated: Settings
) -> None:
    log(client, household["siam"], [household["admin"]])
    siam = meal_id(migrated, household["siam"])
    path = f"/history/meals/{siam}/feedback"
    assert client.post(path, data={"rating": "loved"}).status_code == 403
    assert client.post(path, data={"rating": "loved", "csrf_token": "0" * 64}).status_code == 403
    token = csrf_from(client)
    data = {"rating": "loved", "csrf_token": token}
    foreign = client.post(path, data=data, headers={"Origin": "https://evil.example"})
    assert foreign.status_code == 403
    assert rows(migrated, FeedbackRow) == []


def done_tacos(client: TestClient, provider: FakeProvider, clock: FakeClock, settings: Settings) -> int:
    """Today's dinner, decided on Tacos with Sam cooking, eaten by the admin, Sam, and Kim, and
    then done. Leaves the admin signed in."""
    event_id = start(client)
    submit(client, f"/events/{event_id}/respond", {"status": "in"})
    for email in (SAM, KIM):
        sign_in_as(client, provider, email)
        submit(client, f"/events/{event_id}/respond", {"status": "in"})
    sign_in_as(client, provider, SAM)
    submit(client, f"/events/{event_id}/offer", {"role": "cook", "offered": "1"})
    clock.advance(timedelta(minutes=90))
    tick(client, clock)
    client.cookies.clear()
    sign_in(client, provider)
    tacos = item_row(settings, "Tacos").id
    htmx(client, f"/events/{event_id}/proposals", {"mode": "cook", "item_id": str(tacos)})  # unless ranked already
    (proposal,) = [p.id for p in rows(settings, ProposalRow) if p.item_id == tacos and p.mode == "cook"]
    assert htmx(client, f"/events/{event_id}/proposals/{proposal}/lock", {}).status_code == 200
    clock.advance(timedelta(hours=8))
    tick(client, clock)
    assert "Done" in client.get(f"/events/{event_id}").text
    return event_id


def test_the_event_page_takes_feedback_and_only_the_cook_sees_notes(
    client: TestClient, provider: FakeProvider, household: dict[str, int], migrated: Settings, clock: FakeClock
) -> None:
    event_id = done_tacos(client, provider, clock, migrated)
    tacos = meal_id(migrated, household["tacos"])

    sign_in_as(client, provider, KIM)
    event = page(client.get(f"/events/{event_id}"))
    assert f'href="/history/meals/{tacos}/feedback?from=event"' in event
    form = page(client.get(f"/history/meals/{tacos}/feedback?from=event"))
    assert "Thanks, Sam!" in form and "only Sam sees it" in form and 'href="/events/' in form
    saved = give(client, tacos, rating="hated", cook_thanks="1", cook_note="Thanks for trying!", **{"from": "event"})
    assert saved.headers["location"] == f"/events/{event_id}?notice=feedback#feedback"
    event = page(client.get(f"/events/{event_id}"))
    assert "Your feedback: Hated it. You said thanks: “Thanks for trying!”" in event

    # Sam, the cook, sees who thanked him and the note, but never anyone's rating.
    sign_in_as(client, provider, SAM)
    for path in (f"/events/{event_id}", "/history"):
        seen = page(client.get(path))
        assert "Thanks to you from Kim." in seen and "<q>Thanks for trying!</q>" in seen, path
        assert "hated" not in seen.lower(), path
    assert "How was it?" in page(client.get("/history"))  # Sam ate too, and can rate the meal

    # The admin sees only the thank-you count, and nothing about Kim's answers.
    client.cookies.clear()
    sign_in(client, provider)
    for path in (f"/events/{event_id}", "/history"):
        seen = page(client.get(path))
        assert "1 thank-you for Sam." in seen, path
        assert "Thanks for trying" not in seen and "hated" not in seen.lower(), path
    # Kim hated it, but one person's rating gives no hint, so no line.
    for path in ("/catalog", f"/catalog/items/{household['tacos']}"):
        assert "item-feedback" not in page(client.get(path)), path
    # The catalog file never carries feedback.
    exported = client.get("/catalog/export.yaml").text
    assert "hated" not in exported and "Thanks for trying" not in exported and "feedback" not in exported


THANKS = "Thanks for the feedback!"
NOTHING = "Got it: no feedback from you on that meal."


def test_saving_says_thanks_on_the_page_it_returns_to(
    client: TestClient, provider: FakeProvider, household: dict[str, int], migrated: Settings, clock: FakeClock
) -> None:
    """#489: the call's page, where the push leads, and Today say it, as History does, beside the
    meal it's about. Neither says it on a plain visit, or anything the address makes up."""
    event_id = done_tacos(client, provider, clock, migrated)
    tacos = meal_id(migrated, household["tacos"])
    sign_in_as(client, provider, KIM)

    for answers, said in (({"rating": "liked"}, THANKS), ({"rating": ""}, NOTHING)):
        saved = give(client, tacos, **answers, **{"from": "event"})
        event = page(client.get(saved.headers["location"]))
        start_at = event.index('id="feedback"')
        section = event[start_at : event.index("</section>", start_at)]
        assert f'<p class="alert ok" role="status">{said}</p>' in section and event.count(said) == 1

        saved = give(client, tacos, **answers, **{"from": "today"})
        assert saved.headers["location"].endswith(f"&call={event_id}#feedback-notice")
        today = page(client.get(saved.headers["location"]))
        notice = f'<p class="alert ok" id="feedback-notice" role="status">{said}</p>'
        assert today.count(said) == 1 and today.index(notice) < today.index(f'id="event-{event_id}"')

    for path in (
        f"/events/{event_id}",
        f"/events/{event_id}?notice=made-up",
        "/",
        f"/?notice=made-up&call={event_id}",
    ):
        shown = client.get(path)
        assert shown.status_code == 200, path
        assert THANKS not in page(shown) and "made-up" not in page(shown), path

    # Saved after midnight, or for a call Today doesn't list: at the top, once.
    for call in ("", "&call=999", "&call=x", f"&call={'9' * 30}"):
        today = page(client.get(f"/?notice=feedback{call}"))
        assert today.count(THANKS) == 1 and today.index(THANKS) < today.index(f'id="event-{event_id}"'), call
    clock.advance(timedelta(hours=12))
    today = page(client.get(f"/?notice=feedback&call={event_id}"))
    assert today.count(THANKS) == 1 and f'id="event-{event_id}"' not in today


def test_log_a_meal_gives_its_buttons_their_own_row_on_a_phone(client: TestClient, household: dict[str, int]) -> None:
    """#490: not the catalog's grid, whose second column is a third of the row."""
    shown = page(client.get("/history"))
    assert '<div class="day-and-meal">' in shown and "new-tags" not in shown
    assert ".day-and-meal { display: flex; flex-wrap: wrap;" in client.get("/static/app.css").text


def test_the_feedback_push_link_names_the_meal_and_item(
    client: TestClient, provider: FakeProvider, household: dict[str, int], migrated: Settings, clock: FakeClock
) -> None:
    """The reminder opens the event page (#476): its feedback section says what is being rated."""
    event_id = done_tacos(client, provider, clock, migrated)
    sign_in_as(client, provider, KIM)
    event = page(client.get(f"/events/{event_id}"))
    start_at = event.index('id="feedback"')
    section = event[start_at : event.index("</section>", start_at)]
    assert "Dinner" in section and "<strong>Tacos</strong>" in section and "Cook" in section
    assert "/feedback?from=event" in section


def test_a_done_offers_feedback_section_names_the_item_and_way(
    client: TestClient, provider: FakeProvider, household: dict[str, int], migrated: Settings, clock: FakeClock
) -> None:
    siam = household["siam"]
    day = clock.now.astimezone(ZoneInfo("America/Chicago")).date().isoformat()
    form = {"slot": "dinner", "day": day, "mode": "pickup", "at": "18:00", "capacity": "2", "item_id": str(siam)}
    made = submit(client, "/offers", form)
    assert made.status_code == 303
    offer_id = int(made.headers["location"].rsplit("/", 1)[1])
    sign_in_as(client, provider, KIM)
    htmx(client, f"/events/{offer_id}/join", {"guests": "0", "run": "1", "from": "event"})
    clock.advance(timedelta(hours=10))
    tick(client, clock)
    event = page(client.get(f"/events/{offer_id}"))
    start_at = event.index('id="feedback"')
    section = event[start_at : event.index("</section>", start_at)]
    assert "<strong>Siam Garden</strong> · Pickup" in section


def pref_row(html: str, item_id: int) -> str:
    match = re.search(rf'<li class="pref" id="pref-item-{item_id}">(.*?)</li>', html, re.S)
    assert match, f"no preference row for item {item_id}"
    return match.group(1)


def test_preferences_show_what_your_own_ratings_make_your_score(
    client: TestClient, provider: FakeProvider, household: dict[str, int], migrated: Settings, clock: FakeClock
) -> None:
    """FR-55: the member sees the score their ratings imply, and so does an admin on that
    member's Preferences, as the form says (#519). Nobody else does. A score they set
    afterward replaces their earlier ratings; a rating after that counts again."""
    log(client, household["siam"], [household["admin"], household["kim"]])
    siam = meal_id(migrated, household["siam"])
    sign_in_as(client, provider, KIM)
    give(client, siam, rating="loved")
    assert "From your ratings: about +1" in pref_row(page(client.get("/preferences")), household["siam"])

    client.cookies.clear()
    sign_in(client, provider)  # the admin ate it too, but hasn't rated it
    assert "rating-note" not in page(client.get("/preferences"))
    theirs = page(client.get(f"/admin/members/{household['kim']}/preferences"))
    assert "From your ratings: about +1" in pref_row(theirs, household["siam"]) and "Loved it" not in theirs

    sign_in_as(client, provider, KIM)
    form = page(client.get(f"/history/meals/{siam}/feedback"))
    assert "Other members don't see your rating or what went wrong" in form
    assert "your own score for it, which admins can see in your Preferences" in form
    assert "Only you see your rating" not in form
    clock.advance(timedelta(minutes=1))
    saved = htmx(client, "/preferences/stance", {"target": f"item:{household['siam']}", "level": "2"})
    assert saved.status_code == 200 and "rating-note" not in saved.text
    assert "rating-note" not in pref_row(page(client.get("/preferences")), household["siam"])
    clock.advance(timedelta(minutes=1))
    give(client, siam, rating="hated")  # +2, then three-quarters of the way to -2
    assert "With your ratings: about +0.5" in pref_row(page(client.get("/preferences")), household["siam"])

    clock.advance(timedelta(minutes=1))  # setting it back to 0 deletes the stance, but still wins
    htmx(client, "/preferences/stance", {"target": f"item:{household['siam']}", "level": "0"})
    assert "rating-note" not in pref_row(page(client.get("/preferences")), household["siam"])

    client.cookies.clear()
    sign_in(client, provider)  # Feedback 0: ratings move no score, so the page says nothing
    submit(client, "/admin/schedule", ranking_form(feedback="0"))
    sign_in_as(client, provider, KIM)
    clock.advance(timedelta(minutes=1))
    give(client, siam, rating="loved")
    assert "rating-note" not in page(client.get("/preferences"))


def test_the_preferences_page_turns_the_reminder_on(
    client: TestClient, household: dict[str, int], migrated: Settings
) -> None:
    prefs = page(client.get("/preferences"))
    assert 'Remind me "How was it?"' in prefs and "Muting direct messages" not in prefs
    submit(client, "/preferences/settings", {"reminders_form": "2", "send_reminders": "on", "feedback_reminder": "on"})
    assert member(migrated, "admin@example.com").feedback_reminder
