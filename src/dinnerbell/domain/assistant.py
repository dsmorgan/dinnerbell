# SPDX-License-Identifier: AGPL-3.0-or-later
"""The optional assistant's rules (ADR 0009, spec 6.14): who may use it, its household
settings, what a model call costs and the most it can cost, the month a cost counts toward,
pseudonyms, conversation keys, and how much history a request carries.

Money is in whole micro-dollars (millionths of a US dollar), so sums are exact. Every rounding
rounds up, so a reservation is never below what the call can cost.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, tzinfo
from typing import Any

from dinnerbell.domain.members import Member

ENABLED_KEY = "assistant_enabled"
CAP_KEY = "assistant_monthly_cap_dollars"
HOURS_KEY = "assistant_conversation_hours"
MEMORY_KEY = "assistant_memory"
ROLLUP_MODEL_KEY = "assistant_rollup_model"
MODEL_KEY = "assistant_model"
DEFAULT_MODEL = "claude-sonnet-5-6"
"""The assistant's model until an admin picks another (#389, #494). A household stores its model on
its first start, so a new default reaches only new households."""
DEFAULT_ROLLUP_MODEL = "claude-haiku-5-5"
"""The memory rollup's model until an admin picks another (#367): a twentieth of Sonnet's prices."""

DEFAULT_CAP_DOLLARS = 5
MIN_CAP_DOLLARS = 1
MAX_CAP_DOLLARS = 100
DEFAULT_CONVERSATION_HOURS = 24
MIN_CONVERSATION_HOURS = 0
MAX_CONVERSATION_HOURS = 168

MICROS_PER_DOLLAR = 1_000_000
TOKENS_PER_PRICE_UNIT = 1_000_000
"""Prices are per million tokens."""

OVERHEAD_TOKENS = 2_000
"""Tokens the API adds to a request beyond its JSON, such as the tool-use instructions it
inserts when a request has tools. The reservation adds them to the payload's byte count."""


class InvalidAssistantSettings(ValueError):
    """An Assistant setting the admin entered that can't be saved. The message is safe to show."""


# Settings ------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AssistantSettings:
    """Admin's **Assistant** settings, kept in the household settings JSON."""

    enabled: bool = False
    cap_dollars: int = DEFAULT_CAP_DOLLARS
    """The most the household spends in a calendar month, in whole US dollars."""
    conversation_hours: int = DEFAULT_CONVERSATION_HOURS
    """How long Dinnerbell keeps a conversation after its last message. At 0 it keeps none."""
    memory: bool = False
    """**Memory** (#367, ADR 0012): a rollup keeps short facts from each member's own messages,
    and every request carries every active member's facts. Off by default."""
    rollup_model: str = DEFAULT_ROLLUP_MODEL
    """The model the memory rollup calls: one of ``MODELS``."""
    model: str = DEFAULT_MODEL
    """The model that answers members (#389): one of ``MODELS``. Read for each message, so a
    change applies from the next one."""

    @property
    def cap_micros(self) -> int:
        return self.cap_dollars * MICROS_PER_DOLLAR

    @property
    def remembers(self) -> bool:
        """Whether memory works now: the assistant and **Memory** are both on."""
        return self.enabled and self.memory


