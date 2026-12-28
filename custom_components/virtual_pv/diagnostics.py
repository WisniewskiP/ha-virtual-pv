"""Diagnostics download: configuration (no location), last weather data, gaps."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import VirtualPVConfigEntry, system_config
from .const import CONF_LATITUDE, CONF_LONGITUDE

TO_REDACT = {CONF_LATITUDE, CONF_LONGITUDE}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: VirtualPVConfigEntry
) -> dict[str, Any]:
    engine = entry.runtime_data.engine
    weather = entry.runtime_data.coordinator.data
    snap = engine.snapshot
    return {
        "config": async_redact_data(system_config(entry), TO_REDACT),
        "planes": [
            {"id": p.plane_id, "name": p.name, "kwp": p.kwp, "tilt": p.tilt, "azimuth": p.azimuth,
             "losses": p.losses, "temp_coef": p.temp_coef, "calibration": p.calibration,
             "start_ts": p.start_ts, "datasheet": asdict(p.datasheet) if p.datasheet else None}
            for p in engine.planes
        ],
        "weather": None if weather is None else {
            "fetched_at": weather.fetched_at.isoformat(),
            "series": {
                pid: {"time": s.times, "gti": s.gti, "temperature": s.temperature}
                for pid, s in weather.series.items()
            },
        },
        "snapshot": {
            "pv_w": snap.pv_w, "plane_w": snap.plane_w, "house_w": snap.house_w,
            "grid_w": snap.grid_w, "curtailed_w": snap.curtailed_w,
            "saved_w": snap.saved_w, "missing": snap.missing,
        },
        "totals": engine.totals,
        "last_reset": {p: t.isoformat() for p, t in engine.last_reset.items()},
        "gaps": list(engine.gaps),
        "history": entry.runtime_data.history.diagnostics(),
    }
