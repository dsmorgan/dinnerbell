# SPDX-License-Identifier: AGPL-3.0-or-later
"""The assistant's local weather (#474, ADR 0014): the forecast that comes in the scheduler's one
request, how it's checked and stored, and ``look_up_weather``, which reads only what's stored.

No test reaches the network: Open-Meteo is ``tests.support.weather.FakeOpenMeteo`` behind a mock
transport, and the tool's tests make any request at all fail. The household is in Chicago, and
the fake clock starts at 1 PM there on Oct 22, 2026 (18:00 UTC).
"""

from __future__ import annotations

import copy
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select, text

from dinnerbell.config import Settings
from dinnerbell.db.local_weather import LocalWeatherRepository
from dinnerbell.db.models import LocalWeatherRow
from dinnerbell.domain.weather import (
    CONDITIONS,
    FRESH_FOR,
    MAX_HOURS,
    WMO_SKIES,
    DayForecast,
    HourForecast,
    Observation,
    Place,
    Reading,
    WeatherFailure,
    fahrenheit,
    forecast_from_json,
    forecast_to_json,
    inches,
    mph,
    parse_current,
    parse_forecast,
    parse_reading,
    units,
)
from dinnerbell.services import local_weather
from dinnerbell.services.assistant import tools
from dinnerbell.services.assistant.prompt import SYSTEM_PROMPT
from dinnerbell.services.assistant.tools import ToolResult
from dinnerbell.services.assistant.weather import OFF, WAITING
from dinnerbell.services.database import Database, open_database
from dinnerbell.services.open_meteo import OpenMeteo
from tests.conftest import page, sign_in
from tests.support.calls import ZONE, House, make_house
from tests.support.clock import FakeClock
from tests.support.fake_oidc import FakeProvider
from tests.support.scheduler import settle
from tests.support.weather import POSTAL_CODE, FakeOpenMeteo, current, with_forecast
from tests.support.web import submit

pytestmark = pytest.mark.anyio

PLACE = Place(40.1, -75.2, "Elmford, Northshire")
START = datetime(2026, 10, 22, 18, 0, tzinfo=UTC)
"""The fake clock's start: 1 PM in Chicago."""
TODAY, TOMORROW, AFTER = date(2026, 10, 22), date(2026, 10, 23), date(2026, 10, 24)


def chicago(day: date, hour: int, minute: int = 0) -> datetime:
    """``hour`` in Chicago on ``day``, in UTC."""
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo(ZONE)).astimezone(UTC)


# Parsing the answer ------------------------------------------------------------------------------


def test_every_wmo_code_has_words() -> None:
    assert set(CONDITIONS) == set(WMO_SKIES)


def test_a_whole_answer_is_read_in_unix_seconds() -> None:
    reading = parse_reading(with_forecast(), START)
    full = Observation(61, 12.5, 8.0, feels_like_c=10.0, humidity_percent=81.0, precipitation_mm=0.4)
    assert reading.observation == full
    forecast = reading.forecast
    assert forecast is not None
    assert forecast.days[0] == DayForecast(
        day=TODAY,
        code=61,
        high_c=14.2,
        low_c=6.1,
        precipitation_chance=80.0,
        precipitation_mm=4.2,
        sunrise=chicago(TODAY, 7, 12),
        sunset=chicago(TODAY, 18, 10),
    )
    assert [d.day for d in forecast.days] == [TODAY, TOMORROW, AFTER]
    assert len(forecast.hours) == 72
    first, last = forecast.hours[0], forecast.hours[-1]
    assert first == HourForecast(at=chicago(TODAY, 0), code=3, temperature_c=0.0, precipitation_chance=0.0)
    assert last.at == chicago(AFTER, 23) and last.at.tzinfo is UTC


