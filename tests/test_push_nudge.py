# SPDX-License-Identifier: AGPL-3.0-or-later
"""Nudging people whose notifications are off (#463, spec 6.15).

In any browser that can take pushes, the banner shows while this device has no notifications, with **Turn
on** in place and **Not now**; push.js runs it on a fake device (``tests/support/browser.js``).
On Today, a member on **Web app**, or a guest without Slack, with no device's notifications on
gets a card saying they won't hear about meals, on every device."""

from __future__ import annotations

import dataclasses
import re
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from dinnerbell.config import Settings
from tests.conftest import invite, page, sign_in
from tests.support.browser import Browser, needs_node
from tests.support.fake_oidc import FakeProvider
from tests.support.web import submit
from tests.test_auth_flow import member
from tests.test_push import FORM, endpoint, subscriptions
from tests.test_push_domain import AUTH, P256DH
from tests.test_sign_in_codes import MAC_CHROME, admin_code, device, redeem
from tests.test_web_app import link_slack, switch

UNREACHABLE = 'id="unreachable"'
PAGE = "/catalog"
"""A page with the banner: Today has none while its card says nothing reaches the viewer."""
ASK = "Turn on notifications to hear about meals on this device."
BLOCKED = (
    "Notifications are blocked for Dinnerbell. "
    "To get them, allow notifications for Dinnerbell in your device's settings."
)


@pytest.fixture
def admin(client: TestClient, provider: FakeProvider) -> TestClient:
    """The admin, signed in, with the web app on. Without a Slack user, they're on Web app."""
    sign_in(client, provider)
    switch(client, True)
    return client


def via(client: TestClient, choice: str) -> None:
    assert submit(client, "/preferences/notify", {"via": choice}).status_code == 303


def unreachable_card(html: str) -> str:
    return html.split(UNREACHABLE, 1)[1].split("</section>", 1)[0]


def guest_phone(admin: TestClient, name: str, slack: str | None = None) -> TestClient:
    """A guest the admin adds, linked to ``slack`` if given, signed in on a phone with a code."""
    assert submit(admin, "/admin/guests", {"display_name": name}).status_code == 303
    guest_id = int(re.findall(r'id="guest-(\d+)"', admin.get("/admin/members").text)[-1])
    if slack:
        assert submit(admin, f"/admin/guests/{guest_id}/slack", {"slack_user_id": slack}).status_code == 303
    return redeem(device(admin), admin_code(admin, guest_id))


# Card C: nobody gets through ------------------------------------------------------------------


def test_web_app_with_no_device_says_nothing_reaches_them_until_one_turns_on(
    admin: TestClient, migrated: Settings
) -> None:
    today = page(admin.get("/"))
    card = unreachable_card(today)
    assert "You won't hear about meals" in card and "None of your devices has notifications on" in card
    assert 'href="/app"' in card and 'href="/preferences#notify-via"' in card
    # a computer isn't told to install anything
    assert "On an iPhone or iPad, <a" in card and "work only in the app" in card
    assert "Both" not in card  # no Slack user, so no Slack to choose
    assert "<button" not in card and "Not now" not in card  # not dismissible
    assert submit(admin, "/app/notifications", FORM).status_code == 204
    assert UNREACHABLE not in admin.get("/").text
    assert submit(admin, "/app/notifications/off", {"endpoint": FORM["endpoint"]}).status_code == 204
    assert UNREACHABLE in admin.get("/").text
    switch(admin, False)  # off: nothing to turn on, and Today says nothing
    assert UNREACHABLE not in admin.get("/").text


def test_slack_still_reaches_both_and_slack(admin: TestClient, migrated: Settings) -> None:
    link_slack(admin, member(migrated, "admin@example.com").id, "U01ADMIN")
    assert UNREACHABLE not in admin.get("/").text  # Both, by default
    via(admin, "web")
    card = unreachable_card(page(admin.get("/")))
    assert "Or choose <strong>Both</strong> in Preferences to get Slack messages too." in card
    via(admin, "slack")
    assert UNREACHABLE not in admin.get("/").text
    via(admin, "both")
    assert UNREACHABLE not in admin.get("/").text


