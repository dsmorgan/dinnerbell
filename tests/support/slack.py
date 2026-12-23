# SPDX-License-Identifier: AGPL-3.0-or-later
"""A household wired to a ``SlackConnection`` over ``FakeSlack``: drive the scheduler, drain
the outbox through ``SlackChannel``, and press buttons as Slack users."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from slack_bolt.response import BoltResponse

from dinnerbell.channels.slack import ids
from dinnerbell.channels.slack.connection import SlackConnection
from dinnerbell.db.repositories import MemberRepository
from dinnerbell.services import outbox
from dinnerbell.services.health import SlackState, schema_revision
from tests.support.calls import House
from tests.support.fake_slack import (
    APP_TOKEN,
    BOT_TOKEN,
    CHANNEL,
    TEAM,
    FakeSlack,
    FakeSocket,
    block_action,
    home_opened,
    message_event,
    send,
    slash,
    view_submission,
)

BASE_URL = "https://dinnerbell.test"
SLACK_IDS = {"Alex": "U01ALEX", "Sam": "U02SAM", "Kim": "U03KIM", "Lee": "U04LEE"}


async def link(house: House, name: str, slack_id: str | None) -> None:
    async with house.sessionmaker() as db:
        await MemberRepository(db).update(house.household.id, house[name].id, house.clock(), slack_user_id=slack_id)
        await db.commit()
    await house.refresh(name)


def fake_import_link(draft_id: int, member_id: int) -> str:
    """A catalog draft's import link, shaped as the web's but unsigned: for tests that only look."""
    return f"{BASE_URL}/catalog/import/draft?t=draft-{draft_id}-member-{member_id}"


def connection(
    house: House, fake: FakeSlack, *, team_id: str | None = TEAM, state: SlackState | None = None, **options: Any
) -> SlackConnection:
    """``options`` go to ``SlackConnection``, such as ``command`` and ``instance_label``. With
    the assistant, ``import_link`` defaults to ``fake_import_link``."""
    if options.get("assistant") is not None:
        options.setdefault("import_link", fake_import_link)
    conn = SlackConnection(
        bot_token=BOT_TOKEN,
        app_token=APP_TOKEN,
        channel_id=CHANNEL,
        team_id=team_id,
        base_url=BASE_URL,
        sessionmaker=house.sessionmaker,
        clock=house.clock,
        state=state or SlackState(),
        web_client=fake,
        webhook=fake.webhook,
        socket_factory=FakeSocket,
        **({"schema_revision": schema_revision()} | options),
    )
    conn.badge_files.pause = no_pause  # badge art waits and retries without real time passing
    house.closers.append(conn.stop)  # the socket's connect task and any work left: see House.close
    return conn


async def until(check: Callable[[], object], doing: Callable[[], object] = str) -> None:
    """Wait for ``check``, 10 seconds at most; ``doing`` says what had happened by then. It pauses
    between checks: on Linux, a loop that never does can keep SQLite's thread waiting for its turn."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 10
    while not check():
        assert loop.time() < deadline, f"timed out {doing()}"
        await asyncio.sleep(0.005)


async def no_pause(seconds: float) -> None:
    await asyncio.sleep(0)


