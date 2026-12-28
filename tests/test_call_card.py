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
from dinnerbell.db.models import (
    AssignmentRow,
    CatalogItemRow,
    EventRow,
    MemberRow,
    OutboxRow,
    ProposalRow,
    TagRow,
    VoteRow,
)
from dinnerbell.domain import labels
from dinnerbell.services import lifecycle
from tests.conftest import invite, page, sign_in
from tests.support.clock import FakeClock
from tests.support.fake_oidc import FakeProvider
from tests.support.web import add_item, htmx, submit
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

    def nominate(self, who: str, place: str = "Taco Place") -> str:
        item = next(i.id for i in rows(self.settings, CatalogItemRow) if i.name == place)
        return self.do(who, "nominate", {"item_id": str(item)})

    def going_out_decided(self) -> None:
        """Kim and Sam would both go out to the one place nominated, so it's decided at once."""
        self.answers(SAM, KIM)
        self.nominate(SAM)
        self.do(KIM, "go-out", {"offered": "1"})
        self.close_answers()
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


# Called off --------------------------------------------------------------------------------------


def test_a_called_off_card_reads_as_off(call: Call) -> None:
    """The badge says so, the plan is one line, and nothing says who does what or how many eat."""
    call.decided()
    plan = words(call.see(SAM))
    assert "Picking up:" in plan and "eating" in plan
    call.do(KIM, "cancel", {"reason": "Snow day"})
    for who in (SAM, KIM, "admin"):
        html = call.see(who)
        text = words(html)
        assert '<span class="badge state state-cancelled">Called off</span>' in html
        assert "Called off by Kim." in text and "Snow day" in text
        assert re.search(r"The plan was (Siam Garden|Taco Place), pickup\.", text)
        assert 'class="decision"' not in html and "chip role" not in html
        assert "eating" not in text and "Who was in" in text and "Cancelled" not in text
    assert call.state == "cancelled"  # only the words changed


@pytest.mark.parametrize("chosen", [None, "delivery", "waited"])
def test_the_plan_that_was_names_a_way_only_once_it_stood(call: Call, chosen: str | None) -> None:
    """Noodle Bar does pickup and delivery. Called off while Kim could still choose, the plan was
    either; once she chose, or her time to choose ran out, it was that one."""
    call.as_("admin")
    add_item(call.client, "Noodle Bar", modes=["pickup", "delivery"])
    for who in (SAM, KIM):
        call.do(who, "offer", {"role": "order", "offered": "1"})
    call.voting()
    noodle = next(i.id for i in rows(call.settings, CatalogItemRow) if i.name == "Noodle Bar")
    proposal = next(p.id for p in rows(call.settings, ProposalRow) if p.item_id == noodle)
    if chosen == "delivery":
        call.do(KIM, f"proposals/{proposal}/way", {"mode": "delivery"})
    call.do(KIM, f"proposals/{proposal}/lock")
    stood = rows(call.settings, EventRow)[0].decided_mode
    if chosen == "waited":
        call.clock.advance(timedelta(minutes=20))
        tick(call.client, call.clock)
        assert rows(call.settings, AssignmentRow)
    call.do(KIM, "cancel")
    way = "pickup or delivery" if chosen is None else stood
    assert f"The plan was Noodle Bar, {way}." in words(call.see(SAM))


def test_a_call_called_off_before_a_decision_has_no_plan(call: Call) -> None:
    call.answers(SAM, KIM)
    call.do(KIM, "cancel")
    text = words(call.see(SAM))
    assert "The plan was" not in text and "Who was in" in text


def restart_button(html: str) -> tuple[str, str]:
    """The classes of **Start dinner again**, and what it asks first."""
    found = re.search(
        r'action="/events/\d+/restart"[^>]*hx-confirm="([^"]+)".*?<button[^>]*class="([^"]+)"', unescape(html), re.S
    )
    assert found is not None
    return found.group(2), found.group(1)


