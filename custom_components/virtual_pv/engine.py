"""Live calculation: reads the source sensors, applies the model, integrates energy.

Every 10 s and on every state change of a source; left Riemann sum
with the last valid values; gaps > 5 min or a missing source → no counting.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfPower
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import PowerConverter

from .const import (
    CALC_INTERVAL,
    DOMAIN,
    EXISTING_PV_KEEP,
    EXISTING_PV_REPLACE,
    MAX_GAP_S,
    MAX_GAPS_KEPT,
    SOURCE_MISSING_AFTER,
)
from .coordinator import WeatherCoordinator
from .model import (
    PlaneParams,
    ac_power_w,
    energy_kwh,
    export_limit_at,
    grid_saved_w,
    house_load_w,
    plane_dc_power_w,
    virtual_balance,
)

_LOGGER = logging.getLogger(__name__)

# Energy counters (kWh)
E_PV = "pv_energy"
E_IMPORT = "virtual_grid_import"
E_EXPORT = "virtual_grid_export"
E_CURTAILED = "curtailed_energy"
E_SAVED = "grid_energy_saved"
ENERGY_KEYS = (E_PV, E_IMPORT, E_EXPORT, E_CURTAILED, E_SAVED)
# PV energy per calendar period (kWh, total with last_reset): key "<total key>_<period>"
DAILY = "daily"
WEEKLY = "weekly"
MONTHLY = "monthly"
PERIODS = (DAILY, WEEKLY, MONTHLY)


def plane_energy_key(plane_id: str) -> str:
    """Key of a plane's total energy in VirtualPVEngine.totals."""
    return f"{plane_id}_{E_PV}"


def period_key(total_key: str, period: str) -> str:
    return f"{total_key}_{period}"


def period_start(period: str, now: datetime) -> datetime:
    """Start of the current day / week (Monday) / month in HA's local time zone."""
    day = dt_util.as_local(now).date()
    if period == WEEKLY:
        day -= timedelta(days=day.weekday())
    elif period == MONTHLY:
        day = day.replace(day=1)
    return dt_util.start_of_local_day(day)


@dataclass(frozen=True)
class SystemConfig:
    """Everything the engine needs, resolved from the config entry."""

    grid_import: str
    grid_export: str | None = None
    existing_pv: str | None = None
    existing_pv_mode: str = EXISTING_PV_KEEP
    excluded_loads: tuple[str, ...] = ()
    added_loads: tuple[str, ...] = ()
    ac_limit_w: float | None = None
    inverter_efficiency: float = 1.0
    export_limit_w: float | None = None  # with all planes
    export_limit_is_percent: bool = False

    @property
    def tracked_entities(self) -> list[str]:
        ids = [self.grid_import, self.grid_export, self.existing_pv,
               *self.excluded_loads, *self.added_loads]
        return [e for e in ids if e]


@dataclass
class Snapshot:
    """Result of one calculation (powers in W). None = unavailable."""

    pv_w: float | None = None
    plane_w: dict[str, float] = field(default_factory=dict)
    plane_g: dict[str, float] = field(default_factory=dict)
    house_w: float | None = None
    grid_w: float | None = None
    import_w: float | None = None
    export_w: float | None = None
    curtailed_w: float | None = None
    saved_w: float | None = None
    missing: str | None = None

    @property
    def complete(self) -> bool:
        return None not in (self.pv_w, self.house_w, self.import_w, self.export_w)


def read_value(hass: HomeAssistant, entity_id: str | None) -> tuple[float, str | None] | None:
    """(value, unit) of a numeric entity, None if missing/unavailable/non-numeric."""
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN, ""):
        return None
    try:
        return float(state.state), state.attributes.get("unit_of_measurement")
    except ValueError:
        return None


def read_power_w(hass: HomeAssistant, entity_id: str | None) -> float | None:
    """Power sensor in W. An unconfigured (None) source counts as 0 W."""
    if not entity_id:
        return 0.0
    v = read_value(hass, entity_id)
    if v is None:
        return None
    if v[1] not in PowerConverter.VALID_UNITS:
        return v[0]
    return PowerConverter.convert(v[0], v[1], UnitOfPower.WATT)


