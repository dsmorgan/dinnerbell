# SPDX-License-Identifier: AGPL-3.0-or-later
"""A household without Slack (#503): it starts with no Slack and no sign-in provider, its admin
signs in with a code from ``dinnerbell admin code``, everyone is reached in the web app, and no
page mentions Slack. Removing Slack keeps every link and choice for when it's back."""

from __future__ import annotations

import asyncio
import html
import logging
import re
import sqlite3
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from dinnerbell import main as cli
from dinnerbell.config import Settings
from dinnerbell.db.meals import household_settings
from dinnerbell.db.models import AuditRow, SignInCodeRow
from dinnerbell.db.push import WEB_APP_SETTING
from dinnerbell.db.repositories import MemberRepository
from dinnerbell.domain.members import InvalidMemberInput, Member, MemberRuleViolation, NotifyVia, notify_choices
from dinnerbell.services import outbox, push, sign_in_codes, web_app
from dinnerbell.services.database import Database, open_database
from dinnerbell.services.errors import NotFound
from dinnerbell.web.signing import derive_key
from tests.conftest import ADMIN_EMAIL, BASE_URL, CODES_ONLY, NO_SLACK, SECRET_KEY, invite, page, sign_in
from tests.support.calls import House, RecordingChannel, dinner_id, furnish, make_house
from tests.support.clock import FakeClock
from tests.support.fake_oidc import FakeProvider
from tests.support.web import add_item, submit
from tests.test_auth_flow import SESSION_COOKIE, member, rows
from tests.test_coordinator import add_guest, open_dinner
from tests.test_history_edit import web_manual
from tests.test_push import device, queued, switch
from tests.test_sign_in_codes import admin_code, redeem
from tests.test_sign_in_codes import device as browser
from tests.test_web_app_delivery import a_call, remind

CODE_KEY = derive_key(SECRET_KEY, "sign-in-code")
codes_only = pytest.mark.parametrize("settings_overrides", [CODES_ONLY], ids=["codes only"])
no_slack = pytest.mark.parametrize("settings_overrides", [NO_SLACK], ids=["no Slack"])


def host_code(settings: Settings, clock: FakeClock, email: str = ADMIN_EMAIL) -> str:
    """The code ``dinnerbell admin code`` prints, made while the app runs."""

    async def make() -> str:
        database = open_database(settings.async_database_url)
        try:
            async with database.sessionmaker() as db:
                return (await sign_in_codes.create_admin_code(db, email, key=CODE_KEY, now=clock())).code
        finally:
            await database.close()

    return asyncio.run(make())


def execute(settings: Settings, sql: str) -> None:
    engine = create_engine(settings.sync_database_url)
    try:
        with engine.begin() as connection:
            connection.execute(text(sql))
    finally:
        engine.dispose()


@pytest.fixture
def admin(client: TestClient, migrated: Settings, clock: FakeClock) -> TestClient:
    """The first admin, signed in with a code from the host."""
    return redeem(client, host_code(migrated, clock))


# Signing in --------------------------------------------------------------------------------------


