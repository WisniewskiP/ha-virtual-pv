"""History and statistics when things change: rename, delete, reload, reset, errors (real recorder)."""

import asyncio
from datetime import UTC, date, datetime, timedelta
import threading

from aiohttp import RequestInfo
from aiohttp.client_exceptions import ContentTypeError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done
from yarl import URL

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_metadata
from homeassistant.components.repairs import DOMAIN as REPAIRS
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.setup import async_setup_component

from custom_components.virtual_pv import api, history as history_module
from custom_components.virtual_pv.const import (
    DOMAIN,
    OPEN_METEO_ARCHIVE_URL,
    OPEN_METEO_SATELLITE_URL,
    OPEN_METEO_URL,
    SUBENTRY_PLANE,
)
from custom_components.virtual_pv.deleted import async_get_deleted
from custom_components.virtual_pv.model import PlaneParams

from .test_history import (  # noqa: F401 - fixtures
    DAY,
    GRID_W,
    LIVE,
    PLANE,
    PLANE_ID,
    PV_ID,
    PV_KWH,
    auto_enable_custom_integrations,
    hourly,
    hourly_rows,
    minutely,
    run_live_hour,
    satellite,
    system,
)

SAVED_ID = "sensor.history_test_grid_energy_saved"


async def action(hass: HomeAssistant, entry, name: str) -> None:
    await hass.services.async_call(DOMAIN, name, {"config_entry_id": entry.entry_id, "confirm": True}, blocking=True)


async def rebuild(hass: HomeAssistant, entry) -> None:
    await action(hass, entry, "rebuild_history")
    await async_wait_recording_done(hass)


async def settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)


async def sums(hass: HomeAssistant, sid: str) -> dict[int, float]:
    return {h: r["sum"] for h, r in (await hourly_rows(hass, sid)).items()}


# ---- rename


async def test_renamed_counter_keeps_its_history(hass: HomeAssistant, system, freezer) -> None:
    await run_live_hour(hass, freezer, LIVE)
    live = (await sums(hass, PV_ID))[10]
    await rebuild(hass, system)
    er.async_get(hass).async_update_entity(PV_ID, new_entity_id="sensor.my_pv")
    await settle(hass)
    sub = next(iter(system.subentries.values()))
    hass.config_entries.async_update_subentry(system, sub, data={**sub.data, "kwp": 6})
    await settle(hass)
    rows = await sums(hass, "sensor.my_pv")
    assert rows[9] == pytest.approx(9 * PV_KWH / 2) and rows[10] == pytest.approx(9 * PV_KWH / 2 + live)
    series = system.runtime_data.history.data["series"]
    assert "sensor.my_pv" in series and PV_ID not in series
    await action(hass, system, "clear_history")
    await async_wait_recording_done(hass)
    assert await sums(hass, "sensor.my_pv") == {10: pytest.approx(live)}


async def test_store_of_the_first_versions(hass: HomeAssistant, system, freezer) -> None:
    """No keys and money counters that are gone: nothing is recalculated, and a rebuild changes nothing."""
    await run_live_hour(hass, freezer, LIVE)
    await rebuild(hass, system)
    before = {sid: await sums(hass, sid) for sid in (PV_ID, PLANE_ID, SAVED_ID)}
    history = system.runtime_data.history
    series = {eid: {k: v for k, v in s.items() if k != "key" or eid in (PLANE_ID, SAVED_ID)}
              for eid, s in history.data["series"].items()}
    series["sensor.history_test_savings"] = {"live_start": LIVE.timestamp(), "applied": 5.0}
    await history.store.async_save({**history.data, "series": series})
    assert await hass.config_entries.async_reload(system.entry_id)
    await settle(hass)
    history = system.runtime_data.history
    assert history.status == "done" and history.last_run == {}
    assert history.data["series"][PV_ID]["key"] == "pv_energy"
    assert "sensor.history_test_savings" not in history.data["series"]
    await rebuild(hass, system)
    assert {sid: await sums(hass, sid) for sid in before} == {
        sid: pytest.approx(rows) for sid, rows in before.items()}


