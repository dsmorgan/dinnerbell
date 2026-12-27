# SPDX-License-Identifier: AGPL-3.0-or-later
"""Sign in with a code (FR-53, ADR 0010, spec 6.15).

``dinnerbell admin code EMAIL``, on the host, makes one for an admin (#503). An admin makes a
code for any active member, admins included, or active guest (#437), on Admin > Members; a
signed-in member makes one for themselves on Preferences. Guests never make their
own. A new code replaces the member's old one, whoever made it. Deactivated members and removed
guests never get one, and a change of role deletes it (``services.members``,
``services.guests``), so a code only ever signs in the role it was made for. The code is shown once and
stored only as a keyed hash (HMAC-SHA256 with a key derived from ``DINNERBELL_SECRET_KEY`` for
this purpose alone), so a copy of the database without the secret key can't test guesses at
it. It never reaches a log, an audit row, or a URL. Signing a member out everywhere, or
deactivating them, deletes their code.

Redeeming has two steps on ``/auth/code``. ``peek`` finds whose code it is without using it, so
the page can say "You're signing in as NAME". ``redeem`` uses it in one conditional UPDATE, so
two taps can't both win, checks the member again, and opens an ordinary session through
``services.auth.open_session``, the same path Sign in with Slack takes. Every failure looks the
same to the person typing: wrong, expired, used, or a deactivated member's or removed guest's.
A guest's session is an ordinary session, limited by ``GuestOrMember`` like a Slack-signed-in
guest's. A guest's first code sign-in also records ``signed_in_with_code_at``, so they earn badges
from then on, and awards the badges their counts already reach, quietly (#440).

Everything here answers NotFound while Admin's **Web app** switch is off.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from dinnerbell.db.engine import write_transaction
from dinnerbell.db.repositories import HouseholdRepository, MemberRepository
from dinnerbell.db.sign_in_codes import SignInCodeRepository
from dinnerbell.domain.members import Member, MemberRuleViolation, MemberStatus, normalize_email
from dinnerbell.domain.sessions import device_label
from dinnerbell.domain.sign_in_codes import ALPHABET, CODE_LENGTH, CODE_LIFETIME, display_code, normalize_code
from dinnerbell.services import contributions
from dinnerbell.services.auth import open_session
from dinnerbell.services.common import audit, require_admin, require_member
from dinnerbell.services.errors import NotFound
from dinnerbell.services.household import current_household
from dinnerbell.services.web_app import SWITCHED_OFF, require_web_app, web_app_enabled

log = logging.getLogger(__name__)

ADMINS_ONLY = "Only the household admin can make a sign-in code for someone else."
REACTIVATE_FIRST = "Reactivate them first. A deactivated member can't sign in."
ADD_BACK_FIRST = "Add them back first. A removed guest can't sign in."


GUEST_CODE = "guest:"
"""What a guest's code is hashed after (#437), so the hash itself says whether it was made for a
guest or a member."""


def hash_code(key: bytes, code: str, *, guest: bool = False) -> str:
    """The HMAC-SHA256 hex digest the database keeps in place of a normalized code. ``key`` is
    the install's sign-in code key (``derive_key(secret, "sign-in-code")``, made where the app
    is put together): without it, a hash in a database copy can't be checked against a guess,
    so the 49 bits of a code can't be searched offline.

    A guest's code is hashed with ``GUEST_CODE`` before it (#437). Changing someone's role
    deletes their code, and this backs that up: a guest's code never signs in a member, nor a
    member's a guest, whatever path changed the role."""
    return hmac.new(key, (GUEST_CODE + code if guest else code).encode(), hashlib.sha256).hexdigest()


def new_code() -> str:
    """A random code from ``secrets``: about 49 bits, for a code that lasts 15 minutes and
    sits behind the per-address limit."""
    return "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))


@dataclass(frozen=True, slots=True)
class IssuedCode:
    """A new code, to show once. ``code`` is in its display form, such as ``K7M2Q-9XRTD``."""

    member: Member
    code: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class CodeSignIn:
    member: Member
    token: str


