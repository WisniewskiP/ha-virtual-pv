"""Model tests: PV per plane (against a separate copy of the formula) and balance."""

import pytest

from custom_components.virtual_pv.model import (
    PlaneParams,
    WeatherSeries,
    ac_power_w,
    compass_to_open_meteo_azimuth,
    energy_kwh,
    house_load_w,
    plane_dc_power_w,
    virtual_balance,
)

PLANE = PlaneParams("p1", "South", kwp=12.0, tilt=35, azimuth=180, calibration=0.95)


def reference_pv_model(g, temp, kwp):
    """The same formula written independently."""
    P = dict(noct_rise=25.0, pv_calib=0.95, pv_loss=0.14, temp_coef=-0.0037)
    tcell = temp + g / 800.0 * P["noct_rise"]
    v = P["pv_calib"] * kwp * g / 1000.0 * (1 - P["pv_loss"]) * (1 + P["temp_coef"] * (tcell - 25))
    return max(v, 0.0)


@pytest.mark.parametrize(
    ("g", "t"), [(0, 5), (50, -3), (200, 2), (500, 10), (800, 20), (1000, 25), (1100, 35)]
)
def test_pv_matches_reference(g, t):
    assert plane_dc_power_w(PLANE, g, t) == pytest.approx(
        reference_pv_model(g, t, 12.0) * 1000.0, rel=1e-12
    )


def test_pv_stc_value():
    plane = PlaneParams("p", "x", kwp=10, tilt=0, azimuth=180, losses=0.0, temp_coef=0.0)
    assert plane_dc_power_w(plane, 1000, 25) == pytest.approx(10_000)


def test_pv_never_negative():
    assert plane_dc_power_w(PLANE, -5, 10) == 0.0


@pytest.mark.parametrize(("compass", "om"), [(180, 0), (90, -90), (270, 90), (0, 180), (135, -45), (225, 45)])
def test_azimuth_conversion(compass, om):
    assert compass_to_open_meteo_azimuth(compass) == pytest.approx(om)


def test_ac_limit_clips():
    assert ac_power_w([6000, 7000], 10_000) == 10_000
    assert ac_power_w([6000, 3000], 10_000) == 9_000
    assert ac_power_w([6000], None) == 6000


def test_series_interpolation_shift():
    # value at 1000 s covers (100, 1000]; it is placed at 1000 - 450 = 550
    s = WeatherSeries(times=[1000, 1900], gti=[100, 200], temperature=[0, 10])
    assert s.sample(550) == pytest.approx((100, 0))
    assert s.sample(1450) == pytest.approx((200, 10))
    assert s.sample(1000) == pytest.approx((150, 5))
    assert s.sample(500) is None
    assert s.sample(1500) is None


def test_series_skips_none():
    s = WeatherSeries(times=[1000, 1900, 2800], gti=[100, None, 300], temperature=[0, 1, 2])
    assert s.sample(1450)[0] == pytest.approx(200)


def test_house_load():
    assert house_load_w(1200) == 1200
    assert house_load_w(1200, 0, 300) == 1500
    assert house_load_w(0, 400, 300) == 0  # never negative
    assert house_load_w(-200, 0, 500) == 300  # signed meter


def test_balance_import_and_export():
    b = virtual_balance(1500, 400)
    assert (b.import_w, b.export_w, b.curtailed_w) == (1100, 0, 0)
    b = virtual_balance(500, 3000)
    assert (b.import_w, b.export_w, b.net_w) == (0, 2500, -2500)


def test_balance_export_limit():
    b = virtual_balance(500, 12_000, export_limit_w=9600)
    assert b.export_w == 9600
    assert b.curtailed_w == pytest.approx(1900)


def test_balance_pv_zero_equals_real_import():
    # with PV = 0 the virtual import equals the real import
    for load in (0, 250, 7000):
        assert virtual_balance(house_load_w(load), 0).import_w == load


def test_energy_step():
    assert energy_kwh(3600, 1000) == pytest.approx(1.0)
    assert energy_kwh(1000, 0) == 0
    assert energy_kwh(float("nan"), 10) == 0