def test_starting_again_asks_first_and_does_what_it_says(call: Call) -> None:
    call.decided()
    call.do(KIM, "cancel")
    classes, asks = restart_button(call.see(SAM))
    assert classes == "button small" and asks == f"Start dinner again? {labels.RESTART_NOW}"
    again = call.do(SAM, "restart")
    assert call.state == "collecting"  # a new call to answer now
    assert not rows(call.settings, ProposalRow) and not rows(call.settings, AssignmentRow)  # the plan is cleared
    assert order(again)[:2] == ["header", "answer"] and "2 eating" in words(again)  # the answers stay


def test_starting_a_later_days_call_again_says_when_it_posts(call: Call) -> None:
    call.as_("admin")
    response = submit(call.client, "/events", {"slot": "lunch", "day": "2026-10-24"})
    call.id = int(response.headers["location"].rsplit("/", 1)[1])
    call.do("admin", "cancel")
    asks = restart_button(call.see("admin"))[1]
    assert asks == "Start lunch again? The call posts at its usual time on Sat Oct 24."
    assert "state-scheduled" in call.do("admin", "restart")


# Nothing with nothing in it ----------------------------------------------------------------------


def test_a_scheduled_call_has_no_empty_roster_or_admin_box(call: Call) -> None:
    call.as_("admin")
    response = submit(call.client, "/events", {"slot": "lunch", "day": "2026-10-24"})
    call.id = int(response.headers["location"].rsplit("/", 1)[1])
    assert order(call.see("admin")) == ["header", "close or call off"]


def test_an_on_your_own_card_shows_who_was_in_only_if_someone_was(call: Call) -> None:
    for who in ("admin", KIM, SAM):
        call.do(who, "respond", {"status": "out"})
    assert "who's in" in order(call.see(SAM))  # everyone's out, but answers are still open
    tick(call.client, call.clock)
    assert call.state == "abandoned" and order(call.see(SAM)) == ["header"]
    again = call.do("admin", "admin/rerun")
    assert "who's in" in order(again) and "Out" in words(again)


def test_one_person_in_still_shows_on_an_on_your_own_card(call: Call) -> None:
    call.do(SAM, "respond", {"status": "in"})
    call.close_answers()
    assert call.state == "abandoned" and "Who's in · 1 eating" in words(call.see(KIM))


def test_open_answers_show_outs_and_who_were_waiting_on(call: Call) -> None:
    call.do(SAM, "respond", {"status": "out"})
    text = words(call.see(SAM))
    assert "Who's in · 0 eating Sam Out" in text and "Waiting on admin, Kim." in text


def test_a_go_out_decision_has_no_role_form(call: Call) -> None:
    call.going_out_decided()
    html = call.see(KIM)
    assert "Change the plan" in html and 'name="at"' in html  # the time and the place still change
    assert f'action="/events/{call.id}/assignments"' not in html
    call.clock.advance(timedelta(hours=8))
    call.do(KIM, "done")
    assert "Change the plan" not in call.see(KIM)  # nothing left in it for her
    assert "Change the plan" in call.see("admin")  # an admin still corrects the place


def test_a_home_decision_keeps_its_role_form(call: Call) -> None:
    call.decided()
    assert f'action="/events/{call.id}/assignments"' in call.see(KIM)


# Going out, so far -------------------------------------------------------------------------------


def tally(html: str) -> str:
    found = re.search(r'<p class="small going-out-tally">(.*?)</p>', unescape(html), re.S)
    assert found is not None
    return re.sub(r"<[^>]+>", "", found.group(1))


def test_the_card_counts_each_way_so_far_and_says_who_breaks_a_tie(call: Call) -> None:
    call.do(SAM, "respond", {"status": "in"})
    call.do(KIM, "respond", {"status": "in"})
    rule = "The majority decides for everyone when answers close, and {}. Maybes and guests don't count."
    card = call.nominate(SAM)
    assert tally(card) == (
        f"So far, 1 would go out, and 1 would eat at home. {rule.format('whoever coordinates breaks a tie')}"
    )
    call.do(KIM, "coordinate")
    assert tally(call.see(SAM)).endswith(rule.format("Kim breaks a tie"))
    assert tally(call.see(KIM)).endswith(rule.format("you break a tie"))
    assert tally(call.see("admin")).endswith(rule.format("Kim breaks a tie"))