async def create_my_code(db: AsyncSession, actor: Member, *, key: bytes, now: datetime) -> IssuedCode:
    """A signed-in member's own code, on Preferences."""
    require_member(actor)
    await require_web_app(db, actor.household_id)
    return await _issue(db, actor, actor, key=key, now=now)


async def create_member_code(
    db: AsyncSession, actor: Member, member_id: int, *, key: bytes, now: datetime
) -> IssuedCode:
    """An admin's code for any active member, admins and themselves included, or active guest
    (#437). Refused for a deactivated member or a removed guest."""
    require_admin(actor, ADMINS_ONLY)
    await require_web_app(db, actor.household_id)
    member = await MemberRepository(db).get(actor.household_id, member_id)
    if member is None:
        raise NotFound("No such member.")
    if not member.active:
        raise MemberRuleViolation(ADD_BACK_FIRST if member.is_guest else REACTIVATE_FIRST)
    return await _issue(db, actor, member, key=key, now=now)


NO_SUCH_ADMIN = "No active admin has that email."
WEB_APP_OFF = "The web app is off, so codes don't work. Sign in with your provider instead."


async def create_admin_code(db: AsyncSession, email: str, *, key: bytes, now: datetime) -> IssuedCode:
    """``dinnerbell admin code EMAIL`` (#503): a code for the active admin with ``email``, made on
    the host, with nobody signed in. It's how the first admin signs in without a provider, and
    the way back in for one who's locked out. Whoever runs it has a shell on the host, which
    owns the database anyway (as ``services.admin_add``). Only for admins: they make everyone
    else's. Audited with no actor."""
    clean = normalize_email(email)
    household = await current_household(db)
    member = await MemberRepository(db).by_email(household.id, clean)
    if member is None or not member.active or not member.is_admin:
        raise NotFound(NO_SUCH_ADMIN)
    if not await web_app_enabled(db, household.id):
        raise MemberRuleViolation(WEB_APP_OFF)
    return await _issue(db, None, member, key=key, now=now)


async def nobody_signed_in(db: AsyncSession, household_id: int) -> bool:
    """Whether no active admin has signed in yet, by any path."""
    members = await MemberRepository(db).list(household_id)
    return not any(m.is_admin and m.status is MemberStatus.ACTIVE for m in members)


async def _issue(db: AsyncSession, actor: Member | None, member: Member, *, key: bytes, now: datetime) -> IssuedCode:
    code = new_code()
    expires_at = now + CODE_LIFETIME
    async with write_transaction(db):
        await SignInCodeRepository(db).replace(
            member=member,
            code_hash=hash_code(key, code, guest=member.is_guest),
            created_by=actor,
            now=now,
            expires_at=expires_at,
        )
        # SEC-9, and never the code or its hash.
        payload = {"expires_at": expires_at.isoformat()}
        await audit(db, member.household_id, actor, "member.sign_in_code_created", f"member:{member.id}", payload, now)
        await db.commit()
    log.info("sign-in code created", extra={"member_id": member.id, "actor_id": actor.id if actor else None})
    return IssuedCode(member=member, code=display_code(code), expires_at=expires_at)


async def _household_id(db: AsyncSession) -> int:
    """The install's household, as ``services.web_app.web_app_enabled_for`` reads it for a
    visitor with no session, once its switch is checked."""
    household = await HouseholdRepository(db).first()
    if household is None:
        raise NotFound(SWITCHED_OFF)
    await require_web_app(db, household.id)
    return household.id


async def peek(db: AsyncSession, typed: str, *, key: bytes, now: datetime) -> Member | None:
    """Step 1: whose code ``typed`` is, without using it. None for every kind of failure."""
    household_id = await _household_id(db)
    code = normalize_code(typed)
    if code is None:
        return None
    codes = SignInCodeRepository(db)
    for guest in (False, True):
        stored = await codes.usable(household_id, hash_code(key, code, guest=guest), now)
        if stored is not None:
            break
    await db.rollback()  # reads only; end the read transaction
    if stored is None:
        return None
    if _refused(stored.member, guest=guest):
        return None
    return stored.member


