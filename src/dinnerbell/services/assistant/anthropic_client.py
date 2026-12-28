# SPDX-License-Identifier: AGPL-3.0-or-later
"""The ``ModelClient`` that calls Anthropic's Messages API through the official SDK. The only
module that imports ``anthropic`` (tests/test_architecture.py checks)."""

from __future__ import annotations

import logging
import re
import socket
import ssl
from collections.abc import Mapping, Sequence
from typing import Any

import anthropic
import certifi
import httpx2
from anthropic.types.beta import BetaMessage
from pydantic import SecretStr

from dinnerbell.domain.assistant import PRICE_TABLE, TokenUsage, costlier
from dinnerbell.services.assistant.client import ModelCallFailed, ModelEvents, ModelReply

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 300.0
"""Each read on the stream. A stream sends events as the model writes, so a long answer never
waits this long for one."""
CONNECT_SECONDS = 15.0
"""Opening the connection, which must give up before the message's deadline does: only then is it
known that nothing was sent (``NEVER_SENT``), rather than cut off with the request maybe running."""
NEVER_SENT = (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout)
"""Failures that prove the request was never sent: no connection opened, or none came free. The
proof holds only because the SDK's retries are off (``max_retries=0``): with them, an earlier try
may have been sent and billed before the last one couldn't connect. A connection lost later, such
as ``RemoteProtocolError`` or ``ReadTimeout``, proves nothing."""
MAYBE_BILLED_STATUSES = frozenset({408, 502, 504})
"""Errors that can come after the API ran the request: a timeout, or a gateway that lost the reply."""


class AnthropicModelClient:
    """Streams each request once and returns the final message (``get_final_message``), so a
    long answer can't hit a request timeout. The SDK's own retries are off: a timed-out request
    may still run and bill, and each request is covered by one reservation, so a retry would
    spend outside the cap."""

    def __init__(self, api_key: SecretStr, *, http_client: httpx2.AsyncClient | None = None) -> None:
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key.get_secret_value(),
            max_retries=0,
            timeout=TIMEOUT_SECONDS,
            http_client=http_client or new_http_client(),
        )

    async def create(
        self, request: Mapping[str, Any], *, time_left: float, events: ModelEvents | None = None
    ) -> ModelReply:
        """``time_left`` bounds each read of this request, as ``TIMEOUT_SECONDS`` does, but never
        past the message's deadline. Connecting gets ``CONNECT_SECONDS``, or a third of what's
        left if that's less: TCP and TLS each get that long, and both must end first. The SDK's
        timeout bounds each phase, not the whole stream: ``conversation`` cancels the call when
        the deadline passes. With ``events``, each text block, text delta, and tool call is
        reported as it arrives."""
        opened = False
        try:
            limit = max(0.0, min(time_left, TIMEOUT_SECONDS))
            connect = min(CONNECT_SECONDS, limit / 3)
            timeout = httpx2.Timeout(limit, connect=connect, pool=connect)
            async with self._client.beta.messages.stream(**request, timeout=timeout) as stream:
                opened = True  # from here the request is running, and may bill
                if events is not None:
                    hearing: ModelEvents | None = events
                    async for event in stream:
                        hearing = _report(hearing, event)
                message = await stream.get_final_message()
        except anthropic.APIStatusError as exc:
            # An error answer before the stream opened ran nothing, unless the status says it may have.
            raise ModelCallFailed(
                maybe_billed=opened or exc.status_code in MAYBE_BILLED_STATUSES,
                status=exc.status_code,
                error_type=type(exc).__name__,
                request_id=exc.request_id,
                detail=error_detail(exc.body),
            ) from None
        except anthropic.APIError as exc:
            # A timeout, a dropped connection, or a reply the SDK couldn't read: it may have run,
            # unless the connection never opened. The SDK keeps httpx2's error as the cause.
            sent = opened or not isinstance(exc.__cause__, NEVER_SENT)
            raise ModelCallFailed(maybe_billed=sent, error_type=type(exc).__name__) from None
        if message.stop_reason is None:
            # The stream ended early without an error, so its usage is only what it began with.
            raise ModelCallFailed(
                maybe_billed=True, error_type="cut-off reply", request_id=getattr(message, "_request_id", None)
            )
        try:
            return to_reply(message, requested=str(request.get("model", "")))
        except Exception:
            raise ModelCallFailed(
                maybe_billed=True, error_type="unreadable reply", request_id=getattr(message, "_request_id", None)
            ) from None

    async def close(self) -> None:
        await self._client.close()


def new_http_client() -> httpx2.AsyncClient:
    """The client for Anthropic's API, which never follows a redirect. ``trust_env=False`` on
    the client and its transport ignores proxy and CA bundle variables, such as ``HTTPS_PROXY``
    and ``SSL_CERT_FILE``, and verifies TLS against the bundled certificate authorities, as
    pushes, menu links, and the weather do (#328). The SDK's own default client mounts the
    environment's proxies whatever ``trust_env`` says, so this builds the transport itself, with
    the TCP keepalives the SDK sets on Linux, so a long stream's connection isn't dropped while
    idle. httpx2 would verify against the operating system's store, so the context loads
    certifi's, the bundle httpx uses for the other clients."""
    tls = ssl.create_default_context(cafile=certifi.where())
    transport = httpx2.AsyncHTTPTransport(verify=tls, trust_env=False, socket_options=_keepalive())
    return httpx2.AsyncClient(transport=transport, trust_env=False, follow_redirects=False)


