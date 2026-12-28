"""Integration tests: fake sensors + fake Open-Meteo response → entities and counters."""

from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.virtual_pv.const import DOMAIN, OPEN_METEO_URL, SUBENTRY_PLANE
from custom_components.virtual_pv.model import PlaneParams, plane_dc_power_w

NOW = "2026-06-21 10:00:00+00:00"
G = 600.0
T = 20.0
SYSTEM = {
    "latitude": 52.5,
    "longitude": 13.4,
    "grid_import_power": "sensor.grid",
    "existing_pv_power": "sensor.balcony",
    "existing_pv_mode": "keep",
    "ac_limit_kw": 15.0,
}
PLANE = {
    "plane_name": "South",
    "kwp": 12,
    "tilt": 35,
    "azimuth": 180,
    "losses_pct": 14.0,
    "temp_coef_pct": -0.37,
    "calibration": 0.95,
}
EXPECTED_PV = plane_dc_power_w(PlaneParams("x", "South", 12, 35, 180, 0.14, -0.0037, 0.95), G, T)


def om_payload(now_ts: float) -> dict:
    times = [now_ts + i * 900 for i in range(-8, 9)]
    return {
        "minutely_15": {
            "time": times,
            "global_tilted_irradiance": [G] * len(times),
            "temperature_2m": [T] * len(times),
        }
    }


def state(hass: HomeAssistant, entity_id: str) -> float | str:
    s = hass.states.get(entity_id)
    assert s is not None, entity_id
    try:
        return float(s.state)
    except ValueError:
        return s.state


async def tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, n: int = 1, s: int = 10) -> None:
    for _ in range(n):
        freezer.tick(timedelta(seconds=s))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()


