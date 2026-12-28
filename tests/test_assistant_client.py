# SPDX-License-Identifier: AGPL-3.0-or-later
"""``AnthropicModelClient`` against a mock transport that streams server-sent events: what it
sends, how it reads a reply (a server-side fallback included), and which failures may have been
billed. Nothing here reaches the network."""

from __future__ import annotations

import json
import pathlib
import ssl
from collections.abc import Callable, Iterable
from typing import Any

import certifi
import httpx2
import pytest
from anthropic.types.beta import BetaMessage
from pydantic import SecretStr

from dinnerbell.domain.assistant import TokenUsage
from dinnerbell.services.assistant.anthropic_client import (
    CONNECT_SECONDS,
    TIMEOUT_SECONDS,
    AnthropicModelClient,
    echoed_content,
    error_detail,
    to_reply,
)
from dinnerbell.services.assistant.client import ModelCallFailed
from dinnerbell.services.assistant.conversation import _reply_text, build_request
from dinnerbell.services.assistant.streaming import CallText, Cut
from dinnerbell.services.assistant.tools import TOOLS

pytestmark = pytest.mark.anyio

KEY = "sk-ant-test-not-a-real-key"
REQUEST = build_request(
    "claude-sonnet-5-5",
    TOOLS,
    [{"role": "user", "content": "From Member 1: hi"}],
    keeps_history=True,
    roster=(("Member 1", "Alex"),),
)


def _event(kind: str, data: dict[str, Any]) -> str:
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n"


def sse(
    blocks: Iterable[dict[str, Any]],
    *,
    start_usage: dict[str, Any],
    end_usage: dict[str, Any],
    model: str = "claude-sonnet-5-5",
    stop_reason: str = "end_turn",
) -> str:
    """A streamed message: each text block arrives as one delta, any other block whole."""
    message = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": start_usage,
    }
    events = [_event("message_start", {"message": message})]
    for index, block in enumerate(blocks):
        if block["type"] == "text":
            events.append(
                _event("content_block_start", {"index": index, "content_block": {"type": "text", "text": ""}})
            )
            delta = {"type": "text_delta", "text": block["text"]}
            events.append(_event("content_block_delta", {"index": index, "delta": delta}))
        else:
            events.append(_event("content_block_start", {"index": index, "content_block": block}))
        events.append(_event("content_block_stop", {"index": index}))
    delta = {"stop_reason": stop_reason, "stop_sequence": None}
    events.append(_event("message_delta", {"delta": delta, "usage": end_usage}))
    events.append(_event("message_stop", {}))
    return "".join(events)


def streamed(body: str) -> httpx2.Response:
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


def client_for(handler: Callable[[httpx2.Request], httpx2.Response]) -> AnthropicModelClient:
    return AnthropicModelClient(SecretStr(KEY), http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)))


async def test_it_streams_the_request_once_with_the_fallback_beta() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return streamed(
            sse(
                [{"type": "text", "text": "Hello."}],
                start_usage={
                    "input_tokens": 10,
                    "output_tokens": 1,
                    "cache_read_input_tokens": 3,
                    "cache_creation_input_tokens": 2,
                },
                end_usage={"output_tokens": 5},
            )
        )

    client = client_for(handler)
    reply = await client.create(REQUEST, time_left=42.0)
    await client.close()
    [sent] = seen
    assert sent.url.path == "/v1/messages"
    # What's left for this call, and less to connect, so a connection that hangs fails first (#518).
    assert sent.extensions["timeout"] == {"connect": 14.0, "read": 42.0, "write": 42.0, "pool": 14.0}
    assert KEY in sent.headers.get("x-api-key", "") + sent.headers.get("authorization", "")
    assert "server-side-fallback-2026-07-01" in sent.headers["anthropic-beta"]
    body = json.loads(sent.content)
    assert body["stream"] is True and body["fallbacks"] == "default"
    assert body["thinking"] == {"type": "adaptive"} and body["output_config"] == {"effort": "medium"}
    assert "strict" not in body["tools"][0] and "betas" not in body
    assert reply.content == ({"type": "text", "text": "Hello."},)
    assert reply.stop_reason == "end_turn"
    assert reply.usage == (TokenUsage("claude-sonnet-5-5", 10, 5, cache_read_tokens=3, cache_write_tokens=2),)


