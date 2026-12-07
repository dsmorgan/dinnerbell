# SPDX-License-Identifier: AGPL-3.0-or-later
"""What a setting that saves as you change it answers ``app.js`` ("Settings that save as you
change them" there).

A form marked ``data-autosave`` is sent one change at a time, with HTMX's ``HX-Request`` header,
so an expired session answers as it does for HTMX. In a form with several settings, ``changed``
names the one that changed, and the route changes only that one. The answer is JSON:

- ``checked``: every box and radio of the form that's on as stored now, as ``name=value``. The page
  shows those, so it never shows something that isn't saved.
- ``text``: what to say beside the setting.
- ``undo``: whether to offer **Undo** with it: only for a change this tap made.

Dietary needs also send ``page``, a random ID of the page, and ``tap``, its count of taps, so the last
tap is the one stored (``services.taps``). A page from before that, or one without scripts, sends
neither. The page ID is never logged.

A refusal is a 409 with the same body. Without scripts, the browser posts the whole form and gets
a page, as before.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Annotated

from fastapi import Form
from fastapi.responses import JSONResponse

from dinnerbell.domain.members import Member
from dinnerbell.services.preferences import settings_on

Changed = Annotated[str, Form(max_length=20)]
PageId = Annotated[str, Form(pattern=r"^([0-9a-f]{32})?$")]
TapNumber = Annotated[int, Form(ge=0, le=999_999_999)]
SAVED = "Saved"
CHANGED_SINCE = "Saved, but changed on another page since."
RELOAD = "Reload the page and try again."
NEXT_PAGE = "Saved. Your next page shows the change."
"""Fun mode's files load with a page, so the page it's changed on stays as it is."""


def saved(checked: Iterable[str], text: str = SAVED, *, undo: bool = False) -> JSONResponse:
    return JSONResponse({"text": text, "undo": undo, "checked": list(checked)})


def refused(checked: Iterable[str], exc: Exception, *sentences: str) -> JSONResponse:
    """Not saved, and why: the one of ``sentences`` that ``exc`` says, or to reload. The answer is
    always a sentence the route named, never the exception's own text (CodeQL
    py/stack-trace-exposure)."""
    why = next((s for s in sentences if s == str(exc)), RELOAD)
    return JSONResponse({"text": f"Not saved. {why}", "undo": False, "checked": list(checked)}, status_code=409)


def settings_checked(member: Member) -> list[str]:
    return [f"{s.value}=on" for s in settings_on(member)]


def needs_checked(member: Member) -> list[str]:
    return [f"needs={tag}" for tag in sorted(member.dietary_needs)]


def need_text(name: str, on: bool) -> str:
    return f"Saved. {'Added' if on else 'Removed'} {name}."


def fun_checked(on: bool) -> list[str]:
    return ["fun=on"] if on else []
