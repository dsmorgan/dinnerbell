# SPDX-License-Identifier: AGPL-3.0-or-later
"""A fake Open-Meteo for tests (ADR 0011): an httpx transport handler, so no test reaches the
network. It knows one postal code, answers the forecast with ``current``, and records every
request. Set ``respond`` to answer with anything else, or raise, for a failure."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from dinnerbell.domain.weather import FORECAST_HOST, GEOCODING_HOST

POSTAL_CODE = "12345"
OTHER_POSTAL_CODE = "12346"
"""A second code the fake knows, at the same place, for a change of code."""
PLACE = {"name": "Elmford", "admin1": "Northshire", "latitude": 40.1234, "longitude": -75.2468, "country_code": "US"}
"""A made-up place: rounded, it's 40.1, -75.2."""


def current(code: int = 61, temperature: float = 12.5, wind: float = 8.0) -> dict[str, Any]:
    return {
        "latitude": 40.1,
        "longitude": -75.2,
        "current": {"time": "2026-10-22T18:00", "interval": 900, "weather_code": code,
                    "temperature_2m": temperature, "wind_speed_10m": wind},
    }  # fmt: skip


def json_response(
    body: object, status: int = 200, content_type: str = "application/json; charset=utf-8"
) -> httpx.Response:
    return httpx.Response(status, content=json.dumps(body).encode(), headers={"content-type": content_type})


class FakeOpenMeteo:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answer: dict[str, Any] = current()
        self.respond: Callable[[httpx.Request], httpx.Response] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.respond is not None:
            return self.respond(request)
        if request.url.host == GEOCODING_HOST:
            found = (
                request.url.params.get("name") in (POSTAL_CODE, OTHER_POSTAL_CODE)
                and request.url.params.get("countryCode") == "US"
            )
            return json_response({"results": [PLACE]} if found else {"generationtime_ms": 0.1})
        if request.url.host == FORECAST_HOST:
            return json_response(self.answer)
        raise httpx.ConnectError("not an Open-Meteo host", request=request)

    def forecasts(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host == FORECAST_HOST]

    def lookups(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host == GEOCODING_HOST]


CHICAGO = ZoneInfo("America/Chicago")
FIRST_DAY = date(2026, 10, 22)
"""Today in Chicago at the fake clock's start (1 PM on Oct 22, 2026, CDT)."""


def epoch(at: datetime) -> int:
    return int(at.timestamp())


def with_forecast(
    code: int = 61, temperature: float = 12.5, wind: float = 8.0, *, first_day: date = FIRST_DAY, days: int = 3
) -> dict[str, Any]:
    """A whole answer (#474), as Open-Meteo sends it for a place in Chicago with
    ``timezone=auto`` and ``timeformat=unixtime``: current conditions in full, ``days`` days from
    ``first_day``, and every hour of them, as consecutive Unix seconds. ``utc_offset_seconds`` is
    the offset at the first day's midnight, as Open-Meteo gives one per answer. Each hour's
    temperature is its local hour in °C, its chance of precipitation 4 % an hour, and it rains
    from 5 PM on the first day, else it's overcast."""
    answer = current(code, temperature, wind)
    answer["current"] |= {"apparent_temperature": 10.0, "relative_humidity_2m": 81, "precipitation": 0.4}
    midnights = [datetime.combine(first_day + timedelta(days=n), time(0), CHICAGO) for n in range(days)]
    offset = midnights[0].utcoffset()
    assert offset is not None
    answer["utc_offset_seconds"] = int(offset.total_seconds())
    answer["daily"] = {
        "time": [epoch(m) for m in midnights],
        "weather_code": [61] + [3] * (days - 1),
        "temperature_2m_max": [14.2, 18.0] + [16.0] * (days - 2),
        "temperature_2m_min": [6.1, 7.5] + [5.0] * (days - 2),
        "precipitation_probability_max": [80, 10] + [0] * (days - 2),
        "precipitation_sum": [4.2, 0.0] + [0.0] * (days - 2),
        "sunrise": [epoch(m.replace(hour=7, minute=12)) for m in midnights],
        "sunset": [epoch(m.replace(hour=18, minute=10)) for m in midnights],
    }
    end = datetime.combine(first_day + timedelta(days=days), time(0), CHICAGO).astimezone(UTC)
    at, instants = midnights[0].astimezone(UTC), []
    while at < end:
        instants.append(at)
        at += timedelta(hours=1)
    local = [i.astimezone(CHICAGO) for i in instants]
    answer["hourly"] = {
        "time": [epoch(i) for i in instants],
        "temperature_2m": [float(t.hour) for t in local],
        "precipitation_probability": [t.hour * 4 for t in local],
        "weather_code": [61 if t.date() == first_day and t.hour >= 17 else 3 for t in local],
    }
    return answer
