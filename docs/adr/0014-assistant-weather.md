# ADR 0014: The assistant reads the local weather Dinnerbell already has, with a forecast from the same request

| | |
|---|---|
| Status | Accepted |
| Date | 2026-12-16 |
| Builds on | [ADR 0011](0011-local-weather.md) (local weather), [ADR 0009](0009-optional-assistant.md) (the assistant) |
| Issue | [#474](https://github.com/dsmorgan/dinnerbell/issues/474) |

## Context

Since #319, Dinnerbell asks Open-Meteo for the current weather every 1 to 3 hours while an admin has local weather on, and only the den uses it. Members ask the assistant things the weather decides: whether to pick up in the rain, or what suits a hot day. #474 gives the assistant that weather, and enough of a forecast to answer about a meal later today or tomorrow.

The owner's constraints: the assistant never causes a fetch, and the forecast costs no extra request. The tool says when local weather is off, and when what it has is old.

## Decision

**One request, more of the answer.** The scheduler's forecast request (`domain.weather.forecast_url`) also asks for the feels-like temperature, relative humidity, and precipitation now; the high, low, main condition, chance and total of precipitation, sunrise, and sunset for 3 days; and each of their hours' temperature, chance of precipitation, and condition. It asks with `timezone=auto`, so Open-Meteo gives each day in the place's own time zone, worked out from the coordinates it already gets, and with `timeformat=unixtime`, so every time is an instant that a change of clocks can't repeat or skip. Nothing else is added: no second request, no new host, and the same schedule.

**Checked like the current conditions.** The domain parses and range-checks every value, as `parse_current` does. A day or an hour whose time, condition, or temperature makes no sense, or whose time is more than a day before or 3 days after the fetch, is left out; any other value that makes no sense is null. A day's date comes from its midnight and the answer's `utc_offset_seconds`. A missing or bad forecast never fails the refresh: the current conditions still save, and the forecast is null. The forecast is stored as JSON in `local_weather.forecast`, with times in UTC, and checked again, window included, on every read. A new answer replaces it; turning local weather off clears it with the rest of the answer.

**A read-only tool, `look_up_weather`, in any conversation.** It reads the stored row and the household's time zone, and nothing else: no request, no refresh, no change to `next_fetch_at` or any row. It returns:

- **Off**, when local weather is off or was never set up, with where an admin turns it on.
- **Waiting**, when it's on and the first answer hasn't arrived.
- **On**: the place's name, when the answer arrived, its age, the current conditions, today's and tomorrow's summaries in the household's time zone as of now, and each of their hours that hasn't ended. The third day keeps tomorrow there after midnight until the next refresh.
- **Stale**, past `FRESH_FOR` (6 hours): the same, marked stale, so the assistant says how old it is.
- **Failing**: when refreshes began failing, never why.

Temperatures go in °C and °F, wind in km/h and mph, and precipitation in mm and inches, with `units`, imperial for the United States, Liberia, and Myanmar and metric elsewhere, from the country Admin saved; the country itself never goes.

**The assistant brings weather up only when it helps.** The prompt tells it to look the weather up when the member asks, or when the weather would change its answer, such as rain at pickup time or a hot or cold day when it suggests meals, and otherwise to leave the weather out.

**Privacy.** When the assistant calls the tool, Anthropic gets the place's name and the weather: never the postal code, the country, or the coordinates. Open-Meteo gets nothing new. The Admin card says what Anthropic gets while the assistant is on.

## Reasoning

- **Reading only the stored row** keeps ADR 0011's limits whole: fetches stay 1 to 3 hours apart however often members ask, and the assistant never waits on Open-Meteo.
- **One request** keeps the egress rules, the deadline, and the 64 KB cap as they are. Three days of hours is a few kilobytes.
- **`timezone=auto`** keeps the request to what ADR 0011 already sends, and Open-Meteo always accepts it, where a household's zone name, which only Python's tz database checked, might be refused and cost the current conditions too. The place's zone is normally the household's; the tool still picks today and tomorrow, and shows times, in the household's.
- **Unix times** make each hour its own instant, so the repeated hour when the clocks go back, and the missing one when they go forward, come through as they are.
- **Lenient parsing of the forecast** matches what the den needs: the current conditions are what pages show, so a forecast the domain can't use never costs them.
- **JSON for the forecast** keeps a variable list of days and hours in one column, written whole by each refresh, without a child table to keep in step.
- **Both units, with a hint,** let the assistant answer in the household's own without a setting, and without guessing the country from a place's name.
- **Offering the tool in any conversation** fits what it returns: the weather isn't anyone's personal data, and every member sees the den.

## Consequences

- Migration 0054 adds `feels_like_c`, `humidity_percent`, `precipitation_mm`, and `forecast` to `local_weather`. They're null until the next refresh, within 3 hours.
- Each request to Anthropic lists one more tool.
