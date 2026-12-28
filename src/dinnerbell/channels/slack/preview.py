# SPDX-License-Identifier: AGPL-3.0-or-later
"""Sample messages for ``dinnerbell slack preview``, and the cases the golden tests pin down.

Paste the printed JSON into Slack's Block Kit Builder (app.slack.com/block-kit-builder) to see
a message without a workspace. Samples use a fixed household: Alex (admin, coordinating), Sam
(cooks), Kim, and Lee. Lee has no Slack user, so Lee shows as a plain name, not a mention.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from dinnerbell.channels.slack import ids
from dinnerbell.channels.slack.blocks import Directory, with_version_footer
from dinnerbell.channels.slack.messages import (
    CardGuest,
    GoingOutCard,
    RenderContext,
    posted_reply,
    reminder_message,
    render,
    schedule_reply,
    started_reply,
    your_answer,
)
from dinnerbell.channels.slack.views import (
    HomeLinks,
    adjust_modal,
    adjust_opened,
    assign_modal,
    away_modal,
    cancel_modal,
    close_modal,
    decision_time_modal,
    details_modal,
    feedback_modal,
    going_out_modal,
    home_view,
    invite_modal,
    log_modal,
    nominate_modal,
    offer_modal,
    pick_modal,
    proposal_modal,
)
from dinnerbell.domain import labels
from dinnerbell.domain import notifications as note
from dinnerbell.domain.away import Away
from dinnerbell.domain.badges import (
    BADGES,
    BY_KEY,
    DEFAULT_LADDERS,
    TIERS,
    Announcement,
    Award,
    BadgeKey,
    Tier,
    news_order,
    progress,
)
from dinnerbell.domain.catalog import CatalogItem, ItemKind, Mode, Tag, TagKind
from dinnerbell.domain.events import (
    AssignmentRole,
    EndReason,
    Event,
    EventKind,
    EventState,
    GoingOut,
    ProposalSource,
    Response,
    RoleOffer,
    Status,
    Window,
)
from dinnerbell.domain.feedback import FeedbackInput, MealFacts, PlaceIssue, Rating
from dinnerbell.domain.going_out import STAYING_IN_NOTE, GoingOutCount, PlacesToEat
from dinnerbell.domain.meals import MemberRef, Slot
from dinnerbell.domain.members import Capabilities, Member, Role
from dinnerbell.domain.schedule import DEFAULT_SLOTS
from dinnerbell.services.announcements import MAX_BADGES
from dinnerbell.services.event_views import (
    EventView,
    NominationView,
    Permissions,
    ProposalView,
    RolesChoice,
    TodayView,
)
from dinnerbell.services.feedback import Awaiting, FeedbackForm
from dinnerbell.services.meals import LogForm
from dinnerbell.services.offers import OfferForm, SlotDefaults
from dinnerbell.services.stats import MemberStats

BASE_URL = "https://dinnerbell.example.com"
ZONE = "America/Chicago"
DAY = date(2026, 10, 22)

ALEX = note.PersonInfo(1, "Alex")
SAM = note.PersonInfo(2, "Sam")
KIM = note.PersonInfo(3, "Kim")
LEE = note.PersonInfo(4, "Lee")
PAT = note.PersonInfo(9, "Pat")
"""A guest (#38)."""
DIRECTORY = Directory({1: "U01ALEX", 2: "U02SAM", 3: "U03KIM"})

TACOS = note.ItemInfo(11, "Sam's Tacos", ItemKind.HOME, cuisines=("Mexican",))
SIAM = note.ItemInfo(
    12,
    "Siam Garden",
    ItemKind.RESTAURANT,
    url="https://siam.example/menu",
    order_url="https://siam.example/order",
    cuisines=("Thai",),
)
TAQUERIA = note.ItemInfo(13, "Taqueria <Lupita> & Co", ItemKind.RESTAURANT, cuisines=("Mexican",))


def event(state: EventState = EventState.COLLECTING, *, coordinator: note.PersonInfo | None = None) -> note.EventInfo:
    return note.EventInfo(
        id=7,
        household_id=1,
        slot=Slot.DINNER,
        day=DAY,
        state=state,
        run=1,
        path="/events/7",
        timezone=ZONE,
        respond_deadline=datetime(2026, 10, 22, 21, 30, tzinfo=UTC),
        vote_deadline=datetime(2026, 10, 22, 22, 15, tzinfo=UTC) if state is not EventState.COLLECTING else None,
        coordinator=coordinator,
    )


ROSTER = (
    note.RosterEntry(ALEX, Status.IN, offers=(RoleOffer.PICKUP,)),
    note.RosterEntry(
        SAM,
        Status.IN,
        guests=1,
        guest_needs=("Vegetarian",),
        eat_from=time(18, 40),
        offers=(RoleOffer.COOK,),
        suggestions=("Sam's Tacos",),
        note="Home late, but I'll cook if it's easy.",
    ),
    note.RosterEntry(KIM, Status.MAYBE),
)
OUT_ROSTER = (ROSTER[0], replace(ROSTER[1], going_out=True), ROSTER[2])
"""Sam offered to cook, and has **I'll go out** on too (#57)."""
AWAY_ENTRY = note.RosterEntry(LEE, Status.OUT, away_until=date(2026, 10, 27))
"""Lee is away until Tuesday (FR-63), so the call answered them Out."""
PROPOSALS = (
    note.ProposalInfo(
        21,
        1,
        TACOS,
        Mode.COOK,
        ("Suggested by Sam.", "New to the household."),
        ProposalSource.SYSTEM,
        voters=(ALEX, SAM),
    ),
    note.ProposalInfo(22, 2, SIAM, Mode.PICKUP, ("Alex can pick up.",), ProposalSource.SYSTEM, voters=(LEE,)),
    note.ProposalInfo(23, 3, TAQUERIA, Mode.DELIVERY, ("Added by Kim.",), ProposalSource.MEMBER, proposed_by=KIM),
)
DECISION = note.DecisionInfo(
    proposal=PROPOSALS[0],
    meal_time=datetime(2026, 10, 22, 23, 45, tzinfo=UTC),
    head_count=3,
    participants=(note.ParticipantInfo(ALEX), note.ParticipantInfo(SAM, guests=1)),
    assignments=(
        note.AssignmentInfo(AssignmentRole.COOK, SAM),
        note.AssignmentInfo(AssignmentRole.COORDINATOR, ALEX),
    ),
    dietary_notes=("Vegetarian",),
)
DELIVERY = replace(
    DECISION,
    proposal=note.ProposalInfo(22, 2, SIAM, Mode.DELIVERY, ("Lee can order.",), ProposalSource.SYSTEM, voters=(LEE,)),
    assignments=(note.AssignmentInfo(AssignmentRole.ORDER, LEE),),
    dietary_notes=(),
)
TWO_ROLES = replace(
    DECISION,
    assignments=(note.AssignmentInfo(AssignmentRole.COOK, SAM), note.AssignmentInfo(AssignmentRole.COORDINATOR, SAM)),
)
WAITING = (KIM, LEE)
VOTING = event(EventState.VOTING, coordinator=ALEX)
DECIDED = replace(
    event(EventState.DECIDED, coordinator=ALEX), plan=note.PlanInfo("Sam's Tacos", Mode.COOK, DECISION.meal_time)
)
REASON = "Pizza at Grandma's"
CANCELLED = replace(event(EventState.CANCELLED, coordinator=ALEX), ended_by=ALEX, end_note=REASON)
EARLY = replace(
    event(), day=date(2026, 10, 23), respond_deadline=datetime(2026, 10, 23, 21, 30, tzinfo=UTC), early=True
)
"""Posted the evening before its day (issue #59)."""

LUNCH_OFFER = replace(
    event(),
    id=9,
    slot=Slot.LUNCH,
    path="/events/9",
    respond_deadline=datetime(2026, 10, 22, 17, 30, tzinfo=UTC),
    kind=EventKind.OFFER,
)
"""Alex's lunch offer: picking up Siam Garden at 12:30 PM, with 3 servings spare."""
OFFER = note.OfferInfo(ALEX, SIAM, Mode.PICKUP, datetime(2026, 10, 22, 17, 30, tzinfo=UTC), capacity=3, taken=2)
OFFER_ROSTER = (
    note.RosterEntry(ALEX, Status.IN),
    note.RosterEntry(SAM, Status.IN, guests=1, guest_needs=("Vegetarian",)),
)
FULL_OFFER = replace(OFFER, taken=3, dietary_notes=("Vegetarian",))
FULL_ROSTER = (*OFFER_ROSTER, note.RosterEntry(KIM, Status.IN))

# Joining late (#76): Lee joined late and takes part; Kim joined late, and Alex took her off.
LATE_ROSTER = (
    *ROSTER[:2],
    note.RosterEntry(LEE, Status.IN, offers=(RoleOffer.ORDER,), late=True),
    note.RosterEntry(KIM, Status.OUT, late=True),
)
LATE_JOINERS = (note.LateJoinerInfo(KIM, taking_part=False), note.LateJoinerInfo(LEE))
LATE_PROPOSALS = (
    replace(PROPOSALS[0], voters=(ALEX, LEE), uncounted=(LEE.id,)),
    replace(
        PROPOSALS[1],
        voters=(SAM,),
        warnings=("⚠ A guest of someone who joined late needs Vegetarian, and this isn't marked that way.",),
    ),
    PROPOSALS[2],
)
LATE_DECISION = replace(
    DECISION,
    proposal=replace(
        DECISION.proposal,
        warnings=("⚠ A guest of someone who joined late needs Vegetarian, and this isn't marked that way.",),
    ),
    head_count=4,
    participants=(*DECISION.participants, note.ParticipantInfo(LEE, late=True)),
)

# Coordinator powers (#87): a tie, a shuffle, and the coordinator's choice of roles.
TIED_PROPOSALS = (
    replace(PROPOSALS[0], voters=(ALEX,), tied=True),
    replace(PROPOSALS[1], voters=(SAM,), tied=True),
    replace(PROPOSALS[2], voters=()),
)
SHUFFLED_VOTING = replace(VOTING, shuffle_note="Alex shuffled the proposals (2 replaced).")
TIE_DECISION = replace(DELIVERY, tie_note="Tied; Alex (coordinator) chose")
ROLES_DUE = datetime(2026, 10, 22, 23, 0, tzinfo=UTC)
EARLIER_MEAL = datetime(2026, 10, 22, 23, 15, tzinfo=UTC)
"""The meal time before a change (#439), half an hour before ``DECISION``'s."""
PENDING_DECISION = replace(
    DECISION,
    assignments=(note.AssignmentInfo(AssignmentRole.COORDINATOR, ALEX),),
    tie_note="Tied; least recently eaten",
    roles_due_at=ROLES_DUE,
    assign_roles=True,
)
PICKUP_DECISION = replace(DECISION, proposal=replace(PROPOSALS[0], mode=Mode.PICKUP), assignments=(), dietary_notes=())
WAY_OPEN_DECISION = replace(
    PENDING_DECISION,
    proposal=replace(PROPOSALS[0], mode=Mode.PICKUP, ways=(Mode.PICKUP, Mode.DELIVERY)),
)

# Going out to eat (#57): Sam nominated Taco Place, and Kim asked Dinnerbell to pick.
TACO_PLACE = note.ItemInfo(14, "Taco Place", ItemKind.RESTAURANT, cuisines=("Mexican",))
OUT_OFFER = replace(OFFER, item=TACO_PLACE, mode=Mode.DINE_IN)
"""Alex is going out to Taco Place for lunch, with 1 of 3 seats left (#57)."""
NOMINATIONS = (
    note.NominationInfo(61, "Taco Place", SAM),
    note.NominationInfo(62, labels.DINNERBELL_PICKS, KIM, dinnerbell_picks=True),
)
TIE_DUE = datetime(2026, 10, 22, 21, 45, tzinfo=UTC)
TIED = replace(VOTING, going_out=GoingOut.TIED, going_out_due_at=TIE_DUE)
"""The answers tied between eating at home and going out: Alex chooses by 4:45 PM."""
GOING_OUT = replace(VOTING, going_out=GoingOut.OUT)
OUT_PROPOSALS = (
    note.ProposalInfo(
        24, 1, TACO_PLACE, Mode.DINE_IN, ("Nominated by Sam.",), ProposalSource.MEMBER, proposed_by=SAM, voters=(ALEX,)
    ),
    note.ProposalInfo(25, 2, SIAM, Mode.DINE_IN, ("Picked for Kim.",), ProposalSource.SYSTEM),
)
OUT_DECISION = note.DecisionInfo(
    proposal=OUT_PROPOSALS[0],
    meal_time=DECISION.meal_time,
    head_count=3,
    participants=DECISION.participants,
    assignments=(note.AssignmentInfo(AssignmentRole.COORDINATOR, ALEX),),
)
OUT_DECIDED = replace(
    event(EventState.DECIDED, coordinator=ALEX),
    going_out=GoingOut.OUT,
    plan=note.PlanInfo("Taco Place", Mode.DINE_IN, DECISION.meal_time),
)

DINNER_SCHEDULE = note.SlotScheduleInfo(
    enabled=True,
    call_time=time(15, 0),
    response_minutes=90,
    vote_minutes=45,
    reminder_minutes=15,
    meal_time=time(18, 30),
    modes=(Mode.PICKUP, Mode.DELIVERY),
)

CHEF_BRONZE = note.BadgeTier("Chef", "Bronze")
FIRST_SCOUT = note.BadgeTier("Scout", "First")
BADGE_NEWS = (
    note.BadgeNews(ALEX, (note.BadgeTier("Full Table", "First"), note.BadgeTier("Quarterback", "First"))),
    note.BadgeNews(SAM, (CHEF_BRONZE,)),
)
KIM_MONTH = {
    BadgeKey.CHEF: Tier.DIAMOND,
    BadgeKey.ROAD_RUNNER: Tier.GOLD,
    BadgeKey.ORDER_UP: Tier.FIRST,
    BadgeKey.QUARTERBACK: Tier.GOLD,
    BadgeKey.FULL_TABLE: Tier.SILVER,
    BadgeKey.EARLY_BIRD: Tier.BRONZE,
    BadgeKey.BRIGHT_IDEA: Tier.GOLD,
    BadgeKey.SCOUT: Tier.SILVER,
    BadgeKey.EXPLORER: Tier.GOLD,
    BadgeKey.GOOD_HOST: Tier.FIRST,
    BadgeKey.ON_A_ROLL: Tier.SILVER,
    BadgeKey.GAMBLER: Tier.FIRST,
}
"""Kim's badges in a busy month: every badge but Food Critic, which is never in a badge post, at
mixed tiers, so the samples show the order of ``news_order``."""
KIM_EARNED = tuple(
    note.BadgeTier(BY_KEY[key].name, tier.label)
    for key, tier in sorted(KIM_MONTH.items(), key=lambda kt: news_order(*kt))
)
MANY_BADGES = (
    note.BadgeNews(KIM, KIM_EARNED[:MAX_BADGES], more=len(KIM_EARNED) - MAX_BADGES, rest=KIM_EARNED[MAX_BADGES:]),
    *(note.BadgeNews(note.PersonInfo(20 + n, f"Member {n}"), (FIRST_SCOUT,)) for n in range(9)),
)
THANKS = (
    note.ThanksGroup("cooked", (ALEX, SAM)),
    note.ThanksGroup("picked_up", (KIM,)),
    note.ThanksGroup("ordered", (SAM,)),
    note.ThanksGroup("coordinated", (ALEX,)),
)
RECAP = note.MonthlyRecap(
    household_id=1,
    month=date(2026, 10, 1),
    meals=24,
    cuisines=("Indian", "Mexican", "Thai"),
    first_cuisines=("Thai",),
    new_items=3,
    new_item_names=("Pad Thai", "Pho <Saigon>", "Tikka Masala"),
    thanks=THANKS,
    badges=BADGE_NEWS,
)


def _award(n: int, badge: BadgeKey, tier: Tier) -> Award:
    return Award(n, 1, KIM.id, badge, tier, datetime(2026, 10, 20, tzinfo=UTC), Announcement.ANNOUNCED)


def _stats(counts: dict[BadgeKey, int], earned: tuple[Award, ...]) -> MemberStats:
    steps = tuple(
        progress(b, counts.get(b.key, 0), DEFAULT_LADDERS, earned=[a.tier for a in earned if a.badge is b.key])
        for b in BADGES
    )
    return MemberStats(KIM.id, {}, steps, earned)


KIM_BADGES = _stats(
    {BadgeKey.CHEF: 43, BadgeKey.SCOUT: 1, BadgeKey.EXPLORER: 5},
    (
        _award(1, BadgeKey.CHEF, Tier.FIRST),
        _award(2, BadgeKey.CHEF, Tier.BRONZE),
        _award(3, BadgeKey.SCOUT, Tier.FIRST),
        _award(4, BadgeKey.EXPLORER, Tier.FIRST),
        _award(5, BadgeKey.EXPLORER, Tier.BRONZE),
    ),
)
KIM_NO_BADGES = _stats({}, ())

NOTIFICATIONS: dict[str, Callable[[], note.Notification]] = {
    "call_opened": lambda: note.CallOpened(event(), (ALEX, KIM, LEE, SAM), waiting_on=(ALEX, KIM, LEE, SAM)),
    "call_opened_early": lambda: note.CallOpened(EARLY, (ALEX, KIM, LEE, SAM), waiting_on=(ALEX, KIM, LEE, SAM)),
    "badges_earned": lambda: note.BadgesEarned(1, 12, BADGE_NEWS),
    "badges_earned_one": lambda: note.BadgesEarned(1, 14, BADGE_NEWS[1:]),
    "badges_earned_many": lambda: note.BadgesEarned(1, 15, MANY_BADGES[:10], more_people=3),
    "monthly_recap": lambda: RECAP,
    "monthly_recap_quiet": lambda: note.MonthlyRecap(household_id=1, month=date(2026, 12, 1), meals=2),
    "monthly_recap_big": lambda: replace(
        RECAP,
        month=date(2026, 12, 1),
        cuisines=tuple(f"Cuisine {n}" for n in range(12)),
        first_cuisines=("Cuisine 3", "Cuisine 4"),
        new_items=40,
        new_item_names=tuple(f"Dish {n}" for n in range(5)),
        thanks=(
            note.ThanksGroup("cooked", tuple(note.PersonInfo(30 + n, f"Member {n}") for n in range(15)), more=4),
            note.ThanksGroup("picked_up", (KIM,)),
        ),
        badges=MANY_BADGES[:10],
        more_badges=2,
    ),
    "monthly_recap_art": lambda: replace(RECAP, badges=MANY_BADGES[:10], more_badges=2),
    "call_updated": lambda: note.CallUpdated(event(), ROSTER, (LEE,), head_count=3),
    "call_updated_voting": lambda: note.CallUpdated(VOTING, ROSTER, (), head_count=3),
    "call_updated_voting_no_coordinator": lambda: note.CallUpdated(event(EventState.VOTING), ROSTER, (), head_count=3),
    "call_updated_decided": lambda: note.CallUpdated(DECIDED, ROSTER, (), head_count=3),
    "call_updated_done": lambda: note.CallUpdated(event(EventState.DONE, coordinator=ALEX), ROSTER, (), 3),
    "call_updated_abandoned": lambda: note.CallUpdated(event(EventState.ABANDONED), ROSTER[2:], (LEE,), 0),
    "call_updated_missed": lambda: note.CallUpdated(
        replace(event(EventState.ABANDONED), end_reason=EndReason.MISSED), ROSTER, (LEE,), 3
    ),
    "call_updated_cancelled": lambda: note.CallUpdated(CANCELLED, ROSTER, (LEE,), 3),
    "response_reminder": lambda: note.ResponseReminder(event(), KIM),
    "maybe_resolved": lambda: note.MaybeResolved(VOTING, KIM),
    "proposals_ready": lambda: note.ProposalsReady(
        VOTING, tuple(replace(p, voters=()) for p in PROPOSALS), 3, participants=(ALEX, SAM)
    ),
    "proposals_updated": lambda: note.ProposalsUpdated(VOTING, PROPOSALS, 3, participants=(ALEX, SAM)),
    "proposals_updated_closed": lambda: note.ProposalsUpdated(DECIDED, PROPOSALS, 3, participants=(ALEX, SAM)),
    "decision_made": lambda: note.DecisionMade(DECIDED, DECISION, locked_by=ALEX),
    "decision_made_by_vote": lambda: note.DecisionMade(DECIDED, DELIVERY),
    "decision_updated": lambda: note.DecisionUpdated(DECIDED, DECISION, locked_by=ALEX),
    "decision_updated_cancelled": lambda: note.DecisionUpdated(CANCELLED, DECISION),
    "decision_updated_done": lambda: note.DecisionUpdated(event(EventState.DONE, coordinator=ALEX), DECISION),
    "call_updated_replaced": lambda: note.CallUpdated(replace(DECIDED, replaced=True), ROSTER, (), head_count=3),
    "proposals_updated_replaced": lambda: note.ProposalsUpdated(
        replace(VOTING, replaced=True), PROPOSALS, 3, participants=(ALEX, SAM)
    ),
    "decision_updated_replaced": lambda: note.DecisionUpdated(replace(DECIDED, replaced=True), DECISION, ALEX),
    "assignment_made": lambda: note.AssignmentMade(DECIDED, 31, SAM, (AssignmentRole.COOK,), DECISION),
    "assignment_made_two_roles": lambda: note.AssignmentMade(
        DECIDED, 33, SAM, (AssignmentRole.COOK, AssignmentRole.COORDINATOR), TWO_ROLES
    ),
    "assignment_made_order": lambda: note.AssignmentMade(DECIDED, 32, LEE, (AssignmentRole.ORDER,), DELIVERY),
    "assignment_made_three_roles": lambda: note.AssignmentMade(
        DECIDED, 37, ALEX, (AssignmentRole.PICKUP, AssignmentRole.ORDER, AssignmentRole.COORDINATOR), PICKUP_DECISION
    ),
    "call_abandoned": lambda: note.CallAbandoned(event(EventState.ABANDONED), EndReason.TOO_FEW, head_count=1),
    "call_abandoned_no_coverage": lambda: note.CallAbandoned(event(EventState.ABANDONED), EndReason.NO_COVERAGE, 3),
    "call_abandoned_needs_unmet": lambda: note.CallAbandoned(
        event(EventState.ABANDONED), EndReason.NO_COVERAGE, 3, needs_unmet=True
    ),
    "call_abandoned_catalog_empty": lambda: note.CallAbandoned(
        event(EventState.ABANDONED), EndReason.NO_COVERAGE, 3, catalog_empty=True
    ),
    "event_cancelled": lambda: note.EventCancelled(
        CANCELLED, (ALEX, SAM), cancelled_by=ALEX, note=REASON, audience=(ALEX, KIM, SAM)
    ),
    "event_cancelled_breakfast": lambda: note.EventCancelled(
        replace(event(EventState.CANCELLED), slot=Slot.BREAKFAST), (ALEX, SAM), cancelled_by=ALEX, audience=(ALEX, SAM)
    ),
    "event_cancelled_no_reason": lambda: note.EventCancelled(
        event(EventState.CANCELLED), (ALEX, SAM), cancelled_by=ALEX, audience=(ALEX, KIM, LEE, SAM)
    ),
    "assignment_cancelled": lambda: note.AssignmentCancelled(
        CANCELLED, SAM, (AssignmentRole.COOK,), DECISION, cancelled_by=ALEX, note=REASON
    ),
    "assignment_cancelled_rerun": lambda: note.AssignmentCancelled(
        replace(DECIDED, replaced=True), SAM, (AssignmentRole.PICKUP,), DECISION, cancelled_by=ALEX
    ),
    "started_call_cancelled": lambda: note.StartedCallCancelled(
        replace(event(EventState.CANCELLED), day=date(2026, 10, 23)), KIM, cancelled_by=ALEX
    ),
    "schedule_changed": lambda: note.ScheduleChanged(
        household_id=1,
        change_id="0123456789abcdef",
        slot=Slot.DINNER,
        changed_by=note.PersonInfo(9, "<!channel> & *Co*"),
        before=DINNER_SCHEDULE,
        after=replace(DINNER_SCHEDULE, call_time=time(11, 0), response_minutes=60, modes=(Mode.COOK, Mode.PICKUP)),
        starts_on=date(2026, 10, 23),
        path="/schedule",
        kept_today_at=time(15, 0),
    ),
    "call_discarded": lambda: note.CallDiscarded(DECIDED, "event:7:run1:call"),
    "offer_posted": lambda: note.OfferPosted(LUNCH_OFFER, replace(OFFER, taken=0), OFFER_ROSTER[:1], 1),
    "offer_updated": lambda: note.OfferUpdated(
        LUNCH_OFFER, replace(OFFER, dietary_notes=("Vegetarian",)), OFFER_ROSTER, 3
    ),
    "offer_updated_full": lambda: note.OfferUpdated(LUNCH_OFFER, FULL_OFFER, FULL_ROSTER, 4),
    "offer_updated_closed": lambda: note.OfferUpdated(
        replace(LUNCH_OFFER, state=EventState.DECIDED), FULL_OFFER, FULL_ROSTER, 4
    ),
    "offer_updated_done": lambda: note.OfferUpdated(
        replace(LUNCH_OFFER, state=EventState.DONE), FULL_OFFER, FULL_ROSTER, 4
    ),
    "offer_updated_cancelled": lambda: note.OfferUpdated(
        replace(LUNCH_OFFER, state=EventState.CANCELLED, ended_by=ALEX, end_note="Siam is closed today"),
        OFFER,
        OFFER_ROSTER,
        3,
    ),
    "offer_posted_going_out": lambda: note.OfferPosted(LUNCH_OFFER, OUT_OFFER, OFFER_ROSTER, 3),
    "offer_updated_going_out_full": lambda: note.OfferUpdated(LUNCH_OFFER, replace(OUT_OFFER, taken=3), FULL_ROSTER, 4),
    "offer_full": lambda: note.OfferFull(LUNCH_OFFER, ALEX, FULL_OFFER),
    "offer_cancelled": lambda: note.EventCancelled(
        replace(LUNCH_OFFER, state=EventState.CANCELLED), (ALEX, SAM), cancelled_by=ALEX, audience=(ALEX, SAM)
    ),
    "guest_invited": lambda: note.GuestInvited(event(), PAT, KIM),
    "guest_joined": lambda: note.GuestJoined(
        1, ALEX, note.PersonInfo(9, "Pat <Slack> & *Co*"), "slack", slack_user_id="U07PAT"
    ),
    "guest_joined_web": lambda: note.GuestJoined(
        1, ALEX, PAT, "web", unlinked=(KIM,), slack_user_id="U07PAT", slack_email="pat@example.com"
    ),
    "guest_joined_unlinked": lambda: note.GuestJoined(
        1, ALEX, PAT, "slack", unlinked=(KIM, LEE), slack_user_id="U07PAT", slack_email="pat@example.com"
    ),
    "guest_joined_slack_guest": lambda: note.GuestJoined(
        1, ALEX, PAT, "slack", slack_user_id="U07PAT", slack_email="pat@example.com", slack_guest_account=True
    ),
    "response_reminder_guest": lambda: note.ResponseReminder(event(), PAT, guest=True),
    "role_vacated": lambda: note.RoleVacated(DECIDED, ALEX, PAT, (AssignmentRole.PICKUP,)),
    "role_vacated_admin": lambda: note.RoleVacated(
        replace(DECIDED, coordinator=None), ALEX, PAT, (AssignmentRole.PICKUP,)
    ),
    "link_needed": lambda: note.LinkNeeded(
        1, ALEX, KIM, "U09KIM", "Kim <K> & *Co*", "join", slack_email="kim@example.com"
    ),
    "link_needed_hourly": lambda: note.LinkNeeded(1, ALEX, KIM, "U09KIM", "", "hourly", slack_email="kim@example.com"),
    "link_needed_hourly_admin": lambda: note.LinkNeeded(
        1, ALEX, ALEX, "U01ALEX", "", "hourly", slack_email="alex@example.com", member_is_admin=True
    ),
    "assignment_made_for_guest": lambda: note.AssignmentMade(
        DECIDED, 34, PAT, (AssignmentRole.PICKUP,), replace(DECISION, dietary_notes=("Vegetarian",)), via=KIM
    ),
    "assignment_cancelled_for_guest": lambda: note.AssignmentCancelled(
        CANCELLED, PAT, (AssignmentRole.PICKUP,), DECISION, cancelled_by=ALEX, note=REASON, via=KIM
    ),
    "call_updated_voting_late": lambda: note.CallUpdated(VOTING, LATE_ROSTER, (), head_count=4),
    "call_updated_away": lambda: note.CallUpdated(event(), (*ROSTER, AWAY_ENTRY), (), head_count=3),
    "proposals_updated_late": lambda: note.ProposalsUpdated(VOTING, LATE_PROPOSALS, 4, LATE_JOINERS, (ALEX, SAM, KIM)),
    "proposals_updated_late_closed": lambda: note.ProposalsUpdated(
        DECIDED, LATE_PROPOSALS, 4, LATE_JOINERS[1:], (ALEX, SAM, KIM)
    ),
    "decision_made_late": lambda: note.DecisionMade(DECIDED, LATE_DECISION),
    "late_join_changed": lambda: note.LateJoinChanged(VOTING, KIM, False, ALEX, VOTING.respond_deadline),
    "late_join_changed_back": lambda: note.LateJoinChanged(VOTING, KIM, True, ALEX, VOTING.respond_deadline),
    "proposals_updated_tied": lambda: note.ProposalsUpdated(
        VOTING, TIED_PROPOSALS, 3, participants=(ALEX, SAM), shuffles_left=3, shuffles=0
    ),
    "proposals_updated_shuffled": lambda: note.ProposalsUpdated(
        SHUFFLED_VOTING, PROPOSALS, 3, participants=(ALEX, SAM), shuffles_left=2, shuffles=1
    ),
    "decision_made_tie": lambda: note.DecisionMade(DECIDED, TIE_DECISION),
    "decision_made_roles_pending": lambda: note.DecisionMade(DECIDED, PENDING_DECISION),
    "decision_updated_assign_roles": lambda: note.DecisionUpdated(
        event(EventState.DECIDED), replace(DECISION, assign_roles=True)
    ),
    "assignment_made_assigned": lambda: note.AssignmentMade(
        DECIDED, 35, SAM, (AssignmentRole.COOK,), DECISION, assigned_by=ALEX
    ),
    "assignment_made_assigned_handed_off": lambda: note.AssignmentMade(
        replace(DECIDED, coordinator=KIM), 36, SAM, (AssignmentRole.COOK,), DECISION, assigned_by=ALEX
    ),
    "assignment_made_assigned_for_guest": lambda: note.AssignmentMade(
        DECIDED, 38, PAT, (AssignmentRole.PICKUP,), DECISION, via=KIM, assigned_by=ALEX
    ),
    "coordinating_given": lambda: note.CoordinatingGiven(event(coordinator=KIM), KIM, ALEX, ROLES_DUE),
    "coordinating_given_late": lambda: note.CoordinatingGiven(
        replace(VOTING, coordinator=KIM), KIM, ALEX, ROLES_DUE, late=True
    ),
    "coordinator_picked": lambda: note.CoordinatorPicked(replace(VOTING, coordinator=KIM), KIM),
    "going_out_nominated": lambda: note.GoingOutNominated(event(), SAM, KIM, "Taco Place", 1),
    "going_out_no_place": lambda: note.GoingOutNoPlace(VOTING, SAM),
    "going_out_at_home": lambda: note.GoingOutAtHome(event(), SAM, ROLES_DUE),
    "coordinator_picked_going_out": lambda: note.CoordinatorPicked(replace(GOING_OUT, coordinator=KIM), KIM),
    "going_out_to_choose": lambda: note.GoingOutToChoose(replace(VOTING, coordinator=KIM), KIM, TIE_DUE, 2),
    "going_out_to_choose_picked": lambda: note.GoingOutToChoose(
        replace(VOTING, coordinator=KIM), KIM, TIE_DUE, 2, picked=True
    ),
    "call_updated_going_out": lambda: note.CallUpdated(
        event(), OUT_ROSTER, (LEE,), head_count=3, nominations=NOMINATIONS, at_home=1, going_out=2
    ),
    "call_updated_going_out_no_place": lambda: note.CallUpdated(
        replace(VOTING, going_out=GoingOut.NO_PLACE, going_out_note=STAYING_IN_NOTE), ROSTER, (), head_count=3
    ),
    "call_updated_going_out_tied": lambda: note.CallUpdated(TIED, ROSTER, (), head_count=3),
    "call_updated_going_out_voting": lambda: note.CallUpdated(GOING_OUT, ROSTER, (), head_count=3),
    "call_updated_going_out_decided": lambda: note.CallUpdated(OUT_DECIDED, ROSTER, (), head_count=3),
    "response_reminder_going_out": lambda: note.ResponseReminder(event(), KIM, going_out=True),
    "proposals_updated_going_out": lambda: note.ProposalsUpdated(GOING_OUT, OUT_PROPOSALS, 3, participants=(ALEX,)),
    "decision_made_going_out": lambda: note.DecisionMade(OUT_DECIDED, OUT_DECISION),
    "decision_updated_going_out": lambda: note.DecisionUpdated(OUT_DECIDED, OUT_DECISION, locked_by=ALEX),
    "assignment_ended": lambda: note.AssignmentEnded(DECIDED, SAM, (AssignmentRole.COOK,), ALEX, ROLES_DUE),
    "assignment_ended_for_guest": lambda: note.AssignmentEnded(
        DECIDED, PAT, (AssignmentRole.PICKUP,), ALEX, ROLES_DUE, via=KIM
    ),
    "roles_to_choose": lambda: note.RolesToChoose(DECIDED, ALEX, PENDING_DECISION, ROLES_DUE),
    "roles_to_choose_way_open": lambda: note.RolesToChoose(DECIDED, ALEX, WAY_OPEN_DECISION, ROLES_DUE),
    "place_changed": lambda: note.PlaceChanged(DECIDED, SAM, "Siam Garden", DECISION, ALEX, ROLES_DUE),
    "place_changed_for_guest": lambda: note.PlaceChanged(
        DECIDED, SAM, "Siam Garden", DECISION, ALEX, ROLES_DUE, via=LEE
    ),
    "place_changed_role_ended": lambda: note.PlaceChanged(
        DECIDED, SAM, "Siam Garden", DECISION, ALEX, ROLES_DUE, ended_roles=(AssignmentRole.PICKUP,)
    ),
    "meal_time_changed": lambda: note.MealTimeChanged(DECIDED, SAM, EARLIER_MEAL, DECISION, ALEX, ROLES_DUE),
    "meal_time_changed_for_guest": lambda: note.MealTimeChanged(
        DECIDED, SAM, EARLIER_MEAL, DECISION, ALEX, ROLES_DUE, via=LEE
    ),
    "assignment_made_at_a_new_place": lambda: note.AssignmentMade(
        DECIDED, 31, SAM, (AssignmentRole.COOK,), DECISION, was="Siam Garden"
    ),
    "picks_shuffled": lambda: note.PicksShuffled(SHUFFLED_VOTING, ALEX, 2, 1),
    "feedback_reminder": lambda: note.FeedbackReminder(
        event(EventState.DONE, coordinator=ALEX), KIM, "Sam's Tacos", date(2026, 10, 29)
    ),
}


# Modals and the Home tab ---------------------------------------------------------------------------

TAGS = (Tag(41, 1, TagKind.DIETARY, "Vegetarian"), Tag(42, 1, TagKind.DIETARY, "Gluten-free"))
CUISINES = (Tag(43, 1, TagKind.CUISINE, "Mexican"), Tag(44, 1, TagKind.CUISINE, "Thai"))
ITEMS = (
    CatalogItem(11, 1, ItemKind.HOME, "Sam's Tacos", frozenset({Mode.COOK}), frozenset({43}), frozenset({2})),
    CatalogItem(12, 1, ItemKind.RESTAURANT, "Siam Garden", frozenset({Mode.PICKUP}), frozenset({44}), frozenset()),
)


def _event_view(state: EventState, mine: Response | None, can: Permissions) -> EventView:
    info = CANCELLED if state is EventState.CANCELLED else event(state, coordinator=ALEX)
    base = Event(
        id=7,
        household_id=1,
        kind=EventKind.CALL,
        slot=Slot.DINNER,
        day=DAY,
        state=state,
        run=1,
        opens_at=datetime(2026, 10, 22, 20, 0, tzinfo=UTC),
        respond_deadline=info.respond_deadline,
        reminder_minutes=15,
        vote_minutes=45,
        coordinator_id=ALEX.id,
        vote_deadline=info.vote_deadline,
    )
    return EventView(
        event=base,
        info=info,
        roster=ROSTER,
        waiting_on=(LEE,),
        head_count=3,
        mine=mine,
        my_suggestion_ids=(11,) if mine else (),
        my_suggestion_texts=("Pho",) if mine else (),
        proposals=tuple(ProposalView(p, voted=False) for p in PROPOSALS) if state is EventState.VOTING else (),
        decision=DECISION if state in (EventState.DECIDED, EventState.DONE) else None,
        can=can,
        members=(ALEX, KIM, LEE, SAM),
        coordinators=(ALEX, KIM, LEE, SAM),
        dietary_tags=TAGS,
        cuisine_tags=CUISINES,
        items=ITEMS,
    )


KIM_LATE = Response(member_id=KIM.id, status=Status.IN, offers=frozenset({RoleOffer.PICKUP}), late=True)
"""Kim joined late and offered to pick up (#76)."""
SAM_RESPONSE = Response(
    member_id=SAM.id,
    status=Status.IN,
    guests=1,
    guest_needs=frozenset({41}),
    eat_from=time(18, 40),
    eat_until=time(19, 30),
    offers=frozenset({RoleOffer.COOK}),
    note="Home late.",
)
COLLECTING_VIEW = _event_view(EventState.COLLECTING, SAM_RESPONSE, Permissions(respond=True, claim=False))
VOTING_VIEW = _event_view(EventState.VOTING, SAM_RESPONSE, Permissions(vote=True, propose=True))
DECIDED_VIEW = _event_view(EventState.DECIDED, SAM_RESPONSE, Permissions(mark_done=True))
DONE_VIEW = _event_view(EventState.DONE, SAM_RESPONSE, Permissions())
ROLES_CHOICE = RolesChoice(
    mode=Mode.COOK,
    modes=(Mode.COOK, Mode.PICKUP),
    people=(ALEX, SAM),
    offered={AssignmentRole.COOK: (SAM.id, ALEX.id), AssignmentRole.PICKUP: (ALEX.id,), AssignmentRole.ORDER: ()},
    chosen={
        Mode.COOK: {AssignmentRole.COOK: SAM.id},
        Mode.PICKUP: {AssignmentRole.ORDER: ALEX.id, AssignmentRole.PICKUP: ALEX.id},
    },
    due_at=ROLES_DUE,
)
ROLES_VIEW = replace(
    DECIDED_VIEW, can=Permissions(mark_done=True, choose_roles=True), roles=ROLES_CHOICE, decision=PENDING_DECISION
)
ADJUST_VIEW = replace(
    DECIDED_VIEW,
    event=replace(DECIDED_VIEW.event, decided_item_id=TACOS.id),
    can=Permissions(adjust=True, change_place=True),
    roles=replace(ROLES_CHOICE, due_at=None),
    decision=DECISION,
)
"""Alex coordinates the decided dinner, Sam's cooking, and Alex may adjust it (spec 5.7)."""
NOBODY_IN_VIEW = replace(ADJUST_VIEW, roles=replace(ROLES_CHOICE, due_at=None, people=()))
"""The same, with nobody left in to give the role to: the modal doesn't ask who."""
ONE_WAY_VIEW = replace(ADJUST_VIEW, roles=replace(ROLES_CHOICE, due_at=None, modes=(Mode.COOK,)))
"""A place with only one way of getting it: Adjust has no How (#154)."""
WAY_GONE_VIEW = replace(ADJUST_VIEW, roles=replace(ROLES_CHOICE, due_at=None, modes=(Mode.PICKUP,)))
"""The catalog dropped the decided way (cook) since: How offers the way left, with none chosen."""
CALLED_OFF_VIEW = _event_view(EventState.CANCELLED, SAM_RESPONSE, Permissions(restart=True))
TOMORROW = date(2026, 10, 23)
_LUNCH = _event_view(EventState.SCHEDULED, None, Permissions(post_now=True, cancel=True))
SCHEDULED_VIEW = replace(
    _LUNCH,
    event=replace(
        _LUNCH.event,
        id=8,
        slot=Slot.LUNCH,
        day=TOMORROW,
        opens_at=datetime(2026, 10, 23, 15, 30, tzinfo=UTC),
        respond_deadline=datetime(2026, 10, 23, 16, 30, tzinfo=UTC),
        coordinator_id=None,
    ),
    info=replace(
        event(EventState.SCHEDULED),
        id=8,
        slot=Slot.LUNCH,
        day=TOMORROW,
        path="/events/8",
        respond_deadline=datetime(2026, 10, 23, 16, 30, tzinfo=UTC),
    ),
)
"""Tomorrow's lunch, scheduled for 10:30 AM, which Sam may post now or call off."""
BREAKFAST_CALLED_OFF = replace(
    CALLED_OFF_VIEW,
    event=replace(CALLED_OFF_VIEW.event, id=9, slot=Slot.BREAKFAST),
    info=replace(CALLED_OFF_VIEW.info, id=9, slot=Slot.BREAKFAST, path="/events/9"),
)
"""Today's breakfast, called off, which anyone may start again (#58)."""
AWAY = Away(DAY, date(2026, 10, 26))
AWAY_VIEW = replace(
    COLLECTING_VIEW,
    mine=Response(SAM.id, Status.OUT, away_until=AWAY.back),
    away=AWAY,
    away_line=labels.away_status(AWAY, DAY),
    away_end=labels.away_end(AWAY, DAY),
)
"""Sam is away from today through Monday (FR-63): Home says so, with **I'm back**."""
ORIGIN = ids.ViewOrigin(7, "C0DINNER")
CALL_OFF_ORIGIN = replace(ORIGIN, run=1)
"""Call it off and Close now name the run they were opened for, as ``Interactions`` writes them."""

PICK_ORIGIN = replace(CALL_OFF_ORIGIN, proposal=7)
"""Lock this and Break the tie also name the pick they confirm (#214)."""

EATERS = (MemberRef(1, "Alex"), MemberRef(2, "Sam"), MemberRef(3, "Kim"))
CLOSES = date(2026, 10, 29)
HOME_MEAL = MealFacts(51, DAY, Slot.DINNER, 11, "Sam's Tacos", ItemKind.HOME, Mode.COOK, MemberRef(2, "Sam"), EATERS, 7)
TAKEOUT = MealFacts(52, DAY, Slot.DINNER, 13, TAQUERIA.name, ItemKind.RESTAURANT, Mode.DELIVERY, None, EATERS, 7)
KIM_SAID = FeedbackInput(
    Rating.DISLIKED, frozenset({PlaceIssue.COLD, PlaceIssue.LATE, PlaceIssue.OTHER}), "No napkins, no forks"
)
AWAITING = tuple(
    Awaiting(60 + n, 7 + n, 1, DAY - timedelta(days=n), Slot.DINNER, name, CLOSES - timedelta(days=n))
    for n, name in enumerate(("Sam's Tacos", "Siam Garden", "Pho <Saigon>", "Taqueria", "Curry Night", "Pizza"))
)
FEEDBACK_ORIGIN = replace(ORIGIN, run=1)
_OFFER_BASE = _event_view(EventState.COLLECTING, None, Permissions(join=True, add_guest=True))
OFFER_VIEW = replace(
    _OFFER_BASE,
    event=replace(
        _OFFER_BASE.event,
        id=9,
        kind=EventKind.OFFER,
        slot=Slot.LUNCH,
        coordinator_id=None,
        created_by=ALEX.id,
        capacity=3,
        decided_item_id=12,
        decided_mode=Mode.PICKUP,
        meal_time=OFFER.at,
        respond_deadline=OFFER.at,
    ),
    info=LUNCH_OFFER,
    roster=OFFER_ROSTER,
    offer=OFFER,
)
"""Alex's lunch offer as Sam sees it on Home, before joining."""
OFFER_JOINED_VIEW = replace(
    OFFER_VIEW, mine=Response(SAM.id, Status.IN, guests=1), can=Permissions(add_guest=True, leave=True)
)
OFFER_FORM = OfferForm(
    DAY,
    Slot.LUNCH,
    {
        Slot.LUNCH: SlotDefaults(Mode.PICKUP, time(12, 30)),
        Slot.DINNER: SlotDefaults(Mode.PICKUP, time(18, 30)),
    },
    3,
    ITEMS,
    CUISINES,
)
SAVED_GUESTS = tuple(
    Member(9 + n, 1, name, None, Role.GUEST, Capabilities(), True) for n, name in enumerate(("Pat", "Jo <dev>"))
)


def guest_home(label: str = "") -> dict[str, Any]:
    """Pat's Home as a guest invited to dinner (#38): In and Out, and nothing else of the household's."""
    view = replace(COLLECTING_VIEW, mine=None, can=Permissions(respond=True))
    return home_view(TodayView(DAY, [view], tuple(Slot)), HomeLinks(BASE_URL), label=label, guest=True)


def left_over(days_ago: int) -> EventView:
    """A decided dinner from ``days_ago`` days before ``DAY``, still open because the scheduler
    was down (#51)."""
    day, event_id = DAY - timedelta(days=days_ago), 200 + days_ago
    return replace(
        DECIDED_VIEW,
        event=replace(DECIDED_VIEW.event, id=event_id, day=day),
        info=replace(DECIDED_VIEW.info, id=event_id, day=day, path=f"/events/{event_id}"),
    )


TACO_PLACE_ITEM = CatalogItem(
    14, 1, ItemKind.RESTAURANT, "Taco Place", frozenset({Mode.DINE_IN, Mode.PICKUP}), frozenset({43}), frozenset()
)
NOODLE_BAR_ITEM = CatalogItem(
    15, 1, ItemKind.RESTAURANT, "Noodle Bar", frozenset({Mode.DELIVERY}), frozenset({43}), frozenset()
)
NOMINATING_VIEW = replace(
    COLLECTING_VIEW,
    mine=replace(SAM_RESPONSE, going_out=True),
    can=Permissions(respond=True, claim=False, nominate=True, go_out=True),
    nominations=(
        NominationView(61, "Taco Place", SAM, mine=True),
        NominationView(62, labels.DINNERBELL_PICKS, KIM, mine=False, dinnerbell_picks=True),
    ),
    places=PlacesToEat((TACO_PLACE_ITEM,), (NOODLE_BAR_ITEM,)),
    going_out_count=GoingOutCount(home=1, out=2),
)
"""Sam nominated Taco Place, so has **I'll go out** on; Kim asked Dinnerbell to pick (#57)."""
TIED_VIEW = replace(
    VOTING_VIEW,
    event=replace(VOTING_VIEW.event, going_out=GoingOut.TIED, going_out_due_at=TIE_DUE),
    info=TIED,
    can=Permissions(choose_going_out=True, cancel=True),
    proposals=(),
)
"""The answers tied between eating at home and going out, and Sam, an admin, may choose (#57)."""
OUT_VOTING_VIEW = replace(
    VOTING_VIEW,
    event=replace(VOTING_VIEW.event, going_out=GoingOut.OUT),
    info=GOING_OUT,
    proposals=tuple(ProposalView(p, voted=False) for p in OUT_PROPOSALS),
    places=PlacesToEat((TACO_PLACE_ITEM,), (NOODLE_BAR_ITEM,)),
)
"""The household is going out, and the vote is among places to eat at (#57)."""
OUT_ADJUST_VIEW = replace(
    DECIDED_VIEW,
    event=replace(DECIDED_VIEW.event, decided_item_id=TACO_PLACE.id, going_out=GoingOut.OUT),
    info=OUT_DECIDED,
    can=Permissions(adjust=True, cancel=True),
    roles=None,
    decision=OUT_DECISION,
)
"""Going out to Taco Place, which Alex coordinates: Adjust changes only the time and who coordinates."""

VOTED_VIEW = replace(
    VOTING_VIEW,
    proposals=(ProposalView(PROPOSALS[0], voted=True), *(ProposalView(p, voted=False) for p in PROPOSALS[1:])),
)
"""Sam voted for the first pick; Home says so and links the picks post (#149)."""
PICKS_LINK = "https://example.slack.com/archives/C0DINNER/p1729627200000100"
NO_COORDINATOR_VOTING = replace(
    VOTING_VIEW,
    event=replace(VOTING_VIEW.event, coordinator_id=None),
    info=replace(VOTING_VIEW.info, coordinator=None),
    can=Permissions(vote=True, claim=True, close_window=None),
)
"""Voting with nobody coordinating: Home offers **I'll coordinate** (#149)."""

LOG_FORM = LogForm(DAY, SAM.id, ITEMS, (MemberRef(1, "Alex"), MemberRef(3, "Kim"), MemberRef(2, "Sam")))

VIEWS: dict[str, Callable[[], dict[str, Any]]] = {
    "details_modal": lambda: details_modal(COLLECTING_VIEW, ORIGIN),
    "details_modal_empty": lambda: details_modal(
        _event_view(EventState.COLLECTING, None, Permissions(respond=True)), ORIGIN
    ),
    "proposal_modal": lambda: proposal_modal(VOTING_VIEW, ORIGIN),
    "proposal_modal_join_late": lambda: proposal_modal(
        replace(VOTING_VIEW, mine=None, can=Permissions(propose=True, join_late=True)), replace(ORIGIN, run=1)
    ),
    "home_voting_join_late": lambda: home_view(
        TodayView(DAY, [replace(VOTING_VIEW, mine=None, can=Permissions(propose=True, join_late=True))], tuple(Slot)),
        HomeLinks(BASE_URL),
    ),
    "home_voting_late": lambda: home_view(
        TodayView(
            DAY,
            [
                replace(
                    VOTING_VIEW,
                    mine=KIM_LATE,
                    can=Permissions(vote=True, late_roles=True),
                    proposals=(ProposalView(PROPOSALS[1], voted=False, not_for_me=True), *VOTING_VIEW.proposals[2:]),
                )
            ],
            tuple(Slot),
        ),
        HomeLinks(BASE_URL),
    ),
    "assign_modal": lambda: assign_modal(ROLES_VIEW, CALL_OFF_ORIGIN),
    "adjust_modal": lambda: adjust_modal(ADJUST_VIEW, replace(CALL_OFF_ORIGIN, opened=adjust_opened(ADJUST_VIEW))),
    "adjust_modal_one_way": lambda: adjust_modal(
        ONE_WAY_VIEW, replace(CALL_OFF_ORIGIN, opened=adjust_opened(ONE_WAY_VIEW))
    ),
    "adjust_modal_way_gone": lambda: adjust_modal(
        WAY_GONE_VIEW, replace(CALL_OFF_ORIGIN, opened=adjust_opened(WAY_GONE_VIEW))
    ),
    "assign_modal_way_gone": lambda: assign_modal(
        replace(ROLES_VIEW, roles=replace(ROLES_CHOICE, modes=(Mode.PICKUP,))), CALL_OFF_ORIGIN
    ),
    "adjust_modal_nobody_in": lambda: adjust_modal(
        NOBODY_IN_VIEW, replace(CALL_OFF_ORIGIN, opened=adjust_opened(NOBODY_IN_VIEW))
    ),
    "nominate_modal": lambda: nominate_modal(NOMINATING_VIEW, CALL_OFF_ORIGIN),
    "go_out_modal": lambda: going_out_modal(TIED_VIEW, True, CALL_OFF_ORIGIN),
    "stay_in_modal": lambda: going_out_modal(TIED_VIEW, False, CALL_OFF_ORIGIN),
    "proposal_modal_going_out": lambda: proposal_modal(OUT_VOTING_VIEW, ORIGIN),
    "adjust_modal_going_out": lambda: adjust_modal(
        OUT_ADJUST_VIEW, replace(CALL_OFF_ORIGIN, opened=adjust_opened(OUT_ADJUST_VIEW))
    ),
    "home_going_out": lambda: home_view(
        TodayView(DAY, [NOMINATING_VIEW], tuple(Slot)), HomeLinks(BASE_URL), member_id=SAM.id
    ),
    "home_going_out_three": lambda: home_view(
        TodayView(
            DAY,
            [
                replace(
                    NOMINATING_VIEW,
                    can=Permissions(respond=True, claim=False, go_out=True),
                    nominations=tuple(
                        NominationView(n, place, SAM, mine=True)
                        for n, place in ((61, "Taco Place"), (63, "Noodle Bar"), (62, labels.DINNERBELL_PICKS))
                    ),
                )
            ],
            tuple(Slot),
        ),
        HomeLinks(BASE_URL),
        member_id=SAM.id,
    ),
    "home_going_out_no_place": lambda: home_view(
        TodayView(
            DAY,
            [
                replace(
                    VOTED_VIEW,
                    event=replace(VOTED_VIEW.event, going_out=GoingOut.NO_PLACE),
                    info=replace(VOTED_VIEW.info, going_out=GoingOut.NO_PLACE, going_out_note=STAYING_IN_NOTE),
                )
            ],
            tuple(Slot),
        ),
        HomeLinks(BASE_URL),
        member_id=SAM.id,
    ),
    "home_going_out_tied": lambda: home_view(TodayView(DAY, [TIED_VIEW], tuple(Slot)), HomeLinks(BASE_URL)),
    "home_going_out_voting": lambda: home_view(TodayView(DAY, [OUT_VOTING_VIEW], tuple(Slot)), HomeLinks(BASE_URL)),
    "home_decided_going_out": lambda: home_view(TodayView(DAY, [OUT_ADJUST_VIEW], tuple(Slot)), HomeLinks(BASE_URL)),
    "cancel_modal": lambda: cancel_modal(COLLECTING_VIEW, CALL_OFF_ORIGIN),
    "away_modal": lambda: away_modal(COLLECTING_VIEW, CALL_OFF_ORIGIN),
    "home_away": lambda: home_view(TodayView(DAY, [AWAY_VIEW], tuple(Slot)), HomeLinks(BASE_URL)),
    "cancel_modal_decided": lambda: cancel_modal(DECIDED_VIEW, replace(CALL_OFF_ORIGIN, home=True)),
    "close_modal": lambda: close_modal(COLLECTING_VIEW, replace(CALL_OFF_ORIGIN, window=Window.RESPOND)),
    "close_modal_vote": lambda: close_modal(VOTING_VIEW, replace(CALL_OFF_ORIGIN, window=Window.VOTE)),
    "decision_time_modal": lambda: decision_time_modal(VOTING_VIEW, CALL_OFF_ORIGIN),
    "decision_time_modal_tied": lambda: decision_time_modal(TIED_VIEW, CALL_OFF_ORIGIN),
    "lock_modal": lambda: pick_modal(VOTING_VIEW, ids.PickChoice.LOCK, "Siam Garden", PICK_ORIGIN),
    "break_tie_modal": lambda: pick_modal(VOTING_VIEW, ids.PickChoice.BREAK_TIE, "Siam <Garden>", PICK_ORIGIN),
    "home": lambda: home_view(TodayView(DAY, [COLLECTING_VIEW], tuple(Slot)), HomeLinks(BASE_URL)),
    "home_decided": lambda: home_view(
        TodayView(DAY, [DECIDED_VIEW], tuple(Slot)), HomeLinks(BASE_URL), notice="Marked done. Thanks!"
    ),
    "home_decided_coordinator": lambda: home_view(
        TodayView(DAY, [replace(ADJUST_VIEW, can=Permissions(adjust=True, cancel=True))], tuple(Slot)),
        HomeLinks(BASE_URL),
    ),
    "home_decided_cook": lambda: home_view(
        TodayView(DAY, [DECIDED_VIEW], tuple(Slot)), HomeLinks(BASE_URL), member_id=SAM.id
    ),
    "home_done": lambda: home_view(TodayView(DAY, [DONE_VIEW], tuple(Slot)), HomeLinks(BASE_URL), member_id=SAM.id),
    "home_voting": lambda: home_view(
        TodayView(DAY, [VOTED_VIEW], tuple(Slot)), HomeLinks(BASE_URL), member_id=SAM.id, picks={7: PICKS_LINK}
    ),
    "home_voting_no_coordinator": lambda: home_view(
        TodayView(DAY, [NO_COORDINATOR_VOTING], tuple(Slot)), HomeLinks(BASE_URL), member_id=SAM.id
    ),
    "home_coordinator": lambda: home_view(
        TodayView(
            DAY,
            [replace(COLLECTING_VIEW, can=Permissions(respond=True, cancel=True, close_window=Window.RESPOND))],
            tuple(Slot),
        ),
        HomeLinks(BASE_URL),
    ),
    "home_called_off": lambda: home_view(
        TodayView(DAY, [CALLED_OFF_VIEW], tuple(Slot)), HomeLinks(BASE_URL), notice="You called off dinner."
    ),
    "home_breakfast_called_off": lambda: home_view(
        TodayView(DAY, [BREAKFAST_CALLED_OFF, COLLECTING_VIEW], tuple(Slot)), HomeLinks(BASE_URL)
    ),
    "home_badges": lambda: home_view(TodayView(DAY, [], tuple(Slot)), HomeLinks(BASE_URL), badges=KIM_BADGES),
    "home_badges_none": lambda: home_view(TodayView(DAY, [], tuple(Slot)), HomeLinks(BASE_URL), badges=KIM_NO_BADGES),
    "home_empty": lambda: home_view(TodayView(DAY, [], tuple(Slot)), HomeLinks(BASE_URL)),
    "home_upcoming": lambda: home_view(
        TodayView(DAY, [COLLECTING_VIEW, SCHEDULED_VIEW], tuple(Slot)), HomeLinks(BASE_URL)
    ),
    "home_feedback": lambda: home_view(TodayView(DAY, [], tuple(Slot)), HomeLinks(BASE_URL), awaiting=AWAITING),
    "home_feedback_one": lambda: home_view(
        TodayView(DAY, [DECIDED_VIEW], tuple(Slot)), HomeLinks(BASE_URL), awaiting=AWAITING[:1]
    ),
    "feedback_modal": lambda: feedback_modal(FeedbackForm(HOME_MEAL, KIM.id, None, CLOSES), FEEDBACK_ORIGIN),
    "feedback_modal_cook": lambda: feedback_modal(FeedbackForm(HOME_MEAL, SAM.id, None, CLOSES), FEEDBACK_ORIGIN),
    "feedback_modal_restaurant": lambda: feedback_modal(
        FeedbackForm(TAKEOUT, KIM.id, KIM_SAID, CLOSES), replace(FEEDBACK_ORIGIN, home=True)
    ),
    "feedback_modal_thanked": lambda: feedback_modal(
        FeedbackForm(HOME_MEAL, KIM.id, FeedbackInput(Rating.LIKED, cook_thanks=True, cook_note="Best yet!"), CLOSES),
        FEEDBACK_ORIGIN,
    ),
    "home_offer": lambda: home_view(TodayView(DAY, [OFFER_VIEW, COLLECTING_VIEW], tuple(Slot)), HomeLinks(BASE_URL)),
    "home_offer_joined": lambda: home_view(TodayView(DAY, [OFFER_JOINED_VIEW], tuple(Slot)), HomeLinks(BASE_URL)),
    "home_offer_going_out": lambda: home_view(
        TodayView(DAY, [replace(OFFER_VIEW, offer=OUT_OFFER)], tuple(Slot)), HomeLinks(BASE_URL)
    ),
    "offer_modal": lambda: offer_modal(OFFER_FORM, ids.FormOrigin("C0DINNER")),
    "log_modal": lambda: log_modal(LOG_FORM, ids.FormOrigin(None, home=True)),
    "invite_modal": lambda: invite_modal(
        replace(COLLECTING_VIEW, can=Permissions(respond=True, invite=True)), SAVED_GUESTS, CALL_OFF_ORIGIN
    ),
    "home_guest": lambda: guest_home(),
    # Open calls the scheduler left from earlier days, oldest first as the repository lists them.
    "home_left_over": lambda: home_view(
        TodayView(DAY, [*(left_over(n) for n in range(5, 0, -1)), COLLECTING_VIEW], tuple(Slot)), HomeLinks(BASE_URL)
    ),
    "home_guest_empty": lambda: home_view(TodayView(DAY, [], tuple(Slot)), HomeLinks(BASE_URL), guest=True),
    "cancel_modal_offer": lambda: cancel_modal(
        replace(OFFER_VIEW, can=Permissions(cancel=True)), replace(CALL_OFF_ORIGIN, event_id=9)
    ),
    # Interactions adds the footer to every Home tab it publishes.
    "home_version": lambda: with_version_footer(
        home_view(TodayView(DAY, [], tuple(Slot)), HomeLinks(BASE_URL)), "0.3.0+abc1234"
    ),
}

# Your answer cards and the answered reminder ------------------------------------------------------

KIM_IN = Response(member_id=KIM.id, status=Status.IN)
KIM_OFFERS = replace(KIM_IN, offers=frozenset({RoleOffer.COOK, RoleOffer.ORDER}))
CardSample = Callable[[RenderContext], dict[str, Any]]


def _card(
    info: note.EventInfo, mine: Response | None, *, run: int | None = None, notice: str | None = None
) -> CardSample:
    """Kim's card. ``run`` is the run of the card tapped; None for a tap on the call message."""
    return lambda ctx: your_answer(info, mine, KIM.id, ctx, run=run, notice=notice).payload()


def _reminder(info: note.EventInfo, mine: Response | None, run: int) -> CardSample:
    """Kim's reminder after a tap on it, as ``Interactions`` edits it."""
    return lambda ctx: reminder_message(note.ResponseReminder(info, KIM), ctx, mine=mine, run=run).payload()


CARDS: dict[str, CardSample] = {
    "your_answer_in": _card(event(), KIM_IN),
    "your_answer_maybe": _card(event(), replace(KIM_IN, status=Status.MAYBE), run=1),
    "your_answer_out": _card(event(), replace(KIM_IN, status=Status.OUT), run=1),
    "your_answer_roles": _card(event(), KIM_OFFERS, run=1),
    "your_answer_guests": _card(event(), replace(KIM_OFFERS, guests=2), run=1),
    "your_answer_as_guest": lambda ctx: your_answer(event(), KIM_IN, KIM.id, ctx, run=1, guest=True).payload(),
    "your_answer_inviter": lambda ctx: your_answer(
        event(),
        KIM_IN,
        KIM.id,
        ctx,
        run=1,
        can_invite=True,
        guests=(
            CardGuest(9, "Pat", Response(9, Status.IN, offers=frozenset({RoleOffer.PICKUP})), ("Vegetarian",)),
            CardGuest(10, "Jo <dev>", None),
        ),
    ).payload(),
    "guest_invited_answered": lambda ctx: reminder_message(
        note.GuestInvited(event(), PAT, KIM), ctx, mine=Response(9, Status.OUT), run=1
    ).payload(),
    "your_answer_coordinator": _card(event(coordinator=KIM), KIM_OFFERS, run=1),
    "your_answer_other_coordinator": _card(
        event(coordinator=note.PersonInfo(9, "<!channel> & *Co*")),
        KIM_IN,
        run=1,
        notice="Someone is already coordinating. They can hand it off to you.",
    ),
    "your_answer_voting": _card(VOTING, KIM_OFFERS),
    "your_answer_moved_on": _card(VOTING, KIM_OFFERS, run=1),
    "your_answer_called_off": _card(CANCELLED, KIM_IN, run=1),
    "your_answer_join_late": _card(event(EventState.VOTING), replace(KIM_IN, status=Status.OUT), run=1),
    "your_answer_late": _card(VOTING, KIM_LATE, run=1),
    "your_answer_late_not_for_you": lambda ctx: your_answer(
        VOTING, KIM_LATE, KIM.id, ctx, run=1, not_for_you=("Siam Garden", "Taqueria <Lupita> & Co")
    ).payload(),
    "your_answer_late_counts": _card(event(EventState.VOTING), replace(KIM_LATE, vote_counts=True)),
    "your_answer_taken_off": _card(VOTING, replace(KIM_LATE, status=Status.OUT), run=1),
    "your_answer_started_again": _card(replace(event(), run=2), KIM_IN, run=1),
    "your_answer_away": lambda ctx: your_answer(
        event(),
        Response(KIM.id, Status.OUT, away_until=date(2026, 10, 27)),
        KIM.id,
        ctx,
        run=1,
        away_line=labels.away_status(AWAY, DAY),
        away_end=labels.away_end(AWAY, DAY),
    ).payload(),
    "your_answer_going_out": lambda ctx: your_answer(
        event(),
        replace(KIM_IN, going_out=True),
        KIM.id,
        ctx,
        run=1,
        going_out=GoingOutCard(
            can_go_out=True,
            can_nominate=True,
            places=(("Taco Place", "Sam"), (labels.DINNERBELL_PICKS, "Kim")),
            yours=((62, labels.DINNERBELL_PICKS),),
            at_home=1,
            going_out=2,
        ),
    ).payload(),
    # Three of Kim's own nominations: three Take back buttons in one row, each its own action ID.
    "your_answer_going_out_three": lambda ctx: your_answer(
        event(),
        replace(KIM_IN, going_out=True),
        KIM.id,
        ctx,
        run=1,
        going_out=GoingOutCard(
            can_go_out=True,
            places=(("Taco Place", "Kim"), ("Noodle Bar", "Kim"), (labels.DINNERBELL_PICKS, "Kim")),
            yours=((61, "Taco Place"), (63, "Noodle Bar"), (62, labels.DINNERBELL_PICKS)),
            going_out=1,
        ),
    ).payload(),
    "your_answer_late_going_out": _card(GOING_OUT, KIM_LATE, run=1),
    "your_answer_going_out_hint": lambda ctx: your_answer(
        event(), KIM_IN, KIM.id, ctx, run=1, going_out=GoingOutCard(can_nominate=True)
    ).payload(),
    "response_reminder_going_out_answered": lambda ctx: reminder_message(
        note.ResponseReminder(event(), KIM, going_out=True), ctx, mine=replace(KIM_IN, going_out=True), run=1
    ).payload(),
    "response_reminder_answered": _reminder(event(), replace(KIM_IN, status=Status.MAYBE), run=1),
    "response_reminder_moved_on": _reminder(VOTING, KIM_IN, run=1),
    "response_reminder_started_again": _reminder(replace(event(), run=2), KIM_IN, run=1),
    "schedule_reply": lambda ctx: schedule_reply(DEFAULT_SLOTS, ctx).payload(),
    "call_started_reply": lambda ctx: started_reply(
        event(), datetime(2026, 10, 22, 20, 0, tzinfo=UTC), today=DAY, channel_id="C0DINNER", ctx=ctx
    ).payload(),
    "call_scheduled_reply": lambda ctx: started_reply(
        SCHEDULED_VIEW.info, SCHEDULED_VIEW.event.opens_at, today=DAY, channel_id="C0DINNER", ctx=ctx
    ).payload(),
    "call_posted_reply": lambda ctx: posted_reply(
        replace(SCHEDULED_VIEW.info, state=EventState.COLLECTING, early=True), channel_id="C0DINNER", ctx=ctx
    ).payload(),
}
"""Messages that answer a tap or a command rather than a notification. They mention nobody."""

KINDS = (*NOTIFICATIONS, *VIEWS, *CARDS)


SAMPLE_ART = {(b.key.value, t.value): f"F-{b.key.value}-{t.value}" for b in BADGES for t in TIERS}
"""Made-up Slack file IDs for every badge tier, as if all were uploaded. Real IDs exist only in a
workspace, so Block Kit Builder shows these as broken images, but the layout and block count are real."""
WITH_ART = frozenset({"monthly_recap_art"})
"""Samples rendered with ``SAMPLE_ART``. Every other sample shows badges as text, as with no art."""


def preview(kind: str, base_url: str = BASE_URL) -> dict[str, Any]:
    """The Block Kit JSON for sample ``kind``: a message payload for notifications and cards, or
    the view for a modal or the Home tab. Raises KeyError for an unknown kind."""
    if kind in VIEWS:
        return VIEWS[kind]()
    ctx = RenderContext(base_url, DIRECTORY, art=SAMPLE_ART if kind in WITH_ART else {})
    if kind in CARDS:
        return CARDS[kind](ctx)
    return render(NOTIFICATIONS[kind](), ctx).payload()
