# SPDX-License-Identifier: AGPL-3.0-or-later
"""Block Kit rendering (spec 13.10, "Channel" row): golden files for every notification, modal,
and Home tab sample, Slack's limits, escaping, and truncation.

The golden files live in tests/golden/slack/. After an intended change to a message, rewrite
them and review the diff:

    DINNERBELL_UPDATE_GOLDEN=1 uv run pytest tests/test_slack_blocks.py
"""

from __future__ import annotations

import itertools
import json
import os
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest

from dinnerbell.channels.slack import blocks as bk
from dinnerbell.channels.slack import preview as samples
from dinnerbell.channels.slack.messages import MAX_PROPOSALS, Message, RenderContext, render, your_answer
from dinnerbell.channels.slack.messages import labelled as labelled_message
from dinnerbell.channels.slack.views import HomeLinks, home_view
from dinnerbell.domain import notifications as note
from dinnerbell.domain.catalog import ItemKind, Mode
from dinnerbell.domain.events import EventState, ProposalSource, RoleOffer, Status
from dinnerbell.domain.meals import Slot
from dinnerbell.main import main
from dinnerbell.services.event_views import EventView, TodayView
from dinnerbell.services.stats import MemberStats
from tests.support.blockkit import check_message, check_view

GOLDEN = Path(__file__).parent / "golden" / "slack"
UPDATE = os.environ.get("DINNERBELL_UPDATE_GOLDEN") == "1"
CTX = RenderContext(samples.BASE_URL, samples.DIRECTORY)


def as_json(payload: object) -> str:
    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


@pytest.mark.parametrize("kind", samples.KINDS)
def test_golden(kind: str) -> None:
    payload = samples.preview(kind)
    if kind in samples.VIEWS:
        check_view(payload)
    else:
        check_message(payload)
    path = GOLDEN / f"{kind}.json"
    if UPDATE:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(as_json(payload))
    assert path.exists(), f"no golden file for {kind}; run with DINNERBELL_UPDATE_GOLDEN=1"
    assert path.read_text() == as_json(payload), f"{kind} changed; review, then DINNERBELL_UPDATE_GOLDEN=1"


LABELLED = (
    "call_opened",
    "proposals_ready",
    "decision_made",
    "response_reminder",
    "home",
    "home_empty",
    "your_answer_roles",
    "your_answer_moved_on",
    "your_answer_started_again",
    "response_reminder_answered",
    "response_reminder_moved_on",
    "home_guest",
    "your_answer_as_guest",
    "your_answer_inviter",
    "guest_invited",
)


def labelled(kind: str) -> dict[str, object]:
    """Sample ``kind`` from an instance labelled TEST (ADR 0006)."""
    if kind == "home_guest":
        return samples.guest_home(label="TEST")
    if kind in samples.VIEWS:
        today = TodayView(samples.DAY, [samples.COLLECTING_VIEW] if kind == "home" else [], tuple(Slot))
        return home_view(today, HomeLinks(samples.BASE_URL), label="TEST")
    if kind.startswith("your_answer"):
        return samples.CARDS[kind](replace(CTX, label="TEST"))
    if kind in samples.CARDS:  # the reminder after a tap, as Interactions labels it
        return labelled_message(Message(**samples.CARDS[kind](CTX)), replace(CTX, label="TEST")).payload()
    return render(samples.NOTIFICATIONS[kind](), replace(CTX, label="TEST")).payload()


@pytest.mark.parametrize("kind", LABELLED)
def test_labelled_golden(kind: str) -> None:
    payload = labelled(kind)
    if kind in samples.VIEWS:
        check_view(payload)
    else:
        check_message(payload)
    path = GOLDEN / "labelled" / f"{kind}.json"
    if UPDATE:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(as_json(payload))
    assert path.exists(), f"no labelled golden file for {kind}; run with DINNERBELL_UPDATE_GOLDEN=1"
    assert path.read_text() == as_json(payload), f"labelled {kind} changed; review, then DINNERBELL_UPDATE_GOLDEN=1"
    unlabelled = samples.preview(kind)
    if kind in samples.VIEWS:
        assert payload["blocks"][1:] == unlabelled["blocks"][1:]  # only the header differs
    else:
        assert payload == {**unlabelled, "blocks": [bk.instance_banner("TEST"), *unlabelled["blocks"]]}


def test_call_off_modal_samples_carry_what_interactions_write() -> None:
    """The Call it off and Close now samples name a run, as the app's own modals do."""
    from dinnerbell.channels.slack import ids
    from dinnerbell.domain.events import Window

    windows = {"cancel_modal": None, "cancel_modal_decided": None, "close_modal": Window.RESPOND}
    for kind, window in (windows | {"close_modal_vote": Window.VOTE}).items():
        origin = ids.ViewOrigin.decode(samples.preview(kind)["private_metadata"])
        assert (origin.run, origin.window) == (1, window), kind


def test_every_notification_kind_has_a_sample_and_no_stale_goldens() -> None:
    sampled = {samples.NOTIFICATIONS[k]().kind for k in samples.NOTIFICATIONS}
    assert sampled == set(note.NOTIFICATION_TYPES)
    stale = {p.stem for p in GOLDEN.glob("*.json")} - set(samples.KINDS)
    assert stale == set()
    assert {p.stem for p in (GOLDEN / "labelled").glob("*.json")} == set(LABELLED)


def test_direct_messages_and_channel_posts_differ_where_they_should() -> None:
    reminder = samples.preview("response_reminder")
    assert "Hi Kim!" in reminder["blocks"][0]["text"]["text"]
    assert "<@" not in json.dumps(reminder)  # a DM never pings anyone
    opened = samples.preview("call_opened")
    assert "<@U01ALEX> <@U03KIM> Lee <@U02SAM>" in opened["blocks"][1]["text"]["text"]  # Lee has no Slack user
    assignment = samples.preview("assignment_made")
    assert "*You're cooking dinner" in assignment["blocks"][0]["text"]["text"]


