# SPDX-License-Identifier: AGPL-3.0-or-later
"""Web push below the database (#138, spec 6.15): which kinds push and to whom, what a push says,
the push service allowlist, and the adapter's encryption (RFC 8291), VAPID keys and token
(RFC 8292), and request (RFC 8030). The queue and the drainer are in ``test_push``."""

from __future__ import annotations

import base64
import json
import pathlib
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from joserfc import jwt
from joserfc.jwk import ECKey

from dinnerbell.channels.webpush import encryption, sender, vapid
from dinnerbell.domain import notifications as note
from dinnerbell.domain import push
from dinnerbell.domain.catalog import ItemKind, Mode
from dinnerbell.domain.events import AssignmentRole, EndReason, EventKind, EventState, ProposalSource, Status
from dinnerbell.domain.meals import Slot
from dinnerbell.domain.members import Capabilities, Member, NotifyVia, Role
from tests.support.clock import FakeClock

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 10, 22, 20, 0, tzinfo=UTC)  # 3:00 PM in Chicago
EVENT = note.EventInfo(
    7, 1, Slot.DINNER, date(2026, 10, 22), EventState.COLLECTING, 2, "/events/7", "America/Chicago",
    NOW + timedelta(minutes=90), vote_deadline=NOW + timedelta(minutes=135),
)  # fmt: skip
KIM, SAM, LEE = note.PersonInfo(3, "Kim"), note.PersonInfo(2, "Sam"), note.PersonInfo(4, "Lee")
ITEM = note.ItemInfo(1, "Siam Garden", ItemKind.RESTAURANT)
PICK = note.ProposalInfo(1, 1, ITEM, Mode.PICKUP, (), ProposalSource.SYSTEM)
DECISION = note.DecisionInfo(
    PICK, NOW + timedelta(hours=3, minutes=30), 2, (note.ParticipantInfo(KIM), note.ParticipantInfo(SAM)), ()
)


def person(**values: object) -> Member:
    base = Member(3, 1, "Kim", "kim@example.com", Role.MEMBER, Capabilities(), active=True)
    return replace(base, **values)  # type: ignore[arg-type]


# What pushes ------------------------------------------------------------------------------------


def test_every_kind_is_classified_on_purpose() -> None:
    """A new notification kind fails here until someone decides whether it pushes."""
    assert set(note.NOTIFICATION_TYPES) == push.PUSHED_KINDS | push.NOT_PUSHED_KINDS
    assert not push.PUSHED_KINDS & push.NOT_PUSHED_KINDS
    assert not push.PUSHED_KINDS & note.UPDATE_KINDS  # edits to Slack messages never push
    assert {
        "call_opened",
        "proposals_ready",
        "picks_shuffled",
        "decision_made",
        "event_cancelled",
        "call_abandoned",  # a member without Slack hears there's no vote coming (#332)
        "offer_posted",  # and about an offer before it closes
        "monthly_recap",  # and the month in review (#507)
    } == push.CHANNEL_PUSHES
    for kind in push.DIRECT_PUSHES:
        cls = note.NOTIFICATION_TYPES[kind]
        assert "recipient_id" in dir(cls) and kind not in push.CHANNEL_PUSHES, kind
    for kind in (
        "badges_earned",
        "schedule_changed",
        "call_updated",
        "offer_full",
        "link_needed",
    ):
        assert not push.pushes(kind)


def test_a_direct_message_pushes_to_its_recipient_and_a_guests_to_the_inviter_and_the_guest() -> None:
    reminder = note.ResponseReminder(EVENT, KIM)
    assert push.audience(reminder) == (KIM.id,)
    pat = note.PersonInfo(99, "Pat")
    made = note.AssignmentMade(EVENT, 1, pat, (AssignmentRole.PICKUP,), DECISION, via=SAM)
    # The member answering for the guest, as Slack's, and the guest's own devices (#437).
    assert push.audience(made) == (SAM.id, pat.id)
    assert push.audience(note.GuestInvited(EVENT, pat, SAM)) == (pat.id,)
    assert push.audience(note.OfferFull(EVENT, KIM, OFFER)) == ()  # not a kind that pushes


def test_channel_posts_push_to_the_members_they_concern() -> None:
    assert push.audience(note.CallOpened(EVENT, (KIM, SAM, LEE))) == (KIM.id, SAM.id, LEE.id)
    assert push.audience(note.ProposalsReady(EVENT, (), participants=(SAM, KIM))) == (SAM.id, KIM.id)
    assert push.audience(note.DecisionMade(EVENT, DECISION)) == (KIM.id, SAM.id)
    shuffled = note.PicksShuffled(EVENT, SAM, 2, 1, participants=(KIM, SAM, LEE))
    assert push.audience(shuffled) == (KIM.id, LEE.id)  # not whoever shuffled
    assert push.audience(note.PicksShuffled(EVENT, SAM, 2, 1)) == ()  # a row from before participants
    off = note.EventCancelled(EVENT, (KIM,), cancelled_by=SAM, audience=(KIM, SAM, LEE))
    assert push.audience(off) == (KIM.id, LEE.id)  # not whoever called it off
    assert push.audience(note.EventCancelled(EVENT, (KIM, SAM))) == (KIM.id, SAM.id)  # a row from before audience
    assert push.audience(note.CallAbandoned(EVENT, note.EndReason.TOO_FEW)) == ()  # type: ignore[attr-defined]
    on_own = note.CallAbandoned(EVENT, EndReason.TOO_FEW, audience=(KIM, LEE))
    assert push.audience(on_own) == (KIM.id, LEE.id)  # everyone who was in or maybe
    offered = note.OfferPosted(EVENT, OFFER, audience=(KIM, SAM, LEE))
    assert push.audience(offered) == (SAM.id, LEE.id)  # never whoever offered it
    month = note.MonthlyRecap(1, date(2026, 11, 1), 24, audience=(KIM, SAM))
    assert push.audience(month) == (KIM.id, SAM.id)
    assert push.audience(note.MonthlyRecap(1, date(2026, 11, 1), 24)) == ()  # a row from before audience


