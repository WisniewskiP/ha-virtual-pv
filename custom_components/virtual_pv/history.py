"""History back-fill.

From a start date up to the hour the live entities started recording, the
virtual system is calculated hour by hour with the same model as live
(model.hour_result):

- weather: Open-Meteo, hourly GTI per plane from satellite data (SARAH-3; the
  weather archive where it has none) + temperature from the archive;
- house load: hourly long-term statistics of the configured sources (power
  sensors: hourly mean; energy sensors: hourly change, outage lumps spread);
- result: imported into the long-term statistics of THIS integration's own
  entities only (energy counters: sum; power sensors: mean). Each plane's
  total energy is included; the daily/weekly/monthly counters are not (their
  past values are the total's changes per day/week/month).

No jump: each counter's live statistics are shifted by the back-filled total
(recorder "adjust sum"), so the first live hour continues the history.
A rebuild deletes the previously imported hours (before the live start) and
re-imports; the live rows are shifted by the difference only.

A plane with a start date counts from that day on only: before it the system is
calculated without the plane, and the plane's own total has no rows.

Counters without a history yet (added by an update: the plane counters in 0.4.0,
"grid energy saved" in 0.7.0) are filled on their own; the other statistics stay
untouched.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
import hashlib
import json
import logging
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.db_schema import Statistics
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    async_import_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.components.recorder.tasks import RecorderTask
from homeassistant.components.recorder.util import session_scope
from homeassistant.const import UnitOfEnergy, UnitOfPower
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import OpenMeteoError, fetch_plane_hourly
from .const import DOMAIN, EXISTING_PV_KEEP, HISTORY_RETRY, OLD_MONEY_KEYS
from .engine import (
    E_CURTAILED,
    E_EXPORT,
    E_IMPORT,
    E_PV,
    E_SAVED,
    SystemConfig,
    plane_energy_key,
)
from .model import (
    HourInput,
    HourResult,
    PlaneParams,
    energy_kwh,
    export_limit_at,
    hour_result,
    spread_lumps,
)

_LOGGER = logging.getLogger(__name__)

STORE_VERSION = 1
HOUR = 3600.0

# entity key → (kind, value of an HourResult). kind: kwh (sum), w (mean)
type SeriesDef = tuple[str, Callable[[HourResult], float | None]]
SERIES: dict[str, SeriesDef] = {
    E_PV: ("kwh", lambda r: r.pv_kwh),
    E_IMPORT: ("kwh", lambda r: r.import_kwh),
    E_EXPORT: ("kwh", lambda r: r.export_kwh),
    E_CURTAILED: ("kwh", lambda r: r.curtailed_kwh),
    E_SAVED: ("kwh", lambda r: r.saved_kwh),
    "pv_power": ("w", lambda r: r.pv_w),
    "house_load_power": ("w", lambda r: r.house_w),
    "virtual_grid_power": ("w", lambda r: r.grid_w),
}


@dataclass(frozen=True)
class HistorySources:
    """Statistic ids used for the back-fill (history override or live source)."""

    grid_import: str
    grid_export: str | None
    existing_pv: str | None
    excluded: tuple[str, ...]
    added: tuple[str, ...]

    @property
    def all(self) -> set[str]:
        ids = {self.grid_import, self.grid_export, self.existing_pv, *self.excluded, *self.added}
        return {i for i in ids if i}


@dataclass(slots=True)
class _DeleteImportedTask(RecorderTask):
    """Delete hourly statistics of one statistic_id before a time (our own imports)."""

    statistic_id: str
    before_ts: float

    def run(self, instance: Any) -> None:
        with session_scope(session=instance.get_session()) as session:
            meta = instance.statistics_meta_manager.get(session, self.statistic_id)
            if meta is None:
                return
            session.query(Statistics).filter(
                Statistics.metadata_id == meta[0], Statistics.start_ts < self.before_ts
            ).delete(synchronize_session=False)


def _fingerprint(*parts: Any) -> str:
    return hashlib.sha1(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def _settings(planes: list[PlaneParams], config: SystemConfig) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Plane and system settings for the fingerprint.

    The fields added in 0.5.0 are left out while no plane has a start date, so
    the update itself does not recalculate an existing history.
    """
    p, c = [dict(x.__dict__) for x in planes], dict(config.__dict__)
    if all(x.start_ts is None for x in planes):
        for d in p:
            d.pop("start_ts")
        c.pop("export_limit_is_percent")
    return p, c