@pytest.fixture
def setup(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: FrozenDateTimeFactory):
    """Return an async factory that sets up a system with given data/options/planes."""
    freezer.move_to(NOW)
    aioclient_mock.get(OPEN_METEO_URL, json=om_payload(dt_util.utcnow().timestamp()))
    hass.states.async_set("sensor.grid", "2000", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.balcony", "0.5", {"unit_of_measurement": "kW"})

    async def _setup(data=None, options=None, planes=(PLANE,)) -> MockConfigEntry:
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="Test PV",
            version=2,
            data={**SYSTEM, **(data or {})},
            options=options or {},
            subentries_data=[
                {"data": p, "subentry_type": SUBENTRY_PLANE, "title": p["plane_name"], "unique_id": None}
                for p in planes
            ],
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        return entry

    return _setup


async def test_setup_and_powers(hass: HomeAssistant, setup, aioclient_mock) -> None:
    entry = await setup()
    assert entry.state is ConfigEntryState.LOADED
    (_, url, _, _) = aioclient_mock.mock_calls[0]
    assert url.query["azimuth"] == "0.0" and url.query["tilt"] == "35.0"
    assert state(hass, "sensor.test_pv_pv_power") == pytest.approx(EXPECTED_PV, abs=0.1)
    assert state(hass, "sensor.south_pv_power") == pytest.approx(EXPECTED_PV, abs=0.1)
    # house = 2000 + 500; PV total = virtual + balcony (keep)
    assert state(hass, "sensor.test_pv_house_load_power") == 2500
    assert state(hass, "sensor.test_pv_virtual_grid_power") == pytest.approx(2500 - EXPECTED_PV - 500, abs=0.1)
    assert state(hass, "binary_sensor.test_pv_weather_data_problem") == "off"
    assert state(hass, "sensor.test_pv_weather_data_age") == 0


async def test_attribution(hass: HomeAssistant, setup) -> None:
    """Everything calculated from the weather names Open-Meteo; purely measured values don't."""
    await setup()

    def credit(entity_id: str) -> str | None:
        return hass.states.get(entity_id).attributes.get("attribution")

    for eid in ("sensor.test_pv_pv_power", "sensor.test_pv_virtual_grid_import", "sensor.test_pv_pv_energy_daily",
                "sensor.south_pv_power", "sensor.test_pv_grid_energy_saved", "binary_sensor.test_pv_weather_data_problem"):
        assert "Open-Meteo.com" in credit(eid), eid
    assert credit("sensor.test_pv_house_load_power") is None


async def test_counters_integrate(hass: HomeAssistant, setup, freezer) -> None:
    await setup()
    await tick(hass, freezer, 36)  # 6 minutes
    assert state(hass, "sensor.test_pv_pv_energy") == pytest.approx(EXPECTED_PV * 0.1 / 1000, rel=1e-3)
    assert state(hass, "sensor.test_pv_virtual_grid_export") == pytest.approx(
        (EXPECTED_PV + 500 - 2500) * 0.1 / 1000, rel=1e-3
    )
    assert state(hass, "sensor.test_pv_virtual_grid_import") == 0
    assert state(hass, "sensor.test_pv_curtailed_energy") == 0


async def test_inverter_efficiency(hass: HomeAssistant, setup) -> None:
    await setup(data={"inverter_efficiency_pct": 96.0})
    assert state(hass, "sensor.test_pv_pv_power") == pytest.approx(EXPECTED_PV * 0.96, abs=0.1)


DATASHEET_PLANE = {
    "setup": "datasheet", "plane_name": "South", "module_wp": 440, "module_count": 25, "kwp": 11.0, "tilt": 35,
    "azimuth": 180, "temp_coef_pct": -0.29, "noct": 43, "first_year_loss_pct": 1, "annual_loss_pct": 0.4,
    "euro_efficiency_pct": 97.5, "other_losses_pct": 9, "calibration": 1.0,
}


async def test_datasheet_plane(hass: HomeAssistant, setup) -> None:
    from custom_components.virtual_pv.diagnostics import async_get_config_entry_diagnostics

    # the system's inverter efficiency is not applied on top
    entry = await setup(data={"inverter_efficiency_pct": 50.0}, planes=(DATASHEET_PLANE,))
    tcell = T + G / 800 * 23
    dc = 11_000 * G / 1000 * (1 - 0.0029 * (tcell - 25)) * 0.91 * 0.99
    assert state(hass, "sensor.south_pv_power") == pytest.approx(dc, abs=0.1)
    assert state(hass, "sensor.test_pv_pv_power") == pytest.approx(dc * 0.975, abs=0.1)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["planes"][0]["datasheet"]["noct"] == 43


async def test_datasheet_plane_ages_live(hass: HomeAssistant, setup) -> None:
    await setup(planes=(DATASHEET_PLANE, {**DATASHEET_PLANE, "plane_name": "Old", "start_date": "2015-06-21"}))
    # 11 years: 1 % for the first, 0.4 % for each of the ten after it
    assert state(hass, "sensor.old_pv_power") == pytest.approx(
        state(hass, "sensor.south_pv_power") * 0.95 / 0.99, rel=1e-4)


async def test_two_planes_and_ac_limit(hass: HomeAssistant, setup) -> None:
    east = {**PLANE, "plane_name": "East", "azimuth": 90}
    await setup(data={"ac_limit_kw": 10.0}, planes=(PLANE, east))
    # same fake irradiance for both → each plane EXPECTED_PV, sum clipped at 10 kW
    assert state(hass, "sensor.east_pv_power") == pytest.approx(EXPECTED_PV, abs=0.1)
    assert state(hass, "sensor.test_pv_pv_power") == 10_000


async def test_excluded_and_added_loads(hass: HomeAssistant, setup) -> None:
    hass.states.async_set("sensor.wallbox", "1500", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.ev_plan", "0.7", {"unit_of_measurement": "kW"})
    await setup(data={"excluded_loads": ["sensor.wallbox"], "added_loads": ["sensor.ev_plan"]})
    assert state(hass, "sensor.test_pv_house_load_power") == 2000 + 500 - 1500 + 700


async def test_missing_load_pauses(hass: HomeAssistant, setup, freezer) -> None:
    hass.states.async_set("sensor.wallbox", "0", {"unit_of_measurement": "W"})
    entry = await setup(data={"excluded_loads": ["sensor.wallbox"]})
    hass.states.async_set("sensor.wallbox", "unavailable")
    await tick(hass, freezer, 6)  # 1 min: last valid value bridges the dropout
    assert state(hass, "sensor.test_pv_house_load_power") == 2500
    counted = state(hass, "sensor.test_pv_pv_energy")
    assert counted > 0
    await tick(hass, freezer, 30)  # after 5 min: pause
    assert state(hass, "sensor.test_pv_house_load_power") == "unavailable"
    paused = state(hass, "sensor.test_pv_pv_energy")
    await tick(hass, freezer, 12)
    assert state(hass, "sensor.test_pv_pv_energy") == paused
    hass.states.async_set("sensor.wallbox", "0", {"unit_of_measurement": "W"})
    await tick(hass, freezer)
    gaps = list(entry.runtime_data.engine.gaps)
    assert gaps and gaps[-1]["reason"] == "load"


async def test_export_limit_curtails(hass: HomeAssistant, setup, freezer) -> None:
    hass.states.async_set("sensor.grid", "0", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.balcony", "0", {"unit_of_measurement": "W"})
    await setup(data={"export_limit_mode": "percent", "export_limit_pct": 30})
    limit = 0.3 * 12_000
    assert EXPECTED_PV > limit
    assert state(hass, "sensor.test_pv_virtual_grid_power") == pytest.approx(-EXPECTED_PV, abs=0.1)
    await tick(hass, freezer, 360)  # 1 h
    assert state(hass, "sensor.test_pv_virtual_grid_export") == pytest.approx(limit / 1000, rel=1e-3)
    assert state(hass, "sensor.test_pv_curtailed_energy") == pytest.approx((EXPECTED_PV - limit) / 1000, rel=1e-3)


async def test_grid_energy_saved(hass: HomeAssistant, setup, freezer) -> None:
    """Only what the PV takes off the grid import counts, not its export and not an excluded load."""
    hass.states.async_set("sensor.grid", "3000", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.balcony", "0", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.wallbox", "2500", {"unit_of_measurement": "W"})
    await setup(data={"excluded_loads": ["sensor.wallbox"]})
    assert hass.states.get("sensor.test_pv_grid_energy_saved").attributes["state_class"] == "total_increasing"
    await tick(hass, freezer, 360)  # 1 h
    assert state(hass, "sensor.test_pv_grid_energy_saved") == pytest.approx(0.5, rel=1e-3)
    assert state(hass, "sensor.test_pv_virtual_grid_import") == 0


async def test_grid_energy_saved_with_existing_pv(hass: HomeAssistant, setup, freezer) -> None:
    """Without virtual planes, a kept balcony PV is no saving."""
    await setup(planes=())
    await tick(hass, freezer, 360)
    assert state(hass, "sensor.test_pv_grid_energy_saved") == 0


async def test_grid_energy_saved_can_decrease_when_pv_is_replaced(hass: HomeAssistant, setup, freezer) -> None:
    await setup(data={"existing_pv_mode": "replace"}, planes=())
    assert hass.states.get("sensor.test_pv_grid_energy_saved").attributes["state_class"] == "total"
    await tick(hass, freezer, 360)
    assert state(hass, "sensor.test_pv_grid_energy_saved") == pytest.approx(-0.5, rel=1e-3)


async def test_old_price_settings_and_money_sensors(hass: HomeAssistant, setup) -> None:
    """An entry from before 0.7.0: its prices are ignored, its money sensors removed."""
    entry = await setup(data={"import_price": 0.30, "feed_in_price_entity": "sensor.feed_in"})
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "sensor", DOMAIN, f"{entry.entry_id}_savings", config_entry=entry, suggested_object_id="test_pv_savings"
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(old.entity_id) is None
    assert state(hass, "sensor.test_pv_pv_power") == pytest.approx(EXPECTED_PV, abs=0.1)


async def test_options_override_and_reload(hass: HomeAssistant, setup) -> None:
    entry = await setup()
    hass.config_entries.async_update_entry(entry, options={"existing_pv_power": None, "inverter_efficiency_pct": 50.0})
    await hass.async_block_till_done()
    assert state(hass, "sensor.test_pv_house_load_power") == 2000
    assert state(hass, "sensor.test_pv_pv_power") == pytest.approx(EXPECTED_PV * 0.5, abs=0.1)


async def test_add_plane_subentry_reloads(hass: HomeAssistant, setup) -> None:
    entry = await setup()
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_PLANE), context={"source": "user"}
    )
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {"next_step_id": "simple"})
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**PLANE, "plane_name": "West", "azimuth": 270}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert len(entry.subentries) == 2
    assert state(hass, "sensor.west_pv_power") == pytest.approx(EXPECTED_PV, abs=0.1)
    assert state(hass, "sensor.test_pv_pv_power") == pytest.approx(2 * EXPECTED_PV, abs=0.2)


