# SPDX-License-Identifier: AGPL-3.0-or-later
"""Preferences: a member's vetoes, scores, capabilities, reminders, dietary needs, fun mode, and
light, dark, or auto.

``/preferences`` accepts no member ID. Every read and write there is for the signed-in member,
admins included (FR-29).

``/admin/members/{member_id}/preferences`` is the one way to reach someone else's (#181): an
admin opens a member's page from Admin > Members and changes it, with the same template and
forms. Every route there checks for an admin here too, and the services look the member up in
the admin's own household and audit each change. The member isn't messaged, and nothing about
their sign-in or session changes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Form, Path, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from dinnerbell.domain import labels
from dinnerbell.domain.catalog import ItemKind, tags_by_kind
from dinnerbell.domain.events import EventRuleViolation
from dinnerbell.domain.members import (
    NOTIFY_VIA_LABELS,
    SLACK_LESS_CHOICE,
    Capabilities,
    ColorMode,
    InvalidMemberInput,
    Member,
    MemberRuleViolation,
    NotifyVia,
    notify_choices,
)
from dinnerbell.domain.preferences import LEVEL_LABELS, LEVELS, NEUTRAL, InvalidPreference, Stance, TargetType
from dinnerbell.services import activity, away, devices, guests, sign_in_codes, web_app
from dinnerbell.services import preferences as preference_service
from dinnerbell.services.appearance import set_member_color_mode
from dinnerbell.services.assistant.runtime import AssistantConfig, memory_on
from dinnerbell.services.errors import NotFound
from dinnerbell.services.fun import set_member_fun_mode
from dinnerbell.services.variety import household_today
from dinnerbell.web import autosave
from dinnerbell.web.auth import (
    AdminCSRFChecked,
    AdminPrincipal,
    Context,
    CSRFChecked,
    Database,
    Principal,
    SignedIn,
    clear_cookie_header,
)
from dinnerbell.web.autosave import Changed, PageId, TapNumber
from dinnerbell.web.context import AppContext
from dinnerbell.web.forms import BadFormValue, RowId, checked, choice, iso_date, parse_id
from dinnerbell.web.redirects import local_path, local_redirect
from dinnerbell.web.render import is_htmx, render
from dinnerbell.web.routes.guest import change_need

router = APIRouter(prefix="/preferences")
admin_router = APIRouter(prefix="/admin/members/{member_id}/preferences")

Checkbox = Annotated[str | None, Form()]
Needs = Annotated[list[str] | None, Form()]
Day = Annotated[str, Form(max_length=10)]
Via = Annotated[str, Form(max_length=5)]
PublicId = Annotated[str, Path(max_length=devices.MAX_PUBLIC_ID_LENGTH, pattern=r"^[A-Za-z0-9_-]+$")]
CHOOSE_VIA = "Choose Slack, Web app, or Both."
NOTICES = {
    "settings": "Settings saved.",
    "saved": "Preference saved.",
    "away": "Away days saved.",
    "back": labels.AWAY_CLEARED,
}
FUN_CHOICES = {"on": True, "off": False}


def _levels() -> list[tuple[str, str]]:
    return [(level, LEVEL_LABELS[level]) for level in LEVELS]


@dataclass(frozen=True, slots=True)
class Whose:
    """Whose preferences a request reads and writes: the signed-in member's own, or, for an
    admin on Admin > Members, another member's (#181)."""

    principal: Principal
    member: Member
    """The member whose preferences these are."""
    admin: bool
    """True on the admin's routes, where every read and write goes through the ``member_``
    services, which check for an admin and audit each change."""

    @property
    def base(self) -> str:
        """Where the page's forms post, and where they come back to."""
        if self.admin:
            return local_path("/admin/members/{}/preferences", self.member.id)
        return "/preferences"

    async def preferences(self, db: AsyncSession, today: date) -> preference_service.MyPreferences:
        actor = self.principal.member
        if self.admin:
            return await preference_service.member_preferences(db, actor, self.member.id, today=today)
        return await preference_service.my_preferences(db, actor, today=today)

    async def stance(self, db: AsyncSession, target_type: TargetType, target_id: int) -> tuple[str, Stance] | None:
        actor = self.principal.member
        if self.admin:
            return await preference_service.member_stance(db, actor, self.member.id, target_type, target_id)
        return await preference_service.my_stance(db, actor, target_type, target_id)

    async def set_stance(
        self, db: AsyncSession, context: AppContext, target_type: TargetType, target_id: int, stance: Stance
    ) -> str:
        actor, now = self.principal.member, context.clock()
        if self.admin:
            return await preference_service.set_member_preference(
                db, actor, self.member.id, target_type, target_id, stance, now=now
            )
        return await preference_service.set_my_preference(db, actor, target_type, target_id, stance, now=now)

    async def set_away(self, db: AsyncSession, context: AppContext, first: date, last: date) -> None:
        actor, now = self.principal.member, context.clock()
        if self.admin:
            await away.set_member_away(db, actor, self.member.id, first, last, now=now)
        else:
            await away.set_my_away(db, actor, first, last, now=now)

    async def clear_away(self, db: AsyncSession, context: AppContext) -> None:
        actor, now = self.principal.member, context.clock()
        if self.admin:
            await away.clear_member_away(db, actor, self.member.id, now=now)
        else:
            await away.clear_my_away(db, actor, now=now)

    async def set_notify_via(self, db: AsyncSession, context: AppContext, choice: NotifyVia) -> None:
        actor, now = self.principal.member, context.clock()
        if self.admin:
            await web_app.set_member_notify_via(db, actor, self.member.id, choice, now=now)
        else:
            await web_app.set_my_notify_via(db, actor, choice, now=now)

    async def save_settings(
        self, db: AsyncSession, context: AppContext, settings: preference_service.MySettings
    ) -> None:
        actor, now = self.principal.member, context.clock()
        if self.admin:
            await preference_service.update_member_settings(db, actor, self.member.id, settings, now=now)
        else:
            await preference_service.update_my_settings(db, actor, settings, now=now)

    async def change_setting(
        self, db: AsyncSession, context: AppContext, setting: preference_service.Setting, on: bool
    ) -> Member:
        actor, now = self.principal.member, context.clock()
        if self.admin:
            return await preference_service.change_member_setting(db, actor, self.member.id, setting, on, now=now)
        return await preference_service.change_my_setting(db, actor, setting, on, now=now)


