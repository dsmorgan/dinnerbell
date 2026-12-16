# SPDX-License-Identifier: AGPL-3.0-or-later
"""Dinnerbone's weather (#319, ADR 0011): what the den's sky can do, and local weather's rules.

``Weather`` is one of the den's skies (``Sky``), maybe adjusted by how it feels (``Feel``: hot,
cold, or windy). The seasonal choice is in ``domain.fun``; this module maps Open-Meteo's answer
to the same small set, and holds the rules for asking: which postal codes are valid, which hosts
Dinnerbell may call, how big an answer may be, how often to refresh, and how long an answer
stays good. It also checks the forecast that comes in the same answer, today's and tomorrow's
summaries and hours, for the assistant (#474, ADR 0014). It does no I/O:
``services.local_weather`` does the asking.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from enum import StrEnum
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dinnerbell.domain.fetch_policy import FetchError, parse_target


class Sky(StrEnum):
    CLEAR = "clear"
    PARTLY_CLOUDY = "partly-cloudy"
    OVERCAST = "overcast"
    FOG = "fog"
    DRIZZLE = "drizzle"
    RAIN = "rain"
    HEAVY_RAIN = "heavy-rain"
    THUNDERSTORM = "thunderstorm"
    SNOW = "snow"
    HEAVY_SNOW = "heavy-snow"
    SLEET = "sleet"
    """Sleet, freezing drizzle, or freezing rain."""


class Feel(StrEnum):
    HOT = "hot"
    COLD = "cold"
    WINDY = "windy"


WET = frozenset({Sky.DRIZZLE, Sky.RAIN, Sky.HEAVY_RAIN, Sky.THUNDERSTORM, Sky.SLEET})
"""Skies he holds an umbrella under."""
SNOWY = frozenset({Sky.SNOW, Sky.HEAVY_SNOW})
DRY = frozenset({Sky.CLEAR, Sky.PARTLY_CLOUDY, Sky.OVERCAST, Sky.FOG})


@dataclass(frozen=True, slots=True)
class Weather:
    sky: Sky
    feel: Feel | None = None
    local: bool = False
    """From Open-Meteo, not the seasonal choice."""


# Open-Meteo's answer --------------------------------------------------------------------------

WMO_SKIES: Mapping[int, Sky] = {
    0: Sky.CLEAR,
    1: Sky.CLEAR,
    2: Sky.PARTLY_CLOUDY,
    3: Sky.OVERCAST,
    45: Sky.FOG,
    48: Sky.FOG,
    51: Sky.DRIZZLE,
    53: Sky.DRIZZLE,
    55: Sky.DRIZZLE,
    56: Sky.SLEET,
    57: Sky.SLEET,
    61: Sky.RAIN,
    63: Sky.RAIN,
    65: Sky.HEAVY_RAIN,
    66: Sky.SLEET,
    67: Sky.SLEET,
    71: Sky.SNOW,
    73: Sky.SNOW,
    75: Sky.HEAVY_SNOW,
    77: Sky.SNOW,
    80: Sky.RAIN,
    81: Sky.RAIN,
    82: Sky.HEAVY_RAIN,
    85: Sky.SNOW,
    86: Sky.HEAVY_SNOW,
    95: Sky.THUNDERSTORM,
    96: Sky.THUNDERSTORM,
    97: Sky.THUNDERSTORM,
    99: Sky.THUNDERSTORM,
}
"""Every WMO weather interpretation code Open-Meteo documents, as a den sky. Any other code is an
answer that makes no sense."""

HOT_C = 28.0
"""At or above this, in °C, a dry sky feels hot: sunglasses by day, a fan in the evening."""
COLD_C = 0.0
"""At or below this, in °C, a dry sky feels cold."""
WINDY_KMH = 30.0
"""At or above this, in km/h at 10 m, the wind blows his scarf, unless it's storming."""