def _whole(value: object, low: int, high: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if low <= value <= high else None


def assistant_settings(settings: Mapping[str, Any]) -> AssistantSettings:
    """The stored settings. Forgiving, like the other settings readers: a missing or malformed
    value reads as its default, and the switch reads as on only when it's exactly ``true``."""
    cap = _whole(settings.get(CAP_KEY), MIN_CAP_DOLLARS, MAX_CAP_DOLLARS)
    hours = _whole(settings.get(HOURS_KEY), MIN_CONVERSATION_HOURS, MAX_CONVERSATION_HOURS)
    rollup, model = settings.get(ROLLUP_MODEL_KEY), settings.get(MODEL_KEY)
    return AssistantSettings(
        enabled=settings.get(ENABLED_KEY) is True,
        cap_dollars=DEFAULT_CAP_DOLLARS if cap is None else cap,
        conversation_hours=DEFAULT_CONVERSATION_HOURS if hours is None else hours,
        memory=settings.get(MEMORY_KEY) is True,
        rollup_model=rollup if isinstance(rollup, str) and rollup in MODELS else DEFAULT_ROLLUP_MODEL,
        model=model if isinstance(model, str) and model in MODELS else DEFAULT_MODEL,
    )


def check_assistant_settings(values: AssistantSettings) -> AssistantSettings:
    if not MIN_CAP_DOLLARS <= values.cap_dollars <= MAX_CAP_DOLLARS:
        raise InvalidAssistantSettings(f"The monthly cap is ${MIN_CAP_DOLLARS} to ${MAX_CAP_DOLLARS}.")
    if not MIN_CONVERSATION_HOURS <= values.conversation_hours <= MAX_CONVERSATION_HOURS:
        raise InvalidAssistantSettings(
            f"Conversation hours run {MIN_CONVERSATION_HOURS} to {MAX_CONVERSATION_HOURS} (a week)."
        )
    if values.model not in MODELS:
        raise InvalidAssistantSettings("Choose a model from the list.")
    if values.rollup_model not in MODELS:
        raise InvalidAssistantSettings("Choose a rollup model from the list.")
    if values.memory and values.conversation_hours == 0:
        raise InvalidAssistantSettings(MEMORY_NEEDS_HOURS)
    return values


MEMORY_NEEDS_HOURS = (
    "Memory needs Conversation hours above 0: at 0, nothing is kept to remember. Turn Memory off first, or keep "
    "some hours."
)


def settings_to_json(values: AssistantSettings) -> dict[str, Any]:
    return {
        ENABLED_KEY: values.enabled,
        CAP_KEY: values.cap_dollars,
        HOURS_KEY: values.conversation_hours,
        MEMORY_KEY: values.memory,
        ROLLUP_MODEL_KEY: values.rollup_model,
        MODEL_KEY: values.model,
    }


def available(*, configured: bool, switch_on: bool, member: Member) -> bool:
    """Whether the assistant answers ``member``: the operator set the key (``configured``), the
    admin turned on Admin's **Assistant**, and ``member`` is an active member or admin, not a
    guest. Anyone else gets no reply (spec 6.14, **Who**)."""
    return configured and switch_on and member.is_member


# Prices and cost -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Prices:
    """Micro-dollars per million tokens."""

    input: int
    output: int
    cache_read: int
    cache_write: int
    """A 5-minute cache write, 1.25 times the input price."""

    def most(self, other: Prices) -> Prices:
        return Prices(
            input=max(self.input, other.input),
            output=max(self.output, other.output),
            cache_read=max(self.cache_read, other.cache_read),
            cache_write=max(self.cache_write, other.cache_write),
        )


def dollars(amount: str) -> int:
    """``"2.50"`` dollars as micro-dollars, exactly."""
    whole, _, cents = amount.partition(".")
    return int(whole) * MICROS_PER_DOLLAR + int((cents + "000000")[:6])


@dataclass(frozen=True, slots=True)
class PriceCard:
    """One model's prices. ``long`` applies instead of ``standard`` to a request whose prompt
    (input, cache read, and cache write tokens) is over ``long_over`` tokens."""

    standard: Prices
    long: Prices | None = None
    long_over: int = 0
    falls_back_to: tuple[str, ...] = ()
    """The models Anthropic's server-side refusal fallback (``fallbacks: "default"``) can run a
    declined request on. Empty for a model that has no server-side fallback."""

    def prices_for(self, prompt_tokens: int) -> Prices:
        if self.long is not None and prompt_tokens > self.long_over:
            return self.long
        return self.standard

    @property
    def highest(self) -> Prices:
        return self.standard if self.long is None else self.standard.most(self.long)


def _card(input_: str, output: str, cache_read: str, cache_write: str, *falls_back_to: str) -> PriceCard:
    prices = Prices(dollars(input_), dollars(output), dollars(cache_read), dollars(cache_write))
    return PriceCard(prices, falls_back_to=falls_back_to)


# Anthropic's first-party prices per million tokens: input, output, cache read, and 5-minute
# cache write (1.25 times input), from Anthropic's pricing page, with the models each one's
# refusal fallback may run on, from its fallback page (both checked 2026-12-23).
MODELS: Mapping[str, PriceCard] = {
    "claude-sonnet-5-6": _card("2", "10", "0.10", "2.50", "claude-sonnet-5-5", "claude-sonnet-5"),
    "claude-opus-5-6": _card("4", "20", "0.20", "5", "claude-opus-5-5", "claude-opus-5", "claude-opus-4-8"),
    "claude-sonnet-5-5": _card("2", "10", "0.10", "2.50", "claude-sonnet-5"),
    "claude-opus-5-5": _card("4", "20", "0.20", "5", "claude-opus-5", "claude-opus-4-8"),
    # Two rate cards by prompt length; cache reads are 0.1 times input, writes 1.25 times.
    "claude-haiku-5-5": PriceCard(
        Prices(dollars("0.10"), dollars("0.50"), dollars("0.01"), dollars("0.125")),
        long=Prices(dollars("0.50"), dollars("2.50"), dollars("0.05"), dollars("0.625")),
        long_over=100_000,
    ),
}
"""The models an admin may choose for the assistant and for the memory rollup."""

FALLBACK_MODELS: Mapping[str, PriceCard] = {
    "claude-sonnet-5": _card("2", "10", "0.20", "2.50"),
    "claude-opus-5": _card("5", "25", "0.50", "6.25"),
    "claude-opus-4-8": _card("5", "25", "0.50", "6.25"),
}
"""Models a server-side fallback can run on, priced for settling; never chosen to run."""

PRICE_TABLE: Mapping[str, PriceCard] = {**MODELS, **FALLBACK_MODELS}

UNKNOWN_MODEL_PRICES = Prices(dollars("10"), dollars("50"), dollars("1"), dollars("12.50"))
"""The ceiling for a model the table doesn't know: Claude Fable 5.1's prices, Anthropic's
highest for a current model, with Claude Fable 5's $1 cache reads, the highest of those."""


def known_model(model: str) -> bool:
    return model in PRICE_TABLE


def _rank(model: str) -> tuple[int, int, int, int]:
    card = PRICE_TABLE.get(model)
    prices = UNKNOWN_MODEL_PRICES if card is None else card.highest
    return (prices.output, prices.input, prices.cache_write, prices.cache_read)


def costlier(*models: str) -> str:
    """The model among ``models`` with the higher prices, for an attempt the API doesn't name."""
    return max(models, key=_rank)


def fallback_prices(card: PriceCard) -> Prices | None:
    """The highest prices among the models ``card``'s fallback can run on, or None without one."""
    found: Prices | None = None
    for target in card.falls_back_to:
        prices = PRICE_TABLE[target].highest
        found = prices if found is None else found.most(prices)
    return found


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """What one model attempt used, as the API reports it."""

    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens


def _cost(tokens: int, price_per_million: int) -> int:
    return -(-tokens * price_per_million // TOKENS_PER_PRICE_UNIT)  # rounds up


def cost_micros(usage: TokenUsage) -> int:
    """What ``usage`` cost, in micro-dollars, at its model's prices. A model the table doesn't
    know costs ``UNKNOWN_MODEL_PRICES``."""
    card = PRICE_TABLE.get(usage.model)
    prices = UNKNOWN_MODEL_PRICES if card is None else card.prices_for(usage.prompt_tokens)
    return (
        _cost(usage.input_tokens, prices.input)
        + _cost(usage.output_tokens, prices.output)
        + _cost(usage.cache_read_tokens, prices.cache_read)
        + _cost(usage.cache_write_tokens, prices.cache_write)
    )


def total_cost_micros(parts: Iterable[TokenUsage]) -> int:
    return sum(cost_micros(part) for part in parts)


def _attempt_bound(prices: Prices, input_tokens: int, max_tokens: int) -> int:
    worst_input = max(prices.input, prices.cache_write)  # cache reads cost less than either
    return _cost(input_tokens, worst_input) + _cost(max_tokens, prices.output)


def reservation_micros(
    model: str, *, payload_bytes: int, max_tokens: int, extra_input_tokens: int = 0, falls_back: bool = True
) -> int:
    """What to reserve for one request, in micro-dollars: an upper bound on what it can cost,
    given the assumptions here. Dinnerbell still checks each reply against it (``converse``
    ends the message on an overrun), since the API's billing can change.

    A token is never shorter than a byte of the text it encodes, so the request's UTF-8 byte
    length, plus ``OVERHEAD_TOKENS`` for what the API adds, bounds its input tokens.
    ``extra_input_tokens`` covers input the bytes don't show: the thinking of this message's
    earlier calls, which goes back as signed blocks and bills as input. Every input token is
    priced at the higher of the input and cache-write prices, and ``max_tokens`` of output
    (thinking included) at the output price. A model with a server-side fallback can run the
    request again on each of its fallback models in turn, each one billing, or a sticky
    conversation can run it there instead (``attempts_covered``). Each hop is priced at the
    highest prices among those models, and its input grows by ``max_tokens`` per earlier hop,
    because after a decline mid-stream the next model reads the partial text as context. A request
    that doesn't ask for the fallback, such as a memory rollup, is one attempt: pass ``falls_back``
    False."""
    input_tokens = payload_bytes + OVERHEAD_TOKENS + extra_input_tokens
    card = PRICE_TABLE.get(model)
    if card is None:
        return _attempt_bound(UNKNOWN_MODEL_PRICES, input_tokens, max_tokens)
    bound = _attempt_bound(card.prices_for(input_tokens), input_tokens, max_tokens)
    fallback = fallback_prices(card)
    if fallback is not None and falls_back:
        for hop in range(1, len(card.falls_back_to) + 1):
            bound += _attempt_bound(fallback, input_tokens + hop * max_tokens, max_tokens)
    return bound


def attempts_covered(model: str, *, falls_back: bool = True) -> int:
    """How many billed attempts one reservation for ``model`` covers: the model itself, and, when
    the request asks for the fallback, one hop to each model it can run on."""
    card = PRICE_TABLE.get(model)
    return 1 + (len(card.falls_back_to) if card is not None and falls_back else 0)


def month_key(now: datetime, zone: tzinfo) -> str:
    """The calendar month ``now`` falls in, in the household's time zone, such as ``2026-11``.
    The cap counts spending per month (spec 6.14, **Cost cap**)."""
    return f"{now.astimezone(zone):%Y-%m}"


def first_of_next_month(now: datetime, zone: tzinfo) -> date:
    """The first day of the month after ``now``'s, in the household's time zone: when a paused
    assistant starts again (#391)."""
    local = now.astimezone(zone)
    return date(local.year + local.month // 12, local.month % 12 + 1, 1)


def sent_at_text(now: datetime, zone: tzinfo) -> str:
    """When a member's message arrived, in the household's time zone ``zone``, such as "Friday,
    December 11, 2026, at 6:10 PM": the request's header carries it (#431), so the model knows
    the household's day and weekday without working one out from a date."""
    local = now.astimezone(zone)
    clock = f"{local:%I:%M %p}".lstrip("0")
    return f"{long_day(local.date())}, {local.year}, at {clock}"


def day_text(day: date) -> str:
    """A day as a member reads it, such as ``December 1``: English names, whatever the locale."""
    return f"{MONTH_NAMES[day.month - 1]} {day.day}"


def format_dollars(micros: int) -> str:
    """Micro-dollars as dollars to the cent, rounded up, such as ``$0.04``."""
    cents = -(-micros // 10_000)
    return f"${cents // 100}.{cents % 100:02d}"


# Pseudonyms ------------------------------------------------------------------------------------

_LABEL = re.compile(r"\bMember (\d{1,4})\b")
_LABEL_START = re.compile(r"\bM(?:e(?:m(?:b(?:e(?:r(?: \d{0,4})?)?)?)?)?)?")
"""As much of a label as there is: the most of "Member 1234" that matches, at a word's start."""
_LABEL_LONGEST = len("Member 1234")


def label_across(text: str, end: int) -> int | None:
    """Where a member label starts that a cut at ``end`` in ``text`` could break, now or once
    more is written, or None. A reply shown while it's written can be cut anywhere
    (``services.assistant.streaming``): where this is None, names put back into ``text[:end]``
    and into what follows apart are the names the whole text gets, whatever comes next, as long
    as what follows is read after a word character when ``text[:end]`` ends in one ("xMember 1"
    has no label).

    A cut breaks a label when ``text[:end]`` ends with the start of one, such as "Mem" or
    "Member 1", and the label could cross ``end`` ("Member 12") or end there in ``text[:end]``
    only ("Member 1x"). Where what follows can't make one, as in "Member Services", it can't."""
    for start in range(max(0, end - _LABEL_LONGEST), end):
        head = _LABEL_START.match(text, start, end)  # \b still sees text[:start]
        if head is None or head.end() != end:
            continue
        rest = _LABEL_START.match(text, start)
        if rest is not None and rest.end() == len(text):
            return start  # all that follows could still be part of it
        whole = _LABEL.match(text, start)
        before = _LABEL.match(text, start, end)  # as if the text stopped at the cut
        if (whole is None) != (before is None) or (whole is not None and whole.end() > end):
            return start
    return None


@dataclass(frozen=True, slots=True)
class Pseudonyms:
    """One conversation's names for its members: "Member 1", "Member 2", and so on, in the order
    they first appear. Fixed for the conversation and only ever added to, so a member keeps their
    label across turns."""

    numbers: Mapping[int, int] = field(default_factory=dict)
    """Member ID to number."""

    def label(self, member_id: int) -> str | None:
        number = self.numbers.get(member_id)
        return None if number is None else f"Member {number}"

    def with_member(self, member_id: int) -> Pseudonyms:
        if member_id in self.numbers:
            return self
        return Pseudonyms({**self.numbers, member_id: max(self.numbers.values(), default=0) + 1})

    def to_json(self) -> dict[str, int]:
        return {str(member_id): number for member_id, number in sorted(self.numbers.items())}

    @classmethod
    def from_json(cls, raw: object) -> Pseudonyms:
        if not isinstance(raw, Mapping):
            return cls()
        numbers: dict[int, int] = {}
        for key, value in raw.items():
            if isinstance(key, str) and key.isdigit() and isinstance(value, int) and not isinstance(value, bool):
                numbers[int(key)] = value
        return cls(numbers)

    def onto(self, base: Pseudonyms) -> Pseudonyms:
        """``base`` with every member this map has added, in this map's order. Someone ``base``
        already labels keeps their label, and anyone else gets the next number in ``base``: for
        saving an exchange onto a conversation another message saved meanwhile."""
        merged = base
        for member_id, _ in sorted(self.numbers.items(), key=lambda item: item[1]):
            merged = merged.with_member(member_id)
        return merged

    def relabel(self, text: str, target: Pseudonyms, *, unknown: str | None = "a member") -> str:
        """``text`` written with this map's labels, rewritten with ``target``'s, in one pass, so
        a label that moved can't be rewritten twice. A label this map doesn't hold, such as one
        the model invented or quoted, becomes ``unknown``, "a member" by default, so it can never
        later show a real person's name. None keeps it as written, as a member's own words are."""
        by_number = {number: member_id for member_id, number in self.numbers.items()}

        def swap(match: re.Match[str]) -> str:
            member_id = by_number.get(int(match.group(1)))
            label = target.label(member_id) if member_id is not None else None
            if label is None and unknown is None:
                return match.group(0)
            return label or unknown or "a member"

        return _LABEL.sub(swap, text)

    def restore_names(self, text: str, names: Mapping[int, str]) -> str:
        """``text`` with each label this conversation gave a member replaced by their name in
        ``names``. A label nobody holds, or one whose member has no name there, stays as it is.
        Only a reply shown to a member goes through this; what Dinnerbell sends and stores keeps
        the labels."""
        by_number = {number: member_id for member_id, number in self.numbers.items()}

        def swap(match: re.Match[str]) -> str:
            member_id = by_number.get(int(match.group(1)))
            name = names.get(member_id) if member_id is not None else None
            return name if name else match.group(0)

        return _LABEL.sub(swap, text)


# Conversations ---------------------------------------------------------------------------------

MAX_KEY_LENGTH = 80
_SLACK_ID = re.compile(r"[A-Z0-9]{1,20}")
_SLACK_TS = re.compile(r"\d{1,12}\.\d{1,8}")


class InvalidConversationKey(ValueError):
    """A conversation key Dinnerbell never makes."""


def web_key(member_id: int) -> str:
    """The key of a member's one conversation on the web's **Assistant** page."""
    return f"web:{member_id}"


def slack_key(channel: str, thread_ts: str) -> str:
    """The key of a Slack thread's conversation: its channel (a DM or the household channel)
    and its root message's timestamp."""
    if not _SLACK_ID.fullmatch(channel) or not _SLACK_TS.fullmatch(thread_ts):
        raise InvalidConversationKey("not a Slack channel and thread timestamp")
    return f"slack:{channel}:{thread_ts}"


def check_key(key: str, *, private: bool, member_id: int) -> None:
    """Raise ``InvalidConversationKey`` unless ``key`` is one Dinnerbell makes and fits: a web
    conversation is always private, and only its own member's."""
    if key.startswith("web:"):
        if not private or key != web_key(member_id):
            raise InvalidConversationKey("a web conversation belongs to one member and is private")
        return
    if key.startswith("slack:"):
        _, channel, thread_ts = [*key.split(":"), "", ""][:3]
        if _SLACK_ID.fullmatch(channel) and _SLACK_TS.fullmatch(thread_ts) and key == slack_key(channel, thread_ts):
            return
    raise InvalidConversationKey("not a conversation key")


USER, ASSISTANT, DRAFT = "user", "assistant", "draft"
"""A stored turn's roles: a member's message, the assistant's reply, and what happened to a draft
its member confirmed or cancelled (#363, ``used_draft_text``)."""

MAX_HISTORY_BYTES = 24_000
"""The most conversation text a request carries; the oldest turns are dropped first."""
MAX_STORED_BYTES = 4 * MAX_HISTORY_BYTES


@dataclass(frozen=True, slots=True)
class Turn:
    """One entry in a stored conversation, in pseudonym form: a member's message (``USER``), the
    assistant's reply (``ASSISTANT``), or a draft its member used (``DRAFT``). ``author`` is the
    label of the member who wrote a message or used a draft, and None for the assistant's."""

    role: str
    text: str
    author: str | None = None
    shown_to: str | None = None
    """For a reply in a channel thread that only one member saw (``only_to_member``), their
    label; None for a reply everyone in the conversation saw, as every reply stored before #366
    reads."""
    record: int | None = None
    """For a direct action's entry (#374), its record's ID, so the page shows the record's card,
    with **Undo** while it works, where the entry is."""
    at: datetime | None = None
    """For a member's message kept since #367, when it was written; None before."""
    pending: bool = False
    """For a member's message written while **Memory** was on (#367), whether it still waits for
    the rollup. A message written while it was off never does."""
    tries: int = 0
    """For a waiting message, how many rollups failed on it (#367): after 3, it stops waiting."""
    retry_at: datetime | None = None
    """For a waiting message a rollup failed on, the earliest the next one may try it."""

    def to_json(self) -> dict[str, Any]:
        found: dict[str, Any] = {"role": self.role, "text": self.text}
        found |= {"author": self.author} if self.author is not None else {}
        found |= {"record": self.record} if self.record is not None else {}
        found |= {"at": self.at.isoformat()} if self.at is not None else {}
        found |= {"pending": True} if self.pending else {}
        found |= {"tries": self.tries} if self.tries else {}
        found |= {"retry_at": self.retry_at.isoformat()} if self.retry_at is not None else {}
        return found | ({"shown_to": self.shown_to} if self.shown_to is not None else {})

    @classmethod
    def from_json(cls, raw: object) -> Turn | None:
        if not isinstance(raw, Mapping):
            return None
        role, text, author, shown_to = (raw.get(k) for k in ("role", "text", "author", "shown_to"))
        if role not in (USER, ASSISTANT, DRAFT) or not isinstance(text, str):
            return None
        record = raw.get("record")
        return cls(
            str(role),
            text,
            author if isinstance(author, str) else None,
            shown_to if role == ASSISTANT and isinstance(shown_to, str) else None,
            record if role == DRAFT and isinstance(record, int) and not isinstance(record, bool) else None,
            _when(raw.get("at")) if role == USER else None,
            role == USER and raw.get("pending") is True,
            _count(raw.get("tries")) if role == USER else 0,
            _when(raw.get("retry_at")) if role == USER else None,
        )

    @property
    def size(self) -> int:
        return len(self.text.encode()) + len((self.author or "").encode())


def _count(raw: object) -> int:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw <= 100 else 0


def _when(raw: object) -> datetime | None:
    """A stored message's time: an aware ISO time, or None for anything else."""
    if not isinstance(raw, str):
        return None
    try:
        found = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return found if found.tzinfo is not None else None


def turns_from_json(raw: object) -> tuple[Turn, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(turn for turn in (Turn.from_json(item) for item in raw) if turn is not None)


@dataclass(frozen=True, slots=True)
class Conversation:
    """A stored conversation (spec 6.14, **Conversations** and **History**)."""

    key: str
    private: bool
    owner_member_id: int | None
    """The member a private conversation belongs to; None for a shared Slack thread."""
    pseudonyms: Pseudonyms
    turns: tuple[Turn, ...]
    last_message_at: datetime

    def expired(self, now: datetime, hours: int) -> bool:
        """Whether Admin's **Conversation hours** have passed since the last message. At 0,
        every conversation has."""
        return hours == 0 or (now - self.last_message_at).total_seconds() >= hours * 3600


def recent_turns(turns: Sequence[Turn], max_bytes: int) -> tuple[Turn, ...]:
    """The newest of ``turns`` that fit in ``max_bytes``, dropping the oldest first. The kept
    history never starts with the assistant's reply, since a request starts with a member's
    message; a draft entry goes into the message after it (``conversation._messages``)."""
    kept: list[Turn] = []
    used = 0
    for turn in reversed(turns):
        if used + turn.size > max_bytes:
            break
        kept.append(turn)
        used += turn.size
    kept.reverse()
    while kept and kept[0].role == ASSISTANT:
        kept.pop(0)
    return tuple(kept)


def only_to_member(*, private: bool, drafts: int) -> bool:
    """Whether a reply goes only to the member it answers: in a channel thread (not ``private``),
    a reply that comes with ``drafts`` goes to its member alone, as an ephemeral, and so do its
    cards (spec 6.14). The one rule for both what Slack sends and what the conversation keeps."""
    return not private and drafts > 0


def turns_for(turns: Sequence[Turn], author: str | None) -> tuple[Turn, ...]:
    """What a request answering the member labeled ``author`` carries of ``turns``: every message,
    only that member's own draft entries, and only the replies everyone saw or they alone did
    (``Turn.shown_to``). In a channel thread, whether someone else confirmed a draft, such as a
    vote, is theirs alone, and so is a reply that only they saw (#366)."""
    return tuple(
        turn for turn in turns if (turn.role != DRAFT or turn.author == author) and turn.shown_to in (None, author)
    )


DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MONTH_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
PARTLY = "Partly confirmed:"


def long_day(day: date) -> str:
    """``day`` in full, such as "Tuesday, November 24": English names, whatever the locale."""
    return f"{DAY_NAMES[day.weekday()]}, {MONTH_NAMES[day.month - 1]} {day.day}"


def used_draft_text(title: str, *, confirmed: bool, day: date, outcome: str = "", verb: str | None = None) -> str:
    """The entry a conversation records when its member uses a draft (#363), in the words the card
    shows, with the household's ``day`` it happened, since the title and result say "today":
    "Confirmed on Tuesday, November 24: Start a lunch call for today. The lunch call for today is
    started." or "Cancelled on Tuesday, November 24: Start a lunch call for today". ``outcome``
    is Confirm's result. Its leading "Confirmed." is dropped, since the entry starts with it, and
    a "Partly confirmed:" result starts the entry so instead. ``verb`` starts it otherwise, as
    "Done" and "Undone" do for a direct action (#374), and a leading word the same is dropped."""
    rest = outcome.strip()
    if verb is None:
        verb = "Confirmed" if confirmed else "Cancelled"
        if rest.startswith(PARTLY):
            verb, rest = "Partly confirmed", rest.removeprefix(PARTLY).strip()
            rest = rest[:1].upper() + rest[1:]
    rest = rest.removeprefix("Confirmed.").removeprefix(f"{verb}.").strip()
    entry = f"{verb} on {long_day(day)}: {title.strip()}"
    if not rest:
        return entry
    return f"{entry}{' ' if entry.endswith(('.', '!', '?')) else '. '}{rest}"
