# SPDX-License-Identifier: AGPL-3.0-or-later
"""Member-facing pages."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Request
from starlette.responses import Response

from dinnerbell.config import is_test_instance
from dinnerbell.domain import labels
from dinnerbell.domain.fun import fit_step
from dinnerbell.services import catalog, event_views, feedback, fun, offers, push
from dinnerbell.services.event_views import EventView, TodayView
from dinnerbell.services.web_app import web_app_enabled
from dinnerbell.web.auth import Context, Database, MaybePrincipal, Principal
from dinnerbell.web.forms import parse_id
from dinnerbell.web.render import render

router = APIRouter()


FEEDBACK_NOTICES = {
    "feedback": labels.FEEDBACK_THANKS,
    "no_feedback": "Got it: no feedback from you on that meal.",
}
"""What saving **How was it?** says on the page it returns to: History, the call's page, or Today
(#489). The address carries only the key."""


async def today_feedback(
    db: Database, principal: Principal, views: Iterable[EventView], now: datetime
) -> dict[str, Any]:
    """What **How was it?** on Today's cards needs (FR-45): ``card_feedback``, the feedback on each
    done call's meal as the viewer may see it, by the meal's ID. Every render of one of Today's
    cards takes it, alone or on the page. Empty for a guest, who gives none (#38)."""
    meals = [v.meal for v in views if v.meal is not None] if principal.member.is_member else []
    if not meals:
        return {"card_feedback": {}}
    today = await event_views.today_for(db, principal.member, now=now)
    return {"card_feedback": await feedback.for_meals(db, principal.member, meals, today=today)}


async def today_page(db: Database, principal: Principal, view: TodayView, now: datetime) -> dict[str, Any]:
    """What every render of Today needs: the calls, and with fun mode on, the den (#153), with
    any badge it hasn't flipped for yet, how wide the greeting reads, and what the cards at the
    top say: whether nothing outside the web pages reaches the viewer (#463: on **Web app** with
    no device's notifications on), and, for a member, whether the catalog is empty (#517)."""
    den = None
    if principal.member.fun_mode:
        den = await fun.den(db, principal.member, principal.household, now=now, with_badge=True)
    return {
        "today": view,
        "from_page": "today",
        "den": den,
        "greeting_fit": fit_step(f"Hi, {principal.member.display_name}"),
        "unreachable": await push.unreachable(db, principal.member),
        "catalog_empty": principal.member.is_member and not await catalog.has_active_items(db, principal.household.id),
        "web_app_off": not await web_app_enabled(db, principal.household.id),
    } | await today_feedback(db, principal, view.events, now)


@router.api_route("/", methods=["GET", "HEAD"])
async def today(
    request: Request,
    principal: MaybePrincipal,
    context: Context,
    db: Database,
    notice: str = "",
    call: str = "",
) -> Response:
    """Today's calls with the roster, proposals, and actions (spec 11), or the sign-in page.
    ``notice`` (a ``FEEDBACK_NOTICES`` key) shows above the card of ``call``, the call whose meal
    it's about, or at the top when Today no longer lists that call, as after midnight (#489)."""
    if principal is None:
        return await render(request, "signin.html")
    any_time = is_test_instance(context.settings.instance_label)  # #60: see routes/events.py
    now = context.clock()
    view = await event_views.today_view(db, principal.member, now=now, any_time=any_time)
    page = await today_page(db, principal, view, now)
    if principal.member.is_guest:  # only the calls they're invited to (#38)
        return await render(request, "today.html", page | {"guest": True})
    form = await offers.offer_form(db, principal.member, now=now)
    said = FEEDBACK_NOTICES.get(notice)
    about = parse_id(call) if said and len(call) <= 20 else None  # as History's: 20 digits is past any row ID
    if about not in {v.event.id for v in view.current}:
        about = None
    return await render(
        request, "today.html", page | {"offer_form": form, "feedback_notice": said, "notice_call": about}
    )
