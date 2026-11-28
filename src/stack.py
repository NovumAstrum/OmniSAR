"""
Step 4: Stack preprocessed per-scene GeoTIFFs into a single labeled
time-series cube (date x band x y x x), using xarray/rioxarray.

Why xarray instead of a plain numpy array: you get labeled coordinates
(actual dates, not just array indices), which makes every later step
(rolling baselines, CUSUM, slicing "all scenes in 2024") read like the
question you're actually asking, instead of index arithmetic.

Run standalone (after preprocess.py has populated data/stacked/preprocessed/):
    python src/stack.py

Output: data/stacked/timeseries_cube.nc  (NetCDF, opens directly with xarray)
"""
from pathlib import Path
import re

import numpy as np
import pandas as pd
import xarray as xr
import rioxarray  # noqa: F401  -- registers the .rio accessor on xarray objects

import config


def collect_preprocessed_files(preprocessed_dir):
    """Group preprocessed GeoTIFFs by date, expecting filenames like YYYYMMDD_VV.tif."""
    preprocessed_dir = Path(preprocessed_dir)
    files = sorted(preprocessed_dir.glob("*.tif"))

    by_date = {}
    for f in files:
        m = re.match(r"(\d{8})_(VV|VH)\.tif", f.name)
        if not m:
            continue
        date_str, pol = m.groups()
        by_date.setdefault(date_str, {})[pol] = f

    # Only keep dates where both polarizations are present
    complete = {d: pols for d, pols in by_date.items() if "VV" in pols and "VH" in pols}
    incomplete = set(by_date) - set(complete)
    if incomplete:
        print(f"  WARNING: dropping {len(incomplete)} dates missing VV or VH: {sorted(incomplete)}")

    return complete


def open_cube(path=None, require_crs=True):
    """
    Open the time-series cube WITH its map projection. The CRS is stored in
    a 'spatial_ref' variable that xarray's default decode_coords drops, so a
    plain open_dataset() returns VH/VV with crs=None and the forest-mask
    alignment in change_detect.py fails (found 2026-11-22 on real data).
    Readers that only need the dates (validate, vectorize) pass require_crs=False.
    """
    path = path or (config.STACKED_DIR / "timeseries_cube.nc")
    ds = xr.open_dataset(path, decode_coords="all")
    if require_crs and ("VH" not in ds or ds["VH"].rio.crs is None):
        ds.close()
        raise ValueError(f"{path} has no CRS; rebuild it with stack.py")
    return ds


def build_cube(preprocessed_dir=None, out_path=None,
               description="Sentinel-1 RTC backscatter time series, Margalla Hills AOI"):
    preprocessed_dir = preprocessed_dir or (config.STACKED_DIR / "preprocessed")
    out_path = out_path or (config.STACKED_DIR / "timeseries_cube.nc")

    by_date = collect_preprocessed_files(preprocessed_dir)
    dates = sorted(by_date.keys())

    if not dates:
        raise FileNotFoundError(
            f"No complete VV/VH pairs found in {preprocessed_dir}. Run preprocess.py first."
        )

    print(f"Stacking {len(dates)} dates into a time-series cube...")

    vv_arrays, vh_arrays = [], []
    ref_da = None

    for date_str in dates:
        vv_da = rioxarray.open_rasterio(by_date[date_str]["VV"]).squeeze("band", drop=True)
        vh_da = rioxarray.open_rasterio(by_date[date_str]["VH"]).squeeze("band", drop=True)

        if ref_da is None:
            ref_da = vv_da
        else:
            # Scenes may have very slightly different pixel grids from clipping;
            # reindex onto the first scene's grid so the stack is well-formed.
            vv_da = vv_da.rio.reproject_match(ref_da)
            vh_da = vh_da.rio.reproject_match(ref_da)

        vv_arrays.append(vv_da)
        vh_arrays.append(vh_da)

    time_index = pd.to_datetime(dates, format="%Y%m%d")

    vv_cube = xr.concat(vv_arrays, dim=pd.Index(time_index, name="time"))
    vh_cube = xr.concat(vh_arrays, dim=pd.Index(time_index, name="time"))

    # rioxarray tags each band with scale_factor=1 / add_offset=0. Saved, those make every
    # reader unpack the float32 cube to float64: twice the memory for nothing (the 123-date
    # park cube is 0.55 GB on disk, 1.1 GB in RAM; an all-ICT cube would not fit).
    for cube in (vv_cube, vh_cube):
        for k in ("scale_factor", "add_offset"):
            cube.attrs.pop(k, None)
            cube.encoding.pop(k, None)

    ds = xr.Dataset({"VV": vv_cube, "VH": vh_cube})
    ds = ds.rio.write_crs(ref_da.rio.crs)

    ds.attrs["description"] = description
    ds.attrs["units"] = "dB"
    ds.attrs["preprocessing"] = "HyP3 RTC_GAMMA -> AOI clip -> Lee speckle filter -> linear-to-dB"

    config.STACKED_DIR.mkdir(parents=True, exist_ok=True)
    ds.to_netcdf(out_path)
    print(f"Wrote cube to {out_path}")
    print(f"  dims: {dict(ds.sizes)}")
    print(f"  time range: {time_index.min().date()} to {time_index.max().date()}")

    # Flag revisit gaps bigger than ~2x the nominal cycle -- worth knowing about
    # before change detection, since a big gap weakens confidence in that period.
    gaps = time_index.to_series().diff().dt.days.dropna()
    big_gaps = gaps[gaps > 14]
    if not big_gaps.empty:
        print(f"  NOTE: {len(big_gaps)} revisit gaps > 14 days found (max {big_gaps.max()} days).")
        print("  These weaken change-detection confidence in that period -- see change_detect.py.")

    return ds


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Stack preprocessed dates into a time-series cube.")
    ap.add_argument("--urban", action="store_true",
                    help="urban test area: data/stacked/preprocessed_urban -> data/stacked/urban_cube.nc")
    if ap.parse_args().urban:
        build_cube(config.STACKED_DIR / "preprocessed_urban", config.URBAN_CUBE_PATH,
                   description="Sentinel-1 RTC backscatter time series, urban test area (FAST-NUCES, H-11)")
    else:
        build_cube()