def test_the_recaps_push_says_the_month_and_opens_its_tab() -> None:
    said = push.message(note.MonthlyRecap(1, date(2026, 11, 1), 24, audience=(KIM,)), NOW)
    assert said == push.PushMessage(
        "November in review", "Together you put 24 meals on the table. See the recap.", "/stats/recap"
    )
    assert "1 meal on" in push.message(note.MonthlyRecap(1, date(2026, 11, 1), 1), NOW).body


def test_only_active_members_on_the_web_app_or_both_want_pushes() -> None:
    assert push.wants_push(person(), "call_opened")  # no Slack user: the web app
    assert push.wants_push(person(slack_user_id="U03KIM", notify_via=NotifyVia.BOTH), "call_opened")
    assert push.wants_push(person(slack_user_id="U03KIM"), "call_opened")  # Both by default
    assert not push.wants_push(person(slack_user_id="U03KIM", notify_via=NotifyVia.SLACK), "call_opened")
    assert not push.wants_push(person(active=False), "call_opened")
    assert not push.wants_push(person(role=Role.GUEST, email=None), "call_opened")
    assert not push.wants_push(person(role=Role.GUEST, email=None), "call_opened", invited=True)


GUEST = person(id=9, role=Role.GUEST, email=None)


@pytest.mark.parametrize("kind", sorted(push.PUSHED_KINDS))
def test_a_guest_gets_a_push_only_of_their_kinds_and_only_when_invited(kind: str) -> None:
    """The owner's rule (#437): a guest never sees, or gets notified about, a call they aren't
    invited to. Uninvited, a guest gets no push of any kind, with Slack or without; invited, only
    the kinds in ``GUEST_PUSHES``; removed, nothing."""
    for guest in (GUEST, replace(GUEST, slack_user_id="U07PAT")):
        assert not push.wants_push(guest, kind)
        assert not push.wants_push(guest, kind, invited=False)
        assert push.wants_push(guest, kind, invited=True) is (kind in push.GUEST_PUSHES)
        assert not push.wants_push(replace(guest, active=False), kind, invited=True)


def test_a_guest_never_gets_a_push_about_a_call_they_may_not_be_invited_to() -> None:
    assert push.GUEST_PUSHES < push.PUSHED_KINDS
    never = {"call_opened", "proposals_ready", "picks_shuffled", "call_abandoned", "offer_posted"}
    assert not push.GUEST_PUSHES & never
    assert not push.GUEST_PUSHES & {"guest_joined", "feedback_reminder", "roles_to_choose", "role_vacated"}
    assert push.DIRECT_PUSHES | {"decision_made", "event_cancelled"} >= push.GUEST_PUSHES


def test_a_guest_has_no_choice_of_where_dinnerbell_reaches_them() -> None:
    assert GUEST.delivery is NotifyVia.WEB  # without Slack: pushes only
    assert replace(GUEST, slack_user_id="U07PAT").delivery is NotifyVia.BOTH  # Slack, and pushes too


def test_a_guests_invitation_names_the_meal_and_nobody() -> None:
    shown = push.message(note.GuestInvited(EVENT, PAT, SAM), NOW)
    assert (shown.title, shown.body, shown.path) == (
        "Dinner: you're invited",
        "You're invited to dinner today. Answers close at 4:30 PM.",
        "/events/7",
    )
    assert "Sam" not in shown.body and shown.tag is None
    made = note.AssignmentMade(EVENT, 1, PAT, (AssignmentRole.PICKUP,), DECISION, via=SAM)
    assert push.message(made, NOW, to=PAT.id).title == "Dinner: you're picking up"
    assert push.message(made, NOW, to=SAM.id).title == "Dinner: your guest is picking up"
    moved = note.PlaceChanged(EVENT, PAT, "Taqueria", DECISION, SAM, NOW, via=SAM, ended_roles=(AssignmentRole.PICKUP,))
    assert push.message(moved, NOW, to=PAT.id).body.endswith("You're no longer picking up.")


def test_muted_reminders_dont_push_but_everything_else_does() -> None:
    muted = person(mute_dm_reminders=True)
    assert not push.wants_push(muted, "response_reminder")
    assert not push.wants_push(muted, "feedback_reminder")
    assert push.wants_push(muted, "assignment_made") and push.wants_push(muted, "call_opened")


@pytest.mark.parametrize(
    ("kind", "state", "run", "stale"),
    [
        ("call_opened", EventState.COLLECTING, 2, None),
        ("call_opened", EventState.VOTING, 2, push.MOVED_ON),
        ("call_opened", EventState.COLLECTING, 3, push.STARTED_AGAIN),
        ("call_opened", None, None, push.STARTED_AGAIN),  # discarded
        ("proposals_ready", EventState.VOTING, 2, None),
        ("proposals_ready", EventState.DECIDED, 2, push.MOVED_ON),
        ("picks_shuffled", EventState.VOTING, 2, None),
        ("picks_shuffled", EventState.DECIDED, 2, push.MOVED_ON),
        ("picks_shuffled", EventState.VOTING, 3, push.STARTED_AGAIN),
        ("decision_made", EventState.DECIDED, 2, None),
        ("decision_made", EventState.DONE, 2, push.MOVED_ON),
        ("decision_made", EventState.CANCELLED, 2, note.SUPERSEDED_BY_CALL_OFF),
        ("event_cancelled", EventState.CANCELLED, 2, None),
        ("event_cancelled", EventState.COLLECTING, 3, push.STARTED_AGAIN),  # started again since
        ("call_abandoned", EventState.ABANDONED, 2, None),
        ("call_abandoned", EventState.COLLECTING, 3, push.STARTED_AGAIN),  # re-run since
        ("offer_posted", EventState.COLLECTING, 2, None),
        ("offer_posted", EventState.DECIDED, 2, push.MOVED_ON),  # its time came
        ("offer_posted", EventState.CANCELLED, 2, note.SUPERSEDED_BY_CALL_OFF),
    ],
)
def test_a_channel_posts_push_goes_stale_with_its_step(
    kind: str, state: EventState | None, run: int | None, stale: str | None
) -> None:
    assert push.channel_post_stale(kind, EVENT, state, run) == stale