def test_links_point_at_the_event_page() -> None:
    payload = json.dumps(samples.preview("decision_made"))
    assert "https://dinnerbell.example.com/events/7" in payload
    assert samples.preview("call_updated", "https://food.home.test")["blocks"][-1]["elements"][-2]["url"] == (
        "https://food.home.test/events/7"
    )


def test_buttons_follow_the_state() -> None:
    def action_ids(kind: str) -> list[str]:
        payload = samples.preview(kind)
        return [e["action_id"] for b in payload["blocks"] if b["type"] == "actions" for e in b["elements"]]

    # While responses are open, the call offers only Answer, and Away until… for whoever taps it
    # (FR-63); the choices are on each card (#52).
    assert action_ids("call_updated") == ["answer", "away", "link_event", "call_menu"]
    assert action_ids("call_opened") == ["answer", "away", "link_event", "call_menu"]
    # A member with a window gets I'm back in its place, wherever their answers are (FR-63).
    assert "away_back" in action_ids("your_answer_away") and "away" not in action_ids("your_answer_away")
    assert "away_back" in action_ids("home_away")
    # While voting, anyone who missed the answers can join late (#76).
    assert action_ids("call_updated_voting") == ["join_late", "link_event", "call_menu"]  # Alex coordinates already
    assert action_ids("call_updated_voting_no_coordinator") == [
        "join_late",
        "call_coordinate",
        "link_event",
        "call_menu",
    ]
    assert action_ids("your_answer_join_late") == ["join_late", "link_event"]
    late_roles = ["card_offer_cook", "card_withdraw_pickup", "card_offer_order"]
    assert action_ids("your_answer_late") == [*late_roles, "link_event"]
    assert action_ids("your_answer_taken_off") == ["link_event"]  # the coordinator switched her off
    assert action_ids("home_voting_join_late")[:2] == ["join_late", "link_event"]  # then Home's start buttons
    assert action_ids("proposals_updated") == ["vote", "pick_menu"] * 3 + ["add_proposal", "link_event"]
    assert action_ids("proposals_updated_closed") == ["link_event"]
    assert action_ids("decision_made") == ["mark_done", "adjust", "link_event", "cancel_call"]
    assert action_ids("decision_made_by_vote") == [
        "mark_done",
        "adjust",
        "link_item",
        "link_order",
        "link_event",
        "cancel_call",
    ]
    # Adjust is the coordinator's (spec 5.7): on Home only for them, on the vacated role's message
    # only when it's to them, and never on a done meal.
    assert "adjust" not in action_ids("home_decided")
    assert action_ids("home_decided_coordinator")[:3] == ["adjust", "cancel_call", "link_event"]
    assert action_ids("role_vacated") == ["adjust", "link_event"]
    assert action_ids("role_vacated_admin") == ["link_event"]
    assert "adjust" not in action_ids("decision_updated_assign_roles")  # nobody coordinates, so nobody may
    assert action_ids("decision_updated_done") == ["feedback", "link_event"]  # How was it? (FR-47)
    assert action_ids("feedback_reminder") == ["feedback", "link_event"]
    assert action_ids("decision_updated_cancelled") == ["link_event"]
    for kind in ("call_updated_done", "call_updated_abandoned", "call_updated_cancelled"):
        assert {"call_menu", "cancel_call"}.isdisjoint(action_ids(kind))


def test_the_call_menu_offers_what_the_state_allows() -> None:
    """Everyone sees the same ⋯ menu, so it follows the call's state, not the person (FR-56)."""

    def menu(kind: str) -> list[tuple[str, str]]:
        (found,) = [
            e
            for b in samples.preview(kind)["blocks"]
            if b["type"] == "actions"
            for e in b["elements"]
            if e["type"] == "overflow"
        ]
        assert found["action_id"] == "call_menu" and "confirm" not in found  # Slack can't confirm one option
        return [(o["text"]["text"], o["value"]) for o in found["options"]]

    def lone_button(kind: str) -> dict[str, object]:
        blocks = samples.preview(kind)["blocks"]
        assert "overflow" not in json.dumps(blocks)
        (found,) = [
            e for b in blocks if b["type"] == "actions" for e in b["elements"] if e["action_id"] == "cancel_call"
        ]
        return {"text": found["text"]["text"], "value": found["value"], "style": found.get("style")}

    assert menu("call_updated") == [("Call it off", "cancel:7:1"), ("Start the vote now", "close:7:1")]
    assert menu("call_updated_voting") == [
        ("Call it off", "cancel:7:1"),
        ("Decide now", "close:7:1"),
        ("Move the decision time", "move:7:1"),  # #198
    ]
    # Once decided, Call it off is the only option left: a plain button, never a one-option menu.
    called_off = {"text": "Call it off", "value": "cancel:7:1", "style": None}
    assert lone_button("call_updated_decided") == lone_button("decision_made") == called_off
    rerun = render(note.CallUpdated(replace(samples.VOTING, run=2)), CTX)
    assert all(f"{c}:7:2" in json.dumps(rerun.payload()) for c in ("cancel", "close", "move"))
    scheduled = render(note.CallUpdated(samples.event(EventState.SCHEDULED)), CTX)
    assert "call_menu" not in json.dumps(scheduled.payload())  # never posted, but just in case


