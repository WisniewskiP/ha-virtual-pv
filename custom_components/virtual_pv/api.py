"""Open-Meteo client."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, UTC
import json
import logging
from typing import Any

import aiohttp

from .const import (
    OPEN_METEO_ARCHIVE_URL,
    OPEN_METEO_MAX_PAST_DAYS,
    OPEN_METEO_SATELLITE_MODEL,
    OPEN_METEO_SATELLITE_URL,
    OPEN_METEO_URL,
)
from .model import PlaneParams, WeatherSeries, compass_to_open_meteo_azimuth

_LOGGER = logging.getLogger(__name__)

# Wait after a history request per day it covered: about 200 of the 600 calls per minute.
PAUSE_PER_DAY_S = 0.02


class OpenMeteoError(Exception):
    """Open-Meteo request failed or returned unusable data."""


def _reason(text: str, params: dict[str, Any]) -> str:
    """Open-Meteo's own error text without the location; nothing from other senders (proxies)."""
    try:
        reason = str(json.loads(text)["reason"])[:200]
    except (ValueError, KeyError, TypeError):
        return ""
    for key in ("latitude", "longitude"):
        reason = reason.replace(str(params[key]), "…")
    return f": {reason}"


class NoCoverageError(OpenMeteoError):
    """The data set does not cover this location."""


def build_params(lat: float, lon: float, plane: PlaneParams) -> dict[str, Any]:
    """Query parameters for one plane."""
    return {
        "latitude": round(lat, 4),
        "longitude": round(lon, 4),
        "minutely_15": "global_tilted_irradiance,temperature_2m",
        "tilt": round(plane.tilt, 1),
        "azimuth": round(compass_to_open_meteo_azimuth(plane.azimuth), 1),
        "past_minutely_15": 8,
        "forecast_minutely_15": 8,
        "timeformat": "unixtime",
        "timezone": "UTC",
    }


def parse_response(payload: Any) -> WeatherSeries:
    """Turn an Open-Meteo JSON body into a WeatherSeries."""
    try:
        block = payload["minutely_15"]
        times = [float(t) for t in block["time"]]
        gti = list(block["global_tilted_irradiance"])
        temp = list(block["temperature_2m"])
    except (KeyError, TypeError, ValueError) as err:
        raise OpenMeteoError(f"unexpected response: {err}") from err
    if not times or len(times) != len(gti) or len(times) != len(temp):
        raise OpenMeteoError("empty or inconsistent minutely_15 block")
    if all(g is None for g in gti):
        raise OpenMeteoError("no irradiance values")
    return WeatherSeries(times=times, gti=gti, temperature=temp)


async def fetch_plane(
    session: aiohttp.ClientSession, lat: float, lon: float, plane: PlaneParams
) -> WeatherSeries:
    """Fetch the 15-minute series for one plane."""
    params = build_params(lat, lon, plane)
    # No location in the log.
    _LOGGER.debug(
        "Open-Meteo request for plane %s (tilt %s, azimuth %s)",
        plane.plane_id,
        params["tilt"],
        params["azimuth"],
    )
    return parse_response(await _get_json(session, OPEN_METEO_URL, params, 20))


# ---- hourly history ------------------------------------------


def hourly_params(lat: float, lon: float, plane: PlaneParams) -> dict[str, Any]:
    return {
        "latitude": round(lat, 4),
        "longitude": round(lon, 4),
        "hourly": "global_tilted_irradiance,temperature_2m",
        "tilt": round(plane.tilt, 1),
        "azimuth": round(compass_to_open_meteo_azimuth(plane.azimuth), 1),
        "timeformat": "unixtime",
        "timezone": "UTC",
    }


def hourly_by_start(payload: Any) -> dict[float, tuple[float, float]]:
    """Open-Meteo hourly block → {hour start (unix s): (mean GTI W/m², mean temperature °C)}.

    Hourly radiation is the mean of the PRECEDING hour (stamped at its end), so
    the hour starting at H gets the value stamped H+1. Temperature is an
    instantaneous value; the hour's mean is taken as the average of H and H+1.
    """
    try:
        block = payload["hourly"]
        times = [float(t) for t in block["time"]]
        gti = block["global_tilted_irradiance"]
        temp = block["temperature_2m"]
    except (KeyError, TypeError, ValueError) as err:
        raise OpenMeteoError(f"unexpected response: {err}") from err
    out: dict[float, tuple[float, float]] = {}
    for i in range(len(times) - 1):
        g, t0, t1 = gti[i + 1], temp[i], temp[i + 1]
        if g is None or t0 is None or t1 is None:
            continue
        out[times[i]] = (float(g), (float(t0) + float(t1)) / 2.0)
    return out