async def test_a_mid_stream_fallback_reports_each_attempt_and_echoes_the_partial_text() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        attempt = {"cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
        return streamed(
            sse(
                [
                    {"type": "thinking", "thinking": "", "signature": "sig-declined"},
                    {"type": "text", "text": "Taco Spot is "},
                    {"type": "fallback", "from": {"model": "claude-sonnet-5-5"}, "to": {"model": "claude-sonnet-5"}},
                    {"type": "text", "text": "open late."},
                ],
                start_usage={"input_tokens": 7, "output_tokens": 1},
                end_usage={
                    "output_tokens": 9,
                    "iterations": [
                        {"type": "message", "input_tokens": 7, "output_tokens": 2, **attempt},
                        {
                            "type": "fallback_message",
                            "model": "claude-sonnet-5",
                            "input_tokens": 7,
                            "output_tokens": 9,
                            **attempt | {"cache_read_input_tokens": 1},
                        },
                    ],
                },
            )
        )

    reply = await client_for(handler).create(REQUEST, time_left=TIMEOUT_SECONDS)
    assert reply.content == (
        {"type": "text", "text": "Taco Spot is "},
        {"type": "fallback", "from": {"model": "claude-sonnet-5-5"}, "to": {"model": "claude-sonnet-5"}},
        {"type": "text", "text": "open late."},
    )
    assert reply.usage == (
        TokenUsage("claude-sonnet-5", 7, 2),  # names no model: the costlier of the two, here the fallback
        TokenUsage("claude-sonnet-5", 7, 9, cache_read_tokens=1),
    )


def test_the_echo_keeps_text_and_markers_before_the_boundary_and_everything_after() -> None:
    """#494: each ``fallback`` marker goes back where it was; the API checks thinking by it."""
    blocks: list[dict[str, object]] = [
        {"type": "thinking", "thinking": "", "signature": "a"},
        {"type": "tool_use", "id": "toolu_0", "name": "x", "input": {}},
        {"type": "text", "text": "Partial "},
        {"type": "fallback", "from": {"model": "a"}, "to": {"model": "b"}},
        {"type": "text", "text": "more "},
        {"type": "fallback", "from": {"model": "b"}, "to": {"model": "c"}},
        {"type": "thinking", "thinking": "", "signature": "c"},
        {"type": "tool_use", "id": "toolu_1", "name": "x", "input": {}},
    ]
    assert echoed_content(blocks) == blocks[2:]
    assert echoed_content(blocks[3:]) == blocks[3:]  # declined before any output


@pytest.mark.parametrize("kinds", [("thinking", "text", "tool_use"), ("thinking", "text"), ("text",), ()])
def test_without_a_fallback_the_echo_is_the_blocks_unchanged(kinds: tuple[str, ...]) -> None:
    examples: dict[str, dict[str, object]] = {
        "thinking": {"type": "thinking", "thinking": "", "signature": "sig"},
        "text": {"type": "text", "text": "Let me look."},
        "tool_use": {"type": "tool_use", "id": "toolu_1", "name": "look_up_catalog_items", "input": {}},
    }
    blocks = [examples[kind] for kind in kinds]
    assert echoed_content(blocks) == blocks


def beta_message(
    content: list[dict[str, Any]],
    usage: dict[str, Any],
    *,
    model: str = "claude-sonnet-5-5",
    stop_reason: str = "end_turn",
) -> BetaMessage:
    return BetaMessage.model_validate(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": usage,
        }
    )


def test_an_unexpected_iteration_is_priced_counted_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    attempt = {"input_tokens": 50, "output_tokens": 5, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    message = beta_message(
        [{"type": "text", "text": "Hi."}],
        {
            "input_tokens": 50,
            "output_tokens": 5,
            "iterations": [{"type": "compaction", **attempt}, {"type": "message", **attempt}],
        },
        model="claude-opus-5-5",
    )
    reply = to_reply(message, requested="claude-opus-5-5")
    # Neither names a model: the costliest of Opus 5.5, its fallbacks (Opus 5, Opus 4.8), and the message's.
    assert reply.usage == (TokenUsage("claude-opus-5", 50, 5), TokenUsage("claude-opus-5", 50, 5))
    [error] = [r for r in caplog.records if r.levelname == "ERROR"]
    assert error.getMessage() == "assistant reply has an unexpected iteration"
    assert error.iteration_type == "compaction"


@pytest.mark.parametrize(
    ("status", "billed"),
    [(400, False), (401, False), (429, False), (529, False), (408, True), (502, True), (504, True)],
)
async def test_an_error_answer_is_billed_only_when_it_may_have_run(status: int, billed: bool) -> None:
    calls: list[int] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        body = {"type": "error", "error": {"type": "x", "message": "no"}}
        return httpx2.Response(status, json=body, headers={"request-id": "req_test_123"})

    with pytest.raises(ModelCallFailed) as failed:
        await client_for(handler).create(REQUEST, time_left=TIMEOUT_SECONDS)
    assert failed.value.maybe_billed is billed
    assert failed.value.status == status and failed.value.request_id == "req_test_123"
    assert failed.value.log_fields()["anthropic_request_id"] == "req_test_123"
    assert failed.value.log_fields()["detail"] == "x: no"  # why, such as the field a 400 names
    assert calls == [1]  # never retried


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        (
            {"type": "error", "error": {"type": "invalid_request_error", "message": "tools: too\n many"}},
            "invalid_request_error: tools: too many",
        ),
        ({"error": {"message": "m" * 400}}, "m" * 300),
        (
            {"error": {"type": "invalid_request_error", "message": "messages.2.content: bad value 'Sam ate at Joe's'"}},
            "invalid_request_error: messages.2.content: bad value …",
        ),
        (
            {"error": {"message": 'field "secret words" and `more` here, then "unclosed tail'}},
            "field …",
        ),
        ({"error": {"message": "tools.3: name \u2018Sam\u2019"}}, "tools.3: name …"),
        ({"error": "flat"}, ""),
        ("not json", ""),
        (None, ""),
    ],
)
def test_the_error_detail_is_one_clipped_line(body: object, detail: str) -> None:
    assert error_detail(body) == detail


