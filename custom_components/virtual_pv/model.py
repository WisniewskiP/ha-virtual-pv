"""Pure model functions for Virtual PV (no Home Assistant imports).

Kept free of HA so they can be unit-tested and reused by the history
back-fill with exactly the same maths as the live calculation.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
import math

# NOCT approximation (NOCT = 45 °C):
# Tcell = Tair + G/800 * 25 K
NOCT_RISE_K = 25.0
NOCT_IRRADIANCE = 800.0
NOCT_AIR_TEMPERATURE = 20.0
YEAR_S = 365.25 * 86400.0
STC_IRRADIANCE = 1000.0
STC_TEMPERATURE = 25.0

# Open-Meteo 15-minute values are averages over the PRECEDING 15 minutes.
# For interpolation each value is placed at the middle of its interval.
SAMPLE_SHIFT_S = -7.5 * 60

# Default inverter efficiency: 1.0, because the 14 % PVGIS system losses already
# include the inverter. Users whose plane losses exclude it set e.g. 0.96.
DEFAULT_INVERTER_EFFICIENCY = 1.0


@dataclass(frozen=True)
class DatasheetParams:
    """Datasheet values that a simple plane covers with its losses and the NOCT default."""

    noct: float  # °C, NOCT or NMOT
    inverter_efficiency: float  # European efficiency, fraction; replaces the system's
    first_year_loss: float  # fraction, counts from the start
    annual_loss: float  # fraction per year after the first, needs a start date


@dataclass(frozen=True)
class PlaneParams:
    """One PV plane (array). Azimuth in compass convention (180 = south)."""

    plane_id: str
    name: str
    kwp: float
    tilt: float
    azimuth: float
    losses: float = 0.14  # fraction, 0.14 = 14 %
    temp_coef: float = -0.0037  # 1/K, -0.0037 = -0.37 %/K
    calibration: float = 1.0
    start_ts: float | None = None  # produces from this unix time on; None = always
    datasheet: DatasheetParams | None = None  # None = simple plane

    def active(self, ts: float) -> bool:
        return self.start_ts is None or ts >= self.start_ts


@dataclass
class WeatherSeries:
    """Open-Meteo 15-minute series for one plane, timestamps = interval END (unix s)."""

    times: list[float] = field(default_factory=list)
    gti: list[float | None] = field(default_factory=list)
    temperature: list[float | None] = field(default_factory=list)

    def sample(self, ts: float) -> tuple[float, float] | None:
        """Return (G W/m², T °C) interpolated at unix time ts, or None if not covered."""
        pts = [
            (t + SAMPLE_SHIFT_S, g, tt)
            for t, g, tt in zip(self.times, self.gti, self.temperature)
            if g is not None and tt is not None
        ]
        if not pts:
            return None
        xs = [p[0] for p in pts]
        if ts < xs[0] or ts > xs[-1]:
            return None
        i = bisect_right(xs, ts)
        if i >= len(xs):
            return (float(pts[-1][1]), float(pts[-1][2]))
        x0, g0, t0 = pts[i - 1]
        x1, g1, t1 = pts[i]
        if x1 == x0:
            return (float(g0), float(t0))
        f = (ts - x0) / (x1 - x0)
        return (g0 + f * (g1 - g0), t0 + f * (t1 - t0))


def compass_to_open_meteo_azimuth(azimuth: float) -> float:
    """Compass (0=N, 90=E, 180=S, 270=W) → Open-Meteo (0=S, -90=E, +90=W)."""
    a = (azimuth - 180.0) % 360.0
    if a > 180.0:
        a -= 360.0
    return a


def cell_temperature(t_air: float, g: float, rise_k: float = NOCT_RISE_K) -> float:
    """NOCT approximation."""
    return t_air + g / NOCT_IRRADIANCE * rise_k


def ageing_factor(plane: PlaneParams, ts: float | None) -> float:
    """Remaining share of the module power: first-year loss, then a yearly loss.

    Without a start date the modules stay new: only the first-year loss counts.
    """
    if (d := plane.datasheet) is None:
        return 1.0
    years = 0.0 if ts is None or plane.start_ts is None else (ts - plane.start_ts) / YEAR_S - 1.0
    return max(1.0 - d.first_year_loss - d.annual_loss * max(years, 0.0), 0.0)


def plane_dc_power_w(plane: PlaneParams, g: float, t_air: float, ts: float | None = None) -> float:
    """DC power of one plane in W. ts: unix time, for the ageing of datasheet planes."""
    if g <= 0:
        return 0.0
    rise = NOCT_RISE_K if plane.datasheet is None else plane.datasheet.noct - NOCT_AIR_TEMPERATURE
    tcell = cell_temperature(t_air, g, rise)
    p_kw = (
        plane.calibration
        * plane.kwp
        * g
        / STC_IRRADIANCE
        * (1.0 - plane.losses)
        * (1.0 + plane.temp_coef * (tcell - STC_TEMPERATURE))
    )
    return max(p_kw, 0.0) * 1000.0 * ageing_factor(plane, ts)


def ac_power_w(
    planes: list[PlaneParams],
    plane_w: dict[str, float],
    ac_limit_w: float | None,
    inverter_efficiency: float = DEFAULT_INVERTER_EFFICIENCY,
) -> float:
    """Sum of planes → inverter: min(Σ P_dc · η_inv, AC limit).

    A datasheet plane brings its own inverter efficiency; the system's is for
    the simple planes, whose losses usually include the inverter.
    """
    p = sum(
        plane_w[x.plane_id] * (x.datasheet.inverter_efficiency if x.datasheet else inverter_efficiency)
        for x in planes
    )
    if ac_limit_w is not None and ac_limit_w > 0:
        p = min(p, ac_limit_w)
    return max(p, 0.0)


def house_load_w(
    grid_import_w: float,
    grid_export_w: float = 0.0,
    existing_pv_w: float = 0.0,
    excluded_w: float = 0.0,
    added_w: float = 0.0,
) -> float:
    """Import − export + existing PV − excluded + added, never negative.

    A signed grid sensor (+import/−export) can be passed as grid_import_w with
    grid_export_w = 0.
    """
    return max(grid_import_w - grid_export_w + existing_pv_w - excluded_w + added_w, 0.0)


def export_limit_w(mode: str, limit_kw: float | None, limit_pct: float | None, total_kwp: float) -> float | None:
    """Export limit in W, or None for no limit. Modes: off / kw / percent (of total kWp)."""
    if mode == "kw" and limit_kw is not None:
        return max(float(limit_kw), 0.0) * 1000.0
    if mode == "percent" and limit_pct is not None:
        return max(float(limit_pct), 0.0) / 100.0 * total_kwp * 1000.0
    return None


def export_limit_at(
    limit_w: float | None, is_percent: bool, planes: list[PlaneParams], ts: float
) -> float | None:
    """Export limit at a time: a percentage counts the planes installed by then.

    limit_w is the limit with all planes. Before the first plane starts there is
    no virtual system, so a percentage limits nothing.
    """
    if limit_w is None or not is_percent:
        return limit_w
    total = sum(p.kwp for p in planes)
    active = sum(p.kwp for p in planes if p.active(ts))
    if active == total:
        return limit_w
    return limit_w * active / total if active else None


@dataclass(frozen=True)
class Balance:
    """Virtual grid result in W."""

    net_w: float  # + import, − export
    import_w: float
    export_w: float
    curtailed_w: float


def virtual_balance(
    house_w: float, pv_w: float, export_limit_w: float | None = None
) -> Balance:
    """Virtual grid flows of a house load and a PV power, with an optional export limit."""
    net = house_w - pv_w
    imp = max(net, 0.0)
    surplus = max(-net, 0.0)
    exp = surplus if export_limit_w is None else min(surplus, max(export_limit_w, 0.0))
    return Balance(net_w=net, import_w=imp, export_w=exp, curtailed_w=surplus - exp)


def grid_saved_w(house_w: float, existing_pv_w: float, virtual_import_w: float) -> float:
    """Grid import that the virtual system saves compared to today's PV (existing or none).

    Both sides use the same house load, so excluded and added loads don't count
    as a saving. Negative only if the virtual PV replaces an existing one that
    produces more.
    """
    return max(house_w - max(existing_pv_w, 0.0), 0.0) - virtual_import_w


def energy_kwh(power_w: float, dt_s: float) -> float:
    """Left Riemann step: energy of a constant power over dt."""
    if dt_s <= 0 or not math.isfinite(power_w):
        return 0.0
    return power_w * dt_s / 3_600_000.0


@dataclass(frozen=True)
class HourInput:
    """Mean powers (W) of one hour from the sources' long-term statistics."""

    grid_import_w: float
    grid_export_w: float = 0.0
    existing_pv_w: float = 0.0
    excluded_w: float = 0.0
    added_w: float = 0.0


