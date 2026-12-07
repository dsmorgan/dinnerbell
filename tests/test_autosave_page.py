# SPDX-License-Identifier: AGPL-3.0-or-later
"""What a page does with settings that save as they're changed: ``app.js`` itself, run on the page
the app drew, with its requests going to the app (``tests.support.browser``)."""

from __future__ import annotations

from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

from dinnerbell.config import Settings
from tests.conftest import ADMIN_EMAIL, invite, sign_in
from tests.support.browser import Browser, needs_node
from tests.support.clock import FakeClock
from tests.support.fake_oidc import FakeProvider
from tests.support.web import add_item, submit
from tests.test_auth_flow import member
from tests.test_autosave import needs, tap, tap_need
from tests.test_events_web import admin, start, tick, to_voting  # noqa: F401  (fixture)

pytestmark = needs_node
AGAIN = "No answer yet. Trying again…"
CHECKING = "No answer yet. Checking what's saved…"
NOT_YET = "Not saved yet. Try again."
UNSURE = "This might not have saved."
UNSURE_BANNER = "This might not have saved. Check your connection, then reload the page to see."
STILL_OFF = (
    "Not saved. Needs can't change while a call you're in is voting, so {} is still off. The proposals might not fit "
    "it, so tell whoever's deciding the meal, and try again once it's decided."
)
STILL_ON = (
    "Not saved. Needs can't change while a call you're in is voting, so {} is still on. Try again once it's decided."
)


def shown(page: Browser) -> list[int]:
    """The needs the page shows as on."""
    return sorted(int(c.removeprefix("needs=")) for c in page.on if c.startswith("needs="))


def stored(settings: Settings) -> list[int]:
    return sorted(member(settings, ADMIN_EMAIL).dietary_needs)


@pytest.fixture
def tags(client: TestClient, provider: FakeProvider, migrated: Settings) -> list[int]:
    """Six needs. The admin, who's signed in, has the first two."""
    sign_in(client, provider)
    ids = needs(client, migrated, "a-free", "b-free", "c-free", "d-free", "e-free", "f-free")
    for tag in ids[:2]:
        tap_need(client, "/me", tag, True)
    return ids


# A tap, Undo, and the queue --------------------------------------------------------------------


def test_a_tap_saves_one_setting_and_undo_takes_it_back(
    client: TestClient, migrated: Settings, tags: list[int]
) -> None:
    a, b, c, *_ = tags
    with Browser(client, "/preferences") as page:
        tap_need(client, "/me", b, False)  # on another page, which this one doesn't know yet
        page.tap(f"needs={c}")
        [sent] = page.requests
        assert parse_qs(sent["body"]).keys() == {"csrf_token", "changed", "needs", "page", "tap"} and sent["keepalive"]
        assert shown(page) == [a, b, c] and page.notes == []  # as tapped, and nothing claimed yet
        page.serve()
        assert shown(page) == stored(migrated) == [a, c]  # everything as stored
        assert page.notes == ["Saved. Added c-free. | Undo"]
        page.undo()
        assert page.state["focused"] == f"needs={c}"  # the button goes, so focus goes to what it changed
        page.serve()
        assert shown(page) == stored(migrated) == [a] and page.notes == ["Undone."] and page.alerts == []
        page.tap("can_cook=on")
        page.serve()
        assert "can_cook=on" in page.on and "Saved" in page.notes and member(migrated, ADMIN_EMAIL).can_cook


def test_changes_go_one_at_a_time_and_the_last_tap_wins(
    client: TestClient, migrated: Settings, tags: list[int]
) -> None:
    a, b, c, *_ = tags
    with Browser(client, "/preferences") as page:
        for control in (a, c, c, a, a, a):  # a: off, on, off, on; c: on, off
            page.tap(f"needs={control}")
        assert len(page.requests) == 1
        page.answer(0, page.reach(0))
        # The first answer says a is off. A newer tap on it waits, so the page keeps that.
        assert stored(migrated) == [b] and shown(page) == [a, b]
        page.serve()
        assert len(page.requests) == 3  # a off, then c's last tap, then a's
        assert shown(page) == stored(migrated) == [a, b]