def test_it_reads_only_the_viewers_own_devices(admin: TestClient, provider: FakeProvider, migrated: Settings) -> None:
    assert invite(admin, "sam@example.com", "Sam").status_code == 303
    sam = device(admin, MAC_CHROME)
    assert sign_in(sam, provider, claims={"sub": "subject-sam", "email": "sam@example.com"}).status_code == 303
    sams = {"endpoint": endpoint("Sam"), "p256dh": P256DH, "auth": AUTH}
    assert submit(sam, "/app/notifications", sams).status_code == 204
    assert UNREACHABLE in admin.get("/").text  # Sam's device isn't the admin's
    assert UNREACHABLE not in sam.get("/").text
    assert submit(admin, "/app/notifications", FORM).status_code == 204
    assert submit(sam, "/app/notifications/off", sams).status_code == 204
    admins_today = admin.get("/").text
    assert UNREACHABLE not in admins_today and "Sam" not in admins_today.split("<main", 1)[1]
    assert UNREACHABLE in sam.get("/").text


def test_a_guest_without_slack_sees_it_and_one_with_slack_doesnt(admin: TestClient, migrated: Settings) -> None:
    jo = guest_phone(admin, "Jo")
    card = unreachable_card(page(jo.get("/")))
    assert 'href="/me#notifications"' in card and "/preferences" not in card and "Both" not in card
    pat = guest_phone(admin, "Pat", slack="U07PAT")
    assert UNREACHABLE not in pat.get("/").text


# The banner's markup ---------------------------------------------------------------------------


def banner(html: str) -> str:
    return html.split('id="push-nudge"', 1)[1].split("</section>", 1)[0]


def test_the_banner_is_drawn_hidden_for_web_app_and_both_never_for_slack(admin: TestClient, migrated: Settings) -> None:
    nudge = banner(admin.get(PAGE).text)
    assert nudge.split(">", 1)[0].endswith(" hidden")  # push.js shows it; without scripts it stays hidden
    assert 'id="push-nudge-on">Turn on</button>' in nudge and 'class="button primary"' in nudge
    assert '<button type="button" class="button" id="push-nudge-later">Not now</button>' in nudge
    assert 'Or open <a href="/preferences#notify-via">Preferences</a>.' in nudge
    assert '<p id="push-nudge-text" role="status" tabindex="-1">' in nudge  # push.js moves focus here
    link_slack(admin, member(migrated, "admin@example.com").id, "U01ADMIN")
    assert 'id="push-nudge"' in admin.get("/").text  # Both
    via(admin, "slack")
    assert 'id="push-nudge"' not in admin.get("/").text
    via(admin, "web")
    assert 'id="push-nudge"' not in admin.get("/admin/members").text  # Admin's pages have no primary
    bare = admin.get("/admin")  # no page: an error page, which never has the banner either
    assert bare.status_code == 404 and 'id="push-nudge"' not in bare.text
    switch(admin, False)
    assert 'id="push-nudge"' not in admin.get("/").text


def test_a_guests_banner_points_to_their_page(admin: TestClient) -> None:
    jo = guest_phone(admin, "Jo")
    jos = {"endpoint": endpoint("Jo"), "p256dh": P256DH, "auth": AUTH}
    assert submit(jo, "/app/notifications", jos).status_code == 204  # so Today has no card
    assert 'Or open <a href="/me#notifications">Settings</a>.' in banner(jo.get("/").text)


def test_todays_card_replaces_the_banner(admin: TestClient) -> None:
    """Both say this device has no notifications: on Today, the card wins."""
    today = admin.get("/").text
    assert UNREACHABLE in today and 'id="push-nudge"' not in today
    assert 'id="push-nudge"' in admin.get(PAGE).text
    assert submit(admin, "/app/notifications", FORM).status_code == 204  # another device has them
    today = admin.get("/").text
    assert UNREACHABLE not in today and 'id="push-nudge"' in today