@codes_only
def test_a_new_household_starts_and_its_admin_signs_in_with_a_code(
    client: TestClient, migrated: Settings, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    assert client.get("/healthz").json()["status"] == "ok"
    signed_out = client.get("/", follow_redirects=True)
    assert 'href="/auth/code"' in signed_out.text and "/auth/login" not in signed_out.text
    assert "Slack" not in signed_out.text
    logged = "\n".join(record.getMessage() for record in caplog.get_records("setup"))
    assert "to get the first code, run dinnerbell admin code EMAIL" in logged and ADMIN_EMAIL not in logged
    code = host_code(migrated, clock)
    redeem(client, code)
    assert client.get("/admin/members").status_code == 200
    assert SESSION_COOKIE in client.cookies
    (made,) = [a for a in rows(migrated, AuditRow) if a.action == "member.sign_in_code_created"]
    assert made.actor_member_id is None and code not in str(made.payload)
    assert rows(migrated, SignInCodeRow)[0].created_by is None
    assert code not in caplog.text and ADMIN_EMAIL not in caplog.text


@codes_only
def test_the_provider_routes_lead_to_a_code_or_nowhere(client: TestClient) -> None:
    login = client.get("/auth/login")
    assert login.status_code == 303 and login.headers["location"] == "/auth/code"
    assert client.get("/auth/callback", params={"code": "x", "state": "y"}).status_code == 404


@codes_only
def test_the_web_app_cant_be_turned_off(admin: TestClient, migrated: Settings) -> None:
    shown = page(admin.get("/admin/web-app"))
    assert "The web app is always on" in shown and "Turn on the web app" not in shown
    refused = submit(admin, "/admin/web-app")
    assert refused.status_code == 400 and web_app.ALWAYS_ON in page(refused)
    assert admin.get("/app").status_code == 200


@no_slack
def test_with_a_provider_both_ways_in_show_and_the_switch_stays(client: TestClient, provider: FakeProvider) -> None:
    signed_out = client.get("/", follow_redirects=True).text
    assert "/auth/login" in signed_out and "/auth/code" in signed_out  # a new household starts with it on
    sign_in(client, provider)
    shown = page(client.get("/admin/web-app"))
    assert "Turn on the web app" in shown and "Dinnerbell sends no notifications" in shown
    assert "Nobody hears about meals" not in page(client.get("/"))
    assert submit(client, "/admin/web-app").status_code == 303
    assert client.get("/app").status_code == 404
    assert "Nobody hears about meals" in page(client.get("/"))
    assert "The web app is off, so Dinnerbell sends no reminders." in page(client.get("/preferences"))


def test_an_install_with_slack_starts_with_the_web_app_off(client: TestClient, provider: FakeProvider) -> None:
    assert client.get("/app").status_code == 404
    sign_in(client, provider)
    assert "Nobody hears about meals" not in page(client.get("/"))


# Pages -------------------------------------------------------------------------------------------


@codes_only
def test_no_page_mentions_slack(admin: TestClient, migrated: Settings) -> None:
    assert "Dinnerbell sends nothing to this email" in page(admin.get("/admin/members"))
    invite(admin, "sam@example.com", "Sam")
    sam_id = member(migrated, "sam@example.com").id
    execute(migrated, "UPDATE member SET slack_user_id = 'U0' || id, notify_via = 'slack'")  # left from before
    started = submit(admin, "/events", {"slot": "lunch", "day": "2026-10-24", "post_now": "1"})
    assert started.status_code == 303
    sam = redeem(browser(admin), admin_code(admin, sam_id))
    admin_pages = [
        "/admin/members",
        f"/admin/members/{sam_id}",
        f"/admin/members/{sam_id}/preferences",
        "/admin/web-app",
        "/admin/schedule",
        "/admin/badges",
    ]
    everyones = ["/", "/history", "/stats", "/stats/household", "/catalog", "/schedule", "/preferences", "/app"]
    everyones.append(started.headers["location"])
    for browser_, paths in ((admin, [*admin_pages, *everyones]), (sam, everyones)):
        for path in paths:
            response = browser_.get(path)
            assert response.status_code == 200, path
            shown = re.sub(r"<[^>]*>", " ", page(response))
            assert "Slack" not in shown, (path, shown[max(0, shown.find("Slack") - 80) :][:160])
    health = page(admin.get("/admin/health"))
    assert re.search(r"<dt>Slack</dt><dd>\s*Not set up", health) and "Slack notifications that failed" not in health


def recap_of(client: TestClient) -> str:
    found = re.search(r'id="recap".*?</section>', client.get("/stats/household").text, re.DOTALL)
    return " ".join(re.sub(r"<[^>]*>", " ", html.unescape(found.group())).split()) if found else ""


@codes_only
def test_stats_shows_last_months_recap(admin: TestClient, migrated: Settings, clock: FakeClock) -> None:
    """It's on the Household tab, once a month has meals (FR-40)."""
    add_item(admin, "Siam Garden")
    web_manual(admin, migrated)
    assert recap_of(admin) == ""  # September had none
    clock.advance(timedelta(days=12))
    shown = recap_of(admin)
    assert "October in review" in shown and "Together you put 1 meal on the table." in shown
    assert "Cuisines Thai" in shown and "New in the catalog Siam Garden" in shown


def test_with_slack_stats_shows_the_recap_too(
    client: TestClient, provider: FakeProvider, migrated: Settings, clock: FakeClock
) -> None:
    sign_in(client, provider)
    add_item(client, "Siam Garden")
    web_manual(client, migrated)
    clock.advance(timedelta(days=12))
    assert "October in review" in recap_of(client)


# Who Slack reaches ---------------------------------------------------------------------------------


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def without(migrated: Settings) -> AsyncIterator[Database]:
    """The database as an install without Slack opens it."""
    database = open_database(migrated.async_database_url, slack_off=True)
    yield database
    await database.close()


@pytest.fixture
async def house(without: Database, clock: FakeClock, migrated: Settings) -> House:
    """Slack was removed: Kim and Jo, a guest, are still linked, and Kim had chosen Slack only."""
    house = await furnish(await make_house(without.sessionmaker, clock, migrated.admin_email))
    await add_guest(house, "Jo")
    async with without.sessionmaker() as db:
        await db.execute(text("UPDATE member SET slack_user_id='U03KIM', notify_via='slack' WHERE display_name='Kim'"))
        await db.execute(text("UPDATE member SET slack_user_id='U04JO' WHERE display_name='Jo'"))
        await db.commit()
    await switch(house, True)
    return house


async def named(database: Database, house: House, name: str) -> Member:
    async with database.sessionmaker() as db:
        (found,) = [m for m in await MemberRepository(db).list(house.household.id) if m.display_name == name]
    return found


@pytest.mark.anyio
async def test_links_and_choices_wait_for_slack_to_come_back(
    house: House, without: Database, migrated: Settings, clock: FakeClock
) -> None:
    kim, jo = await named(without, house, "Kim"), await named(without, house, "Jo")
    assert kim.slack_user_id == "U03KIM" and not kim.on_slack
    assert kim.delivery is NotifyVia.WEB and notify_choices(kim) == (NotifyVia.WEB,)
    assert not jo.is_registered_guest and jo.delivery is NotifyVia.WEB  # whoever invites them answers for them
    async with without.sessionmaker() as db:
        assert await push.unreachable(db, kim)  # Today says so
        assert (await web_app.set_my_notify_via(db, kim, NotifyVia.WEB, now=clock())).notify_via is NotifyVia.SLACK
        with pytest.raises(MemberRuleViolation):
            await web_app.set_my_notify_via(db, kim, NotifyVia.BOTH, now=clock())
    back = open_database(migrated.async_database_url)
    try:
        assert (await named(back, house, "Kim")).delivery is NotifyVia.SLACK
        assert (await named(back, house, "Jo")).is_registered_guest
    finally:
        await back.close()


@pytest.mark.anyio
async def test_a_member_who_chose_slack_gets_pushes_once_its_gone(house: House) -> None:
    await device(house, "Kim")
    await open_dinner(house)
    assert await dinner_id(house)
    assert [row[0] for row in await queued(house)] == ["Kim"]


@pytest.mark.anyio
async def test_skipping_a_slack_message_is_routine_without_slack(
    house: House, caplog: pytest.LogCaptureFixture
) -> None:
    """With Slack, an unlinked member's skip is a warning (test_web_app_delivery). Here it's everyone's."""
    await remind(house, await a_call(house), "Lee", "Kim")
    caplog.set_level("INFO", logger="dinnerbell.services.outbox")
    result = await outbox.drain(house.sessionmaker, RecordingChannel(), house.clock)
    assert result.skipped == 2
    assert [r.levelname for r in caplog.records if r.getMessage() == "notification closed"] == ["INFO", "INFO"]


@pytest.mark.anyio
async def test_keep_on_turns_the_web_app_on_once(house: House, without: Database, clock: FakeClock) -> None:
    await switch(house, False)
    async with without.sessionmaker() as db:
        assert await web_app.keep_on(db, house.household.id, now=clock())
        assert not await web_app.keep_on(db, house.household.id, now=clock())
        assert (await household_settings(db, house.household.id))[WEB_APP_SETTING] is True


# The code from the host ----------------------------------------------------------------------------


@pytest.mark.anyio
async def test_only_an_active_admin_gets_a_code_from_the_host(
    house: House, without: Database, clock: FakeClock, migrated: Settings
) -> None:
    async with without.sessionmaker() as db:
        for email in ("nobody@example.com", house["Kim"].email or ""):
            with pytest.raises(NotFound, match="No active admin"):
                await sign_in_codes.create_admin_code(db, email, key=CODE_KEY, now=clock())
        with pytest.raises(InvalidMemberInput):
            await sign_in_codes.create_admin_code(db, "not an email", key=CODE_KEY, now=clock())
        made = await sign_in_codes.create_admin_code(db, f" {ADMIN_EMAIL.upper()} ", key=CODE_KEY, now=clock())
        assert made.member.is_admin
    await switch(house, False)
    async with without.sessionmaker() as db:
        with pytest.raises(MemberRuleViolation, match="The web app is off"):
            await sign_in_codes.create_admin_code(db, ADMIN_EMAIL, key=CODE_KEY, now=clock())
    async with without.sessionmaker() as db:
        await db.execute(text("UPDATE member SET active = 0 WHERE role = 'admin'"))
        await db.commit()
        with pytest.raises(NotFound, match="No active admin"):
            await sign_in_codes.create_admin_code(db, ADMIN_EMAIL, key=CODE_KEY, now=clock())


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    path = tmp_path / "data" / "dinnerbell.db"
    for key, value in {
        "DINNERBELL_BASE_URL": BASE_URL,
        "DINNERBELL_SECRET_KEY": SECRET_KEY,
        "DINNERBELL_ADMIN_EMAIL": ADMIN_EMAIL,
        "DINNERBELL_DATABASE_URL": f"sqlite:///{path}",
    }.items():
        monkeypatch.setenv(key, value)
    root = logging.getLogger()
    saved = root.handlers[:], root.level
    try:
        yield path
    finally:
        root.handlers[:], level = saved
        root.setLevel(level)


def test_the_command_prints_a_code_and_logs_none(
    cli_env: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    assert cli.main(["admin", "code", ADMIN_EMAIL]) == 1
    assert "No database" in capsys.readouterr().err
    assert cli.main(["migrate"]) == 0
    assert cli.main(["admin", "code", ADMIN_EMAIL]) == 1
    assert "Start Dinnerbell once" in capsys.readouterr().err

    async def start() -> None:
        database = open_database(f"sqlite+aiosqlite:///{cli_env}")
        try:
            house = await make_house(database.sessionmaker, FakeClock(), ADMIN_EMAIL)
            await switch(house, True)
        finally:
            await database.close()

    asyncio.run(start())
    capsys.readouterr()
    assert cli.main(["admin", "code", ADMIN_EMAIL]) == 0
    out = capsys.readouterr().out
    match = re.search(r"^Sign-in code: ([A-Z2-9]{5}-[A-Z2-9]{5})$", out, re.MULTILINE)
    assert match and f"{BASE_URL}/auth/code" in out
    assert match.group(1) not in caplog.text and out.count(match.group(1)) == 1
    with sqlite3.connect(cli_env) as db:
        assert db.execute("SELECT count(*) FROM sign_in_code").fetchone() == (1,)
    assert cli.main(["admin", "code", "nope@example.com"]) == 1
    assert "dinnerbell admin add EMAIL" in capsys.readouterr().err
    assert cli.main(["admin", "code", "nope"]) == 2
    assert cli.main(["admin", "add", "riley@example.com"]) == 0
    assert "get a code with this email: dinnerbell admin code EMAIL" in capsys.readouterr().out
