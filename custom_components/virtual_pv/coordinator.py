"""Weather coordinator: Open-Meteo 15-minute data for every plane."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import OpenMeteoError, fetch_plane
from .const import DOMAIN, WEATHER_MAX_AGE, WEATHER_REFRESH
from .model import PlaneParams, WeatherSeries

_LOGGER = logging.getLogger(__name__)


@dataclass
class WeatherData:
    """Series per plane_id plus when it was fetched successfully."""

    series: dict[str, WeatherSeries]
    fetched_at: datetime


class WeatherCoordinator(DataUpdateCoordinator[WeatherData]):
    """Fetches all planes every 15 min; keeps old data up to 60 min on errors."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        lat: float,
        lon: float,
        planes: list[PlaneParams],
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} weather",
            update_interval=WEATHER_REFRESH,
        )
        self._lat = lat
        self._lon = lon
        self.planes = planes
        self._session = async_get_clientsession(hass)

    async def _async_update_data(self) -> WeatherData:
        try:
            series = {
                p.plane_id: await fetch_plane(self._session, self._lat, self._lon, p)
                for p in self.planes
            }
        except OpenMeteoError as err:
            old = self.data
            if old is not None and dt_util.utcnow() - old.fetched_at < WEATHER_MAX_AGE:
                _LOGGER.warning(
                    "Open-Meteo failed (%s); keeping data from %s", err, old.fetched_at
                )
                return old
            raise UpdateFailed(f"Open-Meteo: {err}") from err
        return WeatherData(series=series, fetched_at=dt_util.utcnow())

    def weather_usable(self, now: datetime) -> bool:
        """True if the last successful fetch is younger than 60 min."""
        return self.data is not None and now - self.data.fetched_at < WEATHER_MAX_AGE
