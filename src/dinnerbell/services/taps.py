# SPDX-License-Identifier: AGPL-3.0-or-later
"""The order a page's taps on a dietary need were made in, whatever order they arrive in.

A need can be an allergy, so the last tap has to be the one stored. A page sends its changes one at
a time, but not when you leave it, and not when an answer never came and the server may still be
working on the change. So each tap carries a random ID of its page and a number that goes up with
each tap there. A tap older than one already seen from its page is left out. A tap that comes twice
counts once, so ``app.js`` can send one again when it got no answer.

It lives in memory, one per process, like ``sign_in_codes.WrongCodes``: Dinnerbell runs one process,
and a restart ends every request that could still arrive out of order. Taps are forgotten after
``REMEMBERED``, far longer than a request lasts, and beyond ``MOST`` the oldest go first."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum, auto

REMEMBERED = timedelta(hours=1)
MOST = 10_000


class TapResult(Enum):
    CHANGED = auto()
    """This tap changed what's stored."""
    ALREADY = auto()
    """It was so already, as when someone else did it on another page."""
    OVERTAKEN = auto()
    """A later tap from the same page got here first, so this one was left out."""
    CHANGED_SINCE = auto()
    """This tap counted before, and something else has changed the need since."""


@dataclass(slots=True)
class LastTap:
    """The latest tap seen on one need from one page."""

    number: int
    at: datetime
    result: TapResult | None = None
    """How it went, once it's stored. A refused or failed tap has none, so it can be tried again."""


@dataclass(frozen=True, slots=True)
class Tap:
    """One tap, as its page numbered it. ``arrive`` it under the write lock."""

    order: TapOrder
    page: str
    number: int

    def arrive(self, member_id: int, tag_id: int, now: datetime) -> LastTap:
        """The latest tap on this need from this page, which is this one unless it was overtaken."""
        return self.order.latest((member_id, tag_id, self.page), self.number, now)


class TapOrder:
    def __init__(self, most: int = MOST) -> None:
        self.most = most
        self._last: dict[tuple[int, int, str], LastTap] = {}
        """Least recently tapped first."""

    def __len__(self) -> int:
        return len(self._last)

    def latest(self, key: tuple[int, int, str], number: int, now: datetime) -> LastTap:
        last = self._last.pop(key, None)
        if last is None or number > last.number:
            last = LastTap(number, now)
        last.at = now
        self._last[key] = last
        while len(self._last) > self.most or now - next(iter(self._last.values())).at >= REMEMBERED:
            del self._last[next(iter(self._last))]
        return last
