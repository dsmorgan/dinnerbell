# SPDX-License-Identifier: AGPL-3.0-or-later
"""The local weather for the assistant (#474, ADR 0014): what Dinnerbell already has, read from
``local_weather``, never fetched.

``look_up`` reads the stored row and the household's time zone, and nothing else: it never calls
Open-Meteo, never starts a refresh, never moves ``next_fetch_at``, and writes nothing. Fetching
stays with the scheduler (``services.local_weather.refresh``, ADR 0011).

With local weather on, it sends the place the postal code found, when the last good answer
arrived, the current conditions, today's and tomorrow's summaries, and the hours that haven't
ended. An answer past ``FRESH_FOR`` still goes, marked stale with its age; failing refreshes go as
when they began, never why. Temperatures go in °C and °F, wind in km/h and mph, precipitation in
mm and inches, with ``units``, imperial or metric, from the country Admin saved, for the assistant
to answer in. Never the postal code, the country, the coordinates, or anything about the request.
Today, tomorrow, and the times shown are the household's, whatever zone the stored days are in.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from dinnerbell.db.local_weather import LocalWeatherRepository
from dinnerbell.db.repositories import HouseholdRepository
from dinnerbell.domain.members import Member
from dinnerbell.domain.weather import (
    CONDITIONS,
    DayForecast,
    HourForecast,
    LocalWeather,
    Observation,
    fahrenheit,
    inches,
    is_fresh,
    mph,
    units,
)
from dinnerbell.services.errors import NotFound

TURN_ON = "An admin can turn on local weather in Admin > Web app > Dinnerbone's weather."
OFF = "Local weather is off, so Dinnerbell has no weather for the household. " + TURN_ON
WAITING = "Local weather is on, but the first update hasn't arrived yet. It comes within a few minutes."
STALE = (
    "This is the last update Dinnerbell has, and it's over 6 hours old: say how old it is, and that the "
    "weather may have changed."
)
FAILING = "Dinnerbell couldn't reach the weather service since refreshes_failing_since."
HOUR = timedelta(hours=1)


def _local(at: datetime, zone: ZoneInfo) -> str:
    """``at`` in household time, to the minute, such as 2026-10-22T13:05."""
    return at.astimezone(zone).strftime("%Y-%m-%dT%H:%M")


def _temperature(celsius: float) -> dict[str, float]:
    return {"c": celsius, "f": fahrenheit(celsius)}


def _precipitation(mm: float | None) -> dict[str, float] | None:
    return None if mm is None else {"mm": mm, "in": inches(mm)}


def _percent(value: float | None) -> int | None:
    return None if value is None else round(value)


def _current(observation: Observation) -> dict[str, Any]:
    return {
        "condition": CONDITIONS[observation.code],
        "temperature": _temperature(observation.temperature_c),
        "feels_like": None if observation.feels_like_c is None else _temperature(observation.feels_like_c),
        "humidity_percent": _percent(observation.humidity_percent),
        "recent_precipitation": _precipitation(observation.precipitation_mm),
        "wind": {"kmh": observation.wind_kmh, "mph": mph(observation.wind_kmh)},
    }


def _day(day: DayForecast, zone: ZoneInfo) -> dict[str, Any]:
    return {
        "date": day.day.isoformat(),
        "condition": CONDITIONS[day.code],
        "high": _temperature(day.high_c),
        "low": _temperature(day.low_c),
        "precipitation_chance_percent": _percent(day.precipitation_chance),
        "precipitation_total": _precipitation(day.precipitation_mm),
        "sunrise": None if day.sunrise is None else _local(day.sunrise, zone)[11:],
        "sunset": None if day.sunset is None else _local(day.sunset, zone)[11:],
    }


def _hour(hour: HourForecast, zone: ZoneInfo, today: date) -> dict[str, Any]:
    local = hour.at.astimezone(zone)
    return {
        "day": "today" if local.date() == today else "tomorrow",
        "time": local.strftime("%H:%M"),
        "condition": CONDITIONS[hour.code],
        "temperature": _temperature(hour.temperature_c),
        "precipitation_chance_percent": _percent(hour.precipitation_chance),
    }


def report(stored: LocalWeather | None, now: datetime, timezone: str) -> dict[str, Any]:
    """What the tool returns at ``now``, for a household in ``timezone``: off, waiting for the
    first update, or the last good answer, with today and tomorrow as of ``now`` and only the
    hours that haven't ended."""
    if stored is None or not stored.on or stored.place is None:
        return {"local_weather": "off", "note": OFF}
    zone = ZoneInfo(timezone)
    found: dict[str, Any] = {"local_weather": "on", "place": stored.place.name, "units": units(stored.country)}
    if stored.failing_since is not None:
        found["refreshes_failing_since"] = _local(stored.failing_since, zone)
    if stored.observation is None or stored.observed_at is None:
        found["note"] = WAITING + (" " + FAILING if stored.failing_since is not None else "")
        return found
    today = now.astimezone(zone).date()
    tomorrow = today + timedelta(days=1)
    stale = not is_fresh(stored.observed_at, now)
    found |= {
        "updated": _local(stored.observed_at, zone),
        "age_minutes": max(0, int((now - stored.observed_at).total_seconds() // 60)),
        "stale": stale,
        "current": _current(stored.observation),
        "today": None,
        "tomorrow": None,
        "hours_ahead": [],
    }
    forecast = stored.forecast
    if forecast is not None:
        days = {d.day: d for d in forecast.days}
        found["today"] = _day(days[today], zone) if today in days else None
        found["tomorrow"] = _day(days[tomorrow], zone) if tomorrow in days else None
        found["hours_ahead"] = [
            _hour(h, zone, today)
            for h in forecast.hours
            if h.at + HOUR > now and h.at.astimezone(zone).date() in (today, tomorrow)
        ]
    notes = [STALE] if stale else []
    if stored.failing_since is not None:
        notes.append(FAILING)
    if notes:
        found["note"] = " ".join(notes)
    return found


async def look_up(db: AsyncSession, actor: Member, now: datetime) -> dict[str, Any]:
    """The household's local weather as Dinnerbell last stored it (``report``). Reads only."""
    household = await HouseholdRepository(db).get(actor.household_id)
    if household is None:  # pragma: no cover - members cascade with their household
        raise NotFound("No such household.")
    stored = await LocalWeatherRepository(db).get(actor.household_id)
    return report(stored, now, household.timezone)
