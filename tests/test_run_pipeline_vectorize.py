"""
Fix 4 (repo issue: run_pipeline.py ran vectorize.py via subprocess with
cwd="src", which fails when the pipeline is started from inside src/).

The vectorize step is now a plain function call that uses config's absolute
paths. This test runs the real step on a tiny synthetic loss raster, from the
project root and from inside src/.
"""
import os

import numpy as np
import pandas as pd
import pytest
import rasterio
import xarray as xr
from rasterio.transform import from_origin

import config
import run_pipeline

SRC_DIR = config.PROJECT_ROOT / "src"


@pytest.fixture
def synthetic_outputs(tmp_path, monkeypatch):
    vectors, stacked = tmp_path / "vectors", tmp_path / "stacked"
    vectors.mkdir()
    stacked.mkdir()
    forest_path = tmp_path / "forest.tif"
    monkeypatch.setattr(config, "VECTORS_DIR", vectors)
    monkeypatch.setattr(config, "STACKED_DIR", stacked)
    monkeypatch.setattr(config, "FOREST_MASK_PATH", forest_path)

    times = pd.date_range("2024-01-01", periods=4, freq="12D")
    xr.Dataset({"VH": (("time", "y", "x"), np.zeros((4, 2, 2)))},
               coords={"time": times}).to_netcdf(stacked / "timeseries_cube.nc")

    profile = dict(driver="GTiff", height=20, width=20, count=1, crs="EPSG:32643",
                   transform=from_origin(300_000, 3_740_000, 20, 20))
    loss = np.full((20, 20), -1, dtype="int32")
    loss[5:10, 5:10] = 2  # one 5x5 px (1 ha) clearing, detected at time index 2
    with rasterio.open(vectors / "loss_raster.tif", "w", dtype="int32", nodata=-1, **profile) as dst:
        dst.write(loss, 1)
    with rasterio.open(forest_path, "w", dtype="uint8", **profile) as dst:
        dst.write(np.ones((20, 20), dtype="uint8"), 1)
    return vectors, times


@pytest.mark.parametrize("cwd", [config.PROJECT_ROOT, SRC_DIR], ids=["from_root", "from_src"])
def test_vectorize_step_runs_from_any_cwd(synthetic_outputs, cwd, monkeypatch):
    vectors, times = synthetic_outputs
    monkeypatch.chdir(cwd)

    run_pipeline.run_step("vectorize")

    import geopandas as gpd
    polys = gpd.read_file(vectors / "loss_polygons.geojson")
    assert len(polys) == 1
    assert str(polys.loc[0, "date_detected"])[:10] == times[2].date().isoformat()
    assert polys.loc[0, "area_ha"] == pytest.approx(1.0, rel=0.05)
    assert (vectors / "loss_outlines.geojson").exists()
    assert (vectors / "forest_extent.geojson").exists()


def test_pipeline_no_longer_shells_out_with_relative_cwd():
    src = (SRC_DIR / "run_pipeline.py").read_text()
    assert 'cwd="src"' not in src


def test_forest_extent_handles_mask_on_a_different_grid(tmp_path):
    """Real data: mask on WorldCover's 10 m EPSG:4326 grid, loss raster on the 20 m UTM grid."""
    import numpy as np
    import rasterio
    from rasterio.transform import from_origin
    import vectorize

    loss_p, mask_p = tmp_path / "loss.tif", tmp_path / "mask.tif"
    loss = np.full((50, 50), -1, dtype="int32")
    loss[10:15, 10:15] = 3                                    # one detected patch
    with rasterio.open(loss_p, "w", driver="GTiff", height=50, width=50, count=1, dtype="int32",
                       crs="EPSG:32643", transform=from_origin(300000, 3740000, 20, 20), nodata=-1) as d:
        d.write(loss, 1)
    with rasterio.open(mask_p, "w", driver="GTiff", height=200, width=200, count=1, dtype="uint8",
                       crs="EPSG:4326", transform=from_origin(72.83, 33.79, 0.0001, 0.0001), nodata=0) as d:
        d.write(np.ones((200, 200), dtype="uint8"), 1)       # all forest, covers the loss grid

    gdf = vectorize.build_forest_extent(mask_p, loss_p)
    assert len(gdf) >= 1 and gdf.crs.to_epsg() == 32643
    area = gdf.geometry.area.sum()
    assert area < 50 * 50 * 400 and area > (50 * 50 - 25) * 400 * 0.9   # forest minus the 5x5 hole