@dataclass
class Slack:
    house: House
    fake: FakeSlack
    conn: SlackConnection

    async def drain(self) -> outbox.DrainResult:
        result = await outbox.drain(self.house.sessionmaker, self.conn.channel, self.house.clock)
        await self.conn.badge_files.idle()  # the composite pictures a delivery starts in the background
        return result

    async def until_called(self, method: str) -> None:
        """Wait for the app to call ``method``, or fail with the calls it made instead."""
        await until(lambda: self.fake.of(method), lambda: self.fake.methods)

    async def _send(self, kind: str, payload: dict[str, Any]) -> BoltResponse:
        response = await send(self.conn.app, kind, payload)
        for _ in range(3):  # Bolt runs auto-acknowledged event listeners in its own future
            await asyncio.sleep(0)
        await self.conn.interactions.settle()
        await self.conn.badge_files.idle()  # and the pictures a Home view starts
        return response

    async def click(self, who: str, action_id: str, value: str | None, **kwargs: Any) -> BoltResponse:
        return await self._send("interactive", block_action(SLACK_IDS.get(who, who), action_id, value, **kwargs))

    async def choose(self, who: str, value: str, **kwargs: Any) -> BoltResponse:
        """Pick the ⋯ menu option with ``value`` on a call or decision message."""
        payload = block_action(SLACK_IDS.get(who, who), ids.CALL_MENU, None, selected=value, **kwargs)
        return await self._send("interactive", payload)

    async def submit(
        self,
        who: str,
        callback_id: str,
        values: dict[str, Any],
        event_id: int,
        *,
        origin: ids.ViewOrigin | None = None,
        **kwargs: Any,
    ) -> BoltResponse:
        """``origin`` is the modal's metadata; by default, opened in the channel."""
        metadata = (origin or ids.ViewOrigin(event_id, CHANNEL)).encode()
        payload = view_submission(SLACK_IDS.get(who, who), callback_id, values, metadata, **kwargs)
        return await self._send("interactive", payload)

    async def command(self, who: str, text: str, **kwargs: Any) -> BoltResponse:
        return await self._send("slash_commands", slash(SLACK_IDS.get(who, who), text, **kwargs))

    async def dm(self, who: str, text: str, **kwargs: Any) -> BoltResponse:
        """A direct message to Dinnerbell from ``who``, in their DM (``D`` plus their ID's rest)."""
        user = SLACK_IDS.get(who, who)
        options: dict[str, Any] = {"channel": "D" + user[1:]} | kwargs
        return await self._send("events_api", message_event(user, text, **options))

    async def mention(self, who: str, text: str, **kwargs: Any) -> BoltResponse:
        """A message in the household channel that mentions Dinnerbell (``app_mention``)."""
        options: dict[str, Any] = {"kind": "app_mention", "channel": CHANNEL, "channel_type": None} | kwargs
        return await self._send("events_api", message_event(SLACK_IDS.get(who, who), text, **options))

    async def open_home(self, who: str, **kwargs: Any) -> BoltResponse:
        return await self._send("events_api", home_opened(SLACK_IDS.get(who, who), **kwargs))

    def ephemerals(self, who: str) -> list[str]:
        user = SLACK_IDS.get(who, who)
        return [c.args["text"] for c in self.fake.of("chat.postEphemeral") if c.args["user"] == user]

    def cards(self, who: str) -> list[dict[str, Any]]:
        """Every Your answer card shown to ``who``, posted or replacing one, in order. Each is
        the message payload: ``text`` and ``blocks``, and ``replace_original`` when replaced."""
        user = SLACK_IDS.get(who, who)
        found: list[dict[str, Any]] = []
        for call in self.fake.calls:
            if call.method == "chat.postEphemeral" and call.args["user"] == user and call.args.get("blocks"):
                found.append({"text": call.args["text"], "blocks": call.args["blocks"]})
            elif call.method == "response_url":
                found.append(call.args)
        return found

    async def tap_card(self, who: str, action_id: str, card: dict[str, Any], **kwargs: Any) -> BoltResponse:
        """Press ``action_id`` on ``card`` (from ``cards``), with the value the card gave it. A
        card is an ephemeral; pass ``ephemeral=False`` for a reminder."""
        (value,) = [
            e["value"]
            for b in card["blocks"]
            if b["type"] == "actions"
            for e in b["elements"]
            if e["action_id"] == action_id
        ]
        return await self.click(who, action_id, value, **{"ephemeral": True, **kwargs})

    def last_home(self, who: str) -> dict[str, Any]:
        user = SLACK_IDS.get(who, who)
        views = [c.args["view"] for c in self.fake.of("views.publish") if c.args["user_id"] == user]
        assert views, f"no Home published for {who}"
        view: dict[str, Any] = views[-1]
        return view


async def wire(house: House, *, linked: tuple[str, ...] = ("Alex", "Sam", "Kim", "Lee"), **options: Any) -> Slack:
    for name in linked:
        await link(house, name, SLACK_IDS[name])
    fake = FakeSlack()
    conn = connection(house, fake, **options)
    assert await conn.run_once()
    fake.clear()
    return Slack(house, fake, conn)