def test_an_answer_without_the_new_blocks_keeps_its_current_conditions() -> None:
    """An answer from before #474's query, or with its forecast cut off: no forecast, and the
    feels-like temperature, humidity, and precipitation are None."""
    reading = parse_reading(current(63, 4.5, 12.0), START)
    assert reading == Reading(Observation(63, 4.5, 12.0), None)


@pytest.mark.parametrize(
    "change",
    [
        {"daily": None, "hourly": None},
        {"daily": [], "hourly": "soon"},
        {"daily": {"time": "2026-10-22"}, "hourly": {"time": None}},
        {"daily": {"time": []}, "hourly": {"time": []}},
    ],
)
def test_bad_blocks_mean_no_forecast_and_never_a_failure(change: dict[str, Any]) -> None:
    answer = with_forecast() | change
    assert parse_reading(answer, START) == Reading(parse_current(answer), None)
    assert parse_forecast("not an answer", START) is None


@pytest.mark.parametrize("offset", [None, "-18000", True, 19 * 3600, 1.5])
def test_without_a_sensible_offset_days_go_and_hours_stay(offset: object) -> None:
    """Days' dates need ``utc_offset_seconds``; hours are instants and don't."""
    answer = with_forecast()
    answer["utc_offset_seconds"] = offset
    forecast = parse_forecast(answer, START)
    assert forecast is not None and forecast.days == () and len(forecast.hours) == 72


def test_a_partial_answer_keeps_what_makes_sense() -> None:
    answer = with_forecast()
    del answer["daily"]
    hourly = answer["hourly"]
    hourly["weather_code"][13] = 4  # not a WMO code: 1 PM today goes
    hourly["temperature_2m"][14] = 99  # out of range: 2 PM today goes
    hourly["temperature_2m"][15] = True  # not a number: 3 PM today goes
    hourly["precipitation_probability"][16] = 120  # out of range: 4 PM stays, with no chance
    hourly["time"][17] = "2026-10-22T17:00"  # not Unix seconds: 5 PM goes
    forecast = parse_forecast(answer, START)
    assert forecast is not None and forecast.days == ()
    kept = {h.at: h for h in forecast.hours}
    assert len(kept) == 68
    assert not {chicago(TODAY, h) for h in (13, 14, 15, 17)} & set(kept)
    assert kept[chicago(TODAY, 16)].precipitation_chance is None


def test_a_column_of_the_wrong_length_counts_as_missing() -> None:
    answer = with_forecast()
    answer["hourly"]["precipitation_probability"].pop()  # optional: every hour stays, with no chance
    answer["daily"]["weather_code"] = [61]  # required: no day stays
    forecast = parse_forecast(answer, START)
    assert forecast is not None and forecast.days == ()
    assert len(forecast.hours) == 72 and {h.precipitation_chance for h in forecast.hours} == {None}


def test_out_of_range_days_and_current_details_are_dropped() -> None:
    answer = with_forecast()
    answer["current"] |= {"apparent_temperature": -200, "relative_humidity_2m": 150, "precipitation": -1}
    daily = answer["daily"]
    daily["temperature_2m_min"][0] = 20.0  # above the high: today makes no sense
    daily["precipitation_probability_max"][1] = None
    daily["precipitation_sum"][1] = float("inf")
    daily["sunrise"][1] = 7  # 1970: far outside the window
    daily["sunset"][1] = "x" * 100
    reading = parse_reading(answer, START)
    assert reading.observation == Observation(61, 12.5, 8.0)
    assert reading.forecast is not None
    tomorrow, _ = reading.forecast.days
    assert tomorrow.day == TOMORROW and tomorrow.high_c == 18.0
    assert (tomorrow.precipitation_chance, tomorrow.precipitation_mm, tomorrow.sunrise, tomorrow.sunset) == (
        None,
        None,
        None,
        None,
    )


def test_too_many_days_or_hours_are_cut() -> None:
    answer = with_forecast(days=4)
    forecast = parse_forecast(answer, START)
    assert forecast is not None
    assert [d.day for d in forecast.days] == [TODAY, TOMORROW, AFTER]
    assert len(forecast.hours) == MAX_HOURS == 73