CONDITIONS: Mapping[int, str] = {
    0: "clear sky",
    1: "mainly clear",
    2: "partly cloudy",
    3: "overcast",
    45: "fog",
    48: "freezing fog",
    51: "light drizzle",
    53: "drizzle",
    55: "heavy drizzle",
    56: "light freezing drizzle",
    57: "heavy freezing drizzle",
    61: "light rain",
    63: "rain",
    65: "heavy rain",
    66: "light freezing rain",
    67: "heavy freezing rain",
    71: "light snow",
    73: "snow",
    75: "heavy snow",
    77: "snow grains",
    80: "light rain showers",
    81: "rain showers",
    82: "violent rain showers",
    85: "light snow showers",
    86: "heavy snow showers",
    95: "thunderstorm",
    96: "thunderstorm with light hail",
    97: "heavy thunderstorm",
    99: "thunderstorm with heavy hail",
}
"""Each WMO code in ``WMO_SKIES`` in words, for the assistant (#474)."""


@dataclass(frozen=True, slots=True)
class Observation:
    """Current conditions, as Open-Meteo reported them. The last three are None when the answer
    left them out or they made no sense, and for an answer stored before #474."""

    code: int
    temperature_c: float
    wind_kmh: float
    feels_like_c: float | None = None
    humidity_percent: float | None = None
    precipitation_mm: float | None = None
    """In the 15 minutes before the answer."""


def weather_for(observation: Observation) -> Weather | None:
    """The den's weather for ``observation``, or None for a code outside the WMO table."""
    sky = WMO_SKIES.get(observation.code)
    if sky is None:
        return None
    feel = None
    if observation.wind_kmh >= WINDY_KMH and sky is not Sky.THUNDERSTORM:
        feel = Feel.WINDY
    elif sky in DRY and observation.temperature_c >= HOT_C:
        feel = Feel.HOT
    elif sky in DRY and observation.temperature_c <= COLD_C:
        feel = Feel.COLD
    return Weather(sky, feel, local=True)


class WeatherFailure(StrEnum):
    """Why local weather failed. The value is what logs and the database record."""

    TIMEOUT = "timeout"
    NETWORK = "network"
    STATUS = "status"
    REDIRECT = "redirect"
    CONTENT_TYPE = "content_type"
    TOO_BIG = "too_big"
    BAD_JSON = "bad_json"
    BAD_ANSWER = "bad_answer"
    """JSON that parsed but makes no sense: a missing field, a number out of range, or an unknown code."""
    NOT_FOUND = "not_found"
    """Geocoding found no place for the postal code."""
    REFUSED = "refused"
    """A URL outside the allowlist: a bug, never sent."""
    ERROR = "error"
    """Anything else, such as a database error while storing the answer."""


class WeatherError(Exception):
    def __init__(self, reason: WeatherFailure) -> None:
        self.reason = reason
        super().__init__(reason.value)


def _number(value: object, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise WeatherError(WeatherFailure.BAD_ANSWER)
    if not low <= value <= high:
        raise WeatherError(WeatherFailure.BAD_ANSWER)
    return float(value)


def _maybe(value: object, low: float, high: float) -> float | None:
    """``value`` as a float if it's a number from ``low`` to ``high``, else None."""
    try:
        return _number(value, low, high)
    except WeatherError:
        return None


def _code(value: object) -> int | None:
    """``value`` as a WMO code in ``WMO_SKIES``, else None."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value not in WMO_SKIES:
        return None
    return value


TEMPERATURE_C = (-90.0, 60.0)
FEELS_LIKE_C = (-100.0, 70.0)
WIND_KMH = (0.0, 500.0)
PERCENT = (0.0, 100.0)
PRECIPITATION_NOW_MM = (0.0, 500.0)
PRECIPITATION_DAY_MM = (0.0, 2000.0)


def parse_current(answer: object) -> Observation:
    """The ``current`` block of a forecast answer, checked, or ``WeatherError(BAD_ANSWER)``. The
    code, temperature, and wind must make sense; the feels-like temperature, humidity, and
    precipitation are None when they're missing or don't."""
    current = answer.get("current") if isinstance(answer, dict) else None
    if not isinstance(current, dict):
        raise WeatherError(WeatherFailure.BAD_ANSWER)
    code = _code(current.get("weather_code"))
    if code is None:
        raise WeatherError(WeatherFailure.BAD_ANSWER)
    return Observation(
        code=code,
        temperature_c=_number(current.get("temperature_2m"), *TEMPERATURE_C),
        wind_kmh=_number(current.get("wind_speed_10m"), *WIND_KMH),
        feels_like_c=_maybe(current.get("apparent_temperature"), *FEELS_LIKE_C),
        humidity_percent=_maybe(current.get("relative_humidity_2m"), *PERCENT),
        precipitation_mm=_maybe(current.get("precipitation"), *PRECIPITATION_NOW_MM),
    )


# The forecast (#474) --------------------------------------------------------------------------

MAX_DAYS = 2
"""Today and tomorrow, in the household's time zone."""
MAX_HOURS = 49
"""Both days' hours, one more for a day when the clocks go back."""
_TIME_LENGTH = 32


@dataclass(frozen=True, slots=True)
class DayForecast:
    """One day's summary, a day in the household's time zone."""

    day: date
    code: int
    high_c: float
    low_c: float
    precipitation_chance: float | None
    """The day's highest chance of precipitation, in percent."""
    precipitation_mm: float | None
    sunrise: datetime | None
    sunset: datetime | None


@dataclass(frozen=True, slots=True)
class HourForecast:
    at: datetime
    """When the hour starts, UTC."""
    code: int
    temperature_c: float
    precipitation_chance: float | None


@dataclass(frozen=True, slots=True)
class Forecast:
    """Today's and tomorrow's summaries and hours, each in time order. Either can be empty, not
    both."""

    days: tuple[DayForecast, ...]
    hours: tuple[HourForecast, ...]


@dataclass(frozen=True, slots=True)
class Reading:
    """One forecast answer: the current conditions, and the forecast, or None when the answer had
    none that made sense."""

    observation: Observation
    forecast: Forecast | None


def _zone(timezone: str) -> ZoneInfo | None:
    try:
        return ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _local_day(value: object) -> date | None:
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _instant(value: object, zone: tzinfo) -> datetime | None:
    """An ISO 8601 time as UTC: a naive one is in ``zone``, as Open-Meteo sends them."""
    if not isinstance(value, str) or len(value) > _TIME_LENGTH:
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=zone)
    return at.astimezone(UTC)


