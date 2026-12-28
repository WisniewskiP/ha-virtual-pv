"""Sensors of Virtual PV."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    EntityCategory,
    UnitOfEnergy,
    UnitOfIrradiance,
    UnitOfPower,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.util import dt as dt_util, slugify

from . import VirtualPVConfigEntry
from .const import ATTRIBUTION, DOMAIN, EXISTING_PV_REPLACE, OLD_MONEY_KEYS
from .engine import (
    E_CURTAILED,
    E_EXPORT,
    E_IMPORT,
    E_PV,
    E_SAVED,
    PERIODS,
    Snapshot,
    VirtualPVEngine,
    period_key,
    plane_energy_key,
)
from .restore import async_newer_recorded_state, is_foreign


def system_device(entry: VirtualPVConfigEntry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=entry.title,
        manufacturer="Virtual PV",
        model="Modelled PV system (Open-Meteo)",
        entry_type=DeviceEntryType.SERVICE,
    )


@dataclass(frozen=True, kw_only=True)
class ValueDescription(SensorEntityDescription):
    value_fn: Callable[[Snapshot], float | None]


POWER = {
    "device_class": SensorDeviceClass.POWER,
    "state_class": SensorStateClass.MEASUREMENT,
    "native_unit_of_measurement": UnitOfPower.WATT,
    "suggested_display_precision": 0,
}

SYSTEM_POWER: tuple[ValueDescription, ...] = (
    ValueDescription(key="pv_power", translation_key="pv_power", value_fn=lambda s: s.pv_w, **POWER),
    ValueDescription(key="house_load_power", translation_key="house_load_power", value_fn=lambda s: s.house_w, **POWER),
    ValueDescription(key="virtual_grid_power", translation_key="virtual_grid_power", value_fn=lambda s: s.grid_w, **POWER),
)


def energy_description(key: str, translation_key: str, state_class: SensorStateClass) -> SensorEntityDescription:
    return SensorEntityDescription(
        key=key,
        translation_key=translation_key,
        device_class=SensorDeviceClass.ENERGY,
        state_class=state_class,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=3,
    )


ENERGY_SENSORS: tuple[SensorEntityDescription, ...] = tuple(
    energy_description(k, k, SensorStateClass.TOTAL_INCREASING) for k in (E_PV, E_IMPORT, E_EXPORT, E_CURTAILED)
)


def period_sensors(
    engine: VirtualPVEngine, entry: VirtualPVConfigEntry, device: DeviceInfo, total_key: str
) -> list[PeriodEnergySensor]:
    """Daily, weekly and monthly PV energy belonging to one total."""
    return [
        PeriodEnergySensor(
            engine,
            f"{entry.entry_id}_{period_key(total_key, p)}",
            device,
            energy_description(period_key(total_key, p), period_key(E_PV, p), SensorStateClass.TOTAL),
            p,
        )
        for p in PERIODS
    ]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: VirtualPVConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    engine = entry.runtime_data.engine
    device = system_device(entry)
    # Money sensors existed before 0.7.0; their recorded statistics stay.
    registry = er.async_get(hass)
    for key in OLD_MONEY_KEYS:
        if old := registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_{key}"):
            registry.async_remove(old)
    entities: list[SensorEntity] = [
        SnapshotSensor(engine, f"{entry.entry_id}_{d.key}", device, d) for d in SYSTEM_POWER
    ]
    entities += [EnergySensor(engine, f"{entry.entry_id}_{d.key}", device, d) for d in ENERGY_SENSORS]
    # Can only decrease if the virtual PV replaces an existing one that produces more.
    saved_class = (
        SensorStateClass.TOTAL if engine.config.existing_pv_mode == EXISTING_PV_REPLACE
        else SensorStateClass.TOTAL_INCREASING
    )
    entities.append(
        EnergySensor(engine, f"{entry.entry_id}_{E_SAVED}", device, energy_description(E_SAVED, E_SAVED, saved_class))
    )
    entities += period_sensors(engine, entry, device, E_PV)
    entities.append(WeatherAgeSensor(engine, f"{entry.entry_id}_weather_age", device))
    async_add_entities(entities)

    # One device per plane, linked to its config subentry and to the system device.
    system_dev = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        name=entry.title,
        manufacturer="Virtual PV",
        model="Modelled PV system (Open-Meteo)",
        entry_type=DeviceEntryType.SERVICE,
    )
    for plane in engine.planes:
        pdev = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_{plane.plane_id}")},
            name=plane.name,
            manufacturer="Virtual PV",
            model=f"PV plane {plane.kwp:g} kWp, {plane.tilt:g}°/{plane.azimuth:g}°",
            entry_type=DeviceEntryType.SERVICE,
            via_device_id=system_dev.id,
        )
        pid = plane.plane_id
        plane_entities: list[SensorEntity] = [
            SnapshotSensor(
                engine,
                f"{entry.entry_id}_{pid}_pv_power",
                pdev,
                ValueDescription(
                    key="plane_pv_power",
                    translation_key="plane_pv_power",
                    value_fn=lambda s, pid=pid: s.plane_w.get(pid),
                    **POWER,
                ),
            ),
            SnapshotSensor(
                engine,
                f"{entry.entry_id}_{pid}_irradiance",
                pdev,
                ValueDescription(
                    key="plane_irradiance",
                    translation_key="plane_irradiance",
                    value_fn=lambda s, pid=pid: s.plane_g.get(pid),
                    device_class=SensorDeviceClass.IRRADIANCE,
                    state_class=SensorStateClass.MEASUREMENT,
                    native_unit_of_measurement=UnitOfIrradiance.WATTS_PER_SQUARE_METER,
                    suggested_display_precision=0,
                    entity_category=EntityCategory.DIAGNOSTIC,
                    entity_registry_enabled_default=False,
                ),
            ),
        ]
        total_key = plane_energy_key(pid)
        energy_entities = [
            EnergySensor(
                engine,
                f"{entry.entry_id}_{total_key}",
                pdev,
                energy_description(total_key, E_PV, SensorStateClass.TOTAL_INCREASING),
            ),
            *period_sensors(engine, entry, pdev, total_key),
        ]
        for ent in energy_entities:
            # Planes of different systems often share a name ("South roof"): put the
            # system into the entity id instead of getting _2, _3 in random order.
            ent.entity_id = f"sensor.{slugify(f'{entry.title} {plane.name} {ent.entity_description.translation_key}')}"
        engine.plane_entities[pid] = [*plane_entities, *energy_entities]
        async_add_entities(engine.plane_entities[pid], config_subentry_id=pid)


# From the user's own sensors, no weather data in them.
NOT_FROM_WEATHER = {"house_load_power"}


class _Base(SensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        engine: VirtualPVEngine,
        unique_id: str,
        device: DeviceInfo,
        description: SensorEntityDescription | None = None,
    ) -> None:
        self.engine = engine
        if description is not None:
            self.entity_description = description
        if description is None or description.key not in NOT_FROM_WEATHER:
            self._attr_attribution = ATTRIBUTION
        self._attr_unique_id = unique_id
        self._attr_device_info = device

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.engine.add_listener(self._on_update))

    @callback
    def _on_update(self) -> None:
        self.async_write_ha_state()


class SnapshotSensor(_Base):
    entity_description: ValueDescription

    @property
    def available(self) -> bool:
        return self.native_value is not None

    @property
    def native_value(self) -> float | None:
        value = self.entity_description.value_fn(self.engine.snapshot)
        return None if value is None else round(value, 1)


class EnergySensor(_Base, RestoreEntity):
    async def async_added_to_hass(self) -> None:
        # Before super(), which subscribes to updates: nothing is written until restored.
        await self._async_restore()
        await super().async_added_to_hass()

    async def _async_restore(self) -> None:
        if (stored := await self.async_get_last_state()) is None or is_foreign(self, stored):
            return
        extra = await self.async_get_last_extra_data()
        data = {} if extra is None else extra.as_dict()
        value, reset = data.get("native_value"), data.get("last_reset")
        if recorded := await async_newer_recorded_state(self.hass, stored, UnitOfEnergy.KILO_WATT_HOUR):
            value, reset = recorded[0], recorded[1].attributes.get("last_reset")
        if self._can_decrease and reset and self.engine.saved_reset is None:
            self.engine.saved_reset = dt_util.parse_datetime(str(reset))
        try:
            self.engine.restore_total(self.entity_description.key, float(value))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            pass

    @property
    def native_value(self) -> float:
        return round(self.engine.totals[self.entity_description.key], 6)

    @property
    def _can_decrease(self) -> bool:
        return self.entity_description.state_class is SensorStateClass.TOTAL

    @property
    def last_reset(self) -> datetime | None:
        """Tells the statistics that a drop to 0 was a reset, for the counter that can also decrease."""
        return self.engine.saved_reset if self._can_decrease else None

    @property
    def extra_restore_state_data(self) -> CounterStoredData:
        return CounterStoredData(self.native_value, self.last_reset)


@dataclass
class CounterStoredData(ExtraStoredData):
    """Value of a counter and the time of its last reset, if it needs one."""

    native_value: float
    last_reset: datetime | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "native_value": self.native_value,
            "native_unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
            "last_reset": self.last_reset.isoformat() if self.last_reset else None,
        }


@dataclass
class PeriodStoredData(ExtraStoredData):
    """Value of a period counter and the start of its counting."""

    native_value: float
    last_reset: datetime

    def as_dict(self) -> dict[str, Any]:
        return {"native_value": self.native_value, "last_reset": self.last_reset.isoformat()}


class PeriodEnergySensor(_Base, RestoreEntity):
    """PV energy of the current day, week or month; starts again at 0 in the next one."""

    def __init__(
        self,
        engine: VirtualPVEngine,
        unique_id: str,
        device: DeviceInfo,
        description: SensorEntityDescription,
        period: str,
    ) -> None:
        super().__init__(engine, unique_id, device, description)
        self._period = period

    async def async_added_to_hass(self) -> None:
        await self._async_restore()
        await super().async_added_to_hass()

    async def _async_restore(self) -> None:
        if (extra := await self.async_get_last_extra_data()) is None:
            return
        if (stored := await self.async_get_last_state()) is None or is_foreign(self, stored):
            return
        data = extra.as_dict()
        if recorded := await async_newer_recorded_state(self.hass, stored, UnitOfEnergy.KILO_WATT_HOUR):
            data = {"native_value": recorded[0], "last_reset": recorded[1].attributes.get("last_reset")}
        try:
            value = float(data["native_value"])
            last_reset = dt_util.parse_datetime(data["last_reset"], raise_on_error=True)
        except (KeyError, TypeError, ValueError):
            return
        self.engine.restore_period(self.entity_description.key, value, last_reset)

    @property
    def extra_restore_state_data(self) -> PeriodStoredData:
        return PeriodStoredData(self.native_value, self.last_reset)

    @property
    def native_value(self) -> float:
        return round(self.engine.totals[self.entity_description.key], 6)

    @property
    def last_reset(self) -> datetime:
        return self.engine.last_reset[self._period]


class WeatherAgeSensor(_Base):
    _attr_translation_key = "weather_age"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_suggested_display_precision = 0

    @property
    def native_value(self) -> float | None:
        data = self.engine.coordinator.data
        if data is None:
            return None
        return round((dt_util.utcnow() - data.fetched_at).total_seconds() / 60.0, 1)