def _own(principal: Principal) -> Whose:
    return Whose(principal, principal.member, admin=False)


async def _theirs(principal: Principal, db: AsyncSession, member_id: int) -> Whose:
    member = await preference_service.member_for_admin(db, principal.member, member_id)
    return Whose(principal, member, admin=True)


async def _page(
    request: Request,
    whose: Whose,
    context: AppContext,
    db: AsyncSession,
    *,
    notice: str = "",
    error: str | None = None,
    status_code: int = 200,
    issued: sign_in_codes.IssuedCode | None = None,
) -> Response:
    principal = whose.principal
    today = household_today(principal.household, context.clock())
    # Devices and the member's own sign-in code (spec 6.15): on their own page, while the web
    # app is on. An admin editing someone signs them out from Admin > Members instead.
    signed_in = None
    if not whose.admin and await web_app.web_app_enabled(db, principal.household.id):
        signed_in = await devices.my_devices(db, principal.member, principal.session_hash, now=context.clock())
    mine = await whose.preferences(db, today)
    base = whose.base
    window = whose.member.away_now(today)
    page = {
        "mine": mine,
        "tag_groups": tags_by_kind(mine.tags),
        "restaurants": [i for i in mine.items if i.kind is ItemKind.RESTAURANT],
        "home_meals": [i for i in mine.items if i.kind is ItemKind.HOME],
        "levels": _levels(),
        "TargetType": TargetType,
        "me": whose.member,
        "editing": whose.member if whose.admin else None,
        "prefs_base": base,
        "needs_action": f"{base}/needs" if whose.admin else "/me",
        "fun_action": f"{base}/fun" if whose.admin else "/me/fun",
        "fun_member": whose.member,
        "color_action": f"{base}/color-mode" if whose.admin else "/me/color-mode",
        "color_member": whose.member,
        "notice": NOTICES.get(notice),
        "fun_saved": notice == "fun",
        "color_saved": notice == "color",
        "notify_action": f"{base}/notify",
        "notify_member": whose.member,
        "notify_choices": [(c.value, NOTIFY_VIA_LABELS[c]) for c in notify_choices(whose.member)],
        "notify_saved": notice == "notify",
        "devices": signed_in,
        "devices_notice": notice == "signed_out",
        "issued": issued,
        "error": error,
        "dietary_tags": await guests.dietary_tags(db, principal.member),
        "memory_on": await memory_on(db, AssistantConfig.from_settings(context.settings), principal.household.id),
        "today": today,
        "away": window,
        "away_line": labels.away_status(window, today) if window else None,
        "away_end": labels.away_end(window, today) if window else None,
    }
    return await render(request, "preferences.html", page, status_code=status_code)