def _columns(block: object, names: tuple[str, ...]) -> list[dict[str, object]]:
    """Open-Meteo's ``daily`` or ``hourly`` block, one dict per time. A field that's missing, or
    not a list as long as ``time``, is None in every row."""
    if not isinstance(block, dict):
        return []
    times = block.get("time")
    if not isinstance(times, list):
        return []
    columns = {}
    for name in names:
        values = block.get(name)
        columns[name] = values if isinstance(values, list) and len(values) == len(times) else [None] * len(times)
    return [{"time": t, **{name: columns[name][i] for name in names}} for i, t in enumerate(times)]


DAILY = (
    "weather_code",
    "temperature_2m_max",
    "temperature_2m_min",
    "precipitation_probability_max",
    "precipitation_sum",
    "sunrise",
    "sunset",
)
HOURLY = ("temperature_2m", "precipitation_probability", "weather_code")


def _day(
    day: date | None,
    code: object,
    high: object,
    low: object,
    chance: object,
    total: object,
    sunrise: datetime | None,
    sunset: datetime | None,
) -> DayForecast | None:
    """A day, checked: None unless its day, code, high, and low make sense."""
    found_code = _code(code)
    high_c, low_c = _maybe(high, *TEMPERATURE_C), _maybe(low, *TEMPERATURE_C)
    if day is None or found_code is None or high_c is None or low_c is None or low_c > high_c:
        return None
    return DayForecast(
        day=day,
        code=found_code,
        high_c=high_c,
        low_c=low_c,
        precipitation_chance=_maybe(chance, *PERCENT),
        precipitation_mm=_maybe(total, *PRECIPITATION_DAY_MM),
        sunrise=sunrise,
        sunset=sunset,
    )


def _hour(at: datetime | None, code: object, temperature: object, chance: object) -> HourForecast | None:
    """An hour, checked: None unless its time, code, and temperature make sense."""
    found_code, temperature_c = _code(code), _maybe(temperature, *TEMPERATURE_C)
    if at is None or found_code is None or temperature_c is None:
        return None
    return HourForecast(
        at=at, code=found_code, temperature_c=temperature_c, precipitation_chance=_maybe(chance, *PERCENT)
    )