def test_a_called_off_decision_says_who_and_why_escaped() -> None:
    struck = samples.preview("decision_updated_cancelled")["blocks"][0]["text"]["text"]
    assert struck == "*Dinner decision · Thursday, Oct 22*\n~Sam's Tacos~ Called off by Alex. “Pizza at Grandma's”"
    sneaky = replace(samples.CANCELLED, ended_by=note.PersonInfo(9, "<!here>"), end_note="<@U02SAM> & co")
    message = render(note.DecisionUpdated(sneaky, samples.DECISION), CTX)
    check_message(message.payload())
    assert (
        message.blocks[0]["text"]["text"]
        == "*Dinner decision · Thursday, Oct 22*\n~Sam's Tacos~ Called off by &lt;!here&gt;. “&lt;@U02SAM&gt; &amp; co”"
    )


def test_a_reason_cant_break_the_strike_through() -> None:
    """Beside ``~item~``, a reason's own mrkdwn markers could end or restyle the strike."""
    marked = replace(samples.CANCELLED, end_note="~*Grandma's*~ _pizza_ `now`")
    decision = render(note.DecisionUpdated(marked, samples.DECISION), CTX)
    check_message(decision.payload())
    assert (
        decision.blocks[0]["text"]["text"]
        == "*Dinner decision · Thursday, Oct 22*\n~Sam's Tacos~ Called off by Alex. “Grandma's pizza now”"
    )
    call = render(note.CallUpdated(marked), CTX)  # the call message keeps the reason as written
    assert call.blocks[1]["text"]["text"] == "Called off by Alex. “~*Grandma's*~ _pizza_ `now`”"


# Escaping and limits -------------------------------------------------------------------------------


def test_user_text_is_escaped() -> None:
    evil = note.PersonInfo(9, "<!channel> & <@U0BOSS>")
    entry = note.RosterEntry(evil, Status.IN, note="<https://evil.example|click> *bold*", suggestions=("<!here>",))
    message = render(note.CallUpdated(samples.event(), (entry,), (), 1), CTX)
    check_message(message.payload())
    text = json.dumps(message.payload())
    assert "<!channel>" not in text and "<!here>" not in text and "<https://evil" not in text
    assert "&lt;!channel&gt; &amp; &lt;@U0BOSS&gt;" in text
    proposal = replace(samples.PROPOSALS[2])
    assert "Taqueria &lt;Lupita&gt; &amp; Co" in json.dumps(
        render(note.ProposalsReady(samples.VOTING, (proposal,)), CTX).payload()
    )


def test_a_reply_with_a_link_keeps_it_and_plain_words_are_escaped() -> None:
    """#193: a reply built with ``link`` reaches Slack as a link, on Home too; text that isn't
    ``Mrkdwn``, which may quote what someone typed, is escaped as before."""
    reply = bk.Mrkdwn(f"Add something on {bk.link('https://db.example/catalog', 'the catalog')} first.")
    assert bk.as_mrkdwn(reply) == "Add something on <https://db.example/catalog|the catalog> first."
    typed = "<https://evil.example|click> <!channel> & co"
    assert bk.as_mrkdwn(typed) == "&lt;https://evil.example|click&gt; &lt;!channel&gt; &amp; co"
    today, links = TodayView(date(2026, 10, 22), [], tuple(Slot)), HomeLinks("https://db.example")
    linked = home_view(today, links, reply)
    check_view(linked)
    assert linked["blocks"][1]["text"]["text"] == "*Add something on <https://db.example/catalog|the catalog> first.*"
    plain = home_view(today, links, typed)
    assert plain["blocks"][1]["text"]["text"] == "*&lt;https://evil.example|click&gt; &lt;!channel&gt; &amp; co*"
    cut = home_view(today, links, bk.Mrkdwn("x" * 480 + bk.link("https://db.example/catalog", "the catalog")))
    assert cut["blocks"][1]["text"]["text"] == "*" + "x" * 480 + "…*"  # never half a link


def test_a_huge_roster_and_long_names_stay_within_slacks_limits() -> None:
    long = "N" * 80
    roster = tuple(
        note.RosterEntry(
            note.PersonInfo(i, f"{long}{i}"),
            Status.IN,
            guests=20,
            guest_needs=("Vegetarian", "Gluten-free"),
            eat_from=time(17, 0),
            eat_until=time(21, 0),
            offers=tuple(RoleOffer),
            suggestions=("S" * 100,) * 3,
            note="& <" * 66,
        )
        for i in range(60)
    )
    event = replace(samples.event(), coordinator=note.PersonInfo(1, long))
    message = render(note.CallUpdated(event, roster, roster and (), head_count=1260), CTX)
    check_message(message.payload())
    assert message.blocks[2]["text"]["text"].endswith("…and more on the web.")


def test_more_proposals_than_the_cap_are_listed_on_the_web() -> None:
    item = note.ItemInfo(None, "P" * 100, ItemKind.RESTAURANT, url="https://x.example/" + "a" * 2900)
    proposals = tuple(
        note.ProposalInfo(100 + i, i, item, Mode.PICKUP, ("R" * 300,) * 5, ProposalSource.MEMBER) for i in range(14)
    )
    message = render(note.ProposalsUpdated(samples.VOTING, proposals, 3), CTX)
    check_message(message.payload())
    sections = [b for b in message.blocks if b.get("block_id", "").startswith("proposal-") and b["type"] == "section"]
    assert len(sections) == MAX_PROPOSALS
    assert any("4 more proposals" in json.dumps(b) for b in message.blocks)
    # The label's block fits too: the biggest message leaves room for it, so the footer stays.
    assert len(message.blocks) < bk.MAX_MESSAGE_BLOCKS
    labelled = render(note.ProposalsUpdated(samples.VOTING, proposals, 3), replace(CTX, label="TEST"))
    assert labelled.blocks == [bk.instance_banner("TEST"), *message.blocks]


def test_a_cancelled_decision_strikes_the_item() -> None:
    message = render(note.DecisionUpdated(samples.event(EventState.CANCELLED), samples.DECISION), CTX)
    assert message.blocks[0]["text"]["text"].split("\n")[1].startswith("~Sam's Tacos~")