async def _failed_row(
    request: Request, db: AsyncSession, whose: Whose, target_type: TargetType, target_id: int, error: str
) -> Response:
    current = await whose.stance(db, target_type, target_id)
    name, stance = current if current is not None else ("Removed", NEUTRAL)
    row = {
        "target": f"{target_type.value}:{target_id}",
        "name": name,
        "stance": stance,
        "levels": _levels(),
        "error": error,
        "prefs_base": whose.base,
    }
    return await render(request, "_preference_row.html", row)


@dataclass(frozen=True, slots=True)
class _Reminders:
    """The Reminders fields the You form posts: ``reminders_form`` and ``send_reminders`` since
    #322, ``mute_dm_reminders`` before it, and ``feedback_reminder`` in both."""

    reminders_form: str | None
    send_reminders: str | None
    mute_dm_reminders: str | None
    feedback_reminder: str | None


def _settings(
    member: Member,
    can_cook: str | None,
    can_pickup: str | None,
    can_order: str | None,
    reminders: _Reminders,
) -> preference_service.MySettings:
    """The You form's settings for ``member``.

    Since #322 the form posts ``reminders_form``, and **Send me reminders** is stored the other
    way round, as ``mute_dm_reminders``. While it's off, the nested **Remind me "How was it?"**
    is dimmed and keeps the member's stored value, whatever the form posts for it.

    A form without the marker is one drawn before #322, such as a page left open across the
    upgrade. It posts the old **Mute direct-message reminders** box, read as before, so saving
    it never turns reminders off on its own."""
    if not checked(reminders.reminders_form):
        mute, feedback = checked(reminders.mute_dm_reminders), checked(reminders.feedback_reminder)
    elif checked(reminders.send_reminders):
        mute, feedback = False, checked(reminders.feedback_reminder)
    else:
        mute, feedback = True, member.feedback_reminder
    return preference_service.MySettings(
        capabilities=Capabilities(checked(can_cook), checked(can_pickup), checked(can_order)),
        mute_dm_reminders=mute,
        feedback_reminder=feedback,
    )


async def _change_setting(
    request: Request, whose: Whose, context: AppContext, db: AsyncSession, changed: str, form: dict[str, str | None]
) -> Response:
    """One box of the You form, saved as it's tapped (``web.autosave``). The form's other boxes
    aren't read, so a page that shows them as they were never saves them back."""
    setting = choice(preference_service.Setting, changed)
    if setting is None:
        return Response("Reload the page and try again.", status_code=400)
    try:
        member = await whose.change_setting(db, context, setting, checked(form[setting.value]))
    except MemberRuleViolation as exc:
        activity.refused(exc, str(exc), whose.principal.member, path=request.url.path)
        why = preference_service.HOW_WAS_IT_NEEDS_REMINDERS
        return autosave.refused(autosave.settings_checked(whose.member), exc, why)
    return autosave.saved(autosave.settings_checked(member))