def _forecast(days: list[DayForecast | None], hours: list[HourForecast | None]) -> Forecast | None:
    """The days and hours that made sense, each in order, one of each day or hour, at most
    ``MAX_DAYS`` and ``MAX_HOURS``; None when neither has any."""
    by_day = {d.day: d for d in days if d is not None}
    by_hour = {h.at: h for h in hours if h is not None}
    kept_days = tuple(by_day[k] for k in sorted(by_day))[:MAX_DAYS]
    kept_hours = tuple(by_hour[k] for k in sorted(by_hour))[:MAX_HOURS]
    if not kept_days and not kept_hours:
        return None
    return Forecast(kept_days, kept_hours)


def parse_forecast(answer: object, timezone: str) -> Forecast | None:
    """The ``daily`` and ``hourly`` blocks of a forecast answer, asked for in ``timezone``, or
    None when neither has a day or an hour that makes sense. Never raises: a missing or bad
    forecast leaves the current conditions to stand alone. A day, or an hour, whose time, code,
    or temperature makes no sense is left out; its chance of precipitation, total, sunrise, or
    sunset is None when it makes no sense."""
    zone = _zone(timezone)
    if zone is None or not isinstance(answer, dict):
        return None
    days = [
        _day(
            _local_day(row["time"]),
            row["weather_code"],
            row["temperature_2m_max"],
            row["temperature_2m_min"],
            row["precipitation_probability_max"],
            row["precipitation_sum"],
            _instant(row["sunrise"], zone),
            _instant(row["sunset"], zone),
        )
        for row in _columns(answer.get("daily"), DAILY)
    ]
    hours = [
        _hour(_instant(row["time"], zone), row["weather_code"], row["temperature_2m"], row["precipitation_probability"])
        for row in _columns(answer.get("hourly"), HOURLY)
    ]
    return _forecast(days, hours)


def parse_reading(answer: object, timezone: str) -> Reading:
    """A whole forecast answer: the current conditions (``parse_current``, which raises when they
    make no sense) and the forecast (``parse_forecast``, which never does)."""
    return Reading(parse_current(answer), parse_forecast(answer, timezone))


def forecast_to_json(forecast: Forecast) -> dict[str, Any]:
    """The forecast as ``local_weather.forecast`` stores it: times in UTC, days as dates."""

    def instant(at: datetime | None) -> str | None:
        return None if at is None else at.astimezone(UTC).isoformat()

    return {
        "days": [
            {
                "day": d.day.isoformat(),
                "code": d.code,
                "high_c": d.high_c,
                "low_c": d.low_c,
                "precipitation_chance": d.precipitation_chance,
                "precipitation_mm": d.precipitation_mm,
                "sunrise": instant(d.sunrise),
                "sunset": instant(d.sunset),
            }
            for d in forecast.days
        ],
        "hours": [
            {
                "at": instant(h.at),
                "code": h.code,
                "temperature_c": h.temperature_c,
                "precipitation_chance": h.precipitation_chance,
            }
            for h in forecast.hours
        ],
    }


def forecast_from_json(stored: object) -> Forecast | None:
    """What ``forecast_to_json`` stored, checked again as an answer is: a day or an hour that
    makes no sense is left out, and anything else that isn't the shape stored is None."""
    if not isinstance(stored, dict):
        return None
    days, hours = stored.get("days"), stored.get("hours")
    if not isinstance(days, list) or not isinstance(hours, list):
        return None
    zone = UTC

    def field(entry: object, name: str) -> object:
        return entry.get(name) if isinstance(entry, dict) else None

    return _forecast(
        [
            _day(
                _local_day(field(d, "day")),
                field(d, "code"),
                field(d, "high_c"),
                field(d, "low_c"),
                field(d, "precipitation_chance"),
                field(d, "precipitation_mm"),
                _instant(field(d, "sunrise"), zone),
                _instant(field(d, "sunset"), zone),
            )
            for d in days
        ],
        [
            _hour(
                _instant(field(h, "at"), zone),
                field(h, "code"),
                field(h, "temperature_c"),
                field(h, "precipitation_chance"),
            )
            for h in hours
        ],
    )


def fahrenheit(celsius: float) -> float:
    """``celsius`` in °F, to a tenth."""
    return round(celsius * 9 / 5 + 32, 1)


def mph(kmh: float) -> float:
    """``kmh`` in miles per hour, to a tenth."""
    return round(kmh / 1.609344, 1)


def inches(mm: float) -> float:
    """``mm`` in inches, to a hundredth."""
    return round(mm / 25.4, 2)


