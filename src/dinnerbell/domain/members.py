# SPDX-License-Identifier: AGPL-3.0-or-later
"""Members, guests, roles, and the rules that protect the household from locking itself out.

A guest (#38) is a ``member`` row with the role ``guest``: someone who eats with the household
when a member invites them. Registered guests have a Slack user; unregistered ones don't, and
the member who invites them answers for them. Guests have no email unless an admin gives one
when promoting them. ``domain.guests`` says what a guest may do.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # ``domain.away`` reads ``domain.events``, which reads this module
    from dinnerbell.domain.away import Away

MAX_EMAIL_LENGTH = 254
MAX_DISPLAY_NAME_LENGTH = 80
# Dots split the domain into labels that can't contain dots, so there's one way to match any
# address and the match takes linear time (CodeQL py/polynomial-redos).
_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s.]+(?:\.[^@\s.]+)+$")


class Role(StrEnum):
    ADMIN = "admin"
    MEMBER = "member"
    GUEST = "guest"


class ColorMode(StrEnum):
    """Light or dark on the web (#231): ``AUTO`` follows the device, the other two hold."""

    AUTO = "auto"
    LIGHT = "light"
    DARK = "dark"


class NotifyVia(StrEnum):
    """Where a member gets what Dinnerbell sends them while the household's web app is on
    (FR-53, spec 6.15): Slack, pushes from the web app, or both. ``Member.delivery`` is the one
    that counts."""

    SLACK = "slack"
    WEB = "web"
    BOTH = "both"


NOTIFY_VIA_LABELS = {NotifyVia.SLACK: "Slack", NotifyVia.WEB: "Web app", NotifyVia.BOTH: "Both"}
SLACK_LESS_CHOICE = "Without a Slack account, Dinnerbell can reach you only in the web app."


class MemberStatus(StrEnum):
    INVITED = "invited"
    ACTIVE = "active"
    DEACTIVATED = "deactivated"


class InvalidMemberInput(ValueError):
    """Input that can never be valid, such as a malformed email address."""


class MemberRuleViolation(Exception):
    """An action the rules forbid. The message is written for the person who tried it."""


@dataclass(frozen=True, slots=True)
class Capabilities:
    can_cook: bool = False
    can_pickup: bool = False
    can_order: bool = False


@dataclass(frozen=True, slots=True)
class Member:
    id: int
    household_id: int
    display_name: str
    email: str | None
    """None only for a guest, who signs in with Slack if at all."""
    role: Role
    capabilities: Capabilities
    active: bool
    oidc_subject: str | None = None
    slack_user_id: str | None = None
    slack_off: bool = False
    """The install doesn't use Slack (#503), so ``slack_user_id``, if any, is only kept for later.
    Read ``on_slack`` to know whether Slack reaches them. Not stored: ``db.repositories`` sets it."""
    slack_link_locked: bool = False
    """The admin set or cleared ``slack_user_id`` by hand; nothing automatic changes it."""
    mute_dm_reminders: bool = False
    feedback_reminder: bool = False
    dietary_needs: frozenset[int] = frozenset()
    """A guest's dietary tags: hard constraints whenever they're in or maybe, as a member's
    guests' needs are (spec 5.5)."""
    join_refused: bool = False
    """An admin removed this guest: they can't join from the channel again (#38)."""
    slack_email: str | None = None
    """A joined guest's Slack email (#38): never used to sign in."""
    slack_guest_account: bool = False
    """The guest joined with a Slack guest account, not as a full member of the workspace."""
    fun_mode: bool = True
    """Dinnerbone's Den and its celebrations on the web (#153). Off, the pages load none of it."""
    fun_seen_award: int = 0
    """The newest badge award whose backflip the den has shown them (#153): later ones flip once."""
    color_mode: ColorMode = ColorMode.AUTO
    """Light or dark on the web (#231). Auto, the default, follows their device."""
    notify_via: NotifyVia | None = None
    """What they chose on Preferences while the web app was on (spec 6.15), or None if they
    never chose. ``delivery`` is what counts: a member without a Slack user gets the web app
    whatever is stored here, and gets this back once they're linked."""
    away: Away | None = None
    """Their away window (#196), as stored: it may have ended already. ``away_now`` is the one
    that counts."""
    code_signed_in_at: datetime | None = None
    """When they last signed in with a one-time code (spec 6.15), or None if they never have.
    It never links an OIDC subject: a member without Slack signs in only this way, and can still
    link Slack later by signing in with it."""
    signed_in_with_code_at: datetime | None = None
    """When a guest first signed in with a code (#440), or None if they never have: from then on
    they earn badges (``earns_badges``). Nothing clears it."""

    def away_now(self, today: date) -> Away | None:
        """Their away window, while it's upcoming or under way on ``today`` (FR-63)."""
        return self.away if self.away is not None and self.away.current(today) else None

    def away_on(self, day: date) -> bool:
        """Whether their window covers ``day``, so that day's calls answer them Out (FR-63)."""
        return self.away is not None and self.away.covers(day)

    @property
    def on_slack(self) -> bool:
        """Whether Slack reaches them: they're linked to a Slack user, and the install uses Slack."""
        return self.slack_user_id is not None and not self.slack_off

    @property
    def delivery(self) -> NotifyVia:
        """Where they get notifications while the web app is on (spec 6.15). A member with a
        Slack user gets their choice, Both until they make one, so Slack keeps reaching them and
        a device they turn notifications on for gets pushes too. A member without one gets the
        web app, the only choice they have, so linking them to Slack later moves them to Both
        unless they chose otherwise while linked before. A guest has no choice (#437): one with
        Slack is on Both, so Slack still reaches them and a device they turn notifications on for
        gets pushes, and one without is on the web app. ``domain.push`` limits a guest's pushes
        to the calls they're invited to. On an install without Slack, everyone gets the web app,
        and a choice they made before is kept for when Slack is back (#503)."""
        if self.is_guest:
            return NotifyVia.BOTH if self.on_slack else NotifyVia.WEB
        if not self.on_slack:
            return NotifyVia.WEB
        return self.notify_via or NotifyVia.BOTH

    @property
    def is_admin(self) -> bool:
        return self.role is Role.ADMIN

    @property
    def is_guest(self) -> bool:
        return self.role is Role.GUEST

    @property
    def is_member(self) -> bool:
        """An active member or admin of the household: not a guest, not deactivated."""
        return self.active and not self.is_guest

    @property
    def is_registered_guest(self) -> bool:
        """A guest with a Slack user, who taps their own buttons and gets their own messages."""
        return self.is_guest and self.on_slack

    @property
    def earns_badges(self) -> bool:
        """Every member and admin, and a guest who is linked to Slack or has ever signed in with
        a code (#201, #440): someone who can see their badges. A guest who has done neither
        earns none, though their contributions still count; the badges those reach are awarded,
        quietly, once they're linked or first sign in with a code. A guest who signed in with a
        code keeps earning after they sign out or are unlinked from Slack."""
        return not self.is_guest or self.slack_user_id is not None or self.signed_in_with_code_at is not None

    @property
    def is_linked(self) -> bool:
        return self.oidc_subject is not None

    @property
    def code_only(self) -> bool:
        """Active only through sign-in codes (spec 6.15): signed in, but never linked to an OIDC
        subject, so their email can still change and a Slack account with it can claim them."""
        return self.active and not self.is_linked and self.code_signed_in_at is not None

    @property
    def status(self) -> MemberStatus:
        if not self.active:
            return MemberStatus.DEACTIVATED
        # A member who has signed in with a code is as active as one who signed in with Slack.
        signed_in = self.is_linked or self.code_signed_in_at is not None
        return MemberStatus.ACTIVE if signed_in else MemberStatus.INVITED


def _has_control_characters(value: str) -> bool:
    return any(unicodedata.category(char).startswith("C") for char in value)


def normalize_email(value: str) -> str:
    """Return the canonical, lowercase form of an email address or raise InvalidMemberInput."""
    email = value.strip().lower()
    if not email or len(email) > MAX_EMAIL_LENGTH or _has_control_characters(email):
        raise InvalidMemberInput("Enter a valid email address.")
    if not _EMAIL_PATTERN.match(email):
        raise InvalidMemberInput("Enter a valid email address.")
    return email


def normalize_display_name(value: str) -> str:
    name = " ".join(value.split())
    if not name:
        raise InvalidMemberInput("Enter a display name.")
    if len(name) > MAX_DISPLAY_NAME_LENGTH:
        raise InvalidMemberInput(f"Display names are at most {MAX_DISPLAY_NAME_LENGTH} characters.")
    if _has_control_characters(name):
        raise InvalidMemberInput("Display names can't contain control characters.")
    return name


SLACK_USER_ID_PATTERN = re.compile(r"^[UW][A-Z0-9]{2,31}$")


def normalize_slack_user_id(value: str) -> str | None:
    """A Slack user ID such as U0123ABCD (W for Enterprise Grid), or None for a blank value."""
    text = value.strip().upper()
    if not text:
        return None
    if not SLACK_USER_ID_PATTERN.match(text):
        raise InvalidMemberInput(
            "Enter a Slack member ID: it starts with U and has only letters and digits. "
            "In Slack, open the person's profile, select the three dots, then Copy member ID."
        )
    return text


def default_display_name(email: str) -> str:
    """A starting display name for a bootstrapped admin: the email's local part."""
    local = email.split("@", 1)[0]
    return normalize_display_name(local[:MAX_DISPLAY_NAME_LENGTH] or "Admin")


def _other_active_admins(target: Member, members: list[Member]) -> int:
    return sum(1 for m in members if m.active and m.is_admin and m.id != target.id)


def check_deactivation(actor: Member, target: Member, members: list[Member]) -> None:
    """Raise MemberRuleViolation if ``actor`` may not deactivate ``target``."""
    if actor.id == target.id:
        raise MemberRuleViolation("You can't deactivate yourself. Ask another admin.")
    if target.is_admin and target.active and _other_active_admins(target, members) == 0:
        raise MemberRuleViolation("You can't deactivate the last active admin.")


def check_role_change(actor: Member, target: Member, new_role: Role, members: list[Member]) -> None:
    """Raise MemberRuleViolation if ``actor`` may not give ``target`` the role ``new_role``."""
    if new_role is target.role:
        return
    if actor.id == target.id:
        raise MemberRuleViolation("You can't change your own role. Ask another admin.")
    if target.is_admin and target.active and _other_active_admins(target, members) == 0:
        raise MemberRuleViolation("You can't remove the last active admin.")


def check_email_change(target: Member, new_email: str | None) -> None:
    if new_email != target.email and target.is_linked:
        raise MemberRuleViolation(
            "This member has already signed in, so their email can't change. "
            "Their sign-in is tied to their account, not their email."
        )


def notify_choices(member: Member) -> tuple[NotifyVia, ...]:
    """What ``member`` may choose on Preferences while the web app is on (spec 6.15): all three
    with a Slack user, only the web app without one, and nothing for a guest."""
    if member.is_guest:
        return ()
    if not member.on_slack:
        return (NotifyVia.WEB,)
    return (NotifyVia.SLACK, NotifyVia.WEB, NotifyVia.BOTH)


def check_notify_via(member: Member, choice: NotifyVia) -> None:
    """Raise MemberRuleViolation unless ``member`` may choose ``choice``."""
    if member.is_guest:
        raise MemberRuleViolation("Guests don't choose where Dinnerbell reaches them.")
    if choice not in notify_choices(member):
        raise MemberRuleViolation(SLACK_LESS_CHOICE)
