"""History back-fill with a real recorder: import, continuity, rebuild, clear."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    async_import_statistics,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.virtual_pv.api import hourly_by_start, hourly_gti_by_start
from custom_components.virtual_pv.const import (
    DOMAIN,
    OPEN_METEO_ARCHIVE_URL,
    OPEN_METEO_SATELLITE_URL,
    OPEN_METEO_URL,
    SUBENTRY_PLANE,
)
from custom_components.virtual_pv.model import PlaneParams, energy_kwh, plane_dc_power_w

LIVE = datetime(2026, 6, 21, 10, 0, tzinfo=UTC)
DAY = datetime(2026, 6, 21, 0, 0, tzinfo=UTC)
G, T = 600.0, 20.0
GRID_W, BALCONY_W = 2000.0, 500.0
PLANE = {"plane_name": "South", "kwp": 12, "tilt": 35, "azimuth": 180, "losses_pct": 14.0,
         "temp_coef_pct": -0.37, "calibration": 0.95}
PV_W = plane_dc_power_w(PlaneParams("x", "South", 12, 35, 180, 0.14, -0.0037, 0.95), G, T)
PV_KWH = energy_kwh(PV_W, 3600)
PV_ID = "sensor.history_test_pv_energy"
EXP_ID = "sensor.history_test_virtual_grid_export"
HOUSE_ID = "sensor.history_test_house_load_power"
PLANE_ID = "sensor.history_test_south_pv_energy"


def minutely(now_ts: float) -> dict:
    times = [now_ts + i * 900 for i in range(-8, 9)]
    return {"minutely_15": {"time": times, "global_tilted_irradiance": [G] * len(times),
                            "temperature_2m": [T] * len(times)}}


def hourly(start: datetime, hours: int) -> dict:
    times = [start.timestamp() + i * 3600 for i in range(hours + 1)]
    return {"hourly": {"time": times, "global_tilted_irradiance": [G] * len(times),
                       "temperature_2m": [T] * len(times)}}


def satellite(start: datetime, gti: list[float | None]) -> dict:
    """Satellite body; gti[h] is the mean of hour h, stamped at the hour's end."""
    times = [start.timestamp() + (i + 1) * 3600 for i in range(len(gti))]
    return {"hourly": {"time": times, "global_tilted_irradiance": gti}}


NO_COVERAGE = '{"reason":"No data is available for this location","error":true}'


def kwh(gti: float) -> float:
    return energy_kwh(plane_dc_power_w(PlaneParams("x", "South", 12, 35, 180, 0.14, -0.0037, 0.95), gti, T), 3600)


def import_source(hass: HomeAssistant, sid: str, mean_w: float, hours: list[int]) -> None:
    meta = {"source": "recorder", "statistic_id": sid, "name": None, "unit_of_measurement": "W",
            "unit_class": "power", "has_sum": False, "mean_type": StatisticMeanType.ARITHMETIC}
    async_import_statistics(hass, meta, [
        {"start": DAY + timedelta(hours=h), "mean": mean_w, "min": mean_w, "max": mean_w} for h in hours
    ])


