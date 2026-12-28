"""Virtual PV: a modelled PV system on top of a house's real grid measurement."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from types import MappingProxyType
from typing import Any
import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState, ConfigSubentry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .const import (
    CONF_AC_LIMIT,
    CONF_ADDED_LOADS,
    CONF_ANNUAL_LOSS,
    CONF_AZIMUTH,
    CONF_CALIBRATION,
    CONF_EURO_EFF,
    CONF_EXCLUDED_LOADS,
    CONF_EXISTING_PV,
    CONF_EXISTING_PV_MODE,
    CONF_EXPORT_LIMIT_KW,
    CONF_EXPORT_LIMIT_MODE,
    CONF_EXPORT_LIMIT_PCT,
    CONF_FIRST_YEAR_LOSS,
    CONF_GRID_EXPORT,
    CONF_GRID_IMPORT,
    CONF_HIST_ADDED,
    CONF_HIST_EXCLUDED,
    CONF_HIST_EXISTING_PV,
    CONF_HIST_EXPORT,
    CONF_HIST_IMPORT,
    CONF_HISTORY_START,
    CONF_INVERTER_EFF,
    CONF_KWP,
    CONF_LATITUDE,
    CONF_LONGITUDE,
    CONF_LOSSES,
    CONF_NOCT,
    CONF_OTHER_LOSSES,
    CONF_PLANE_ID,
    CONF_PLANE_NAME,
    CONF_PLANE_START,
    CONF_PLANES,
    CONF_SETUP,
    CONF_TEMP_COEF,
    CONF_TILT,
    DEFAULT_CALIBRATION,
    DEFAULT_INVERTER_EFF_PCT,
    DEFAULT_LOSSES_PCT,
    DEFAULT_TEMP_COEF_PCT,
    DOMAIN,
    EXISTING_PV_KEEP,
    EXPORT_LIMIT_OFF,
    EXPORT_LIMIT_PCT,
    OLD_PRICE_KEYS,
    SETUP_DATASHEET,
    SUBENTRY_PLANE,
)
from .coordinator import WeatherCoordinator
from .deleted import async_get_deleted
from .engine import SystemConfig, VirtualPVEngine
from .history import HistoryBackfill, HistorySources, async_remove_store
from .model import DatasheetParams, PlaneParams, export_limit_w

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
SERVICE_RESET = "reset_counters"
SERVICE_REBUILD = "rebuild_history"
SERVICE_CLEAR = "clear_history"


@dataclass
class VirtualPVRuntime:
    coordinator: WeatherCoordinator
    engine: VirtualPVEngine
    history: HistoryBackfill


type VirtualPVConfigEntry = ConfigEntry[VirtualPVRuntime]


def system_config(entry: ConfigEntry) -> dict[str, Any]:
    """Effective system settings: config-flow data overridden by options."""
    return {**entry.data, **entry.options}


def plane_start_ts(value: Any) -> float | None:
    """Local midnight of a plane's start date as unix time, None = always there."""
    if not value:
        return None
    try:
        return dt_util.start_of_local_day(date.fromisoformat(str(value))).timestamp()
    except ValueError:
        _LOGGER.warning("Ignoring invalid plane start date %r", value)
        return None


def plane_from_data(plane_id: str, d: dict[str, Any] | MappingProxyType) -> PlaneParams:
    sheet = d.get(CONF_SETUP) == SETUP_DATASHEET
    return PlaneParams(
        plane_id=plane_id,
        name=d.get(CONF_PLANE_NAME, plane_id),
        kwp=float(d[CONF_KWP]),
        tilt=float(d[CONF_TILT]),
        azimuth=float(d[CONF_AZIMUTH]),
        losses=float(d[CONF_OTHER_LOSSES] if sheet else d.get(CONF_LOSSES, DEFAULT_LOSSES_PCT)) / 100.0,
        temp_coef=float(d.get(CONF_TEMP_COEF, DEFAULT_TEMP_COEF_PCT)) / 100.0,
        calibration=float(d.get(CONF_CALIBRATION, DEFAULT_CALIBRATION)),
        start_ts=plane_start_ts(d.get(CONF_PLANE_START)),
        datasheet=DatasheetParams(
            noct=float(d[CONF_NOCT]),
            inverter_efficiency=float(d[CONF_EURO_EFF]) / 100.0,
            first_year_loss=float(d[CONF_FIRST_YEAR_LOSS]) / 100.0,
            annual_loss=float(d[CONF_ANNUAL_LOSS]) / 100.0,
        ) if sheet else None,
    )