def _history_fingerprint(
    start: date | None, planes: list[PlaneParams], config: SystemConfig, sources: HistorySources,
    lat: float, lon: float, prices: Mapping[str, Any],
) -> str:
    """Fingerprint of everything the history depends on.

    prices: the settings removed in 0.7.0. They stay part of the format (now
    always empty), so that systems without prices keep their fingerprint.
    """
    def number(key: str) -> float | None:
        v = prices.get(key)
        return None if v in (None, "") else float(v)

    p, c = _settings(planes, config)
    entities = {k: prices.get(f"{k}_entity") or None for k in ("import_price", "feed_in_price")}
    for k, entity in entities.items():
        c |= {k: number(k), f"{k}_entity": entity}
    return _fingerprint(start, p, c, {**sources.__dict__, **entities}, round(lat, 4), round(lon, 4))


def source_hour_watts(
    meta: dict[str, tuple[int, dict[str, Any]]], rows: dict[str, list[dict[str, Any]]], statistic_id: str
) -> dict[float, float]:
    """{hour start: mean W} of one source from its hourly statistics.

    Energy (has_sum): hourly change in kWh → W, outage lumps spread.
    Power (mean): hourly mean, converted to W by the query.
    """
    m = meta.get(statistic_id)
    data = rows.get(statistic_id) or []
    if m is None or not data:
        return {}
    if m[1].get("has_sum"):
        changes = [(float(r["start"]), float(r["change"])) for r in data if r.get("change") is not None]
        return {ts: max(kwh, 0.0) * 1000.0 for ts, kwh in spread_lumps(changes).items()}
    return {float(r["start"]): float(r["mean"]) for r in data if r.get("mean") is not None}