@pytest.mark.parametrize("day", ["2026-10-22", None, True, 1e300, float("nan"), -(10**20), 253402300799])
def test_a_day_that_isnt_a_date_is_left_out(day: object) -> None:
    """A string, a time no datetime holds, or one at its edge, whose noon with the offset is past
    year 9999: never an error, and the other days stay."""
    answer = with_forecast()
    answer["daily"]["time"][0] = day
    forecast = parse_forecast(answer, START)
    assert forecast is not None and [d.day for d in forecast.days] == [TOMORROW, AFTER]


@pytest.mark.parametrize("at", [253402300799, -62135596800, 10**20, 1e300, 0])
def test_times_far_from_the_fetch_are_left_out_never_an_error(at: int | float) -> None:
    """Year 9999, year 1, past what datetime holds, and 1970: the hour, or the day's sunrise, goes."""
    answer = with_forecast()
    answer["hourly"]["time"][0] = at
    answer["daily"]["sunrise"][0] = at
    reading = parse_reading(answer, START)
    assert reading.forecast is not None and len(reading.forecast.hours) == 71
    assert reading.forecast.days[0].sunrise is None


def test_the_window_is_a_day_before_to_three_days_after_the_fetch() -> None:
    forecast = parse_forecast(with_forecast(first_day=TODAY - timedelta(days=2), days=7), START)
    assert forecast is not None
    assert [d.day for d in forecast.days] == [TODAY - timedelta(days=1), TODAY, TOMORROW]
    assert forecast.hours[0].at == START - timedelta(days=1)
    assert parse_forecast(with_forecast(), START + timedelta(days=5)) is None


def test_the_stored_forecast_reads_back_the_same_and_is_checked_again() -> None:
    forecast = parse_forecast(with_forecast(), START)
    assert forecast is not None
    stored = json.loads(json.dumps(forecast_to_json(forecast)))
    assert forecast_from_json(stored, START) == forecast
    broken = copy.deepcopy(stored)
    broken["days"][0]["code"] = 4
    broken["hours"][0]["temperature_c"] = 500
    broken["hours"][1] = "an hour"
    broken["hours"][2]["at"] = "9999-12-31T23:00:00+00:00"  # outside the window
    broken["hours"][3]["at"] = "0001-01-01T00:00:00+05:00"  # before year 1 in UTC
    broken["hours"][4]["at"] = "2026-10-22T04:00:00"  # no offset
    again = forecast_from_json(broken, START)
    assert again is not None
    assert [d.day for d in again.days] == [TOMORROW, AFTER] and len(again.hours) == 72 - 5
    for day in ("2026-13-01", "2026-10-2", 20261023):
        assert forecast_from_json(stored | {"days": [stored["days"][0] | {"day": day}]}, START) == replace(
            forecast, days=()
        )
    edge = datetime.max.replace(tzinfo=UTC)  # the window itself runs past what datetime holds
    assert forecast_from_json(stored, edge) is None and parse_forecast(with_forecast(), edge) is None
    assert forecast_from_json(stored, None) is None
    assert forecast_from_json(stored, START + timedelta(days=5)) is None
    for bad in (None, [], {"days": []}, {"days": "x", "hours": []}, {"days": [], "hours": []}):
        assert forecast_from_json(bad, START) is None


def test_units_follow_the_country_saved() -> None:
    assert [units(c) for c in ("US", "LR", "MM", "us", "CA", "GB", "AU")] == ["imperial"] * 4 + ["metric"] * 3


# Changes of clocks --------------------------------------------------------------------------------

FALL_BACK = date(2026, 11, 1)
"""Chicago's clocks go back at 2 AM: 1 AM comes twice."""
SPRING_FORWARD = date(2026, 3, 8)
"""Chicago's clocks go forward at 2 AM: there's no 2 AM."""