def test_a_coordinator_who_might_not_come_isnt_named_to_break_a_tie(call: Call) -> None:
    """A maybe is out when answers close, and stops coordinating, so someone else breaks the tie."""
    call.answers(SAM, KIM)
    call.nominate(SAM)
    call.do(KIM, "respond", {"status": "maybe"})
    for who in (SAM, KIM, "admin"):
        html = call.see(who)
        assert "and whoever coordinates breaks a tie." in tally(html)
        assert ("You're coordinating." if who == KIM else "Coordinator: Kim.") in words(html)
    assert "and you break a tie." in tally(call.do(KIM, "respond", {"status": "in"}))
    call.do(KIM, "respond", {"status": "maybe"})
    call.do("admin", "respond", {"status": "in"})
    kim = rows(call.settings, EventRow)[0].coordinator_id
    call.close_answers()
    assert kim is not None and rows(call.settings, EventRow)[0].coordinator_id != kim


def test_the_count_is_the_call_messages_and_leaves_out_maybes_and_guests(call: Call) -> None:
    call.answers(SAM, KIM)
    call.nominate(SAM)
    call.do("admin", "respond", {"status": "maybe"})
    call.do("admin", "go-out", {"offered": "1"})
    call.do(SAM, "guests", {"name": "Jo"})
    assert tally(call.see(SAM)).startswith("So far, 1 would go out, and 1 would eat at home.")
    posted = [r.payload for r in rows(call.settings, OutboxRow) if r.kind == "call_updated"][-1]
    assert (posted["going_out"], posted["at_home"]) == (1, 1)
    call.do("admin", "respond", {"status": "in"})
    assert tally(call.see(SAM)).startswith("So far, 2 would go out, and 1 would eat at home.")


# The tie -----------------------------------------------------------------------------------------


def tied(call: Call) -> None:
    """Sam nominated both places and would go out; Kim, who coordinates, would eat at home."""
    call.answers(SAM, KIM)
    call.nominate(SAM)
    call.nominate(SAM, "Siam Garden")
    call.close_answers()
    assert call.state == "voting" and rows(call.settings, EventRow)[0].going_out == "tied"


def test_a_tie_says_whats_happening(call: Call) -> None:
    """Nobody's voting yet, so the badge and the header say who chooses, and by when."""
    tied(call)
    for who, chooser in (
        (KIM, "You're coordinating, so you choose by 2:45 PM. Decision time: 3:15 PM."),
        (SAM, "Kim (coordinator) chooses by 2:45 PM. Decision time: 3:15 PM."),
        ("admin", "Kim (coordinator) chooses by 2:45 PM. Decision time: 3:15 PM."),
    ):
        html = call.see(who)
        text = words(html)
        assert '<span class="badge state state-voting">Home or out?</span>' in unescape(html)
        assert chooser in text and "Vote by" not in text and "Coordinator: " not in text
        assert "The answers tied: 1 would go out, and 1 would eat at home." in text
        assert "If nobody chooses in time, the household goes out." in text
        assert "Taco Place nominated by Sam" in text and "Siam Garden nominated by Sam" in text
        assert "Take back" not in text and ("Stay in" in text) is (who != SAM)
        blocks = order(html)
        assert blocks.index("tie") < blocks.index("who's in") and "vote" not in blocks
    chosen = call.do(KIM, "going-out", {"way": "home"})
    assert ">Voting</span>" in chosen and "Vote by" in chosen and "nominated by" not in chosen


def test_a_tie_with_nobody_coordinating(call: Call) -> None:
    tied(call)
    call.do("admin", "admin/coordinator", {"member_id": ""})
    assert "An admin chooses by 2:45 PM. Decision time: 3:15 PM. No coordinator yet." in words(call.see(SAM))


