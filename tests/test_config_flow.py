"""Config flow, options flow and plane subentry flow."""

from unittest.mock import patch

from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant import config_entries
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.virtual_pv.const import DOMAIN, SUBENTRY_PLANE

SOURCES = {
    CONF_NAME: "Roof",
    "latitude": 52.5,
    "longitude": 13.4,
    "grid_import_power": "sensor.grid",
    "existing_pv_power": "sensor.balcony",
    "existing_pv_mode": "keep",
    "excluded_loads": ["sensor.wallbox"],
}
SYSTEM = {"ac_limit_kw": 15.0, "export_limit_mode": "percent", "export_limit_pct": 60}
SHEET = {"plane_name": "South", "module_wp": 430, "module_count": 27, "tilt": 35, "azimuth": 180, "noct": 43}
PLANE = {"plane_name": "South", "kwp": 12, "tilt": 35, "azimuth": 180, "calibration": 0.95}


async def _start(hass: HomeAssistant):
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})


async def test_full_flow(hass: HomeAssistant) -> None:
    result = await _start(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
    assert result["description_placeholders"]["terms_url"].startswith("https://open-meteo.com/")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], SOURCES)
    assert result["step_id"] == "system"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], SYSTEM)
    assert result["step_id"] == "history"
    # the start date is suggested (1 January of this year), not forced
    start = next(k for k in result["data_schema"].schema if k == "history_start")
    assert start.description["suggested_value"].endswith("-01-01")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"history_start": "2026-01-01", "history_grid_import": "sensor.meter_in"}
    )
    assert result["type"] is FlowResultType.MENU and result["step_id"] == "plane"
    assert result["menu_options"] == ["simple", "datasheet"]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "simple"})
    with patch("custom_components.virtual_pv.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], PLANE)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.title == "Roof" and entry.version == 2
    data = entry.data
    assert CONF_NAME not in data and "planes" not in data
    assert data["excluded_loads"] == ["sensor.wallbox"]
    assert data["inverter_efficiency_pct"] == 100.0  # default
    assert data["export_limit_pct"] == 60
    assert data["history_start"] == "2026-01-01" and data["history_grid_import"] == "sensor.meter_in"
    (sub,) = entry.subentries.values()
    assert sub.subentry_type == SUBENTRY_PLANE and sub.title == "South"
    assert sub.data["kwp"] == 12 and sub.data["losses_pct"] == 14.0 and sub.data["temp_coef_pct"] == -0.37


async def _reconfigure(hass: HomeAssistant, entry, sub_id: str, step: str):
    result = await entry.start_subentry_reconfigure_flow(hass, sub_id)
    assert result["type"] is FlowResultType.MENU and result["step_id"] == "reconfigure"
    return await hass.config_entries.subentries.async_configure(result["flow_id"], {"next_step_id": step})


async def test_full_flow_datasheet(hass: HomeAssistant) -> None:
    result = await _start(hass)
    for data in (SOURCES, SYSTEM, {}, {"next_step_id": "datasheet"}):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    assert result["step_id"] == "datasheet"
    with patch("custom_components.virtual_pv.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], SHEET)
    (sub,) = result["result"].subentries.values()
    assert sub.title == "South" and sub.data["setup"] == "datasheet"
    assert sub.data["kwp"] == 11.61  # 27 × 430 Wp
    assert sub.data["euro_efficiency_pct"] == 97.0 and sub.data["other_losses_pct"] == 10.0  # defaults
    assert "losses_pct" not in sub.data


async def test_add_plane_and_convert_it(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, version=2, data={"grid_import_power": "sensor.grid"})
    entry.add_to_hass(hass)
    flows = hass.config_entries.subentries
    with patch("custom_components.virtual_pv.async_setup_entry", return_value=True):
        result = await flows.async_init((entry.entry_id, SUBENTRY_PLANE), context={"source": "user"})
        assert result["type"] is FlowResultType.MENU
        result = await flows.async_configure(result["flow_id"], {"next_step_id": "datasheet"})
        result = await flows.async_configure(result["flow_id"], {**SHEET, "start_date": "2026-06-01"})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        (sub_id,) = entry.subentries

        def suggested(form) -> dict:
            return {str(k): (k.description or {}).get("suggested_value") for k in form["data_schema"].schema}

        # datasheet → simple keeps the shared values and drops the others
        result = await entry.start_subentry_reconfigure_flow(hass, sub_id)
        assert result["menu_options"] == ["datasheet", "simple"]  # its present kind first
        result = await _reconfigure(hass, entry, sub_id, "simple")
        values = suggested(result)
        assert values["kwp"] == 11.61 and values["tilt"] == 35 and values["start_date"] == "2026-06-01"
        await flows.async_configure(result["flow_id"], PLANE)
        assert dict(entry.subentries[sub_id].data) == {**PLANE, "losses_pct": 14.0, "temp_coef_pct": -0.37}

        # and back
        result = await _reconfigure(hass, entry, sub_id, "datasheet")
        assert suggested(result)["calibration"] == 0.95 and suggested(result)["module_wp"] is None
        await flows.async_configure(result["flow_id"], SHEET)
        assert entry.subentries[sub_id].data["setup"] == "datasheet"


def test_texts() -> None:
    """en.json = strings.json, and de.json has the same keys; every form field has a label."""
    import json
    from pathlib import Path

    from custom_components.virtual_pv import config_flow as cf

    base = Path(cf.__file__).parent
    strings, en, de = (json.loads((base / f).read_text(encoding="utf-8"))
                       for f in ("strings.json", "translations/en.json", "translations/de.json"))

    def keys(node, path=()) -> set:
        return {path} if not isinstance(node, dict) else {p for k, v in node.items() for p in keys(v, (*path, k))}

    assert strings == en and keys(en) == keys(de)
    for steps in (en["config"]["step"], en["config_subentries"]["plane"]["step"]):
        for step, schema in (("simple", cf.PLANE_SCHEMA), ("datasheet", cf.DATASHEET_SCHEMA)):
            assert set(steps[step]["data"]) == {str(k) for k in schema.schema}


async def test_source_errors(hass: HomeAssistant) -> None:
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**SOURCES, "grid_export_power": "sensor.grid"}
    )
    assert result["errors"] == {"grid_export_power": "same_sensor"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**SOURCES, "excluded_loads": ["sensor.grid"]}
    )
    assert result["errors"] == {"base": "grid_in_loads"}


