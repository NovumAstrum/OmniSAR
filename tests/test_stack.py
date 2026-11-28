"""
stack.py round trip: the cube must come back WITH its CRS. A plain
xr.open_dataset() drops it (scipy/NetCDF3 engine stores it in 'spatial_ref'),
which made change_detect.py's forest-mask alignment fail on the first real
cube (2026-11-22). open_cube() is what every reader uses.
"""
import numpy as np
import pytest
import rasterio
import xarray as xr
from rasterio.transform import from_origin

import stack


def _write(folder, date, pol, value):
    with rasterio.open(folder / f"{date}_{pol}.tif", "w", driver="GTiff", height=8, width=10,
                       count=1, dtype="float32", crs="EPSG:32643",
                       transform=from_origin(300000, 3740000, 20, 20), nodata=-30.0) as dst:
        dst.write(np.full((8, 10), value, dtype="float32"), 1)


@pytest.fixture
def cube_path(tmp_path):
    pre = tmp_path / "pre"
    pre.mkdir()
    for i, d in enumerate(["20240105", "20240117", "20240129"]):
        _write(pre, d, "VV", -8.0 - i)
        _write(pre, d, "VH", -14.0 - i)
    out = tmp_path / "cube.nc"
    stack.build_cube(preprocessed_dir=pre, out_path=out)
    return out


def test_open_cube_keeps_crs_and_grid(cube_path):
    with stack.open_cube(cube_path) as ds:
        vh = ds["VH"].isel(time=0)
        assert vh.rio.crs == "EPSG:32643"
        assert tuple(vh.rio.transform())[:6] == (20.0, 0.0, 300000.0, 0.0, -20.0, 3740000.0)
        assert ds.sizes["time"] == 3
        assert float(ds["VH"].isel(time=2).mean()) == pytest.approx(-16.0)


def test_plain_open_dataset_loses_crs(cube_path):
    """Documents why open_cube exists; if this starts passing, the default changed."""
    with xr.open_dataset(cube_path) as ds:
        assert ds["VH"].rio.crs is None


def test_forest_mask_aligns_onto_reopened_cube(cube_path):
    """The step that would have crashed: align a lon/lat mask onto the saved cube."""
    from change_detect import align_forest_mask
    with stack.open_cube(cube_path) as ds:
        target = ds["VH"].isel(time=0)
        lon, lat = 72.84, 33.80
        out = align_forest_mask(np.ones((40, 40)), from_origin(lon, lat, 0.0001, 0.0001),
                                "EPSG:4326", target)
        assert out.shape == target.shape and out.rio.crs == target.rio.crs


def test_cube_reads_back_as_float32_with_its_own_description(tmp_path):
    """rioxarray's scale_factor=1/add_offset=0 tags used to make every reader unpack to float64
    (twice the memory). The description used to say "Margalla" for the urban cube too."""
    pre = tmp_path / "pre"
    pre.mkdir()
    for i, d in enumerate(["20240105", "20240117"]):
        _write(pre, d, "VV", -8.0 - i)
        _write(pre, d, "VH", -14.0 - i)
    out = tmp_path / "urban.nc"
    stack.build_cube(preprocessed_dir=pre, out_path=out, description="urban test area")
    with stack.open_cube(out) as ds:
        assert ds["VV"].dtype == np.float32 and ds["VH"].dtype == np.float32
        assert ds.attrs["description"] == "urban test area"
        assert float(ds["VH"].isel(time=1).mean()) == pytest.approx(-15.0)