def test_inverter_efficiency():
    assert ac_power_w([5000, 5000], None, 0.96) == pytest.approx(9600)
    # efficiency applies before the AC limit
    assert ac_power_w([6000, 6000], 11_000, 0.96) == pytest.approx(11_000)
    assert ac_power_w([6000, 5000], 11_000, 0.96) == pytest.approx(10_560)
    assert ac_power_w([5000], None) == 5000  # default 1.0


def test_house_load_with_loads():
    assert house_load_w(3000, 0, 200, excluded_w=2500, added_w=700) == 1400
    assert house_load_w(1000, 0, 0, excluded_w=2500) == 0  # wallbox reading lags the meter


def test_export_limit_modes():
    from custom_components.virtual_pv.model import export_limit_w

    assert export_limit_w("off", 5, 60, 16) is None
    assert export_limit_w("kw", 5, None, 16) == 5000
    assert export_limit_w("percent", None, 60, 16) == pytest.approx(9600)
    assert export_limit_w("kw", None, None, 16) is None


# ---- history back-fill --------------------------------------------

from custom_components.virtual_pv.model import HourInput, hour_result, spread_lumps  # noqa: E402


def test_hour_result_matches_live_maths() -> None:
    """One hour with constant powers = the live functions integrated over 3600 s."""
    plane = PlaneParams("a", "South", 12, 35, 180, 0.14, -0.0037, 0.95)
    src = HourInput(grid_import_w=1500, existing_pv_w=400, excluded_w=300, added_w=100)
    r = hour_result([plane], {"a": (700.0, 18.0)}, src, 25000, 0.97, 9600, keep_existing_pv=True)
    pv = ac_power_w([plane_dc_power_w(plane, 700.0, 18.0)], 25000, 0.97)
    house = house_load_w(1500, 0, 400, 300, 100)
    bal = virtual_balance(house, pv + 400, 9600)
    assert r.pv_w == pytest.approx(pv) and r.house_w == pytest.approx(house)
    assert r.pv_kwh == pytest.approx(energy_kwh(pv, 3600))
    assert r.import_kwh == pytest.approx(energy_kwh(bal.import_w, 3600)) == 0.0
    assert r.export_kwh == pytest.approx(energy_kwh(bal.export_w, 3600))
    assert r.curtailed_kwh == pytest.approx(energy_kwh(bal.curtailed_w, 3600))
    # today: 1500 − 300 + 100 W from the grid; with the virtual PV: nothing
    assert r.saved_kwh == pytest.approx(1.3)


def test_hour_result_replace_mode() -> None:
    plane = PlaneParams("a", "S", 1, 30, 180)
    r = hour_result([plane], {"a": (0.0, 5.0)}, HourInput(grid_import_w=200, existing_pv_w=300),
                    None, 1.0, None, keep_existing_pv=False)
    # night: house = 200 + 300 (existing PV replaced), all imported
    assert r.pv_kwh == 0 and r.import_kwh == pytest.approx(0.5)
    assert r.saved_kwh == pytest.approx(-0.3)  # the replaced PV produced more


def test_hour_result_without_planes() -> None:
    r = hour_result([], {}, HourInput(grid_import_w=1000), None, 1.0, None, True)
    assert r.pv_w == 0 and r.import_kwh == pytest.approx(1.0)


def test_spread_lumps_spreads_outage() -> None:
    h = 3600.0
    rows = [(0.0, 0.5), (h, 0.6), (4 * h, 4.0), (5 * h, 0.7)]
    out = spread_lumps(rows)
    assert out[0.0] == 0.5 and out[h] == 0.6
    assert out[2 * h] == out[3 * h] == out[4 * h] == pytest.approx(4.0 / 3)
    assert out[5 * h] == 0.7


def test_export_limit_follows_installed_planes() -> None:
    from custom_components.virtual_pv.model import export_limit_at

    planes = [PlaneParams("a", "A", 10, 30, 180, start_ts=100.0), PlaneParams("b", "B", 6, 30, 180, start_ts=200.0)]
    assert export_limit_at(9600, True, planes, 250) == 9600
    assert export_limit_at(9600, True, planes, 200) == 9600  # starts exactly then
    assert export_limit_at(9600, True, planes, 199) == pytest.approx(6000)
    assert export_limit_at(9600, True, planes, 50) is None  # no virtual system yet
    assert export_limit_at(5000, False, planes, 50) == 5000  # a fixed kW limit stays
    assert export_limit_at(None, True, planes, 250) is None