# Subscriptions ----------------------------------------------------------------------------------

P256DH = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
AUTH = "BTBZMqHH6r4Tts7J_aSIgg"

KNOWN = (
    "https://fcm.googleapis.com/fcm/send/abc:APA91b",
    "https://jmt17.google.com/fcm/send/abc",
    "https://fcm.googleapis.com/wp/abc",
    "https://updates.push.services.mozilla.com/wpush/v2/gAAAA",
    "https://web.push.apple.com/QGuQyavXutnMH",
    "https://web.push.apple.com:443/QGuQ",
    "https://wns2-par02p.notify.windows.com/w/?token=BQYAAA%3d%3d",
)
UNKNOWN = (
    "http://fcm.googleapis.com/fcm/send/abc",  # not HTTPS
    "https://fcm.googleapis.com:8443/fcm/send/abc",  # another port
    "https://user:pass@fcm.googleapis.com/fcm/send/abc",
    "https://fcm.googleapis.com.example.com/x",
    "https://evil-fcm.googleapis.com/x",
    "https://push.apple.com/x",  # the bare domain isn't a push host
    "https://notapple.com/x",
    "https://xpush.apple.com/x",
    "https://169.254.169.254/latest/meta-data",
    "https://localhost/x",
    "https://dinnerbell.test/admin",
    "https://notify.windows.com.attacker.example/x",
    "https://fcm.googleapis.com/x#frag",
    "https://fcm.googleapis.com/a b",
    "https://fcm.googleapis.com/é",
    "https://fcm.googleapis.com/" + "a" * push.MAX_ENDPOINT_LENGTH,
    "javascript:alert(1)",
    "",
    "https://[::1]/x",
    "https://fcm.googleapis.com:notaport/x",
)


@pytest.mark.parametrize("endpoint", KNOWN)
def test_known_push_services_are_allowed(endpoint: str) -> None:
    assert push.known_push_service(endpoint)
    assert push.check_subscription(endpoint, P256DH, AUTH + "==") == push.SubscriptionKeys(endpoint, P256DH, AUTH)


@pytest.mark.parametrize("endpoint", UNKNOWN)
def test_anything_else_is_refused_so_dinnerbell_never_posts_there(endpoint: str) -> None:
    assert not push.known_push_service(endpoint)
    with pytest.raises(push.InvalidSubscription, match="push service"):
        push.check_subscription(endpoint, P256DH, AUTH)


@pytest.mark.parametrize(
    ("p256dh", "auth"), [("", AUTH), (P256DH, ""), (P256DH[:-4], AUTH), (P256DH, AUTH[:-2]), ("a+b/", AUTH)]
)
def test_keys_that_cant_work_are_refused(p256dh: str, auth: str) -> None:
    with pytest.raises(push.InvalidSubscription, match="keys"):
        push.check_subscription(KNOWN[0], p256dh, auth)


def test_a_key_off_the_curve_or_too_long_is_refused() -> None:
    off_curve = base64.urlsafe_b64encode(b"\x04" + b"\x01" * 64).rstrip(b"=").decode()
    for p256dh, auth in ((off_curve, AUTH), ("A" * 300, AUTH), (P256DH, "A" * 300)):
        with pytest.raises(push.InvalidSubscription, match="keys"):
            push.check_subscription(KNOWN[0], p256dh, auth)


def test_a_refused_endpoints_host_is_all_that_is_logged() -> None:
    assert push.endpoint_host("https://push.example.net/device/secret-path") == "push.example.net"
    assert push.endpoint_host("not a url") == "?" and push.endpoint_host("https://[bad") == "?"


# What a push says -------------------------------------------------------------------------------


