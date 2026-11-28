"""
Fix 2 (repo issue: preprocess.py same-date outputs overwrote each other).

When the AOI straddles two Sentinel-1 frames, both frames have the same
acquisition date. The old code wrote each to {date}_{pol}.tif in turn, so
only the last frame survived and the other part of the AOI went missing for
that date. Now same-pass frames are mosaicked into one output, and two
different passes on one date are refused.
"""
from pathlib import Path

import geopandas as gpd
import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import box

import preprocess

CRS = "EPSG:32643"  # UTM 43N, covers Islamabad
RES = 20.0
X0, Y0 = 300_000.0, 3_740_000.0


def _write_frame(folder, stamp, top_y, rows, value, cols=60):
    folder.mkdir(parents=True, exist_ok=True)
    for pol in ("VV", "VH"):
        path = folder / f"S1A_IW_{stamp}_DVP_RTC20_G_gpuned_ABCD_{pol}.tif"
        with rasterio.open(
            path, "w", driver="GTiff", height=rows, width=cols, count=1,
            dtype="float32", crs=CRS, transform=from_origin(X0, top_y, RES, RES), nodata=0,
        ) as dst:
            dst.write(np.full((rows, cols), value, dtype="float32"), 1)


def _aoi_4326(xmin, ymin, xmax, ymax):
    return gpd.GeoSeries([box(xmin, ymin, xmax, ymax)], crs=CRS).to_crs("EPSG:4326").iloc[0]


@pytest.fixture
def two_frames_same_pass(tmp_path):
    raw = tmp_path / "raw"
    # North frame (power 0.1 = -10 dB) and south frame (0.2 = -6.99 dB),
    # 25 s apart in the same pass, overlapping by 200 m.
    _write_frame(raw / "north", "20240105T011200", Y0, rows=50, value=0.1)
    _write_frame(raw / "south", "20240105T011225", Y0 - 800, rows=50, value=0.2)
    aoi = _aoi_4326(X0 + 100, Y0 - 1700, X0 + 1100, Y0 - 100)
    return raw, aoi, tmp_path / "out"


def test_two_frames_one_date_give_one_output_with_both_frames(two_frames_same_pass):
    raw, aoi, out = two_frames_same_pass
    result = preprocess.preprocess_all(raw, aoi, out, progress=False)

    assert list(result) == ["20240105"]
    assert sorted(p.name for p in out.glob("*.tif")) == ["20240105_VH.tif", "20240105_VV.tif"]

    with rasterio.open(out / "20240105_VV.tif") as src:
        db = src.read(1)
        north_row, _ = src.index(X0 + 600, Y0 - 300)   # only the north frame covers this
        south_row, _ = src.index(X0 + 600, Y0 - 1400)  # only the south frame covers this
        col = src.index(X0 + 600, Y0 - 300)[1]

    # Both halves of the AOI are present -- nothing was overwritten.
    assert db[north_row, col] == pytest.approx(-10.0, abs=0.05)
    assert db[south_row, col] == pytest.approx(10 * np.log10(0.2), abs=0.05)


def test_different_dates_stay_separate(tmp_path):
    raw = tmp_path / "raw"
    _write_frame(raw / "a", "20240105T011200", Y0, rows=50, value=0.1)
    _write_frame(raw / "b", "20240117T011200", Y0, rows=50, value=0.1)
    aoi = _aoi_4326(X0 + 100, Y0 - 900, X0 + 1100, Y0 - 100)
    result = preprocess.preprocess_all(raw, aoi, tmp_path / "out", progress=False)
    assert list(result) == ["20240105", "20240117"]


def test_two_passes_on_one_date_are_refused(tmp_path):
    raw = tmp_path / "raw"
    # Descending (01:12 UTC) and ascending (13:05 UTC) on the same day.
    _write_frame(raw / "desc", "20240105T011200", Y0, rows=50, value=0.1)
    _write_frame(raw / "asc", "20240105T130500", Y0, rows=50, value=0.1)
    aoi = _aoi_4326(X0 + 100, Y0 - 900, X0 + 1100, Y0 - 100)
    with pytest.raises(ValueError, match="more than one satellite pass"):
        preprocess.preprocess_all(raw, aoi, tmp_path / "out", progress=False)


def test_group_scenes_by_date_unit():
    from datetime import datetime
    scenes = [
        {"scene_id": "n", "date": "20240105", "acq_time": datetime(2024, 1, 5, 1, 12, 0)},
        {"scene_id": "s", "date": "20240105", "acq_time": datetime(2024, 1, 5, 1, 12, 25)},
        {"scene_id": "x", "date": "20240117", "acq_time": datetime(2024, 1, 17, 1, 12, 0)},
    ]
    groups = preprocess.group_scenes_by_date(scenes)
    assert {d: [s["scene_id"] for s in g] for d, g in groups.items()} == {
        "20240105": ["n", "s"], "20240117": ["x"],
    }


def test_resumed_run_skips_finished_dates_but_redoes_changed_settings(two_frames_same_pass, monkeypatch):
    import config
    raw, aoi, out = two_frames_same_pass
    preprocess.preprocess_all(raw, aoi, out, progress=False, skip_existing=True, aoi_label="t")
    vv = out / "20240105_VV.tif"
    stamp = vv.stat().st_mtime_ns
    with rasterio.open(vv) as src:
        assert src.tags()["omnisar_lee_window"] == str(config.SPECKLE_FILTER_SIZE)
    preprocess.preprocess_all(raw, aoi, out, progress=False, skip_existing=True, aoi_label="t")
    assert vv.stat().st_mtime_ns == stamp                               # same settings: skipped
    monkeypatch.setattr(config, "SPECKLE_FILTER_SIZE", 3)               # the open 3x3 vs 5x5 test
    preprocess.preprocess_all(raw, aoi, out, progress=False, skip_existing=True, aoi_label="t")
    with rasterio.open(vv) as src:
        assert src.tags()["omnisar_lee_window"] == "3"                  # redone, not silently kept
    assert not list(out.glob("*.part.tif"))