def planes_from_entry(entry: ConfigEntry) -> list[PlaneParams]:
    """Planes of a system = its config subentries of type 'plane'."""
    return [
        plane_from_data(sub.subentry_id, sub.data)
        for sub in entry.subentries.values()
        if sub.subentry_type == SUBENTRY_PLANE
    ]


def build_system_config(conf: dict[str, Any], planes: list[PlaneParams]) -> SystemConfig:
    def num(key: str) -> float | None:
        v = conf.get(key)
        return None if v in (None, "") else float(v)

    ac_limit = num(CONF_AC_LIMIT)
    return SystemConfig(
        grid_import=conf[CONF_GRID_IMPORT],
        grid_export=conf.get(CONF_GRID_EXPORT) or None,
        existing_pv=conf.get(CONF_EXISTING_PV) or None,
        existing_pv_mode=conf.get(CONF_EXISTING_PV_MODE, EXISTING_PV_KEEP),
        excluded_loads=tuple(conf.get(CONF_EXCLUDED_LOADS) or ()),
        added_loads=tuple(conf.get(CONF_ADDED_LOADS) or ()),
        ac_limit_w=ac_limit * 1000.0 if ac_limit else None,
        inverter_efficiency=float(conf.get(CONF_INVERTER_EFF, DEFAULT_INVERTER_EFF_PCT)) / 100.0,
        export_limit_w=export_limit_w(
            conf.get(CONF_EXPORT_LIMIT_MODE, EXPORT_LIMIT_OFF),
            num(CONF_EXPORT_LIMIT_KW),
            num(CONF_EXPORT_LIMIT_PCT),
            sum(p.kwp for p in planes),
        ),
        export_limit_is_percent=conf.get(CONF_EXPORT_LIMIT_MODE) == EXPORT_LIMIT_PCT,
    )


def history_start(conf: dict[str, Any]) -> date | None:
    value = conf.get(CONF_HISTORY_START)
    if not value:
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        _LOGGER.warning("Ignoring invalid history start date %r", value)
        return None