OFFER = note.OfferInfo(KIM, ITEM, Mode.PICKUP, NOW, 3, 0)
PAT = note.PersonInfo(9, "Pat")
ON_OWN = replace(EVENT, state=EventState.ABANDONED)
OFFERED = replace(EVENT, id=8, path="/events/8", kind=EventKind.OFFER, slot=Slot.LUNCH)
SAMS_OFFER = note.OfferInfo(SAM, ITEM, Mode.PICKUP, NOW + timedelta(hours=2), 3, 0)
SAMPLES: dict[str, note.Notification] = {
    n.kind: n
    for n in (
        note.CallOpened(EVENT, (KIM, SAM)),
        note.ProposalsReady(EVENT, (PICK,), participants=(KIM,)),
        note.PicksShuffled(EVENT, SAM, 2, 1, participants=(KIM, SAM)),
        note.DecisionMade(EVENT, DECISION),
        note.EventCancelled(EVENT, (KIM,), audience=(KIM,)),
        note.ResponseReminder(EVENT, KIM),
        note.FeedbackReminder(EVENT, KIM, "Siam Garden", date(2026, 10, 29)),
        note.AssignmentMade(EVENT, 1, KIM, (AssignmentRole.COOK,), DECISION),
        note.RolesToChoose(EVENT, KIM, DECISION, NOW + timedelta(minutes=15)),
        note.RoleVacated(EVENT, KIM, PAT, (AssignmentRole.COOK,)),
        note.CoordinatorPicked(EVENT, KIM),
        note.CoordinatingGiven(EVENT, KIM, SAM, NOW),
        note.AssignmentEnded(EVENT, KIM, (AssignmentRole.PICKUP,), SAM, NOW),
        note.GuestJoined(1, KIM, PAT, "web"),
        note.PlaceChanged(EVENT, KIM, "Taqueria", DECISION, SAM, NOW),
        note.MealTimeChanged(EVENT, KIM, NOW + timedelta(hours=3), DECISION, SAM, NOW),
        note.MaybeResolved(EVENT, KIM),
        note.LateJoinChanged(EVENT, KIM, False, SAM, NOW),
        note.StartedCallCancelled(EVENT, KIM, SAM),
        note.AssignmentCancelled(EVENT, KIM, (AssignmentRole.COOK,), DECISION, cancelled_by=SAM),
        note.CallAbandoned(ON_OWN, EndReason.TOO_FEW, 1, audience=(KIM,)),
        note.OfferPosted(OFFERED, SAMS_OFFER, audience=(KIM, SAM)),
        note.MonthlyRecap(1, date(2026, 10, 1), 24, audience=(KIM,)),
        note.GoingOutNominated(EVENT, KIM, SAM, "Taco Place", 1),
        note.GoingOutToChoose(EVENT, KIM, NOW + timedelta(minutes=15), 2),
        note.GoingOutNoPlace(EVENT, KIM),
        note.GoingOutAtHome(EVENT, KIM, NOW),
        note.GuestInvited(EVENT, KIM, SAM),
    )
}
"""One of each kind that pushes."""
EVENT_OPENED = note.CallOpened(EVENT, ())


def test_every_pushed_kind_has_an_audience_and_its_own_words() -> None:
    assert set(SAMPLES) == push.PUSHED_KINDS
    titles = {}
    for kind, notification in SAMPLES.items():
        assert push.audience(notification) == (
            (KIM.id, SAM.id) if kind in ("call_opened", "decision_made") else (KIM.id,)
        ), kind
        shown = push.message(notification, NOW)
        assert shown.title and shown.body and "Open Dinnerbell" not in shown.body, kind
        titles[kind] = (shown.title, shown.body)
    same = {titles["call_opened"], titles["coordinator_picked"]}  # each shares its words with one other kind
    assert len(set(titles.values())) == len(titles) - 2 and titles["response_reminder"] in same
    with pytest.raises(ValueError, match="doesn't push"):
        push.message(note.OfferFull(EVENT, KIM, OFFER), NOW)


def test_a_shuffle_says_how_many_picks_changed_and_when_voting_closes() -> None:
    assert push.message(SAMPLES["picks_shuffled"], NOW) == push.PushMessage(
        "Dinner: new picks", "2 picks changed. Voting closes at 5:15 PM.", "/events/7", push.topic_for(EVENT_OPENED)
    )
    one = note.PicksShuffled(replace(EVENT, vote_deadline=None), SAM, 1, 2, participants=(KIM,))
    assert push.message(one, NOW).body == "1 pick changed."


def test_going_out_pushes_name_the_place_but_nobody() -> None:
    """#57: a nomination names the place, never the member who made it."""
    nominated = push.message(SAMPLES["going_out_nominated"], NOW)
    assert nominated.title == "Dinner: going out?" and "Taco Place" in nominated.body and "Sam" not in nominated.body
    picks = note.GoingOutNominated(EVENT, KIM, SAM, "Let Dinnerbell pick", 2)
    assert "asked Dinnerbell to pick" in push.message(picks, NOW).body
    assert "turn on I'll go out" in nominated.body
    assert push.message(SAMPLES["going_out_to_choose"], NOW).body == "It's a tie. Choose by 3:15 PM, or it's out."
    picked = note.GoingOutToChoose(EVENT, KIM, NOW + timedelta(minutes=15), 2, picked=True)
    assert push.message(picked, NOW).body == (
        "You were picked to coordinate. It's a tie. Choose by 3:15 PM, or it's out."
    )


def test_a_decision_to_go_out_tells_only_its_coordinator_theyre_coordinating() -> None:
    """#57: no other message does. A push still never names a member."""
    going = note.DecisionMade(EVENT, replace(DECISION, proposal=replace(DECISION.proposal, mode=Mode.DINE_IN)))
    assert push.message(going, NOW, coordinating=True).body == "Siam Garden, at 6:30 PM. You're coordinating."
    home = note.DecisionMade(EVENT, DECISION)
    for other in (push.message(going, NOW), push.message(home, NOW, coordinating=True)):
        assert other.body == "Siam Garden, at 6:30 PM."


def test_the_new_direct_messages_say_what_happened_to_the_member() -> None:
    assert push.message(SAMPLES["maybe_resolved"], NOW).body == (
        "Your maybe turned to out when answers closed. Join late before 5:15 PM if you can make it."
    )
    assert push.message(SAMPLES["late_join_changed"], NOW).title == "Dinner: you're out this time"
    back = note.LateJoinChanged(EVENT, KIM, True, SAM, NOW)
    assert push.message(back, NOW).title == "Dinner: you're back in"
    assert push.message(SAMPLES["assignment_cancelled"], NOW).body == "You're no longer cooking."
    guest = note.AssignmentCancelled(EVENT, PAT, (AssignmentRole.PICKUP,), DECISION, via=KIM)
    assert (
        push.audience(guest) == (KIM.id, PAT.id)
        and push.message(guest, NOW).body == "Your guest is no longer picking up."
    )
    assert push.message(guest, NOW, to=PAT.id).body == "You're no longer picking up."  # the guest's own (#437)
    assert push.message(guest, NOW, to=KIM.id).body == "Your guest is no longer picking up."
    assert "called off" in push.message(SAMPLES["started_call_cancelled"], NOW).title
    rerun = note.AssignmentCancelled(replace(EVENT, replaced=True), KIM, (AssignmentRole.PICKUP,), DECISION, SAM)
    assert push.audience(rerun) == (KIM.id,)  # an admin's re-run (FR-6) tells them as a call-off does
    shown = push.message(rerun, NOW)
    assert (shown.title, shown.body) == ("Dinner is starting over", "You're no longer picking up.")


