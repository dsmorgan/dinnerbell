# SPDX-License-Identifier: AGPL-3.0-or-later
"""Preferences and a guest's page save each setting as it's changed: one change at a time, so
nothing is saved back as an old page showed it. Without scripts, each form keeps its button.
These check what the server renders and answers; ``test_autosave_page`` runs app.js on it."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from dinnerbell.config import Settings
from dinnerbell.db.models import AuditRow, EventRow, MemberRow, OutboxRow, TagRow
from dinnerbell.domain.members import SLACK_LESS_CHOICE
from dinnerbell.services.taps import REMEMBERED, Tap, TapOrder
from dinnerbell.web import autosave
from tests.conftest import ADMIN_EMAIL, BASE_URL, csrf_from, invite, page, sign_in
from tests.support.clock import FakeClock
from tests.support.fake_oidc import FakeProvider
from tests.support.web import add_item, htmx, submit
from tests.test_auth_flow import member, rows
from tests.test_events_web import admin, start, tick, to_voting  # noqa: F401  (fixture)
from tests.test_theme import backgrounds

YOU = ("can_cook", "can_pickup", "can_order", "send_reminders", "feedback_reminder")


def tap(client: TestClient, path: str, name: str, on: bool) -> httpx.Response:
    """What app.js posts for one box of the You form."""
    return htmx(client, path, {"changed": name} | ({name: "on"} if on else {}))


def tap_need(client: TestClient, path: str, tag: int, on: bool) -> httpx.Response:
    return htmx(client, path, {"changed": str(tag)} | ({"needs": str(tag)} if on else {}))


def needs(client: TestClient, settings: Settings, *names: str) -> list[int]:
    for name in names:
        submit(client, "/catalog/tags", {"kind": "dietary", "name": name})
    ids = {t.name: t.id for t in rows(settings, TagRow)}
    return [ids[name] for name in names]


def actions(settings: Settings, *wanted: str) -> list[tuple[int | None, str, Any]]:
    return [(a.actor_member_id, a.target, a.payload) for a in rows(settings, AuditRow) if a.action in wanted]


@pytest.fixture
def sam(client: TestClient, provider: FakeProvider, migrated: Settings) -> int:
    """Sam, a member the signed-in admin edits."""
    sign_in(client, provider)
    invite(client, "sam@example.com", "Sam")
    return member(migrated, "sam@example.com").id


# You: I can usually, and Reminders -----------------------------------------------------------


@pytest.mark.parametrize("name", YOU)
def test_each_box_saves_alone(client: TestClient, provider: FakeProvider, migrated: Settings, name: str) -> None:
    """Only the box that changed is read, whatever else is posted or stored."""
    sign_in(client, provider)
    stored = {"can_cook": False, "can_pickup": False, "can_order": False, "send_reminders": True}
    stored["feedback_reminder"] = False

    def now() -> dict[str, bool]:
        me = member(migrated, ADMIN_EMAIL)
        return {n: not me.mute_dm_reminders if n == "send_reminders" else getattr(me, n) for n in YOU}

    assert now() == stored
    for on in (not stored[name], stored[name]):
        response = tap(client, "/preferences/settings", name, on)
        stored[name] = on
        assert response.status_code == 200 and now() == stored
        assert response.json() == {"text": "Saved", "undo": False, "checked": [f"{n}=on" for n in YOU if stored[n]]}


def test_a_page_left_open_never_saves_back_what_it_shows(
    client: TestClient, provider: FakeProvider, migrated: Settings
) -> None:
    """Another tab turned Pick up on and reminders off. A tap on Cook here leaves both, and the
    answer shows them."""
    sign_in(client, provider)
    submit(client, "/preferences/settings", {"can_pickup": "on", "reminders_form": "2"})
    stale = {"changed": "can_cook", "can_cook": "on", "send_reminders": "on", "reminders_form": "2"}
    response = htmx(client, "/preferences/settings", stale)
    assert response.json()["checked"] == ["can_cook=on", "can_pickup=on"]
    me = member(migrated, ADMIN_EMAIL)
    assert (me.can_cook, me.can_pickup, me.mute_dm_reminders) == (True, True, True)


def test_how_was_it_keeps_its_value_while_reminders_are_off(
    client: TestClient, provider: FakeProvider, migrated: Settings
) -> None:
    """#322: a keyboard can still reach the dimmed box, so the server refuses, and the page puts
    it back as stored."""
    sign_in(client, provider)
    tap(client, "/preferences/settings", "feedback_reminder", True)
    assert tap(client, "/preferences/settings", "send_reminders", False).json()["checked"] == ["feedback_reminder=on"]
    response = tap(client, "/preferences/settings", "feedback_reminder", False)
    assert response.status_code == 409
    assert response.json() == {
        "text": 'Not saved. Turn on "Send me reminders" first.',
        "undo": False,
        "checked": ["feedback_reminder=on"],
    }
    assert member(migrated, ADMIN_EMAIL).feedback_reminder
    tap(client, "/preferences/settings", "send_reminders", True)
    assert tap(client, "/preferences/settings", "feedback_reminder", False).status_code == 200


def test_an_unknown_setting_is_refused(client: TestClient, provider: FakeProvider, migrated: Settings) -> None:
    sign_in(client, provider)
    for changed in ("role", "active", "mute_dm_reminders", "x" * 21):
        response = htmx(client, "/preferences/settings", {"changed": changed, changed: "on"})
        assert response.status_code in (400, 422), changed
    assert htmx(client, "/me", {"changed": "soon", "needs": "soon"}).status_code == 400
    assert not member(migrated, ADMIN_EMAIL).mute_dm_reminders


# Dietary needs -------------------------------------------------------------------------------


def test_a_need_says_what_changed_and_offers_undo(
    client: TestClient, provider: FakeProvider, migrated: Settings
) -> None:
    """Undo is the opposite tap. Each change of a need keeps the others as stored, even ones this
    page doesn't show, and writes one audit row; a need that's already so writes none."""
    sign_in(client, provider)
    nuts, veg, dairy = needs(client, migrated, "nut-free", "vegetarian", "dairy-free")
    added = tap_need(client, "/me", nuts, True)
    assert added.json() == {"text": "Saved. Added nut-free.", "undo": True, "checked": [f"needs={nuts}"]}
    submit(client, "/me", {"needs": [str(nuts), str(veg)]})  # another tab
    stale = htmx(client, "/me", {"changed": str(dairy), "needs": [str(nuts), str(dairy)]})
    assert stale.json()["checked"] == [f"needs={t}" for t in sorted((nuts, veg, dairy))]
    before = len(actions(migrated, "guest.needs_updated"))
    removed = tap_need(client, "/me", nuts, False)
    assert removed.json()["text"] == "Saved. Removed nut-free."
    already = tap_need(client, "/me", nuts, False)  # off already, so there's nothing to undo
    assert already.json() == {"text": "Saved", "undo": False, "checked": [f"needs={t}" for t in sorted((veg, dairy))]}
    assert member(migrated, ADMIN_EMAIL).dietary_needs == sorted((veg, dairy))
    tap_need(client, "/me", nuts, True)  # Undo
    assert member(migrated, ADMIN_EMAIL).dietary_needs == sorted((nuts, veg, dairy))
    assert len(actions(migrated, "guest.needs_updated")) == before + 2


def test_a_need_that_cant_be_saved_says_why_and_what_is_stored(
    client: TestClient, provider: FakeProvider, migrated: Settings
) -> None:
    sign_in(client, provider)
    tags = needs(client, migrated, "a-free", "b-free", "c-free", "d-free", "e-free", "f-free")
    for tag in tags[:5]:
        assert tap_need(client, "/me", tag, True).status_code == 200
    sixth = tap_need(client, "/me", tags[5], True)
    assert sixth.status_code == 409 and sixth.json()["text"] == "Not saved. Pick up to 5 dietary needs."
    assert sixth.json()["checked"] == [f"needs={t}" for t in sorted(tags[:5])] and not sixth.json()["undo"]
    gone = tap_need(client, "/me", 99999, True)  # with five on already, the limit is what it hits
    assert gone.status_code == 409 and gone.json()["text"] == "Not saved. Pick up to 5 dietary needs."
    tap_need(client, "/me", tags[4], False)
    gone = tap_need(client, "/me", 99999, True)  # not a dietary tag
    assert gone.status_code == 409 and gone.json()["text"].startswith("Not saved. Dietary needs must be dietary tags.")
    tap_need(client, "/me", tags[4], True)
    assert member(migrated, ADMIN_EMAIL).dietary_needs == sorted(tags[:5])


def test_a_need_is_refused_while_a_call_votes(
    admin: TestClient,  # noqa: F811
    clock: FakeClock,
    migrated: Settings,
) -> None:
    (veg,) = needs(admin, migrated, "vegetarian")
    to_voting(admin, clock, start(admin))
    response = tap_need(admin, "/me", veg, True)
    assert response.status_code == 409 and response.json()["checked"] == []
    assert response.json()["text"] == (
        "Not saved. Needs can't change while a call you're in is voting, so vegetarian is still off. The proposals "
        "might not fit it, so tell whoever's deciding the meal, and try again once it's decided."
    )
    assert member(migrated, ADMIN_EMAIL).dietary_needs == []


def test_the_log_never_says_what_someone_needs(
    admin: TestClient,  # noqa: F811
    clock: FakeClock,
    migrated: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The refusal names the need, on each way to change one. The log has a fixed sentence, and no
    page ID."""
    (veg,) = needs(admin, migrated, "vegetarian")
    to_voting(admin, clock, start(admin))
    caplog.clear()
    with caplog.at_level("DEBUG"):
        assert "vegetarian" in numbered(admin, "/me", veg, True, 1).json()["text"]
        assert "vegetarian is still off" in page(submit(admin, "/me", {"needs": [str(veg)]}))
    refused = [vars(r) for r in caplog.records if r.getMessage() == "refused"]
    assert [(r["reason"], r["refusal"]) for r in refused] == [("voting_needs", "Needs can't change during a vote.")] * 2
    logged = " ".join(str(vars(r)) for r in caplog.records)
    assert "vegetarian" not in logged and PAGE not in logged