@dataclass(frozen=True, slots=True)
class Place:
    """Where a postal code is, rounded (``round_coordinate``), and what the place is called."""

    latitude: float
    longitude: float
    name: str


PLACE_NAME_LENGTH = 120


def round_coordinate(value: float) -> float:
    """To 0.1°, about 11 km: Dinnerbell never keeps or sends anything finer."""
    return round(value, 1)


def parse_place(answer: object) -> Place:
    """The first result of a geocoding answer, rounded, or ``WeatherError``: NOT_FOUND for no
    results, BAD_ANSWER for one that makes no sense."""
    if not isinstance(answer, dict):
        raise WeatherError(WeatherFailure.BAD_ANSWER)
    results = answer.get("results")
    if results is None or results == []:
        raise WeatherError(WeatherFailure.NOT_FOUND)
    if not isinstance(results, list) or not isinstance(results[0], dict):
        raise WeatherError(WeatherFailure.BAD_ANSWER)
    first = results[0]
    latitude = _number(first.get("latitude"), -90.0, 90.0)
    longitude = _number(first.get("longitude"), -180.0, 180.0)
    parts = [first.get("name"), first.get("admin1")]
    names = [" ".join(p.split()) for p in parts if isinstance(p, str) and p.strip()]
    if not names:
        raise WeatherError(WeatherFailure.BAD_ANSWER)
    name = ", ".join(dict.fromkeys(names))[:PLACE_NAME_LENGTH]
    return Place(round_coordinate(latitude), round_coordinate(longitude), name)


# The setting ------------------------------------------------------------------------------------

DEFAULT_COUNTRY = "US"
_COUNTRY = re.compile(r"[A-Z]{2}")
_POSTAL = re.compile(r"[A-Z0-9](?:[A-Z0-9 -]{0,8}[A-Z0-9])?")
_US_ZIP = re.compile(r"([0-9]{5})(?:-?[0-9]{4})?")


class InvalidLocation(ValueError):
    """A postal code or country that can't be one. The message is for the admin."""


def normalize_country(country: str) -> str:
    """Two capital letters (ISO 3166-1), US when blank, or ``InvalidLocation``."""
    country = country.strip().upper() or DEFAULT_COUNTRY
    if not _COUNTRY.fullmatch(country):
        raise InvalidLocation("Enter the country as two letters, such as US or CA.")
    return country


def normalize_location(postal_code: str, country: str) -> tuple[str, str]:
    """The postal code and country as Dinnerbell stores and sends them, or ``InvalidLocation``.

    The country is two letters (ISO 3166-1), US when blank. A US ZIP code is 5 digits; ZIP+4
    is accepted and sent as its first 5. Elsewhere, 2 to 10 letters, digits, spaces, or hyphens,
    in capitals."""
    country = normalize_country(country)
    code = " ".join(postal_code.split()).upper()
    if not code:
        raise InvalidLocation("Enter a ZIP or postal code to show local weather.")
    if country == "US":
        match = _US_ZIP.fullmatch(code)
        if match is None:
            raise InvalidLocation("Enter a 5-digit ZIP code, such as 12345.")
        return match.group(1), country
    if len(code) < 2 or not _POSTAL.fullmatch(code):
        raise InvalidLocation("Enter a postal code of 2 to 10 letters, digits, spaces, or hyphens.")
    return code, country


# Egress ----------------------------------------------------------------------------------------

GEOCODING_HOST = "geocoding-api.open-meteo.com"
FORECAST_HOST = "api.open-meteo.com"
ALLOWED_HOSTS = frozenset({GEOCODING_HOST, FORECAST_HOST})
"""The only hosts local weather calls (ADR 0011)."""
MAX_ANSWER_BYTES = 64 * 1024
DEADLINE_SECONDS = 5.0
"""For a whole request: connecting, waiting, and reading."""
CREDIT_URL = "https://open-meteo.com/"


def geocoding_url(postal_code: str, country: str) -> str:
    query = urlencode({"name": postal_code, "countryCode": country, "count": 1, "language": "en", "format": "json"})
    return f"https://{GEOCODING_HOST}/v1/search?{query}"


CURRENT = (
    "weather_code",
    "temperature_2m",
    "wind_speed_10m",
    "apparent_temperature",
    "relative_humidity_2m",
    "precipitation",
)