# ---- delete


async def add_again(hass: HomeAssistant, data: dict, kwp: float) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, title="History test", data=data,
        subentries_data=[{"data": {**PLANE, "kwp": kwp}, "subentry_type": SUBENTRY_PLANE, "title": "South",
                          "unique_id": None}])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def warnings(hass: HomeAssistant) -> list[ir.IssueEntry]:
    return [i for (d, key), i in ir.async_get(hass).issues.items() if d == DOMAIN and key.startswith("deleted_")]


async def with_statistics(hass: HomeAssistant, prefix: str) -> set[str]:
    meta = await get_instance(hass).async_add_executor_job(lambda: get_metadata(hass))
    return {sid for sid in meta if sid.startswith(prefix)}


async def test_deleted_and_added_again_starts_clean(hass: HomeAssistant, system, freezer, hass_storage) -> None:
    await run_live_hour(hass, freezer, LIVE)
    await rebuild(hass, system)
    assert await hass.config_entries.async_remove(system.entry_id)
    await hass.async_block_till_done()
    (issue,) = warnings(hass)
    assert issue.translation_placeholders["name"] == "History test"
    assert f"virtual_pv.history.{system.entry_id}" not in hass_storage
    assert (await sums(hass, PV_ID))[9] > 0  # nothing is deleted before the user confirms

    freezer.tick(1)
    entry = await add_again(hass, dict(system.data), 6)
    assert float(hass.states.get(PV_ID).state) == float(hass.states.get(f"{PV_ID}_daily").state) == 0
    await async_wait_recording_done(hass)
    assert await sums(hass, PV_ID) == {} and not warnings(hass)
    await run_live_hour(hass, freezer, LIVE + timedelta(hours=1))
    live = (await sums(hass, PV_ID))[11]
    await rebuild(hass, entry)
    rows = await sums(hass, PV_ID)
    # hour 10 has no source statistics of its own in this test
    assert rows[9] == pytest.approx(9 * PV_KWH / 2) and live < PV_KWH / 2 * 1.01
    assert rows[11] - max(v for h, v in rows.items() if h < 11) == pytest.approx(live)


async def test_warning_deletes_after_confirmation(hass: HomeAssistant, system, freezer) -> None:
    assert await async_setup_component(hass, REPAIRS, {})
    await run_live_hour(hass, freezer, LIVE)
    await hass.config_entries.async_remove(system.entry_id)
    await hass.async_block_till_done()
    (issue,) = warnings(hass)
    # an id that something else uses by now is left alone
    hass.states.async_set(f"{PV_ID}_daily", "1")
    flows = hass.data[REPAIRS]["flow_manager"]
    flow = await flows.async_init(DOMAIN, context={"issue_id": issue.issue_id})
    assert flow["step_id"] == "confirm" and flow["description_placeholders"]["name"] == "History test"
    assert PV_ID in await with_statistics(hass, "sensor.history_test")
    assert (await flows.async_configure(flow["flow_id"], {}))["type"] == "create_entry"
    await settle(hass)
    assert await with_statistics(hass, "sensor.history_test") == {f"{PV_ID}_daily"}
    assert not warnings(hass)
    assert "sensor.grid" in await with_statistics(hass, "sensor.grid")  # the user's own


