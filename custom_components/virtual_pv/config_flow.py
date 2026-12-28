"""Config flow (UI only).

Setup: "user" (name, location, sources, loads) → "system" (inverter, export
limit) → "history" (back-fill start, history sources) → "plane" (menu: first PV
plane, simple or from the datasheets). Further planes are config subentries
("Add PV plane"); system settings are changed in the options flow.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.util import dt as dt_util
from homeassistant.helpers import selector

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
    CONF_MODULE_COUNT,
    CONF_MODULE_WP,
    CONF_NOCT,
    CONF_OTHER_LOSSES,
    CONF_PLANE_NAME,
    CONF_PLANE_START,
    CONF_SETUP,
    CONF_TEMP_COEF,
    CONF_TILT,
    DEFAULT_ANNUAL_LOSS_PCT,
    DEFAULT_AZIMUTH,
    DEFAULT_CALIBRATION,
    DEFAULT_EURO_EFF_PCT,
    DEFAULT_EXPORT_LIMIT_PCT,
    DEFAULT_FIRST_YEAR_LOSS_PCT,
    DEFAULT_INVERTER_EFF_PCT,
    DEFAULT_LOSSES_PCT,
    DEFAULT_NOCT,
    DEFAULT_OTHER_LOSSES_PCT,
    DEFAULT_TEMP_COEF_PCT,
    DOMAIN,
    EXISTING_PV_KEEP,
    EXISTING_PV_REPLACE,
    EXPORT_LIMIT_KW,
    EXPORT_LIMIT_OFF,
    EXPORT_LIMIT_PCT,
    OPEN_METEO_TERMS_URL,
    SETUP_DATASHEET,
    SETUP_SIMPLE,
    SUBENTRY_PLANE,
)

POWER_SENSOR = selector.EntitySelector(
    selector.EntitySelectorConfig(domain="sensor", device_class=SensorDeviceClass.POWER)
)
POWER_SENSORS = selector.EntitySelector(
    selector.EntitySelectorConfig(
        domain="sensor", device_class=SensorDeviceClass.POWER, multiple=True
    )
)
# History sources: power (hourly mean) or energy (hourly change) sensors.
HISTORY_SENSOR = selector.EntitySelector(
    selector.EntitySelectorConfig(
        domain="sensor", device_class=[SensorDeviceClass.POWER, SensorDeviceClass.ENERGY]
    )
)
HISTORY_SENSORS = selector.EntitySelector(
    selector.EntitySelectorConfig(
        domain="sensor", device_class=[SensorDeviceClass.POWER, SensorDeviceClass.ENERGY], multiple=True
    )
)

# Keys owned by each form; the options flow writes all of them (None = cleared).
SOURCE_KEYS = (
    CONF_GRID_IMPORT, CONF_GRID_EXPORT, CONF_EXISTING_PV, CONF_EXISTING_PV_MODE,
    CONF_EXCLUDED_LOADS, CONF_ADDED_LOADS,
)
SYSTEM_KEYS = (
    CONF_AC_LIMIT, CONF_INVERTER_EFF, CONF_EXPORT_LIMIT_MODE, CONF_EXPORT_LIMIT_KW,
    CONF_EXPORT_LIMIT_PCT,
)

HISTORY_KEYS = (
    CONF_HISTORY_START, CONF_HIST_IMPORT, CONF_HIST_EXPORT, CONF_HIST_EXISTING_PV,
    CONF_HIST_EXCLUDED, CONF_HIST_ADDED,
)

HISTORY_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_HISTORY_START): selector.DateSelector(),
        vol.Optional(CONF_HIST_IMPORT): HISTORY_SENSOR,
        vol.Optional(CONF_HIST_EXPORT): HISTORY_SENSOR,
        vol.Optional(CONF_HIST_EXISTING_PV): HISTORY_SENSOR,
        vol.Optional(CONF_HIST_EXCLUDED): HISTORY_SENSORS,
        vol.Optional(CONF_HIST_ADDED): HISTORY_SENSORS,
    }
)


def _number(min_: float, max_: float, step: float | str, unit: str | None = None) -> selector.NumberSelector:
    config = selector.NumberSelectorConfig(
        min=min_, max=max_, step=step, mode=selector.NumberSelectorMode.BOX
    )
    if unit is not None:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


def _select(key: str, options: list[str]) -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(options=options, translation_key=key)
    )


SOURCES_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_GRID_IMPORT): POWER_SENSOR,
        vol.Optional(CONF_GRID_EXPORT): POWER_SENSOR,
        vol.Optional(CONF_EXISTING_PV): POWER_SENSOR,
        vol.Required(CONF_EXISTING_PV_MODE, default=EXISTING_PV_KEEP): _select(
            CONF_EXISTING_PV_MODE, [EXISTING_PV_KEEP, EXISTING_PV_REPLACE]
        ),
        vol.Optional(CONF_EXCLUDED_LOADS): POWER_SENSORS,
        vol.Optional(CONF_ADDED_LOADS): POWER_SENSORS,
    }
)


SYSTEM_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_AC_LIMIT, default=10.0): _number(0.1, 1000, 0.1, "kW"),
        vol.Required(CONF_INVERTER_EFF, default=DEFAULT_INVERTER_EFF_PCT): _number(50, 100, 0.1, "%"),
        vol.Required(CONF_EXPORT_LIMIT_MODE, default=EXPORT_LIMIT_OFF): _select(
            CONF_EXPORT_LIMIT_MODE, [EXPORT_LIMIT_OFF, EXPORT_LIMIT_KW, EXPORT_LIMIT_PCT]
        ),
        vol.Optional(CONF_EXPORT_LIMIT_KW): _number(0, 1000, 0.1, "kW"),
        vol.Optional(CONF_EXPORT_LIMIT_PCT, default=DEFAULT_EXPORT_LIMIT_PCT): _number(0, 100, 1, "%"),
    }
)


PLANE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PLANE_NAME, default="Roof"): selector.TextSelector(),
        vol.Required(CONF_KWP): _number(0.1, 1000, 0.01, "kWp"),
        vol.Required(CONF_TILT, default=30): _number(0, 90, 1, "°"),
        vol.Required(CONF_AZIMUTH, default=DEFAULT_AZIMUTH): _number(0, 359, 1, "°"),
        vol.Required(CONF_LOSSES, default=DEFAULT_LOSSES_PCT): _number(0, 50, 0.1, "%"),
        vol.Required(CONF_TEMP_COEF, default=DEFAULT_TEMP_COEF_PCT): _number(-1, 0, 0.01, "%/K"),
        vol.Required(CONF_CALIBRATION, default=DEFAULT_CALIBRATION): _number(0.5, 1.5, 0.001),
        vol.Optional(CONF_PLANE_START): selector.DateSelector(),
    }
)

# The same plane from the module's and the inverter's datasheet.
DATASHEET_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PLANE_NAME, default="Roof"): selector.TextSelector(),
        vol.Required(CONF_MODULE_WP): _number(1, 2000, 0.1, "Wp"),
        vol.Required(CONF_MODULE_COUNT): _number(1, 100000, 1),
        vol.Required(CONF_TILT, default=30): _number(0, 90, 1, "°"),
        vol.Required(CONF_AZIMUTH, default=DEFAULT_AZIMUTH): _number(0, 359, 1, "°"),
        vol.Required(CONF_TEMP_COEF, default=DEFAULT_TEMP_COEF_PCT): _number(-1, 0, 0.001, "%/K"),
        vol.Required(CONF_NOCT, default=DEFAULT_NOCT): _number(30, 70, 0.1, "°C"),
        vol.Required(CONF_FIRST_YEAR_LOSS, default=DEFAULT_FIRST_YEAR_LOSS_PCT): _number(0, 10, 0.01, "%"),
        vol.Required(CONF_ANNUAL_LOSS, default=DEFAULT_ANNUAL_LOSS_PCT): _number(0, 5, 0.01, "%"),
        vol.Required(CONF_EURO_EFF, default=DEFAULT_EURO_EFF_PCT): _number(50, 100, 0.01, "%"),
        vol.Required(CONF_OTHER_LOSSES, default=DEFAULT_OTHER_LOSSES_PCT): _number(0, 50, 0.1, "%"),
        vol.Required(CONF_CALIBRATION, default=DEFAULT_CALIBRATION): _number(0.5, 1.5, 0.001),
        vol.Optional(CONF_PLANE_START): selector.DateSelector(),
    }
)


def datasheet_plane(user_input: dict[str, Any]) -> dict[str, Any]:
    """Data of a datasheet plane: the form's values and the resulting kWp."""
    kwp = round(user_input[CONF_MODULE_WP] * user_input[CONF_MODULE_COUNT] / 1000.0, 4)
    return {**user_input, CONF_SETUP: SETUP_DATASHEET, CONF_KWP: kwp}


