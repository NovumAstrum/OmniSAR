"""
Hansen GFC comparison (validate.py). No network: Hansen tiles are synthetic.

Pins: correct tile naming (the old code produced 'N40_E070', which 404s),
only judgeable pixels are scored, detections after Hansen's last year are
not counted as false alarms, and pixel/patch metrics are right.
"""
import json

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import rasterio
import xarray as xr
from rasterio.transform import from_origin
from shapely.geometry import box

import config
import validate


# ---------------- tiles and versions ----------------
@pytest.mark.parametrize("lon,lat,name", [
    (-75.0, 35.0, "40N_080W"),   # Hansen's documented example tile
    (72.9, 33.7, "40N_070E"),    # Margalla Hills
    (73.05, 33.65, "40N_070E"),  # FAST-NUCES Islamabad
    (-60.5, -21.0, "20S_070W"),
    (5.0, 0.5, "10N_000E"),
])
def test_tile_names(lon, lat, name):
    assert validate.gfc_tile_name(lon, lat) == name


def test_tiles_for_bounds_handles_straddling():
    assert validate.gfc_tiles_for_bounds(69.5, 33, 70.5, 34) == ["40N_060E", "40N_070E"]
    assert validate.gfc_tiles_for_bounds(72.79, 33.67, 73.07, 33.77) == ["40N_070E"]


def test_url_and_version_helpers():
    url = validate.gfc_url("GFC-2024-v1.12", "40N_080W")
    assert url.endswith("/GFC-2024-v1.12/Hansen_GFC-2024-v1.12_lossyear_40N_080W.tif")
    assert validate.gfc_last_year("GFC-2025-v1.13") == 2025
    assert validate.version_from_filename("x/Hansen_GFC-2025-v1.13_lossyear_40N_070E.tif") == "GFC-2025-v1.13"
    with pytest.raises(ValueError):
        validate.version_from_filename("lossyear.tif")


# ---------------- metrics ----------------
def _grid():
    n = 20
    our_year = np.zeros((n, n), "int16")
    hansen = np.zeros((n, n), "int16")
    judgeable = np.ones((n, n), bool)
    return our_year, hansen, judgeable


def test_exact_agreement():
    ours, han, ok = _grid()
    ours[2:5, 2:5] = 2024
    han[2:5, 2:5] = 24
    r = validate.compare(ours, han, ok, 2024, 2025)
    assert r["pixels"]["true_positive"] == 9
    assert r["pixels"]["precision"] == 1.0 and r["pixels"]["recall"] == 1.0
    assert r["patches"]["patch_precision"] == 1.0 and r["patches"]["patch_recall"] == 1.0


def test_false_alarm_and_miss_are_counted():
    ours, han, ok = _grid()
    ours[2:5, 2:5] = 2024     # matches Hansen
    ours[12:14, 12:14] = 2025  # nothing in Hansen: false alarm patch
    han[2:5, 2:5] = 24
    han[2:4, 15:18] = 25       # missed by us
    r = validate.compare(ours, han, ok, 2024, 2025)
    p, q = r["pixels"], r["patches"]
    assert (p["true_positive"], p["false_positive"], p["false_negative"]) == (9, 4, 6)
    assert p["false_alarm_rate_on_stable_forest"] == pytest.approx(4 / (4 + p["true_negative"]), abs=1e-4)
    assert (q["ours"], q["ours_touching_hansen_loss"]) == (2, 1)
    assert (q["hansen"], q["hansen_detected_by_us"]) == (2, 1)


def test_one_pixel_offset_counts_at_patch_level_with_tolerance():
    ours, han, ok = _grid()
    ours[5:8, 5:8] = 2024
    han[5:8, 8:11] = 24        # adjacent, no pixel overlap (grid/edge effect)
    with_tol = validate.compare(ours, han, ok, 2024, 2025, tolerance_px=1)
    no_tol = validate.compare(ours, han, ok, 2024, 2025, tolerance_px=0)
    assert with_tol["pixels"]["true_positive"] == 0
    assert with_tol["patches"]["patch_precision"] == 1.0
    assert no_tol["patches"]["patch_precision"] == 0.0


def test_detections_after_hansen_coverage_are_not_false_alarms():
    ours, han, ok = _grid()
    ours[2:5, 2:5] = 2026
    r = validate.compare(ours, han, ok, 2024, 2025)
    assert r["pixels"]["false_positive"] == 0
    assert r["not_yet_checkable"]["our_pixels_detected_after_window"] == 9