def test_everyone_on_their_own_says_why_and_replaces_the_calls_earlier_pushes() -> None:
    shown = push.message(SAMPLES["call_abandoned"], NOW)
    assert shown == push.PushMessage(
        "Dinner: you're on your own",
        "Not enough people were in. There's no group dinner today. Make your own plans.",
        "/events/7",
        push.topic_for(EVENT_OPENED),  # the same tag as "Are you in?", which it replaces on the lock screen
    )
    assert push.topic_for(SAMPLES["call_abandoned"]) == push.topic(1, 7, 2)
    nothing_fit = note.CallAbandoned(ON_OWN, EndReason.NO_COVERAGE, audience=(KIM,))
    assert push.message(nothing_fit, NOW).body.startswith("Nobody was free to cook or fetch any of the picks.")
    needs = note.CallAbandoned(ON_OWN, EndReason.NO_COVERAGE, needs_unmet=True, audience=(KIM,))
    assert push.message(needs, NOW).body.startswith("Nothing in the catalog fit everyone's dietary needs.")
    empty = note.CallAbandoned(ON_OWN, EndReason.NO_COVERAGE, catalog_empty=True, audience=(KIM,))
    assert push.message(empty, NOW).body.startswith("The catalog is empty, so there was nothing to choose from. There")
    early = note.CallAbandoned(replace(ON_OWN, day=date(2026, 10, 23)), EndReason.TOO_FEW, audience=(KIM,))
    assert "no group dinner tomorrow." in push.message(early, NOW).body
    later = note.CallAbandoned(replace(ON_OWN, day=date(2026, 10, 24)), EndReason.TOO_FEW, audience=(KIM,))
    assert "no group dinner on Saturday." in push.message(later, NOW).body
    assert push.ttl(SAMPLES["call_abandoned"], NOW + timedelta(hours=3)) == 24 * 3600  # no deadline left


def test_an_offer_names_the_place_the_way_and_the_time_and_opens_the_offer() -> None:
    shown = push.message(SAMPLES["offer_posted"], NOW)
    assert (shown.title, shown.body, shown.path) == (
        "Lunch offer: want in?",
        "Siam Garden, picked up, at 5:00 PM. Join on its page.",
        "/events/8",
    )
    assert shown.tag == push.topic(1, 8, 2) == push.topic_for(note.EventCancelled(OFFERED))  # its call off replaces it
    assert push.urgency("offer_posted") == "normal"


def payload(notification: note.Notification, now: datetime = NOW) -> dict[str, object]:
    data = json.loads(push.message(notification, now).payload("https://dinnerbell.test"))
    assert set(data) == {"web_push", "notification"} and data["web_push"] == 8030
    found: dict[str, object] = data["notification"]
    return found


def test_a_push_names_the_meal_the_time_and_what_to_do_and_opens_the_call() -> None:
    opened = payload(note.CallOpened(EVENT, (KIM, SAM)))
    assert opened == {
        "title": "Dinner: are you in?",
        "body": "Answer by 4:30 PM.",
        "navigate": "https://dinnerbell.test/events/7",
        "lang": "en",
        "dir": "ltr",
        "tag": push.topic(1, 7, 2),  # a newer post about the call replaces it on the lock screen
        "renotify": True,  # and still alerts
    }
    assert payload(note.ProposalsReady(EVENT, ()))["body"] == "Voting closes at 5:15 PM."
    assert payload(note.DecisionMade(EVENT, DECISION))["body"] == "Siam Garden, at 6:30 PM."
    made = payload(note.AssignmentMade(EVENT, 1, KIM, (AssignmentRole.PICKUP, AssignmentRole.COORDINATOR), DECISION))
    assert made["title"] == "Dinner: you're picking up and coordinating"
    tomorrow = payload(note.ResponseReminder(EVENT, KIM), NOW - timedelta(days=1))
    assert tomorrow["body"] == "Answer by Thursday 4:30 PM."
    joined = payload(note.GuestJoined(1, KIM, note.PersonInfo(9, "Pat"), "web"))
    assert joined["navigate"] == "https://dinnerbell.test/admin/members"
    direct = payload(note.ResponseReminder(EVENT, KIM))
    assert "tag" not in direct and "renotify" not in direct  # a device keeps every direct message
    moved = payload(note.PlaceChanged(EVENT, KIM, "Taqueria", DECISION, SAM, NOW, ended_roles=(AssignmentRole.COOK,)))
    assert (moved["title"], moved["body"]) == (
        "Dinner moved to Siam Garden",
        "Picked up, at 6:30 PM. You're no longer cooking.",
    )
    home = replace(DECISION, proposal=replace(PICK, mode=Mode.COOK))
    assert payload(note.PlaceChanged(EVENT, KIM, "X", home, SAM, NOW))["body"] == "Cooked at home, at 6:30 PM."
    delivery = replace(DECISION, proposal=replace(PICK, mode=Mode.DELIVERY))
    assert payload(note.PlaceChanged(EVENT, KIM, "X", delivery, SAM, NOW))["body"].startswith("Ordered for delivery")