def validate_sources(user_input: dict[str, Any]) -> dict[str, str]:
    errors: dict[str, str] = {}
    imp = user_input.get(CONF_GRID_IMPORT)
    if user_input.get(CONF_GRID_EXPORT) and user_input[CONF_GRID_EXPORT] == imp:
        errors[CONF_GRID_EXPORT] = "same_sensor"
    loads = set(user_input.get(CONF_EXCLUDED_LOADS) or []) | set(user_input.get(CONF_ADDED_LOADS) or [])
    if imp in loads:
        errors["base"] = "grid_in_loads"
    return errors


def validate_system(user_input: dict[str, Any]) -> dict[str, str]:
    mode = user_input.get(CONF_EXPORT_LIMIT_MODE, EXPORT_LIMIT_OFF)
    if mode == EXPORT_LIMIT_KW and user_input.get(CONF_EXPORT_LIMIT_KW) is None:
        return {CONF_EXPORT_LIMIT_KW: "required_for_mode"}
    if mode == EXPORT_LIMIT_PCT and user_input.get(CONF_EXPORT_LIMIT_PCT) is None:
        return {CONF_EXPORT_LIMIT_PCT: "required_for_mode"}
    return {}


class VirtualPVConfigFlow(ConfigFlow, domain=DOMAIN):
    """System, then inverter/limits, then the first plane."""

    VERSION = 2

    def __init__(self) -> None:
        self._system: dict[str, Any] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return VirtualPVOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_PLANE: PlaneSubentryFlow}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = validate_sources(user_input)
            if not errors:
                self._system = user_input
                return await self.async_step_system()

        cfg = self.hass.config
        schema = vol.Schema(
            {
                vol.Required(CONF_NAME, default="Virtual PV"): selector.TextSelector(),
                vol.Required(CONF_LATITUDE, default=cfg.latitude): _number(-90, 90, "any"),
                vol.Required(CONF_LONGITUDE, default=cfg.longitude): _number(-180, 180, "any"),
            }
        ).extend(SOURCES_SCHEMA.schema)
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
            description_placeholders={"terms_url": OPEN_METEO_TERMS_URL},
        )

    async def async_step_system(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = validate_system(user_input)
            if not errors:
                self._system.update(user_input)
                return await self.async_step_history()
        return self.async_show_form(
            step_id="system",
            data_schema=self.add_suggested_values_to_schema(SYSTEM_SCHEMA, user_input or {}),
            errors=errors,
        )

    async def async_step_history(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._system.update(user_input)
            return await self.async_step_plane()
        default = {CONF_HISTORY_START: f"{dt_util.now().year}-01-01"}
        return self.async_show_form(
            step_id="history", data_schema=self.add_suggested_values_to_schema(HISTORY_SCHEMA, default)
        )

    async def async_step_plane(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="plane", menu_options=[SETUP_SIMPLE, SETUP_DATASHEET])

    async def async_step_simple(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self._create(user_input)
        return self.async_show_form(step_id=SETUP_SIMPLE, data_schema=PLANE_SCHEMA)

    async def async_step_datasheet(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self._create(datasheet_plane(user_input))
        return self.async_show_form(step_id=SETUP_DATASHEET, data_schema=DATASHEET_SCHEMA)

    def _create(self, plane: dict[str, Any]) -> ConfigFlowResult:
        return self.async_create_entry(
            title=self._system[CONF_NAME],
            data={k: v for k, v in self._system.items() if k != CONF_NAME},
            subentries=[
                {
                    "data": plane,
                    "subentry_type": SUBENTRY_PLANE,
                    "title": plane[CONF_PLANE_NAME],
                    "unique_id": None,
                }
            ],
        )


class VirtualPVOptionsFlow(OptionsFlow):
    """Change sources/loads, then inverter/limits. Location stays fixed."""

    def __init__(self) -> None:
        self._new: dict[str, Any] = {}

    def _current(self) -> dict[str, Any]:
        merged = {**self.config_entry.data, **self.config_entry.options}
        return {k: v for k, v in merged.items() if v is not None}

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = validate_sources(user_input)
            if not errors:
                self._new = {k: user_input.get(k) for k in SOURCE_KEYS}
                return await self.async_step_system()
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(SOURCES_SCHEMA, user_input or self._current()),
            errors=errors,
        )

    async def async_step_system(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = validate_system(user_input)
            if not errors:
                self._new.update({k: user_input.get(k) for k in SYSTEM_KEYS})
                return await self.async_step_history()
        return self.async_show_form(
            step_id="system",
            data_schema=self.add_suggested_values_to_schema(SYSTEM_SCHEMA, user_input or self._current()),
            errors=errors,
        )

    async def async_step_history(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._new.update({k: user_input.get(k) or None for k in HISTORY_KEYS})
            return self.async_create_entry(data=self._new)
        return self.async_show_form(
            step_id="history",
            data_schema=self.add_suggested_values_to_schema(HISTORY_SCHEMA, self._current()),
        )


class PlaneSubentryFlow(ConfigSubentryFlow):
    """Add or reconfigure a PV plane, simple or from the datasheets."""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return self.async_show_menu(step_id="user", menu_options=[SETUP_SIMPLE, SETUP_DATASHEET])

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """The plane's present kind comes first; picking the other one converts the plane."""
        options = [SETUP_SIMPLE, SETUP_DATASHEET]
        if self._get_reconfigure_subentry().data.get(CONF_SETUP) == SETUP_DATASHEET:
            options.reverse()
        return self.async_show_menu(step_id="reconfigure", menu_options=options)

    async def async_step_simple(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if user_input is not None:
            return self._save(user_input)
        return self._form(SETUP_SIMPLE, PLANE_SCHEMA)

    async def async_step_datasheet(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if user_input is not None:
            return self._save(datasheet_plane(user_input))
        return self._form(SETUP_DATASHEET, DATASHEET_SCHEMA)

    def _form(self, step_id: str, schema: vol.Schema) -> SubentryFlowResult:
        if self.source == SOURCE_RECONFIGURE:
            schema = self.add_suggested_values_to_schema(schema, dict(self._get_reconfigure_subentry().data))
        return self.async_show_form(step_id=step_id, data_schema=schema)

    def _save(self, plane: dict[str, Any]) -> SubentryFlowResult:
        if self.source == SOURCE_RECONFIGURE:
            return self.async_update_and_abort(
                self._get_entry(), self._get_reconfigure_subentry(), title=plane[CONF_PLANE_NAME], data=plane
            )
        return self.async_create_entry(title=plane[CONF_PLANE_NAME], data=plane)