def test_moving_the_decision_time_during_a_tie_shows_and_is_true(call: Call) -> None:
    """The tie settles when the wait ends or at the decision time, whichever comes first. So the
    time to choose stays while the decision time moves after it, and moves with it before."""
    call.answers(SAM, KIM)
    call.nominate(SAM)
    call.nominate(SAM, "Siam Garden")
    call.clock.advance(timedelta(minutes=82))
    call.do(KIM, "close", {"window": "respond"})  # at 2:22, so the wait ends at 2:37
    for shift, choose, decide in (
        ("plus15", "2:37 PM", "3:30 PM"),
        ("minus15", "2:37 PM", "3:15 PM"),
        ("minus15", "2:37 PM", "3:00 PM"),
        ("minus15", "2:37 PM", "2:45 PM"),
        ("minus15", "2:30 PM", "2:30 PM"),
        ("plus15", "2:37 PM", "2:45 PM"),
        ("minus15", "2:30 PM", "2:30 PM"),
    ):
        mine = words(call.do(KIM, "decision-time", {"shift": shift}))
        assert f"You're coordinating, so you choose by {choose}. Decision time: {decide}." in mine
        assert f"Kim (coordinator) chooses by {choose}. Decision time: {decide}." in words(call.see(SAM))
    for minutes, going_out in ((7, "tied"), (1, "out")):  # 2:29, then 2:30
        call.clock.advance(timedelta(minutes=minutes))
        tick(call.client, call.clock)
        assert rows(call.settings, EventRow)[0].going_out == going_out


def earlier_asks(html: str) -> str:
    """What the coordinator's **-15 min** asks first."""
    (asks,) = re.findall(r'action="/events/\d+/decision-time"[^>]*hx-confirm="([^"]+)"', unescape(html))
    return asks


def test_moving_the_decision_time_into_the_past_during_a_tie_does_what_it_asks(call: Call) -> None:
    tied(call)
    assert earlier_asks(call.see(KIM)) == (
        "Move the decision time 15 minutes earlier? If the new time has already passed, nobody can choose any more, "
        "and the household goes out. If voting has already started, it closes instead, and the votes so far "
        "decide the plan."
    )
    call.do(KIM, "decision-time", {"shift": "minus15"})
    call.do(KIM, "decision-time", {"shift": "minus15"})
    call.clock.advance(timedelta(minutes=10))
    gone = call.do(KIM, "decision-time", {"shift": "minus15"})  # from 2:45 to 2:30, at 2:40
    assert rows(call.settings, EventRow)[0].going_out == "out" and "Places to eat out" in gone
    assert earlier_asks(gone) == labels.web_confirm(labels.EARLIER_TITLE, labels.EARLIER_CLOSES)  # a vote again


def heard(html: str) -> str:
    """What a screen reader hears once the card is swapped in."""
    (said,) = re.findall(r'data-announce="([^"]*)"', unescape(html))
    return said


OUT_NOW = "The time to choose is up, and the household is going out."


@pytest.mark.parametrize("who", [KIM, "admin"])
def test_moving_the_decision_time_during_a_tie_is_heard_as_what_it_did(call: Call, who: str) -> None:
    """The coordinator's buttons, and the admin's under **Admin**. Nobody's voting, so neither says so."""
    tied(call)

    def move(shift: str) -> str:
        path, window = ("decision-time", {}) if who == KIM else ("admin/deadline", {"window": "vote"})
        return heard(call.do(who, path, {"shift": shift} | window))

    assert move("plus15") == "The decision time is 15 minutes later."  # 3:30
    assert move("plus30") == "The decision time is 30 minutes later."  # 4:00
    for _ in range(5):
        assert move("minus15") == "The decision time is 15 minutes earlier."  # to 2:45
    call.clock.advance(timedelta(minutes=10))
    assert move("minus15") == OUT_NOW  # to 2:30, at 2:40
    assert rows(call.settings, EventRow)[0].going_out == "out" and call.state == "voting"
    assert move("plus15") == "Voting closes 15 minutes later."  # a vote among the places now