def test_pixels_without_hansen_data_are_not_judged():
    ours, han, ok = _grid()
    han[:, 10:] = -1            # outside the Hansen tile
    ours[2:5, 12:15] = 2024
    r = validate.compare(ours, han, ok, 2024, 2025)
    assert r["pixels"]["judgeable"] == 200
    assert r["pixels"]["false_positive"] == 0


def test_already_cleared_and_nonforest_pixels_are_excluded():
    ours, han, ok = _grid()
    han[0:5, 0:5] = 15          # cleared in 2015: not forest during our window
    ours[0:5, 0:5] = 2024       # whatever we say there can't be judged
    ok[10:, :] = False          # outside forest mask / AOI
    ours[15:18, 15:18] = 2024   # detection outside judgeable area: ignored
    r = validate.compare(ours, han, ok, 2024, 2025)
    assert r["pixels"]["false_positive"] == 0
    assert r["pixels"]["excluded_cleared_before_window"] == 25
    assert r["pixels"]["judgeable"] == 200 - 25


def test_default_window():
    times = pd.date_range("2023-06-05", "2026-11-01", freq="12D")
    assert validate.default_window(times, 2025, baseline_months=8) == (2024, 2025)
    with pytest.raises(ValueError, match="No overlap"):
        validate.default_window(pd.date_range("2026-01-01", periods=40, freq="12D"), 2025, 8)


# ---------------- reprojection + end-to-end ----------------
UTM = "EPSG:32643"
X0, Y0, RES, N = 300_000.0, 3_740_000.0, 20.0, 50


def _write(path, arr, transform, crs, dtype, nodata=None):
    with rasterio.open(path, "w", driver="GTiff", height=arr.shape[0], width=arr.shape[1], count=1,
                       dtype=dtype, crs=crs, transform=transform, nodata=nodata) as dst:
        dst.write(arr.astype(dtype), 1)


def _hansen_tile(path, utm_box_with_loss, code):
    """A small EPSG:4326 lossyear raster at Hansen's 0.00025 deg pixel size."""
    ll = gpd.GeoSeries([box(X0 - 200, Y0 - N * RES - 200, X0 + N * RES + 200, Y0 + 200)], crs=UTM).to_crs(4326)
    minx, miny, maxx, maxy = ll.total_bounds
    px = 0.00025
    w, h = int(np.ceil((maxx - minx) / px)), int(np.ceil((maxy - miny) / px))
    t = from_origin(minx, maxy, px, px)
    arr = np.zeros((h, w), "uint8")
    lb = gpd.GeoSeries([box(*utm_box_with_loss)], crs=UTM).to_crs(4326).total_bounds
    c0, r1 = ~t @ (lb[0], lb[1])
    c1, r0 = ~t @ (lb[2], lb[3])
    arr[int(r0):int(np.ceil(r1)), int(c0):int(np.ceil(c1))] = code
    _write(path, arr, t, "EPSG:4326", "uint8")


def test_hansen_reprojects_onto_utm_grid(tmp_path):
    loss_box = (X0 + 400, Y0 - 600, X0 + 600, Y0 - 400)  # 200 m square
    _hansen_tile(tmp_path / "h.tif", loss_box, 24)
    out = validate.hansen_on_grid([tmp_path / "h.tif"], (N, N), from_origin(X0, Y0, RES, RES), UTM)
    assert out[25, 25] == 24          # centre of the loss square (x+500, y-500)
    assert out[5, 5] == 0 and out[45, 45] == 0
    assert 70 <= (out == 24).sum() <= 140  # ~100 px of 20 m in 4 ha, edges vary