def test_radios_are_one_control_and_light_or_dark_shows_at_once(
    client: TestClient, migrated: Settings, tags: list[int]
) -> None:
    with Browser(client, "/preferences") as page:
        page.tap("mode=dark")
        assert page.state["theme"] == "dark"
        page.tap("mode=light")
        page.tap("mode=dark")
        page.tap("mode=light")
        page.serve()
        assert len(page.requests) == 2 and member(migrated, ADMIN_EMAIL).color_mode == "light"
        assert [c for c in page.on if c.startswith("mode=")] == ["mode=light"] and page.state["theme"] == "light"


def test_leaving_sends_what_still_waits(client: TestClient, migrated: Settings, tags: list[int]) -> None:
    """All at once: the page won't be there to send one after another's answer."""
    a, b, c, d, *_ = tags
    with Browser(client, "/preferences") as page:
        for tag in (c, d, a):
            page.tap(f"needs={tag}")
        page.leave()
        assert len(page.waiting) == 3 and all(r["keepalive"] for r in page.requests)
        for request in reversed(page.waiting):  # different settings, so any order ends the same
            page.reach(request)
        assert stored(migrated) == [b, c, d]


# Undo ------------------------------------------------------------------------------------------


def test_theres_no_undo_for_a_tap_that_changed_nothing(client: TestClient, migrated: Settings, tags: list[int]) -> None:
    """Someone else added c-free first. Undo here would take theirs off."""
    c = tags[2]
    with Browser(client, "/preferences") as page:
        tap_need(client, "/me", c, True)
        page.tap(f"needs={c}")
        page.serve()
        assert page.notes == ["Saved"] and c in shown(page) and c in stored(migrated)
        page.tap(f"needs={c}")
        page.serve()
        tap_need(client, "/me", c, True)  # someone else puts it back before Undo does
        page.undo()
        page.serve()
        assert page.notes == ["Saved"] and c in shown(page)


def test_an_undo_refused_once_the_vote_opens_says_so_and_stays(
    admin: TestClient,  # noqa: F811
    clock: FakeClock,
    migrated: Settings,
) -> None:
    (nuts,) = needs(admin, migrated, "nut-free")
    tap_need(admin, "/me", nuts, True)
    event_id = start(admin)
    with Browser(admin, "/preferences") as page:
        page.tap(f"needs={nuts}")
        page.serve()
        assert page.notes == ["Saved. Removed nut-free. | Undo"]
        to_voting(admin, clock, event_id)
        for _ in range(2):  # Undo is still there, and says the same again
            page.undo()
            page.serve()
            assert page.notes == [f"{STILL_OFF.format('nut-free')} | Undo"] and page.banner == ""
            assert page.alerts == [STILL_OFF.format("nut-free")]
            assert shown(page) == stored(migrated) == []
        submit(admin, f"/events/{event_id}/cancel", {"run": "1"})
        page.undo()
        page.serve()
        assert page.notes == ["Undone."] and shown(page) == stored(migrated) == [nuts]


# The order taps were made in ---------------------------------------------------------------------


def test_the_last_tap_is_stored_when_leaving_lets_them_cross(
    client: TestClient, migrated: Settings, tags: list[int]
) -> None:
    """a comes off, and goes back on before that's answered. Leaving sends both at once, and the
    first is the one that's held up."""
    a, b, *_ = tags
    with Browser(client, "/preferences") as page:
        page.tap(f"needs={a}")
        page.tap(f"needs={a}")
        page.leave()
        off, on = page.waiting
        kept = page.reach(on)
        late = page.reach(off)
        assert stored(migrated) == [a, b]
        assert late.json()["checked"] == [f"needs={a}", f"needs={b}"]  # as stored
        # Back to a page the browser kept: the late answer says nothing, and the page checks.
        page.answer(on, kept)
        page.answer(off, late)
        assert page.notes == ["Saved"] and [r["method"] for r in page.requests] == ["POST", "POST", "GET"]
        page.serve()
        assert shown(page) == [a, b] and page.notes == ["Saved"]


