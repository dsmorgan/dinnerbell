# SPDX-License-Identifier: AGPL-3.0-or-later
"""Guests (#38): someone who eats with the household when a member invites them, can pitch in,
and never influences what's chosen.

A guest is a member row with the role ``guest`` (``domain.members``). This module is the one
place that says what a guest may do, by action and by the call's state (``GUEST_RULES``). Every
use case a guest can reach asks ``check_guest`` first; members and admins pass through it
untouched. Anything a guest may not do raises ``EventRuleViolation`` with words to show them.

The rules, as David confirmed them on 2026-10-24, with rule 2 changed on 2026-11-07 (#227), when
guests stopped coordinating:

1. A guest is in only by invitation, one call at a time (``invitation``), and only to a call.
2. Once in, a guest can answer In or Out and offer to cook, pick up, or order, and can be assigned
   those roles. A guest never coordinates, however it would come to them: coordinating means using
   Dinnerbell to steer a call, and a guest has little or no access to it. So they can't do what a
   coordinator does either, or mark the meal done. They can't vote, add a proposal, suggest, or
   veto.
3. Nor can a guest start, schedule, post, call off, or re-run a call, make or join an offer, give
   feedback, invite anyone, or change anything but their own dietary needs.
4. A guest doesn't join a call late (#76): they come by invitation while answers are open.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from dinnerbell.domain.events import (
    GUEST_NOT_INVITED,
    GUESTS_DONT_COORDINATE,
    Event,
    EventKind,
    EventRuleViolation,
    EventState,
    Status,
)
from dinnerbell.domain.members import InvalidMemberInput, Member, normalize_display_name


class GuestAction(StrEnum):
    VIEW = "view"
    ANSWER = "answer"
    MAYBE = "maybe"
    OFFER_ROLE = "offer_role"
    DETAILS = "details"
    COORDINATE = "coordinate"
    """Take on coordinating, or use anything only a coordinator can (#227). Slack's channel messages
    show these buttons to everyone, so a guest can still tap one and needs a reason."""
    MARK_DONE = "mark_done"
    VOTE = "vote"
    PROPOSE = "propose"
    CALL_OFF = "call_off"
    START = "start"
    POST_NOW = "post_now"
    RESTART = "restart"
    OFFER = "offer"
    JOIN_OFFER = "join_offer"
    FEEDBACK = "feedback"
    INVITE = "invite"
    JOIN_LATE = "join_late"


ANSWERING = frozenset({EventState.COLLECTING})

GUEST_RULES: dict[GuestAction, frozenset[EventState]] = {
    GuestAction.VIEW: frozenset(EventState),
    GuestAction.ANSWER: ANSWERING,
    GuestAction.OFFER_ROLE: ANSWERING,
}
"""What an invited guest may do, and in which states of the call. Every action not listed is
refused in every state: ``REFUSED`` says why."""

REFUSED: dict[GuestAction, str] = {
    GuestAction.MAYBE: "As a guest, you're in or out.",
    GuestAction.DETAILS: "As a guest, ask whoever invited you to add details.",
    GuestAction.COORDINATE: GUESTS_DONT_COORDINATE,
    GuestAction.MARK_DONE: "A household member marks the meal done, or it ends on its own after the meal.",
    GuestAction.VOTE: "Guests don't vote, but thanks for joining!",
    GuestAction.PROPOSE: "Guests don't add proposals. Ask whoever invited you.",
    GuestAction.CALL_OFF: "Only a household member can call it off.",
    GuestAction.START: "Only a household member can start a call.",
    GuestAction.POST_NOW: "Only a household member can post a call.",
    GuestAction.RESTART: "Only a household member can start a call again.",
    GuestAction.OFFER: "Only a household member can make an offer.",
    GuestAction.JOIN_OFFER: "Ask a household member to bring you along as their guest.",
    GuestAction.FEEDBACK: "Thanks! Feedback is for household members.",
    GuestAction.INVITE: "Only a household member can invite a guest.",
    GuestAction.JOIN_LATE: "Guests come by invitation while answers are open. Ask whoever invited you.",
}
NOT_INVITED = GUEST_NOT_INVITED
NOT_NOW = "That isn't open to guests right now."
MAX_GUEST_DIETARY_NEEDS = 5
"""Few enough that one person's needs can't quietly rule out the whole catalog by accident."""


def check_guest(event: Event | None, actor: Member, action: GuestAction, *, invited: bool) -> None:
    """Raise ``EventRuleViolation`` unless ``actor`` may take ``action`` on ``event``. Members
    and admins always pass: their own rules are the use case's. ``invited`` is whether ``actor``
    is invited to ``event``. ``event`` is None for an action on no call yet, such as starting one."""
    if not actor.is_guest:
        return
    # An event the guest isn't invited to reads the same whatever they tried, so no refusal
    # can tell them it exists or what it's doing.
    if event is not None and (event.kind is not EventKind.CALL or not invited):
        raise EventRuleViolation(NOT_INVITED, code="not_invited")
    allowed = GUEST_RULES.get(action)
    if allowed is None:
        raise EventRuleViolation(REFUSED.get(action, NOT_NOW), code="guests_dont")
    if event is None:
        raise EventRuleViolation(NOT_INVITED, code="not_invited")
    if event.state not in allowed:
        raise EventRuleViolation(NOT_NOW, code="guest_not_now")


def answer_action(status: Status) -> GuestAction:
    """Guests answer In or Out; Maybe is a member's answer."""
    return GuestAction.MAYBE if status is Status.MAYBE else GuestAction.ANSWER


def check_can_invite(event: Event, actor: Member) -> None:
    """Rule 5 of #38: any active member invites guests to a call while answers are open, one
    call at a time. A guest can't invite anyone."""
    if not actor.is_member:
        raise EventRuleViolation(REFUSED[GuestAction.INVITE], code="guests_dont")
    if event.kind is not EventKind.CALL:
        raise EventRuleViolation("Guests come to calls. On an offer, tap +1 guest instead.", code="is_offer")
    if event.state is not EventState.COLLECTING:
        raise EventRuleViolation("Invite guests while answers are open.", code="responses_closed")


NOT_THE_INVITER = (
    "Only whoever invited them changes a guest's dietary needs on the call. An admin can change them on Admin > "
    "Members."
)


NEEDS_WHILE_OPEN = "Change a guest's dietary needs on a call while its answers are open."
THEIR_OWN_NEEDS = "A guest with Slack changes their own dietary needs. An admin can change them on Admin > Members."
"""For the call page and the service: the page already implies it, since the inviter answers
only for a guest without Slack (``can_answer_for``). The assistant never shows it: its tool
treats a guest with Slack as no guest of the member's (``call_drafts.guest_needs``)."""


def check_can_change_guest_needs(event: Event, actor: Member, guest: Member, inviter_id: int | None) -> None:
    """FR-57 (#400): whoever invited a guest without Slack to a call changes that guest's
    dietary needs while the call's answers are open. A guest with Slack changes their own, as
    ``can_answer_for`` leaves them their own answers. An admin changes any guest's on Admin >
    Members instead."""
    if not actor.is_member:
        raise EventRuleViolation(REFUSED[GuestAction.INVITE], code="guests_dont")
    if event.kind is not EventKind.CALL or event.state is not EventState.COLLECTING:
        raise EventRuleViolation(NEEDS_WHILE_OPEN, code="responses_closed")
    if guest.is_registered_guest:
        raise EventRuleViolation(THEIR_OWN_NEEDS, code="own_needs")
    if inviter_id is None or actor.id != inviter_id:
        raise EventRuleViolation(NOT_THE_INVITER, code="not_inviter")


def can_answer_for(guest: Member, actor: Member, inviter_id: int | None) -> bool:
    """Who answers for an unregistered guest: whoever invited them, or an admin."""
    return (
        guest.is_guest
        and not guest.is_registered_guest
        and actor.is_member
        and (actor.id == inviter_id or actor.is_admin)
    )


@dataclass(frozen=True, slots=True)
class GuestInput:
    """A new guest, as an inviting member or an admin types them."""

    display_name: str
    dietary_needs: frozenset[int] = frozenset()


def check_guest_input(data: GuestInput, *, dietary_tag_ids: Iterable[int]) -> GuestInput:
    """Raises InvalidMemberInput for a name that can't be stored or needs that aren't dietary tags."""
    name = normalize_display_name(data.display_name)
    check_dietary_needs(data.dietary_needs, dietary_tag_ids=dietary_tag_ids)
    return GuestInput(name, data.dietary_needs)


TOO_MANY_NEEDS = f"Pick up to {MAX_GUEST_DIETARY_NEEDS} dietary needs."
NOT_DIETARY_TAGS = "Dietary needs must be dietary tags. Reload the page and try again."


def check_dietary_needs(needs: frozenset[int], *, dietary_tag_ids: Iterable[int]) -> frozenset[int]:
    if len(needs) > MAX_GUEST_DIETARY_NEEDS:
        raise InvalidMemberInput(TOO_MANY_NEEDS)
    if not needs <= set(dietary_tag_ids):
        raise InvalidMemberInput(NOT_DIETARY_TAGS)
    return needs