async def hourly_rows(hass: HomeAssistant, sid: str) -> dict[int, dict]:
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, DAY - timedelta(days=1), None, {sid}, "hour", None,
        {"sum", "state", "mean"},
    )
    return {int((r["start"] - DAY.timestamp()) // 3600): r for r in rows.get(sid, [])}


async def run_live_hour(hass: HomeAssistant, freezer: FrozenDateTimeFactory, hour_start: datetime) -> None:
    """Live counting through one hour, then compile its 5-min and hourly statistics."""
    for _ in range(60):
        freezer.tick(timedelta(seconds=60))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    for m in range(0, 60, 5):
        do_adhoc_statistics(hass, start=hour_start + timedelta(minutes=m))
    await async_wait_recording_done(hass)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_db_url, enable_custom_integrations):
    """The recorder database must be prepared before hass (overrides conftest)."""
    yield


@pytest.fixture
async def system(recorder_mock, hass: HomeAssistant, aioclient_mock: AiohttpClientMocker,
                 freezer: FrozenDateTimeFactory):
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to(LIVE)
    aioclient_mock.get(OPEN_METEO_URL, json=minutely(LIVE.timestamp()))
    aioclient_mock.get(OPEN_METEO_ARCHIVE_URL, json=hourly(DAY, 24))
    aioclient_mock.get(OPEN_METEO_SATELLITE_URL, json=satellite(DAY, [G] * 24))
    # source history: grid 00–09 h without 05 h (HA was down), balcony all hours
    import_source(hass, "sensor.grid", GRID_W, [h for h in range(10) if h != 5])
    import_source(hass, "sensor.balcony", BALCONY_W, list(range(10)))
    await async_wait_recording_done(hass)
    hass.states.async_set("sensor.grid", str(GRID_W), {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.balcony", str(BALCONY_W), {"unit_of_measurement": "W"})

    entry = MockConfigEntry(
        domain=DOMAIN, version=2, title="History test",
        data={"latitude": 52.5, "longitude": 13.4, "grid_import_power": "sensor.grid",
              "existing_pv_power": "sensor.balcony", "existing_pv_mode": "keep", "ac_limit_kw": 15.0,
              "history_start": "2026-06-21"},
        subentries_data=[{"data": PLANE, "subentry_type": SUBENTRY_PLANE, "title": "South", "unique_id": None}],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_waits_for_live_statistics_then_backfills(hass: HomeAssistant, system, freezer) -> None:
    entry = system
    history = entry.runtime_data.history
    await hass.async_block_till_done(wait_background_tasks=True)  # the back-fill is a background task
    assert history.status.startswith("waiting")  # no live hour recorded yet
    assert await hourly_rows(hass, PV_ID) == {}

    await run_live_hour(hass, freezer, LIVE)  # live hour 10:00
    live_only = (await hourly_rows(hass, PV_ID))[10]["sum"]
    assert live_only == pytest.approx(PV_KWH, rel=0.02)

    # the retry (20 min) runs the back-fill
    freezer.tick(timedelta(minutes=21))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)
    assert history.status == "done"

    rows = await hourly_rows(hass, PV_ID)
    assert sorted(rows) == [0, 1, 2, 3, 4, 6, 7, 8, 9, 10]  # 05 h is a gap (no grid data)
    assert rows[0]["sum"] == pytest.approx(PV_KWH)
    assert rows[9]["sum"] == pytest.approx(9 * PV_KWH)
    assert rows[9]["state"] == rows[9]["sum"]
    # no jump: the first live hour continues the back-filled sum
    assert rows[10]["sum"] - rows[9]["sum"] == pytest.approx(live_only)

    # house load (mean W): grid + balcony
    house = await hourly_rows(hass, HOUSE_ID)
    assert house[3]["mean"] == pytest.approx(GRID_W + BALCONY_W)
    # export: PV + balcony − house per hour
    exp = await hourly_rows(hass, EXP_ID)
    assert exp[9]["sum"] == pytest.approx(9 * energy_kwh(PV_W + BALCONY_W - GRID_W - BALCONY_W, 3600))

    # the next live hour still continues (compile uses the adjusted 5-min sums):
    # the sum grows exactly as the live counter does (part of the hour was
    # skipped by the 21-min time jump above, so not a full PV_KWH)
    await run_live_hour(hass, freezer, LIVE + timedelta(hours=1))
    rows = await hourly_rows(hass, PV_ID)
    assert rows[11]["sum"] - rows[10]["sum"] == pytest.approx(rows[11]["state"] - rows[10]["state"])
    assert rows[11]["sum"] > rows[10]["sum"]


async def test_rebuild_is_idempotent_and_clear_restores_live(hass: HomeAssistant, system, freezer) -> None:
    entry = system
    await run_live_hour(hass, freezer, LIVE)
    live_only = (await hourly_rows(hass, PV_ID))[10]["sum"]

    data = {"config_entry_id": entry.entry_id, "confirm": True}
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "rebuild_history", {**data, "confirm": False}, blocking=True)
    for _ in range(2):  # twice: same result, live rows shifted only once
        await hass.services.async_call(DOMAIN, "rebuild_history", data, blocking=True)
        await async_wait_recording_done(hass)
        rows = await hourly_rows(hass, PV_ID)
        assert rows[9]["sum"] == pytest.approx(9 * PV_KWH)
        assert rows[10]["sum"] == pytest.approx(9 * PV_KWH + live_only)

    diag = entry.runtime_data.history.diagnostics()
    assert diag["series"][PV_ID]["applied"] == pytest.approx(9 * PV_KWH)
    assert diag["last_run"]["counted"] == 9 and diag["last_run"]["gaps"] == 1

    await hass.services.async_call(DOMAIN, "clear_history", data, blocking=True)
    await async_wait_recording_done(hass)
    rows = await hourly_rows(hass, PV_ID)
    assert sorted(rows) == [10]
    assert rows[10]["sum"] == pytest.approx(live_only)
    assert await hourly_rows(hass, HOUSE_ID) == {10: (await hourly_rows(hass, HOUSE_ID))[10]}


async def test_new_start_date_rebuilds_on_reload(hass: HomeAssistant, system, freezer) -> None:
    entry = system
    await run_live_hour(hass, freezer, LIVE)
    await hass.services.async_call(
        DOMAIN, "rebuild_history", {"config_entry_id": entry.entry_id, "confirm": True}, blocking=True
    )
    await async_wait_recording_done(hass)
    # options: history off → reload → history cleared automatically
    hass.config_entries.async_update_entry(entry, options={"history_start": None})
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)
    assert sorted(await hourly_rows(hass, PV_ID)) == [10]
    assert entry.runtime_data.history.status == "off"


async def test_plane_total_is_backfilled_periods_are_not(hass: HomeAssistant, system, freezer) -> None:
    entry = system
    await run_live_hour(hass, freezer, LIVE)
    live_only = (await hourly_rows(hass, PLANE_ID))[10]["sum"]
    data = {"config_entry_id": entry.entry_id, "confirm": True}
    await hass.services.async_call(DOMAIN, "rebuild_history", data, blocking=True)
    await async_wait_recording_done(hass)
    rows = await hourly_rows(hass, PLANE_ID)
    assert sorted(rows) == [0, 1, 2, 3, 4, 6, 7, 8, 9, 10]
    assert rows[9]["sum"] == pytest.approx(9 * PV_KWH)
    assert rows[10]["sum"] == pytest.approx(9 * PV_KWH + live_only)
    for period in ("daily", "weekly", "monthly"):
        assert sorted(await hourly_rows(hass, f"{PLANE_ID}_{period}")) == [10]

    await hass.services.async_call(DOMAIN, "clear_history", data, blocking=True)
    await async_wait_recording_done(hass)
    rows = await hourly_rows(hass, PLANE_ID)
    assert sorted(rows) == [10] and rows[10]["sum"] == pytest.approx(live_only)


async def test_update_from_0_3_fills_only_the_planes(hass: HomeAssistant, system, freezer, aioclient_mock) -> None:
    """An entry back-filled by 0.3.0: its existing statistics stay, the planes get theirs."""
    entry = system
    history = entry.runtime_data.history
    await run_live_hour(hass, freezer, LIVE)
    await history.async_rebuild(set(history.entity_ids()) - set(history.plane_series))
    await async_wait_recording_done(hass)
    for s in history.data["series"].values():  # 0.3.0 stored no keys
        s.pop("key")
    await history.store.async_save(history.data)
    await history.async_load()
    assert sorted(await hourly_rows(hass, PLANE_ID)) == [10]
    system_before = await hourly_rows(hass, PV_ID)

    # other archive values now: would show if the system were calculated again
    aioclient_mock.clear_requests()
    aioclient_mock.get(OPEN_METEO_URL, json=minutely(LIVE.timestamp()))
    other = hourly(DAY, 24)
    other["hourly"]["global_tilted_irradiance"] = [G / 2] * 25
    aioclient_mock.get(OPEN_METEO_ARCHIVE_URL, json=other)
    aioclient_mock.get(OPEN_METEO_SATELLITE_URL, status=400, text=NO_COVERAGE)
    await history.async_sync()
    await async_wait_recording_done(hass)
    assert history.status == "done"
    assert await hourly_rows(hass, PV_ID) == system_before
    rows = await hourly_rows(hass, PLANE_ID)
    half = energy_kwh(plane_dc_power_w(history.planes[0], G / 2, T), 3600)
    assert rows[9]["sum"] == pytest.approx(9 * half)

    calls = aioclient_mock.call_count
    await history.async_sync()  # nothing left to do
    assert aioclient_mock.call_count == calls


def test_hourly_by_start_shifts_radiation() -> None:
    payload = {"hourly": {"time": [0, 3600, 7200], "global_tilted_irradiance": [0, 100, None],
                          "temperature_2m": [10, 12, 14]}}
    out = hourly_by_start(payload)
    assert out[0] == (100.0, 11.0)  # hour 0–1: GTI stamped at 1 h, mean temperature
    assert 3600 not in out  # its radiation (stamped 2 h) is missing


def test_hourly_gti_by_start() -> None:
    payload = {"hourly": {"time": [0, 3600, 7200], "global_tilted_irradiance": [0, None, 50]}}
    assert hourly_gti_by_start(payload) == {-3600.0: 0.0, 3600.0: 50.0}  # stamped at the hour's end


def mock_weather(mock: AiohttpClientMocker, **satellite_response) -> None:
    mock.clear_requests()
    mock.get(OPEN_METEO_URL, json=minutely(LIVE.timestamp()))
    mock.get(OPEN_METEO_ARCHIVE_URL, json=hourly(DAY, 24))
    mock.get(OPEN_METEO_SATELLITE_URL, **satellite_response)


async def test_satellite_irradiance_with_archive_for_its_gaps(
    hass: HomeAssistant, system, freezer, aioclient_mock
) -> None:
    history = system.runtime_data.history
    await run_live_hour(hass, freezer, LIVE)
    # satellite: own values, hour 2 missing, nothing from hour 8 on (not there yet)
    mock_weather(aioclient_mock, json=satellite(DAY, [0.0, 300.0, None, *[300.0] * 5, *[None] * 16]))
    await history.async_rebuild()
    await async_wait_recording_done(hass)
    rows = await hourly_rows(hass, PV_ID)
    assert rows[0]["sum"] == 0  # a satellite 0 counts, it is not a gap
    assert rows[1]["sum"] == pytest.approx(kwh(300))
    assert rows[2]["sum"] - rows[1]["sum"] == pytest.approx(PV_KWH)  # archive
    assert rows[3]["sum"] - rows[2]["sum"] == pytest.approx(kwh(300))
    assert rows[8]["sum"] - rows[7]["sum"] == pytest.approx(PV_KWH)  # archive
    # hours 0, 1, 3, 4, 6, 7 (05 h has no grid data)
    assert history.last_run["satellite_hours"] == 6 and history.last_run["counted"] == 9
    # the satellite request names its model; the archive one does not
    queries = {url.host: url.query for _, url, *_ in aioclient_mock.mock_calls}
    assert queries["satellite-api.open-meteo.com"]["models"] == "eumetsat_sarah3"
    assert "models" not in queries["archive-api.open-meteo.com"]


async def test_no_satellite_coverage_uses_the_archive(hass: HomeAssistant, system, freezer, aioclient_mock) -> None:
    history = system.runtime_data.history
    await run_live_hour(hass, freezer, LIVE)
    mock_weather(aioclient_mock, status=400, text=NO_COVERAGE)
    await history.async_rebuild()
    await async_wait_recording_done(hass)
    assert (await hourly_rows(hass, PV_ID))[9]["sum"] == pytest.approx(9 * PV_KWH)
    assert history.status == "done" and history.last_run["satellite_hours"] == 0


async def test_satellite_error_keeps_the_history_and_retries(
    hass: HomeAssistant, system, freezer, aioclient_mock
) -> None:
    """An outage must not silently replace satellite values by the archive's."""
    history = system.runtime_data.history
    await run_live_hour(hass, freezer, LIVE)
    await history.async_rebuild()
    await async_wait_recording_done(hass)
    before = await hourly_rows(hass, PV_ID)
    mock_weather(aioclient_mock, status=503, text="unavailable")
    await history.async_sync(force=True)
    await async_wait_recording_done(hass)
    assert history.status.startswith("weather error")
    assert history._retry is not None
    assert await hourly_rows(hass, PV_ID) == before
    history.async_stop()


async def test_plane_start_date_in_history(recorder_mock, hass: HomeAssistant, aioclient_mock, freezer) -> None:
    """Two days of history; the second plane is installed on the second day."""
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to(LIVE)
    aioclient_mock.get(OPEN_METEO_URL, json=minutely(LIVE.timestamp()))
    aioclient_mock.get(OPEN_METEO_ARCHIVE_URL, json=hourly(DAY - timedelta(days=1), 48))
    aioclient_mock.get(OPEN_METEO_SATELLITE_URL, status=400, text=NO_COVERAGE)
    import_source(hass, "sensor.grid", GRID_W, list(range(-24, 10)))
    await async_wait_recording_done(hass)
    hass.states.async_set("sensor.grid", str(GRID_W), {"unit_of_measurement": "W"})
    east = {**PLANE, "plane_name": "East", "kwp": 6, "start_date": "2026-06-21"}
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, title="History test",
        data={"latitude": 52.5, "longitude": 13.4, "grid_import_power": "sensor.grid", "ac_limit_kw": 15.0,
              "export_limit_mode": "percent", "export_limit_pct": 10, "history_start": "2026-06-20"},
        subentries_data=[{"data": p, "subentry_type": SUBENTRY_PLANE, "title": p["plane_name"], "unique_id": None}
                         for p in (PLANE, east)],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await run_live_hour(hass, freezer, LIVE)
    east_id = "sensor.history_test_east_pv_energy"
    live_only = (await hourly_rows(hass, east_id))[10]["sum"]
    await hass.services.async_call(
        DOMAIN, "rebuild_history", {"config_entry_id": entry.entry_id, "confirm": True}, blocking=True
    )
    await async_wait_recording_done(hass)

    pv, south, east_rows, exp = [
        await hourly_rows(hass, sid) for sid in (PV_ID, PLANE_ID, east_id, EXP_ID)
    ]
    assert sorted(south) == sorted(pv) == list(range(-24, 11))
    assert pv[-1]["sum"] == pytest.approx(24 * PV_KWH)  # first day: South only
    assert pv[9]["sum"] == pytest.approx(24 * PV_KWH + 10 * 1.5 * PV_KWH)
    assert sorted(east_rows) == list(range(11))  # no rows before its start date
    assert east_rows[9]["sum"] == pytest.approx(10 * PV_KWH / 2)
    assert east_rows[10]["sum"] == pytest.approx(10 * PV_KWH / 2 + live_only)
    # export limit 10 %: 1.2 kW on the first day, 1.8 kW from the second
    assert exp[-1]["sum"] == pytest.approx(24 * 1.2)
    assert exp[9]["sum"] == pytest.approx(24 * 1.2 + 10 * 1.8)


async def test_updates_keep_the_history(hass: HomeAssistant, system) -> None:
    """Without start dates and prices the fingerprint is the one 0.4.0 stored, so nothing is recalculated."""
    from custom_components.virtual_pv.history import HistoryBackfill, _fingerprint
    from custom_components.virtual_pv.const import OLD_PRICE_KEYS
    from custom_components.virtual_pv.model import DatasheetParams

    h = system.runtime_data.history
    plane_fields = ("plane_id", "name", "kwp", "tilt", "azimuth", "losses", "temp_coef", "calibration")

    def as_0_4(price: float | None, price_entity: str | None, feed: float | None, feed_entity: str | None) -> str:
        config = {k: v for k, v in h.config.__dict__.items() if k != "export_limit_is_percent"}
        config |= {"import_price": price, "import_price_entity": price_entity,
                   "feed_in_price": feed, "feed_in_price_entity": feed_entity}
        sources = {**h.sources.__dict__, "import_price": price_entity, "feed_in_price": feed_entity}
        return _fingerprint(h.start, [{k: getattr(p, k) for k in plane_fields} for p in h.planes], config,
                            sources, 52.5, 13.4)

    def backfill(planes=h.planes, prices=None) -> HistoryBackfill:
        return HistoryBackfill(hass, "x", 52.5, 13.4, planes, h.config, h.start, h.sources, prices or {})

    without_prices = as_0_4(None, None, None, None)
    assert h.fingerprint == without_prices
    dates = {backfill([replace(p, start_ts=ts) for p in h.planes]).fingerprint for ts in (1.0, 2.0)}
    assert len({without_prices, *dates}) == 3  # setting or changing a date rebuilds
    sheets = {backfill([replace(p, datasheet=DatasheetParams(noct, 0.97, 0.01, 0.004)) for p in h.planes]).fingerprint
              for noct in (43.0, 45.0)}
    assert len({without_prices, *sheets}) == 3  # so does going to or changing datasheet values

    # with a start date: the fields 0.5.0 to 0.7.0 stored, no "datasheet"
    dated = [replace(p, start_ts=1.0) for p in h.planes]
    assert backfill(dated).fingerprint == _fingerprint(
        h.start, [{k: getattr(p, k) for k in (*plane_fields, "start_ts")} for p in dated],
        {**h.config.__dict__, **dict.fromkeys(OLD_PRICE_KEYS)},
        {**h.sources.__dict__, "import_price": None, "feed_in_price": None}, 52.5, 13.4)

    # back-filled with prices before 0.7.0: converted once, money counters forgotten
    new = backfill(prices={"import_price": 0.3, "feed_in_price_entity": "sensor.feed"})
    row = {"live_start": 0.0, "applied": 1.0}
    await new.store.async_save({"fingerprint": as_0_4(0.3, None, None, "sensor.feed"), "series": {
        "sensor.a": {"key": "pv_energy", **row}, "sensor.b": {"key": "savings", **row}}})
    await new.async_load()
    assert new.data["fingerprint"] == without_prices and list(new.data["series"]) == ["sensor.a"]
    assert (await new.store.async_load())["fingerprint"] == without_prices

    # any other fingerprint still means: recalculate
    await new.store.async_save({"fingerprint": as_0_4(0.4, None, None, "sensor.feed"), "series": {}})
    await new.async_load()
    assert new.data["fingerprint"] != new.fingerprint


async def test_update_to_0_7_fills_only_the_saved_energy(
    hass: HomeAssistant, system, freezer, aioclient_mock
) -> None:
    history = system.runtime_data.history
    saved_id = "sensor.history_test_grid_energy_saved"
    await run_live_hour(hass, freezer, LIVE)
    live_only = (await hourly_rows(hass, saved_id))[10]["sum"]
    await history.async_rebuild(set(history.entity_ids()) - {"grid_energy_saved"})
    await async_wait_recording_done(hass)
    before = await hourly_rows(hass, PV_ID)
    await history.async_sync()
    await async_wait_recording_done(hass)
    assert history.status == "done" and await hourly_rows(hass, PV_ID) == before
    rows = await hourly_rows(hass, saved_id)
    # the PV covers the whole grid import of 2 kW in the 9 hours with data
    assert PV_W > GRID_W
    assert rows[9]["sum"] == pytest.approx(9 * GRID_W / 1000)
    assert rows[10]["sum"] == pytest.approx(9 * GRID_W / 1000 + live_only)
    calls = aioclient_mock.call_count
    await history.async_sync()  # nothing left to do
    assert aioclient_mock.call_count == calls