async def _save_stance(
    request: Request, whose: Whose, context: AppContext, db: AsyncSession, target: str, level: str
) -> Response:
    """Set one stance. ``target`` reads ``tag:12`` or ``item:7``.

    HTMX gets the row back. When saving fails, it still gets the row, with status 200 so HTMX
    swaps it in, showing the stance that is actually stored and why the new one wasn't saved.
    A failure HTMX can't swap, such as an expired session, shows the page's save-error banner.
    """
    kind, _, raw_id = target.partition(":")
    target_type = choice(TargetType, kind)
    target_id = parse_id(raw_id)
    if target_type is None or target_id is None:
        message = "Reload the page and try again."
        if is_htmx(request):
            return Response(message, status_code=400)
        return await render(request, "error.html", {"title": "Not saved", "message": message}, status_code=400)
    try:
        stance = Stance.parse(level)
        name = await whose.set_stance(db, context, target_type, target_id, stance)
    except InvalidPreference as exc:
        if not is_htmx(request):
            return await render(request, "error.html", {"title": "Not saved", "message": str(exc)}, status_code=400)
        return await _failed_row(request, db, whose, target_type, target_id, f"Not saved. {exc}")
    except NotFound:
        if not is_htmx(request):
            raise
        return await _failed_row(
            request, db, whose, target_type, target_id, "Not saved. It was removed from the catalog; reload the page."
        )
    if is_htmx(request):
        row = {
            "target": target,
            "name": name,
            "stance": stance,
            "levels": _levels(),
            "saved": True,
            "prefs_base": whose.base,
        }
        return await render(request, "_preference_row.html", row)
    if whose.admin:
        return local_redirect(
            "/admin/members/{}/preferences?notice=saved#pref-{}-{}", whose.member.id, target_type, target_id
        )
    return local_redirect("/preferences?notice=saved#pref-{}-{}", target_type, target_id)


async def _save_away(
    request: Request, whose: Whose, context: AppContext, db: AsyncSession, first: str, last: str
) -> Response:
    """Set the window (FR-63), or show the page again with why not."""
    try:
        start = iso_date(first, "Pick the first day away.")
        end = iso_date(last, "Pick the last day away.")
        await whose.set_away(db, context, start, end)
    except (BadFormValue, EventRuleViolation) as exc:
        activity.refused(exc, str(exc), whose.principal.member, path=request.url.path)
        return await _page(request, whose, context, db, error=str(exc), status_code=400)
    if whose.admin:
        return local_redirect("/admin/members/{}/preferences?notice=away#away", whose.member.id)
    return local_redirect("/preferences?notice=away#away")


async def _save_notify_via(request: Request, whose: Whose, context: AppContext, db: AsyncSession, via: str) -> Response:
    """Slack, the web app, or both (spec 6.15). Answers 404 while the switch is off, as the card
    isn't there; a choice the member can't have, such as Slack without a Slack user, is refused."""
    await web_app.require_web_app(db, whose.principal.household.id)
    chosen = choice(NotifyVia, via)
    try:
        if chosen is None:
            raise MemberRuleViolation(CHOOSE_VIA)
        await whose.set_notify_via(db, context, chosen)
    except MemberRuleViolation as exc:
        activity.refused(exc, str(exc), whose.principal.member, path=request.url.path)
        if is_htmx(request):
            return autosave.refused([f"via={whose.member.delivery.value}"], exc, CHOOSE_VIA, SLACK_LESS_CHOICE)
        return await _page(request, whose, context, db, error=str(exc), status_code=400)
    if is_htmx(request):
        return autosave.saved([f"via={chosen.value}"])
    if whose.admin:
        return local_redirect("/admin/members/{}/preferences?notice=notify#notify-via", whose.member.id)
    return local_redirect("/preferences?notice=notify#notify-via")


# The signed-in member's own -------------------------------------------------------------------


@router.get("")
async def preferences_page(
    request: Request, principal: SignedIn, context: Context, db: Database, notice: str = ""
) -> Response:
    return await _page(request, _own(principal), context, db, notice=notice)


