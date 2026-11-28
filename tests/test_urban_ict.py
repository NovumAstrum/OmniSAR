"""urban_ict.py: tiles with a halo report every site exactly once, as one untiled run would."""
import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import box

import urban_ict as ui
import urban_detect as ud


def test_tile_cores_cover_the_grid_once_and_reads_add_a_clipped_halo():
    wins = ui.tile_windows(70, 45, tile=30, halo=5)
    cover = np.zeros((70, 45), int)
    for (r0, r1, c0, c1), (q0, q1, d0, d1) in wins:
        cover[r0:r1, c0:c1] += 1
        assert (q0, q1, d0, d1) == (max(r0 - 5, 0), min(r1 + 5, 70), max(c0 - 5, 0), min(c1 + 5, 45))
    assert (cover == 1).all() and len(wins) == 3 * 2


def _stack(n=60, seed=1):
    rng = np.random.default_rng(seed)
    t = pd.date_range("2022-06-09", "2026-11-10", freq="12D")
    doy = t.day_of_year.values
    vv = -9.0 + 0.8 * np.cos(2 * np.pi * (doy - 200) / 365.25)[:, None, None] + rng.normal(0, 0.6, (len(t), n, n))
    vv[(t >= "2024-07-20") & (t <= "2024-08-20")] += 2.0          # city-wide wet spell
    vv[t >= "2024-09-01", 26:34, 27:33] += 9.0                     # site across the tile corner at (30, 30)
    vv[t >= "2025-03-01", 44:48, 44:48] += 9.0                     # site inside one tile
    return vv, t


@pytest.fixture
def pre_dir(tmp_path):
    vv, t = _stack()
    n = vv.shape[1]
    for k, d in enumerate(t):
        for pol, arr in (("VV", vv[k]), ("VH", vv[k] - 7)):
            with rasterio.open(tmp_path / f"{d:%Y%m%d}_{pol}.tif", "w", driver="GTiff", height=n, width=n, count=1,
                               dtype="float32", crs="EPSG:32643", transform=from_origin(300_000, 3_740_000, 20, 20),
                               nodata=-30.0) as dst:
                dst.write(arr.astype("float32"), 1)
    return tmp_path, vv, t


def test_a_site_on_a_tile_corner_is_reported_once_and_whole(pre_dir):
    folder, vv, t = pre_dir
    gdf, meta = ui.run(folder, tile=30, halo=8, min_valid_px=100, progress=False)
    assert len(gdf) == 2 and meta["tiles"]["run"] == 4
    corner = gdf.loc[gdf.area_ha.idxmax()]
    assert corner.area_ha == pytest.approx(8 * 6 * 0.04)            # all 48 px, not a tile's share
    found = sorted(pd.Timestamp(d) for d in gdf.detected)
    for got, onset in zip(found, ["2024-09-01", "2025-03-01"]):
        assert pd.Timestamp(onset) <= got <= pd.Timestamp(onset) + pd.Timedelta(days=45)
    assert meta["area_ha"] == pytest.approx(60 * 60 * 0.04)


def test_tiled_run_matches_one_untiled_run_on_the_same_sites(pre_dir):
    folder, vv, t = pre_dir
    tiled, _ = ui.run(folder, tile=30, halo=8, min_valid_px=100, progress=False)
    rows, geoms, _ = ud.alerts_from_vv(vv.astype("float32").astype("float64"), t,
                                       from_origin(300_000, 3_740_000, 20, 20), "EPSG:32643")
    whole = ud.to_layer(rows, geoms, "EPSG:32643")
    assert sorted(tiled.area_ha) == sorted(whole.area_ha)
    assert sorted(tiled.tier) == sorted(whole.tier)


def test_small_tiles_are_skipped_and_counted(pre_dir):
    folder, _, _ = pre_dir
    _, meta = ui.run(folder, tile=30, halo=8, min_valid_px=10_000, progress=False)
    assert meta["tiles"]["run"] == 0 and meta["tiles"]["skipped_small"] == 4
    assert meta["tiles"]["skipped_area_ha"] == pytest.approx(60 * 60 * 0.04) and meta["area_ha"] == 0


def test_dedupe_keeps_the_larger_of_two_overlapping_alerts():
    g = gpd.GeoDataFrame({"alert_id": ["a", "b", "c"], "area_ha": [1.0, 0.5, 0.3]},
                         geometry=[box(0, 0, 100, 100), box(50, 50, 120, 120), box(500, 500, 520, 520)], crs=32643)
    out, n = ui.dedupe(g)
    assert n == 1 and sorted(out.alert_id) == ["a", "c"]


def test_dedupe_chain_keeps_the_far_end_whatever_the_row_order():
    # largest "big" overlaps "mid", "mid" overlaps "small", "big" does not reach "small": only
    # "mid" is a duplicate. Rows in date order (small first) must not change that.
    g = gpd.GeoDataFrame({"alert_id": ["small", "mid", "big", "alone"], "area_ha": [0.2, 0.5, 0.9, 0.3]},
                         geometry=[box(0, 0, 100, 100), box(50, 0, 200, 100), box(150, 0, 400, 100),
                                   box(1000, 0, 1100, 100)], crs=32643)
    for rows in (g, g.iloc[::-1], g.iloc[[1, 3, 0, 2]]):
        out, n = ui.dedupe(rows)
        assert n == 1 and sorted(out.alert_id) == ["alone", "big", "small"]