def test_clip_mrkdwn_never_splits_a_link_or_an_escape() -> None:
    assert bk.clip_mrkdwn("abc <@U0123> def", 9) == "abc …"
    assert bk.clip_mrkdwn("abc &amp; def", 7) == "abc …"
    assert bk.clip_mrkdwn("short", 10) == "short"
    assert bk.clip("abcdef", 4) == "abc…"


def test_join_lines_stops_before_the_limit() -> None:
    assert bk.join_lines(["a", "b"]) == "a\nb"
    joined = bk.join_lines(["x" * 50] * 10, limit=120, more="…more")
    assert joined.endswith("…more") and len(joined) <= 120


def test_safe_url_only_allows_http() -> None:
    assert bk.safe_url("javascript:alert(1)") is None
    assert bk.safe_url("https://a.example/x|y>z") == "https://a.example/x%7Cy%3Ez"
    assert bk.safe_url("https://a.example/" + "a" * 3000) is None
    assert bk.safe_url(None) is None
    assert bk.link("ftp://x.example", "<b>") == "&lt;b&gt;"


def test_times_and_days() -> None:
    assert [bk.clock(time(h, m)) for h, m in ((0, 5), (9, 0), (12, 0), (17, 15), (23, 59))] == [
        "12:05 AM",
        "9:00 AM",
        "12:00 PM",
        "5:15 PM",
        "11:59 PM",
    ]
    assert bk.local_clock(datetime(2026, 10, 22, 22, 15, tzinfo=UTC), "America/Chicago") == "5:15 PM"
    assert bk.day_label(date(2026, 1, 4)) == "Sunday, Jan 4"


