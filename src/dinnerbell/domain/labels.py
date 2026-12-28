# SPDX-License-Identifier: AGPL-3.0-or-later
"""The words a member reads for the same thing on the web and in Slack (#149).

The web templates and the Slack messages both draw their answer, role, and confirmation texts
from here, so a button reads the same wherever it is. Plain words only: each surface adds its
own markup and escaping.
"""

from __future__ import annotations

from datetime import date

from dinnerbell.domain.away import Away
from dinnerbell.domain.catalog import Mode
from dinnerbell.domain.catalog import Status as ItemStatus
from dinnerbell.domain.events import AssignmentRole, Event, EventState, GoingOut, RoleOffer, Status, Window
from dinnerbell.domain.going_out import DINNERBELL_PICKS_LABEL, GoingOutCount

FEEDBACK_SEEN = (
    "Other members don't see your rating or what went wrong, only a summary of everyone's, such as "
    '"Well liked" or "Recently late," never who said what. Your rating can also move your own score for it, '
    "which admins can see in your Preferences."
)
"""Who sees feedback (FR-49, #519), on the form. An admin never sees the rating itself."""
FEEDBACK_SEEN_SHORT = (
    "Other members don't see your rating or what went wrong, but admins can see a score based on your ratings."
)
"""The same before the form: the reminder, and **How was it?** on App Home."""
FEEDBACK_THANKS = "Thanks for the feedback!"
"""Once it's saved. It promises nothing: the form said who sees what, and the cook sees a thank-you."""

ANSWER_ORDER = (Status.IN, Status.MAYBE, Status.OUT)
"""In, Maybe, Out: the one order answers are shown in, everywhere."""
GUEST_ANSWER_ORDER = (Status.IN, Status.OUT)
"""A guest is in or out (#38)."""
ANSWER_LABELS = {Status.IN: "In", Status.MAYBE: "Maybe", Status.OUT: "Out"}
ILL_GO_OUT = "I'll go out"
"""Beside your role offers once a call has a nomination (#57): on counts you for going out."""
WOULD_GO_OUT = "Would go out"
"""Someone else's **I'll go out**, on a roster, as ``OFFERED_LABELS`` are."""
MAYBE_GO_OUT = "You're a maybe, so I'll go out counts only once you answer In."
"""What a maybe who turns on **I'll go out** reads (#57)."""
GO_OUT = "Go out"
STAY_IN = "Stay in"
"""The two choices after a tie (#57)."""
NOMINATE = "Nominate a place to go out"
NAMED_PLACE_HINT = "A restaurant that's in the catalog needs no cuisine."
NAMED_OUT_HINT = "To go out to a restaurant that's in the catalog, its name is enough."
DINE_IN_HINT = (
    "Tick Go out if you'd eat there: it's listed first when you nominate a place to go out, and Dinnerbell can pick it."
)
"""On a restaurant's catalog page."""
DINNERBELL_PICKS = DINNERBELL_PICKS_LABEL
DINNERBELL_PICKS_HINT = "Dinnerbell draws only from the places marked Go out that suit everyone."
"""Beside **Let Dinnerbell pick**, where you nominate a place."""
USUAL_WAYS_HINT = (
    "Proposals lean toward these ways to eat at home. To go out, anyone who's in can nominate a place on any call."
)
"""Under **Usual ways to get it** on the Schedule page: going out is never one of them (#57)."""
GOING_OUT_HINT = "Rather go out? Nominate a place, or let Dinnerbell pick one."
HOME_OR_OUT = "Home or out?"
"""The web card's badge, instead of **Voting**, while the coordinator or an admin chooses after a
tie (#57): there's nothing to vote on yet."""
EATING_OUT = "The household is going out to eat."
ATE_OUT = "The household went out to eat."

OFFER_LABELS = {RoleOffer.COOK: "I can cook", RoleOffer.PICKUP: "I can pick up", RoleOffer.ORDER: "I'll order"}
"""Your own role offers, on your answer buttons."""
OFFER_WORDS = {RoleOffer.COOK: "cook", RoleOffer.PICKUP: "pick up", RoleOffer.ORDER: "order"}
OFFER_VERBS = {
    Mode.COOK: "is making",
    Mode.PICKUP: "is picking up",
    Mode.DELIVERY: "is ordering",
    Mode.DINE_IN: "is going out to",
}
"""What an offer's offerer is doing, before the item's name (FR-4)."""
OFFER_DID = {
    Mode.COOK: "made",
    Mode.PICKUP: "picked up",
    Mode.DELIVERY: "ordered",
    Mode.DINE_IN: "went out to",
}
"""``OFFER_VERBS`` once the offer is done (#512)."""