@pytest.mark.parametrize("entities_first", [False, True])
async def test_deleted_plane(hass: HomeAssistant, system, freezer, entities_first: bool) -> None:
    """Newer HA versions remove the plane's entities before they call the update listener."""
    er.async_get(hass).async_update_entity(f"{PLANE_ID}_weekly", new_entity_id="sensor.my_week")
    await run_live_hour(hass, freezer, LIVE)
    (sub,) = system.subentries.values()
    if entities_first:
        er.async_get(hass).async_clear_config_subentry(system.entry_id, sub.subentry_id)
    hass.config_entries.async_remove_subentry(system, sub.subentry_id)
    await settle(hass)
    (issue,) = warnings(hass)
    assert issue.translation_placeholders == {"name": "History test, South", "count": "5"}
    freezer.tick(1)
    # the same plane again: a new one, starting at 0
    hass.config_entries.async_add_subentry(system, ConfigSubentry(
        data=sub.data, subentry_type=SUBENTRY_PLANE, title="South", unique_id=None))
    await settle(hass)
    assert float(hass.states.get(PLANE_ID).state) == 0 and await sums(hass, PLANE_ID) == {}
    assert float(hass.states.get(PV_ID).state) > 0  # the system goes on
    # only the renamed one is left: the new plane has no entity of that name
    (issue,) = warnings(hass)
    (item,) = (await async_get_deleted(hass)).items.values()
    assert item["ids"] == ["sensor.my_week"]
    assert issue.translation_placeholders["count"] == "1"


# ---- several things at once


async def test_reload_while_the_history_is_calculated(hass: HomeAssistant, system, freezer, monkeypatch) -> None:
    await run_live_hour(hass, freezer, LIVE)
    live = (await sums(hass, PV_ID))[10]
    real, gate, calls = api._get_json, asyncio.Event(), []

    async def slow(*args):
        calls.append(1)
        if len(calls) == 1:
            await gate.wait()
        return await real(*args)

    async def let_run(until) -> None:
        for _ in range(200):
            await asyncio.get_running_loop().run_in_executor(None, threading.Event().wait, 0.02)
            if until():
                return
        raise AssertionError("timeout")

    monkeypatch.setattr(api, "_get_json", slow)
    old = system.runtime_data.history
    by_action = hass.async_create_task(old.async_sync(force=True))  # an action is not cancelled by a reload
    await let_run(lambda: calls)
    hass.config_entries.async_update_entry(system, options={"ac_limit_kw": 14.0})
    await let_run(lambda: system.runtime_data.history is not old and system.runtime_data.history.status == "done")
    gate.set()
    await by_action
    await settle(hass)
    assert (await sums(hass, PV_ID))[10] == pytest.approx(9 * PV_KWH + live)