def test_an_older_answer_that_comes_last_says_nothing(client: TestClient, migrated: Settings, tags: list[int]) -> None:
    """Both were stored in order, but their answers crossed."""
    a, b, *_ = tags
    with Browser(client, "/preferences") as page:
        page.tap(f"needs={a}")
        page.tap(f"needs={a}")
        page.leave()
        off, on = page.reach(0), page.reach(1)
        page.answer(1, on)
        page.answer(0, off)
        assert page.notes == ["Saved. Added a-free. | Undo"]
        page.serve()  # it checks, since the last answer it got is old
        assert shown(page) == stored(migrated) == [a, b] and page.notes == ["Saved. Added a-free. | Undo"]


def test_a_lost_tap_with_a_newer_one_waiting_isnt_sent_again(
    client: TestClient, migrated: Settings, tags: list[int]
) -> None:
    a, b, *_ = tags
    with Browser(client, "/preferences") as page:
        page.tap(f"needs={a}")
        page.tap(f"needs={a}")
        page.drop(0)
        page.serve()
        assert len(page.requests) == 2 and shown(page) == stored(migrated) == [a, b]


def test_a_tap_after_no_answer_beats_the_one_the_server_still_has(
    client: TestClient, migrated: Settings, tags: list[int]
) -> None:
    a, b, *_ = tags
    with Browser(client, "/preferences") as page:
        page.tap(f"needs={a}")
        page.wait(15)  # no answer, and the server still has it
        page.tap(f"needs={a}")  # back on, while the first goes out once more
        page.serve()
        assert page.notes == ["Saved. Added a-free. | Undo"] and stored(migrated) == [a, b]
        page.reach(0)
        assert shown(page) == stored(migrated) == [a, b]


def test_a_save_held_past_the_timeout_is_sent_again_and_counts_once(
    client: TestClient, migrated: Settings, tags: list[int]
) -> None:
    """The first is stored only after the page gave up on it. The second gets there sooner, so the
    page never says it isn't saved, and Undo holds when the first turns up."""
    a, b, *_ = tags
    with Browser(client, "/preferences") as page:
        page.tap(f"needs={a}")
        page.wait(15)
        assert page.notes == [AGAIN] and shown(page) == [b] and page.banner == ""
        first, second = page.requests
        assert first["body"] == second["body"] and page.waiting == [1]
        page.serve()
        assert page.notes == ["Saved. Removed a-free. | Undo"] and shown(page) == stored(migrated) == [b]
        page.undo()
        page.serve()
        page.reach(0)
        assert page.notes == ["Undone."] and shown(page) == stored(migrated) == [a, b]
        assert all(r["method"] == "POST" for r in page.requests)


@pytest.mark.parametrize("undo", [False, True])
def test_a_tap_that_landed_keeps_its_words_and_undo_when_sent_again(
    client: TestClient, migrated: Settings, tags: list[int], undo: bool
) -> None:
    a, b, *_ = tags
    with Browser(client, "/preferences") as page:
        if undo:
            page.tap(f"needs={a}")
            page.serve()
            page.undo()
        else:
            page.tap(f"needs={a}")
        page.reach(page.waiting[0])
        page.drop(page.waiting[0])
        page.serve()
        assert page.notes == (["Undone."] if undo else ["Saved. Removed a-free. | Undo"])
        assert shown(page) == stored(migrated) == ([a, b] if undo else [b])