def test_a_card_left_open_across_the_choice_warns_of_what_the_move_does(call: Call) -> None:
    """An admin chooses before Kim's card refreshes. Her -15 min still works, and closes the vote."""
    tied(call)
    asked = earlier_asks(call.see(KIM))
    call.do("admin", "going-out", {"way": "home"})
    call.clock.advance(timedelta(minutes=35))  # 3:05, ten minutes before the vote closes
    assert "it closes instead, and the votes so far decide the plan." in asked
    assert heard(call.do(KIM, "decision-time", {"shift": "minus15"})) == "Voting closed."
    assert call.state == "decided"


def test_an_admin_closing_a_tie_now_is_heard_as_going_out(call: Call) -> None:
    tied(call)
    assert heard(call.do("admin", "admin/deadline", {"window": "vote", "shift": "close"})) == OUT_NOW


def test_only_the_coordinators_earlier_move_asks_first(call: Call) -> None:
    """An admin's moves, under **Admin**, happen at once (spec 11)."""
    tied(call)
    assert earlier_asks(call.see(KIM)).startswith(labels.EARLIER_TITLE_TIED)
    admins = unescape(call.see("admin"))
    assert 'value="minus15"' in admins and labels.EARLIER_TITLE_TIED not in admins


def test_every_control_on_the_tie_card_has_its_own_id(call: Call) -> None:
    """HTMX puts focus back by ID, so **Go out** and **Stay in** can't share one."""
    tied(call)
    for who in (KIM, SAM, "admin"):
        for path in (f"/events/{call.id}", "/", f"/events/{call.id}/card?from=today"):
            ids = re.findall(r'\sid="([^"]+)"', call.see(who, path))
            assert len(ids) == len(set(ids)), sorted(i for i in ids if ids.count(i) > 1)
    html = call.see(KIM)
    for way, label in (("out", "Go out"), ("home", "Stay in")):
        assert re.search(rf'id="event-{call.id}-going-out-{way}"[^>]*>{label}<', html)


def test_a_count_that_no_longer_ties_isnt_shown_as_the_tie(call: Call) -> None:
    """Sam's account is deactivated while Kim chooses. The tie stands, but the count is now 0 to 1,
    which the card can't call a tie."""
    tied(call)
    assert "The answers tied: 1 would go out, and 1 would eat at home." in words(call.see(KIM))
    sam = next(m.id for m in rows(call.settings, MemberRow) if m.email == SAM)
    call.as_("admin")
    assert submit(call.client, f"/admin/members/{sam}/deactivate", {}).status_code == 303
    text = words(call.see(KIM))
    assert "The answers tied. If nobody chooses in time" in text and "would eat at home" not in text


def test_a_tie_lists_a_place_that_no_longer_fits(call: Call) -> None:
    """FR-29: a place missing from the list would say someone vetoes it. Kim vetoes one of Sam's
    two places, after he nominates it or during the tie, and the card reads as it would anyway."""
    call.answers(SAM, KIM)
    call.nominate(SAM)
    call.nominate(SAM, "Siam Garden")
    thai, mexican = (next(t.id for t in rows(call.settings, TagRow) if t.name == n) for n in ("Thai", "Mexican"))
    veto(call, KIM, thai)
    call.close_answers()
    assert len([p for p in rows(call.settings, ProposalRow) if p.mode == "dine_in"]) == 1  # the vote leaves it out
    before = call.see(SAM)
    assert "Taco Place nominated by Sam" in words(before) and "Siam Garden nominated by Sam" in words(before)
    veto(call, KIM, mexican)
    assert words(call.see(SAM)) == words(before)


def veto(call: Call, who: str, tag: int) -> None:
    call.as_(who)
    assert submit(call.client, "/preferences/stance", {"target": f"tag:{tag}", "level": "veto"}).status_code < 400


# You, to the coordinator -------------------------------------------------------------------------