@router.post("/settings")
async def save_settings(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    can_cook: Checkbox = None,
    can_pickup: Checkbox = None,
    can_order: Checkbox = None,
    reminders_form: Checkbox = None,
    send_reminders: Checkbox = None,
    mute_dm_reminders: Checkbox = None,
    feedback_reminder: Checkbox = None,
    changed: Changed = "",
) -> Response:
    whose = _own(principal)
    if changed:
        boxes = {
            "can_cook": can_cook,
            "can_pickup": can_pickup,
            "can_order": can_order,
            "send_reminders": send_reminders,
            "feedback_reminder": feedback_reminder,
        }
        return await _change_setting(request, whose, context, db, changed, boxes)
    reminders = _Reminders(reminders_form, send_reminders, mute_dm_reminders, feedback_reminder)
    settings = _settings(whose.member, can_cook, can_pickup, can_order, reminders)
    await whose.save_settings(db, context, settings)
    return RedirectResponse("/preferences?notice=settings", status_code=303)


@router.post("/away")
async def save_away(
    request: Request, principal: CSRFChecked, context: Context, db: Database, first: Day = "", last: Day = ""
) -> Response:
    return await _save_away(request, _own(principal), context, db, first, last)


@router.post("/away/clear")
async def clear_away(principal: CSRFChecked, context: Context, db: Database) -> Response:
    await _own(principal).clear_away(db, context)
    return RedirectResponse("/preferences?notice=back#away", status_code=303)


@router.post("/notify")
async def save_notify_via(
    request: Request, principal: CSRFChecked, context: Context, db: Database, via: Via = ""
) -> Response:
    return await _save_notify_via(request, _own(principal), context, db, via)


@router.post("/sign-in-code")
async def create_sign_in_code(request: Request, principal: CSRFChecked, context: Context, db: Database) -> Response:
    """A code to sign in another device (spec 6.15), shown on this response only, never in a URL."""
    issued = await sign_in_codes.create_my_code(db, principal.member, key=context.code_key, now=context.clock())
    return await _page(request, _own(principal), context, db, issued=issued)


@router.post("/devices/{public_id}/sign-out")
async def sign_out_device(principal: CSRFChecked, context: Context, db: Database, public_id: PublicId) -> Response:
    """End one of the member's sessions. Ending this device's own signs it out here and now."""
    current = await devices.sign_out_device(db, principal.member, public_id, principal.session_hash)
    if current:
        response = RedirectResponse("/", status_code=303)
        response.headers.append("Set-Cookie", clear_cookie_header(context.cookies.session, context.settings))
        return response
    return RedirectResponse("/preferences?notice=signed_out#devices", status_code=303)


@router.post("/stance")
async def save_stance(
    request: Request,
    principal: CSRFChecked,
    context: Context,
    db: Database,
    target: Annotated[str, Form(max_length=40)] = "",
    level: Annotated[str, Form(max_length=8)] = "",
) -> Response:
    return await _save_stance(request, _own(principal), context, db, target, level)


# An admin, for another member (#181) ----------------------------------------------------------


@admin_router.get("")
async def member_preferences_page(
    request: Request, principal: AdminPrincipal, context: Context, db: Database, member_id: RowId, notice: str = ""
) -> Response:
    if member_id == principal.member.id:
        return RedirectResponse("/preferences", status_code=303)
    whose = await _theirs(principal, db, member_id)
    return await _page(request, whose, context, db, notice=notice)


@admin_router.post("/settings")
async def save_member_settings(
    request: Request,
    principal: AdminCSRFChecked,
    context: Context,
    db: Database,
    member_id: RowId,
    can_cook: Checkbox = None,
    can_pickup: Checkbox = None,
    can_order: Checkbox = None,
    reminders_form: Checkbox = None,
    send_reminders: Checkbox = None,
    mute_dm_reminders: Checkbox = None,
    feedback_reminder: Checkbox = None,
    changed: Changed = "",
) -> Response:
    whose = await _theirs(principal, db, member_id)
    if changed:
        boxes = {
            "can_cook": can_cook,
            "can_pickup": can_pickup,
            "can_order": can_order,
            "send_reminders": send_reminders,
            "feedback_reminder": feedback_reminder,
        }
        return await _change_setting(request, whose, context, db, changed, boxes)
    reminders = _Reminders(reminders_form, send_reminders, mute_dm_reminders, feedback_reminder)
    settings = _settings(whose.member, can_cook, can_pickup, can_order, reminders)
    await whose.save_settings(db, context, settings)
    return local_redirect("/admin/members/{}/preferences?notice=settings", whose.member.id)