def hourly_gti_by_start(payload: Any) -> dict[float, float]:
    """Open-Meteo hourly block → {hour start (unix s): mean GTI W/m²}; missing hours are left out."""
    try:
        block = payload["hourly"]
        pairs = zip(block["time"], block["global_tilted_irradiance"], strict=True)
        return {float(t) - 3600.0: float(g) for t, g in pairs if g is not None}
    except (KeyError, TypeError, ValueError) as err:
        raise OpenMeteoError(f"unexpected response: {err}") from err


async def _get_json(session: aiohttp.ClientSession, url: str, params: dict[str, Any], timeout: float = 60) -> Any:
    """GET a JSON body. Errors never contain the request's URL: the location is in it."""
    try:
        async with asyncio.timeout(timeout):
            resp = await session.get(url, params=params)
            if resp.status != 200:
                text = await resp.text()
                if resp.status == 400 and "No data is available for this location" in text:
                    raise NoCoverageError("no data for this location")
                raise OpenMeteoError(f"HTTP {resp.status}{_reason(text, params)}")
            return await resp.json()
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:  # ValueError: not JSON
        raise OpenMeteoError(f"request failed: {type(err).__name__}") from None


class HourlyFetcher:
    """Hourly weather for the history, gentle on Open-Meteo's free limits (600 calls/min, 10,000/day).

    A request for a year counts as about 26 calls, so requests are spaced out,
    and answers are kept: a retry only asks for what is still missing.
    """

    def __init__(self, session: aiohttp.ClientSession, lat: float, lon: float) -> None:
        self._session, self._lat, self._lon = session, lat, lon
        self._answers: dict[tuple[str, str], Any] = {}
        self._pause = 0.0

    async def _get(self, url: str, params: dict[str, Any], days: int) -> Any:
        key = (url, json.dumps(params, sort_keys=True))
        if key not in self._answers:
            await asyncio.sleep(self._pause)
            self._pause = days * PAUSE_PER_DAY_S
            try:
                self._answers[key] = await _get_json(self._session, url, params)
            except NoCoverageError:
                self._answers[key] = None
        return self._answers[key]

    def forget(self) -> None:
        """The history is done: drop the kept answers."""
        self._answers.clear()

    async def fetch(
        self, plane: PlaneParams, start: date, end: date
    ) -> tuple[dict[float, tuple[float, float]], set[float]]:
        """Hourly (GTI, temperature) per hour start for [start, end] (UTC days, inclusive).

        Temperature: archive API; hours it does not cover yet come from the forecast
        API's past days. GTI: satellite (SARAH-3); hours without satellite data (the
        newest days, gaps, outside its area) keep the archive's or forecast's value.
        One archive and one satellite request per plane and year.

        Returns the hours and which of them have satellite GTI.
        """
        _LOGGER.debug("Open-Meteo archive for plane %s, %s to %s", plane.plane_id, start, end)
        out: dict[float, tuple[float, float]] = {}
        satellite: dict[float, float] = {}
        covered = True
        today = datetime.now(UTC).date()
        for year in range(start.year, end.year + 1):
            a = max(start, date(year, 1, 1))
            b = min(end, date(year, 12, 31))
            days = (b - a).days + 1
            params = hourly_params(self._lat, self._lon, plane) | {
                # one extra day so the last hour of b has its H+1 value
                "start_date": a.isoformat(),
                "end_date": min(date.fromordinal(b.toordinal() + 1), today).isoformat(),
            }
            if (answer := await self._get(OPEN_METEO_ARCHIVE_URL, params, days)) is None:
                raise OpenMeteoError("the weather archive has no data for this location")
            out.update(hourly_by_start(answer))
            if covered:
                params |= {"hourly": "global_tilted_irradiance", "models": OPEN_METEO_SATELLITE_MODEL}
                answer = await self._get(OPEN_METEO_SATELLITE_URL, params, days)
                if answer is None:
                    _LOGGER.info("No satellite irradiance for this location, the history uses the weather archive")
                    covered = False
                else:
                    satellite.update(hourly_gti_by_start(answer))
        complete = len(out) >= ((end - start).days + 1) * 24
        if not complete and (today - end).days < OPEN_METEO_MAX_PAST_DAYS:
            past = min((today - start).days + 1, OPEN_METEO_MAX_PAST_DAYS)
            params = hourly_params(self._lat, self._lon, plane) | {"past_days": past, "forecast_days": 1}
            for ts, v in hourly_by_start(await self._get(OPEN_METEO_URL, params, past)).items():
                out.setdefault(ts, v)
        used = satellite.keys() & out.keys()
        for ts in used:
            out[ts] = (satellite[ts], out[ts][1])
        return out, used