@pytest.mark.parametrize("settings_overrides", [{"anthropic_api_key": "sk-ant-test-not-a-real-key"}])
def test_the_assistant_has_no_banner(admin: TestClient) -> None:
    """Its page is a column the height of the screen (#449), which a banner would push past it."""
    on = {"enabled": "on", "cap_dollars": "5", "conversation_hours": "24"}
    assert submit(admin, "/admin/assistant", on).status_code == 303
    for path in ("/assistant", "/assistant/clear"):
        shown = admin.get(path)
        assert shown.status_code == 200 and 'id="push-nudge"' not in shown.text, path
    assert 'id="push-nudge"' in admin.get(PAGE).text


def test_without_a_push_key_theres_no_banner(admin: TestClient) -> None:
    state = admin.app.state  # type: ignore[attr-defined]
    state.dinnerbell = dataclasses.replace(state.dinnerbell, vapid_public_key="")
    assert 'id="push-nudge"' not in admin.get("/").text


# The banner ---------------------------------------------------------------------

DEVICE: dict[str, Any] = {
    "installed": True,
    "permission": "default",
    "answer": "granted",
    "endpoint": FORM["endpoint"],
    "p256dh": P256DH,
    "auth": AUTH,
}


def posts(page: Browser) -> list[str]:
    return [r["url"] for r in page.requests if r["method"] == "POST"]


@needs_node
def test_turn_on_in_the_banner_asks_subscribes_and_goes_away(admin: TestClient, migrated: Settings) -> None:
    with Browser(admin, PAGE, device=DEVICE) as today:
        shown = today.push
        assert shown["banner"] and shown["text"] == ASK and shown["buttons"] == ["push-nudge-on", "push-nudge-later"]
        assert shown["asked"] == 0  # only a tap asks
        today.click("push-nudge-on")
        assert today.push["asked"] == 1 and today.push["asked_in_tap"]  # iOS asks only inside the tap
        assert posts(today) == ["/app/notifications"] and today.requests[0]["headers"]["X-CSRF-Token"]
        today.serve()
        shown = today.push
        assert shown["text"] == "Notifications are on for this device." and shown["buttons"] == []
        assert shown["focused"] == "push-nudge-text"  # Turn on went, though disabling it blurred it
        assert shown["subscribed"] and subscriptions(migrated) == [FORM["endpoint"]]
        today.wait(5)
        assert not today.push["banner"] and today.push["focused"] == "content"
    assert UNREACHABLE not in admin.get("/").text


TAB = DEVICE | {"installed": False}
TAB_BLOCKED = (
    "Notifications are blocked for Dinnerbell. "
    "To get them, allow notifications for this site in your browser's site settings."
)


@needs_node
def test_a_browser_tab_shows_the_banner_and_turns_on_in_place(admin: TestClient, migrated: Settings) -> None:
    with Browser(admin, PAGE, device=TAB) as tab:
        assert tab.push["banner"] and tab.push["text"] == ASK and tab.requests == []
        tab.click("push-nudge-on")
        tab.serve()
        assert tab.push["text"] == "Notifications are on for this device." and tab.push["subscribed"]
    assert subscriptions(migrated) == [FORM["endpoint"]]


@needs_node
def test_a_browser_tab_sends_an_existing_subscription_again(admin: TestClient, migrated: Settings) -> None:
    with Browser(admin, PAGE, device=TAB | {"permission": "granted", "subscribed": "same"}) as tab:
        assert not tab.push["banner"] and posts(tab) == ["/app/notifications"]
        tab.serve()
    assert subscriptions(migrated) == [FORM["endpoint"]]


@needs_node
def test_iphone_safari_outside_the_app_gets_no_banner_and_sends_nothing(admin: TestClient) -> None:
    with Browser(admin, PAGE, device=TAB | {"ios": True}) as tab:
        assert not tab.push["banner"] and tab.requests == []
    with Browser(admin, PAGE, device=TAB | {"ios": True, "permission": "granted", "subscribed": "same"}) as tab:
        assert not tab.push["banner"] and tab.requests == []
    ipad = TAB | {"platform": "MacIntel", "touch": 5}  # iPadOS says it's a Mac
    with Browser(admin, PAGE, device=ipad) as tab:
        assert not tab.push["banner"] and tab.requests == []
    with Browser(admin, PAGE, device=DEVICE | {"ios": True}) as app:  # the installed app still does
        assert app.push["banner"]


