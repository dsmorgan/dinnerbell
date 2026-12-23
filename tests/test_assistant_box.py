# SPDX-License-Identifier: AGPL-3.0-or-later
"""The **Assistant** page's message box: ``app.js`` itself, run on the page the server drew
(``tests/support/browser.py``). It empties as the message shows in the conversation (#488), never
loses what was typed, and stays above a phone's keyboard (#487). A reply brings **Notes** up to
date (#496)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from dinnerbell.services.errors import NotFound
from tests.support.browser import Browser, needs_node
from tests.support.fake_model import FakeModel, answer, tool_call
from tests.support.fake_oidc import FakeProvider
from tests.test_assistant_page import (  # noqa: F401  (fixtures)
    as_who,
    client,
    furnish,
    model,
    provider,
    send,
    set_assistant,
    settings_overrides,
)
from tests.test_assistant_streaming_page import parsed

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


def ask(page: Browser, model: FakeModel, text: str, reply: str, *, focus: str = "") -> None:  # noqa: F811
    """Ask to remember ``text``, which the app saves, and let the whole answer arrive. With
    ``focus``, that's where they are, such as in the sheet, when the reply is done."""
    model.script = [tool_call("save_note", {"kind": "like", "text": text, "quote": text}), answer(reply)]
    page.type_in("textarea", f"Remember I {text}")
    page.send()
    request = page.waiting[-1]
    answered = page.reach(request)
    page.stream(request)
    for name, data in parsed(answered.text):
        if name == "done" and focus:
            page.key(focus)
        page.event(request, name, data)
    page.finish(request)


def test_a_note_the_reply_saved_shows_at_once(kim: TestClient, model: FakeModel) -> None:  # noqa: F811
    """#496: the count and the sheet's list both follow, and focus stays on the note's own button."""
    with Browser(kim, "/assistant") as page:
        assert "No notes yet." in page.page["text"]
        ask(page, model, "love spicy ramen", "Saved.")
        shown = page.page["text"]
        assert "Saved." in shown and "Notes 1 " in shown and page.banner == ""
        assert "No notes yet." not in shown and shown.count("kept at your request") == 1
        ask(page, model, "love crispy tacos", "Saved again.", focus="fact-1-edit")
        shown = page.page["text"]
        assert "Notes 2 " in shown and shown.count("kept at your request") == 2
        assert page.page["focused"] == "fact-1-edit"


@pytest.mark.parametrize("focus", ["fact-1-field", "fact-1-kind", ""])
def test_a_note_being_edited_keeps_what_was_typed(kim: TestClient, model: FakeModel, focus: str) -> None:  # noqa: F811
    """#496: the other notes come up to date around the form, and focus stays where it is."""
    with Browser(kim, "/assistant") as page:
        ask(page, model, "love spicy ramen", "Saved.")
    with Browser(kim, "/assistant?edit=1") as page:
        page.type_in("#fact-1-field", "love very spicy ramen")
        ask(page, model, "love crispy tacos", "Saved.", focus=focus)
        assert (page.page["values"]["text"], page.page["focused"]) == ("love very spicy ramen", focus or "textarea")
        assert "Notes 2 " in page.page["text"] and page.page["text"].count("Keep for") == 1


def test_htmx_without_streaming_gets_the_notes_too_and_memory_off_sends_none(
    kim: TestClient,
    provider: FakeProvider,  # noqa: F811
    model: FakeModel,  # noqa: F811
) -> None:
    note = {"kind": "like", "text": "love spicy ramen", "quote": "love spicy ramen"}
    model.script = [tool_call("save_note", note), answer("Saved.")]
    shown = send(kim, "Remember I love spicy ramen", **{"HX-Request": "true"}).text
    assert '<span id="notes-count" hx-swap-oob="true"> 1</span>' in shown
    assert '<div id="notes-list" class="stack" hx-swap-oob="true">' in shown and 'id="fact-1-edit"' in shown
    as_who(kim, provider, "admin")
    set_assistant(kim)  # Memory off, and the admin has no notes: their page has no Notes
    model.script = [answer("Hi.")]
    assert "notes-" not in send(kim, "Hello", **{"HX-Request": "true"}).text


@pytest.mark.parametrize("why", [NotFound("Nothing here."), OperationalError("SELECT", {}, Exception("locked"))])
def test_a_reply_shows_even_when_the_notes_cant_be_read(
    kim: TestClient,
    model: FakeModel,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    why: Exception,
) -> None:
    """#496: it's stored and paid for by then, so asking again would pay, and act, twice."""

    async def fail(*_: object) -> None:
        raise why

    with Browser(kim, "/assistant") as page:
        monkeypatch.setattr("dinnerbell.web.routes.assistant_page.memory.my_memory", fail)
        ask(page, model, "love spicy ramen", "Saved.")
        assert "Saved." in page.page["text"] and (page.page["box"], page.banner) == ("", "")
    model.script = [answer("Hi.")]
    shown = send(kim, "Hello", **{"HX-Request": "true"})
    assert shown.status_code == 200 and "Hi." in shown.text and "notes-" not in shown.text