def test_sending_again_never_undoes_what_someone_else_did_since(
    client: TestClient, migrated: Settings, tags: list[int]
) -> None:
    a, b, *_ = tags
    with Browser(client, "/preferences") as page:
        page.tap(f"needs={a}")
        page.reach(0)
        tap_need(client, "/me", a, True)  # back on, from another page
        page.drop(0)
        page.serve()
        assert shown(page) == stored(migrated) == [a, b]
        assert page.notes == ["Saved, but changed on another page since."]


def test_sending_again_after_someone_else_did_it_first_offers_no_undo(
    client: TestClient, migrated: Settings, tags: list[int]
) -> None:
    a, b, *_ = tags
    with Browser(client, "/preferences") as page:
        tap_need(client, "/me", a, False)
        page.tap(f"needs={a}")
        page.reach(0)
        page.drop(0)
        page.serve()
        assert page.notes == ["Saved"] and shown(page) == stored(migrated) == [b]


# No answer -------------------------------------------------------------------------------------


def lose(page: Browser, how: str) -> None:
    """The oldest request gets no answer."""
    request = page.waiting[0]
    if how == "dropped":
        page.drop(request)
    elif how == "slow":
        page.wait(15)
    else:
        page.answer(request, httpx.Response(504, headers={"content-type": "text/plain"}, text="Gateway timeout"))


@pytest.mark.parametrize("how", ["dropped", "slow", "proxy error"])
@pytest.mark.parametrize("landed", [True, False])
def test_a_lost_answer_shows_what_is_stored(
    client: TestClient, migrated: Settings, tags: list[int], how: str, landed: bool
) -> None:
    """A need is sent twice, and no more. Then the page reads itself again."""
    a, b, *_ = tags
    with Browser(client, "/preferences") as page:
        page.tap(f"needs={a}")
        lose(page, how)
        assert page.notes == [AGAIN] and page.banner == ""  # nothing claimed yet
        if landed:
            page.reach(1)
        lose(page, how)
        assert page.notes == [CHECKING] and page.banner == ""
        assert [r["method"] for r in page.requests] == ["POST", "POST", "GET"]
        assert page.requests[2]["url"] == "/preferences"
        page.serve()
        assert shown(page) == stored(migrated) == ([b] if landed else [a, b])
        if landed:
            assert page.notes == ["Saved"] and page.banner == ""  # no Undo: who changed it isn't known
        else:
            assert page.notes == [NOT_YET] and page.banner == NOT_YET
            page.tap(f"needs={a}")
            page.serve()
            assert page.banner == "" and shown(page) == stored(migrated) == [b]
            page.reach(0)  # a late one changes nothing
            assert stored(migrated) == [b]


@pytest.mark.parametrize("landed", [True, False])
def test_other_settings_are_checked_not_sent_again(
    client: TestClient, migrated: Settings, tags: list[int], landed: bool
) -> None:
    """The server can't tell a second one from a new one there, so it could undo someone's change."""
    with Browser(client, "/preferences") as page:
        page.tap("can_cook=on")
        assert not {"page", "tap"} & parse_qs(page.requests[0]["body"]).keys()
        if landed:
            page.reach(0)
        page.drop(0)
        assert page.notes == [CHECKING] and [r["method"] for r in page.requests] == ["POST", "GET"]
        page.serve()
        assert ("can_cook=on" in page.on) is member(migrated, ADMIN_EMAIL).can_cook is landed
        assert page.notes == (["Saved"] if landed else [NOT_YET])