# The order of taps ---------------------------------------------------------------------------


PAGE = "0123456789abcdef" * 2


def numbered(
    client: TestClient, path: str, tag: int, on: bool, number: int | str, page_id: str = PAGE
) -> httpx.Response:
    """A tap on a need as app.js numbers it."""
    data = {"changed": str(tag), "page": page_id, "tap": str(number)}
    return htmx(client, path, data | ({"needs": str(tag)} if on else {}))


def test_an_older_tap_from_the_same_page_is_left_out(
    client: TestClient, provider: FakeProvider, migrated: Settings, sam: int
) -> None:
    """On your own page and an admin's, which take turns here on the same need of two people."""
    nuts, veg = needs(client, migrated, "nut-free", "vegetarian")
    theirs = f"/admin/members/{sam}/preferences/needs"
    for path, email in (("/me", ADMIN_EMAIL), (theirs, "sam@example.com")):
        assert numbered(client, path, nuts, True, 2).json()["undo"]
        rows_before = len(rows(migrated, AuditRow))
        late = numbered(client, path, nuts, False, 1)
        assert late.status_code == 200
        assert late.json() == {"text": "Saved", "undo": False, "checked": [f"needs={nuts}"]}  # as stored
        assert member(migrated, email).dietary_needs == [nuts] and len(rows(migrated, AuditRow)) == rows_before
        # Only the same page's taps on the same need are in order with each other.
        assert numbered(client, path, veg, True, 1).json()["undo"]
        assert numbered(client, path, nuts, False, 1, "f" * 32).json()["undo"]
        assert numbered(client, path, nuts, False, 1).json()["text"] == "Saved"  # each page is remembered
        assert numbered(client, path, nuts, True, 3).json()["undo"]
        assert member(migrated, email).dietary_needs == sorted((nuts, veg))


