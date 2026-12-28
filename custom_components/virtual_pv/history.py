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
re-imports; the live rows are shifted by the difference to the last imported
sum, which is read from the database each time. So an interrupted or repeated
run cannot shift them twice.

The store remembers the live start per counter. Counters are found by their
key, not by their entity id, which the user can change.

A plane with a start date counts from that day on only: before it the system is
calculated without the plane, and the plane's own total has no rows.

Counters without a history yet (added by an update: the plane counters in 0.4.0,
"grid energy saved" in 0.7.0) are filled on their own; the other statistics stay
untouched.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
import hashlib
import json
import logging
from typing import Any

from homeassistant.components.recorder import get_instance, is_entity_recorded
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
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter

from .api import HourlyFetcher, OpenMeteoError
from .const import DOMAIN, EXISTING_PV_KEEP, HISTORY_RETRY, HISTORY_RETRY_MAX, OLD_MONEY_KEYS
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


@dataclass(frozen=True)
class OwnStatistic:
    """What the database holds for one of our counters."""

    live_start: float
    imported: float  # last sum before the live start, in the statistic's unit
    unit: str


def _read_own(hass: HomeAssistant, wanted: dict[str, tuple[float | None, float]]) -> dict[str, OwnStatistic]:
    """State of our own statistics. wanted: statistic_id → (known live start, creation time of the entity).

    Without a known live start it is the first hour since the entity exists;
    older rows are imported ones or left by a deleted entity of the same name.
    """
    meta = get_metadata(hass, statistic_ids=set(wanted))
    out: dict[str, OwnStatistic] = {}
    with session_scope(hass=hass, read_only=True) as session:
        for sid, (live_start, created) in wanted.items():
            if sid not in meta:
                continue
            rows = session.query(Statistics.start_ts, Statistics.sum).filter(Statistics.metadata_id == meta[sid][0])
            if live_start is None:
                first = rows.filter(Statistics.start_ts >= created // HOUR * HOUR).order_by(Statistics.start_ts).first()
                if first is None:
                    continue
                live_start = float(first[0])
            before = rows.filter(Statistics.start_ts < live_start).order_by(Statistics.start_ts.desc()).first()
            unit = meta[sid][1]["unit_of_measurement"] or ""
            out[sid] = OwnStatistic(live_start, float(before[1] or 0.0) if before else 0.0, unit)
    return out


def _fingerprint(*parts: Any) -> str:
    return hashlib.sha1(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def _settings(planes: list[PlaneParams], config: SystemConfig) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Plane and system settings for the fingerprint.

    Fields added later are left out while they are unset (0.5.0: start date,
    0.8.0: datasheet), so an update does not recalculate an existing history.
    """
    p, c = [dict(x.__dict__) for x in planes], dict(config.__dict__)
    for d in p:
        if d["datasheet"] is None:
            d.pop("datasheet")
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


def _store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, STORE_VERSION, f"{DOMAIN}.history.{entry_id}")


async def async_remove_store(hass: HomeAssistant, entry_id: str) -> None:
    """The system was deleted."""
    await _store(hass, entry_id).async_remove()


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
        self.store: Store[dict[str, Any]] = _store(hass, entry_id)
        self.data: dict[str, Any] = {"fingerprint": None, "series": {}}
        self.status: str = "off" if start is None else "pending"
        self.last_run: dict[str, Any] = {}
        self._satellite_hours = 0
        self._retry: CALLBACK_TYPE | None = None
        self._errors = 0  # in a row
        self._stopped = False
        self._lock = asyncio.Lock()
        self._weather = HourlyFetcher(async_get_clientsession(hass), lat, lon)
        self.fingerprint = _history_fingerprint(start, planes, config, sources, lat, lon, {})
        self._fingerprint_with_prices = _history_fingerprint(start, planes, config, sources, lat, lon, old_prices)

    # ---- lifecycle ---------------------------------------------------------

    async def async_load(self) -> None:
        self.data = await self.store.async_load() or {"fingerprint": None, "series": {}}
        # Before 0.4.0 no keys were stored. The money counters were removed in
        # 0.7.0; the rest of the history does not depend on them.
        reg = er.async_get(self.hass)
        series = {}
        for eid, s in self.data["series"].items():
            if "key" not in s:
                if (ent := reg.async_get(eid)) is None or ent.platform != DOMAIN:
                    continue
                s = {"key": ent.unique_id.removeprefix(f"{self.entry_id}_"), **s}
            if s["key"] not in OLD_MONEY_KEYS:
                series[eid] = s
        changed = series != self.data["series"]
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
        """The system is unloaded: a run that is still waiting for something must not write any more."""
        self._stopped = True
        self._cancel_retry()

    @callback
    def _cancel_retry(self) -> None:
        if self._retry is not None:
            self._retry()
            self._retry = None

    def _schedule_retry(self, delay: timedelta = HISTORY_RETRY) -> None:
        self._cancel_retry()
        if self._stopped:
            return

        @callback
        def _again(_now: datetime) -> None:
            self._retry = None
            if entry := self.hass.config_entries.async_get_entry(self.entry_id):
                # cancelled when the entry is unloaded
                entry.async_create_background_task(self.hass, self.async_sync(), f"{DOMAIN} history")

        self._retry = async_call_later(self.hass, delay, _again)

    async def async_sync(self, force: bool = False) -> None:
        """Bring the statistics in line with the configuration (auto on setup)."""
        async with self._lock:
            await self._sync(force)

    async def _sync(self, force: bool) -> None:
        self._cancel_retry()
        if "recorder" not in self.hass.config.components:
            self.status = "no recorder"
            return
        if self.start is None:
            if self.data.get("series"):
                await self._clear()
            self.status = "off"
            return
        only: set[str] | None = None
        if not force and self.data.get("fingerprint") == self.fingerprint:
            filled = {s["key"] for s in self.data["series"].values()}
            only = {
                k for k, eid in self.entity_ids().items()
                if (k in self.plane_series or k == E_SAVED) and k not in filled and is_entity_recorded(self.hass, eid)
            }
            if not only:
                self.status = "done"
                return
        try:
            await self._rebuild(only)
        except OpenMeteoError as err:
            self.status = f"weather error: {err}"
            _LOGGER.warning("History back-fill: Open-Meteo failed (%s), retrying later", err)
        except Exception as err:  # noqa: BLE001 - e.g. the database; must not end the back-fill for good
            self.status = f"error: {type(err).__name__}"
            _LOGGER.exception("History back-fill failed, retrying later")
        else:
            self._errors = 0
            return
        self._schedule_retry(min(HISTORY_RETRY * 2**self._errors, HISTORY_RETRY_MAX))
        self._errors = min(self._errors + 1, 10)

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

    async def _own_statistics(self, own: dict[str, str]) -> dict[str, OwnStatistic]:
        """key → its statistic in the database, for the given key → entity_id."""
        instance = get_instance(self.hass)
        await instance.async_block_till_done()  # our earlier changes are only queued
        known = {s["key"]: s["live_start"] for s in self.data["series"].values()}
        reg = er.async_get(self.hass)
        wanted = {
            eid: (known.get(key), ent.created_at.timestamp() if (ent := reg.async_get(eid)) else 0.0)
            for key, eid in own.items()
        }
        found = await instance.async_add_executor_job(_read_own, self.hass, wanted)
        return {key: found[eid] for key, eid in own.items() if eid in found}

    def _start_ts(self) -> float:
        """Full UTC hour of the start day's local midnight (some time zones are off by 30 or 45 min)."""
        assert self.start is not None
        local = datetime(self.start.year, self.start.month, self.start.day, tzinfo=dt_util.get_default_time_zone())
        return local.timestamp() // HOUR * HOUR

    # ---- rebuild / clear -----------------------------------------------------

    async def async_rebuild(self, only: set[str] | None = None) -> None:
        """Calculate and import the history of all own entities, or of the given keys only."""
        async with self._lock:
            await self._rebuild(only)

    async def _rebuild(self, only: set[str] | None = None) -> None:
        self.status = "running"
        own = {key: eid for key, eid in self.entity_ids().items() if only is None or key in only}
        if excluded := [eid for eid in own.values() if not is_entity_recorded(self.hass, eid)]:
            _LOGGER.warning("No history for %s: excluded from the recorder", ", ".join(excluded))
            own = {key: eid for key, eid in own.items() if eid not in excluded}
            if not own:
                self.status = "the entities are excluded from the recorder"
                return
        stats = await self._own_statistics(own)
        missing = [eid for key, eid in own.items() if self.series_defs[key][0] != "w" and key not in stats]
        if missing or not stats:
            self.status = "waiting for the first hour of live statistics"
            _LOGGER.info("History back-fill waits for the first hourly statistics of %s", missing or "the entities")
            self._schedule_retry()
            return

        t0, t_end = self._start_ts(), max(s.live_start for s in stats.values())
        hours = [t0 + i * HOUR for i in range(max(int((t_end - t0) // HOUR), 0))]
        _LOGGER.info("History back-fill of %s: %d hours from %s", self.entry_id, len(hours), self.start)
        results = await self._calculate(hours) if hours else {}
        if self._stopped:
            return

        # Live starts first and no fingerprint: if this is interrupted, the next start does it again.
        series = {eid: s for eid, s in self.data["series"].items() if s["key"] in self.series_defs and s["key"] not in own}
        for key, stat in stats.items():
            series[own[key]] = {"key": key, "live_start": stat.live_start, "applied": 0.0}
        fingerprint = self.data["fingerprint"] if only is not None else None
        self.data = {"fingerprint": fingerprint, "start": self.start.isoformat() if self.start else None,
                     "series": series}
        if only is None:
            await self.store.async_save(self.data)
            if self._stopped:
                return

        # No await until everything is queued: all or nothing.
        instance = get_instance(self.hass)
        for key, stat in stats.items():
            eid, (kind, value) = own[key], self.series_defs[key]
            instance.queue_task(_DeleteImportedTask(eid, stat.live_start))
            convert = self._converter(kind, stat.unit)
            rows: list[dict[str, Any]] = []
            total = 0.0
            for ts in hours:
                if ts >= stat.live_start or (res := results.get(ts)) is None or (v := value(res)) is None:
                    continue
                start = datetime.fromtimestamp(ts, UTC)
                if kind == "w":
                    v = convert(v)
                    rows.append({"start": start, "mean": v, "min": v, "max": v})
                else:
                    total += v
                    rows.append({"start": start, "state": convert(total), "sum": convert(total)})
            if rows:
                async_import_statistics(self.hass, self._metadata(eid, kind, stat.unit), rows)
            if kind != "w":
                if abs(shift := convert(total) - stat.imported) > 1e-9:
                    instance.async_adjust_statistics(
                        eid, datetime.fromtimestamp(stat.live_start, UTC), shift, stat.unit
                    )
                series[eid]["applied"] = total
        await instance.async_block_till_done()
        if self._stopped:
            return
        self.data["fingerprint"] = self.fingerprint
        await self.store.async_save(self.data)
        self._weather.forget()
        counted = len(results)
        self.last_run = {"hours": len(hours), "counted": counted, "gaps": len(hours) - counted,
                         "satellite_hours": self._satellite_hours if results else 0,
                         "finished": dt_util.utcnow().isoformat()}
        self.status = "done"
        _LOGGER.info("History back-fill of %s done: %d of %d hours counted, %d with satellite irradiance",
                     self.entry_id, counted, len(hours), self.last_run["satellite_hours"])

    async def async_clear(self) -> None:
        """Remove the imported hours and take their totals off the live statistics."""
        async with self._lock:
            await self._clear()

    async def _clear(self) -> None:
        self._cancel_retry()
        instance = get_instance(self.hass)
        now = self.entity_ids()
        own = {s["key"]: now.get(s["key"], eid) for eid, s in self.data["series"].items()}
        for key, stat in (await self._own_statistics(own)).items():
            instance.queue_task(_DeleteImportedTask(own[key], stat.live_start))
            if stat.imported:
                instance.async_adjust_statistics(
                    own[key], datetime.fromtimestamp(stat.live_start, UTC), -stat.imported, stat.unit
                )
        await instance.async_block_till_done()
        self.data = {"fingerprint": None, "series": {}}
        await self.store.async_save(self.data)
        self.status = "cleared"

    @staticmethod
    def _converter(kind: str, unit: str) -> Callable[[float], float]:
        """From kWh or W to the unit the statistic is stored in, which the user can change."""
        if kind == "w":
            return PowerConverter.converter_factory(UnitOfPower.WATT, unit)
        return EnergyConverter.converter_factory(UnitOfEnergy.KILO_WATT_HOUR, unit)

    def _metadata(self, eid: str, kind: str, unit: str) -> dict[str, Any]:
        return {
            "source": "recorder",
            "statistic_id": eid,
            "name": None,
            "unit_of_measurement": unit,
            "unit_class": "power" if kind == "w" else "energy",
            "has_sum": kind != "w",
            "mean_type": StatisticMeanType.ARITHMETIC if kind == "w" else StatisticMeanType.NONE,
        }

    # ---- calculation ---------------------------------------------------------

    async def _calculate(self, hours: list[float]) -> dict[float, HourResult]:
        first, last = hours[0], hours[-1]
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

        # Weather only for the time all needed sources have data.
        needed = [w[i] for i in ids if i != src.existing_pv or i == src.grid_import]
        hours = [ts for ts in hours if all(ts in x for x in needed)]
        weather: dict[str, dict[float, tuple[float, float]]] = {}
        satellite: set[float] = set(hours)  # hours with satellite irradiance for every plane
        for p in self.planes:
            weather[p.plane_id] = {}
            if active := [ts for ts in hours if p.active(ts)]:
                day0, day1 = (datetime.fromtimestamp(ts, UTC).date() for ts in (active[0], active[-1]))
                weather[p.plane_id], used = await self._weather.fetch(p, day0, day1)
                satellite &= used | {ts for ts in hours if not p.active(ts)}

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
                ts,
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