def test_a_changed_meal_time_names_the_new_time_the_old_one_and_the_place() -> None:
    """#439: the new time, then the place and the way, and the old time. A guest's own push, of
    the message Slack sends whoever invited them, says the same: it names nobody."""
    later = note.MealTimeChanged(EVENT, KIM, NOW + timedelta(hours=3), DECISION, SAM, NOW)
    shown = payload(later)
    assert (shown["title"], shown["body"]) == ("Dinner moved to 6:30 PM", "Siam Garden, picked up. It was 6:00 PM.")
    assert shown["navigate"] == "https://dinnerbell.test/events/7" and "tag" not in shown
    home = replace(DECISION, proposal=replace(PICK, mode=Mode.COOK))
    assert payload(replace(later, decision=home))["body"].startswith("Siam Garden, cooked at home.")
    through = replace(later, member=PAT, via=SAM)
    assert push.audience(through) == (SAM.id, PAT.id)
    for to in (SAM.id, PAT.id):
        text = push.message(through, NOW, to=to)
        assert (text.title, text.body) == (shown["title"], shown["body"])
        assert "Sam" not in text.body and "Pat" not in text.body


def test_a_push_never_names_anyones_answer_or_note() -> None:
    off = note.EventCancelled(EVENT, (KIM,), cancelled_by=SAM, note="Zq7x sick", audience=(KIM, SAM))
    every = [
        note.CallOpened(EVENT, (KIM, SAM), roster=(note.RosterEntry(SAM, note.Status.IN, note="Zq7x"),)),  # type: ignore[attr-defined]
        note.ProposalsReady(EVENT, (PICK,), participants=(KIM, SAM)),
        note.DecisionMade(EVENT, DECISION, locked_by=SAM),
        off,
        note.RoleVacated(EVENT, KIM, note.PersonInfo(9, "Pat"), (AssignmentRole.COOK,)),
        note.CoordinatingGiven(EVENT, KIM, SAM, NOW),
        note.AssignmentEnded(EVENT, KIM, (AssignmentRole.COOK,), SAM, NOW),
        note.RolesToChoose(EVENT, KIM, DECISION, NOW + timedelta(minutes=15)),
        note.CoordinatorPicked(EVENT, KIM),
        note.FeedbackReminder(EVENT, KIM, "Siam Garden", date(2026, 10, 29)),
        note.CallAbandoned(ON_OWN, EndReason.TOO_FEW, audience=(KIM, SAM)),
        note.OfferPosted(OFFERED, SAMS_OFFER, (note.RosterEntry(SAM, Status.IN, note="Zq7x"),), audience=(KIM,)),
    ]
    for notification in every:
        assert notification.kind in push.PUSHED_KINDS
        text = json.dumps(payload(notification))
        assert "Sam" not in text and "Zq7x" not in text and "Pat" not in text, notification.kind


def test_a_long_payload_is_cut_to_fit_one_record() -> None:
    long = note.FeedbackReminder(EVENT, KIM, "Tacos " * 2000, date(2026, 10, 29))
    body = push.message(long, NOW).payload("https://dinnerbell.test")
    assert len(body) <= push.MAX_PAYLOAD_BYTES <= encryption.MAX_PLAINTEXT
    assert json.loads(body)["notification"]["body"].endswith("…")


def test_ttl_lasts_until_the_next_deadline_within_a_minute_and_a_day() -> None:
    assert push.ttl(note.CallOpened(EVENT, ()), NOW) == 90 * 60
    assert push.ttl(note.CallOpened(EVENT, ()), NOW + timedelta(minutes=90)) == 45 * 60  # the vote's
    assert push.ttl(note.ResponseReminder(EVENT, KIM), NOW + timedelta(minutes=89, seconds=50)) == 60
    assert push.ttl(note.DecisionMade(EVENT, DECISION), NOW + timedelta(hours=3)) == 30 * 60
    assert push.ttl(note.GuestJoined(1, KIM, KIM, "web"), NOW) == 24 * 3600
    assert push.ttl(note.CallOpened(EVENT, ()), NOW + timedelta(days=2)) == 24 * 3600  # nothing ahead


def test_urgency_and_one_topic_per_call_run() -> None:
    assert push.urgency("call_opened") == "high"
    assert {push.urgency(k) for k in push.PUSHED_KINDS - {"call_opened"}} == {"normal"}
    topic = push.topic_for(note.CallOpened(EVENT, ()))
    assert topic is not None and len(topic) <= 32
    assert set(topic) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
    assert push.topic_for(note.EventCancelled(EVENT)) == topic  # a call off replaces "are you in?"
    assert push.topic_for(note.ProposalsReady(EVENT, ())) == topic == push.topic_for(note.DecisionMade(EVENT, DECISION))
    assert push.topic_for(SAMPLES["picks_shuffled"]) == topic  # a shuffle replaces "time to vote"
    assert push.message(SAMPLES["picks_shuffled"], NOW).tag == topic
    assert push.topic_for(note.CallOpened(replace(EVENT, run=3), ())) != topic
    for direct in push.DIRECT_PUSHES:  # an offline device keeps every one that asks something
        assert push.topic_for(SAMPLES[direct]) is None, direct


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (201, push.Outcome.SENT),
        (404, push.Outcome.GONE),
        (410, push.Outcome.GONE),
        (401, push.Outcome.REJECTED),
        (403, push.Outcome.REJECTED),
        (413, push.Outcome.FAILED),
        (400, push.Outcome.FAILED),
        (429, push.Outcome.RETRY),
        (500, push.Outcome.RETRY),
        (503, push.Outcome.RETRY),
    ],
)
def test_each_answer_from_the_push_service(status: int, outcome: push.Outcome) -> None:
    assert push.outcome(status) is outcome