def test_the_header_says_you_to_the_coordinator(call: Call) -> None:
    call.voting()
    assert "You're coordinating." in words(call.see(KIM)) and "Coordinator: Kim" not in words(call.see(KIM))
    for who in (SAM, "admin"):
        assert "Coordinator: Kim." in words(call.see(who)) and "You're coordinating" not in words(call.see(who))


def test_the_header_stops_saying_youre_coordinating_once_its_over(call: Call) -> None:
    call.decided()
    call.clock.advance(timedelta(hours=8))
    assert "You coordinated." in words(call.do(KIM, "done"))


def test_the_header_of_a_called_off_call_says_you_were_coordinating(call: Call) -> None:
    call.voting()
    assert "Called off by Kim. You were coordinating." in words(call.do(KIM, "cancel"))


def test_choosing_roles_says_you_to_the_coordinator(call: Call) -> None:
    """Two people can pick up, so Kim is asked who does."""
    call.do("admin", "respond", {"status": "in"})
    call.do("admin", "offer", {"role": "pickup", "offered": "1"})
    call.decided()
    ask = "who orders and who picks it up"
    assert f"Choose {ask} by 2:45 PM. If you don't, the first people who offered do them." in words(call.see(KIM))
    for who in (SAM, "admin"):
        assert f"Kim is choosing {ask} until 2:45 PM. If they don't," in words(call.see(who))


def test_a_go_out_decision_says_who_coordinates_once(call: Call) -> None:
    call.going_out_decided()
    for who, said in ((KIM, "You're coordinating."), (SAM, "Coordinator: Kim."), ("admin", "Coordinator: Kim.")):
        text = words(call.see(who))
        assert said in text and "Kim coordinates" not in text
        assert "Coordinating: Kim" not in text
        assert labels.EATING_OUT in text


def test_a_done_go_out_call_is_in_the_past_tense(call: Call) -> None:
    call.going_out_decided()
    call.clock.advance(timedelta(hours=8))
    text = words(call.do(KIM, "done"))
    assert labels.ATE_OUT in text and "Dinner was at" in text
    assert labels.EATING_OUT not in text


# Coordinating isn't a toggle ---------------------------------------------------------------------


@pytest.mark.parametrize("state", ["collecting", "voting"])
def test_ill_coordinate_has_a_row_of_its_own(call: Call, state: str) -> None:
    if state == "voting":
        call.voting()
        call.do("admin", "admin/coordinator", {"member_id": ""})
    html = unescape(call.see(SAM))
    row = html.split(f'aria-labelledby="event-{call.id}-coordinating">')[1].split("</div>")[0]
    assert re.findall(r"<button[^>]*>([^<]+)<", row) == ["I'll coordinate"] and "aria-pressed" not in row
    assert f'id="event-{call.id}-coordinate" class="button small"' in row
    assert f"{labels.COORDINATE_ASK} {labels.COORDINATE_HINT}" in words(html)
    for offers in re.findall(r'<div class="button-row roles"[^>]*>(.*?)</div>', html, re.S):
        assert "coordinate" not in offers
    claimed = unescape(call.do(SAM, "coordinate"))
    assert "You're coordinating." in words(claimed) and labels.COORDINATE_HINT not in claimed


# Voting for more than one ------------------------------------------------------------------------

VOTE_MANY = "Vote for every one you'd eat. Most votes wins at 3:15 PM, unless it's decided sooner."


def test_the_vote_says_to_vote_for_every_one_youd_eat(call: Call) -> None:
    """Only whoever can vote reads it: the admin missed the answers, and has to join first."""
    call.voting()
    assert VOTE_MANY in words(call.see(SAM)) and VOTE_MANY in words(call.see(KIM))
    assert "Vote for every one" not in words(call.see("admin"))
    assert VOTE_MANY in words(call.do("admin", "join-late"))
    for proposal in proposal_ids(call.settings):
        call.do(SAM, f"proposals/{proposal}/vote")
    assert len(rows(call.settings, VoteRow)) == 2  # it's true: both votes stand
    moved = words(call.do(KIM, "decision-time", {"shift": "plus15"}))
    assert "Most votes wins at 3:30 PM" in moved