def test_the_repeated_hour_when_the_clocks_go_back_is_kept() -> None:
    fetched = chicago(FALL_BACK - timedelta(days=1), 13)
    forecast = parse_forecast(with_forecast(first_day=FALL_BACK - timedelta(days=1)), fetched)
    assert forecast is not None
    assert [d.day for d in forecast.days] == [FALL_BACK - timedelta(days=1), FALL_BACK, FALL_BACK + timedelta(days=1)]
    assert len(forecast.hours) == 73  # 24 + 25 + 24
    local = [
        h.at.astimezone(ZoneInfo(ZONE)) for h in forecast.hours if h.at.astimezone(ZoneInfo(ZONE)).date() == FALL_BACK
    ]
    assert len(local) == 25 and [t.hour for t in local[:4]] == [0, 1, 1, 2]


def test_a_day_whose_midnight_has_the_other_offset_keeps_its_date() -> None:
    """Open-Meteo gives one ``utc_offset_seconds`` an answer; a day after the change has its
    midnight an hour off from it, and still gets its own date."""
    answer = with_forecast(first_day=FALL_BACK - timedelta(days=1))
    answer["daily"]["time"][2] += 3600  # CST midnight read with CDT's offset is 1 AM
    answer["daily"]["time"][1] -= 3600  # and the other way, 11 PM the day before
    forecast = parse_forecast(answer, chicago(FALL_BACK - timedelta(days=1), 13))
    assert forecast is not None
    assert [d.day for d in forecast.days] == [FALL_BACK - timedelta(days=1), FALL_BACK, FALL_BACK + timedelta(days=1)]


def test_no_hour_is_lost_or_shifted_when_the_clocks_go_forward() -> None:
    first = SPRING_FORWARD - timedelta(days=1)
    forecast = parse_forecast(with_forecast(first_day=first), chicago(first, 13) - timedelta(hours=1))
    assert forecast is not None
    assert len(forecast.hours) == 71  # 24 + 23 + 24
    zone = ZoneInfo(ZONE)
    on_the_day = [h for h in forecast.hours if h.at.astimezone(zone).date() == SPRING_FORWARD]
    assert [h.at.astimezone(zone).hour for h in on_the_day][:3] == [0, 1, 3]
    assert all(h.temperature_c == h.at.astimezone(zone).hour for h in forecast.hours)  # each hour is its own


async def test_the_tool_shows_both_one_ams_when_the_clocks_go_back(house: House) -> None:
    await turn_on(house)
    fetched = chicago(FALL_BACK - timedelta(days=1), 13)
    await answer(house, parse_reading(with_forecast(first_day=FALL_BACK - timedelta(days=1)), fetched), at=fetched)
    house.clock.now = fetched
    hours = (await weather(house))["hours_ahead"]
    tomorrow = [h["time"] for h in hours if h["day"] == "tomorrow"]
    assert len(tomorrow) == 25 and tomorrow[:4] == ["00:00", "01:00", "01:00", "02:00"]


def test_unit_conversions() -> None:
    assert (fahrenheit(0), fahrenheit(100), fahrenheit(-40), fahrenheit(12.5)) == (32.0, 212.0, -40.0, 54.5)
    assert (mph(100), mph(8.0)) == (62.1, 5.0)
    assert (inches(25.4), inches(4.2)) == (1.0, 0.17)


# The refresh stores it ---------------------------------------------------------------------------


@pytest.fixture
async def database(migrated: Settings) -> AsyncIterator[Database]:
    database = open_database(migrated.async_database_url)
    yield database
    await database.close()


@pytest.fixture
async def house(database: Database, clock: FakeClock, migrated: Settings) -> AsyncIterator[House]:
    house = await make_house(database.sessionmaker, clock, migrated.admin_email)
    await house.add_member("Sam")
    yield house
    await house.close()