async def test_an_error_mid_stream_may_have_been_billed() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        start = sse([], start_usage={"input_tokens": 7, "output_tokens": 1}, end_usage={"output_tokens": 1})
        broken = start.split("event: message_delta")[0] + _event(
            "error", {"error": {"type": "overloaded_error", "message": "Overloaded"}}
        )
        return streamed(broken)

    with pytest.raises(ModelCallFailed) as failed:
        await client_for(handler).create(REQUEST, time_left=TIMEOUT_SECONDS)
    assert failed.value.maybe_billed is True


@pytest.mark.parametrize(
    ("error", "billed", "kind"),
    [
        (httpx2.ConnectError, False, "APIConnectionError"),
        (httpx2.ConnectTimeout, False, "APITimeoutError"),
        (httpx2.PoolTimeout, False, "APITimeoutError"),
        (httpx2.RemoteProtocolError, True, "APIConnectionError"),
        (httpx2.ReadError, True, "APIConnectionError"),
        (httpx2.WriteError, True, "APIConnectionError"),
        (httpx2.ReadTimeout, True, "APITimeoutError"),
        (httpx2.WriteTimeout, True, "APITimeoutError"),
    ],
)
async def test_a_lost_connection_is_billed_unless_it_never_opened(
    error: type[httpx2.TransportError], billed: bool, kind: str
) -> None:
    """Only a connection that never opened proves nothing was sent (#518), and only because the
    request is never retried: an earlier try could have been sent."""
    calls: list[int] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        raise error("gone", request=request)

    with pytest.raises(ModelCallFailed) as failed:
        await client_for(handler).create(REQUEST, time_left=TIMEOUT_SECONDS)
    assert failed.value.maybe_billed is billed and failed.value.error_type == kind
    assert calls == [1]


@pytest.mark.parametrize("ends_before", ["event: content_block_stop", "event: message_delta"])
async def test_a_reply_that_stops_early_without_an_error_may_have_been_billed(ends_before: str) -> None:
    """The stream ends cleanly before the model said why it stopped, so its usage is only what
    the message began with (#518)."""
    usage = {"input_tokens": 7, "output_tokens": 1}
    whole = sse([{"type": "text", "text": "Try the"}], start_usage=usage, end_usage={"output_tokens": 900})

    def handler(request: httpx2.Request) -> httpx2.Response:
        return streamed(whole.split(ends_before)[0])

    with pytest.raises(ModelCallFailed) as failed:
        await client_for(handler).create(REQUEST, time_left=TIMEOUT_SECONDS)
    assert failed.value.maybe_billed is True and failed.value.error_type == "cut-off reply"


async def test_a_reply_that_cant_be_read_may_have_been_billed(monkeypatch: pytest.MonkeyPatch) -> None:
    from dinnerbell.services.assistant import anthropic_client

    def unreadable(message: object) -> object:
        raise ValueError("unexpected shape")

    monkeypatch.setattr(anthropic_client, "to_reply", unreadable)

    def handler(request: httpx2.Request) -> httpx2.Response:
        return streamed(sse([], start_usage={"input_tokens": 1, "output_tokens": 1}, end_usage={"output_tokens": 1}))

    with pytest.raises(ModelCallFailed) as failed:
        await client_for(handler).create(REQUEST, time_left=TIMEOUT_SECONDS)
    assert failed.value.maybe_billed is True and failed.value.error_type == "unreadable reply"


async def test_a_calls_timeout_never_passes_the_clients_own() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        usage = {"input_tokens": 1, "output_tokens": 1}
        return streamed(sse([{"type": "text", "text": "Hi."}], start_usage=usage, end_usage={"output_tokens": 1}))

    client = client_for(handler)
    await client.create(REQUEST, time_left=TIMEOUT_SECONDS * 10)
    await client.close()
    assert [r.extensions["timeout"]["read"] for r in seen] == [TIMEOUT_SECONDS]
    assert [r.extensions["timeout"]["connect"] for r in seen] == [CONNECT_SECONDS]