# RFC 8291 ---------------------------------------------------------------------------------------


def test_encryption_matches_the_rfc_8291_example() -> None:
    """RFC 8291 section 5 and appendix A: the same keys and salt give the same bytes."""
    server = ec.derive_private_key(
        int.from_bytes(encryption.b64decode("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"), ec.SECP256R1()
    )
    body = encryption.encrypt(
        b"When I grow up, I want to be a watermelon",
        P256DH,
        AUTH,
        _salt=encryption.b64decode("DGv6ra1nlYgDCS1FRnbzlw"),
        _private_key=server,
    )
    header = (
        "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27ml"
        "mlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A8"
    )
    ciphertext = "8pfeW0KbunFT06SuDKoJH9Ql87S1QUrdirN6GcG7sFz1y1sqLgVi1VhjVkHsUoEsbI_0LpXMuGvnzQ"
    assert vapid.b64url(body[: encryption.HEADER_SIZE]) == header
    assert vapid.b64url(body[encryption.HEADER_SIZE :]) == ciphertext


def decrypt(body: bytes, receiver: ec.EllipticCurvePrivateKey, auth: bytes) -> bytes:
    """The user agent's side of RFC 8291, to check a round trip with fresh keys."""
    import hashlib
    import hmac

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    def mac(key: bytes, data: bytes) -> bytes:
        return hmac.new(key, data, hashlib.sha256).digest()

    salt, as_public = body[:16], body[21:86]
    ua_public = receiver.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    shared = receiver.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public))
    ikm = mac(mac(auth, shared), b"WebPush: info\x00" + ua_public + as_public + b"\x01")
    prk = mac(salt, ikm)
    cek = mac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = mac(prk, b"Content-Encoding: nonce\x00\x01")[:12]
    padded = AESGCM(cek).decrypt(nonce, body[86:], None)
    assert padded.endswith(b"\x02")
    return padded[:-1]


def test_a_fresh_push_decrypts_and_never_repeats_its_salt_or_key() -> None:
    from cryptography.hazmat.primitives import serialization

    browser = ec.generate_private_key(ec.SECP256R1())
    point = browser.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    auth = b"0123456789abcdef"
    message = push.message(note.CallOpened(EVENT, ()), NOW).payload("https://dinnerbell.test")
    first = encryption.encrypt(message, vapid.b64url(point), vapid.b64url(auth))
    second = encryption.encrypt(message, vapid.b64url(point), vapid.b64url(auth))
    assert decrypt(first, browser, auth) == message == decrypt(second, browser, auth)
    assert first[:16] != second[:16] and first[21:86] != second[21:86]
    assert len(first) <= encryption.RECORD_SIZE
    with pytest.raises(ValueError, match="at most"):
        encryption.encrypt(b"x" * (encryption.MAX_PLAINTEXT + 1), vapid.b64url(point), vapid.b64url(auth))


# VAPID ------------------------------------------------------------------------------------------

SECRET = "test-secret-key-that-is-long-enough-to-pass-validation"


def test_the_key_pair_comes_from_the_secret_key_alone() -> None:
    first, again = vapid.VapidKeys.from_secret(SECRET), vapid.VapidKeys.from_secret(SECRET)
    assert first.public_key == again.public_key
    assert vapid.VapidKeys.from_secret(SECRET + "x").public_key != first.public_key
    point = base64.urlsafe_b64decode(first.public_key + "=")
    assert len(point) == 65 and point[0] == 4  # uncompressed P-256, as applicationServerKey takes
    assert first.private_key.private_numbers().private_value == vapid.private_value(SECRET)


@pytest.mark.parametrize("secret", [SECRET, "", "a", "é" * 40, "z" * 500])
def test_the_private_key_is_always_in_range(secret: str) -> None:
    value = vapid.private_value(secret)
    assert 1 <= value <= vapid.P256_ORDER - 1
    assert value == vapid.private_value(secret)


def test_the_reduction_maps_the_edges_into_range() -> None:
    """48 bytes reduced mod (n - 1) plus 1: 0 gives 1, and n - 2 gives n - 1."""
    n = vapid.P256_ORDER
    assert 0 % (n - 1) + 1 == 1 and (n - 2) % (n - 1) + 1 == n - 1 and (n - 1) % (n - 1) + 1 == 1


def test_the_token_names_the_push_service_expires_in_12_hours_and_never_an_email() -> None:
    keys = vapid.VapidKeys.from_secret(SECRET)
    token = keys.token("https://web.push.apple.com/QGuQyavXutnMH?x=1", "https://dinnerbell.test", NOW)
    decoded = jwt.decode(token, ECKey.import_key(keys.private_key.public_key()))
    assert decoded.header == {"typ": "JWT", "alg": "ES256"}
    assert decoded.claims == {
        "aud": "https://web.push.apple.com",
        "exp": int((NOW + timedelta(hours=12)).timestamp()),
        "sub": "https://dinnerbell.test",
    }
    header = keys.authorization("https://fcm.googleapis.com/fcm/send/a", "https://dinnerbell.test", NOW)
    assert header.startswith("vapid t=") and header.endswith(f", k={keys.public_key}")


# The request ------------------------------------------------------------------------------------