@admin_router.post("/away")
async def save_member_away(
    request: Request,
    principal: AdminCSRFChecked,
    context: Context,
    db: Database,
    member_id: RowId,
    first: Day = "",
    last: Day = "",
) -> Response:
    whose = await _theirs(principal, db, member_id)
    return await _save_away(request, whose, context, db, first, last)


@admin_router.post("/away/clear")
async def clear_member_away(principal: AdminCSRFChecked, context: Context, db: Database, member_id: RowId) -> Response:
    whose = await _theirs(principal, db, member_id)
    await whose.clear_away(db, context)
    return local_redirect("/admin/members/{}/preferences?notice=back#away", whose.member.id)


@admin_router.post("/stance")
async def save_member_stance(
    request: Request,
    principal: AdminCSRFChecked,
    context: Context,
    db: Database,
    member_id: RowId,
    target: Annotated[str, Form(max_length=40)] = "",
    level: Annotated[str, Form(max_length=8)] = "",
) -> Response:
    whose = await _theirs(principal, db, member_id)
    return await _save_stance(request, whose, context, db, target, level)


@admin_router.post("/notify")
async def save_member_notify_via(
    request: Request, principal: AdminCSRFChecked, context: Context, db: Database, member_id: RowId, via: Via = ""
) -> Response:
    whose = await _theirs(principal, db, member_id)
    return await _save_notify_via(request, whose, context, db, via)


@admin_router.post("/needs")
async def save_member_needs(
    request: Request,
    principal: AdminCSRFChecked,
    context: Context,
    db: Database,
    member_id: RowId,
    needs: Needs = None,
    changed: Changed = "",
    page: PageId = "",
    tap: TapNumber = 0,
) -> Response:
    whose = await _theirs(principal, db, member_id)
    if changed:
        return await change_need(request, principal, context, db, changed, needs, whose.member, (page, tap))
    chosen = frozenset(i for v in needs or [] if (i := parse_id(v)) is not None)
    try:
        await guests.set_member_needs(db, principal.member, whose.member.id, chosen, now=context.clock())
    except (InvalidMemberInput, EventRuleViolation) as exc:
        activity.refused(exc, str(exc), principal.member, path=request.url.path)
        return await _page(request, whose, context, db, error=str(exc), status_code=400)
    return local_redirect("/admin/members/{}/preferences?notice=settings", whose.member.id)


@admin_router.post("/fun")
async def save_member_fun_mode(
    request: Request,
    principal: AdminCSRFChecked,
    context: Context,
    db: Database,
    member_id: RowId,
    fun: Annotated[str, Form(max_length=3)] = "off",
) -> Response:
    """The form's checkbox sends ``on`` when checked and nothing when not, which means off."""
    on = FUN_CHOICES.get(fun)
    if on is None:
        message = "Not a fun mode setting."
        return await render(request, "error.html", {"title": "Not saved", "message": message}, status_code=400)
    whose = await _theirs(principal, db, member_id)
    await set_member_fun_mode(db, principal.member, whose.member.id, on, now=context.clock())
    if is_htmx(request):
        return autosave.saved(autosave.fun_checked(on))
    return local_redirect("/admin/members/{}/preferences?notice=fun#fun-mode", whose.member.id)


@admin_router.post("/color-mode")
async def save_member_color_mode(
    request: Request,
    principal: AdminCSRFChecked,
    context: Context,
    db: Database,
    member_id: RowId,
    mode: Annotated[str, Form(max_length=5)] = "",
) -> Response:
    """The form's radios always send one of ``auto``, ``light``, or ``dark``; anything else is refused."""
    chosen = choice(ColorMode, mode)
    if chosen is None:
        message = "Not a light, dark, or auto setting."
        return await render(request, "error.html", {"title": "Not saved", "message": message}, status_code=400)
    whose = await _theirs(principal, db, member_id)
    await set_member_color_mode(db, principal.member, whose.member.id, chosen, now=context.clock())
    if is_htmx(request):
        return autosave.saved([f"mode={chosen.value}"])
    return local_redirect("/admin/members/{}/preferences?notice=color#color-mode", whose.member.id)
