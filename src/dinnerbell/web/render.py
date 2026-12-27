# SPDX-License-Identifier: AGPL-3.0-or-later
"""Template rendering with the context every page needs."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import Request
from starlette.responses import Response

from dinnerbell.config import is_test_instance
from dinnerbell.domain.fun import Scene, scene
from dinnerbell.domain.members import ColorMode
from dinnerbell.services.assistant.runtime import AssistantConfig, available
from dinnerbell.services.household import current_household
from dinnerbell.services.local_weather import weather_now
from dinnerbell.services.stuck import StuckCall, for_admin
from dinnerbell.services.web_app import web_app_enabled_for
from dinnerbell.web import filters
from dinnerbell.web.context import TEMPLATES, app_context

HTMX_FILE = "htmx-2.0.11.min.js"
FALLBACK_NAME = "Dinnerbell"
log = logging.getLogger(__name__)
filters.register(TEMPLATES.env)


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


async def _household_name(request: Request) -> str:
    """The household row is the source of truth, including on signed-out pages."""
    principal = getattr(request.state, "principal", None)
    if principal is not None:
        name: str = principal.household.name
        return name
    try:
        async with app_context(request).sessionmaker() as db:
            return (await current_household(db)).name
    except Exception:
        log.warning("could not read the household name", exc_info=True)
        return FALLBACK_NAME


def _stuck_calls(request: Request) -> list[StuckCall]:
    """The household's stuck calls (#142) as the latest call tick found them, for the banner on
    every Admin tab. Admins only, and never for an HTMX fragment, which has no banner. A boosted
    form and HTMX's history restore (Back or Forward) get a whole page, so they keep the banner."""
    principal = getattr(request.state, "principal", None)
    if principal is None or not principal.member.is_admin:
        return []
    if not request.url.path.startswith("/admin") or not _whole_page(request):
        return []
    context = app_context(request)
    return for_admin(principal.member, context.scheduler_state.current_stuck(context.clock()))


def _whole_page(request: Request) -> bool:
    """Whether the response is a whole page: not an HTMX fragment, though a boosted form and
    HTMX's history restore (Back or Forward) get a whole page."""
    boosted = "true" in (request.headers.get("HX-Boosted"), request.headers.get("HX-History-Restore-Request"))
    return boosted or not is_htmx(request)


async def _assistant_link(request: Request) -> bool:
    """Whether the nav links the **Assistant** page: only when the assistant answers this viewer
    (the key, Admin's switch, and an active member who isn't a guest; ADR 0009). It reads the
    switch, so only a whole page asks, and only with the key set."""
    principal = getattr(request.state, "principal", None)
    if principal is None or not principal.member.is_member or not _whole_page(request):
        return False
    config = AssistantConfig.from_settings(app_context(request).settings)
    if not config.configured:
        return False
    async with app_context(request).sessionmaker() as db:
        return await available(db, config, principal.member)


async def _web_app(request: Request) -> bool:
    """Whether the household has the web app on (spec 6.15), so the page links the manifest and
    the **Get the app** page. Only a whole page asks. Signed out, it's the install's household,
    as the manifest's own route reads it. If the database can't say, it's off."""
    if not _whole_page(request):
        return False
    principal = getattr(request.state, "principal", None)
    try:
        async with app_context(request).sessionmaker() as db:
            return await web_app_enabled_for(db, principal.household.id if principal is not None else None)
    except Exception:
        log.warning("could not read the web app switch", exc_info=True)
        return False


async def _fun_scene(request: Request) -> Scene | None:
    """The time of day, season, and weather for Dinnerbone's Den (#153, #319), or None when the
    viewer has fun mode off or isn't signed in: then the page carries none of it and loads no fun
    assets. The weather is the stored local weather, if it's on and fresh, or the seasonal
    weather: the page never waits on the weather service (ADR 0011)."""
    principal = getattr(request.state, "principal", None)
    if principal is None or not principal.member.fun_mode:
        return None
    context = app_context(request)
    now, household = context.clock(), principal.household
    local = None
    try:
        async with context.sessionmaker() as db:
            local, _ = await weather_now(db, household.id, now)
    except Exception as exc:
        log.warning("could not read local weather", extra={"error": type(exc).__name__})
        log.debug("could not read local weather", exc_info=True)
    return scene(now, household.timezone, household_id=household.id, local=local)


def _color_mode(request: Request) -> ColorMode:
    """The viewer's light, dark, or auto (#231). A signed-out page, such as signing in or an
    error before sign-in, follows the device."""
    principal = getattr(request.state, "principal", None)
    return ColorMode.AUTO if principal is None else principal.member.color_mode


async def render(
    request: Request,
    template: str,
    context: dict[str, Any] | None = None,
    status_code: int = 200,
    *,
    fragment: bool = False,
) -> Response:
    """``template`` with what every page needs. ``fragment`` marks a piece of a page that isn't
    an HTMX response, such as the Assistant's streamed reply (#370): it skips the queries only a
    whole page uses (the nav's Assistant link, the web app, fun mode, and stuck calls)."""
    settings = app_context(request).settings
    principal = getattr(request.state, "principal", None)
    base = {
        "principal": principal,
        "csrf_token": principal.csrf_token if principal else None,
        "household_name": await _household_name(request),
        "version": settings.version_label,
        "htmx_file": HTMX_FILE,
        # No provider: people sign in with codes only. No Slack: pages don't mention it (#503).
        "has_provider": settings.has_provider,
        "provider_is_slack": settings.slack_sign_in,
        "uses_slack": settings.uses_slack,
        "instance_label": settings.instance_label,
        "test_instance": is_test_instance(settings.instance_label),  # what only test may do (#60)
        "stuck_calls": [] if fragment else _stuck_calls(request),
        "fun": None if fragment else await _fun_scene(request),
        "color_mode": _color_mode(request),
        # Admin > Assistant shows only with the operator's key (ADR 0009).
        "assistant_admin": AssistantConfig.from_settings(settings).configured,
        # The member's Assistant page shows only when the assistant answers them (ADR 0009).
        "assistant_link": False if fragment else await _assistant_link(request),
        # The manifest link and Get the app show only with Admin's Web app switch on (spec 6.15).
        "web_app": False if fragment else await _web_app(request),
        "push_key": app_context(request).vapid_public_key,
    }
    return TEMPLATES.TemplateResponse(request, template, base | (context or {}), status_code=status_code)


async def error_page(request: Request, status_code: int, title: str, message: str) -> Response:
    return await render(request, "error.html", {"title": title, "message": message}, status_code=status_code)
