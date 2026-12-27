# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stats > Recap and the monthly recap's push (#507, FR-40): the newest months that had meals,
for members, and a push on the first to each device of a member on the web app."""

from __future__ import annotations

import html
import json
import re
from collections.abc import AsyncIterator
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from dinnerbell.config import Settings
from dinnerbell.db.meals import household_settings
from dinnerbell.db.push import WEB_APP_SETTING
from dinnerbell.db.repositories import HouseholdRepository
from dinnerbell.domain.badges import BadgeKey, Tier
from dinnerbell.domain.events import Slot
from dinnerbell.domain.members import NotifyVia
from dinnerbell.services import meals, recap
from dinnerbell.services.database import Database, open_database
from dinnerbell.services.errors import Forbidden
from dinnerbell.services.meals import MealInput
from tests.conftest import ADMIN_EMAIL, invite, sign_in
from tests.support.calls import House, furnish, make_house
from tests.support.clock import FakeClock
from tests.support.fake_oidc import FakeProvider
from tests.support.web import add_item
from tests.test_auth_flow import member
from tests.test_badge_news import CHICAGO, NOV_1_MORNING, october, recapped
from tests.test_badges_web import award
from tests.test_coordinator import add_guest
from tests.test_history_edit import web_manual
from tests.test_push import FakeSender, device, devices, drain, queued, switch


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def database(migrated: Settings) -> AsyncIterator[Database]:
    database = open_database(migrated.async_database_url)
    yield database
    await database.close()


@pytest.fixture
async def house(database: Database, clock: FakeClock, migrated: Settings) -> House:
    return await furnish(await make_house(database.sessionmaker, clock, migrated.admin_email))


async def ate(house: House, day: date) -> None:
    """Sam logged Siam Garden for dinner on ``day``."""
    async with house.sessionmaker() as db:
        meal = MealInput(day, Slot.DINNER, house.items["Siam Garden"].id, frozenset({house["Sam"].id}))
        await meals.log_meal(db, house["Sam"], meal, today=house.clock().date(), now=house.clock())


async def months(house: House, who: str = "Sam") -> list[tuple[date, int]]:
    async with house.sessionmaker() as db:
        return [(r.month, r.meals) for r in await recap.recent(db, house[who], house.household, now=house.clock())]


async def via(house: House, name: str, choice: NotifyVia) -> None:
    async with house.sessionmaker() as db:
        await db.execute(
            text("UPDATE member SET slack_user_id = :s, notify_via = :v WHERE id = :id"),
            {"s": f"U{house[name].id}", "v": choice.value, "id": house[name].id},
        )
        await db.commit()


# The tab -----------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_the_newest_six_months_with_meals_newest_first(house: House) -> None:
    assert await months(house) == []
    for month in (1, 2, 3, 5, 6, 8, 9):  # none in April or July
        await ate(house, date(2026, month, 28))
    await ate(house, date(2026, 9, 1))
    await ate(house, date(2026, 10, 1))  # this month isn't over
    assert await months(house) == [
        (date(2026, 9, 1), 2),
        *((date(2026, month, 1), 1) for month in (8, 6, 5, 3, 2)),
    ]
    house.clock.now = datetime(2026, 11, 1, 0, 1, tzinfo=CHICAGO)
    assert (await months(house))[0] == (date(2026, 10, 1), 1)
    guest = await add_guest(house, "Jo")
    async with house.sessionmaker() as db:
        with pytest.raises(Forbidden):
            await recap.recent(db, guest, house.household, now=house.clock())


@pytest.mark.anyio
async def test_a_month_reads_the_same_as_the_one_slack_posts(house: House) -> None:
    """A later month's meals change nothing in an earlier one's recap."""
    await october(house)
    house.clock.now = NOV_1_MORNING
    async with house.sessionmaker() as db:
        posted = await recap.build(db, house.household.id, date(2026, 10, 1), CHICAGO)
    house.clock.now = NOV_1_MORNING + timedelta(days=35)
    await ate(house, date(2026, 11, 20))
    async with house.sessionmaker() as db:
        november, first = await recap.recent(db, house["Sam"], house.household, now=house.clock())
    assert first == posted and november.meals == 1


def shown(client: TestClient) -> str:
    return client.get("/stats/recap").text


def test_the_page_opens_the_newest_month(
    client: TestClient, provider: FakeProvider, migrated: Settings, clock: FakeClock
) -> None:
    sign_in(client, provider)
    add_item(client, "Siam Garden")
    web_manual(client, migrated)  # October 22
    assert "No recap yet." in shown(client)
    clock.advance(timedelta(days=12))
    page = shown(client)
    assert '<details class="card" id="recap-2026-10" open>' in page and "No recap yet." not in page
    assert '<a href="/stats/recap" aria-current="page">Recap</a>' in page
    said = " ".join(html.unescape(re.sub(r"<[^>]*>", " ", page)).split())
    assert "October in review Together you put 1 meal on the table. Cuisines Thai" in said
    assert "New in the catalog Siam Garden" in said
    assert "in review" not in client.get("/stats/household").text


def test_the_page_shows_every_badge_each_member_earned_that_month(
    client: TestClient, provider: FakeProvider, migrated: Settings, clock: FakeClock
) -> None:
    sign_in(client, provider)
    add_item(client, "Siam Garden")
    web_manual(client, migrated)  # October 22
    alex = member(migrated, ADMIN_EMAIL).id
    everything = list(BadgeKey)  # more than the six a post names before it says "more"
    for key in everything:
        award(migrated, alex, key.value, Tier.BRONZE, at=datetime(2026, 10, 20, 18, tzinfo=CHICAGO))
    award(migrated, alex, "chef", Tier.GOLD, at=datetime(2026, 10, 21, 18, tzinfo=CHICAGO))
    award(migrated, alex, "scout", Tier.DIAMOND, at=datetime(2026, 11, 1, 0, 30, tzinfo=CHICAGO))  # November's
    assert invite(client, "kim@example.com", "Kim").status_code == 303
    kim = member(migrated, "kim@example.com").id
    award(migrated, kim, "gambler", Tier.FIRST, at=datetime(2026, 10, 20, 18, tzinfo=CHICAGO))
    clock.advance(timedelta(days=12))
    page = shown(client)
    chips = re.findall(r'<span class="badge-name">(.*?)</span>', page)
    assert chips[0] == "Chef · Gold" and len(chips) == len(everything) + 1  # the highest tier, first and once
    assert "Scout · Bronze" in chips and page.count('<svg class="badge-svg ') == len(chips)
    assert re.findall(r"<li><strong>Kim</strong>.*?</li>", page, re.S)[0].count("badge-name") == 1
    assert "Badges earned" in page and "earned badges too" not in page


# The push ----------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_the_first_pushes_to_members_on_the_web_app_or_both(house: House) -> None:
    await switch(house, True)
    await october(house)
    await via(house, "Sam", NotifyVia.BOTH)
    await via(house, "Lee", NotifyVia.SLACK)
    await add_guest(house, "Jo")
    for name in ("Alex", "Sam", "Lee", "Jo"):
        await device(house, name)
    before = len(await queued(house))
    house.clock.now = NOV_1_MORNING
    assert await recapped(house) == 1
    assert await recapped(house) == 0
    assert sorted(row[0] for row in (await queued(house))[before:]) == ["Alex", "Sam"]
    sender = FakeSender()
    await drain(house, sender)
    said = [json.loads(payload)["notification"] for _, payload, *_ in sender.sent]
    recaps = [s for s in said if s["title"] == "October in review"]
    assert len(recaps) == 2 and recaps[0]["navigate"].endswith("/stats/recap")
    assert recaps[0]["body"] == "Together you put 3 meals on the table. See the recap." and "tag" not in recaps[0]


@pytest.mark.anyio
async def test_a_recap_push_a_day_late_isnt_sent(house: House) -> None:
    await switch(house, True)
    await october(house)
    await device(house, "Alex")
    house.clock.now = NOV_1_MORNING
    assert await recapped(house) == 1
    house.clock.advance(timedelta(hours=25))
    sender = FakeSender()
    await drain(house, sender)
    ((_, _, error, sent, closed),) = await queued(house)
    assert sender.sent == [] and closed and not sent
    assert error is not None and error.startswith("expired")


@pytest.mark.anyio
async def test_no_push_without_meals_or_with_the_web_app_off(house: House) -> None:
    await switch(house, True)
    await device(house, "Alex")
    house.clock.now = datetime(2026, 11, 1, 9, 0, tzinfo=CHICAGO)
    assert await recapped(house) == 0 and await queued(house) == []
    await ate(house, date(2026, 11, 1))
    async with house.sessionmaker() as db:  # the switch alone: turning it off in Admin deletes devices too
        settings = await household_settings(db, house.household.id)
        await HouseholdRepository(db).update_settings(house.household.id, settings | {WEB_APP_SETTING: False})
        await db.commit()
    assert await devices(house)
    house.clock.now = datetime(2026, 12, 1, 9, 0, tzinfo=CHICAGO)
    assert await recapped(house) == 1 and await queued(house) == []