def _refused(member: Member, *, guest: bool) -> bool:
    """Whether a code made for a guest (``guest``) or a member can't sign ``member`` in now:
    they're gone, deactivated or removed, or their role changed since (#437). Logs why, with
    the member's ID only."""
    if not member.active:
        reason = "not active"
    elif member.is_guest != guest:
        reason = "role changed"
    else:
        return False
    log.info("sign-in code refused", extra={"member_id": member.id, "reason": reason})
    return True


async def redeem(
    db: AsyncSession, typed: str, *, key: bytes, now: datetime, replaces_token: str | None, user_agent: str | None
) -> CodeSignIn | None:
    """Step 2, **Continue**: use the code and sign the device in. None for every kind of
    failure. A code whose member was deactivated or removed since is used up all the same. A
    guest's first one catches up their badges (#440)."""
    household_id = await _household_id(db)
    code = normalize_code(typed)
    if code is None:
        return None
    async with write_transaction(db):
        codes = SignInCodeRepository(db)
        for guest in (False, True):
            used = await codes.use(household_id, hash_code(key, code, guest=guest), now)
            if used is not None:
                break
        if used is None:
            return None
        _code_id, member_id = used
        member = await MemberRepository(db).get(household_id, member_id)
        if member is None or _refused(member, guest=guest):
            await db.commit()  # used up all the same
            return None
        token = await open_session(db, member, now=now, replaces_token=replaces_token, user_agent=user_agent)
        # Signed in, though never linked to an OIDC subject: Admin > Members shows them active.
        changes: dict[str, datetime] = {"code_signed_in_at": now}
        first = member.is_guest and member.signed_in_with_code_at is None
        if first:
            changes["signed_in_with_code_at"] = now  # a guest earns badges from now on (#440)
        member = await MemberRepository(db).update(household_id, member.id, now, **changes)
        if first:
            # The badges their counts reached while they earned none, quietly, as linking a
            # guest to Slack does (#201).
            await contributions.catch_up(db, member, now=now)
        payload = {"device": device_label(user_agent)}
        await audit(db, household_id, member, "member.signed_in_with_code", f"member:{member.id}", payload, now)
        await db.commit()
    log.info("member signed in with a code", extra={"member_id": member.id})
    return CodeSignIn(member=member, token=token)


# Wrong codes across every address --------------------------------------------------------------

ALARM_THRESHOLD = 200
ALARM_WINDOW = timedelta(hours=1)


class WrongCodes:
    """Wrong codes from every address in the last hour, in one-minute buckets (spec 6.15).
    Past ``threshold`` of them, Dinnerbell logs a warning, once, and Admin > Web app says
    someone may be guessing. Nothing slows down or locks out: the per-address limit on every
    ``/auth/`` route already makes guessing a 49-bit code that lasts 15 minutes hopeless, and a
    wait or a refusal shared by every address would let one person lock out the rest.

    It lives in memory, one per process, like the per-address limit in ``web.ratelimit``:
    Dinnerbell runs one process, so memory sees every attempt, and a restart only forgets an
    alarm. Writing each wrong code to the database would let anyone with a script make SQLite
    write as fast as they can post. Sixty buckets at most, so memory is bounded."""

    def __init__(self, threshold: int = ALARM_THRESHOLD) -> None:
        self.threshold = threshold
        self._buckets: deque[tuple[datetime, int]] = deque()

    def _prune(self, now: datetime) -> None:
        while self._buckets and now - self._buckets[0][0] >= ALARM_WINDOW:
            self._buckets.popleft()

    def failures(self, now: datetime) -> int:
        """Wrong codes in the last hour, from every address."""
        self._prune(now)
        return sum(count for _, count in self._buckets)

    def alarming(self, now: datetime) -> bool:
        """Whether there were over ``threshold`` in the last hour, for Admin > Web app."""
        return self.failures(now) > self.threshold

    def failed(self, now: datetime) -> None:
        """Count one wrong code."""
        was_alarming = self.alarming(now)
        minute = now.replace(second=0, microsecond=0)
        if self._buckets and self._buckets[-1][0] == minute:
            self._buckets[-1] = (minute, self._buckets[-1][1] + 1)
        else:
            self._buckets.append((minute, 1))
        if not was_alarming and self.alarming(now):
            log.warning(
                "over %d wrong sign-in codes in an hour",
                self.threshold,
                extra={"failures": self.failures(now)},
            )
