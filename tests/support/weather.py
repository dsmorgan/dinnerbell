# SPDX-License-Identifier: AGPL-3.0-or-later
"""A fake Open-Meteo for tests (ADR 0011): an httpx transport handler, so no test reaches the
network. It knows one postal code, answers the forecast with ``current``, and records every
request. Set ``respond`` to answer with anything else, or raise, for a failure."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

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


DAYS = ("2026-10-22", "2026-10-23")
"""Today and tomorrow in Chicago, at the fake clock's start (1 PM on Oct 22, 2026, CDT)."""


def with_forecast(code: int = 61, temperature: float = 12.5, wind: float = 8.0) -> dict[str, Any]:
    """A whole answer (#474), as Open-Meteo sends it for ``timezone=America/Chicago``: current
    conditions in full, both days, and every hour of both, in local time. Hour ``h`` of either
    day is ``h`` °C, its chance of precipitation ``h`` * 4 %, and rain from 5 PM on today, else
    overcast."""
    answer = current(code, temperature, wind)
    answer["current"] |= {"apparent_temperature": 10.0, "relative_humidity_2m": 81, "precipitation": 0.4}
    answer["daily"] = {
        "time": list(DAYS),
        "weather_code": [61, 3],
        "temperature_2m_max": [14.2, 18.0],
        "temperature_2m_min": [6.1, 7.5],
        "precipitation_probability_max": [80, 10],
        "precipitation_sum": [4.2, 0.0],
        "sunrise": ["2026-10-22T07:12", "2026-10-23T07:13"],
        "sunset": ["2026-10-22T18:10", "2026-10-23T18:08"],
    }
    hours = [(day, hour) for day in DAYS for hour in range(24)]
    answer["hourly"] = {
        "time": [f"{day}T{hour:02}:00" for day, hour in hours],
        "temperature_2m": [float(hour) for _, hour in hours],
        "precipitation_probability": [hour * 4 for _, hour in hours],
        "weather_code": [61 if day == DAYS[0] and hour >= 17 else 3 for day, hour in hours],
    }
    return answer