async def turn_on(house: House) -> None:
    async with house.sessionmaker() as db:
        await LocalWeatherRepository(db).save_setting(
            house.household.id, postal_code=POSTAL_CODE, country="US", place=PLACE, now=house.clock()
        )
        await db.commit()


async def answer(house: House, reading: Reading, at: datetime | None = None) -> None:
    async with house.sessionmaker() as db:
        assert await LocalWeatherRepository(db).record_answer(house.household.id, PLACE, reading, at or house.clock())
        await db.commit()


async def fail(house: House, since: datetime) -> None:
    async with house.sessionmaker() as db:
        repo = LocalWeatherRepository(db)
        assert await repo.record_failure(house.household.id, PLACE, WeatherFailure.TIMEOUT, since, house.clock())
        await db.commit()


async def row(house: House) -> LocalWeatherRow:
    async with house.sessionmaker() as db:
        found = await db.scalar(select(LocalWeatherRow))
        assert found is not None
        db.expunge(found)
        return found


async def refresh(house: House, fake: FakeOpenMeteo) -> int:
    return await local_weather.refresh(
        house.sessionmaker, OpenMeteo(httpx.MockTransport(fake)), house.clock(), draw=lambda: 0.5
    )


async def test_the_refresh_stores_the_forecast_from_its_one_request(house: House) -> None:
    fake = FakeOpenMeteo()
    fake.answer = with_forecast()
    await turn_on(house)
    assert await refresh(house, fake) == 1
    [request] = fake.forecasts()
    params = request.url.params
    assert (params["timezone"], params["timeformat"], params["forecast_days"]) == ("auto", "unixtime", "3")
    stored = await row(house)
    assert (stored.feels_like_c, stored.humidity_percent, stored.precipitation_mm) == (10.0, 81.0, 0.4)
    assert stored.forecast is not None and len(stored.forecast["hours"]) == 72
    async with house.sessionmaker() as db:
        found = await local_weather.setting(db, house.household.id)
    assert found is not None and found.forecast == parse_forecast(with_forecast(), START)


async def test_an_answer_without_a_forecast_replaces_the_last_one(house: House) -> None:
    fake = FakeOpenMeteo()
    fake.answer = with_forecast()
    await turn_on(house)
    await refresh(house, fake)
    house.clock.now += timedelta(hours=3)
    fake.answer = current(3, 15.0, 2.0)
    assert await refresh(house, fake) == 1
    stored = await row(house)
    assert (stored.code, stored.temperature_c, stored.observed_at) == (3, 15.0, house.clock())
    assert stored.forecast is None and stored.feels_like_c is None


async def test_turning_it_off_clears_the_forecast(house: House, database: Database) -> None:
    fake = FakeOpenMeteo()
    fake.answer = with_forecast()
    await turn_on(house)
    await refresh(house, fake)
    async with house.sessionmaker() as db:
        await LocalWeatherRepository(db).save_setting(
            house.household.id, postal_code=POSTAL_CODE, country="US", place=None, now=house.clock()
        )
        await db.commit()
    stored = await row(house)
    assert (stored.forecast, stored.feels_like_c, stored.humidity_percent, stored.precipitation_mm) == (
        None,
        None,
        None,
        None,
    )
    async with database.engine.connect() as c:  # SQL NULL, not JSON's null
        assert (await c.execute(text("SELECT forecast IS NULL FROM local_weather"))).scalar_one() == 1


# The tool ----------------------------------------------------------------------------------------


async def look(house: House, *, private: bool = False, raw: object = None) -> ToolResult:
    async with house.sessionmaker() as db:
        return await tools.run_tool(
            "look_up_weather",
            {} if raw is None else raw,
            db=db,
            member=house["Sam"],
            private=private,
            now=house.clock(),
        )


async def weather(house: House) -> dict[str, Any]:
    result = await look(house)
    assert not result.is_error, result.content
    found: dict[str, Any] = json.loads(result.content)
    return found