def offer_verb(mode: Mode, state: EventState) -> str:
    """Before an offer's item: "is picking up", "picked up" once done, or "was picking up" for
    one that ended any other way (#512)."""
    if state is EventState.DONE:
        return OFFER_DID[mode]
    return OFFER_VERBS[mode] if state.is_open else OFFER_VERBS[mode].replace("is ", "was ", 1)


OFFER_WAYS = {Mode.PICKUP: "Pickup", Mode.DELIVERY: "Delivery", Mode.COOK: "Cook", Mode.DINE_IN: "Go out"}
"""**How** on the offer form."""
PLAN_WAYS = {
    Mode.COOK: "cooked at home",
    Mode.PICKUP: "pickup",
    Mode.DELIVERY: "delivery",
    Mode.DINE_IN: "eating out",
}


def plan_way(mode: Mode, *, way_open: bool) -> str:
    """How a called-off call would have eaten, after the place: "The plan was Taco Place, pickup."
    ``way_open`` when it was called off before anyone chose between pickup and delivery."""
    return "pickup or delivery" if way_open else PLAN_WAYS[mode]


OFFER_SPARE = "Spare servings, or seats if you're going out"
OFFER_EXPLAINED = (
    "Others join until your spare servings, or seats, are taken. If that meal's call is open already, an offer to eat "
    "at home joins it as a proposal, or stands on its own during a tie or once the household is going out. An offer to "
    "go out joins as a nomination or a place to vote on, but is refused during a tie or a vote on a meal at home. An "
    "offer to cook or go out for after that meal's call time stands in for that day's call."
)
OFFERED_LABELS = {role: f"Can {word}" for role, word in OFFER_WORDS.items()}
"""Someone else's role offers: on a roster, and on the buttons for a guest you answer for. They
say what a person can do, never what they're assigned to."""
ROLE_TITLES = {
    AssignmentRole.COOK: "Cooking",
    AssignmentRole.PICKUP: "Picking up",
    AssignmentRole.ORDER: "Ordering",
    AssignmentRole.COORDINATOR: "Coordinating",
}
"""Who does each role once it's decided."""
ROLE_WHO = {AssignmentRole.COOK: "Who cooks", AssignmentRole.ORDER: "Who orders", AssignmentRole.PICKUP: "Who picks up"}
"""The field that picks someone for each role, in **Assign roles** and **Adjust** (#178)."""
PICKUP_ROLE = AssignmentRole.PICKUP
PICKUP_MODE = Mode.PICKUP
"""For the templates, which can't name an enum member themselves."""
WAY_LABELS = {Mode.PICKUP: "Make it pickup", Mode.DELIVERY: "Make it delivery"}
"""Setting a takeout pick's way while voting (#178)."""

# Choices that stand for no selection (#214, #218, #239) -----------------------------------------
# Every menu choice or placeholder that picks nothing reads in square brackets, on the web and in
# Slack, so it can't be mistaken for a real pick. A real choice of nothing names what it is
# ("[Nobody]"); a menu that needs a pick asks for one ("[Choose someone]"). Square brackets mean
# nothing to Slack's mrkdwn, unlike angle brackets. tests/test_none_choices.py checks every menu.

DINE_IN_PLACES = "Marked Go out"
OTHER_PLACES = "Other restaurants"
HOME_MEALS = "Home meals"
"""The groups of a catalog menu that can name a place to go out to (#57)."""
NOTHING_FROM_CATALOG = "[Nothing from the catalog]"
NO_SAVED_GUEST = "[No saved guest]"
NO_ANSWER = "[No answer]"
NOBODY = "[Nobody]"
NO_CUISINE = "[No cuisine]"
NO_DIETARY_NEEDS = "[No dietary needs]"
WHICHEVER_WAY = "[Whichever the place allows]"
"""The way when changing the place: none chosen, so one the place allows (#219)."""
CHOOSE_FROM_CATALOG = "[Choose from the catalog]"
CHOOSE_CUISINE = "[Choose a cuisine]"
CHOOSE_WAY = "[Choose a way]"
CHOOSE_SOMEONE = "[Choose someone]"
CHOOSE_WHO_ATE = "[Choose who ate]"
CHOOSE_MEAL = "[Choose a meal]"
FIRST_WHO_OFFERED = "[First who offered]"
"""An optional role left empty: its first volunteer does it (FR-17, #178)."""
ITEM_STATUS_LABELS = {ItemStatus.ACTIVE: "Active", ItemStatus.INACTIVE: "Inactive", ItemStatus.ALL: "[All]"}
"""The catalog's **Show** filter, where **[All]** filters nothing."""


def keep_place(name: str) -> str:
    """The choice that keeps the place as it is, when changing it (#219)."""
    return f"[Keep {name}]"