def test_a_vote_opened_the_day_before_says_which_day_it_closes(call: Call) -> None:
    """Posted early and closed early, tomorrow's vote still runs until tomorrow (FR-3)."""
    call.as_("admin")
    response = submit(call.client, "/events", {"slot": "lunch", "day": "2026-10-23", "post_now": "1"})
    call.id = int(response.headers["location"].rsplit("/", 1)[1])
    call.answers(SAM, KIM)
    closed = words(call.do(KIM, "close", {"window": "respond"}))
    assert re.search(r"Most votes wins at \d+:\d\d [AP]M Fri Oct 23, unless it's decided sooner\.", closed)


# A typed place -----------------------------------------------------------------------------------


def typed_hint(html: str) -> tuple[str, list[str]]:
    """What the typed name's field is described by, and where its links go."""
    html = unescape(html)
    field = re.search(r'name="free_text"[^>]*aria-describedby="([^"]+)"', html)
    assert field is not None
    (hint,) = re.findall(rf'<p class="small muted" id="{field.group(1)}">(.*?)</p>', html, re.S)
    return re.sub(r"<[^>]+>", "", hint), re.findall(r'href="([^"]+)"', hint)


RESTAURANT, HOME_MEAL = "/catalog/new?kind=restaurant", "/catalog/new?kind=home"


def need(call: Call, guest: str = "Jo") -> None:
    """Someone with a dietary need joins the call."""
    call.as_("admin")
    assert add_item(call.client, "Green Bowl", cuisines="Thai", new_tags="nut-free", new_tags_kind="dietary")
    tag = next(t.id for t in rows(call.settings, TagRow) if t.name == "nut-free")
    call.do(KIM, "guests", {"name": guest, "needs": str(tag)})


def test_nominating_says_why_a_typed_place_can_be_refused(call: Call) -> None:
    """The line is the same with and without a need on the call (FR-29), and it's true: the new
    place is refused only once someone has a need, and a name the catalog has goes by its tags."""
    call.answers(SAM, KIM)
    said, links = typed_hint(call.see(SAM))
    assert said.startswith("A place that isn't in the catalog has no dietary tags, so it's refused if")
    assert links == [RESTAURANT] and call.client.get(RESTAURANT).status_code == 200
    thai = next(str(t.id) for t in rows(call.settings, TagRow) if t.name == "Thai")
    call.do(SAM, "nominate", {"free_text": "Noodle Bar", "cuisine_id": thai})

    need(call)
    assert typed_hint(call.see(SAM)) == (said, links)
    call.as_(SAM)
    typed = {"free_text": "Curry Corner", "cuisine_id": thai, "run": "1"}
    refused = htmx(call.client, f"/events/{call.id}/nominate", typed)
    assert refused.status_code == 409 and lifecycle.DOESNT_FIT in page(refused)
    assert typed_hint(refused.text) == (said, links)
    assert "Green Bowl nominated by Sam" in words(call.do(SAM, "nominate", {"free_text": "green bowl"}))


def test_adding_to_the_vote_says_it_too(call: Call) -> None:
    call.voting()
    said, links = typed_hint(call.see(SAM))
    assert said.startswith("A place or dish that isn't in the catalog has no dietary tags")
    assert links == [RESTAURANT, HOME_MEAL]
    assert typed_hint(call.see("admin")) == (said, links)  # joining late to add one


def test_adding_a_place_to_go_out_links_only_the_restaurant_form(call: Call) -> None:
    call.answers(SAM, KIM)
    call.nominate(SAM)
    call.nominate(SAM, "Siam Garden")
    call.do(KIM, "go-out", {"offered": "1"})
    call.close_answers()
    html = call.see(SAM)
    assert "Places to eat out" in html and typed_hint(html)[1] == [RESTAURANT]


def test_changing_the_place_isnt_held_to_needs_so_says_nothing(call: Call) -> None:
    call.decided()
    html = call.see(KIM)
    assert 'name="new_place"' in html and "dietary tags" not in html