class VirtualPVEngine:
    """Owns the live values and the totals of one system."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: WeatherCoordinator,
        planes: list[PlaneParams],
        config: SystemConfig,
    ) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.planes = planes
        self.config = config
        self.snapshot = Snapshot()
        # PV counters that also exist per day/week/month: the system and every plane
        self.pv_keys = (E_PV, *(plane_energy_key(p.plane_id) for p in planes))
        self._period_of = {period_key(k, p): p for k in self.pv_keys for p in PERIODS}
        self.totals: dict[str, float] = dict.fromkeys(
            (*ENERGY_KEYS, *self.pv_keys, *self._period_of), 0.0
        )
        now = dt_util.utcnow()
        self.last_reset: dict[str, datetime] = {p: period_start(p, now) for p in PERIODS}
        # Set by a counter reset; only for a "grid energy saved" that can decrease.
        self.saved_reset: datetime | None = None
        self._restored: set[str] = set()
        self._last_calc: datetime | None = None
        self._listeners: list[Callable[[], None]] = []
        # plane_id → its entities, which know their present entity ids
        self.plane_entities: dict[str, list[Entity]] = {}
        self._unsubs: list[CALLBACK_TYPE] = []
        self.gaps: deque[dict[str, Any]] = deque(maxlen=MAX_GAPS_KEPT)
        # last valid reading per source: (W, time) – bridges short dropouts
        self._last_valid: dict[str, tuple[float, datetime]] = {}
        self._gap_start: datetime | None = None
        # sources that do not exist, and since when
        self._missing_since: dict[str, datetime] = {}

    # ---- lifecycle -------------------------------------------------------

    @callback
    def async_start(self) -> None:
        self._unsubs.append(
            async_track_time_interval(self.hass, self._on_interval, CALC_INTERVAL)
        )
        self._unsubs.append(
            async_track_state_change_event(
                self.hass, self.config.tracked_entities, self._on_source_change
            )
        )
        self._unsubs.append(self.coordinator.async_add_listener(self._on_weather))
        self.async_step(dt_util.utcnow())
        self._notify()

    @callback
    def async_stop(self) -> None:
        while self._unsubs:
            self._unsubs.pop()()
        ir.async_delete_issue(self.hass, DOMAIN, self._missing_issue)

    @callback
    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(cb)
        return lambda: self._listeners.remove(cb)

    @callback
    def restore_total(self, key: str, value: float) -> None:
        """Add the value restored after a restart (once per key)."""
        if key in self._restored:
            return
        self._restored.add(key)
        self.totals[key] += value if key == E_SAVED else max(value, 0.0)

    @callback
    def restore_period(self, key: str, value: float, last_reset: datetime) -> None:
        """Restore a daily/weekly/monthly counter, unless its period has ended meanwhile."""
        period = self._period_of[key]
        if last_reset < period_start(period, dt_util.utcnow()):
            return
        # later than the period start after a reset_counters
        self.last_reset[period] = max(self.last_reset[period], last_reset)
        self.restore_total(key, value)

    @callback
    def reset_counters(self) -> None:
        for key in self.totals:
            self.totals[key] = 0.0
        now = dt_util.utcnow()
        self.last_reset = dict.fromkeys(PERIODS, now)
        if self.config.existing_pv_mode == EXISTING_PV_REPLACE:
            self.saved_reset = now
        self._notify()

    # ---- events ----------------------------------------------------------

    @callback
    def _on_interval(self, now: datetime) -> None:
        self.async_step(dt_util.utcnow())
        self._notify()
        self._check_sources(now)

    @property
    def _missing_issue(self) -> str:
        return f"source_missing_{self.coordinator.config_entry.entry_id}"

    @callback
    def _check_sources(self, now: datetime) -> None:
        """Repairs notice for sources that were renamed or removed; "unavailable" ones still exist."""
        if not self.hass.is_running:
            return
        missing = [e for e in self.config.tracked_entities if self.hass.states.get(e) is None]
        self._missing_since = {e: self._missing_since.get(e, now) for e in missing}
        if gone := sorted(e for e, since in self._missing_since.items() if now - since >= SOURCE_MISSING_AFTER):
            ir.async_create_issue(
                self.hass, DOMAIN, self._missing_issue,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="source_missing",
                translation_placeholders={
                    "name": self.coordinator.config_entry.title, "sensors": ", ".join(f"`{e}`" for e in gone),
                },
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, self._missing_issue)

    @callback
    def _on_source_change(self, event: Event[Any]) -> None:
        # Integrate up to now with the old values; entity states are written on
        # the 10-s interval only (keeps the recorder light with a 2-s meter).
        self.async_step(dt_util.utcnow())

    @callback
    def _on_weather(self) -> None:
        self.async_step(dt_util.utcnow())
        self._notify()

    @callback
    def _notify(self) -> None:
        for cb in list(self._listeners):
            cb()

    # ---- calculation -----------------------------------------------------

    def _source_w(self, entity_id: str | None, now: datetime) -> float | None:
        """Power of a source in W; a dropout keeps the last valid value for up to 5 min."""
        value = read_power_w(self.hass, entity_id)
        if not entity_id:
            return value
        if value is not None:
            self._last_valid[entity_id] = (value, now)
            return value
        last = self._last_valid.get(entity_id)
        if last is not None and (now - last[1]).total_seconds() <= MAX_GAP_S:
            return last[0]
        return None

    def compute(self, now: datetime) -> Snapshot:
        """Current values from the sources and the weather data (no side effects)."""
        cfg = self.config
        snap = Snapshot()
        ts = now.timestamp()

        if not self.planes:
            snap.pv_w = 0.0
        elif self.coordinator.data is not None and self.coordinator.weather_usable(now):
            for p in self.planes:
                series = self.coordinator.data.series.get(p.plane_id)
                sample = series.sample(ts) if series else None
                if not p.active(ts):  # not installed yet
                    snap.plane_w[p.plane_id] = 0.0
                    if sample is not None:
                        snap.plane_g[p.plane_id] = sample[0]
                    continue
                if sample is None:
                    snap.plane_w, snap.plane_g = {}, {}
                    snap.missing = "weather"
                    break
                snap.plane_g[p.plane_id] = sample[0]
                snap.plane_w[p.plane_id] = plane_dc_power_w(p, *sample, ts)
            else:
                snap.pv_w = ac_power_w(self.planes, snap.plane_w, cfg.ac_limit_w, cfg.inverter_efficiency)
        else:
            snap.missing = "weather"

        imp = self._source_w(cfg.grid_import, now)
        exp = self._source_w(cfg.grid_export, now)
        # Small (balcony) inverters go offline at night and report
        # unknown/unavailable: treat as 0 W instead of pausing all counters.
        ex_pv = read_power_w(self.hass, cfg.existing_pv) or 0.0
        excluded = [self._source_w(e, now) for e in cfg.excluded_loads]
        added = [self._source_w(e, now) for e in cfg.added_loads]
        if imp is None or exp is None:
            snap.missing = "grid"
        elif None in excluded or None in added:
            snap.missing = "load"
        else:
            snap.house_w = house_load_w(
                imp, exp, ex_pv, sum(excluded), sum(added)  # type: ignore[arg-type]
            )

        if snap.pv_w is not None and snap.house_w is not None:
            pv_total = snap.pv_w
            if cfg.existing_pv and cfg.existing_pv_mode == EXISTING_PV_KEEP:
                pv_total += max(ex_pv, 0.0)
            limit = export_limit_at(cfg.export_limit_w, cfg.export_limit_is_percent, self.planes, ts)
            bal = virtual_balance(snap.house_w, pv_total, limit)
            snap.grid_w = bal.net_w
            snap.import_w = bal.import_w
            snap.export_w = bal.export_w
            snap.curtailed_w = bal.curtailed_w
            snap.saved_w = grid_saved_w(snap.house_w, ex_pv, bal.import_w)
        return snap

    @callback
    def async_step(self, now: datetime) -> None:
        """Integrate the previous snapshot up to now, then recompute."""
        prev = self.snapshot
        if self._last_calc is not None and prev.complete:
            dt_s = (now - self._last_calc).total_seconds()
            if dt_s > MAX_GAP_S:
                self._record_gap(self._last_calc, now, "no calculation")
            elif dt_s > 0:
                self._integrate(prev, dt_s)
        self._roll_periods(now)
        snap = self.compute(now)
        if not snap.complete and self._gap_start is None:
            self._gap_start = now
            _LOGGER.debug("data_gap started: %s missing, counting paused", snap.missing)
        elif snap.complete and self._gap_start is not None:
            self._record_gap(self._gap_start, now, prev.missing or "source")
            self._gap_start = None
        self.snapshot = snap
        self._last_calc = now if snap.complete else None

    def _roll_periods(self, now: datetime) -> None:
        """Start a new day/week/month; also while counting is paused.

        The step across midnight (≤ 10 s, PV = 0) belongs to the old period.
        """
        for period in PERIODS:
            start = period_start(period, now)
            if start > self.last_reset[period]:
                self.last_reset[period] = start
                for key, p in self._period_of.items():
                    if p == period:
                        self.totals[key] = 0.0

    def _add_pv(self, key: str, kwh: float) -> None:
        self.totals[key] += kwh
        for period in PERIODS:
            self.totals[period_key(key, period)] += kwh

    def _integrate(self, s: Snapshot, dt_s: float) -> None:
        t = self.totals
        self._add_pv(E_PV, energy_kwh(s.pv_w or 0.0, dt_s))
        for plane_id, plane_w in s.plane_w.items():
            self._add_pv(plane_energy_key(plane_id), energy_kwh(plane_w, dt_s))
        t[E_IMPORT] += energy_kwh(s.import_w or 0.0, dt_s)
        t[E_EXPORT] += energy_kwh(s.export_w or 0.0, dt_s)
        t[E_CURTAILED] += energy_kwh(s.curtailed_w or 0.0, dt_s)
        t[E_SAVED] += energy_kwh(s.saved_w or 0.0, dt_s)

    def _record_gap(self, start: datetime, end: datetime, reason: str) -> None:
        gap = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "seconds": round((end - start).total_seconds()),
            "reason": reason,
        }
        self.gaps.append(gap)
        _LOGGER.debug("data_gap: %s", gap)