@pytest.mark.parametrize("look", ["dropped", "slow", "signed out"])
def test_when_nothing_says_whats_stored_the_page_claims_neither(
    client: TestClient, migrated: Settings, tags: list[int], look: str
) -> None:
    a, b, *_ = tags
    with Browser(client, "/preferences") as page:
        page.tap(f"needs={a}")
        page.reach(0)
        page.drop(0)
        page.drop(1)
        if look == "signed out":
            page.answer(2, httpx.Response(200, headers={"content-type": "text/html"}, text="<html>Sign in</html>"))
        else:
            lose(page, look)
        assert page.mixed == [f"needs={a}"] and shown(page) == [b]
        assert page.notes == [UNSURE] and page.banner == UNSURE_BANNER
        assert page.waiting == []  # it doesn't keep asking
        page.tap("can_cook=on")  # another form: its answer says nothing about this one
        page.serve()
        assert page.mixed == [f"needs={a}"] and page.banner == UNSURE_BANNER
        page.tap(f"needs={a}")  # sends the same change again
        page.serve()
        assert page.mixed == [] and shown(page) == stored(migrated) == [b] and page.banner == ""


def test_radios_with_nothing_to_say_whats_stored_show_none_chosen(
    client: TestClient, migrated: Settings, tags: list[int]
) -> None:
    with Browser(client, "/preferences") as page:
        page.tap("mode=dark")
        page.drop(0)
        page.drop(1)
        assert not [c for c in page.on if c.startswith("mode=")] and page.notes == [UNSURE]
        page.tap("mode=dark")
        page.serve()
        assert "mode=dark" in page.on and page.banner == "" and member(migrated, ADMIN_EMAIL).color_mode == "dark"


def test_the_next_answer_settles_a_lost_one(client: TestClient, migrated: Settings, tags: list[int]) -> None:
    """Every answer says what the whole form has, so a change still waiting saves a look."""
    a, b, c, d, *_ = tags
    with Browser(client, "/preferences") as page:
        for tag in (a, c, d):
            page.tap(f"needs={tag}")
        page.reach(0)
        page.drop(0)
        page.drop(1)  # a came off, and both answers were lost
        page.drop(2)
        page.drop(3)  # c never got there
        page.answer(4, page.reach(4))
        assert all(r["method"] == "POST" for r in page.requests) and page.waiting == []
        assert shown(page) == stored(migrated) == [b, d]
        assert page.notes == [NOT_YET, "Saved. Added d-free. | Undo"]


def test_a_tap_while_the_page_checks_goes_first(client: TestClient, migrated: Settings, tags: list[int]) -> None:
    with Browser(client, "/preferences") as page:
        page.tap("can_cook=on")
        page.reach(0)
        page.drop(0)
        page.tap("can_order=on")
        assert page.requests[1]["aborted"] and page.waiting == [2]
        page.drop(2)  # lost as well, so it looks after all
        assert page.requests[3]["method"] == "GET"
        page.serve()
        assert "can_cook=on" in page.on and "can_order=on" not in page.on and page.notes == [NOT_YET]


def test_a_second_try_thats_turned_away_is_checked(client: TestClient, migrated: Settings, tags: list[int]) -> None:
    """The form expired between the two, but the first may be stored."""
    a, b, *_ = tags
    with Browser(client, "/preferences") as page:
        page.tap(f"needs={a}")
        page.reach(0)
        page.drop(0)
        page.answer(1, httpx.Response(403, text="No."))
        assert page.notes == [CHECKING]
        page.serve()
        assert page.notes == ["Saved"] and shown(page) == stored(migrated) == [b]


def test_a_lost_undo_can_be_tapped_again(client: TestClient, migrated: Settings, tags: list[int]) -> None:
    a, b, *_ = tags
    with Browser(client, "/preferences") as page:
        page.tap(f"needs={a}")
        page.serve()
        page.undo()
        page.drop(page.waiting[0])
        page.drop(page.waiting[0])
        page.serve()
        assert page.notes == [f"{NOT_YET} | Undo"] and shown(page) == [b]
        page.undo()
        for _ in range(3):
            page.drop(page.waiting[0])  # and nothing says what's stored
        assert page.notes == [f"{UNSURE} | Undo"] and page.mixed == [f"needs={a}"]
        page.undo()
        page.serve()
        assert page.notes == ["Undone."] and shown(page) == stored(migrated) == [a, b] and page.banner == ""