class HistoryBackfill:
    """Back-fill of one Virtual PV system."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        lat: float,
        lon: float,
        planes: list[PlaneParams],
        config: SystemConfig,
        start: date | None,
        sources: HistorySources,
        old_prices: Mapping[str, Any],
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.lat, self.lon = lat, lon
        self.planes = planes
        self.plane_series: dict[str, SeriesDef] = {
            plane_energy_key(p.plane_id): (
                "kwh",
                # no row before the plane's start date
                lambda r, pid=p.plane_id: energy_kwh(r.plane_w[pid], HOUR) if pid in r.plane_w else None,
            )
            for p in planes
        }
        self.series_defs: dict[str, SeriesDef] = {**SERIES, **self.plane_series}
        self.config = config
        self.start = start
        self.sources = sources
        self.store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, f"{DOMAIN}.history.{entry_id}")
        self.data: dict[str, Any] = {"fingerprint": None, "series": {}}
        self.status: str = "off" if start is None else "pending"
        self.last_run: dict[str, Any] = {}
        self._satellite_hours = 0
        self._retry: CALLBACK_TYPE | None = None
        self.fingerprint = _history_fingerprint(start, planes, config, sources, lat, lon, {})
        self._fingerprint_with_prices = _history_fingerprint(start, planes, config, sources, lat, lon, old_prices)

    # ---- lifecycle ---------------------------------------------------------

    async def async_load(self) -> None:
        self.data = await self.store.async_load() or {"fingerprint": None, "series": {}}
        # Back-filled before 0.7.0 with prices: only the removed money counters
        # depended on them, so the rest of the history stays as it is.
        series = {eid: s for eid, s in self.data["series"].items() if s.get("key") not in OLD_MONEY_KEYS}
        changed = len(series) != len(self.data["series"])
        self.data["series"] = series
        if self.data["fingerprint"] not in (None, self.fingerprint) and (
            self.data["fingerprint"] == self._fingerprint_with_prices
        ):
            self.data["fingerprint"] = self.fingerprint
            changed = True
        if changed:
            await self.store.async_save(self.data)

    @callback
    def async_stop(self) -> None:
        if self._retry is not None:
            self._retry()
            self._retry = None

    def _schedule_retry(self) -> None:
        self.async_stop()

        @callback
        def _again(_now: datetime) -> None:
            self._retry = None
            self.hass.async_create_background_task(self.async_sync(), f"{DOMAIN} history {self.entry_id}")

        self._retry = async_call_later(self.hass, HISTORY_RETRY, _again)

    async def async_sync(self, force: bool = False) -> None:
        """Bring the statistics in line with the configuration (auto on setup)."""
        if "recorder" not in self.hass.config.components:
            self.status = "no recorder"
            return
        if self.start is None:
            if self.data.get("series"):
                await self.async_clear()
            self.status = "off"
            return
        only: set[str] | None = None
        if not force and self.data.get("fingerprint") == self.fingerprint:
            filled = {s.get("key") for s in self.data.get("series", {}).values()}
            only = {k for k in self.entity_ids() if (k in self.plane_series or k == E_SAVED) and k not in filled}
            if not only:
                self.status = "done"
                return
        try:
            await self.async_rebuild(only)
        except OpenMeteoError as err:
            self.status = f"weather error: {err}"
            _LOGGER.warning("History back-fill: Open-Meteo failed (%s), retrying later", err)
            self._schedule_retry()

    # ---- helpers -------------------------------------------------------------

    def entity_ids(self) -> dict[str, str]:
        """key → entity_id of this system's own entities that exist and are enabled."""
        reg = er.async_get(self.hass)
        out = {}
        for key in self.series_defs:
            eid = reg.async_get_entity_id("sensor", DOMAIN, f"{self.entry_id}_{key}")
            if eid and (ent := reg.async_get(eid)) and not ent.disabled:
                out[key] = eid
        return out

    async def _first_live_hours(self, ids: list[str]) -> dict[str, float]:
        """Start of each statistic's first recorded hour (before any import)."""
        known = self.data.get("series", {})
        out = {sid: known[sid]["live_start"] for sid in ids if sid in known}
        todo = [sid for sid in ids if sid not in out]
        if todo:
            rows = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period, self.hass, datetime(2000, 1, 1, tzinfo=UTC), None,
                set(todo), "hour", None, {"sum", "mean"},
            )
            for sid in todo:
                if rows.get(sid):
                    out[sid] = float(rows[sid][0]["start"])
        return out

    def _start_ts(self) -> float:
        assert self.start is not None
        local = datetime(self.start.year, self.start.month, self.start.day, tzinfo=dt_util.get_default_time_zone())
        return local.astimezone(UTC).timestamp()

    # ---- rebuild / clear -----------------------------------------------------

    async def async_rebuild(self, only: set[str] | None = None) -> None:
        """Calculate and import the history of all own entities, or of the given keys only."""
        self.status = "running"
        own = {key: eid for key, eid in self.entity_ids().items() if only is None or key in only}
        live = await self._first_live_hours(list(own.values()))
        missing = [eid for key, eid in own.items() if self.series_defs[key][0] != "w" and eid not in live]
        if missing or not live:
            self.status = "waiting for the first hour of live statistics"
            _LOGGER.info("History back-fill waits for the first hourly statistics of %s", missing or "the entities")
            self._schedule_retry()
            return

        t0, t_end = self._start_ts(), max(live.values())
        hours = [t0 + i * HOUR for i in range(max(int((t_end - t0) // HOUR), 0))]
        _LOGGER.info("History back-fill of %s: %d hours from %s", self.entry_id, len(hours), self.start)
        results = await self._calculate(hours) if hours else {}

        instance = get_instance(self.hass)
        series = dict(self.data.get("series", {}))
        for key, eid in own.items():
            kind, value = self.series_defs[key]
            live_start = live.get(eid)
            if live_start is None:  # a power sensor without statistics yet
                continue
            instance.queue_task(_DeleteImportedTask(eid, live_start))
            rows: list[dict[str, Any]] = []
            total = 0.0
            for ts in hours:
                if ts >= live_start or (res := results.get(ts)) is None or (v := value(res)) is None:
                    continue
                start = datetime.fromtimestamp(ts, UTC)
                if kind == "w":
                    rows.append({"start": start, "mean": v, "min": v, "max": v})
                else:
                    total += v
                    rows.append({"start": start, "state": total, "sum": total})
            if rows:
                async_import_statistics(self.hass, self._metadata(eid, kind), rows)
            if kind != "w":
                applied = series.get(eid, {}).get("applied", 0.0)
                if abs(total - applied) > 1e-9:
                    instance.async_adjust_statistics(
                        eid, datetime.fromtimestamp(live_start, UTC), total - applied, UnitOfEnergy.KILO_WATT_HOUR
                    )
                series[eid] = {"key": key, "live_start": live_start, "applied": total}
            else:
                series[eid] = {"key": key, "live_start": live_start, "applied": 0.0}
        self.data = {"fingerprint": self.fingerprint, "start": self.start.isoformat() if self.start else None,
                     "series": series}
        await self.store.async_save(self.data)
        counted = len(results)
        self.last_run = {"hours": len(hours), "counted": counted, "gaps": len(hours) - counted,
                         "satellite_hours": self._satellite_hours if results else 0,
                         "finished": dt_util.utcnow().isoformat()}
        self.status = "done"
        _LOGGER.info("History back-fill of %s done: %d of %d hours counted, %d with satellite irradiance",
                     self.entry_id, counted, len(hours), self.last_run["satellite_hours"])

    async def async_clear(self) -> None:
        """Remove the imported hours and take their totals off the live statistics."""
        instance = get_instance(self.hass)
        for eid, s in self.data.get("series", {}).items():
            instance.queue_task(_DeleteImportedTask(eid, s["live_start"]))
            if s.get("applied"):
                instance.async_adjust_statistics(
                    eid, datetime.fromtimestamp(s["live_start"], UTC), -s["applied"], UnitOfEnergy.KILO_WATT_HOUR
                )
        self.data = {"fingerprint": None, "series": {}}
        await self.store.async_save(self.data)
        self.status = "cleared"

    def _metadata(self, eid: str, kind: str) -> dict[str, Any]:
        unit, unit_class = {
            "kwh": (UnitOfEnergy.KILO_WATT_HOUR, "energy"),
            "w": (UnitOfPower.WATT, "power"),
        }[kind]
        return {
            "source": "recorder",
            "statistic_id": eid,
            "name": None,
            "unit_of_measurement": unit,
            "unit_class": unit_class,
            "has_sum": kind != "w",
            "mean_type": StatisticMeanType.ARITHMETIC if kind == "w" else StatisticMeanType.NONE,
        }

    # ---- calculation ---------------------------------------------------------

    async def _calculate(self, hours: list[float]) -> dict[float, HourResult]:
        first, last = hours[0], hours[-1]
        day0 = datetime.fromtimestamp(first, UTC).date()
        day1 = datetime.fromtimestamp(last, UTC).date()
        session = async_get_clientsession(self.hass)
        weather: dict[str, dict[float, tuple[float, float]]] = {}
        satellite: set[float] = set(hours)  # hours with satellite irradiance for every plane
        for p in self.planes:
            weather[p.plane_id], used = await fetch_plane_hourly(session, self.lat, self.lon, p, day0, day1)
            satellite &= used

        src = self.sources
        ids = src.all
        instance = get_instance(self.hass)
        meta = await instance.async_add_executor_job(lambda: get_metadata(self.hass, statistic_ids=ids))
        # one hour earlier for the outage spreading of energy meters
        rows = await instance.async_add_executor_job(
            statistics_during_period, self.hass,
            datetime.fromtimestamp(first - HOUR, UTC), datetime.fromtimestamp(last + HOUR, UTC),
            ids, "hour", {"energy": UnitOfEnergy.KILO_WATT_HOUR, "power": UnitOfPower.WATT},
            {"mean", "change"},
        )
        w = {sid: source_hour_watts(meta, rows, sid) for sid in ids}

        cfg = self.config
        keep = cfg.existing_pv_mode == EXISTING_PV_KEEP
        out: dict[float, HourResult] = {}
        for ts in hours:
            planes = [p for p in self.planes if p.active(ts)]
            g = {p.plane_id: weather[p.plane_id].get(ts) for p in planes}
            if any(v is None for v in g.values()):
                continue
            imp = w[src.grid_import].get(ts)
            exp = w[src.grid_export].get(ts) if src.grid_export else 0.0
            excl = [w[e].get(ts) for e in src.excluded]
            add = [w[a].get(ts) for a in src.added]
            if imp is None or exp is None or None in excl or None in add:
                continue
            out[ts] = hour_result(
                planes,
                g,  # type: ignore[arg-type]
                HourInput(
                    grid_import_w=imp,
                    grid_export_w=exp,
                    existing_pv_w=(w[src.existing_pv].get(ts) or 0.0) if src.existing_pv else 0.0,
                    excluded_w=sum(excl),  # type: ignore[arg-type]
                    added_w=sum(add),  # type: ignore[arg-type]
                ),
                cfg.ac_limit_w,
                cfg.inverter_efficiency,
                export_limit_at(cfg.export_limit_w, cfg.export_limit_is_percent, self.planes, ts),
                keep,
            )
        self._satellite_hours = len(satellite & out.keys())
        return out

    def diagnostics(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "start": self.start.isoformat() if self.start else None,
            "sources": self.sources.__dict__,
            "last_run": self.last_run,
            "series": self.data.get("series", {}),
        }
