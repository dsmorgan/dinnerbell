# SPDX-License-Identifier: AGPL-3.0-or-later
"""The **Assistant** page's message box: ``app.js`` itself, run on the page the server drew
(``tests/support/browser.py``). It empties as the message shows in the conversation (#488), never
loses what was typed, and stays above a phone's keyboard (#487)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tests.support.browser import Browser, needs_node
from tests.support.fake_oidc import FakeProvider
from tests.test_assistant_page import as_who, client, furnish, model, provider, settings_overrides  # noqa: F401  (fixtures)

pytestmark = needs_node
SENT, NEXT = "Ideas for tonight?", "And lunch?"
START = {
    "html": '<div class="turn turn-mine"><p>Ideas for tonight?</p></div>'
    '<div class="turn turn-reply" data-stream-reply hidden><div data-stream-text></div></div>',
    "replace": False,
}
DONE = {"html": '<div class="turn turn-reply"><p>Try Noodle Bar.</p></div>'}


@pytest.fixture
def kim(client: TestClient, provider: FakeProvider) -> TestClient:  # noqa: F811
    furnish(client, provider, memory="on")
    as_who(client, provider, "kim")
    return client


def sending(page: Browser) -> int:
    """Send a message, whose answer has started but said nothing yet. The box still holds it."""
    page.type_in("textarea", SENT)
    page.send()
    [request] = page.waiting
    page.stream(request)
    assert (page.page["box"], page.page["mine"]) == (SENT, 0)
    return request


def test_the_box_empties_as_the_message_shows_and_keeps_a_follow_up(kim: TestClient) -> None:
    with Browser(kim, "/assistant") as page:
        request = sending(page)
        page.event(request, "start", START)
        assert (page.page["box"], page.page["mine"], page.page["focused"]) == ("", 1, "textarea")
        page.type_in("textarea", SENT)  # the same words again are a follow-up too
        page.event(request, "done", DONE)
        assert page.page["box"] == SENT and "Try Noodle Bar." in page.page["text"] and page.banner == ""


@pytest.mark.parametrize(("typed", "kept"), [("", SENT), (NEXT, f"{SENT}\n{NEXT}")])
def test_a_failure_puts_the_message_back(kim: TestClient, typed: str, kept: str) -> None:
    with Browser(kim, "/assistant") as page:
        request = sending(page)
        page.event(request, "start", START)
        page.type_in("textarea", typed)
        page.event(request, "error", {"status": 500})
        assert (page.page["box"], page.page["mine"]) == (kept, 0) and page.banner


def test_a_failure_before_the_start_leaves_the_message(kim: TestClient) -> None:
    with Browser(kim, "/assistant") as page:
        page.event(sending(page), "error", {"status": 500})
        assert (page.page["box"], page.page["mine"]) == (SENT, 0) and page.banner


@pytest.mark.parametrize(("replace", "kept"), [(False, ""), (True, SENT)])
def test_a_dropped_connection_gives_it_back_only_when_nothing_is_kept(
    kim: TestClient, replace: bool, kept: str
) -> None:
    """``replace`` is Conversation hours 0: no reply to come back to, so it has to be sent again."""
    with Browser(kim, "/assistant") as page:
        request = sending(page)
        page.event(request, "start", START | {"replace": replace})
        assert page.page["box"] == ""
        page.finish(request)
        assert (page.page["box"], page.page["mine"]) == (kept, 1) and "connection dropped" in page.banner


def test_the_page_fits_above_a_phones_keyboard(kim: TestClient) -> None:
    closed = {"open": False, "style": {}}
    with Browser(kim, "/assistant") as page:
        assert page.page["keyboard"] == closed
        page.keyboard(458, top=120)
        fitted = {"--visible-height": "458px", "--visible-top": "120px"}
        assert page.page["keyboard"] == {"open": True, "style": fitted} and page.page["scrolled_to"] == [0, 0]
        page.keyboard(458, top=60, moved=True)
        assert page.page["keyboard"]["style"]["--visible-top"] == "60px"
        page.keyboard(None)
        assert page.page["keyboard"] == closed
        page.expand("dialog")  # the Notes sheet, whose field the browser brings into view itself
        page.keyboard(458)
        assert page.page["keyboard"] == closed
        page.expand("dialog", open=False)
        page.keyboard(760)  # a browser's own bar, not a keyboard
        assert page.page["keyboard"] == closed
        page.keyboard(422, scale=2)  # zoomed in
        assert page.page["keyboard"] == closed
    with Browser(kim, "/preferences") as page:
        page.keyboard(458)
        assert page.page["keyboard"] == closed  # only the Assistant page is as tall as the screen


def test_the_styles_follow_the_keyboard(kim: TestClient) -> None:
    css = kim.get("/static/app.css").text
    assert "height: var(--visible-height); margin-top: var(--visible-top)" in css
    for part in (".assistant-intro", ".assistant-head", ".assistant-page", ".assistant-actions"):
        assert f".keyboard-open {part} {{" in css, part