async def test_off_when_nobody_set_it_up_or_its_turned_off(house: House) -> None:
    assert await weather(house) == {"local_weather": "off", "note": OFF}
    assert "Admin > Web app > Dinnerbone's weather" in OFF
    await turn_on(house)
    await answer(house, parse_reading(with_forecast(), START))
    async with house.sessionmaker() as db:
        await LocalWeatherRepository(db).save_setting(
            house.household.id, postal_code=POSTAL_CODE, country="US", place=None, now=house.clock()
        )
        await db.commit()
    assert await weather(house) == {"local_weather": "off", "note": OFF}


async def test_on_but_waiting_for_the_first_update(house: House) -> None:
    await turn_on(house)
    assert await weather(house) == {
        "local_weather": "on",
        "place": "Elmford, Northshire",
        "units": "imperial",
        "note": WAITING,
    }


async def test_fresh_weather_with_today_tomorrow_and_the_hours_ahead(house: House) -> None:
    await turn_on(house)
    await answer(house, parse_reading(with_forecast(), START), at=START - timedelta(minutes=50))
    house.clock.now = chicago(TODAY, 13, 20)
    found = await weather(house)
    assert {k: found[k] for k in ("local_weather", "place", "units", "updated", "age_minutes", "stale")} == {
        "local_weather": "on",
        "place": "Elmford, Northshire",
        "units": "imperial",
        "updated": "2026-10-22T12:10",
        "age_minutes": 70,
        "stale": False,
    }
    assert "note" not in found and "refreshes_failing_since" not in found
    assert found["current"] == {
        "condition": "light rain",
        "temperature": {"c": 12.5, "f": 54.5},
        "feels_like": {"c": 10.0, "f": 50.0},
        "humidity_percent": 81,
        "recent_precipitation": {"mm": 0.4, "in": 0.02},
        "wind": {"kmh": 8.0, "mph": 5.0},
    }
    assert found["today"] == {
        "date": "2026-10-22",
        "condition": "light rain",
        "high": {"c": 14.2, "f": 57.6},
        "low": {"c": 6.1, "f": 43.0},
        "precipitation_chance_percent": 80,
        "precipitation_total": {"mm": 4.2, "in": 0.17},
        "sunrise": "07:12",
        "sunset": "18:10",
    }
    assert found["tomorrow"]["date"] == "2026-10-23" and found["tomorrow"]["condition"] == "overcast"
    hours = found["hours_ahead"]
    assert hours[0] == {
        "day": "today",
        "time": "13:00",  # 1 PM isn't over yet
        "condition": "overcast",
        "temperature": {"c": 13.0, "f": 55.4},
        "precipitation_chance_percent": 52,
    }
    assert hours[4]["time"] == "17:00" and hours[4]["condition"] == "light rain"
    assert [h["day"] for h in hours].count("today") == 11 and [h["day"] for h in hours].count("tomorrow") == 24
    assert (hours[-1]["day"], hours[-1]["time"]) == ("tomorrow", "23:00")


async def test_hours_already_past_are_left_out(house: House) -> None:
    await turn_on(house)
    await answer(house, parse_reading(with_forecast(), START))
    house.clock.now = chicago(TODAY, 19, 0)  # 6 PM is over; 7 PM has just begun
    hours = (await weather(house))["hours_ahead"]
    assert hours[0]["time"] == "19:00" and len(hours) == 5 + 24