def test_the_same_tap_twice_counts_once(client: TestClient, provider: FakeProvider, migrated: Settings) -> None:
    sign_in(client, provider)
    (nuts,) = needs(client, migrated, "nut-free")
    first = numbered(client, "/me", nuts, True, 1)
    assert numbered(client, "/me", nuts, True, 1).json() == first.json()  # with its Undo
    tap_need(client, "/me", nuts, False)  # on another page
    again = numbered(client, "/me", nuts, True, 1).json()
    assert again == {"text": "Saved, but changed on another page since.", "undo": False, "checked": []}
    assert member(migrated, ADMIN_EMAIL).dietary_needs == []
    assert len(actions(migrated, "guest.needs_updated")) == 2


def test_a_refused_tap_can_come_again_and_still_beats_an_older_one(
    client: TestClient, provider: FakeProvider, migrated: Settings
) -> None:
    sign_in(client, provider)
    *five, sixth = needs(client, migrated, "a-free", "b-free", "c-free", "d-free", "e-free", "f-free")
    for tag in five:
        tap_need(client, "/me", tag, True)
    assert numbered(client, "/me", sixth, True, 2).status_code == 409
    tap_need(client, "/me", five[0], False)
    assert numbered(client, "/me", sixth, True, 1).json()["text"] == "Saved"  # left out
    assert sixth not in member(migrated, ADMIN_EMAIL).dietary_needs
    assert numbered(client, "/me", sixth, True, 2).json()["undo"]