@needs_node
def test_allowed_without_a_subscription_for_this_key_offers_turn_on(admin: TestClient, migrated: Settings) -> None:
    with Browser(admin, PAGE, device=DEVICE | {"permission": "granted"}) as today:
        assert today.push["banner"] and today.push["text"] == ASK and today.requests == []
    with Browser(admin, PAGE, device=DEVICE | {"permission": "granted", "subscribed": "other"}) as today:
        assert today.push["banner"] and today.requests == []
        today.click("push-nudge-on")
        today.serve()
        shown = today.push
        assert shown["dropped"] == [FORM["endpoint"]] and shown["subscribed"]
        assert posts(today) == ["/app/notifications/off", "/app/notifications"]
        assert shown["text"] == "Notifications are on for this device."
    assert subscriptions(migrated) == [FORM["endpoint"]]


@needs_node
def test_a_subscription_for_this_key_is_sent_again_without_a_banner(admin: TestClient, migrated: Settings) -> None:
    with Browser(admin, PAGE, device=DEVICE | {"permission": "granted", "subscribed": "same"}) as today:
        assert not today.push["banner"] and posts(today) == ["/app/notifications"]
        today.serve()
    assert subscriptions(migrated) == [FORM["endpoint"]]


@needs_node
def test_blocked_says_where_to_allow_them_without_turn_on(admin: TestClient) -> None:
    phone = DEVICE | {"ios": True}
    with Browser(admin, PAGE, device=phone | {"permission": "denied"}) as today:
        shown = today.push
        assert shown["banner"] and shown["text"] == BLOCKED and shown["buttons"] == ["push-nudge-later"]
    with Browser(admin, PAGE, device=phone | {"answer": "denied"}) as today:
        today.click("push-nudge-on")
        shown = today.push
        assert shown["text"] == BLOCKED and shown["buttons"] == ["push-nudge-later"] and today.requests == []
        assert shown["focused"] == "push-nudge-text"


@needs_node
def test_blocked_in_a_browser_tab_names_the_browsers_site_settings(admin: TestClient) -> None:
    with Browser(admin, PAGE, device=TAB | {"permission": "denied"}) as tab:
        assert tab.push["banner"] and tab.push["text"] == TAB_BLOCKED and tab.push["buttons"] == ["push-nudge-later"]
    with Browser(admin, PAGE, device=TAB | {"answer": "denied"}) as tab:
        tab.click("push-nudge-on")
        assert tab.push["text"] == TAB_BLOCKED and tab.requests == []
    with Browser(admin, "/preferences", device=TAB | {"permission": "denied"}) as prefs:  # the card says it too
        assert "browser's site settings" in prefs.push["text"] and "device's settings" not in prefs.push["text"]
    with Browser(admin, "/preferences", device=DEVICE | {"permission": "denied"}) as prefs:
        assert "browser's site settings" in prefs.push["text"]  # installed on a computer
    phones = (DEVICE | {"ios": True}, DEVICE | {"user_agent": "Mozilla/5.0 (Linux; Android 14)"})
    for phone in phones:
        with Browser(admin, PAGE, device=phone | {"permission": "denied"}) as app:
            assert app.push["text"] == BLOCKED  # the device's settings, in an app on a phone
        with Browser(admin, "/preferences", device=phone | {"permission": "denied"}) as prefs:
            assert "device's settings" in prefs.push["text"]


CANT = "This browser couldn't turn on notifications. If it has a setting for push services, turn it on, then try again."