def _keepalive() -> list[tuple[int, int, int]]:
    """Probe an idle connection after a minute, every minute, and give up after five misses."""
    options = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    for name, value in (("TCP_KEEPIDLE", 60), ("TCP_KEEPINTVL", 60), ("TCP_KEEPCNT", 5)):
        if hasattr(socket, name):
            options.append((socket.IPPROTO_TCP, getattr(socket, name), value))
    return options


MAX_DETAIL_CHARS = 300


_QUOTE = re.compile("['\"`\u2018\u2019\u201c\u201d]")
"""Where a quoted value may start: an error message can quote part of the request."""


def error_detail(body: object) -> str:
    """The API's error type and message from an error answer's body, so the log says why a
    request was refused, such as which field a 400 names. It stops at the first quote mark,
    since an error can quote a value from the request, such as a member's words, and a quoted
    value can hold quote marks of its own; then the text is put on one line and clipped."""
    error = body.get("error", body) if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return ""
    kind, message = error.get("type"), error.get("message")
    text = ": ".join(str(part) for part in (kind, message) if isinstance(part, str) and part)
    cut = _QUOTE.search(text)
    if cut is not None:
        text = text[: cut.start()].rstrip() + " …"
    return " ".join(text.split())[:MAX_DETAIL_CHARS]


def _report(events: ModelEvents | None, event: Any) -> ModelEvents | None:
    """Tell ``events`` about one stream event. If it raises, it hears nothing more of this
    call, and the call goes on: the reply never depends on who's listening."""
    if events is None:
        return None
    try:
        if event.type == "content_block_start":
            kind = event.content_block.type
            if kind == "text":
                events.text_started()
            elif kind == "tool_use":
                events.tool_started()
        elif event.type == "content_block_delta" and event.delta.type == "text_delta":
            events.text(event.delta.text)
    except Exception:
        log.exception("assistant reply listener broke; the reply goes on without it")
        return None
    return events


def echoed_content(blocks: Sequence[dict[str, object]]) -> list[dict[str, object]]:
    """The blocks to send back as the assistant turn. Without a server-side fallback, exactly
    the blocks the model sent, unchanged, as preserved thinking requires. After one, only text
    and the ``fallback`` markers go back from before the last marker: the declined model's
    thinking and tool calls don't, and its text is what the fallback model continued from. Each
    marker stays where it was, because the API checks the thinking around it by its position, and
    the 5.6 models refuse a request whose thinking doesn't check out (#494). The API takes a
    marker only with the fallback beta, which every call to a model with a fallback sends.
    Dinnerbell sends no server tools, so there are no server-tool pairs to keep."""
    last = max((n for n, block in enumerate(blocks) if block.get("type") == "fallback"), default=-1)
    if last < 0:
        return list(blocks)
    before = [block for block in blocks[:last] if block.get("type") in ("text", "fallback")]
    return [*before, *blocks[last:]]


KNOWN_ITERATIONS = ("message", "fallback_message")
"""Iteration types Dinnerbell expects. It asks for no compaction and no advisor, so anything
else is unexpected: it's still priced and counted, and logged."""


def _tokens(attempt: object, name: str) -> int:
    value = getattr(attempt, name, 0)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def to_reply(message: BetaMessage, *, requested: str = "") -> ModelReply:
    """The reply, with one usage entry per billed attempt. An attempt that names no model is
    priced as the costliest of the requested model, the models its fallback can run on, and the
    message's model: during a stream the SDK moves the message's model to the fallback's, so
    any of them may be the one that ran it."""
    blocks = [block.to_dict(mode="json") for block in message.content]
    usage = message.usage
    card = PRICE_TABLE.get(requested)
    unnamed = costlier(*(requested or str(message.model),), *(card.falls_back_to if card else ()), str(message.model))
    parts: list[TokenUsage] = []
    for attempt in usage.iterations or ():
        kind = str(getattr(attempt, "type", ""))
        if kind not in KNOWN_ITERATIONS:
            log.error("assistant reply has an unexpected iteration", extra={"iteration_type": kind[:40]})
        named = getattr(attempt, "model", None) if kind in KNOWN_ITERATIONS else None
        parts.append(
            TokenUsage(
                model=str(named or unnamed),
                input_tokens=_tokens(attempt, "input_tokens"),
                output_tokens=_tokens(attempt, "output_tokens"),
                cache_read_tokens=_tokens(attempt, "cache_read_input_tokens"),
                cache_write_tokens=_tokens(attempt, "cache_creation_input_tokens"),
            )
        )
    if not parts:
        parts.append(
            TokenUsage(
                model=str(message.model),
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_tokens=usage.cache_read_input_tokens or 0,
                cache_write_tokens=usage.cache_creation_input_tokens or 0,
            )
        )
    return ModelReply(
        content=tuple(echoed_content(blocks)),
        stop_reason=message.stop_reason,
        model=str(message.model),
        usage=tuple(parts),
    )
