# SPDX-License-Identifier: AGPL-3.0-or-later
"""Action IDs, callback IDs, and button values, and the strict parsers that read them back.

Slack sends ``action_id``, ``value``, and ``private_metadata`` back to the app. Dinnerbell
treats them as untrusted: a value must be exactly the shape this module writes, and the IDs
in it are only candidates. Services still scope every ID to the actor's household.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import time
from enum import StrEnum

from dinnerbell.domain.catalog import Mode
from dinnerbell.domain.events import RoleOffer, Status, Window
from dinnerbell.domain.meals import Slot

RESPOND = {"respond_in": Status.IN, "respond_maybe": Status.MAYBE, "respond_out": Status.OUT}
ACTION_FOR_STATUS = {status: action for action, status in RESPOND.items()}
OFFER = {"offer_cook": RoleOffer.COOK, "offer_pickup": RoleOffer.PICKUP, "offer_order": RoleOffer.ORDER}
ACTION_FOR_OFFER = {role: action for action, role in OFFER.items()}
COORDINATE = "coordinate"
DETAILS = "details"
VOTE = "vote"
LOCK = "lock"
"""**Lock this** on a proposals message posted before ``PICK_MENU`` (#214), which still works. Its
value is a ``proposal_value``."""
ADD_PROPOSAL = "add_proposal"
MARK_DONE = "mark_done"
START_CALL = {f"start_call_{slot.value}": slot for slot in Slot}
ACTION_FOR_START = {slot: action for action, slot in START_CALL.items()}
CALL_MENU = "call_menu"
"""The ⋯ menu on the call and decision messages. Its options' values are ``menu_value``s."""
CANCEL_CALL = "cancel_call"
"""A Call it off button, on the Home tab or on a decided call's messages. Its value is
``menu_value(MenuChoice.CANCEL, ...)``."""
CLOSE_WINDOW = "close_window"
"""Close now on the Home tab. Its value is a ``window_value``: the window the button closes."""
CARD_RESPOND = {"card_in": Status.IN, "card_maybe": Status.MAYBE, "card_out": Status.OUT}
"""In, Maybe, and Out on a message only one person sees: their Your answer card or their
reminder. Every card button's value is a ``card_value``, which names the run it was drawn for."""
CARD_ACTION_FOR_STATUS = {status: action for action, status in CARD_RESPOND.items()}
CARD_OFFER = {
    "card_offer_cook": RoleOffer.COOK,
    "card_offer_pickup": RoleOffer.PICKUP,
    "card_offer_order": RoleOffer.ORDER,
}
CARD_WITHDRAW = {
    "card_withdraw_cook": RoleOffer.COOK,
    "card_withdraw_pickup": RoleOffer.PICKUP,
    "card_withdraw_order": RoleOffer.ORDER,
}
"""A card shows the person's own offers, so its role buttons say which way they go: offer one
not offered yet, or withdraw one that is. A double tap can't undo itself, as a toggle would."""
CARD_ACTION_FOR_OFFER = {role: action for action, role in CARD_OFFER.items()}
CARD_ACTION_FOR_WITHDRAW = {role: action for action, role in CARD_WITHDRAW.items()}
CARD_COORDINATE = "card_coordinate"
CARD_DETAILS = "card_details"
AWAY = "away"
"""**Away until…** (FR-63, #196): beside In, Maybe, and Out on a card, a reminder, and Home, and
beside **Answer** on the call message. Opens the modal for the day the tapper is back. Its value
is a ``card_value``; the window starts on that call's day."""
AWAY_BACK = "away_back"
"""**I'm back**, or **Clear**, in place of **Away until…** while the tapper has a window: ends it
now. A card button, so the card, reminder, or Home it's on shows the change. A ``card_value``."""
CARD_OFFER_GO_OUT = "card_offer_go_out"
CARD_WITHDRAW_GO_OUT = "card_withdraw_go_out"
"""**I'll go out** beside the role offers on a card, a reminder, and Home, once the call has a
nomination (#57): each says which way it goes, as the role offers' do. Each a ``card_value``."""
CARD_TOGGLE_GO_OUT = {CARD_OFFER_GO_OUT: True, CARD_WITHDRAW_GO_OUT: False}
CARD_IN_HOME = "card_in_home"
CARD_GO_OUT = "card_go_out"
"""**In, at home** and **Go out**, which no message draws any more: on one drawn when In was two
buttons, a tap is still an In, with **I'll go out** off or on. Each a ``card_value``."""
CARD_GOING_OUT = {CARD_IN_HOME: False, CARD_GO_OUT: True}
CARD_ACTIONS = frozenset(
    {
        *CARD_RESPOND,
        *CARD_OFFER,
        *CARD_WITHDRAW,
        CARD_COORDINATE,
        CARD_DETAILS,
        AWAY_BACK,
        *CARD_TOGGLE_GO_OUT,
        *CARD_GOING_OUT,
    }
)
NOMINATE = "nominate"
"""**Nominate a place** on a member's card and Home while answers are open (#57): opens the
nominate modal for the run it names. A ``card_value``."""
WITHDRAW_NOMINATION = "withdraw_nomination"
"""The prefix of **Take back** beside your own nominations on your card and Home (#57). Slack
refuses two buttons with one action ID in a block, so each is ``withdraw_nomination_<n>``, its
place in the row (``withdraw_nomination_action``). Each a ``nomination_value``."""
WITHDRAW_NOMINATIONS = frozenset(f"{WITHDRAW_NOMINATION}_{n}" for n in range(1, 4))
"""Every **Take back** action ID: a member nominates at most three places."""


def withdraw_nomination_action(n: int) -> str:
    """The action ID of the ``n``-th **Take back** in a row, from 1."""
    action_id = f"{WITHDRAW_NOMINATION}_{n}"
    if action_id not in WITHDRAW_NOMINATIONS:
        raise ValueError(f"no Take back button {n}")
    return action_id


SWITCH_GO_OUT = "switch_go_out"
"""**I'll go out** on the direct message about a nomination (#57): turns it on, on the run the
message named. A ``card_value``."""
CHOOSE_GO_OUT = "choose_go_out"
CHOOSE_STAY_IN = "choose_stay_in"
"""**Go out** and **Stay in** after a tie (#57): on the coordinator's direct message and on Home,
for the coordinator or an admin, with Slack's confirm. Each a ``card_value``."""
CHOOSE_GOING_OUT = {CHOOSE_GO_OUT: True, CHOOSE_STAY_IN: False}
"""Each choice after a tie, and whether it goes out."""
ANSWER = "answer"
"""**Answer** on the call message while responses are open: posts the tapper's Your answer card.
Its value is a ``card_value``, naming the run the message showed."""
CALL_COORDINATE = "call_coordinate"
"""**I'll coordinate** on the call message while voting with nobody coordinating. Its value is a
``card_value``, so a message from before a restart can't claim the newer run (issue #54).
``COORDINATE``, without a run, stays for call messages drawn before it."""
JOIN_LATE = "join_late"
"""**I'm in (late)** (#76): on the call message while voting, on a Your answer card, and on Home.
Its value is a ``card_value``, naming the run it was drawn for."""
JOIN_LATE_VOTE = "join_late_vote"
"""**Join late and vote** (#76), on the private reply to a vote from someone who isn't in. Its
value is a ``proposal_value``."""
LATE_MENU = "late_menu"
"""The ⋯ menu beside a late joiner on the proposals message (#76): the coordinator's switches.
Each option's value is a ``late_value``."""
SHUFFLE = "shuffle"
"""**Shuffle proposals** in the proposals message footer (#87): the coordinator's. Its value is a
``shuffle_value``, naming the run the message showed and the shuffles used so far (#330). A
``card_value``, without the count, stays for messages drawn before it."""
BREAK_TIE = "break_tie"
"""**Break the tie** on a proposals message posted before ``PICK_MENU`` (#214), which still works.
Its value is a ``proposal_value``."""
SET_WAY = "set_way"
"""The ⋯ menu of a takeout pick's ways on a proposals message posted before ``PICK_MENU`` (#214),
which still works. Each option's value is a ``way_value``."""
PICK_MENU = "pick_menu"
"""The ⋯ menu beside every pick on the proposals message while voting (#214). **Lock this** and
**Break the tie**, whose values are ``pick_value``s, open a modal to confirm. A takeout pick's
ways (#178) and **[Either way]** (#212) have ``way_value``s. A pick with nothing else also gets a
link to the web, whose value is ``PICK_NOTHING``, because a menu has at least two options."""
PICK_NOTHING = "nothing"
"""The value of a ``PICK_MENU`` option that does nothing here. Slack still sends a link's click,
which the app acknowledges and ignores, as it does a ``PICK_MENU`` click with no value at all."""
OVERFLOW_MENUS = frozenset({CALL_MENU, LATE_MENU, SET_WAY, PICK_MENU})
"""The actions that send the option picked, instead of a button's own value."""
EITHER_WAY = "either"
"""The prefix of a ``way_value`` that clears a pick's way (#212): ``either-pickup``."""
ASSIGN_ROLES = "assign_roles"
"""**Assign roles** on the decision message and the coordinator's direct message (#87): opens the
modal. Its value is a ``card_value``."""
ADJUST = "adjust"
"""**Adjust** on the decision message, the coordinator's Home card, and the role-vacated direct
message (spec 5.7): opens the modal for the meal time, who does the role, and handing off. Its
value is a ``card_value``."""
POST_NOW = "post_now"
"""**Post it now** on a scheduled call (issue #59): on the reply to starting a later day's call,
and on the Home tab. Its value is a ``card_value``."""
RESTART = "restart_call"
"""**Start dinner again** on a called-off call message and on the starter's message about an
unposted call called off (#149): starts that call again. Its value is a ``card_value``."""
FEEDBACK = "feedback"
"""**How was it?** on a done call's decision message, the feedback reminder, and Home: opens the
feedback modal. Its value is a ``card_value``, naming the run the meal was decided in."""
JOIN_OFFER = "join_offer"
"""**Count me in** on an offer message (FR-4): join; a tap from someone in already changes
nothing (#149). Its value is a ``card_value``, naming the offer and its run."""
ADD_GUEST = "add_guest"
"""**+1 guest** on an offer message: one more guest, counting the tapper in. A ``card_value``."""
DROP_GUEST = "drop_guest"
"""**-1 guest** on an offer message and on Home (#149): one guest fewer. A ``card_value``."""
LEAVE_OFFER = "leave_offer"
"""**Can't make it** on an open offer message, or on Home: drop out with any guests. A ``card_value``."""
OFFER_ACTIONS = frozenset({JOIN_OFFER, ADD_GUEST, DROP_GUEST, LEAVE_OFFER})
MAKE_OFFER = "make_offer"
"""**Make an offer** on the Home tab: opens the offer modal. Its value is ``MAKE_OFFER``."""
INVITE_GUEST = "invite_guest"
"""**Invite a guest** on a member's Your answer card (#38): opens the invite modal. A ``card_value``."""
GUEST_RESPOND = {"guest_in": Status.IN, "guest_out": Status.OUT}
"""In and Out for a guest without Slack, on the card of the member who invited them. Their value
is a ``guest_value``, naming the call, its run, and the guest."""
GUEST_OFFER = {
    "guest_offer_cook": RoleOffer.COOK,
    "guest_offer_pickup": RoleOffer.PICKUP,
    "guest_offer_order": RoleOffer.ORDER,
}
GUEST_WITHDRAW = {
    "guest_withdraw_cook": RoleOffer.COOK,
    "guest_withdraw_pickup": RoleOffer.PICKUP,
    "guest_withdraw_order": RoleOffer.ORDER,
}
GUEST_ACTION_FOR_STATUS = {status: action for action, status in GUEST_RESPOND.items()}
GUEST_ACTION_FOR_OFFER = {role: action for action, role in GUEST_OFFER.items()}
GUEST_ACTION_FOR_WITHDRAW = {role: action for action, role in GUEST_WITHDRAW.items()}
GUEST_ACTIONS = frozenset({*GUEST_RESPOND, *GUEST_OFFER, *GUEST_WITHDRAW})
JOIN_DINNERBELL = "join_dinnerbell"
"""**Join Dinnerbell**, shown to someone in the channel Dinnerbell doesn't know (#38, option A).
Its value is ``JOIN_DINNERBELL``."""
MAKE_MEMBER = "make_member"
"""**Make member** on the admin's message about a guest who joined. Its value is the guest's ID."""
REMOVE_GUEST = "remove_guest"
"""**Remove** on the admin's message about a guest who joined. Its value is the guest's ID."""
DRAFT_CONFIRM = "draft_confirm"
"""**Confirm** on one of the assistant's draft cards (spec 6.14, **Drafts**): an ephemeral in a
channel thread, or a message in the member's DM. Its value is a ``draft_value``. The service checks
that the draft is the tapper's, so the value is only a candidate."""
DRAFT_CANCEL = "draft_cancel"
"""**Cancel** on a draft card. Its value is a ``draft_value``."""
DRAFT_UNDO = "draft_undo"
"""**Undo** on the record of something the assistant did at once (#374), a message in the member's
DM. Its value is a ``draft_value`` of the record. The service checks that it's the tapper's."""
DRAFT_ACTIONS = frozenset({DRAFT_CONFIRM, DRAFT_CANCEL, DRAFT_UNDO})
DRAFT_IMPORT_LINK = "link_draft_import"
"""**Review the import**, the URL button a catalog draft's Confirm leaves on its card."""
LINK_PREFIX = "link_"
"""URL buttons. Slack still sends their clicks, which the app acknowledges and ignores."""
LINK_PATTERN = re.compile(r"^link_[a-z_]{1,40}$")

DETAILS_VIEW = "details_modal"
PROPOSAL_VIEW = "proposal_modal"
CANCEL_VIEW = "cancel_modal"
CLOSE_VIEW = "close_modal"
FEEDBACK_VIEW = "feedback_modal"
OFFER_VIEW = "offer_modal"
INVITE_VIEW = "invite_modal"
LOG_VIEW = "log_modal"
ASSIGN_VIEW = "assign_modal"
ADJUST_VIEW = "adjust_modal"
AWAY_VIEW = "away_modal"
DECISION_TIME_VIEW = "decision_time_modal"
LOCK_VIEW = "lock_modal"
BREAK_TIE_VIEW = "break_tie_modal"
NOMINATE_VIEW = "nominate_modal"
GO_OUT_VIEW = "go_out_modal"
STAY_IN_VIEW = "stay_in_modal"
"""The confirmations of **Go out** and **Stay in** from the call's ⋯ after a tie (#57)."""

MAX_ID = 2**63 - 1
_DIGITS = re.compile(r"^[0-9]{1,19}$")
_DRAFT = re.compile(r"[1-9][0-9]{0,18}")
_PAIR = re.compile(r"^([0-9]{1,19}):([0-9]{1,19})$")
_MENU = re.compile(r"(cancel|close|move|out|home):([1-9][0-9]{0,18}):([1-9][0-9]{0,18})")
_WINDOW = re.compile(r"(respond|vote):([1-9][0-9]{0,18}):([1-9][0-9]{0,18})")
_CARD = re.compile(r"([1-9][0-9]{0,18}):([1-9][0-9]{0,18})")
_SHUFFLE = re.compile(r"([1-9][0-9]{0,18}):([1-9][0-9]{0,18})(?::(0|[1-9][0-9]{0,2}))?")
_GUEST = re.compile(r"([1-9][0-9]{0,18}):([1-9][0-9]{0,18}):([1-9][0-9]{0,18})")
_WAY = re.compile(
    r"(pickup|delivery|either-pickup|either-delivery):([1-9][0-9]{0,18}):([1-9][0-9]{0,18}):([1-9][0-9]{0,18})"
)
_PICK = re.compile(r"(lock|tie):([1-9][0-9]{0,18}):([1-9][0-9]{0,18}):([1-9][0-9]{0,18})")
_LATE = re.compile(r"(part|vote):(on|off):([1-9][0-9]{0,18}):([1-9][0-9]{0,18}):([1-9][0-9]{0,18})")
_CHANNEL = re.compile(r"^[CDG][A-Z0-9]{2,31}$")
_MESSAGE_TS = re.compile(r"[0-9]{1,12}\.[0-9]{1,8}")
_RESPONSE_URL = re.compile(r"https://hooks\.slack(-gov)?\.com/actions/[A-Za-z0-9]+/[0-9]+/[A-Za-z0-9]+")
MAX_RESPONSE_URL = 500
MAX_METADATA = 3000


class BadValue(ValueError):
    """A value that this app didn't write. Never shown to anyone in detail."""


def _row_id(text: str) -> int:
    number = int(text)
    if not 1 <= number <= MAX_ID:
        raise BadValue("id out of range")
    return number


def event_value(event_id: int) -> str:
    return str(event_id)


def parse_event(value: object) -> int:
    if not isinstance(value, str) or not _DIGITS.fullmatch(value):
        raise BadValue("not an event id")
    return _row_id(value)


def draft_value(draft_id: int) -> str:
    """A draft card button's value: the draft's ID, and nothing else."""
    return str(draft_id)


def parse_draft(value: object) -> int:
    """A draft ID, exactly as ``draft_value`` writes it: digits with no leading zero."""
    if not isinstance(value, str) or not _DRAFT.fullmatch(value):
        raise BadValue("not a draft value")
    return _row_id(value)


def proposal_value(event_id: int, proposal_id: int) -> str:
    return f"{event_id}:{proposal_id}"


def parse_proposal(value: object) -> tuple[int, int]:
    match = _PAIR.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise BadValue("not a proposal value")
    return _row_id(match.group(1)), _row_id(match.group(2))


class MenuChoice(StrEnum):
    CANCEL = "cancel"
    CLOSE = "close"
    MOVE = "move"
    """Move the decision time, while voting (#198)."""
    GO_OUT = "out"
    """Go out, after a tie on going out (#57)."""
    STAY_IN = "home"
    """Stay in, after a tie on going out (#57)."""


def menu_value(choice: MenuChoice, event_id: int, run: int) -> str:
    """``cancel:<id>:<run>``, ``close:<id>:<run>``, ``move:<id>:<run>``, ``out:<id>:<run>``, or
    ``home:<id>:<run>``. The run is the one
    the message shows, so a message left over from before a re-run or a restart can't act on the
    newer run."""
    return f"{choice.value}:{event_id}:{run}"


def parse_menu(value: object) -> tuple[MenuChoice, int, int]:
    """A ``menu_value``, exactly as ``menu_value`` writes it: the choice, the event ID, and the run."""
    match = _MENU.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise BadValue("not a menu value")
    return MenuChoice(match.group(1)), _row_id(match.group(2)), _row_id(match.group(3))


def window_value(window: Window, event_id: int, run: int) -> str:
    return f"{window.value}:{event_id}:{run}"


def parse_window(value: object) -> tuple[Window, int, int]:
    """``respond:<id>:<run>`` or ``vote:<id>:<run>``, exactly as ``window_value`` writes them."""
    match = _WINDOW.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise BadValue("not a window value")
    return Window(match.group(1)), _row_id(match.group(2)), _row_id(match.group(3))


def card_value(event_id: int, run: int) -> str:
    """``<id>:<run>``: the call and the run a card button was drawn for."""
    return f"{event_id}:{run}"


def parse_card(value: object) -> tuple[int, int]:
    """``<id>:<run>``, exactly as ``card_value`` writes it: the event ID and the run."""
    match = _CARD.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise BadValue("not a card value")
    return _row_id(match.group(1)), _row_id(match.group(2))


def shuffle_value(event_id: int, run: int, shuffles: int | None) -> str:
    """``<id>:<run>:<shuffles>``: Shuffle on a proposals message drawn after ``shuffles`` shuffles
    of that run, so a second tap of it is refused (#330). ``card_value`` when the count isn't
    known, as on a message queued before it was."""
    if shuffles is None:
        return card_value(event_id, run)
    return f"{event_id}:{run}:{shuffles}"


def parse_shuffle(value: object) -> tuple[int, int, int | None]:
    """The event ID, the run, and the shuffle count, exactly as ``shuffle_value`` writes them; a
    ``card_value`` from a message drawn before the count was in it gives None for the count."""
    match = _SHUFFLE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise BadValue("not a shuffle value")
    count = match.group(3)
    return _row_id(match.group(1)), _row_id(match.group(2)), None if count is None else int(count)


class LateSwitch(StrEnum):
    """A late joiner's switches (#76): taking part, and whether their vote counts."""

    TAKING_PART = "part"
    VOTE_COUNTS = "vote"


def late_value(switch: LateSwitch, on: bool, event_id: int, run: int, member_id: int) -> str:
    """``<switch>:<on|off>:<id>:<run>:<member>``: turn ``switch`` on or off for a late joiner, on
    the run the proposals message showed."""
    return f"{switch.value}:{'on' if on else 'off'}:{event_id}:{run}:{member_id}"


def parse_late(value: object) -> tuple[LateSwitch, bool, int, int, int]:
    """``<switch>:<on|off>:<id>:<run>:<member>``, exactly as ``late_value`` writes it."""
    match = _LATE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise BadValue("not a late joiner value")
    switch, on = LateSwitch(match.group(1)), match.group(2) == "on"
    return switch, on, _row_id(match.group(3)), _row_id(match.group(4)), _row_id(match.group(5))


def way_value(mode: Mode | None, event_id: int, run: int, proposal_id: int, clears: Mode | None = None) -> str:
    """``<pickup|delivery>:<id>:<run>:<proposal>``: set a takeout pick's way, on the run the
    proposals message showed (#178). With ``mode=None``, ``either-<pickup|delivery>:…`` clears
    it (#212), naming the way the message showed chosen, so a stale message can't clear another."""
    if mode is not None:
        return f"{mode.value}:{event_id}:{run}:{proposal_id}"
    if clears is None:
        raise ValueError("a clear names the way it clears")
    return f"{EITHER_WAY}-{clears.value}:{event_id}:{run}:{proposal_id}"


def parse_way(value: object) -> tuple[Mode | None, int, int, int, Mode | None]:
    """The way (None to clear), the call, the run, the pick, and the way a clear clears, exactly
    as ``way_value`` writes them."""
    match = _WAY.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise BadValue("not a way value")
    way = match.group(1)
    mode, clears = (None, Mode(way.removeprefix(EITHER_WAY + "-"))) if way.startswith(EITHER_WAY) else (Mode(way), None)
    return mode, _row_id(match.group(2)), _row_id(match.group(3)), _row_id(match.group(4)), clears


def is_way_value(value: object) -> bool:
    """Whether ``value`` has the shape ``way_value`` writes, as a ``PICK_MENU`` option's may."""
    return isinstance(value, str) and _WAY.fullmatch(value) is not None


class PickChoice(StrEnum):
    """What a ``PICK_MENU`` option asks to confirm (#214)."""

    LOCK = "lock"
    BREAK_TIE = "tie"


def pick_value(choice: PickChoice, event_id: int, run: int, proposal_id: int) -> str:
    """``<lock|tie>:<id>:<run>:<proposal>``: confirm ``choice`` for a pick, on the run the proposals
    message showed."""
    return f"{choice.value}:{event_id}:{run}:{proposal_id}"


def parse_pick(value: object) -> tuple[PickChoice, int, int, int]:
    """``<lock|tie>:<id>:<run>:<proposal>``, exactly as ``pick_value`` writes it."""
    match = _PICK.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise BadValue("not a pick value")
    return PickChoice(match.group(1)), _row_id(match.group(2)), _row_id(match.group(3)), _row_id(match.group(4))


def guest_value(event_id: int, run: int, guest_id: int) -> str:
    """``<id>:<run>:<guest>``: a guest button on a member's card, for that call's run."""
    return f"{event_id}:{run}:{guest_id}"


def parse_guest(value: object) -> tuple[int, int, int]:
    """``<id>:<run>:<guest>``, exactly as ``guest_value`` writes it."""
    match = _GUEST.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise BadValue("not a guest value")
    return _row_id(match.group(1)), _row_id(match.group(2)), _row_id(match.group(3))


def nomination_value(event_id: int, run: int, nomination_id: int) -> str:
    """``<id>:<run>:<nomination>``: **Take back** for a nomination, on that call's run (#57)."""
    return f"{event_id}:{run}:{nomination_id}"


def parse_nomination(value: object) -> tuple[int, int, int]:
    """``<id>:<run>:<nomination>``, exactly as ``nomination_value`` writes it."""
    match = _GUEST.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise BadValue("not a nomination value")
    return _row_id(match.group(1)), _row_id(match.group(2)), _row_id(match.group(3))


def message_ts(value: object) -> str | None:
    """A message timestamp from a payload's container, such as ``1712345678.000200``, or None."""
    return value if isinstance(value, str) and _MESSAGE_TS.fullmatch(value) else None


def response_url(value: object) -> str | None:
    """An interaction's ``response_url``, or None unless the whole string is the shape Slack
    sends: ``https://hooks.slack.com/actions/<team>/<number>/<token>`` (or ``hooks.slack-gov.com``).
    Matching the whole string, rather than parsing it, means the string checked is the string
    sent. It's a bearer capability for the message tapped: never log it, and never send it
    anywhere but back to Slack."""
    if not isinstance(value, str) or len(value) > MAX_RESPONSE_URL:
        return None
    return value if _RESPONSE_URL.fullmatch(value) else None


_WORKSPACE_URL = re.compile(r"https://[a-z0-9-]{1,63}(\.[a-z0-9-]{1,63}){0,2}\.slack(-gov)?\.com/")


def permalink(workspace_url: str, channel_id: str, message_ts_: str) -> str | None:
    """A link to a message, in the form ``chat.getPermalink`` gives, built from the workspace's
    address (``auth.test``'s ``url``) without a call: ``<workspace>archives/<channel>/p<ts>``,
    the timestamp without its dot. None unless each part is the shape Slack sends."""
    if not _WORKSPACE_URL.fullmatch(workspace_url) or not is_channel_id(channel_id):
        return None
    ts = message_ts(message_ts_)
    return None if ts is None else f"{workspace_url}archives/{channel_id}/p{ts.replace('.', '')}"


def parse_slot(value: object) -> Slot:
    if value not in {s.value for s in Slot}:
        raise BadValue("not a slot")
    return Slot(str(value))


def parse_option_id(value: object) -> int:
    """A catalog item or tag ID from a select option's value."""
    return parse_event(value)


def is_channel_id(value: object) -> bool:
    return isinstance(value, str) and bool(_CHANNEL.fullmatch(value))


_HHMM = re.compile(r"([01][0-9]|2[0-3]):[0-5][0-9]")


@dataclass(frozen=True, slots=True)
class Opened:
    """What an Adjust modal showed when it opened (spec 5.7): the meal time as ``HH:MM``, who
    cooked or ordered, who coordinated, the way of getting it (``mode``, #154), and who picked
    it up (``pickup_id``, #178), and the place (``item_id``, #219). Saving changes only the
    fields that differ from these, and refuses one that changed elsewhere since. A modal opened
    before Adjust showed the way has no ``mode``, and can't change it; one opened before it
    showed the pickup person has no ``pick``, and reads as having shown nobody; one opened before
    it showed the place has no ``place``, and can't change it."""

    meal_time: time
    assignee_id: int | None
    coordinator_id: int | None
    mode: Mode | None = None
    pickup_id: int | None = None
    item_id: int | None = None

    def data(self) -> dict[str, object]:
        at = f"{self.meal_time.hour:02d}:{self.meal_time.minute:02d}"
        data: dict[str, object] = {"at": at, "who": self.assignee_id, "lead": self.coordinator_id}
        if self.mode is not None:
            data["how"] = self.mode.value
        if self.pickup_id is not None:
            data["pick"] = self.pickup_id
        if self.item_id is not None:
            data["place"] = self.item_id
        return data

    @classmethod
    def parse(cls, data: object) -> Opened:
        if not isinstance(data, dict) or set(data) - {"how", "pick", "place"} != {"at", "who", "lead"}:
            raise BadValue("bad metadata")
        at, who, lead, how, pick = data["at"], data["who"], data["lead"], data.get("how"), data.get("pick")
        place = data.get("place")
        if not isinstance(at, str) or not _HHMM.fullmatch(at):
            raise BadValue("bad metadata")
        for value in (who, lead, pick, place):
            if value is not None and not (
                isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= MAX_ID
            ):
                raise BadValue("bad metadata")
        if how is not None and how not in {m.value for m in Mode}:
            raise BadValue("bad metadata")
        return cls(time.fromisoformat(at), who, lead, Mode(how) if how is not None else None, pick, place)


@dataclass(frozen=True, slots=True)
class ViewOrigin:
    """What a modal is about and where it was opened: the event, and the channel (or DM) to
    answer in when something goes wrong after the modal closes. Kept in private_metadata."""

    event_id: int
    channel_id: str | None = None
    home: bool = False
    """Opened from the Home tab: answer there, not in a direct message (spec 10)."""
    window: Window | None = None
    """The window a Close now modal confirms closing. Only that modal sets it."""
    run: int | None = None
    """The run of the call the modal was opened for. Call it off, Close now, and feedback set it,
    and so does Details opened from a card, so a modal left open across a re-run or a restart
    can't act on the newer run."""
    opened: Opened | None = None
    """What an Adjust modal showed when it opened. Only that modal sets it."""
    proposal: int | None = None
    """The pick that Lock this or Break the tie confirms (#214). Only those modals set it."""
    place: int | None = None
    """The place an Assign roles modal showed (#219). Only that modal sets it."""
    way: Mode | None = None
    """The way an Assign roles modal showed (#219). Only that modal sets it."""

    def encode(self) -> str:
        data: dict[str, object] = {"event": self.event_id, "channel": self.channel_id, "home": self.home}
        if self.window is not None:
            data["window"] = self.window.value
        if self.run is not None:
            data["run"] = self.run
        if self.opened is not None:
            data["opened"] = self.opened.data()
        if self.proposal is not None:
            data["proposal"] = self.proposal
        if self.place is not None:
            data["place"] = self.place
        if self.way is not None:
            data["way"] = self.way.value
        return json.dumps(data, separators=(",", ":"))

    @classmethod
    def decode(cls, text: object) -> ViewOrigin:
        if not isinstance(text, str) or len(text) > MAX_METADATA:
            raise BadValue("bad metadata")
        try:
            data = json.loads(text)
        except ValueError:
            raise BadValue("bad metadata") from None
        if not isinstance(data, dict) or set(data) - {"window", "run", "opened", "proposal", "place", "way"} != {
            "event",
            "channel",
            "home",
        }:
            raise BadValue("bad metadata")
        event, channel, home = data["event"], data["channel"], data["home"]
        window, run, proposal = data.get("window"), data.get("run"), data.get("proposal")
        if "window" in data and not (isinstance(window, str) and window in {w.value for w in Window}):
            raise BadValue("bad metadata")
        way = data.get("way")
        if "way" in data and way not in {m.value for m in Mode}:
            raise BadValue("bad metadata")
        for number in [data[key] for key in ("run", "proposal", "place") if key in data]:
            if not isinstance(number, int) or isinstance(number, bool) or not 1 <= number <= MAX_ID:
                raise BadValue("bad metadata")
        if not isinstance(home, bool):
            raise BadValue("bad metadata")
        if not isinstance(event, int) or isinstance(event, bool) or not 1 <= event <= MAX_ID:
            raise BadValue("bad metadata")
        if channel is not None and not is_channel_id(channel):
            raise BadValue("bad metadata")
        opened = Opened.parse(data["opened"]) if "opened" in data else None
        return cls(
            event,
            channel,
            home,
            Window(window) if window is not None else None,
            run,
            opened,
            proposal,
            data.get("place"),
            Mode(way) if way is not None else None,
        )


@dataclass(frozen=True, slots=True)
class FormOrigin:
    """Where a modal that isn't about an event was opened: the offer and log modals. The
    channel (or DM) to answer in, or the Home tab. Kept in private_metadata."""

    channel_id: str | None = None
    home: bool = False

    def encode(self) -> str:
        return json.dumps({"form": True, "channel": self.channel_id, "home": self.home}, separators=(",", ":"))

    @classmethod
    def decode(cls, text: object) -> FormOrigin:
        if not isinstance(text, str) or len(text) > MAX_METADATA:
            raise BadValue("bad metadata")
        try:
            data = json.loads(text)
        except ValueError:
            raise BadValue("bad metadata") from None
        if not isinstance(data, dict) or set(data) != {"form", "channel", "home"} or data["form"] is not True:
            raise BadValue("bad metadata")
        channel, home = data["channel"], data["home"]
        if not isinstance(home, bool) or (channel is not None and not is_channel_id(channel)):
            raise BadValue("bad metadata")
        return cls(channel, home)
