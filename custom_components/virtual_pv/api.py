"""Open-Meteo client."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, UTC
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


class OpenMeteoError(Exception):
    """Open-Meteo request failed or returned unusable data."""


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
    try:
        async with asyncio.timeout(20):
            resp = await session.get(OPEN_METEO_URL, params=params)
            if resp.status != 200:
                text = (await resp.text())[:200]
                raise OpenMeteoError(f"HTTP {resp.status}: {text}")
            payload = await resp.json()
    except (aiohttp.ClientError, TimeoutError) as err:
        raise OpenMeteoError(f"request failed: {err!r}") from err
    return parse_response(payload)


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


async def _get_json(session: aiohttp.ClientSession, url: str, params: dict[str, Any]) -> Any:
    try:
        async with asyncio.timeout(60):
            resp = await session.get(url, params=params)
            if resp.status != 200:
                text = (await resp.text())[:200]
                if resp.status == 400 and "No data is available for this location" in text:
                    raise NoCoverageError(text)
                raise OpenMeteoError(f"HTTP {resp.status}: {text}")
            return await resp.json()
    except (aiohttp.ClientError, TimeoutError) as err:
        raise OpenMeteoError(f"request failed: {err!r}") from err


async def fetch_plane_hourly(
    session: aiohttp.ClientSession, lat: float, lon: float, plane: PlaneParams, start: date, end: date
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
    for year in range(start.year, end.year + 1):
        a = max(start, date(year, 1, 1))
        b = min(end, date(year, 12, 31))
        params = hourly_params(lat, lon, plane) | {
            # one extra day so the last hour of b has its H+1 value
            "start_date": a.isoformat(),
            "end_date": min(date.fromordinal(b.toordinal() + 1), datetime.now(UTC).date()).isoformat(),
        }
        out.update(hourly_by_start(await _get_json(session, OPEN_METEO_ARCHIVE_URL, params)))
        if covered:
            params |= {"hourly": "global_tilted_irradiance", "models": OPEN_METEO_SATELLITE_MODEL}
            try:
                satellite.update(hourly_gti_by_start(await _get_json(session, OPEN_METEO_SATELLITE_URL, params)))
            except NoCoverageError:
                _LOGGER.info("No satellite irradiance for this location, the history uses the weather archive")
                covered = False
    today = datetime.now(UTC).date()
    past = min((today - start).days + 1, OPEN_METEO_MAX_PAST_DAYS)
    params = hourly_params(lat, lon, plane) | {"past_days": past, "forecast_days": 1}
    try:
        recent = hourly_by_start(await _get_json(session, OPEN_METEO_URL, params))
    except OpenMeteoError as err:
        _LOGGER.debug("Open-Meteo forecast past days not available: %s", err)
        recent = {}
    for ts, v in recent.items():
        out.setdefault(ts, v)
    used = satellite.keys() & out.keys()
    for ts in used:
        out[ts] = (satellite[ts], out[ts][1])
    return out, used