async def test_days_follow_the_households_time_zone(house: House) -> None:
    """At 11:30 PM in Chicago it's already tomorrow in UTC: today is still Oct 22, and midnight
    in Chicago starts tomorrow's hours."""
    await turn_on(house)
    await answer(house, parse_reading(with_forecast(), START))
    house.clock.now = chicago(TODAY, 23, 30)
    assert house.clock().date() == TOMORROW  # in UTC
    found = await weather(house)
    assert found["today"]["date"] == "2026-10-22" and found["tomorrow"]["date"] == "2026-10-23"
    hours = found["hours_ahead"]
    assert [(h["day"], h["time"]) for h in hours[:2]] == [("today", "23:00"), ("tomorrow", "00:00")]
    house.clock.now = chicago(TOMORROW, 0, 30)  # Oct 23 is today, and Oct 24 is still there
    found = await weather(house)
    assert found["today"]["date"] == "2026-10-23" and found["tomorrow"]["date"] == "2026-10-24"
    assert [h["day"] for h in found["hours_ahead"]].count("tomorrow") == 24
    house.clock.now = chicago(AFTER, 0, 30)  # with no refresh since, there's no Oct 25
    found = await weather(house)
    assert found["today"]["date"] == "2026-10-24" and found["tomorrow"] is None


async def test_stale_weather_is_still_returned_with_its_age(house: House) -> None:
    await turn_on(house)
    await answer(house, parse_reading(with_forecast(), START))
    house.clock.now = START + FRESH_FOR + timedelta(minutes=1)
    found = await weather(house)
    assert found["stale"] is True and found["age_minutes"] == 6 * 60 + 1
    assert "over 6 hours old" in found["note"]
    assert found["current"]["condition"] == "light rain" and found["hours_ahead"][0]["time"] == "19:00"


async def test_failing_refreshes_say_since_when_but_never_why(house: House) -> None:
    await turn_on(house)
    await answer(house, parse_reading(with_forecast(), START))
    house.clock.now = START + timedelta(hours=2)
    await fail(house, since=START + timedelta(hours=1))
    found = await weather(house)
    assert found["refreshes_failing_since"] == "2026-10-22T14:00" and found["stale"] is False
    assert "couldn't reach the weather service" in found["note"]
    assert "timeout" not in json.dumps(found)


async def test_failing_before_the_first_update(house: House) -> None:
    await turn_on(house)
    await fail(house, since=START)
    found = await weather(house)
    assert found["refreshes_failing_since"] == "2026-10-22T13:00" and "current" not in found
    assert found["note"].startswith(WAITING) and "couldn't reach" in found["note"]


async def test_an_answer_stored_before_474_has_no_forecast(house: House) -> None:
    await turn_on(house)
    await answer(house, Reading(Observation(3, 20.0, 4.0), None))
    found = await weather(house)
    assert found["current"]["feels_like"] is None and found["current"]["humidity_percent"] is None
    assert (found["today"], found["tomorrow"], found["hours_ahead"]) == (None, None, [])


async def test_never_the_postal_code_country_or_coordinates(house: House) -> None:
    await turn_on(house)
    await answer(house, parse_reading(with_forecast(), START))
    content = (await look(house)).content
    for secret in (POSTAL_CODE, '"US"', "40.1", "-75.2", "latitude", "longitude", "postal", "country", "offset"):
        assert secret not in content, secret


async def test_it_works_in_any_conversation_and_takes_no_fields(house: House) -> None:
    assert "look_up_weather" in {t.name for t in tools.tools_for(False)}
    assert not (await look(house, private=False)).is_error
    refused = await look(house, raw={"when": "today"})
    assert refused.is_error and refused.content == "Send no fields: an empty object."


