# SPDX-License-Identifier: AGPL-3.0-or-later
"""The top bar (spec 11, "Page structure"): one ranked list of links, the first three in the bar and
the rest in Menu, each on the page once, with the current page marked and Sign out a protected
POST. How it looks and behaves was checked in a browser; these check what the server renders, and
what app.css and app.js ask for."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from dinnerbell.config import SLACK_ISSUER
from tests.conftest import csrf_from, invite, sign_in
from tests.support.fake_oidc import FakeProvider
from tests.support.web import submit
from tests.test_buttons import ASSISTANT_ON, SETTINGS_ON, provider
from tests.test_events_web import sign_in_as
from tests.test_guests_web import SLACK_ADMIN, TEAM, add_guest, as_guest
from tests.test_theme import CSS, block

__all__ = ["provider"]  # a fixture, imported for pytest

SLACK = {"slack_team_id": TEAM, "oidc_issuer": SLACK_ISSUER}
TODAY, HISTORY, ASSISTANT = ("Today", "/"), ("History", "/history"), ("Assistant", "/assistant")
CATALOG, PREFERENCES = ("Catalog", "/catalog"), ("Preferences", "/preferences")
SCHEDULE, STATS, ADMIN = ("Schedule", "/schedule"), ("Stats", "/stats"), ("Admin", "/admin/members")
SIGN_OUT = ("Sign out", "POST /auth/logout")


@dataclass
class Bar:
    bar: list[tuple[str, str]] = field(default_factory=list)
    menu: list[tuple[str, str]] = field(default_factory=list)
    current: list[tuple[str, str | None]] = field(default_factory=list)
    """Each control marked current, as (label, aria-current)."""
    tokens: list[str | None] = field(default_factory=list)
    """The CSRF token of each Sign out form."""
    has_menu: bool = False


class Reader(HTMLParser):
    """The links and buttons of ``<header class="topbar">``, in order, but not the brand."""

    def __init__(self) -> None:
        super().__init__()
        self.found = Bar()
        self.in_header = self.in_menu = False
        self.form = ""
        self.control: tuple[str, dict[str, str | None]] | None = None
        self.label = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "header":
            self.in_header = True
        if not self.in_header:
            return
        if tag == "details":
            assert "open" not in values  # the menu starts closed
            self.in_menu = self.found.has_menu = True
        elif tag == "form":
            self.form = f"{(values['method'] or '').upper()} {values['action']}"
        elif tag == "input" and values.get("name") == "csrf_token":
            self.found.tokens.append(values["value"])
        elif tag in ("a", "button", "summary") and values.get("class") != "brand":
            self.control, self.label = (tag, values), ""

    def handle_data(self, data: str) -> None:
        self.label += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "header":
            self.in_header = False
        elif tag == "details":
            self.in_menu = False
        elif self.control and tag == self.control[0]:
            values, label = self.control[1], self.label.strip()
            if tag != "summary":
                target = self.form if tag == "button" else values["href"] or ""
                (self.found.menu if self.in_menu else self.found.bar).append((label, target))
            if "aria-current" in values:
                self.found.current.append((label, values["aria-current"]))
            self.control = None


def top_bar(client: TestClient, path: str = "/", status: int = 200) -> Bar:
    response = client.get(path)
    assert response.status_code == status, path
    reader = Reader()
    reader.feed(response.text)
    reader.close()
    return reader.found


def as_member(client: TestClient, provider: FakeProvider) -> None:
    """Sign in as Kim, a member, whom the admin adds first."""
    assert invite(client, "kim@example.com", "Kim").status_code == 303
    sign_in_as(client, provider, "kim@example.com")


# Which links, in what order --------------------------------------------------------------------


@pytest.mark.parametrize("settings_overrides", [ASSISTANT_ON])
def test_with_the_assistant_three_links_stay_and_the_rest_are_in_menu(
    client: TestClient, provider: FakeProvider
) -> None:
    sign_in(client, provider)
    assert submit(client, "/admin/assistant", SETTINGS_ON).status_code == 303
    admin = top_bar(client)
    assert admin.bar == [TODAY, HISTORY, ASSISTANT]
    assert admin.menu == [CATALOG, PREFERENCES, SCHEDULE, STATS, ADMIN, SIGN_OUT]
    as_member(client, provider)
    member = top_bar(client)
    assert member.bar == [TODAY, HISTORY, ASSISTANT]
    assert member.menu == [CATALOG, PREFERENCES, SCHEDULE, STATS, SIGN_OUT]


def test_without_the_assistant_catalog_takes_the_third_spot(client: TestClient, provider: FakeProvider) -> None:
    sign_in(client, provider)
    admin = top_bar(client)
    assert admin.bar == [TODAY, HISTORY, CATALOG]
    assert admin.menu == [PREFERENCES, SCHEDULE, STATS, ADMIN, SIGN_OUT]
    as_member(client, provider)
    member = top_bar(client)
    assert member.bar == [TODAY, HISTORY, CATALOG]
    assert member.menu == [PREFERENCES, SCHEDULE, STATS, SIGN_OUT]


@pytest.mark.parametrize("settings_overrides", [SLACK | ASSISTANT_ON, SLACK])
def test_a_guest_has_three_short_links_and_no_menu(
    client: TestClient, provider: FakeProvider, settings_overrides: dict[str, str]
) -> None:
    """With the assistant on or off. Only the links are short: the pages keep their headings."""
    assert sign_in(client, provider, claims=SLACK_ADMIN).status_code == 303
    if "anthropic_api_key" in settings_overrides:
        assert submit(client, "/admin/assistant", SETTINGS_ON).status_code == 303
    add_guest(client, "Guest 1", slack="U07PAT")
    guest = as_guest(client, provider)
    for path, label, heading in (("/me", "Dietary needs", "Your dietary needs"), ("/stats", "Badges", "Your badges")):
        found = top_bar(guest, path)
        assert found.bar == [TODAY, ("Dietary needs", "/me"), ("Badges", "/stats"), SIGN_OUT]
        assert not found.has_menu and found.menu == []
        assert found.current == [(label, "page")]
        assert f"<h1>{heading}</h1>" in guest.get(path).text


def test_a_signed_out_page_has_only_the_brand(client: TestClient) -> None:
    found = top_bar(client)
    assert found == Bar()
    assert '<a class="brand" href="/">' in client.get("/").text


# The current page ------------------------------------------------------------------------------


@pytest.mark.parametrize("settings_overrides", [ASSISTANT_ON])
def test_the_current_page_is_marked_and_so_is_menu_when_it_holds_it(client: TestClient, provider: FakeProvider) -> None:
    sign_in(client, provider)
    assert submit(client, "/admin/assistant", SETTINGS_ON).status_code == 303
    for path, label in (("/", "Today"), ("/history", "History"), ("/assistant", "Assistant")):
        assert top_bar(client, path).current == [(label, "page")], path
    in_menu = {
        "/catalog": "Catalog",
        "/catalog/new": "Catalog",
        "/preferences": "Preferences",
        "/schedule": "Schedule",
        "/stats": "Stats",
        "/admin/members": "Admin",
        "/admin/health": "Admin",
    }
    for path, label in in_menu.items():
        assert top_bar(client, path).current == [("Menu", "true"), (label, "page")], path
    assert top_bar(client, "/events/999999", status=404).current == []  # a page with no link of its own


def test_menu_isnt_marked_for_a_page_it_doesnt_hold(client: TestClient, provider: FakeProvider) -> None:
    sign_in(client, provider)
    assert top_bar(client, "/catalog").current == [("Catalog", "page")]  # in the bar without the assistant
    as_member(client, provider)
    assert top_bar(client, "/admin/members", status=403).current == []  # a member has no Admin link


# Sign out --------------------------------------------------------------------------------------


def test_sign_out_in_the_menu_is_a_post_with_its_csrf_token(client: TestClient, provider: FakeProvider) -> None:
    sign_in(client, provider)
    assert top_bar(client).tokens == [csrf_from(client)]
    assert client.get("/auth/logout").status_code == 405
    assert client.post("/auth/logout").status_code == 403
    assert top_bar(client).has_menu  # still signed in
    assert client.post("/auth/logout", data={"csrf_token": top_bar(client).tokens[0]}).status_code == 303
    assert not top_bar(client).has_menu


# Closing the menu ------------------------------------------------------------------------------


def test_the_menu_closes_on_escape_a_tap_outside_focus_past_it_and_back(client: TestClient) -> None:
    script = re.sub(r"\s+", " ", client.get("/static/app.js").text)  # whitespace doesn't matter
    assert 'function openMenu() { return document.querySelector(".menu[open]"); }' in script
    # A tap outside, or focus that moves past it. A tap or focus inside it leaves it open.
    assert (
        "function closeMenuOutside(event) { var menu = openMenu(); "
        "if (menu && !(event.target instanceof Node && menu.contains(event.target))) { menu.open = false; } }"
    ) in script
    assert 'document.addEventListener("pointerup", closeMenuOutside);' in script  # iOS sends no click for plain text
    assert 'document.addEventListener("focusin", closeMenuOutside);' in script
    # Escape, with focus back on Menu.
    assert (
        'document.addEventListener("keydown", function (event) { '
        'var menu = event.key === "Escape" ? openMenu() : null; '
        'if (menu) { menu.open = false; menu.querySelector("summary").focus(); } });'
    ) in script
    # Back or Forward to a page the browser kept as it was. A first load leaves a menu opened early.
    assert (
        'window.addEventListener("pageshow", function (event) { '
        "var menu = event.persisted ? openMenu() : null; if (menu) { menu.open = false; } });"
    ) in script


# Where it sits ---------------------------------------------------------------------------------


def test_the_menu_opens_under_the_bar_and_fits_the_screen() -> None:
    panel = block(".menu-panel")
    assert "position: absolute;" in panel and "top: 100%;" in panel
    assert "100dvh - 100%" in panel and "overflow-y: auto;" in panel


def test_anchors_and_the_save_error_banner_stop_at_the_bars_lower_edge() -> None:
    assert "html { scroll-padding-top: calc(var(--topbar-height) + 0.75rem); }" in CSS
    assert "top: var(--topbar-height);" in block(".save-banner")


def test_an_anchor_or_focus_stops_below_the_save_error_banner_while_it_shows() -> None:
    """Preferences can be used while the banner shows, so what you tab back to isn't behind it. On a
    small screen, where the bar scrolls away, only the banner needs the room."""
    shown = "html:has(.save-banner:not([hidden])) {"
    tall = CSS.index(shown + " scroll-padding-top: calc(var(--topbar-height) + 7rem); }")
    small = CSS.index("@media (max-height: 30rem), (max-width: 19.99rem) { " + shown + " scroll-padding-top: 7rem; } }")
    zoomed = CSS.index("@media (max-width: 15.99rem) { " + shown + " scroll-padding-top: 10rem; } }")
    assert tall < small < zoomed  # or the smaller screen's wouldn't apply


def test_a_wide_screen_shows_the_menus_links_only_where_the_browser_can() -> None:
    """Without ::details-content, hiding Menu would hide its links, so both go together."""
    wide = CSS[CSS.index("@supports selector(::details-content) {") :]
    wide = wide[: wide.index("\n  }\n")]
    assert ".menu::details-content" in wide and ".nav .menu > summary { display: none; }" in wide
    assert CSS.count(".nav .menu > summary { display: none; }") == 1