def test_an_expired_form_is_not_saved_and_an_expired_session_signs_in(client: TestClient, tags: list[int]) -> None:
    """The app turned these away, so there's nothing to check."""
    a, b, *_ = tags
    with Browser(client, "/preferences") as page:
        for status in (403, 401):
            page.tap(f"needs={a}")
            [request] = page.waiting
            page.answer(request, httpx.Response(status, text="No."))
            assert shown(page) == [a, b] and page.notes == ["Not saved."] and page.waiting == []
            assert page.banner == "Not saved. Reload the page."
            assert page.state["went_to"] == ("/" if status == 401 else None)


# A refusal -------------------------------------------------------------------------------------


def test_a_refusal_stays_until_the_next_tap(client: TestClient, migrated: Settings, tags: list[int]) -> None:
    a, b, c, d, e, f = tags
    limit = "Not saved. Pick up to 5 dietary needs."
    for tag in (c, d, e):
        tap_need(client, "/me", tag, True)
    with Browser(client, "/preferences") as page:
        page.tap(f"needs={f}")
        page.tap(f"needs={a}")  # before the refusal comes back
        page.answer(0, page.reach(0))
        assert page.notes == page.alerts == [limit]
        page.serve()
        assert page.notes == [limit, "Saved. Removed a-free. | Undo"]
        assert shown(page) == stored(migrated) == [b, c, d, e]
        page.tap(f"needs={f}")  # the next tap after it appeared
        assert page.notes == []
        page.serve()
        assert page.notes == ["Saved. Added f-free. | Undo"] and stored(migrated) == [b, c, d, e, f]
        page.tap(f"needs={a}")
        page.tap("can_cook=on")  # a tap on another setting leaves it
        page.serve()
        assert limit in page.notes


def test_refusals_during_a_vote_each_name_their_need(
    admin: TestClient,  # noqa: F811
    clock: FakeClock,
    migrated: Settings,
) -> None:
    nuts, halal, vegan = needs(admin, migrated, "nut-free", "halal", "vegan")
    for name in ("Taco Place", "Pho Place"):
        assert add_item(admin, name, tag_ids=[str(vegan)]).status_code == 303
    tap_need(admin, "/me", vegan, True)
    to_voting(admin, clock, start(admin))
    with Browser(admin, "/preferences") as page:
        for tag in (nuts, halal, vegan):
            page.tap(f"needs={tag}")
        page.serve()
        assert page.notes == [STILL_OFF.format("nut-free"), STILL_OFF.format("halal"), STILL_ON.format("vegan")]
        assert page.alerts == page.notes and shown(page) == stored(migrated) == [vegan]


def test_a_refused_setting_goes_back_to_whats_stored(client: TestClient, tags: list[int]) -> None:
    with Browser(client, "/preferences") as page:
        tap(client, "/preferences/settings", "send_reminders", False)
        before = "feedback_reminder=on" in page.on
        page.tap("feedback_reminder=on")
        page.serve()
        assert page.notes == ['Not saved. Turn on "Send me reminders" first.']
        assert ("feedback_reminder=on" in page.on) is before and "send_reminders=on" not in page.on


# The other pages -------------------------------------------------------------------------------


def test_an_admins_page_checks_the_member_it_shows(client: TestClient, migrated: Settings, tags: list[int]) -> None:
    assert invite(client, "sam@example.com", "Sam").status_code == 303
    path = f"/admin/members/{member(migrated, 'sam@example.com').id}/preferences"
    with Browser(client, path) as page:
        assert shown(page) == []
        page.tap(f"needs={tags[2]}")
        page.reach(0)
        page.drop(0)
        page.drop(1)
        assert page.requests[2]["url"] == path
        page.serve()
        assert shown(page) == member(migrated, "sam@example.com").dietary_needs == [tags[2]]
        page.tap("mode=dark")
        assert page.state["theme"] is None  # the member's setting, not this page's