async def test_the_tool_never_fetches_and_writes_nothing(
    house: House, database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off, fresh, stale, and failing: no request, the row exactly as it was, and only SELECTs."""
    requests: list[str] = []

    async def no_network(self: object, *args: object, **kwargs: object) -> None:
        requests.append(type(self).__name__)
        raise AssertionError("the weather tool made a request")

    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_network)
    monkeypatch.setattr(OpenMeteo, "forecast", no_network)
    monkeypatch.setattr(OpenMeteo, "geocode", no_network)
    statements: list[str] = []

    def seen(conn: object, cursor: object, statement: str, *args: object) -> None:
        statements.append(statement)

    async def looks_only(*expected: str) -> None:
        """Each look returns what's expected, and neither writes nor fetches."""
        before = await table(database)
        statements.clear()
        event.listen(database.engine.sync_engine, "before_cursor_execute", seen)
        try:
            for text_in_result in expected:
                result = await look(house)
                assert not result.is_error and text_in_result in result.content, result.content
        finally:
            event.remove(database.engine.sync_engine, "before_cursor_execute", seen)
        assert requests == []
        assert await table(database) == before
        assert statements and all(s.lstrip().upper().startswith("SELECT") for s in statements), statements

    await looks_only('"off"')  # never set up
    await turn_on(house)
    await answer(house, parse_reading(with_forecast(), START))
    house.clock.now = START
    await looks_only('"stale": false')  # fresh
    house.clock.now = START + FRESH_FOR * 2
    await looks_only('"stale": true')
    await fail(house, since=house.clock())
    await looks_only("refreshes_failing_since")
    async with house.sessionmaker() as db:
        await LocalWeatherRepository(db).save_setting(
            house.household.id, postal_code=POSTAL_CODE, country="US", place=None, now=house.clock()
        )
        await db.commit()
    await looks_only('"off"')  # turned off


async def test_a_stored_time_far_away_never_breaks_the_tool(house: House, database: Database) -> None:
    await turn_on(house)
    await answer(house, parse_reading(with_forecast(), START))
    stored = (await row(house)).forecast
    assert stored is not None
    stored["hours"][-1]["at"] = "9999-12-31T23:00:00+00:00"
    stored["days"][-1]["sunset"] = "9999-12-31T23:59:00+00:00"
    async with database.engine.begin() as c:
        await c.execute(text("UPDATE local_weather SET forecast = :f"), {"f": json.dumps(stored)})
    found = await weather(house)
    assert found["tomorrow"]["sunset"] == "18:10" and len(found["hours_ahead"]) == 11 + 24


async def test_units_are_metric_outside_the_us_and_never_name_the_country(house: House) -> None:
    async with house.sessionmaker() as db:
        await LocalWeatherRepository(db).save_setting(
            house.household.id, postal_code="K1A 0B1", country="CA", place=PLACE, now=house.clock()
        )
        await db.commit()
    await answer(house, parse_reading(with_forecast(), START))
    result = await look(house)
    assert json.loads(result.content)["units"] == "metric"
    assert '"CA"' not in result.content and "K1A" not in result.content


async def table(database: Database) -> list[tuple[Any, ...]]:
    async with database.engine.connect() as c:
        return [tuple(r) for r in (await c.execute(text("SELECT * FROM local_weather"))).all()]


def test_the_prompt_says_when_to_bring_the_weather_up() -> None:
    prompt = " ".join(SYSTEM_PROMPT.split())
    assert "look_up_weather" in prompt and "otherwise leave the weather out" in prompt
    assert "Admin > Web app > Dinnerbone's weather" in prompt


def test_the_tool_says_it_never_fetches() -> None:
    [tool] = [t for t in tools.TOOLS if t.name == "look_up_weather"]
    assert "never fetches" in tool.description and not tool.private_only and not tool.memory_only
    assert tool.input_schema == {"type": "object", "properties": {}, "required": [], "additionalProperties": False}


# Admin's card --------------------------------------------------------------------------------------

ANTHROPIC = "Anthropic gets the place's name and that weather"


@pytest.mark.parametrize("settings_overrides", [{"anthropic_api_key": "sk-ant-test-not-a-real-key"}])
def test_the_card_says_what_the_assistant_sends_only_while_its_on(
    client: TestClient, provider: FakeProvider, migrated: Settings
) -> None:
    sign_in(client, provider)
    settle(client)
    card = page(client.get("/admin/web-app"))
    assert "rounded to about 10 km, every 1 to 3 hours" in card and ANTHROPIC not in card
    form = {"enabled": "on", "cap_dollars": "5", "conversation_hours": "24"}
    assert submit(client, "/admin/assistant", form).status_code == 303
    assert ANTHROPIC in page(client.get("/admin/web-app"))