def history_sources(conf: dict[str, Any], sc: SystemConfig) -> HistorySources:
    """History override per role, else the live source."""
    return HistorySources(
        grid_import=conf.get(CONF_HIST_IMPORT) or sc.grid_import,
        grid_export=conf.get(CONF_HIST_EXPORT) or sc.grid_export,
        existing_pv=conf.get(CONF_HIST_EXISTING_PV) or sc.existing_pv,
        excluded=tuple(conf.get(CONF_HIST_EXCLUDED) or sc.excluded_loads),
        added=tuple(conf.get(CONF_HIST_ADDED) or sc.added_loads),
    )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    def loaded(call: ServiceCall) -> VirtualPVConfigEntry:
        entry_id = call.data["config_entry_id"]
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
            raise ServiceValidationError(f"Virtual PV entry {entry_id} is not loaded")
        return entry

    def confirmed(call: ServiceCall) -> None:
        if call.data.get("confirm") is not True:
            raise ServiceValidationError("Set confirm: true to change the history statistics")

    async def reset(call: ServiceCall) -> None:
        loaded(call).runtime_data.engine.reset_counters()

    async def rebuild(call: ServiceCall) -> None:
        confirmed(call)
        history = loaded(call).runtime_data.history
        if history.start is None:
            raise ServiceValidationError("No history start date is configured")
        await history.async_sync(force=True)

    async def clear(call: ServiceCall) -> None:
        confirmed(call)
        await loaded(call).runtime_data.history.async_clear()

    await async_get_deleted(hass)  # shows open warnings again after a restart
    entry_schema = vol.Schema({vol.Required("config_entry_id"): cv.string})
    confirm_schema = entry_schema.extend({vol.Required("confirm"): cv.boolean})
    hass.services.async_register(DOMAIN, SERVICE_RESET, reset, schema=entry_schema)
    hass.services.async_register(DOMAIN, SERVICE_REBUILD, rebuild, schema=confirm_schema)
    hass.services.async_register(DOMAIN, SERVICE_CLEAR, clear, schema=confirm_schema)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """v1: planes in entry.data → v2: planes as config subentries."""
    if entry.version > 2:
        return False
    if entry.version == 1:
        data = dict(entry.data)
        for plane in data.pop(CONF_PLANES, []):
            plane = {k: v for k, v in plane.items() if k != CONF_PLANE_ID}
            hass.config_entries.async_add_subentry(
                entry,
                ConfigSubentry(
                    data=MappingProxyType(plane),
                    subentry_type=SUBENTRY_PLANE,
                    title=plane.get(CONF_PLANE_NAME, "PV plane"),
                    unique_id=None,
                ),
            )
        hass.config_entries.async_update_entry(entry, data=data, version=2)
        _LOGGER.info("Migrated Virtual PV entry %s to version 2 (planes as subentries)", entry.title)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: VirtualPVConfigEntry) -> bool:
    conf = system_config(entry)
    planes = planes_from_entry(entry)
    coordinator = WeatherCoordinator(
        hass, entry, float(conf[CONF_LATITUDE]), float(conf[CONF_LONGITUDE]), planes
    )
    if planes:
        await coordinator.async_config_entry_first_refresh()

    sc = build_system_config(conf, planes)
    engine = VirtualPVEngine(hass, coordinator, planes, sc)
    history = HistoryBackfill(
        hass, entry.entry_id, float(conf[CONF_LATITUDE]), float(conf[CONF_LONGITUDE]), planes, sc,
        history_start(conf), history_sources(conf, sc), {k: conf.get(k) for k in OLD_PRICE_KEYS},
    )
    await history.async_load()
    entry.runtime_data = VirtualPVRuntime(coordinator=coordinator, engine=engine, history=history)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await (await async_get_deleted(hass)).async_claim(entry)
    engine.async_start()
    entry.async_on_unload(engine.async_stop)
    entry.async_on_unload(history.async_stop)

    async def _start_history(_hass: HomeAssistant) -> None:
        entry.async_create_background_task(hass, history.async_sync(), f"{DOMAIN} history")

    entry.async_on_unload(async_at_started(hass, _start_history))
    # Options or plane (subentry) changes → reload with the new configuration.
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def _async_reload(hass: HomeAssistant, entry: VirtualPVConfigEntry) -> None:
    # Deleted planes. Their entities can be gone from the registry already, depending on the HA version.
    engine = entry.runtime_data.engine
    for plane in engine.planes:
        if plane.plane_id not in entry.subentries:
            ids = [e.entity_id for e in engine.plane_entities.pop(plane.plane_id, []) if e.entity_id]
            await (await async_get_deleted(hass)).async_add(f"{entry.title}, {plane.name}", ids)
    hass.config_entries.async_schedule_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """The system was deleted; its entities still exist at this point."""
    ids = [
        e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.domain == Platform.SENSOR
    ]
    await async_remove_store(hass, entry.entry_id)
    await (await async_get_deleted(hass)).async_add(entry.title, ids)


async def async_unload_entry(hass: HomeAssistant, entry: VirtualPVConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