@dataclass(frozen=True)
class HourResult:
    """One back-filled hour: mean powers (W) and energies (kWh)."""

    pv_w: float
    house_w: float
    grid_w: float
    pv_kwh: float
    import_kwh: float
    export_kwh: float
    curtailed_kwh: float
    saved_kwh: float
    plane_w: dict[str, float] = field(default_factory=dict)  # per plane_id, DC


def hour_result(
    planes: list[PlaneParams],
    weather: dict[str, tuple[float, float]],
    src: HourInput,
    ac_limit_w: float | None,
    inverter_efficiency: float,
    export_limit_w_: float | None,
    keep_existing_pv: bool,
    ts: float | None = None,
) -> HourResult:
    """One hour with constant mean powers, same maths as the live engine.

    weather: plane_id → (mean GTI W/m², temperature °C) of the hour. ts: its start.
    """
    plane_w = {p.plane_id: plane_dc_power_w(p, *weather[p.plane_id], ts) for p in planes}
    pv = ac_power_w(planes, plane_w, ac_limit_w, inverter_efficiency)
    ex_pv = max(src.existing_pv_w, 0.0)
    house = house_load_w(src.grid_import_w, src.grid_export_w, ex_pv, src.excluded_w, src.added_w)
    bal = virtual_balance(house, pv + (ex_pv if keep_existing_pv else 0.0), export_limit_w_)
    hour = 3600.0
    return HourResult(
        pv_w=pv,
        house_w=house,
        grid_w=bal.net_w,
        pv_kwh=energy_kwh(pv, hour),
        import_kwh=energy_kwh(bal.import_w, hour),
        export_kwh=energy_kwh(bal.export_w, hour),
        curtailed_kwh=energy_kwh(bal.curtailed_w, hour),
        saved_kwh=energy_kwh(grid_saved_w(house, ex_pv, bal.import_w), hour),
        plane_w=plane_w,
    )


def spread_lumps(rows: list[tuple[float, float]], step_s: float = 3600.0) -> dict[float, float]:
    """Hourly energy changes {start: kWh}; a change after missing hours is spread over them.

    HA records nothing while it is down, and the first hour afterwards holds the
    whole energy of the outage (meter difference). Spread it evenly,
    so no hour gets an impossible lump.
    rows: sorted (start_ts, change). The first row is not spread (no known start).
    """
    out: dict[float, float] = {}
    prev: float | None = None
    for ts, change in rows:
        n = 1 if prev is None else max(int(round((ts - prev) / step_s)), 1)
        for k in range(n):
            out[ts - k * step_s] = change / n
        prev = ts
    return out
