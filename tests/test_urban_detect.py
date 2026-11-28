"""urban_detect.py on synthetic cubes shaped like the real FAST D block signal."""
import warnings

import numpy as np
import pandas as pd
import pytest

import urban_detect as ud


def _cube(seed=0):
    rng = np.random.default_rng(seed)
    t = pd.date_range("2022-06-09", "2026-11-10", freq="12D")
    doy = t.day_of_year.values
    season = 0.8 * np.cos(2 * np.pi * (doy - 200) / 365.25)
    vv = -9.0 + season[:, None, None] + rng.normal(0, 0.6, (len(t), 20, 20))
    wet = (t >= "2024-07-20") & (t <= "2024-08-20")
    vv[wet] += 2.0                                         # city-wide wet spell: everything brighter
    site = (t >= "2024-04-01") & (t < "2025-01-01")        # D-block-like: frame up, then closed in
    vv[site, 2:5, 2:5] += 9.0
    vv[t >= "2025-01-01", 2:5, 2:5] += 1.0
    vv[t >= "2024-09-01", 12:15, 12:15] += 7.0             # permanent new building
    vv[50, 8, 8] += 12.0                                    # a truck on one date
    return vv, t


def _run(vv, t):
    valid = np.ones(vv.shape[1:], bool)
    dev = ud.rise_deviation(vv, t, valid)
    first = ud.detect_rises(dev, valid)
    lab, keep = ud.rise_patches(first)
    return dev, first, lab, keep


def test_finds_both_sites_and_nothing_else():
    vv, t = _cube()
    _, first, lab, keep = _run(vv, t)
    assert len(keep) == 2
    hit = first >= 0
    assert hit[2:5, 2:5].all() and hit[12:15, 12:15].all()
    assert not hit[8, 8]                                    # the truck
    hit[2:5, 2:5] = hit[12:15, 12:15] = False
    assert not hit.any()                                    # no city-wide wet-spell alerts


@pytest.mark.filterwarnings("ignore:All-NaN slice:RuntimeWarning")  # first year has no baseline yet
def test_detection_dates_and_patterns():
    vv, t = _cube()
    dev, first, lab, keep = _run(vv, t)
    out = {}
    for i in keep:
        pm = lab == i
        idx = int(np.median(first[pm]))
        peak, tail, persistent = ud.describe_patch(np.nanmedian(dev[:, pm], axis=1), idx)
        out[(pm[3, 3], pm[13, 13])] = (t[idx], peak, persistent)
    d_site, peak_site, pers_site = out[(True, False)]
    d_bld, peak_bld, pers_bld = out[(False, True)]
    assert pd.Timestamp("2024-04-01") <= d_site <= pd.Timestamp("2024-05-15")
    assert pd.Timestamp("2024-09-01") <= d_bld <= pd.Timestamp("2024-10-15")
    assert not pers_site and pers_bld
    assert ud.tier_for(peak_site) == "high" and peak_site > 7


def test_tier_needs_strength_and_duration():
    assert ud.tier_for(6.0, 120) == "high"
    assert ud.tier_for(5.9, 300) == "medium"
    assert ud.tier_for(9.0, 40) == "medium"          # strong but brief: a vehicle, a stack of sheets


def test_days_elevated_counts_the_longest_bright_run():
    t = pd.date_range("2024-01-01", periods=20, freq="12D")
    s = np.array([0, 0, 5, 5, 5, 0, 5, 5, 5, 5, 5, 5, 0, 0, 0, 0, 0, 0, 0, 0], float)
    assert ud.days_elevated(s, 2, t) == 6 * 12        # the 6-scene run, not the first 3


def test_areas_follow_the_cube_pixel_size(tmp_path):
    """build_alerts on a saved 10 m cube: 0.01 ha per pixel, not the 20 m 0.04."""
    import rioxarray  # noqa: F401
    import xarray as xr
    vv, t = _cube()
    ny, nx = vv.shape[1:]
    coords = {"time": t, "y": 3_730_000 - (np.arange(ny) + 0.5) * 10.0, "x": 310_000 + (np.arange(nx) + 0.5) * 10.0}
    ds = xr.Dataset({"VV": (("time", "y", "x"), vv.astype("float32")),
                     "VH": (("time", "y", "x"), (vv - 7).astype("float32"))}, coords=coords).rio.write_crs(32643)
    path = tmp_path / "cube10m.nc"
    ds.to_netcdf(path)
    gdf, meta = ud.build_alerts(path)
    assert meta["area_ha"] == pytest.approx(ny * nx * 0.01)
    assert sorted(gdf.area_ha) == [pytest.approx(0.09), pytest.approx(0.09)]     # two 3 x 3 px sites