@pytest.fixture
def pipeline_outputs(tmp_path, monkeypatch):
    vectors, stacked, outputs = tmp_path / "vectors", tmp_path / "stacked", tmp_path / "outputs"
    for d in (vectors, stacked):
        d.mkdir()
    aoi = tmp_path / "aoi.geojson"
    gpd.GeoDataFrame(geometry=[box(X0, Y0 - N * RES, X0 + N * RES, Y0)], crs=UTM).to_crs(4326).to_file(aoi)
    for k, v in {"VECTORS_DIR": vectors, "STACKED_DIR": stacked, "OUTPUTS_DIR": outputs,
                 "AOI_PATH": aoi, "FOREST_MASK_PATH": tmp_path / "forest.tif"}.items():
        monkeypatch.setattr(config, k, v)

    times = pd.date_range("2023-06-05", periods=80, freq="12D")  # to ~2026-01
    xr.Dataset({"VH": (("time", "y", "x"), np.zeros((80, 2, 2)))}, coords={"time": times}) \
        .to_netcdf(stacked / "timeseries_cube.nc")

    t = from_origin(X0, Y0, RES, RES)
    loss = np.full((N, N), -1, "int32")
    idx_2024 = int(np.where(times.year == 2024)[0][5])
    idx_2026 = int(np.where(times.year == 2026)[0][0])
    loss[20:30, 20:30] = idx_2024   # true clearing, matches Hansen
    loss[40:43, 5:8] = idx_2024     # false alarm
    loss[5:8, 40:43] = idx_2026     # after Hansen coverage
    _write(vectors / "loss_raster.tif", loss, t, UTM, "int32", nodata=-1)
    _write(tmp_path / "forest.tif", np.ones((N, N)), t, UTM, "uint8")

    hansen = tmp_path / "Hansen_GFC-2025-v1.13_lossyear_40N_070E.tif"
    _hansen_tile(hansen, (X0 + 400, Y0 - 600, X0 + 600, Y0 - 400), 24)
    return hansen, outputs


def test_end_to_end_writes_json(pipeline_outputs):
    hansen, outputs = pipeline_outputs
    r = validate.run_validation(hansen_paths=[hansen])

    saved = json.loads((outputs / "validation_hansen.json").read_text())
    assert saved == json.loads(json.dumps(r))
    assert r["hansen_version"] == "GFC-2025-v1.13"
    assert r["window"] == [2024, 2025]
    assert r["patches"]["ours"] == 2
    assert r["patches"]["ours_touching_hansen_loss"] == 1
    assert r["patches"]["hansen_detected_by_us"] == r["patches"]["hansen"] == 1
    assert r["not_yet_checkable"]["our_pixels_detected_after_window"] == 9
    assert r["pixels"]["precision"] > 0.8 * 100 / 109  # clearing vs 9 px false alarm, edge effects
    assert r["settings"]["VH_DROP_THRESHOLD_DB"] == config.VH_DROP_THRESHOLD_DB


def test_window_beyond_hansen_coverage_is_refused(pipeline_outputs):
    hansen, _ = pipeline_outputs
    with pytest.raises(ValueError, match="only covers to 2025"):
        validate.run_validation(years=(2024, 2026), hansen_paths=[hansen])


# --- fetch_firms: request planning (no network) ---

def test_firms_plan_uses_sp_then_nrt_without_overlap():
    from datetime import date
    import fetch_firms
    avail = {"VIIRS_SNPP_SP": (date(2012, 1, 20), date(2026, 8, 31)),
             "VIIRS_SNPP_NRT": (date(2026, 9, 1), date(2026, 11, 2)),
             "MODIS_SP": (date(2000, 11, 1), date(2026, 8, 31)),
             "MODIS_NRT": (date(2026, 8, 1), date(2026, 11, 23))}   # overlaps SP by a month
    jobs = fetch_firms.plan_requests(avail, date(2026, 8, 20), date(2026, 9, 15))
    by = {}
    for did, d, n in jobs:
        by.setdefault(did, []).append((d, n))
    assert all(1 <= n <= fetch_firms.MAX_DAYS == 5 for _, _, n in jobs)
    assert max(d for d, _ in by["MODIS_SP"]) <= date(2026, 8, 31)
    assert min(d for d, _ in by["MODIS_NRT"]) == date(2026, 9, 1)       # NRT starts after SP ends
    covered = sum(n for d, n in by["VIIRS_SNPP_SP"]) + sum(n for d, n in by["VIIRS_SNPP_NRT"])
    assert covered == (date(2026, 9, 15) - date(2026, 8, 20)).days + 1   # every day once


def test_firms_key_never_in_errors():
    import fetch_firms
    assert "abc123" not in fetch_firms._redact("GET https://x/api/area/csv/abc123/MODIS_SP failed", "abc123")


class _Resp:
    def __init__(self, status, text):
        self.status_code, self.text = status, text

    def raise_for_status(self):
        import requests
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)


class _Session:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), 0

    def get(self, url, timeout):
        self.calls += 1
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def test_firms_waits_out_the_usage_limit_instead_of_crashing():
    from datetime import date
    import fetch_firms
    s = _Session([_Resp(400, "Exceeding allowed transaction limit."),
                  _Resp(400, "Exceeding allowed transaction limit."),
                  _Resp(200, "latitude,longitude\n33.7,73.0\n")])
    waits = []
    text = fetch_firms.get_window(s, "k", "VIIRS_NOAA21_SP", "a", 5, date(2025, 9, 6), sleep=waits.append)
    assert text.startswith("latitude") and waits == [60, 60] and s.calls == 3