# Events, for a reply streamed into Slack (#266) ---------------------------------------------------


class Heard:
    """A ``ReplyStream`` that keeps what ``CallText`` passes on."""

    cut = Cut.LINES

    def __init__(self) -> None:
        self.pieces: list[str] = []
        self.tool_rounds = 0
        self.calls: list[int] = []

    def call_started(self, drafts: int) -> None:
        self.calls.append(drafts)

    def more(self, text: str) -> None:
        self.pieces.append(text)

    def tool_round(self) -> None:
        self.tool_rounds += 1


FALLBACK_USAGE = {
    "output_tokens": 9,
    "iterations": [
        {"type": "message", "input_tokens": 7, "output_tokens": 2},
        {"type": "fallback_message", "model": "claude-sonnet-5", "input_tokens": 7, "output_tokens": 9},
    ],
}


async def test_a_mid_stream_fallback_streams_the_same_text_as_the_reply() -> None:
    """The declined model's text and the fallback model's both stay in the reply
    (``echoed_content``), joined as the reply joins text blocks: what's streamed is the same."""
    declined = "\n".join(f"Line {n} from the first model, about noodle bowls." for n in range(4)) + "\nand "
    blocks = [
        {"type": "thinking", "thinking": "", "signature": "sig-declined"},
        {"type": "text", "text": declined},
        {"type": "fallback", "from": {"model": "claude-sonnet-5-5"}, "to": {"model": "claude-sonnet-5"}},
        {"type": "text", "text": "the rest\nfrom the fallback model, with more lines.\nDone."},
    ]
    body = sse(blocks, start_usage={"input_tokens": 7, "output_tokens": 1}, end_usage=FALLBACK_USAGE)
    heard = Heard()
    events = CallText(heard, lambda text: text)
    reply = await client_for(lambda request: streamed(body)).create(REQUEST, time_left=TIMEOUT_SECONDS, events=events)
    whole = _reply_text(reply.content)
    shown = "".join(heard.pieces)
    assert shown and whole.startswith(shown)  # all of it a prefix of the reply, the hop included
    assert "the rest" in shown  # it went on across the hop
    assert heard.tool_rounds == 0


async def test_a_tool_call_after_held_text_says_so_and_before_it_says_nothing() -> None:
    long = "\n".join(f"Let me look that up, line {n}, with enough words to pass the hold." for n in range(4))
    for text, rounds in (("Let me check.", 0), (long, 1)):
        blocks = [{"type": "text", "text": text}, {"type": "tool_use", "id": "toolu_1", "name": "find", "input": {}}]
        body = sse(blocks, start_usage={"input_tokens": 7, "output_tokens": 1}, end_usage={"output_tokens": 3})
        heard = Heard()
        await client_for(lambda request, body=body: streamed(body)).create(
            REQUEST, time_left=TIMEOUT_SECONDS, events=CallText(heard, lambda text: text)
        )
        assert heard.tool_rounds == rounds
        assert bool(heard.pieces) == bool(rounds)  # a short preface is never shown


async def test_a_listener_that_breaks_never_breaks_the_call(caplog: pytest.LogCaptureFixture) -> None:
    class Broken:
        def text_started(self) -> None:
            raise RuntimeError("boom")

        def text(self, delta: str) -> None:
            raise AssertionError("never called again")

        def tool_started(self) -> None:
            raise AssertionError("never called again")

    body = sse([{"type": "text", "text": "Hello."}], start_usage={"input_tokens": 1}, end_usage={"output_tokens": 1})
    reply = await client_for(lambda request: streamed(body)).create(REQUEST, time_left=5.0, events=Broken())
    assert reply.content == ({"type": "text", "text": "Hello."},)
    assert "assistant reply listener broke" in caplog.text


async def test_the_anthropic_client_ignores_proxy_and_ca_variables(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """#328: like pushes, menu links, and the weather, the assistant goes straight to Anthropic,
    verified against the bundled certificate authorities, and never follows a redirect. The
    SDK's default client would mount a proxy transport for ``HTTPS_PROXY``."""
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))  # would fail to load if read
    model = AnthropicModelClient(SecretStr(KEY))
    try:
        http = model._client._client  # private in anthropic 2.7: the SDK's HTTP client
        assert isinstance(http, httpx2.AsyncClient)
        assert http.trust_env is False
        assert http.follow_redirects is False
        assert not http._mounts  # private in httpx2: no proxy transport for any URL
        trusted = http._transport._pool._ssl_context  # private in httpx2 and httpcore2
        bundled = ssl.create_default_context(cafile=certifi.where())
        # httpx2's default is the system's store (truststore on macOS), not certifi.
        assert trusted.get_ca_certs() == bundled.get_ca_certs()
    finally:
        await model.close()
