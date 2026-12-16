# SPDX-License-Identifier: AGPL-3.0-or-later
"""A guest's own page (#38 rule 4): their dietary needs, the one thing about themselves a guest
changes that matters to anyone else. Members set preferences instead, on the Preferences page.
While the web app is on, the page also has **Turn on notifications** for the device and the
guest's **Devices**, each with **Sign out** (#437).

``/me/fun`` turns fun mode (#153) on or off for whoever is signed in, member or guest: the
form is on this page for a guest and on Preferences for a member. ``/me/fun/seen`` is fun.js
saying the den has flipped for their badges, so it won't again on any device. ``/me/color-mode``
sets light, dark, or auto (#231) for whoever is signed in, from the same two pages."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Form, Path, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from dinnerbell.domain.events import EventRuleViolation
from dinnerbell.domain.guests import NOT_DIETARY_TAGS, TOO_MANY_NEEDS
from dinnerbell.domain.members import ColorMode, InvalidMemberInput, Member
from dinnerbell.services import activity, devices, guests, web_app
from dinnerbell.services.appearance import set_my_color_mode
from dinnerbell.services.fun import saw_badges, set_my_fun_mode
from dinnerbell.services.taps import Tap, TapResult
from dinnerbell.web import autosave
from dinnerbell.web.auth import Context, Database, GuestCSRFChecked, GuestOrMember, Principal, clear_cookie_header
from dinnerbell.web.autosave import Changed, PageId, TapNumber
from dinnerbell.web.context import AppContext
from dinnerbell.web.forms import choice, parse_id
from dinnerbell.web.render import is_htmx, render

router = APIRouter()
Needs = Annotated[list[str] | None, Form()]
FUN_CHOICES = {"on": True, "off": False}
PublicId = Annotated[str, Path(max_length=devices.MAX_PUBLIC_ID_LENGTH, pattern=r"^[A-Za-z0-9_-]+$")]


async def settings_page(
    db: AsyncSession, principal: Principal, context: AppContext, *, mine: frozenset[int]
) -> dict[str, Any]:
    """What ``me.html`` needs, for the page and for its refusal to save needs: the dietary tags,
    the needs on now, and their devices (#437) while the web app is on, as a member's are on
    Preferences."""
    tags = await guests.dietary_tags(db, principal.member)
    signed_in = None
    if await web_app.web_app_enabled(db, principal.household.id):
        signed_in = await devices.my_devices(db, principal.member, principal.session_hash, now=context.clock())
    return {"tags": tags, "mine": mine, "devices": signed_in}


@router.get("/me")
async def my_needs(
    request: Request, principal: GuestOrMember, context: Context, db: Database, saved: str | None = None
) -> Response:
    if not principal.member.is_guest:
        return RedirectResponse("/preferences", status_code=303)
    page = await settings_page(db, principal, context, mine=principal.member.dietary_needs)
    page.update(
        saved=saved == "1", fun_saved=saved == "fun", color_saved=saved == "color", devices_notice=saved == "signed_out"
    )
    return await render(request, "me.html", page)


@router.post("/me/devices/{public_id}/sign-out")
async def sign_out_my_device(
    principal: GuestCSRFChecked, context: Context, db: Database, public_id: PublicId
) -> Response:
    """End one of a guest's sessions (#437). Ending this device's own signs it out here and now.
    A member's devices are on Preferences, so a member is sent there."""
    if not principal.member.is_guest:
        return RedirectResponse("/preferences#devices", status_code=303)
    current = await devices.sign_out_device(db, principal.member, public_id, principal.session_hash)
    if current:
        response = RedirectResponse("/", status_code=303)
        response.headers.append("Set-Cookie", clear_cookie_header(context.cookies.session, context.settings))
        return response
    return RedirectResponse("/me?saved=signed_out#devices", status_code=303)


async def change_need(
    request: Request,
    principal: Principal,
    context: AppContext,
    db: AsyncSession,
    changed: str,
    needs: list[str] | None,
    member: Member,
    tapped: tuple[str, int],
) -> Response:
    """One dietary need of ``member``, saved as it's tapped (``web.autosave``): on if ``needs`` has
    ``changed``. Their own, or, from the admin's route, another member's (#181). ``tapped`` is the
    page's ID and the tap's number there, or ``("", 0)`` from a page that sends neither."""
    actor, tag_id, on = principal.member, parse_id(changed), changed in (needs or [])
    names = {t.id: t.name for t in await guests.dietary_tags(db, actor)}
    page_id, number = tapped
    if tag_id is None or bool(page_id) != bool(number):
        return Response("Reload the page and try again.", status_code=400)
    tap = Tap(context.need_taps, page_id, number) if page_id else None
    now = context.clock()
    try:
        if member.id == actor.id:
            updated, result = await guests.change_my_need(db, actor, tag_id, on, tap=tap, now=now)
        else:
            updated, result = await guests.change_member_need(db, actor, member.id, tag_id, on, tap=tap, now=now)
    except (InvalidMemberInput, EventRuleViolation) as exc:
        activity.refused(exc, str(exc), actor, path=request.url.path)
        named = [names[tag_id]] if tag_id in names else []
        voting = guests.needs_wait_for_vote(actor, member, adding=named if on else [], removing=[] if on else named)
        return autosave.refused(autosave.needs_checked(member), exc, TOO_MANY_NEEDS, NOT_DIETARY_TAGS, voting)
    # Nothing to undo when it was so already, as when someone else did it on another page. A need
    # whose tag is gone has no name to say, and can't come back.
    if result is TapResult.CHANGED_SINCE:
        return autosave.saved(autosave.needs_checked(updated), autosave.CHANGED_SINCE)
    if result is not TapResult.CHANGED or tag_id not in names:
        return autosave.saved(autosave.needs_checked(updated))
    return autosave.saved(autosave.needs_checked(updated), autosave.need_text(names[tag_id], on), undo=True)


@router.post("/me")
async def save_my_needs(
    request: Request,
    principal: GuestCSRFChecked,
    context: Context,
    db: Database,
    needs: Needs = None,
    changed: Changed = "",
    page: PageId = "",
    tap: TapNumber = 0,
) -> Response:
    if changed:
        return await change_need(request, principal, context, db, changed, needs, principal.member, (page, tap))
    chosen = frozenset(i for v in needs or [] if (i := parse_id(v)) is not None)
    try:
        await guests.set_my_needs(db, principal.member, chosen, now=context.clock())
    except (InvalidMemberInput, EventRuleViolation) as exc:
        activity.refused(exc, str(exc), principal.member, path=request.url.path)
        values = await settings_page(db, principal, context, mine=chosen)
        values["error"] = str(exc)
        return await render(request, "me.html", values, status_code=400)
    if not principal.member.is_guest:  # a member's form is on Preferences
        return RedirectResponse("/preferences?notice=settings", status_code=303)
    return RedirectResponse("/me?saved=1", status_code=303)


@router.post("/me/fun")
async def save_my_fun_mode(
    request: Request,
    principal: GuestCSRFChecked,
    context: Context,
    db: Database,
    fun: Annotated[str, Form(max_length=3)] = "off",
) -> Response:
    """Fun mode on or off for the signed-in person (#153), from Preferences or a guest's page.
    The form's checkbox sends ``on`` when checked and nothing when not, which means off."""
    on = FUN_CHOICES.get(fun)
    if on is None:
        message = "Not a fun mode setting."
        return await render(request, "error.html", {"title": "Not saved", "message": message}, status_code=400)
    await set_my_fun_mode(db, principal.member, on, now=context.clock())
    if is_htmx(request):
        return autosave.saved(autosave.fun_checked(on), autosave.NEXT_PAGE)
    # Back to the card, which says it saved.
    if principal.member.is_guest:
        return RedirectResponse("/me?saved=fun#fun-mode", status_code=303)
    return RedirectResponse("/preferences?notice=fun#fun-mode", status_code=303)


@router.post("/me/color-mode")
async def save_my_color_mode(
    request: Request,
    principal: GuestCSRFChecked,
    context: Context,
    db: Database,
    mode: Annotated[str, Form(max_length=5)] = "",
) -> Response:
    """Light, dark, or auto for the signed-in person (#231), from Preferences or a guest's page."""
    chosen = choice(ColorMode, mode)
    if chosen is None:
        message = "Not a light, dark, or auto setting."
        return await render(request, "error.html", {"title": "Not saved", "message": message}, status_code=400)
    await set_my_color_mode(db, principal.member, chosen, now=context.clock())
    if is_htmx(request):
        return autosave.saved([f"mode={chosen.value}"])
    # Back to the card, which says it saved.
    if principal.member.is_guest:
        return RedirectResponse("/me?saved=color#color-mode", status_code=303)
    return RedirectResponse("/preferences?notice=color#color-mode", status_code=303)


@router.post("/me/fun/seen")
async def saw_my_badges(
    principal: GuestCSRFChecked, context: Context, db: Database, award: Annotated[str, Form(max_length=20)] = ""
) -> Response:
    """The den flipped for the signed-in person's badges up to ``award``, one of their own (#153).
    fun.js posts it, with the CSRF header; anything else changes nothing."""
    award_id = parse_id(award)
    if award_id is not None:
        await saw_badges(db, principal.member, award_id, now=context.clock())
    return Response(status_code=204)