EITHER_WAY = "[Either way]"
"""Clearing a takeout pick's way while voting, back to not chosen (#212)."""
EITHER_WAY_VALUE = "either"
"""The form value that clears a pick's way on the event page (#212), beside ``pickup`` and
``delivery``."""


ROLES_TO_CHOOSE = {
    Mode.COOK: "who cooks",
    Mode.PICKUP: "who orders and who picks it up",
    Mode.DELIVERY: "who orders",
    Mode.DINE_IN: "nothing: going out has no roles",
}


def each_way(count: GoingOutCount) -> str:
    """The going-out count (#57) in words: "2 would go out, and 1 would eat at home"."""
    return f"{count.out} would go out, and {count.home} would eat at home"


def going_out_rule(breaker: str) -> str:
    """What the count decides (#57). ``breaker`` ends the sentence: "you break a tie", "Kim breaks
    a tie", or ``ANYONE_BREAKS``, with nobody coordinating, or a coordinator who isn't in: a maybe is
    out, and stops coordinating, when answers close."""
    return f"The majority decides for everyone when answers close, and {breaker}. Maybes and guests don't count."


YOU_BREAK = "you break a tie"
ANYONE_BREAKS = "whoever coordinates breaks a tie"


def you_coordinate(state: EventState) -> str:
    """Beside the time on the coordinator's own card, where others read "Coordinator: Kim."."""
    if state.is_open:
        return "You're coordinating."
    return "You coordinated." if state is EventState.DONE else "You were coordinating."


def roles_to_choose(mode: Mode, *, way_open: bool) -> str:
    """What the coordinator chooses at the decision (#178), to follow "choose": "who cooks", "who
    orders and who picks it up", or, with the way still open, "pickup or delivery, who orders,
    and who picks it up"."""
    if way_open:
        return "pickup or delivery, who orders, and who picks it up"
    return ROLES_TO_CHOOSE[mode]


def roles_fallback(mode: Mode, *, way_open: bool) -> str:
    """What happens if the coordinator doesn't choose in time (#178), as a sentence's end:
    "the first person who offered does it", or, for the two roles of a pickup, "the first
    people who offered do them"."""
    if way_open or mode is Mode.PICKUP:
        return "the first people who offered do them"
    return "the first person who offered does it"


COORDINATE = "I'll coordinate"
COORDINATE_ASK = "Will you coordinate?"
COORDINATE_HINT = "You steer the vote, then the time and who does what. It counts you in, and you can hand it off."
"""Beside **I'll coordinate** on the web, which is no toggle: one tap makes you the coordinator."""
DETAILS = "Details"
DETAILS_HINT = "Times, a suggestion, or a note. To bring someone, invite them as a guest."
JOIN_LATE = "I'm in (late)"
COUNT_ME_IN = "Count me in"
CANT_MAKE_IT = "Can't make it"
CALL_OFF = "Call it off"
MARK_DONE = "Mark done"
ADJUST = "Adjust"
"""The coordinator's way to change the meal time, the place, and who does what (5.7, #157, #219)."""
LOCK = "Lock this"
BREAK_TIE = "Break the tie"
SHUFFLE = "Shuffle proposals"
VIEW_ON_WEB = "View on web"
"""Every link to an event's page, as a button or a line of text."""

LATE_VOTE_NOTE = {
    False: "Your vote shows, but counts only if the coordinator says so.",
    True: "You answered on time, so your vote counts.",
}
"""How joining late counts your vote (#76), by ``domain.events.late_vote_counts``."""

CLOSE_LABELS = {Window.RESPOND: "Start the vote now", Window.VOTE: "Decide now"}
"""Close now, named for what it does to the open window (FR-56)."""
CLOSE_SUBMIT = {Window.RESPOND: "Start the vote", Window.VOTE: "Decide now"}
CLOSE_EFFECT = {
    Window.RESPOND: (
        "Responses close for everyone now, and the vote on the proposals starts. "
        "Voting still closes at the usual time. If fewer than two people are in, everyone's on their own."
    ),
    Window.VOTE: "Voting closes for everyone now, and the votes so far decide the plan.",
}

