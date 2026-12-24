"""Binary sensor: weather data problem."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import VirtualPVConfigEntry
from .const import ATTRIBUTION
from .sensor import system_device


async def async_setup_entry(
    hass: HomeAssistant,
    entry: VirtualPVConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([WeatherProblemSensor(entry)])


class WeatherProblemSensor(BinarySensorEntity):
    """On = no usable weather data (older than 60 min or not covering now)."""

    _attr_attribution = ATTRIBUTION
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "weather_problem"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: VirtualPVConfigEntry) -> None:
        self.engine = entry.runtime_data.engine
        self._attr_unique_id = f"{entry.entry_id}_weather_problem"
        self._attr_device_info = system_device(entry)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.engine.add_listener(self._on_update))

    @callback
    def _on_update(self) -> None:
        self.async_write_ha_state()

    @property
    def is_on(self) -> bool:
        if not self.engine.planes:
            return False
        return not self.engine.coordinator.weather_usable(dt_util.utcnow()) or (
            self.engine.snapshot.missing == "weather"
        )