# Feedback on Today -------------------------------------------------------------------------------


def how_was_it(html: str) -> str | None:
    """Where the card's own feedback button goes, or None without one."""
    card = html.split('<section class="card event', 1)[1].split("</section>", 1)[0]
    found = re.findall(r'<a class="button small" href="(/history/meals/\d+/feedback[^"]*)">([^<]+)</a>', card)
    assert len(found) <= 1
    return found[0][0] if found else None


def eaten(call: Call, came_from: str = "today") -> str:
    """The call is decided, and past its meal time Kim marks it done; the card she gets back."""
    call.decided()
    call.clock.advance(timedelta(hours=8))
    return call.do(KIM, "done", came_from=came_from)


def test_a_done_call_on_today_asks_how_it_was_and_saving_returns_there(call: Call) -> None:
    swapped = eaten(call)
    link = how_was_it(call.see(KIM, "/"))
    assert link == "/history/meals/1/feedback?from=today"
    # The same once Mark done swaps the card in, and when Sam's open page polls it.
    assert how_was_it(swapped) == link
    assert how_was_it(call.see(SAM, f"/events/{call.id}/card?from=today")) == link

    form = call.see(SAM, link)
    assert f'<a href="/#event-{call.id}">← Today</a>' in form and 'name="from" value="today"' in form
    saved = submit(call.client, "/history/meals/1/feedback", {"rating": "loved", "from": "today"})
    assert saved.status_code == 303 and saved.headers["location"] == f"/?notice=feedback&call={call.id}#feedback-notice"
    today = call.see(SAM, "/")
    assert how_was_it(today) == link and "Change your feedback" in today
    assert "Change your feedback" not in call.see(KIM, "/")  # Sam's answer is Sam's


def test_only_whoever_ate_is_asked_and_only_while_feedback_is_open(call: Call) -> None:
    call.decided()
    assert how_was_it(call.see(SAM, "/")) is None  # not eaten yet
    call.clock.advance(timedelta(hours=8))
    call.do(KIM, "done")
    assert "state-done" in call.see("admin", "/") and how_was_it(call.see("admin", "/")) is None
    polled = f"/events/{call.id}/card?from=today"
    assert how_was_it(call.see(SAM, polled)) is not None
    call.clock.advance(timedelta(days=8))
    assert how_was_it(call.see(SAM, polled)) is None


def test_the_calls_own_page_asks_once_under_the_card(call: Call) -> None:
    swapped = eaten(call, came_from="event")
    html = call.see(KIM)
    assert how_was_it(swapped) is None and how_was_it(html) is None
    assert html.count("/history/meals/1/feedback?from=event") == 1


@pytest.mark.parametrize("came_from", ["//evil.com", "https://x", "/admin", "Today", ""])
def test_feedback_returns_only_to_a_page_it_knows(call: Call, came_from: str) -> None:
    eaten(call)
    call.as_(SAM)
    form = call.client.get("/history/meals/1/feedback", params={"from": came_from}).text
    assert 'name="from" value="history"' in form and "← History</a>" in form
    saved = submit(call.client, "/history/meals/1/feedback", {"rating": "loved", "from": came_from})
    assert saved.headers["location"].startswith("/history?")


def test_an_offer_someone_ate_asks_on_today_too(call: Call) -> None:
    call.as_(KIM)
    offer = {"slot": "lunch", "day": "2026-10-23", "mode": "pickup", "at": "12:00", "capacity": "2", "item_id": "1"}
    call.id = int(submit(call.client, "/offers", offer).headers["location"].rsplit("/", 1)[1])
    call.do(SAM, "join", {"guests": "0"})
    call.clock.advance(timedelta(days=1))
    tick(call.client, call.clock)
    card = call.do(KIM, "done", came_from="today")
    assert how_was_it(card) is not None
    assert how_was_it(call.see(SAM, f"/events/{call.id}/card?from=today")) is not None