async def test_migration_from_v1(hass: HomeAssistant, aioclient_mock, freezer) -> None:
    freezer.move_to(NOW)
    aioclient_mock.get(OPEN_METEO_URL, json=om_payload(dt_util.utcnow().timestamp()))
    hass.states.async_set("sensor.grid", "2000", {"unit_of_measurement": "W"})
    entry = MockConfigEntry(
        domain=DOMAIN, title="Test PV", version=1,
        data={**SYSTEM, "planes": [{"plane_id": "abcd1234", **PLANE}]},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.version == 2
    assert "planes" not in entry.data
    (sub,) = entry.subentries.values()
    assert sub.subentry_type == SUBENTRY_PLANE and sub.title == "South"
    assert sub.data["kwp"] == 12 and "plane_id" not in sub.data
    assert state(hass, "sensor.test_pv_pv_power") == pytest.approx(EXPECTED_PV, abs=0.1)


async def test_reset_counters(hass: HomeAssistant, setup, freezer) -> None:
    entry = await setup()
    await tick(hass, freezer, 30)
    assert state(hass, "sensor.test_pv_pv_energy") > 0
    await hass.services.async_call(DOMAIN, "reset_counters", {"config_entry_id": entry.entry_id}, blocking=True)
    await hass.async_block_till_done()
    assert state(hass, "sensor.test_pv_pv_energy") == 0


async def test_diagnostics_redacts_location(hass: HomeAssistant, setup) -> None:
    from custom_components.virtual_pv.diagnostics import async_get_config_entry_diagnostics

    entry = await setup()
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["config"]["latitude"] == "**REDACTED**"
    assert diag["config"]["longitude"] == "**REDACTED**"
    assert diag["planes"][0]["kwp"] == 12
    assert diag["snapshot"]["pv_w"] == pytest.approx(EXPECTED_PV, abs=0.1)


async def test_power_units(hass: HomeAssistant, setup) -> None:
    from custom_components.virtual_pv.engine import read_power_w

    for value, unit, watts in ((2_500_000, "mW", 2500), (0.002, "GW", 2_000_000), (3, "kW", 3000), (7, None, 7)):
        hass.states.async_set("sensor.x", str(value), {"unit_of_measurement": unit} if unit else {})
        assert read_power_w(hass, "sensor.x") == pytest.approx(watts), unit


async def test_renamed_source_is_reported(hass: HomeAssistant, setup, freezer) -> None:
    entry = await setup()
    issue = ("virtual_pv", f"source_missing_{entry.entry_id}")
    issues = ir.async_get(hass).issues
    hass.states.async_set("sensor.balcony", "unavailable")  # still exists
    hass.states.async_remove("sensor.grid")
    await tick(hass, freezer, 4, 60)
    assert issue not in issues
    await tick(hass, freezer, 3, 60)
    assert issues[issue].translation_placeholders == {"name": "Test PV", "sensors": "`sensor.grid`"}
    hass.states.async_set("sensor.grid", "2000", {"unit_of_measurement": "W"})
    await tick(hass, freezer)
    assert issue not in issues


async def test_missing_source_pauses(hass: HomeAssistant, setup, freezer) -> None:
    await setup()
    hass.states.async_set("sensor.grid", "unavailable")
    await tick(hass, freezer, 32)
    assert state(hass, "sensor.test_pv_house_load_power") == "unavailable"
    paused = state(hass, "sensor.test_pv_pv_energy")
    await tick(hass, freezer, 12)
    assert state(hass, "sensor.test_pv_pv_energy") == paused


async def test_never_seen_load_pauses(hass: HomeAssistant, setup) -> None:
    hass.states.async_set("sensor.wallbox", "unknown", {"unit_of_measurement": "W"})
    await setup(data={"excluded_loads": ["sensor.wallbox"]})
    assert state(hass, "sensor.test_pv_house_load_power") == "unavailable"


async def test_existing_pv_offline_counts_as_zero(hass: HomeAssistant, setup, freezer) -> None:
    await setup()
    hass.states.async_set("sensor.balcony", "unknown", {"unit_of_measurement": "W"})
    await tick(hass, freezer)
    assert state(hass, "sensor.test_pv_house_load_power") == 2000


async def test_open_meteo_error_keeps_old_data_then_unavailable(
    hass: HomeAssistant, setup, aioclient_mock: AiohttpClientMocker, freezer
) -> None:
    await setup()
    aioclient_mock.clear_requests()
    aioclient_mock.get(OPEN_METEO_URL, status=500)
    await tick(hass, freezer, 1, 16 * 60)
    assert state(hass, "sensor.test_pv_pv_power") != "unavailable"
    await tick(hass, freezer, 1, 50 * 60)
    assert state(hass, "sensor.test_pv_pv_power") == "unavailable"
    assert state(hass, "binary_sensor.test_pv_weather_data_problem") == "on"


async def test_setup_retry_on_api_error(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    aioclient_mock.get(OPEN_METEO_URL, status=503)
    entry = MockConfigEntry(
        domain=DOMAIN, title="Test PV", version=2, data=SYSTEM,
        subentries_data=[{"data": PLANE, "subentry_type": SUBENTRY_PLANE, "title": "South", "unique_id": None}],
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_unload(hass: HomeAssistant, setup) -> None:
    entry = await setup()
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_plane_device_linked_to_system(hass: HomeAssistant, setup) -> None:
    from homeassistant.helpers import device_registry as dr, entity_registry as er

    entry = await setup()
    reg = dr.async_get(hass)
    ents = er.async_get(hass)
    system = reg.async_get(ents.async_get("sensor.test_pv_pv_power").device_id)
    assert (DOMAIN, entry.entry_id) in system.identifiers
    ent = ents.async_get("sensor.south_pv_power")
    plane_dev = reg.async_get(ent.device_id)
    assert plane_dev.via_device_id == system.id
    assert ent.config_subentry_id in entry.subentries


# ---- PV energy per plane and per day/week/month --------------------------------

HOUR_KWH = EXPECTED_PV / 1000
PERIOD_IDS = ("daily", "weekly", "monthly")


def weather_from(aioclient_mock: AiohttpClientMocker, hours: int) -> None:
    """Constant weather from now for some hours (default fixture: ±2 h)."""
    now = dt_util.utcnow().timestamp()
    times = [now + i * 900 for i in range(-8, hours * 4 + 8)]
    aioclient_mock.clear_requests()
    aioclient_mock.get(OPEN_METEO_URL, json={"minutely_15": {
        "time": times, "global_tilted_irradiance": [G] * len(times), "temperature_2m": [T] * len(times)}})


async def test_plane_energy_total_and_periods(hass: HomeAssistant, setup, freezer) -> None:
    from homeassistant.helpers import entity_registry as er

    await hass.config.async_set_time_zone("Europe/Berlin")
    east = {**PLANE, "plane_name": "East", "kwp": 6}
    entry = await setup(planes=(PLANE, east))
    await tick(hass, freezer, 36)  # 6 min
    for prefix, kwh in (("test_pv_south", 0.1), ("test_pv_east", 0.05), ("test_pv", 0.15)):
        for suffix in ("", "_daily", "_weekly", "_monthly"):
            assert state(hass, f"sensor.{prefix}_pv_energy{suffix}") == pytest.approx(kwh * HOUR_KWH, rel=1e-3)

    total = hass.states.get("sensor.test_pv_south_pv_energy")
    assert total.attributes["state_class"] == "total_increasing"
    assert total.attributes["unit_of_measurement"] == "kWh"
    assert total.attributes["friendly_name"] == "South PV energy"
    # 2026-06-21 is a Sunday; local midnight = 22:00 UTC the day before
    for period, start in zip(PERIOD_IDS, ("2026-06-21", "2026-06-15", "2026-06-01"), strict=True):
        s = hass.states.get(f"sensor.test_pv_south_pv_energy_{period}")
        assert s.attributes["state_class"] == "total"
        assert s.attributes["last_reset"] == f"{start}T00:00:00+02:00"
        ent = er.async_get(hass).async_get(s.entity_id)
        assert ent.config_subentry_id in entry.subentries


@pytest.mark.parametrize(
    ("local_midnight_utc", "kept"),
    [
        ("2026-06-16 22:00:00+00:00", {"weekly", "monthly"}),  # Tue → Wed
        ("2026-06-21 22:00:00+00:00", {"monthly"}),  # Sun → Mon
        ("2026-06-30 22:00:00+00:00", {"weekly"}),  # Tue → Wed 1 July
        ("2026-10-24 22:00:00+00:00", {"weekly", "monthly"}),  # Sat → Sun, DST ends that night
    ],
)
async def test_period_rollover(
    hass: HomeAssistant, setup, freezer, aioclient_mock, local_midnight_utc: str, kept: set[str]
) -> None:
    await hass.config.async_set_time_zone("Europe/Berlin")
    midnight = dt_util.parse_datetime(local_midnight_utc)
    freezer.move_to(midnight - timedelta(minutes=5))
    weather_from(aioclient_mock, 2)
    entry = MockConfigEntry(
        domain=DOMAIN, title="Test PV", version=2, data=SYSTEM,
        subentries_data=[{"data": PLANE, "subentry_type": SUBENTRY_PLANE, "title": "South", "unique_id": None}],
    )
    hass.states.async_set("sensor.grid", "2000", {"unit_of_measurement": "W"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await tick(hass, freezer, 29)
    before = state(hass, "sensor.test_pv_south_pv_energy_daily")
    assert before > 0
    await tick(hass, freezer, 7)  # 1 min past midnight
    total = state(hass, "sensor.test_pv_south_pv_energy")
    assert total == pytest.approx(0.1 * HOUR_KWH, rel=1e-3)
    for period in PERIOD_IDS:
        for prefix in ("test_pv_south", "test_pv"):
            s = hass.states.get(f"sensor.{prefix}_pv_energy_{period}")
            if period in kept:
                assert float(s.state) == pytest.approx(total, abs=1e-5)
            else:
                assert float(s.state) == pytest.approx(HOUR_KWH / 60, rel=1e-2)
                assert dt_util.parse_datetime(s.attributes["last_reset"]) == midnight


async def test_period_rolls_over_while_paused(hass: HomeAssistant, setup, freezer) -> None:
    await hass.config.async_set_time_zone("UTC")
    await setup()
    await tick(hass, freezer, 6)
    hass.states.async_set("sensor.grid", "unavailable")
    await tick(hass, freezer, 1, 15 * 3600)  # next day (Monday), no grid data
    assert state(hass, "sensor.test_pv_south_pv_energy") > 0
    assert state(hass, "sensor.test_pv_south_pv_energy_daily") == 0
    assert state(hass, "sensor.test_pv_south_pv_energy_weekly") == 0
    assert state(hass, "sensor.test_pv_south_pv_energy_monthly") > 0


async def test_plane_energy_survives_reload(hass: HomeAssistant, setup, freezer) -> None:
    entry = await setup()
    await tick(hass, freezer, 36)
    ids = [f"sensor.{p}_pv_energy{s}" for p in ("test_pv", "test_pv_south") for s in ("", "_daily", "_weekly", "_monthly")]
    before = {i: state(hass, i) for i in ids}
    assert all(v > 0 for v in before.values())
    for _ in range(2):  # an options change reloads; twice: nothing is added twice
        hass.config_entries.async_update_entry(entry, options={"ac_limit_kw": 20.0 + _})
        await hass.async_block_till_done()
        assert {i: state(hass, i) for i in ids} == pytest.approx(before, abs=1e-5)
    await tick(hass, freezer, 36)
    assert state(hass, ids[-1]) == pytest.approx(2 * before[ids[-1]], rel=1e-3)


@pytest.mark.parametrize(
    ("stored_reset", "expected"),
    [
        ("2026-06-21T00:00:00+02:00", 5.0),  # HA restarted the same day
        ("2026-06-20T00:00:00+02:00", 0.0),  # HA was down over midnight
        ("2026-06-21T09:00:00+00:00", 5.0),  # counters were reset during the day
        ("garbage", 0.0),
    ],
)
async def test_restart_restores_only_the_current_period(
    hass: HomeAssistant, setup, stored_reset: str, expected: float
) -> None:
    from pytest_homeassistant_custom_component.common import mock_restore_cache_with_extra_data

    from homeassistant.core import State

    await hass.config.async_set_time_zone("Europe/Berlin")
    daily, total = "sensor.test_pv_south_pv_energy_daily", "sensor.test_pv_south_pv_energy"
    mock_restore_cache_with_extra_data(hass, [
        (State(daily, "5.0"), {"native_value": 5.0, "last_reset": stored_reset}),
        (State(total, "123.0"), {"native_value": 123.0, "native_unit_of_measurement": "kWh"}),
    ])
    await setup()
    assert state(hass, daily) == expected
    assert state(hass, total) == 123.0


async def test_reset_counters_resets_planes_and_periods(hass: HomeAssistant, setup, freezer) -> None:
    entry = await setup()
    await tick(hass, freezer, 30)
    await hass.services.async_call(DOMAIN, "reset_counters", {"config_entry_id": entry.entry_id}, blocking=True)
    await hass.async_block_till_done()
    for suffix in ("", "_daily", "_weekly", "_monthly"):
        assert state(hass, f"sensor.test_pv_south_pv_energy{suffix}") == 0
    s = hass.states.get("sensor.test_pv_south_pv_energy_monthly")
    assert dt_util.parse_datetime(s.attributes["last_reset"]) == dt_util.utcnow()
    # the shifted last_reset still counts as this month after a reload
    await tick(hass, freezer, 6)
    kept = state(hass, s.entity_id)
    assert kept > 0
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert state(hass, s.entity_id) == pytest.approx(kept, abs=1e-5)


async def test_plane_with_future_start_date(hass: HomeAssistant, setup, freezer, aioclient_mock) -> None:
    """A plane produces from local midnight of its start date on."""
    await hass.config.async_set_time_zone("Europe/Berlin")
    freezer.move_to("2026-06-21 21:55:00+00:00")  # 5 min before 22 June, local
    weather_from(aioclient_mock, 2)
    east = {**PLANE, "plane_name": "East", "kwp": 6, "start_date": "2026-06-22"}
    await setup(data={"export_limit_mode": "percent", "export_limit_pct": 10}, planes=(PLANE, east))
    assert state(hass, "sensor.east_pv_power") == 0
    assert state(hass, "sensor.test_pv_pv_power") == pytest.approx(EXPECTED_PV, abs=0.1)
    await tick(hass, freezer, 12)  # 2 min, still 21 June
    assert state(hass, "sensor.test_pv_east_pv_energy") == 0
    # 10 % of the 12 kWp installed so far, not of 18 kWp
    assert state(hass, "sensor.test_pv_virtual_grid_export") == pytest.approx(1.2 * 120 / 3600, rel=1e-2)
    await tick(hass, freezer, 24)  # 4 min more: past midnight
    assert state(hass, "sensor.east_pv_power") == pytest.approx(EXPECTED_PV / 2, abs=0.1)
    assert state(hass, "sensor.test_pv_pv_power") == pytest.approx(EXPECTED_PV * 1.5, abs=0.1)
    assert state(hass, "sensor.test_pv_east_pv_energy") == pytest.approx(EXPECTED_PV / 2 * 60 / 3.6e6, rel=0.02)


async def test_invalid_plane_start_date_is_ignored(hass: HomeAssistant, setup) -> None:
    entry = await setup(planes=({**PLANE, "start_date": "soon"},))
    assert entry.runtime_data.engine.planes[0].start_ts is None
