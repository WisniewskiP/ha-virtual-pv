"""Counters after a start: Home Assistant's saved restore data vs the newer recorder states."""

from datetime import UTC, datetime, timedelta

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache_with_extra_data,
)
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er

from custom_components.virtual_pv.const import DOMAIN, OPEN_METEO_URL, SUBENTRY_PLANE

from .test_init import PLANE, SYSTEM, om_payload

NOW = datetime(2026, 6, 21, 10, 0, tzinfo=UTC)
SAVED = NOW - timedelta(minutes=20)
TOTAL = "sensor.test_pv_pv_energy"
DAILY = "sensor.test_pv_pv_energy_daily"
SAVED_KWH = "sensor.test_pv_grid_energy_saved"
TODAY = "2026-06-21T00:00:00+00:00"
KWH = {"unit_of_measurement": "kWh"}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_db_url, enable_custom_integrations):
    """The recorder database must be prepared before hass (overrides conftest)."""
    yield


@pytest.fixture
async def start(recorder_mock, hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
                freezer: FrozenDateTimeFactory):
    """Start the integration with saved values and later recorded states (minutes before now, state, attributes)."""
    await hass.config.async_set_time_zone("UTC")

    async def _start(recorded: dict[str, list[tuple[float, str, dict]]], existing: bool = True) -> None:
        for entity_id, states in recorded.items():
            for minutes, value, attributes in states:
                freezer.move_to(NOW - timedelta(minutes=minutes))
                hass.states.async_set(entity_id, value, attributes)
            await async_wait_recording_done(hass)
            hass.states.async_remove(entity_id)
        await async_wait_recording_done(hass)
        freezer.move_to(NOW)

        def saved(entity_id: str, value: float, unit: str) -> tuple[State, dict]:
            data = {"native_value": value, "native_unit_of_measurement": unit, "last_reset": TODAY}
            return State(entity_id, str(value), last_changed=SAVED, last_updated=SAVED), data

        mock_restore_cache_with_extra_data(
            hass, [saved(TOTAL, 10.0, "kWh"), saved(DAILY, 4.0, "kWh"), saved(SAVED_KWH, -3.0, "kWh")]
        )
        aioclient_mock.get(OPEN_METEO_URL, json=om_payload(NOW.timestamp()))
        hass.states.async_set("sensor.grid", "2000", {"unit_of_measurement": "W"})
        hass.states.async_set("sensor.balcony", "0.5", {"unit_of_measurement": "kW"})
        entry = MockConfigEntry(
            domain=DOMAIN, version=2, title="Test PV", data={**SYSTEM, "existing_pv_mode": "replace"},
            subentries_data=[{"data": PLANE, "subentry_type": SUBENTRY_PLANE, "title": "South", "unique_id": None}],
        )
        entry.add_to_hass(hass)
        if existing:  # the entities are older than what was saved for them
            freezer.move_to(NOW - timedelta(days=1))
            for key in ("pv_energy", "pv_energy_daily", "grid_energy_saved"):
                er.async_get(hass).async_get_or_create(
                    "sensor", DOMAIN, f"{entry.entry_id}_{key}", suggested_object_id=f"test_pv_{key}", config_entry=entry)
            freezer.move_to(NOW)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    return _start


def value(hass: HomeAssistant, entity_id: str) -> float:
    return float(hass.states.get(entity_id).state)


async def test_unclean_stop_continues_from_the_recorder(hass: HomeAssistant, start) -> None:
    await start({
        # the starting HA writes "unavailable" before the entity is added
        TOTAL: [(20, "10.0", KWH), (10, "10.5", KWH), (6, "10.7", KWH), (0.1, "unavailable", {})],
        DAILY: [(6, "4.7", {**KWH, "last_reset": TODAY})],
        SAVED_KWH: [(6, "-3.2", KWH)],  # negative: the replaced PV produced more
    })
    assert value(hass, TOTAL) == 10.7
    assert value(hass, DAILY) == 4.7
    assert value(hass, SAVED_KWH) == -3.2


async def test_saved_value_wins_when_it_is_newer(hass: HomeAssistant, start) -> None:
    """Clean stop: the recorder has nothing newer than the restore data."""
    await start({TOTAL: [(40, "9.5", KWH), (20, "10.0", KWH)]})
    assert value(hass, TOTAL) == 10.0


async def test_reset_before_an_unclean_stop_stays_reset(hass: HomeAssistant, start) -> None:
    """The newer value counts, even if it is the smaller one."""
    await start({TOTAL: [(20, "10.0", KWH), (6, "0.02", KWH)]})
    assert value(hass, TOTAL) == 0.02


async def test_recorded_period_that_has_ended_is_not_restored(hass: HomeAssistant, start) -> None:
    await start({DAILY: [(6, "8.0", {**KWH, "last_reset": "2026-06-20T00:00:00+00:00"})]})
    assert value(hass, DAILY) == 0


@pytest.mark.parametrize(("unit", "expected"), [("Wh", 10.7), ("m³", 10.0)])
async def test_recorded_state_in_another_unit(hass: HomeAssistant, start, unit: str, expected: float) -> None:
    """The user can show a counter in another unit; the crash protection still works."""
    await start({TOTAL: [(6, "10700", {"unit_of_measurement": unit})]})
    assert value(hass, TOTAL) == expected


async def test_values_of_a_deleted_system_are_not_restored(hass: HomeAssistant, start) -> None:
    """The saved values are older than the entities: they belong to an earlier system of the same name."""
    await start({TOTAL: [(6, "10.7", KWH)]}, existing=False)
    assert value(hass, TOTAL) == value(hass, DAILY) == value(hass, SAVED_KWH) == 0