MOVE_DECISION_TIME = "Move the decision time"
"""The coordinator's move of the decision time while voting (#198)."""
DECISION_TIME_SHIFTS = {"plus15": 15, "plus30": 30, "minus15": -15}
"""How far the coordinator moves the decision time, in minutes, by the web form's value: the
admin's moves of the vote window, without closing it now, which is **Decide now**."""
SHIFT_LABELS = {"plus15": "+15 min", "plus30": "+30 min", "minus15": "\u221215 min"}
SHIFT_WORDS = {"plus15": "15 minutes later", "plus30": "30 minutes later", "minus15": "15 minutes earlier"}
EARLIER_TITLE = "Move voting 15 minutes earlier?"
EARLIER_CLOSES = "If the new time has already passed, voting closes now, and the votes so far decide the plan."
"""What moving the decision time earlier can do, on the web's confirmation and Slack's modal."""
EARLIER_TITLE_TIED = "Move the decision time 15 minutes earlier?"
EARLIER_SETTLES = (
    "If the new time has already passed, nobody can choose any more, and the household goes out. "
    "If voting has already started, it closes instead, and the votes so far decide the plan."
)
"""The same while someone chooses after a tie on going out (#57), on the web, in Slack's modal, and
on the assistant's draft. Each can be out of date when it's confirmed: someone chose, or the wait
ran out, so a vote may be open. Going out to the one place left decides at once, with no vote."""


def choosing_ended(event: Event, where: str = "") -> str | None:
    """What a decision time moved into the past did to a tie on going out (#57), from ``event`` as
    the move left it: "The time to choose is up, and the household is going out." ``where`` ends
    the sentence, such as " for today's dinner". None while someone can still choose, or if the
    call ended without a meal."""
    if event.choosing_going_out or event.state not in (EventState.VOTING, EventState.DECIDED):
        return None
    eating = "going out" if event.going_out is GoingOut.OUT else "eating at home"
    return f"The time to choose is up, and the household is {eating}{where}."


def decides_now(item: str) -> str:
    """What locking a proposal, or choosing it to break a tie, does."""
    return f"{item} becomes the plan right away, and voting closes."


LOCK_TITLE = "Lock this in?"
LOCK_SUBMIT = "Lock it in"
BREAK_TIE_TITLE = "Break the tie?"
BREAK_TIE_SUBMIT = "Choose it"
SHUFFLE_TITLE = "Shuffle the proposals?"
SHUFFLE_EFFECT = "Proposals nobody has voted for are replaced. Proposals with votes, and ones added or suggested, stay."
SHUFFLE_SUBMIT = "Shuffle"
MARK_DONE_EFFECT = "This ends the meal and adds it to the history."


def mark_done_title(slot: str) -> str:
    return f"Mark {slot} done?"


def restart_title(slot: str) -> str:
    return f"Start {slot} again?"


RESTART_NOW = (
    "The household gets a new call to answer now. Answers so far stay, but any proposals, votes, and plan are cleared."
)
"""What starting a called-off call again does (``lifecycle.reopen``)."""


def restart_later(day: str) -> str:
    """The same for a later day's call that was never posted."""
    return f"The call posts at its usual time on {day}."


def web_confirm(title: str, effect: str) -> str:
    """A confirmation as one line, for the web's browser dialog."""
    return f"{title} {effect}"


# Away (FR-63, #196) -------------------------------------------------------------------------------

AWAY_UNTIL = "Away until…"
"""Beside In, Maybe, and Out: pick the day you're back, and calls until then answer you Out."""
AWAY_BACK_DAY = "Back on"
"""The date field **Away until…** opens."""
AWAY_HINT = "Calls until then answer you Out. You can still say In to any of them."
AWAY_JOINS = (
    "If these days touch away days you already set, they're joined into one stretch; otherwise they replace them."
)
"""What **Away until…** does to the window a member has already (``away.away_from_call``)."""
AWAY_ENDED = "Welcome back! Calls ask you again."
AWAY_CLEARED = "Away days cleared."
IM_BACK = "I'm back"
"""Ends a window under way now."""
CLEAR_AWAY = "Clear"
"""Ends a window that hasn't started."""
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def short_day(day: date, *, weekday: bool = True) -> str:
    """Wed, Nov 12, or Nov 12. English names, whatever the server's locale."""
    month_day = f"{_MONTHS[day.month - 1]} {day.day}"
    return f"{_DAYS[day.weekday()]}, {month_day}" if weekday else month_day


def away_status(away: Away, today: date) -> str:
    """The one status line for a window, wherever it shows: "Away until Wed, Nov 12", or, before
    it starts, "Away from Mon, Nov 10 until Wed, Nov 12". "Until" names the day they're back."""
    if away.first > today:
        return f"Away from {short_day(away.first)} until {short_day(away.back)}"
    return f"Away until {short_day(away.back)}"


def away_end(away: Away, today: date) -> str:
    """The button that ends a window now: **I'm back** once it's started, **Clear** before."""
    return IM_BACK if away.first <= today else CLEAR_AWAY


def away_marker(back: date, *, capital: bool = False) -> str:
    """Beside an away member's Out on a roster: "away until Nov 12", or "Away until Nov 12"
    where it starts a label, such as the web's chip."""
    return f"{'Away' if capital else 'away'} until {short_day(back, weekday=False)}"
