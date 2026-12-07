# SPDX-License-Identifier: AGPL-3.0-or-later
"""The call card leads with what its state needs, and says plainly what's happening (spec 11, "The
call card"): the order of its blocks in each state, and the words each viewer reads."""

from __future__ import annotations

import re
from datetime import timedelta
from html import unescape

import pytest
from fastapi.testclient import TestClient

from dinnerbell.config import Settings
from dinnerbell.db.models import EventRow
from tests.conftest import invite, page, sign_in
from tests.support.clock import FakeClock
from tests.support.fake_oidc import FakeProvider
from tests.support.web import add_item, htmx
from tests.test_auth_flow import rows
from tests.test_events_web import proposal_ids, sign_in_as, start, tick

KIM = "kim@example.com"
SAM = "sam@example.com"
BLOCKS = {
    "header": r'<p class="event-when',
    "answer": r'<div class="segmented answer"',
    "join late": r'<div class="join-late"',
    "going out": r"<h3>Going out\?</h3>",
    "tie": r'<div class="going-out-tie"',
    "vote": r'<ol class="proposals"',
    "add": r'action="/events/\d+/proposals"',
    "decision": r'<div class="decision"',
    "who's in": r"<h3>Who's in",
    "invite": r'action="/events/\d+/guests"',
    "hand off": r'action="/events/\d+/hand-off"',
    "decision time": r'id="event-\d+-decision-time"',
    "close or call off": r'<div class="end-controls"',
    "admin": r'<details class="details-form admin-controls"',
}


def order(html: str) -> list[str]:
    """The card's blocks, in the order a screen reader and the Tab key meet them."""
    found = {name: re.search(pattern, unescape(html)) for name, pattern in BLOCKS.items()}
    return sorted((name for name, at in found.items() if at), key=lambda name: found[name].start())  # type: ignore[union-attr]


def words(html: str) -> str:
    """The card as text, with its markup and extra space gone."""
    card = unescape(html).split('<section class="card event', 1)[1].split("</section>", 1)[0]
    return re.sub(r"\s+([.,])", r"\1", " ".join(re.sub(r"<[^>]+>", " ", card.split(">", 1)[1]).split()))


@pytest.fixture
def admin(client: TestClient, provider: FakeProvider) -> TestClient:
    """The admin, signed in, with Kim and Sam in the household and two places in the catalog."""
    sign_in(client, provider)
    add_item(client, "Siam Garden", cuisines="Thai", modes=["pickup"])
    add_item(client, "Taco Place", cuisines="Mexican", modes=["pickup", "dine_in"])
    invite(client, KIM, "Kim")
    invite(client, SAM, "Sam")
    return client


class Call:
    """A call Kim coordinates, through each person's browser."""

    def __init__(self, client: TestClient, provider: FakeProvider, clock: FakeClock, settings: Settings) -> None:
        self.client, self.provider, self.clock, self.settings = client, provider, clock, settings
        self.sessions = {"admin": list(client.cookies.jar)}
        self.id = start(client)

    def as_(self, who: str) -> None:
        """Switch to ``who``'s browser, signing them in the first time only: sign-ins are limited."""
        if who not in self.sessions:
            sign_in_as(self.client, self.provider, who)
            self.sessions[who] = list(self.client.cookies.jar)
        self.client.cookies.clear()
        for cookie in self.sessions[who]:
            self.client.cookies.jar.set_cookie(cookie)

    def do(self, who: str, path: str, data: dict[str, str] | None = None, came_from: str = "event") -> str:
        self.as_(who)
        response = htmx(self.client, f"/events/{self.id}/{path}", {"run": "1", "from": came_from} | (data or {}))
        assert response.status_code == 200, page(response)
        return response.text

    def see(self, who: str, path: str | None = None) -> str:
        self.as_(who)
        return self.client.get(path or f"/events/{self.id}").text

    def answers(self, *who: str) -> None:
        """Everyone in ``who`` is in, the first picks up, and Kim coordinates."""
        for each in who:
            self.do(each, "respond", {"status": "in"})
        self.do(who[0], "offer", {"role": "pickup", "offered": "1"})
        self.do(KIM, "coordinate")

    def close_answers(self) -> None:
        self.clock.advance(timedelta(minutes=90))
        tick(self.client, self.clock)

    def voting(self) -> None:
        """Kim and Sam are in and voting; the admin never answered."""
        self.answers(SAM, KIM)
        self.close_answers()
        assert self.state == "voting"

    def decided(self) -> None:
        self.voting()
        self.do(KIM, f"proposals/{proposal_ids(self.settings)[0]}/lock")
        assert self.state == "decided"

    @property
    def state(self) -> str:
        return rows(self.settings, EventRow)[0].state


@pytest.fixture
def call(admin: TestClient, provider: FakeProvider, clock: FakeClock, migrated: Settings) -> Call:
    return Call(admin, provider, clock, migrated)


# The order, by state -----------------------------------------------------------------------------


def test_while_answers_are_open_the_card_leads_with_your_answer(call: Call) -> None:
    call.answers(SAM, KIM)
    assert order(call.see(SAM)) == ["header", "answer", "going out", "who's in", "invite"]
    assert order(call.see(KIM)) == [
        "header", "answer", "going out", "who's in", "invite", "hand off", "close or call off",
    ]  # fmt: skip


def test_while_voting_the_card_leads_with_the_vote(call: Call) -> None:
    call.voting()
    assert order(call.see(SAM)) == ["header", "vote", "add", "who's in"]
    assert order(call.see(KIM)) == [
        "header", "vote", "add", "who's in", "hand off", "decision time", "close or call off",
    ]  # fmt: skip
    # The admin missed the answers, so joining late comes first.
    assert order(call.see("admin")) == ["header", "join late", "vote", "add", "who's in", "close or call off", "admin"]


def test_once_decided_the_card_leads_with_the_decision(call: Call) -> None:
    call.decided()
    assert order(call.see(SAM)) == ["header", "decision", "who's in"]
    assert order(call.see(KIM)) == ["header", "decision", "who's in", "hand off", "close or call off"]
    call.clock.advance(timedelta(hours=8))
    call.do(KIM, "done")
    for who in (SAM, KIM):
        assert order(call.see(who)) == ["header", "decision", "who's in"]


def test_today_and_the_swapped_card_have_the_pages_order(call: Call) -> None:
    call.voting()
    first = proposal_ids(call.settings)[0]
    swapped = call.do(SAM, f"proposals/{first}/vote", came_from="today")
    assert order(swapped) == order(call.see(SAM, "/")) == order(call.see(SAM))


def test_a_vote_keeps_its_buttons_id_so_focus_survives_the_swap(call: Call) -> None:
    call.voting()
    first = proposal_ids(call.settings)[0]
    button = f'id="event-{call.id}-proposals-{first}-vote"'
    assert button in call.see(SAM) and button in call.do(SAM, f"proposals/{first}/vote")
