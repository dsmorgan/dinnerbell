# SPDX-License-Identifier: AGPL-3.0-or-later
"""The real ``app.js``, or ``push.js`` on a device, on a page the app drew, for tests of what the
page does.

Node runs the script with a small stand-in for a browser (``browser.js``); nothing is installed.
Each request the script makes waits here until the test lets it through to the app (``reach``),
answers it (``answer``), or loses it (``drop``), so a test can lose an answer the server already
acted on. Time moves only when the test says so (``wait``).

A test that uses this needs ``needs_node``: without Node, it's skipped on your machine, and fails in
CI, where a skip would go unnoticed."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from html.parser import HTMLParser
from pathlib import Path
from types import TracebackType
from typing import Any, Self
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None and not os.environ.get("CI"), reason="runs app.js, so it needs Node")
ANSWER_SECONDS = 30
"""How long Node may take over one command, which takes it a few milliseconds."""
VOID = frozenset(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"])


class _Tree(HTMLParser):
    """HTML as nested ``[tag, attributes, children]`` lists."""

    def __init__(self) -> None:
        super().__init__()
        self.root: list[Any] = []
        self.open: list[tuple[str, list[Any]]] = [("", self.root)]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        children: list[Any] = []
        self.open[-1][1].append([tag, {name: value or "" for name, value in attrs}, children])
        if tag not in VOID:
            self.open.append((tag, children))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.open.pop()

    def handle_endtag(self, tag: str) -> None:
        if any(name == tag for name, _ in self.open):
            while self.open.pop()[0] != tag:
                pass

    def handle_data(self, data: str) -> None:
        self.open[-1][1].append(data)


def _tree(html: str) -> list[Any]:
    parser = _Tree()
    parser.feed(html)
    parser.close()
    return parser.root


class Browser:
    """One page, open at ``path`` as whoever ``client`` is signed in as. With ``device``, it runs
    ``push.js`` instead, on a device that starts as ``device`` says (``fakeDevice`` in
    ``browser.js``): ``installed``, ``ios`` (an iPhone), ``user_agent``, ``platform``, ``touch``
    (``maxTouchPoints``), ``subscribe_error`` (the name a refused ``subscribe`` fails with),
    ``permission``, ``answer`` (to the prompt), ``subscribed``
    (``"same"`` key or ``"other"``), ``endpoint``, ``p256dh``, ``auth``, ``later_days_ago`` (when
    Not now was tapped) or ``later`` (what's stored for it), and ``private`` (storage throws)."""

    def __init__(
        self, client: TestClient, path: str, *, device: dict[str, Any] | None = None, address: str | None = None
    ) -> None:
        assert NODE is not None, "These tests run app.js, so they need Node on the path."
        self.client = client
        page = client.get(path)
        assert page.status_code == 200, path
        self.node = subprocess.Popen(  # noqa: S603  (Node, and a file of ours)
            [NODE, str(Path(__file__).with_name("browser.js"))],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self.state: dict[str, Any] = {}
        self.done: set[int] = set()
        script = client.get("/static/push.js" if device else "/static/app.js").text
        # address: where the browser says it is, when that's not where the page came from, as for a
        # page that has since begun to redirect.
        self._do("open", page=_tree(page.text), script=script, path=address or path, device=device)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, kind: type[BaseException] | None, exc: BaseException | None, at: TracebackType | None) -> None:
        self.node.kill()
        self.node.communicate()

    def _do(self, command: str, **values: Any) -> None:
        assert self.node.stdin is not None and self.node.stdout is not None
        self.node.stdin.write(json.dumps({"do": command} | values) + "\n")
        self.node.stdin.flush()
        stuck = threading.Timer(ANSWER_SECONDS, self.node.kill)  # ends the read below
        stuck.start()
        try:
            reply = self.node.stdout.readline()
        finally:
            stuck.cancel()
        assert reply, f"Node stopped, or took over {ANSWER_SECONDS} seconds, on {command!r}."
        self.state = json.loads(reply)
        assert "error" not in self.state, self.state["error"]

    # What the person does

    def tap(self, control: str) -> None:
        """Tap a box or a radio, such as ``needs=3``."""
        self._do("tap", control=control)

    def undo(self) -> None:
        self._do("undo")

    def leave(self) -> None:
        self._do("leave")

    def click(self, button_id: str) -> None:
        """Tap a button by its ID. It must show and be enabled."""
        self._do("click", id=button_id)

    def wait(self, seconds: float) -> None:
        self._do("wait", ms=int(seconds * 1000))

    def hide(self) -> None:
        """Switch to another tab or app: this one goes to the background."""
        self._do("hide")

    def show(self) -> None:
        """Come back to this tab."""
        self._do("show")

    def message(self, data: Any) -> None:
        """The service worker posts ``data`` to this tab, as sw.js does when a push arrives."""
        self._do("message", data=data)

    def touch(self, selector: str) -> None:
        """Tap or click the first element ``selector`` finds, such as ``h1``."""
        self._do("touch", selector=selector)

    def type_in(self, selector: str, text: str) -> None:
        """Type ``text`` into the first field ``selector`` finds."""
        self._do("typein", selector=selector, text=text)

    def point(self, element_id: str) -> None:
        """A pointer lands on the element with this id, which takes focus, without a click."""
        self._do("point", id=element_id)

    def key(self, element_id: str) -> None:
        """A keyboard or screen reader moves focus to the element with this id."""
        self._do("key", id=element_id)

    def said(self, text: str) -> None:
        """A save on a card worked, and the card swapped in says ``text`` to a screen reader."""
        self._do("said", text=text)

    def scroll(self, y: int) -> None:
        self._do("scroll", y=y)

    def expand(self, selector: str, *, open: bool = True) -> None:
        """Open (or close) the first ``<details>`` ``selector`` finds."""
        self._do("expand", selector=selector, open=open)

    # What the page shows

    @property
    def on(self) -> list[str]:
        return list(self.state["on"])

    @property
    def mixed(self) -> list[str]:
        """The boxes that show neither on nor off."""
        return list(self.state["mixed"])

    @property
    def notes(self) -> list[str]:
        """What the lines beside the settings say, with `` | Undo`` after what can be undone."""
        return list(self.state["notes"])

    @property
    def alerts(self) -> list[str]:
        """What the lines beside the settings interrupt a screen reader to say."""
        return list(self.state["alerts"])

    @property
    def push(self) -> dict[str, Any]:
        """What push.js shows (the banner or the card, its text and buttons) and the device's state."""
        return dict(self.state["push"])

    @property
    def banner(self) -> str:
        return str(self.state["banner"])

    @property
    def page(self) -> dict[str, Any]:
        """What app.js's page check and cards' refresh show: ``text`` (of ``<main>``), ``cards``
        (their ids), ``changed`` (the line saying the page changed, or ""), ``status`` (the
        status line), ``focused``, ``hidden``, ``listening`` (to the service worker), and
        ``processed`` (how often HTMX was asked to process new content)."""
        return dict(self.state["page"])

    @property
    def went_to(self) -> str | None:
        """Where the page sent the browser: a URL, or ``"reload"``."""
        return self.state["went_to"]

    # What the network does

    @property
    def requests(self) -> list[dict[str, Any]]:
        return list(self.state["requests"])

    @property
    def waiting(self) -> list[int]:
        """The requests nobody has answered, dropped, or given up on, oldest first."""
        return [i for i, r in enumerate(self.requests) if i not in self.done and not r["aborted"]]

    def reach(self, request: int, *, follow: bool = False) -> httpx.Response:
        """Let the app act on a request. The page hears nothing until ``answer``. With ``follow``,
        redirects are followed, as ``fetch`` follows them, and the answer says it was redirected."""
        sent = self.requests[request]
        headers = dict(sent["headers"])
        if sent["method"] == "POST":
            headers["Content-Type"] = "application/x-www-form-urlencoded;charset=UTF-8"
        url = urlsplit(sent["url"])
        where = url.path + (f"?{url.query}" if url.query else "")
        return self.client.request(
            sent["method"], where, content=sent["body"], headers=headers, follow_redirects=follow
        )

    def answer(self, request: int, response: httpx.Response) -> None:
        self.done.add(request)
        kind = response.headers.get("content-type", "")
        body = json.dumps(_tree(response.text)) if kind.startswith("text/html") else response.text
        self._do(
            "answer",
            id=request,
            status=response.status_code,
            type=kind,
            body=body,
            redirected=bool(response.history),
        )

    def send(self) -> None:
        """Send the Assistant page's message."""
        self._do("send")

    def stream(self, request: int) -> None:
        """The answer to ``request`` starts; ``event`` sends the rest, a piece at a time."""
        self.done.add(request)
        self._do("stream", id=request)

    def event(self, request: int, name: str, data: dict[str, Any]) -> None:
        """One event of a streamed answer, as ``web/assistant_stream.py`` sends it."""
        if "html" in data:
            data = data | {"html": json.dumps(_tree(data["html"]))}
        self._do("chunk", id=request, text=f"event: {name}\ndata: {json.dumps(data)}\n\n")

    def finish(self, request: int) -> None:
        """A streamed answer's connection ends."""
        self._do("finish", id=request)

    def keyboard(self, height: int | None, *, top: int = 0, scale: float = 1, moved: bool = False) -> None:
        """A phone's keyboard leaves ``height`` pixels of the page showing, from ``top`` down.
        With None, it closes. ``moved`` says only what shows moved, as by a drag."""
        self._do("keyboard", height=height, top=top, scale=scale, moved=moved)

    def drop(self, request: int) -> None:
        """The connection fails. Whether the app acted on it first is up to the test."""
        self.done.add(request)
        self._do("drop", id=request)

    def serve(self) -> None:
        """Let everything through, in order, until the page asks for nothing more."""
        while self.waiting:
            first = self.waiting[0]
            self.answer(first, self.reach(first))