async def test_the_sender_posts_one_encrypted_push_with_the_rfc_8030_headers() -> None:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(429, headers={"Retry-After": "120"})

    keys = vapid.VapidKeys.from_secret(SECRET)
    client = sender.new_client(httpx.MockTransport(answer))
    target = push.PushTarget(5, "https://fcm.googleapis.com/fcm/send/abc", P256DH, AUTH)
    response = await sender.WebPushSender(keys, "https://dinnerbell.test", client, FakeClock(NOW)).send(
        target, b'{"web_push":8030}', ttl=600, urgency="high", topic="abc"
    )
    await client.aclose()
    assert response == push.PushResponse(429, 120.0)
    (request,) = seen
    assert request.method == "POST" and str(request.url) == target.endpoint
    assert (request.headers["TTL"], request.headers["Urgency"], request.headers["Topic"]) == ("600", "high", "abc")
    assert request.headers["Content-Encoding"] == "aes128gcm"
    assert request.headers["Authorization"].startswith("vapid t=")
    assert len(request.content) == encryption.HEADER_SIZE + len(b'{"web_push":8030}') + 17


async def test_the_sender_never_follows_a_redirect_or_posts_off_the_allowlist() -> None:
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(307, headers={"Location": "https://169.254.169.254/"})

    keys = vapid.VapidKeys.from_secret(SECRET)
    client = sender.new_client(httpx.MockTransport(answer))
    push_sender = sender.WebPushSender(keys, "https://dinnerbell.test", client, FakeClock(NOW))
    target = push.PushTarget(5, "https://fcm.googleapis.com/fcm/send/abc", P256DH, AUTH)
    assert (await push_sender.send(target, b"{}", ttl=60, urgency="normal", topic=None)).status == 307
    assert seen == [target.endpoint]
    with pytest.raises(sender.UnknownPushService, match="subscription 6"):
        await push_sender.send(
            push.PushTarget(6, "https://dinnerbell.test/x", P256DH, AUTH), b"{}", ttl=60, urgency="normal", topic=None
        )
    assert seen == [target.endpoint]
    await client.aclose()


def test_retry_after_is_ascii_seconds_or_a_date_and_at_most_a_day() -> None:
    assert sender.retry_after("99999999999999999999", NOW) == sender.LONGEST_WAIT
    assert sender.retry_after("\u0663\u0660", NOW) is None  # Arabic-Indic digits aren't seconds
    assert sender.retry_after("Fri, 01 Jan 2100 00:00:00 GMT", NOW) == sender.LONGEST_WAIT
    assert sender.retry_after("Thu, 99 Oct 99999 99:99:99 GMT", NOW) is None


def test_retry_after_is_seconds_or_a_date() -> None:
    assert sender.retry_after("30", NOW) == 30.0
    assert sender.retry_after("Thu, 22 Oct 2026 20:02:00 GMT", NOW) == 120.0
    assert sender.retry_after("Thu, 22 Oct 2026 19:00:00 GMT", NOW) == 0.0
    assert sender.retry_after("soon", NOW) is None and sender.retry_after(None, NOW) is None


def test_the_pure_curve_check_agrees_with_cryptography() -> None:
    """``domain.push.on_p256`` uses plain integers; ``cryptography`` decides the same."""
    from cryptography.hazmat.primitives import serialization

    def library(point: bytes) -> bool:
        try:
            ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point)
        except ValueError:
            return False
        return True

    valid = [encryption.b64decode(P256DH)] + [
        ec.generate_private_key(ec.SECP256R1())
        .public_key()
        .public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        for _ in range(20)
    ]
    p = push.P256_P
    good = valid[0]
    x, y = good[1:33], good[33:]
    invalid = [
        b"\x04" + b"\x01" * 64,  # off the curve
        good[:-1] + bytes([good[-1] ^ 1]),  # y nudged off it
        b"\x04" + p.to_bytes(32, "big") + y,  # x not below p
        b"\x04" + x + p.to_bytes(32, "big"),  # y not below p
        b"\x03" + good[1:],  # not uncompressed
        good[:64],
        b"",
    ]
    for point in valid:
        assert push.on_p256(point) and library(point)
    for point in invalid:
        assert not push.on_p256(point) and not library(point), point.hex()


def test_bad_keys_and_a_large_payload_raise_different_errors() -> None:
    with pytest.raises(encryption.BadKeys):
        encryption.encrypt(b"{}", "not*base64", AUTH)
    with pytest.raises(encryption.BadKeys):
        encryption.encrypt(b"{}", vapid.b64url(b"\x04" + b"\x01" * 64), AUTH)
    with pytest.raises(encryption.BadKeys):
        encryption.encrypt(b"{}", P256DH, vapid.b64url(b"short"))
    with pytest.raises(push.PushTooLarge):
        encryption.encrypt(b"x" * (encryption.MAX_PLAINTEXT + 1), P256DH, AUTH)
    assert not issubclass(push.PushTooLarge, encryption.BadKeys)


async def test_only_bad_keys_become_undeliverable_in_the_sender() -> None:
    client = sender.new_client(httpx.MockTransport(lambda request: httpx.Response(201)))
    push_sender = sender.WebPushSender(
        vapid.VapidKeys.from_secret(SECRET), "https://dinnerbell.test", client, FakeClock(NOW)
    )
    endpoint = "https://fcm.googleapis.com/fcm/send/abc"
    with pytest.raises(push.UndeliverableKeys):
        await push_sender.send(push.PushTarget(5, endpoint, "AAAA", AUTH), b"{}", ttl=60, urgency="normal", topic=None)
    big = b"x" * (encryption.MAX_PLAINTEXT + 1)
    with pytest.raises(push.PushTooLarge):
        await push_sender.send(push.PushTarget(5, endpoint, P256DH, AUTH), big, ttl=60, urgency="normal", topic=None)
    await client.aclose()


async def test_the_push_client_ignores_proxy_and_ca_variables(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """#326: like menu links and the weather, pushes go straight to the push service, verified
    against the bundled certificate authorities, whatever the environment says."""
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))  # would fail to load if read
    client = sender.new_client()
    try:
        assert client.trust_env is False
        assert not client._mounts  # private in httpx 0.28: no proxy transport for any URL
    finally:
        await client.aclose()