def test_a_page_id_and_number_are_checked(client: TestClient, provider: FakeProvider, migrated: Settings) -> None:
    sign_in(client, provider)
    (nuts,) = needs(client, migrated, "nut-free")
    for page_id, number in (
        ("", 1),  # one without the other
        (PAGE, 0),
        (PAGE, ""),
        (PAGE, -1),
        (PAGE, "soon"),
        (PAGE, 10**9),
        (PAGE[1:], 1),
        (PAGE + "0", 1),
        (PAGE.upper(), 1),
        ("<" * 32, 1),
    ):
        assert numbered(client, "/me", nuts, True, number, page_id).status_code == 400, (page_id, number)
    assert member(migrated, ADMIN_EMAIL).dietary_needs == []
    assert tap_need(client, "/me", nuts, True).json()["undo"]  # neither, as from a page before this


def test_remembered_taps_are_bounded_in_number_and_age() -> None:
    order, now = TapOrder(most=3), datetime(2026, 10, 22, 17, tzinfo=UTC)

    def arrive(page_id: str, number: int) -> int:
        """The latest number seen, which is another's if this one was overtaken."""
        return Tap(order, page_id, number).arrive(1, 1, now).number

    assert [arrive(p, 5) for p in "abc"] == [5, 5, 5]
    assert arrive("a", 4) == 5  # so "a" is the latest, and "b" goes first
    arrive("d", 1)
    assert len(order) == 3 and arrive("a", 3) == 5
    assert arrive("b", 4) == 4  # forgotten
    now += REMEMBERED - timedelta(seconds=1)
    assert arrive("a", 3) == 5
    now += timedelta(seconds=1)
    assert arrive("e", 1) == 1 and len(order) == 2  # "a", which came a second ago, and "e"


# Reach me in, fun mode, and light or dark ------------------------------------------------------


def test_single_choices_answer_with_what_is_stored(
    client: TestClient, provider: FakeProvider, migrated: Settings
) -> None:
    sign_in(client, provider)
    assert htmx(client, "/me/color-mode", {"changed": "mode", "mode": "dark"}).json() == {
        "text": "Saved",
        "undo": False,
        "checked": ["mode=dark"],
    }
    # The den's files load with a page, so this page stays as it is, and says so.
    off = htmx(client, "/me/fun", {"changed": "fun"}).json()
    assert off == {"text": "Saved. Your next page shows the change.", "undo": False, "checked": []}
    assert htmx(client, "/me/fun", {"changed": "fun", "fun": "on"}).json()["checked"] == ["fun=on"]
    me = member(migrated, ADMIN_EMAIL)
    assert (me.color_mode, me.fun_mode) == ("dark", True)
    assert htmx(client, "/me/color-mode", {"mode": "blue"}).status_code == 400
    # Reach me in: only while the web app is on, and only a choice the member has.
    assert htmx(client, "/preferences/notify", {"via": "web"}).status_code == 404
    submit(client, "/admin/web-app", {"on": "on"})
    refused = htmx(client, "/preferences/notify", {"via": "slack"})  # no Slack account linked
    assert refused.status_code == 409 and refused.json()["checked"] == ["via=web"]
    assert refused.json()["text"] == f"Not saved. {SLACK_LESS_CHOICE}"
    unknown = htmx(client, "/preferences/notify", {"via": "fax"})
    assert unknown.status_code == 409 and unknown.json()["text"] == "Not saved. Choose Slack, Web app, or Both."


def test_a_refusal_never_sends_an_exceptions_own_text() -> None:
    known = json.loads(bytes(autosave.refused([], ValueError("Pick one."), "Pick two.", "Pick one.").body))
    assert known["text"] == "Not saved. Pick one."
    other = json.loads(bytes(autosave.refused([], ValueError("row 7 of members"), "Pick one.").body))
    assert other["text"] == "Not saved. Reload the page and try again."