async def test_retry_ends_with_the_entry(hass: HomeAssistant, system, freezer, monkeypatch) -> None:
    await run_live_hour(hass, freezer, LIVE)
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def hang(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(api, "_get_json", hang)
    freezer.tick(timedelta(minutes=21))
    async_fire_time_changed(hass)
    async with asyncio.timeout(10):
        await started.wait()
    monkeypatch.undo()
    assert await hass.config_entries.async_unload(system.entry_id)
    assert cancelled.is_set()


async def test_clear_directly_followed_by_rebuild(hass: HomeAssistant, system, freezer) -> None:
    await run_live_hour(hass, freezer, LIVE)
    await rebuild(hass, system)
    before = await sums(hass, PV_ID)
    await action(hass, system, "clear_history")
    await action(hass, system, "rebuild_history")
    await async_wait_recording_done(hass)
    assert before[9] > 0 and await sums(hass, PV_ID) == pytest.approx(before)


async def test_reset_does_not_subtract_past_savings(hass: HomeAssistant, system, freezer) -> None:
    hass.config_entries.async_update_entry(system, options={"existing_pv_mode": "replace", "history_start": None})
    await hass.async_block_till_done()
    assert hass.states.get(SAVED_ID).attributes.get("last_reset") is None
    await run_live_hour(hass, freezer, LIVE)
    first = (await sums(hass, SAVED_ID))[10]
    await hass.services.async_call(DOMAIN, "reset_counters", {"config_entry_id": system.entry_id}, blocking=True)
    reset = hass.states.get(SAVED_ID).attributes["last_reset"]
    assert reset
    assert await hass.config_entries.async_reload(system.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(SAVED_ID).attributes["last_reset"] == reset
    await run_live_hour(hass, freezer, LIVE + timedelta(hours=1))
    second = float(hass.states.get(SAVED_ID).state)
    assert first > 1 and second > 1
    assert (await sums(hass, SAVED_ID))[11] == pytest.approx(first + second, rel=0.02)


# ---- time zones, units, recorder settings


@pytest.mark.parametrize(("zone", "first"), [("Asia/Kolkata", -6), ("Asia/Kathmandu", -6), ("Europe/Berlin", -2),
                                             ("America/St_Johns", 2)])
async def test_history_in_other_time_zones(
    hass: HomeAssistant, system, freezer, aioclient_mock, zone: str, first: int
) -> None:
    from .test_history import import_source

    await run_live_hour(hass, freezer, LIVE)
    import_source(hass, "sensor.grid", GRID_W, list(range(-24, 10)))
    aioclient_mock.clear_requests()
    aioclient_mock.get(OPEN_METEO_URL, json=minutely(LIVE.timestamp()))
    aioclient_mock.get(OPEN_METEO_ARCHIVE_URL, json=hourly(DAY - timedelta(days=1), 48))
    aioclient_mock.get(OPEN_METEO_SATELLITE_URL, json=satellite(DAY - timedelta(days=1), [600.0] * 48))
    await hass.config.async_set_time_zone(zone)
    await hass.config_entries.async_reload(system.entry_id)
    await settle(hass)
    history = system.runtime_data.history
    assert history.status == "done" and history.last_run["gaps"] == 0
    assert sorted(await sums(hass, PV_ID)) == list(range(first, 11))


async def test_history_in_the_unit_of_the_statistic(hass: HomeAssistant, system, freezer) -> None:
    """The user converted the statistics to Wh and kW."""
    house = "sensor.history_test_house_load_power"
    await run_live_hour(hass, freezer, LIVE)
    live = (await sums(hass, PV_ID))[10]
    from homeassistant.components.recorder.statistics import async_change_statistics_unit

    await async_change_statistics_unit(hass, PV_ID, new_unit_of_measurement="Wh", old_unit_of_measurement="kWh")
    await async_change_statistics_unit(hass, house, new_unit_of_measurement="kW", old_unit_of_measurement="W")
    await async_wait_recording_done(hass)
    for _ in range(2):
        await rebuild(hass, system)
    meta = await get_instance(hass).async_add_executor_job(lambda: get_metadata(hass, statistic_ids={PV_ID, house}))
    assert {m["unit_of_measurement"] for _, m in meta.values()} == {"Wh", "kW"}
    # read in the unit the sensor shows (kWh, W)
    rows = await sums(hass, PV_ID)
    assert rows[9] == pytest.approx(9 * PV_KWH) and rows[10] == pytest.approx(9 * PV_KWH + live)
    power = await hourly_rows(hass, house)
    assert power[9]["mean"] == pytest.approx(2500) and power[10]["mean"] == pytest.approx(2500, rel=0.01)


async def test_counter_excluded_from_the_recorder(hass: HomeAssistant, system, freezer, monkeypatch, caplog) -> None:
    await run_live_hour(hass, freezer, LIVE)
    monkeypatch.setattr(history_module, "is_entity_recorded", lambda _hass, eid: eid != SAVED_ID)
    await rebuild(hass, system)
    history = system.runtime_data.history
    assert history.status == "done" and f"No history for {SAVED_ID}" in caplog.text
    assert (await sums(hass, PV_ID))[9] == pytest.approx(9 * PV_KWH)
    await history.async_sync()
    assert history.status == "done"
    monkeypatch.setattr(history_module, "is_entity_recorded", lambda _hass, eid: False)
    await history.async_sync(force=True)
    assert history.status == "the entities are excluded from the recorder" and history._retry is None


# ---- weather requests


async def test_retries_ask_only_for_what_is_missing(
    hass: HomeAssistant, system, freezer, aioclient_mock, monkeypatch
) -> None:
    history = system.runtime_data.history
    await run_live_hour(hass, freezer, LIVE)
    delays = []
    monkeypatch.setattr(history_module, "async_call_later", lambda _h, delay, _cb: delays.append(delay) or (lambda: None))

    def answers(**sat) -> None:
        aioclient_mock.clear_requests()
        aioclient_mock.get(OPEN_METEO_URL, json=minutely(LIVE.timestamp()))
        aioclient_mock.get(OPEN_METEO_ARCHIVE_URL, json=hourly(DAY, 24))
        aioclient_mock.get(OPEN_METEO_SATELLITE_URL, **sat)

    def hosts() -> list[str]:
        return [url.host.split("-")[0] for _, url, *_ in aioclient_mock.mock_calls]

    answers(status=429, text='{"error":true,"reason":"Daily API request limit exceeded."}')
    for _ in range(8):
        await history.async_sync()
    assert history.status == "weather error: HTTP 429: Daily API request limit exceeded."
    assert hosts() == ["archive", *["satellite"] * 8]
    minutes = [d.total_seconds() / 60 for d in delays]
    assert minutes == [20, 40, 80, 160, 320, 640, 720, 720]
    answers(json=satellite(DAY, [600.0] * 24))
    await history.async_sync()
    assert history.status == "done" and hosts() == ["satellite"]


async def test_requests_are_spaced_out(monkeypatch) -> None:
    pauses = []

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)

    async def answer(_session, url, _params):
        return hourly(datetime(2024, 1, 1, tzinfo=UTC), 1)

    monkeypatch.setattr(api, "PAUSE_PER_DAY_S", 0.02)
    monkeypatch.setattr(api.asyncio, "sleep", sleep)
    monkeypatch.setattr(api, "_get_json", answer)
    fetcher = api.HourlyFetcher(None, 1.0, 2.0)
    await fetcher.fetch(PlaneParams("a", "S", 1, 30, 180), date(2023, 1, 1), date(2024, 12, 31))
    # two requests per year; a year weighs 366 / 14 = 26 calls
    assert pauses[:4] == [0, pytest.approx(7.3), pytest.approx(7.3), pytest.approx(7.32)]


async def test_no_weather_for_the_time_before_the_sources(hass: HomeAssistant, system, freezer, aioclient_mock) -> None:
    await run_live_hour(hass, freezer, LIVE)
    aioclient_mock.mock_calls.clear()
    hass.config_entries.async_update_entry(system, options={"history_start": "2020-01-01"})
    await settle(hass)
    history = system.runtime_data.history
    assert history.status == "done" and history.last_run["counted"] == 9
    starts = {url.query["start_date"] for _, url, *_ in aioclient_mock.mock_calls if "start_date" in url.query}
    assert starts == {"2026-06-21"}


async def test_other_errors_are_retried(hass: HomeAssistant, system, freezer, monkeypatch) -> None:
    await run_live_hour(hass, freezer, LIVE)
    history = system.runtime_data.history

    def broken(*args):
        raise RuntimeError("database")

    with monkeypatch.context() as m:
        m.setattr(history_module, "_read_own", broken)
        await history.async_sync()
    assert history.status == "error: RuntimeError" and history._retry is not None
    await history.async_sync()
    assert history.status == "done"


@pytest.mark.parametrize("kind", ["not json", "exception", "error page", "reason"])
async def test_errors_do_not_contain_the_location(aioclient_mock, hass: HomeAssistant, kind: str) -> None:
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    plane = PlaneParams("x", "S", 1, 30, 180)
    url = URL(OPEN_METEO_URL).with_query(latitude="12.3456", longitude="65.4321")
    aioclient_mock.get(OPEN_METEO_URL, **{
        "not json": {"text": "<html>login 12.3456</html>"},
        "exception": {"exc": ContentTypeError(RequestInfo(url, "GET", {}, url), ())},
        "error page": {"status": 502, "text": f"<html>{url}</html>"},
        "reason": {"status": 400, "text": '{"error":true,"reason":"Given: 12.3456 and 65.4321"}'},
    }[kind])
    with pytest.raises(api.OpenMeteoError) as err:
        await api.fetch_plane(async_get_clientsession(hass), 12.3456, 65.4321, plane)
    assert "12.34" not in str(err.value) and "65.43" not in str(err.value)
    assert err.value.__cause__ is None