def forecast_url(latitude: float, longitude: float, timezone: str) -> str:
    """Current conditions at a rounded place, with today's and tomorrow's summaries and hours
    (#474), in °C, km/h, and mm. Days and hours are in ``timezone``, the household's: one request
    for all of it."""
    query = urlencode(
        {
            "latitude": f"{round_coordinate(latitude):.1f}",
            "longitude": f"{round_coordinate(longitude):.1f}",
            "current": ",".join(CURRENT),
            "daily": ",".join(DAILY),
            "hourly": ",".join(HOURLY),
            "forecast_days": MAX_DAYS,
            "temperature_unit": "celsius",
            "wind_speed_unit": "kmh",
            "precipitation_unit": "mm",
            "timezone": timezone,
        }
    )
    return f"https://{FORECAST_HOST}/v1/forecast?{query}"


def check_url(url: str) -> str:
    """``url`` if local weather may fetch it: https on 443 with no user info
    (``fetch_policy.parse_target``), to a host in ``ALLOWED_HOSTS``. Else ``WeatherError(REFUSED)``."""
    try:
        target = parse_target(url)
    except FetchError:
        raise WeatherError(WeatherFailure.REFUSED) from None
    if target.address is not None or target.host not in ALLOWED_HOSTS:
        raise WeatherError(WeatherFailure.REFUSED)
    return target.url


def check_content_type(value: str | None) -> None:
    mime = (value or "").partition(";")[0].strip().lower()
    if mime != "application/json":
        raise WeatherError(WeatherFailure.CONTENT_TYPE)


# When to ask ------------------------------------------------------------------------------------

REFRESH_MIN = timedelta(hours=1)
REFRESH_MAX = timedelta(hours=3)
"""The most time between two fetches, as they happen: the drawn wait plus up to one check."""
CHECK_INTERVAL = timedelta(minutes=5)
"""How often the scheduler looks for households that are due (``scheduler.runner``). A fetch
happens at the first check at or after its time, so up to this much later."""
DRAW_MAX = REFRESH_MAX - CHECK_INTERVAL
"""The longest wait drawn, so the fetch, at the first check after it, comes by REFRESH_MAX while
the checks run on schedule."""
FRESH_FOR = timedelta(hours=6)
"""How long an answer stays good: past this, the den falls back to the seasonal weather."""


def next_fetch(now: datetime, draw: float) -> datetime:
    """When to ask next, ``draw`` (from 0 to 1) of the way from ``REFRESH_MIN`` to ``DRAW_MAX``
    after ``now``, to the second, so households' requests never line up on the clock. With
    checks every ``CHECK_INTERVAL`` from ``now``, on schedule, the fetch happens 1 to 3 hours later."""
    if not 0.0 <= draw <= 1.0:
        raise ValueError("draw must be from 0 to 1")
    seconds = REFRESH_MIN.total_seconds() + draw * (DRAW_MAX - REFRESH_MIN).total_seconds()
    return now + timedelta(seconds=round(seconds))


def is_fresh(observed_at: datetime | None, now: datetime) -> bool:
    """Whether an answer fetched at ``observed_at`` is still good at ``now``. One from the future,
    after the clock moved back, isn't."""
    return observed_at is not None and timedelta(0) <= now - observed_at <= FRESH_FOR


# The household's setting and its last answer ---------------------------------------------------


@dataclass(frozen=True, slots=True)
class LocalWeather:
    """Admin's local weather setting, the place it found, and the last answer (``local_weather``)."""

    household_id: int
    enabled: bool
    postal_code: str
    country: str
    place: Place | None
    observation: Observation | None
    observed_at: datetime | None
    """When the last good answer arrived."""
    next_fetch_at: datetime | None
    failing_since: datetime | None
    failure: WeatherFailure | None
    forecast: Forecast | None = None
    """The last good answer's forecast (#474), or None when it had none."""

    @property
    def on(self) -> bool:
        """Turned on, with a place to ask about: only then does anything fetch or show the credit."""
        return self.enabled and self.place is not None

    def weather(self, now: datetime) -> Weather | None:
        """The local weather to show at ``now``: the last good answer while it's fresh, else None,
        and the den shows the seasonal weather."""
        if not self.on or self.observation is None or not is_fresh(self.observed_at, now):
            return None
        return weather_for(self.observation)