async def test_system_errors(hass: HomeAssistant) -> None:
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], SOURCES)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"ac_limit_kw": 10, "export_limit_mode": "kw"})
    assert result["errors"] == {"export_limit_kw": "required_for_mode"}


async def test_options_flow_clears_optional(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, version=2, data={k: v for k, v in {**SOURCES, **SYSTEM}.items() if k != CONF_NAME})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"grid_import_power": "sensor.grid", "existing_pv_mode": "replace"}
    )
    assert result["step_id"] == "system"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"ac_limit_kw": 12.0, "inverter_efficiency_pct": 96.0, "export_limit_mode": "off"}
    )
    assert result["step_id"] == "history"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    opts = entry.options
    assert opts["existing_pv_power"] is None and opts["excluded_loads"] is None
    assert opts["existing_pv_mode"] == "replace" and opts["inverter_efficiency_pct"] == 96.0
    assert opts["history_start"] is None and opts["history_grid_import"] is None  # history off


async def test_plane_subentry_reconfigure(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, data={"grid_import_power": "sensor.grid"},
        subentries_data=[{"data": PLANE, "subentry_type": SUBENTRY_PLANE, "title": "South", "unique_id": None}],
    )
    entry.add_to_hass(hass)
    (sub_id,) = entry.subentries
    with patch("custom_components.virtual_pv.async_setup_entry", return_value=True):
        result = await _reconfigure(hass, entry, sub_id, "simple")
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {**PLANE, "plane_name": "South big", "kwp": 20}
        )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    assert entry.subentries[sub_id].title == "South big"
    assert entry.subentries[sub_id].data["kwp"] == 20


async def test_flow_over_http(hass: HomeAssistant, hass_client) -> None:
    """The forms must serialize as the frontend gets them (catches bad selector configs)."""
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "config", {})
    client = await hass_client()
    resp = await client.post("/api/config/config_entries/flow", json={"handler": DOMAIN})
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert body["step_id"] == "user"
    resp = await client.post(f"/api/config/config_entries/flow/{body['flow_id']}", json=SOURCES)
    assert resp.status == 200, await resp.text()
    assert (await resp.json())["step_id"] == "system"
    resp = await client.post(f"/api/config/config_entries/flow/{body['flow_id']}", json=SYSTEM)
    assert resp.status == 200, await resp.text()
    assert (await resp.json())["step_id"] == "history"
    resp = await client.post(f"/api/config/config_entries/flow/{body['flow_id']}", json={"history_start": "2026-01-01"})
    assert resp.status == 200, await resp.text()
    assert (await resp.json())["step_id"] == "plane"
    for step in ("simple", "datasheet"):
        flow = (await (await client.post("/api/config/config_entries/flow", json={"handler": DOMAIN})).json())["flow_id"]
        for data in (SOURCES, SYSTEM, {}, {"next_step_id": step}):
            resp = await client.post(f"/api/config/config_entries/flow/{flow}", json=data)
            assert resp.status == 200, await resp.text()
        assert (await resp.json())["step_id"] == step


async def test_plane_start_date_set_and_cleared(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, data={"grid_import_power": "sensor.grid"},
        subentries_data=[{"data": PLANE, "subentry_type": SUBENTRY_PLANE, "title": "South", "unique_id": None}],
    )
    entry.add_to_hass(hass)
    (sub_id,) = entry.subentries
    with patch("custom_components.virtual_pv.async_setup_entry", return_value=True):
        for extra in ({"start_date": "2026-06-01"}, {}):
            result = await _reconfigure(hass, entry, sub_id, "simple")
            assert "start_date" in result["data_schema"].schema
            await hass.config_entries.subentries.async_configure(result["flow_id"], {**PLANE, **extra})
            assert entry.subentries[sub_id].data.get("start_date") == extra.get("start_date")