def test_reach_me_in_saves(client: TestClient, provider: FakeProvider, migrated: Settings) -> None:
    sign_in(client, provider)
    submit(client, "/admin/web-app", {"on": "on"})
    me = member(migrated, ADMIN_EMAIL).id
    submit(client, f"/admin/members/{me}/slack", {"slack_user_id": "U0ADMIN1"})
    for via in ("web", "slack", "both"):
        assert htmx(client, "/preferences/notify", {"via": via}).json()["checked"] == [f"via={via}"]
        assert member(migrated, ADMIN_EMAIL).notify_via == via


# An admin's view of a member, and a guest's page ---------------------------------------------


def test_an_admins_taps_are_audited_and_change_only_the_member(
    client: TestClient, migrated: Settings, sam: int
) -> None:
    (veg,) = needs(client, migrated, "vegetarian")
    base, me = f"/admin/members/{sam}/preferences", member(migrated, ADMIN_EMAIL).id
    sent = len(rows(migrated, OutboxRow))
    for first in (True, False):  # the second round changes only reminders, back off
        assert tap(client, f"{base}/settings", "can_order", True).json()["checked"] == [
            "can_order=on",
            "send_reminders=on",
        ]
        assert tap(client, f"{base}/settings", "send_reminders", False).status_code == 200
        added = tap_need(client, f"{base}/needs", veg, True).json()  # the second time, it's on already
        assert (added["text"], added["undo"]) == (("Saved. Added vegetarian.", True) if first else ("Saved", False))
        assert htmx(client, f"{base}/fun", {"changed": "fun"}).json()["text"] == "Saved"
        assert htmx(client, f"{base}/color-mode", {"mode": "dark"}).json()["checked"] == ["mode=dark"]
        if first:
            tap(client, f"{base}/settings", "send_reminders", True)
    wanted = ("member.settings_updated", "member.needs_updated", "member.fun_mode_set", "member.color_mode_set")
    target = f"member:{sam}"
    assert actions(migrated, *wanted) == [
        (me, target, {"can_order": True}),
        (me, target, {"mute_dm_reminders": True}),
        (me, target, {"dietary_needs": [veg]}),
        (me, target, {"from": True, "to": False}),
        (me, target, {"from": "auto", "to": "dark"}),
        (me, target, {"mute_dm_reminders": False}),
        (me, target, {"mute_dm_reminders": True}),
    ]
    assert len(rows(migrated, OutboxRow)) == sent  # nobody is messaged
    mine = member(migrated, ADMIN_EMAIL)
    assert (mine.can_order, mine.dietary_needs, mine.fun_mode, mine.color_mode) == (False, [], True, "auto")


def test_taps_need_csrf_and_an_admin_for_someone_else(
    client: TestClient, provider: FakeProvider, migrated: Settings, sam: int
) -> None:
    (veg,) = needs(client, migrated, "vegetarian")
    other = TestClient(client.app, base_url=BASE_URL, headers={"Origin": BASE_URL}, follow_redirects=False)
    sign_in(other, provider, claims={"sub": "subject-sam", "email": "sam@example.com"})
    me = member(migrated, ADMIN_EMAIL).id
    assert tap(other, f"/admin/members/{me}/preferences/settings", "can_cook", True).status_code == 403
    assert tap_need(other, f"/admin/members/{me}/preferences/needs", veg, True).status_code == 403
    for path, data in (
        ("/preferences/settings", {"changed": "can_cook", "can_cook": "on"}),
        ("/me", {"changed": str(veg), "needs": str(veg)}),
        (f"/admin/members/{sam}/preferences/settings", {"changed": "can_cook", "can_cook": "on"}),
    ):
        assert client.post(path, data=data, headers={"HX-Request": "true"}).status_code == 403, path
    assert not any(m.can_cook or m.dietary_needs for m in rows(migrated, MemberRow))
    token = csrf_from(client)
    client.cookies.clear()
    headers = {"HX-Request": "true", "X-CSRF-Token": token}
    assert client.post("/me", data={"changed": str(veg)}, headers=headers).status_code == 401  # signed out


# What the pages carry ------------------------------------------------------------------------


def forms(html: str) -> dict[str, str]:
    """Each form that saves as it's changed, by where it posts."""
    found = re.findall(r'(<form method="post" action="([^"]+)"[^>]*\bdata-autosave\b.*?</form>)', html, re.S)
    return {action: form for form, action in found}