def test_preview_cli(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["slack", "preview"]) == 0
    assert "call_opened" in capsys.readouterr().out.split()
    assert main(["slack", "preview", "decision_made", "--base-url", "https://x.example/"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == samples.preview("decision_made", "https://x.example")
    assert main(["slack", "preview", "nope"]) == 2
    assert "Unknown kind" in capsys.readouterr().err


def test_plain_entries_and_bare_notifications() -> None:
    bare = note.RosterEntry(samples.KIM, Status.IN)
    scheduled = render(note.CallUpdated(samples.event(EventState.SCHEDULED), (bare,), (), 1), CTX)
    assert scheduled.blocks[1]["text"]["text"] == "This call opens soon."
    assert "• <@U03KIM>\n" in scheduled.blocks[2]["text"]["text"] + "\n"
    proposal = replace(samples.PROPOSALS[0], reasons=())
    picks = render(note.ProposalsUpdated(samples.VOTING, (proposal,), 2), CTX)
    assert picks.blocks[1]["text"]["text"].splitlines()[1] == "2 votes: <@U01ALEX>, <@U02SAM>"
    cancelled = render(note.EventCancelled(samples.event(EventState.CANCELLED)), CTX)
    assert cancelled.blocks[0]["text"]["text"] == (
        "An admin called off dinner for Thursday, Oct 22. No group dinner this time. Enjoy your evening!"
    )
    for message in (scheduled, picks, cancelled):
        check_message(message.payload())


def test_call_off_messages_escape_the_reason_and_fall_back_for_older_rows() -> None:
    """The reason is the member's own text: escaped, never a mention. A row queued before
    ``audience`` existed mentions its participants instead, and lunch gets its own sign-off."""
    lunch = replace(samples.event(EventState.CANCELLED), slot=Slot.LUNCH)
    sneaky = "<!channel> & <@U02SAM>?"
    older = render(note.EventCancelled(lunch, (samples.SAM,), samples.KIM, note=sneaky), CTX)
    text = older.blocks[0]["text"]["text"]
    assert text == (
        "Kim called off lunch for Thursday, Oct 22: *&lt;!channel&gt; &amp; &lt;@U02SAM&gt;?* "
        "No group lunch this time. Enjoy your day!\nHeads up <@U02SAM>."
    )
    assert older.text == "Kim called off lunch for Thursday, Oct 22: &lt;!channel&gt; &amp; &lt;@U02SAM&gt;?"
    status = replace(lunch, ended_by=note.PersonInfo(9, "R&D <bot>"), end_note=sneaky)
    call = render(note.CallUpdated(status), CTX)
    shown = "Called off by R&amp;D &lt;bot&gt;. “&lt;!channel&gt; &amp; &lt;@U02SAM&gt;?”"
    assert call.blocks[1]["text"]["text"] == shown
    assert call.text.endswith(shown)  # escaped once, not twice
    nobody = render(note.EventCancelled(lunch, (samples.SAM,), samples.KIM, audience=()), CTX)
    assert "Heads up" not in nobody.blocks[0]["text"]["text"]  # an empty audience is not an old row
    unsigned = render(note.CallUpdated(lunch), CTX)  # cancelled before calls recorded who called them off
    assert unsigned.blocks[1]["text"]["text"] == "This call was called off."
    for message in (older, call, unsigned):
        check_message(message.payload())


def test_views_for_an_empty_catalog_and_a_busy_day() -> None:
    from dinnerbell.channels.slack.views import HomeLinks, details_modal, home_view, proposal_modal
    from dinnerbell.domain.meals import Slot
    from dinnerbell.services.event_views import Permissions, TodayView

    empty = replace(samples.COLLECTING_VIEW, items=(), dietary_tags=(), cuisine_tags=())
    details = details_modal(empty, samples.ORIGIN)
    proposal = proposal_modal(empty, samples.ORIGIN)
    for view in (details, proposal):
        check_view(view)
    assert {b.get("block_id") for b in details["blocks"]} >= {"eat_from", "suggest_text"}
    assert not {"guests", "guest_needs", "suggest_item"} & {b.get("block_id") for b in details["blocks"]}
    assert [b.get("block_id") for b in proposal["blocks"][2:]] == ["mode", "free_text"]

    voting = replace(samples.VOTING_VIEW, mine=None, can=Permissions())
    lunch = replace(
        samples.COLLECTING_VIEW, mine=None, event=replace(samples.COLLECTING_VIEW.event, id=8, slot=Slot.LUNCH)
    )
    home = home_view(TodayView(samples.DAY, [voting, lunch], tuple(Slot)), HomeLinks(samples.BASE_URL))
    check_view(home)
    text = json.dumps(home)
    assert "The proposals are posted in the channel." in text and "Are you in? Tap below." in text
    assert "start_call_lunch" not in text and "start_call_dinner" not in text  # both calls exist already
    assert "start_call_breakfast" in text


def test_cards_show_only_the_persons_own_choices_and_escape_what_people_typed() -> None:
    from dinnerbell.channels.slack.messages import your_answer

    for kind in samples.CARDS:
        payload = samples.preview(kind)
        assert "<@" not in json.dumps(payload) and "<!" not in json.dumps(payload), kind  # never pings
    sneaky = replace(samples.event(), coordinator=note.PersonInfo(9, "<!here> & co"))
    card = your_answer(sneaky, None, samples.KIM.id, CTX, notice="Can't: <@U02SAM> said so & <!channel>").payload()
    check_message(card)
    blocks = json.dumps(card["blocks"])
    assert "&lt;!here&gt; &amp; co" in blocks and "&lt;@U02SAM&gt; said so &amp; &lt;!channel&gt;" in blocks
    assert "You haven't answered yet." in card["blocks"][0]["text"]["text"]
    assert "style" not in json.dumps(card["blocks"])  # nothing chosen, nothing marked


HOME_ONLY = {"link_event", "mark_done", "close_window", "cancel_call"}
"""Buttons Home's call card has that the Your answer card doesn't: its own, not answers."""


@pytest.mark.parametrize("guest", [False, True], ids=["member", "guest"])
@pytest.mark.parametrize("coordinator", [samples.ALEX, None], ids=["coordinated", "no coordinator"])
@pytest.mark.parametrize("mine", [samples.SAM_RESPONSE, None], ids=["answered", "not answered"])
def test_home_and_the_card_offer_the_same_answer_actions(
    guest: bool, coordinator: note.PersonInfo | None, mine: note.Response | None
) -> None:
    """Home's call card and the Your answer card draw their answers from one builder (#84): the
    same buttons, IDs, values, and selected state (#42), in the same rows, for a member and a
    guest."""
    from dinnerbell.channels.slack.messages import your_answer
    from dinnerbell.services.event_views import Permissions

    info = replace(samples.COLLECTING_VIEW.info, coordinator=coordinator)
    view = replace(samples.COLLECTING_VIEW, info=info, mine=mine, can=Permissions(respond=True, invite=not guest))
    home = home_view(TodayView(samples.DAY, [view], tuple(Slot)), HomeLinks(samples.BASE_URL), guest=guest)
    check_view(home)
    home_rows = {b["block_id"]: b["elements"] for b in home["blocks"] if b["type"] == "actions"}
    card = your_answer(info, mine, samples.SAM.id, CTX, run=1, guest=guest, can_invite=not guest).payload()
    check_message(card)
    card_rows = {b["block_id"]: b["elements"] for b in card["blocks"] if b["type"] == "actions"}
    # Row for row: In, Maybe, Out; the roles; then Details and Invite a guest before each's own.
    assert home_rows["answer-7"] == card_rows["participation"]
    assert home_rows["roles-7"] == card_rows["roles"]
    mine_too = [e for e in home_rows["event-actions-7"] if e["action_id"] not in HOME_ONLY]
    assert mine_too == [e for e in card_rows["more"] if "url" not in e]
    on_home = [*home_rows["answer-7"], *home_rows["roles-7"], *mine_too]
    ids_shown = [e["action_id"] for e in on_home]
    answers = ["card_in", "card_out"] if guest else ["card_in", "card_maybe", "card_out", "away"]
    assert ids_shown[: len(answers)] == answers  # first, with Away until… for a member (FR-63), then the roles
    assert ids_shown[len(answers)] == ("card_withdraw_cook" if mine else "card_offer_cook")
    assert ("card_coordinate" in ids_shown) is (coordinator is None and not guest)  # never a guest's (#227)
    assert ("card_details" in ids_shown) is ("invite_guest" in ids_shown) is (not guest)
    chosen = [e["text"]["text"] for e in on_home if e.get("style") == "primary"]
    assert chosen == (["✓ In", "✓ I can cook"] if mine else [])


def test_messages_offering_a_link_show_the_slack_account_and_its_email() -> None:
    """A display name proves nothing (#38): wherever an admin might link a Slack account, the
    message shows the account itself and the email Slack shares, and never offers an admin."""
    joined = json.dumps(samples.preview("guest_joined_unlinked"))
    assert "<@U07PAT>, Slack email pat@example.com" in joined and "check the Slack email first" in joined
    assert "Slack shares no email for it" in json.dumps(samples.preview("guest_joined"))
    assert "a Slack guest account" in json.dumps(samples.preview("guest_joined_slack_guest"))
    hourly = json.dumps(samples.preview("link_needed_hourly"))
    assert "<@U09KIM>, Slack email kim@example.com" in hourly and "Link to member" in hourly
    admin = json.dumps(samples.preview("link_needed_hourly_admin"))
    assert "Link to member" not in admin and "is an admin" in admin
    forged = render(note.GuestJoined(1, samples.ALEX, samples.PAT, "slack", slack_user_id="<!channel>"), CTX)
    assert "<!channel>" not in json.dumps(forged.payload()) and "an unknown Slack account" in json.dumps(
        forged.payload()
    )


def _ids(blocks: list[dict[str, object]]) -> list[str]:
    return [str(b.get("block_id", "")) for b in blocks]


def _no_orphans(blocks: list[dict[str, object]]) -> None:
    """Every card on Home keeps its buttons: an ``event-N`` section has its ``event-actions-N``,
    and a call's answer rows (``answer-N``, ``roles-N``) come whole, between the two (#84)."""
    shown = _ids(blocks)
    for block_id in shown:
        if block_id.startswith("event-") and not block_id.startswith("event-actions-"):
            assert block_id.replace("event-", "event-actions-") in shown, block_id
        if block_id.startswith("answer-"):
            n = block_id.removeprefix("answer-")
            at = shown.index(block_id)
            assert shown[at - 1 : at + 3] == [f"event-{n}", block_id, f"roles-{n}", f"event-actions-{n}"], block_id


def test_home_puts_todays_call_before_fifty_left_over_ones() -> None:
    """Open calls the scheduler left from earlier days (#51) come after today's call, its
    buttons, and the start buttons, newest first and only a few, with a line for the rest."""
    from dinnerbell.channels.slack.views import MAX_OLDER_CALLS
    from dinnerbell.domain.meals import Slot

    left_over = [samples.left_over(n) for n in range(50, 0, -1)]  # oldest first, as listed
    today = TodayView(samples.DAY, [*left_over, samples.COLLECTING_VIEW, samples.SCHEDULED_VIEW], tuple(Slot))
    home = home_view(today, HomeLinks(samples.BASE_URL), notice="Hi", awaiting=samples.AWAITING)
    view = bk.with_version_footer(home, "0.5.0")
    check_view(view)
    blocks = view["blocks"]
    assert len(blocks) <= bk.MAX_VIEW_BLOCKS
    assert blocks[-1]["elements"][0]["text"].startswith("Dinnerbell 0.5.0")
    assert "Today on the web" in json.dumps(blocks[-2]) and "Your preferences" in json.dumps(blocks[-2])
    shown = _ids(blocks)
    assert shown.index("event-7") < shown.index("event-actions-7") < shown.index("start") < shown.index("event-8")
    assert shown.index("event-8") < shown.index("event-201")  # coming up, then earlier days
    older = [b for b in shown if b.startswith("event-2") and not b.startswith("event-actions")]
    assert older == [f"event-{200 + n}" for n in range(1, MAX_OLDER_CALLS + 1)]  # newest first
    assert (
        f"…and {50 - MAX_OLDER_CALLS} more from earlier days on <{samples.BASE_URL}/|Today on the web>."
        in json.dumps(blocks, ensure_ascii=False)
    )
    _no_orphans(blocks)


def test_home_full_of_todays_offers_counts_the_left_over_calls_without_showing_them() -> None:
    from dinnerbell.domain.meals import Slot

    offers = [replace(samples.OFFER_VIEW, event=replace(samples.OFFER_VIEW.event, id=100 + n)) for n in range(60)]
    left_over = [samples.left_over(n) for n in range(50, 0, -1)]
    today = TodayView(samples.DAY, [*left_over, *offers], tuple(Slot))
    view = bk.with_version_footer(home_view(today, HomeLinks(samples.BASE_URL), notice="Hi"), "0.5.0")
    check_view(view)
    blocks = view["blocks"]
    assert bk.MAX_VIEW_BLOCKS - 2 <= len(blocks) <= bk.MAX_VIEW_BLOCKS
    assert blocks[-1]["elements"][0]["text"].startswith("Dinnerbell 0.5.0")
    assert "start" in _ids(blocks) and not any(b.startswith("event-2") for b in _ids(blocks))
    text = json.dumps(blocks, ensure_ascii=False)
    shown = sum(1 for b in _ids(blocks) if b.startswith("event-actions-"))
    assert f"…and {60 - shown} more on" in text
    assert "50 still open from earlier days on" in text
    _no_orphans(blocks)


def test_a_guests_home_shows_todays_invitation_before_left_over_ones() -> None:
    from dinnerbell.channels.slack.views import MAX_OLDER_CALLS
    from dinnerbell.domain.meals import Slot
    from dinnerbell.services.event_views import Permissions

    def as_guest(v: EventView) -> EventView:
        return replace(v, mine=None, can=Permissions(respond=v.event.day == samples.DAY))

    left_over = [as_guest(samples.left_over(n)) for n in range(50, 0, -1)]
    today = TodayView(samples.DAY, [*left_over, as_guest(samples.COLLECTING_VIEW)], tuple(Slot))
    view = bk.with_version_footer(home_view(today, HomeLinks(samples.BASE_URL), guest=True), "0.5.0")
    check_view(view)
    blocks = view["blocks"]
    assert len(blocks) <= bk.MAX_VIEW_BLOCKS
    assert blocks[-1]["elements"][0]["text"].startswith("Dinnerbell 0.5.0")
    assert "Your dietary needs" in json.dumps(blocks[-2])
    shown = _ids(blocks)
    assert shown[1:5] == ["event-7", "answer-7", "roles-7", "event-actions-7"] and "start" not in shown
    assert shown.index("event-actions-7") < shown.index("event-201")
    text = json.dumps(blocks, ensure_ascii=False)
    assert (
        f"…and {50 - MAX_OLDER_CALLS} more from earlier days on <{samples.BASE_URL}/|Your invitations on the web>."
        in text
    )
    assert "No invitations right now" not in text
    _no_orphans(blocks)


def test_a_guests_home_with_only_left_over_invitations_isnt_empty() -> None:
    from dinnerbell.domain.meals import Slot
    from dinnerbell.services.event_views import Permissions

    left_over = replace(samples.left_over(1), mine=None, can=Permissions())
    home = home_view(TodayView(samples.DAY, [left_over], tuple(Slot)), HomeLinks(samples.BASE_URL), guest=True)
    check_view(home)
    assert _ids(home["blocks"])[1:4] == ["", "event-201", "event-actions-201"]
    assert "No invitations right now" not in json.dumps(home)


def _at(view: EventView, event_id: int, day: date) -> EventView:
    """``view`` as event ``event_id`` on ``day``."""
    return replace(
        view,
        event=replace(view.event, id=event_id, day=day),
        info=replace(view.info, id=event_id, day=day, path=f"/events/{event_id}"),
    )


def test_a_call_from_an_earlier_day_that_never_posted_is_left_over_not_coming_up() -> None:
    """With the scheduler down, a scheduled call's day can pass before it posts (#51). It's left
    over with the rest, and capped, rather than coming up with a time that's past."""
    from dinnerbell.channels.slack.views import MAX_OLDER_CALLS
    from dinnerbell.domain.meals import Slot

    unposted = [_at(samples.SCHEDULED_VIEW, 300 + n, samples.DAY - timedelta(days=n)) for n in range(5, 0, -1)]
    today = TodayView(samples.DAY, [*unposted, samples.COLLECTING_VIEW], tuple(Slot))
    home = home_view(today, HomeLinks(samples.BASE_URL))
    check_view(home)
    shown, text = _ids(home["blocks"]), json.dumps(home, ensure_ascii=False)
    assert "*Coming up*" not in text and "posts at" not in text
    assert "*Still open from earlier days*" in text
    left = [b for b in shown if b.startswith("event-3") and not b.startswith("event-actions")]
    assert left == [f"event-{300 + n}" for n in range(1, MAX_OLDER_CALLS + 1)]
    assert shown.index("start") < shown.index("event-301")
    assert f"…and {5 - MAX_OLDER_CALLS} more from earlier days on" in text
    _no_orphans(home["blocks"])


SWEEP = [
    (False, notice, awaiting, badges)
    for notice in (None, "Hi")
    for awaiting in (0, 1, 6)
    for badges in (None, samples.KIM_NO_BADGES, samples.KIM_BADGES)
] + [(True, notice, 0, None) for notice in (None, "Hi")]


@pytest.mark.parametrize(("guest", "notice", "awaiting", "badges"), SWEEP)
def test_home_keeps_its_footer_links_and_buttons_at_every_size(
    guest: bool, notice: str | None, awaiting: int, badges: MemberStats | None
) -> None:
    """Pins Home's block budget (#51) around the point where cards stop fitting. The notice and
    the awaiting meals change the room's parity (every card is an even number of blocks: two,
    or four for a call taking answers, #84), so a budget off by one block shows up as a view
    past 100 blocks or one that loses its footer. The "Your badges" section (two blocks, #15) is in
    the sweep with and without badges, so the budget counts it."""
    from dinnerbell.domain.meals import Slot

    for todays, coming, left in itertools.product(range(36, 51), (0,) if guest else (0, 1, 2, 3), (0, 1, 4)):
        events = [
            *(_at(samples.DECIDED_VIEW, 500 + n, samples.DAY - timedelta(days=n + 1)) for n in range(left)),
            *(
                _at(samples.OFFER_VIEW if n % 2 else samples.COLLECTING_VIEW, 1000 + n, samples.DAY)
                for n in range(todays)
            ),
            *(_at(samples.SCHEDULED_VIEW, 2000 + n, samples.DAY + timedelta(days=1)) for n in range(coming)),
        ]
        today = TodayView(samples.DAY, events, tuple(Slot))
        home = home_view(
            today, HomeLinks(samples.BASE_URL), notice, awaiting=samples.AWAITING[:awaiting], guest=guest, badges=badges
        )
        blocks = bk.with_version_footer(home, "0.5.0")["blocks"]
        case = f"{todays} today, {coming} coming up, {left} left over: {len(blocks)} blocks"
        assert len(blocks) <= bk.MAX_VIEW_BLOCKS, case
        assert blocks[-1]["elements"][0]["text"].startswith("Dinnerbell 0.5.0"), case
        assert ("Your dietary needs" if guest else "Your preferences") in json.dumps(blocks[-2]), case
        assert guest or "start" in _ids(blocks), case
        assert (badges is not None) == ("Your badges" in json.dumps(blocks)), case
        _no_orphans(blocks)


# The picks and the decision at the top level (#92) --------------------------------------------------


def text_blocks(message: Message) -> str:
    return "\n".join(b["text"]["text"] for b in message.blocks if b["type"] == "section" and "text" in b)


def test_the_picks_and_the_decision_open_with_a_title_that_names_the_slot_and_day() -> None:
    picks = render(samples.NOTIFICATIONS["proposals_ready"](), CTX)
    assert picks.blocks[0]["text"]["text"].startswith("*Dinner proposals · Thursday, Oct 22* for 3 people\n")
    breakfast = replace(samples.VOTING, slot=Slot.BREAKFAST)
    early = render(note.ProposalsReady(breakfast, samples.PROPOSALS, 3, participants=(samples.ALEX,)), CTX)
    assert early.blocks[0]["text"]["text"].startswith("*Breakfast proposals · Thursday, Oct 22*")
    decision = render(samples.NOTIFICATIONS["decision_made"](), CTX)
    assert decision.blocks[0]["text"]["text"].startswith("*Dinner decision · Thursday, Oct 22*\n")
    lunch = replace(samples.DECIDED, slot=Slot.LUNCH)
    assert (
        render(note.DecisionMade(lunch, samples.DECISION), CTX)
        .blocks[0]["text"]["text"]
        .startswith("*Lunch decision · Thursday, Oct 22*")
    )


def test_the_picks_mention_everyone_in_including_guests_and_late_joiners() -> None:
    people = (samples.ALEX, samples.SAM, samples.KIM, samples.LEE)  # Lee has no Slack user: a plain name
    picks = render(note.ProposalsReady(samples.VOTING, samples.PROPOSALS, 4, participants=people), CTX)
    assert picks.blocks[0]["text"]["text"].endswith("Vote for any you'd enjoy. Voting closes at *5:15 PM*.")
    assert picks.blocks[1]["text"]["text"] == "*In:* <@U01ALEX>, <@U02SAM>, <@U03KIM>, Lee"
    # An edit never adds a mention, which Slack might notify: the same people show as names.
    edited = render(note.ProposalsUpdated(samples.VOTING, samples.PROPOSALS, 4, participants=people), CTX)
    assert edited.blocks[1]["text"]["text"] == "*In:* Alex, Sam, Kim, Lee"
    closed = render(note.ProposalsUpdated(samples.DECIDED, samples.PROPOSALS, 4, participants=people), CTX)
    assert "<@U03KIM>" not in closed.blocks[1]["text"]["text"]
    # Rows queued before the list existed render without it.
    old = render(note.ProposalsUpdated(samples.VOTING, samples.PROPOSALS, 3), CTX)
    assert "In:" not in text_blocks(old)


def test_the_decision_mentions_everyone_in_not_only_those_with_a_role() -> None:
    decision = replace(
        samples.DECISION,
        participants=(note.ParticipantInfo(samples.ALEX), note.ParticipantInfo(samples.KIM, late=True)),
        assignments=(note.AssignmentInfo(note.AssignmentRole.COOK, samples.SAM),),
    )
    message = render(note.DecisionMade(samples.DECIDED, decision), CTX)
    assert text_blocks(message).endswith(
        "*Cooking:* <@U02SAM>\n*Joined late:* <@U03KIM>\n*Dietary needs:* Vegetarian\n*In:* <@U01ALEX>, <@U03KIM>"
    )
    edited = render(note.DecisionUpdated(samples.DECIDED, decision), CTX)  # no new mentions on an edit
    assert text_blocks(edited).endswith("*In:* Alex, Kim")


def test_a_big_household_cant_push_out_the_instructions_assignments_or_notes() -> None:
    members = [note.PersonInfo(1000 + i, f"Member {i}") for i in range(250)]
    ctx = RenderContext(samples.BASE_URL, bk.Directory({m.id: f"U{m.id:09d}" for m in members}))
    ready = render(note.ProposalsReady(samples.VOTING, samples.PROPOSALS, 250, participants=tuple(members)), ctx)
    check_message(ready.payload())
    first = ready.blocks[0]["text"]["text"]
    assert "Vote for any you'd enjoy." in first and "Voting closes at *5:15 PM*." in first
    assert all(f"<@U{m.id:09d}>" in json.dumps(ready.blocks) for m in members)  # all pinged, in several sections
    assert ready.blocks[-1]["type"] == "actions" and "Add proposal" in json.dumps(ready.blocks[-1])
    decision = replace(samples.DECISION, participants=tuple(note.ParticipantInfo(m) for m in members))
    made = render(note.DecisionMade(samples.DECIDED, decision, locked_by=samples.ALEX), ctx)
    check_message(made.payload())
    body = text_blocks(made)
    assert "*Cooking:* Sam" in body
    assert "*Dietary needs:* Vegetarian" in body and "Locked in by" in body
    assert body.index("*Dietary needs:*") < body.index("*In:*")
    assert "<@U000001249>" in body and made.blocks[-1]["type"] == "actions"
    huge = [note.PersonInfo(5000 + i, f"Person with a long name {i}") for i in range(2000)]
    capped = render(
        note.DecisionUpdated(
            samples.DECIDED, replace(samples.DECISION, participants=tuple(note.ParticipantInfo(m) for m in huge))
        ),
        ctx,
    )
    check_message(capped.payload())
    assert "on the web." in json.dumps(capped.blocks) and "Dietary needs" in text_blocks(capped)


def test_the_call_message_points_to_the_picks_and_then_names_the_result() -> None:
    voting = render(samples.NOTIFICATIONS["call_updated_voting"](), CTX)
    assert "Voting is open: the proposals are posted below. Vote by *5:15 PM*." in text_blocks(voting)
    assert "in the thread" not in json.dumps(voting.payload())
    # A call posted early can vote the evening before, so it names the day voting closes (FR-3).
    early = replace(samples.VOTING, early=True)
    called = render(note.CallUpdated(early, samples.ROSTER, (), head_count=3), CTX)
    assert "Vote by *5:15 PM* on Thursday, Oct 22." in text_blocks(called)
    picks = render(note.ProposalsReady(early, samples.PROPOSALS, 3, participants=(samples.ALEX,)), CTX)
    assert "Voting closes at *5:15 PM* on Thursday, Oct 22." in text_blocks(picks)
    card = your_answer(early, replace(samples.KIM_OFFERS, late=True), samples.KIM.id, CTX)  # a late joiner
    assert "Offer to pitch in until voting closes at *5:15 PM* on Thursday, Oct 22." in json.dumps(card.blocks)
    decided = render(samples.NOTIFICATIONS["call_updated_decided"](), CTX)
    assert "It's decided: Sam's Tacos, cook, at 6:45 PM" in text_blocks(decided)
    without_plan = render(note.CallUpdated(replace(samples.DECIDED, plan=None)), CTX)
    assert "It's decided! The plan is posted below." in text_blocks(without_plan)
    card = json.dumps(samples.preview("your_answer_voting"))  # a card isn't beside the picks
    assert "the proposals are posted in the channel" in card and "below" not in card