def test_firms_other_400_is_a_real_error():
    from datetime import date
    import fetch_firms
    s = _Session([_Resp(400, "Invalid day range. Expects [1..5].")])
    with pytest.raises(RuntimeError, match="rejected"):
        fetch_firms.get_window(s, "k", "MODIS_SP", "a", 10, date(2024, 5, 1), sleep=lambda _: None)


def test_firms_network_errors_retry_then_give_up():
    from datetime import date
    import requests
    import fetch_firms
    s = _Session([requests.ConnectionError("down")] * 4)
    assert fetch_firms.get_window(s, "k", "MODIS_SP", "a", 5, date(2024, 5, 1), sleep=lambda _: None) is None


def test_validation_judges_the_same_forest_pixels_as_detection(tmp_path):
    """Majority rule on the 10 m mask, as change_detect.align_forest_mask (not nearest)."""
    import rioxarray  # noqa: F401
    import change_detect
    n = 10
    fine = np.zeros((2 * n, 2 * n), "uint8")
    fine[:, :8] = 1                       # columns 0-3 of the 20 m grid: all trees
    fine[0::2, 8] = 1                     # column 4: one of four 10 m cells is a tree -> not forest
    path = tmp_path / "mask10.tif"
    _write(path, fine, from_origin(X0, Y0, RES / 2, RES / 2), UTM, "uint8")
    t = from_origin(X0, Y0, RES, RES)
    got = validate.forest_mask_on_grid(path, (n, n), t, UTM)
    assert got[:, :4].all() and not got[:, 4:].any()
    target = xr.DataArray(np.zeros((n, n), "float32"), dims=("y", "x"),
                          coords={"y": Y0 - (np.arange(n) + 0.5) * RES, "x": X0 + (np.arange(n) + 0.5) * RES}
                          ).rio.write_crs(UTM)
    with rasterio.open(path) as src:
        same = change_detect.align_forest_mask(src.read(1), src.transform, src.crs, target).values > 0
    assert (got == same).all()


def test_firms_recent_windows_are_fetched_again_old_ones_are_not(tmp_path, monkeypatch):
    """Near-real-time hotspots for the last days keep arriving: a window cached too soon after
    its last day must be refreshed on the next run; a settled one must not cost a request."""
    import os
    import time as _time
    from datetime import date, timedelta
    import fetch_firms
    today = date.today()
    monkeypatch.setattr(fetch_firms, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(fetch_firms, "OUT_PATH", tmp_path / "firms.csv")
    monkeypatch.setattr(fetch_firms, "get_key", lambda: "k")
    monkeypatch.setattr(fetch_firms, "availability",
                        lambda key, session: {"VIIRS_SNPP_NRT": (today - timedelta(days=30), today)})
    calls = []

    def fake_get(session, key, did, area, n, d, **kw):
        calls.append(d)
        return "latitude,longitude,acq_date,acq_time,confidence,frp\n33.7,73.0,%s,0800,n,5\n" % d
    monkeypatch.setattr(fetch_firms, "get_window", fake_get)
    old, recent = (today - timedelta(days=30), 5), (today - timedelta(days=1), 1)
    for d, n in (old, recent):
        fetch_firms.fetch(d, d + timedelta(days=n - 1), session=object(), pause_s=0)
    old_file = tmp_path / f"VIIRS_SNPP_NRT_{old[0].isoformat()}_5.csv"
    assert fetch_firms.cache_is_final(old_file, *old)              # written 26 days after its end
    assert not fetch_firms.cache_is_final(tmp_path / f"VIIRS_SNPP_NRT_{recent[0].isoformat()}_1.csv", *recent)
    calls.clear()
    for d, n in (old, recent):
        out = fetch_firms.fetch(d, d + timedelta(days=n - 1), session=object(), pause_s=0)
        assert len(out) == 1
    assert calls == [recent[0]]                                    # only the unsettled window again
    stamp = _time.mktime((today - timedelta(days=40)).timetuple())  # copy written before the window ended
    os.utime(old_file, (stamp, stamp))
    assert not fetch_firms.cache_is_final(old_file, *old)          # a copy from before the window ended