def test_every_setting_saves_itself_and_keeps_a_button_without_scripts(
    client: TestClient, migrated: Settings, sam: int
) -> None:
    needs(client, migrated, "vegetarian")
    submit(client, "/admin/web-app", {"on": "on"})
    for who in (sam, member(migrated, ADMIN_EMAIL).id):
        submit(client, f"/admin/members/{who}/slack", {"slack_user_id": f"U0MEMBER{who}"})
    base = f"/admin/members/{sam}/preferences"
    own = ["/preferences/notify", "/me/fun", "/me/color-mode", "/me", "/preferences/settings"]
    theirs = [f"{base}/notify", f"{base}/fun", f"{base}/color-mode", f"{base}/needs", f"{base}/settings"]
    for path, actions_ in (("/preferences", own), (base, theirs)):
        html = client.get(path).text
        # The line names the one card with a button of its own (#447).
        assert html.count("Each change saves as you make it, except away days, which have their own button.") == 1
        found = forms(html)
        assert list(found) == actions_
        for action, form in found.items():
            assert 'autocomplete="off"' in form, action  # Back never brings back an old state
            assert form.count("data-save-note") == (2 if action.endswith("/settings") else 1), action
            button = re.findall(r"<noscript><button type=\"submit\".*?</button></noscript>", form, re.S)
            assert len(button) == 1 and form.count("<button") == 1, action
        away = html.split('id="away"', 1)[1].split("</section>", 1)[0]
        assert "data-autosave" not in away and "<noscript>" not in away and "Save away days" in away
        # Light or dark changes the page it's chosen on, never an admin's for someone else.
        assert ("data-page-mode" in html) is (path == "/preferences")


def test_app_js_never_posts_the_whole_form_and_knows_the_pages_colors(client: TestClient) -> None:
    script = re.sub(r"\s+", " ", client.get("/static/app.js").text)
    assert "new FormData(form)" not in script[script.index("function saverOf") :]
    assert "if (form.matches(AUTOSAVE)) {" in script  # Enter on a box would post it
    bg = backgrounds()
    assert f'var BAR_COLORS = {{ light: "{bg["light"]}", dark: "{bg["dark"]}" }};' in script


def test_the_note_keeps_its_space_and_goes_without_scripts(client: TestClient) -> None:
    css = client.get("/static/app.css").text
    assert re.search(r"\.save-note \{[^}]*min-height: 1\.5rem;", css)
    assert "@media (scripting: none) {\n  .save-rule, .save-note { display: none; }" in css


def test_saving_without_scripts_still_posts_the_form(
    client: TestClient, provider: FakeProvider, migrated: Settings
) -> None:
    sign_in(client, provider)
    (veg,) = needs(client, migrated, "vegetarian")
    saved = submit(client, "/preferences/settings", {"can_cook": "on", "reminders_form": "2", "send_reminders": "on"})
    assert (saved.status_code, saved.headers["location"]) == (303, "/preferences?notice=settings")
    assert submit(client, "/me", {"needs": [str(veg)]}).headers["location"] == "/preferences?notice=settings"
    assert "Settings saved." in page(client.get("/preferences?notice=settings"))
    me = member(migrated, ADMIN_EMAIL)
    assert (me.can_cook, me.dietary_needs) == (True, [veg])


def test_order_in_preferences_neither_closes_answers_nor_delays_the_close(
    admin: TestClient,  # noqa: F811
    clock: FakeClock,
    migrated: Settings,
) -> None:
    """FR-56: everyone has answered and nobody has offered. Turning on Order isn't an offer on an
    open call, so answers stay open. Once there's an offer, they close 10 minutes after it,
    whatever is tapped in Preferences meanwhile."""

    def state() -> str:
        return next(e.state for e in rows(migrated, EventRow) if e.id == event_id)

    add_item(admin, "Taco Place", modes=["delivery"])
    add_item(admin, "Pho Place", modes=["delivery"])
    event_id = start(admin)
    submit(admin, f"/events/{event_id}/respond", {"status": "in"})
    submit(admin, f"/events/{event_id}/guests", {"name": "Jo", "run": "1"})
    tap(admin, "/preferences/settings", "can_order", True)
    for _ in range(2):
        clock.advance(timedelta(minutes=10))
        tick(admin, clock)
        assert state() == "collecting"
    submit(admin, f"/events/{event_id}/offer", {"role": "order", "offered": "1"})
    clock.advance(timedelta(minutes=9))
    tap(admin, "/preferences/settings", "can_order", False)
    tap(admin, "/preferences/settings", "can_order", True)
    tick(admin, clock)
    assert state() == "collecting"
    clock.advance(timedelta(minutes=1))
    tick(admin, clock)
    assert state() == "voting"