@needs_node
@pytest.mark.parametrize("name", ["AbortError", "NotSupportedError"])
def test_a_browser_that_wont_subscribe_says_so_and_counts_as_not_now(admin: TestClient, name: str) -> None:
    broken = TAB | {"permission": "granted", "subscribe_error": name}
    with Browser(admin, PAGE, device=broken) as tab:
        assert tab.push["banner"] and tab.push["later"] is None
        tab.click("push-nudge-on")
        shown = tab.push
        assert shown["text"] == CANT  # not the browser's own words
        assert "Registration failed" not in shown["text"] and tab.requests == []
        assert shown["later"] is not None and abs(int(shown["later"]) / 1000 - time.time()) < 60  # stored: Not now
    for days, shows in ((1, False), (14.1, True)):  # so it comes back after 14 days
        with Browser(admin, PAGE, device=broken | {"later_days_ago": days}) as tab:
            assert tab.push["banner"] is shows
    with Browser(admin, PAGE, device=broken | {"subscribe_error": "Error"}) as tab:  # any other refusal
        tab.click("push-nudge-on")
        assert tab.push["focused"] == "push-nudge-on"  # disabling it blurred it: back on it
        assert tab.push["text"] == "That didn't work. Check your connection and try again."
        assert tab.push["buttons"] == ["push-nudge-on", "push-nudge-later"] and tab.push["later"] is None


@needs_node
def test_a_subscribe_that_works_clears_not_now(admin: TestClient, migrated: Settings) -> None:
    with Browser(admin, "/preferences", device=TAB | {"later_days_ago": 1}) as prefs:
        assert prefs.push["later"] is not None
        prefs.click("push-on")
        prefs.serve()
        assert prefs.push["subscribed"] and prefs.push["later"] is None
    assert subscriptions(migrated) == [FORM["endpoint"]]


@needs_node
def test_closing_the_prompt_leaves_turn_on_and_a_refusal_says_why(admin: TestClient, migrated: Settings) -> None:
    with Browser(admin, PAGE, device=DEVICE | {"answer": "default"}) as today:
        today.click("push-nudge-on")
        assert today.push["text"] == "Notifications are off for this device."
        assert today.push["buttons"] == ["push-nudge-on", "push-nudge-later"]
        assert today.push["focused"] == "push-nudge-on"
    unknown = DEVICE | {"permission": "granted", "endpoint": "https://push.example.com/device-1"}
    with Browser(admin, PAGE, device=unknown) as today:
        today.click("push-nudge-on")
        today.serve()
        shown = today.push
        assert "push service" in shown["text"] and shown["buttons"] == ["push-nudge-on", "push-nudge-later"]
    assert subscriptions(migrated) == []


@needs_node
def test_not_now_hides_it_on_this_device_for_14_days(admin: TestClient) -> None:
    with Browser(admin, PAGE, device=DEVICE) as today:
        today.click("push-nudge-later")
        assert not today.push["banner"] and today.push["later"] and today.requests == []
        assert today.push["focused"] == "content"  # on to the page
    for days, shows in ((0, False), (13.9, False), (14.1, True), (-1, True)):  # a time ahead is nonsense
        with Browser(admin, PAGE, device=DEVICE | {"later_days_ago": days}) as today:
            assert today.push["banner"] is shows, days
    with Browser(admin, PAGE, device=DEVICE | {"later": "abc"}) as today:
        assert today.push["banner"]
    with Browser(admin, PAGE, device=DEVICE | {"permission": "denied", "later_days_ago": 1}) as today:
        assert not today.push["banner"]
    with Browser(admin, PAGE, device=DEVICE | {"private": True}) as today:  # nowhere to keep it
        assert today.push["banner"]
        today.click("push-nudge-later")
        assert not today.push["banner"]


@needs_node
def test_the_card_pages_keep_their_card_and_share_turn_on(admin: TestClient, migrated: Settings) -> None:
    with Browser(admin, "/preferences", device=DEVICE) as prefs:
        assert not prefs.push["banner"] and prefs.push["card"] and prefs.push["buttons"] == ["push-on"]
        prefs.click("push-on")
        prefs.serve()
        assert prefs.push["text"] == "Notifications are on for this device." and prefs.push["buttons"] == ["push-off"]
    assert subscriptions(migrated) == [FORM["endpoint"]]
    with Browser(admin, "/app", device=DEVICE) as app:
        assert not app.push["banner"] and app.push["card"]
