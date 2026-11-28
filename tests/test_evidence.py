"""Evidence for the alert panel on synthetic arrays: radar series, winters, chips."""
import io

import numpy as np
import pandas as pd
import pytest
from rasterio.transform import from_origin
from shapely.geometry import box

import evidence


# ----------------------------------------------------------------------------- winters
@pytest.mark.parametrize("day, winter", [("2024-11-15", 2024), ("2025-01-10", 2024), ("2025-06-30", 2024),
                                         ("2025-07-01", 2025)])
def test_winter_of(day, winter):
    assert evidence.winter_of(day) == winter


def test_forest_winters_are_the_pair_the_alert_compares():
    scenes = {2023: [("2023-12-01", {})], 2024: [("2024-12-01", {})]}
    assert evidence.winters_for("forest", "2024-12-01", "2023-12-01", scenes) == (2023, 2024)
    assert evidence.winters_for("forest", "2025-12-01", "2024-12-01", scenes) == (2024, None)


def test_construction_winters_are_before_detection_and_the_latest_after():
    scenes = {y: [(f"{y}-11-20", {}), (f"{y}-12-10", {})] for y in (2022, 2023, 2024, 2025)}
    assert evidence.winters_for("construction", "2024-05-29", None, scenes) == (2023, 2025)
    assert evidence.winters_for("construction", "2025-11-01", None, scenes) == (2024, None)


# ----------------------------------------------------------------------------- grid windows
TR = from_origin(0, 100, 1, 1)               # 100 x 100 px of 1 m


def test_window_adds_halo_and_clips():
    assert evidence._window(box(10, 80, 20, 90), TR, (100, 100), 5) == (5, 26, 5, 26)
    assert evidence._window(box(1, 1, 3, 3), TR, (100, 100), 50) == (47, 100, 0, 54)


def test_window_outside_the_grid():
    with pytest.raises(ValueError, match="outside"):
        evidence._window(box(200, 50, 210, 60), TR, (100, 100), 0)


def test_patch_smaller_than_a_pixel_still_has_one():
    m = evidence._patch(box(10.1, 80.1, 10.3, 80.3), TR, (100, 100))
    assert m.sum() == 1 and m[19, 10]


# ----------------------------------------------------------------------------- radar series
def _series_case():
    times = pd.date_range("2021-01-01", "2025-12-31", freq="12D")
    t = np.arange(len(times))
    season = 1.5 * np.sin(2 * np.pi * times.day_of_year.values / 365.25)
    rng = np.random.default_rng(1)
    arr = (-12 + season[:, None, None] + rng.normal(0, 0.2, (len(times), 10, 10))).astype("float32")
    weather = int(np.searchsorted(times, pd.Timestamp("2024-08-01")))
    arr[weather] += 2.0                                       # the whole area brightens on one date
    patch = np.zeros((10, 10), bool)
    patch[:2, :2] = True
    drop = times >= pd.Timestamp("2025-03-01")
    arr[np.ix_(drop, [0, 1], [0, 1])] -= 3.0                  # clearing in the patch
    ref = ~patch
    ref[:3, :3] = False                                       # a gap around the patch, as radar_series makes
    return times, arr, patch, ref, weather, drop, t


def test_series_removes_area_wide_shift_and_keeps_the_local_drop():
    times, arr, patch, ref, weather, drop, _ = _series_case()
    s = evidence.series_from_arrays({"VH": arr}, times, patch, ref)["VH"]
    dev = np.array([np.nan if v is None else v for v in s["deviation_db"]])
    assert set(s) == {"value_db", "baseline_db", "deviation_db"} and len(dev) == len(times)
    assert s["baseline_db"][0] is None                        # the first year has no earlier years
    assert abs(dev[weather]) < 0.5                            # +2 dB weather date removed
    assert s["value_db"][weather] > s["baseline_db"][weather] + 1.5        # but the value shows it
    assert -3.6 < np.nanmedian(dev[drop]) < -2.4
    assert abs(np.nanmedian(dev[~drop & np.isfinite(dev)])) < 0.3


def test_series_without_reference_pixels_skips_the_shift():
    times, arr, patch, _, weather, _, _ = _series_case()
    s = evidence.series_from_arrays({"VV": arr}, times, patch, np.zeros_like(patch))["VV"]
    assert s["deviation_db"][weather] > 1.5


# ----------------------------------------------------------------------------- Sentinel-2 chips
def _scene(value, scl):
    a = np.full((8, 8), value, "uint16")
    return {"red": a, "nir": a * 2, "swir22": a, "scl": np.full((8, 8), scl, "uint8")}


def test_composite_ignores_cloudy_scenes():
    comp = evidence.composite([("2024-12-01", _scene(1000, 4)), ("2024-12-06", _scene(3000, 9))])
    assert float(comp["red"][0, 0]) == 1000 and float(comp["nir"][0, 0]) == 2000


@pytest.mark.parametrize("kind, index_name", [("false_colour", "nbr"), ("index", "nbr"), ("index", "ndvi")])
def test_render_is_a_png_with_the_outline(kind, index_name):
    from PIL import Image
    comp = evidence.composite([("2024-12-01", _scene(1000, 4))])
    comp["red"][0, 0] = np.nan                                 # no data -> grey
    mask = np.zeros((8, 8), bool)
    mask[3:6, 3:6] = True
    img = Image.open(io.BytesIO(evidence.render(comp, kind, index_name, mask, up=4)))
    a = np.asarray(img.convert("RGB"))
    assert img.format == "PNG" and img.size == (32, 32)
    assert tuple(a[12, 12]) == (255, 255, 255)                # outline edge
    if kind == "false_colour":
        assert tuple(a[0, 0]) == (200, 200, 200)
