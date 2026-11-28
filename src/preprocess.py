"""
Step 3: Preprocess downloaded HyP3 RTC products.

HyP3's RTC_GAMMA output is already radiometrically calibrated and terrain
corrected (that's the whole point of using HyP3), but it still needs:

  1. Clipping precisely to our AOI (HyP3 outputs cover the full scene extent)
  2. Conversion from linear power to dB (easier to work with, matches most
     SAR literature conventions)
  3. Speckle filtering (Lee filter) -- RTC correction does NOT remove
     speckle, which is inherent radar noise from coherent backscatter.
     Comparing raw speckled pixels over time would swamp real signal.

Run standalone (after submit_hyp3.py has populated data/raw_rtc/):
    python src/preprocess.py

Output: one clipped, filtered, dB-scale GeoTIFF per band per scene, written
to data/stacked/ (still individual files at this stage -- stack.py combines
them into a time-series cube).
"""
import os
from pathlib import Path

import numpy as np
import rasterio
from rasterio.mask import mask
from rasterio.warp import calculate_default_transform, reproject, Resampling
from scipy.ndimage import uniform_filter
from tqdm import tqdm

import config


def lee_filter(img, window_size=5, valid_mask=None):
    """
    Classic Lee speckle filter, mask-aware.

    SAR speckle is multiplicative noise, so a naive mean/gaussian blur biases
    edges and destroys real structure. The Lee filter adapts to local
    variance: strong smoothing in homogeneous areas, minimal smoothing near
    edges/structure -- which is exactly what you want before comparing
    forest vs. non-forest boundaries over time.

    Invalid pixels (NaN, or False in valid_mask: outside the AOI, no-data,
    radar shadow) are left out of every local statistic instead of being
    counted as zero power. Counting them as zero pulled pixels near the AOI
    border and around no-data holes down by several dB -- a fake backscatter
    drop of exactly the kind change detection reads as clearing. Local
    means/variances are computed by normalized convolution over valid
    pixels only; invalid pixels come back as NaN.
    """
    img = np.asarray(img, dtype="float64")
    valid = np.isfinite(img)
    if valid_mask is not None:
        valid &= np.asarray(valid_mask, dtype=bool)

    if not valid.any():
        return np.full(img.shape, np.nan)

    x = np.where(valid, img, 0.0)
    w = valid.astype("float64")

    w_mean = uniform_filter(w, size=window_size)
    # Every valid pixel has itself in its window, so w_mean > 0 there; the
    # division is only undefined on invalid pixels, which become NaN anyway.
    with np.errstate(divide="ignore", invalid="ignore"):
        img_mean = uniform_filter(x, size=window_size) / w_mean
        img_sqr_mean = uniform_filter(x ** 2, size=window_size) / w_mean
        img_variance = np.maximum(img_sqr_mean - img_mean ** 2, 0.0)

        overall_variance = np.var(img[valid])

        # Avoid divide-by-zero in perfectly flat patches
        weights = img_variance / (img_variance + overall_variance + 1e-10)
        out = img_mean + weights * (x - img_mean)
    return np.where(valid, out, np.nan)


def linear_to_db(arr, floor_db=None):
    """Convert linear power backscatter to dB, flooring absurd low values (no-data/shadow)."""
    floor_db = floor_db if floor_db is not None else config.DB_FLOOR
    with np.errstate(divide="ignore", invalid="ignore"):
        db = 10 * np.log10(np.where(arr > 0, arr, np.nan))
    db = np.nan_to_num(db, nan=floor_db, neginf=floor_db, posinf=0.0)
    db = np.clip(db, floor_db, None)
    return db


def clip_to_aoi(src, aoi_geom_4326):
    """Clip an open rasterio dataset to the AOI, reprojecting the AOI geometry
    to the raster's CRS first (HyP3 RTC output is typically UTM, AOI is stored
    in EPSG:4326)."""
    import geopandas as gpd

    aoi_gdf = gpd.GeoDataFrame(geometry=[aoi_geom_4326], crs="EPSG:4326")
    aoi_proj = aoi_gdf.to_crs(src.crs)

    out_image, out_transform = mask(src, aoi_proj.geometry, crop=True, filled=True, nodata=np.nan)
    return out_image[0], out_transform  # single band


def find_rtc_band_files(raw_rtc_dir):
    """
    HyP3 RTC_GAMMA products unzip to a folder per scene containing files like
    ..._VV.tif and ..._VH.tif. This walks the raw_rtc dir and pairs them up.
    Returns list of dicts: {scene_id, date, acq_time, vv_path, vh_path}
    """
    import re
    from datetime import datetime

    raw_rtc_dir = Path(raw_rtc_dir)
    vv_files = sorted(raw_rtc_dir.rglob("*_VV.tif"))

    scenes = []
    for vv_path in vv_files:
        vh_path = Path(str(vv_path).replace("_VV.tif", "_VH.tif"))
        if not vh_path.exists():
            print(f"  WARNING: no matching VH file for {vv_path.name}, skipping")
            continue

        # HyP3 RTC filenames embed the acquisition start time, e.g.
        # S1A_IW_20230615T011234_DVP_RTC20_...  -- extract date and time.
        m = re.search(r"(\d{8})T(\d{6})", vv_path.name)
        if not m:
            print(f"  WARNING: no acquisition time in {vv_path.name}, skipping")
            continue

        scenes.append({
            "scene_id": vv_path.parent.name,
            "date": m.group(1),
            "acq_time": datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S"),
            "vv_path": vv_path,
            "vh_path": vh_path,
        })

    scenes.sort(key=lambda s: (s["date"], s["acq_time"]))
    return scenes


# Consecutive frames of one Sentinel-1 pass are seconds apart. An ascending
# and a descending pass over the same place on the same UTC day are ~12 h
# apart. Anything beyond this gap within one date is a second pass.
MAX_SAME_PASS_GAP_S = 600


def group_scenes_by_date(scenes, max_pass_gap_s=MAX_SAME_PASS_GAP_S):
    """
    Group frames by acquisition date so each date is written exactly once.

    Several frames on one date (the AOI straddles a frame boundary) are
    mosaicked, not written one after the other to the same {date}_{pol}.tif
    (which silently kept only the last frame). Frames on one date from two
    different passes are refused: that means mixed tracks, which cause false
    alarms on slopes (see tracks.py).
    """
    groups = {}
    for s in scenes:
        groups.setdefault(s["date"], []).append(s)

    for date, group in groups.items():
        times = sorted(s["acq_time"] for s in group)
        span = (times[-1] - times[0]).total_seconds()
        if span > max_pass_gap_s:
            raise ValueError(
                f"{date}: frames span {span / 3600:.1f} h, i.e. more than one "
                f"satellite pass ({[s['scene_id'] for s in group]}). Mixed "
                "tracks; filter raw_rtc to a single track first."
            )
    return dict(sorted(groups.items()))


def mosaic_clip(paths, aoi_geom_4326):
    """
    Mosaic one or more same-pass frames onto a single grid covering the AOI
    and blank out pixels outside the AOI.

    Returns (array_linear_power, transform, crs, profile). Pixels outside the
    AOI, source no-data and non-positive power are NaN.
    """
    import geopandas as gpd
    from rasterio.features import geometry_mask
    from rasterio.merge import merge
    from rasterio.vrt import WarpedVRT

    srcs = [rasterio.open(p) for p in paths]
    try:
        ref = srcs[0]
        crs = ref.crs
        profile = ref.profile.copy()
        # Frames can land in different UTM zones; warp to the first frame's CRS.
        datasets = [s if s.crs == crs else WarpedVRT(s, crs=crs, resampling=Resampling.bilinear)
                    for s in srcs]

        aoi_proj = gpd.GeoSeries([aoi_geom_4326], crs="EPSG:4326").to_crs(crs)
        arr, transform = merge(
            datasets, bounds=tuple(aoi_proj.total_bounds), res=ref.res,
            nodata=np.nan, dtype="float64", method="first",
        )
    finally:
        for s in srcs:
            s.close()

    arr = arr[0]
    outside = geometry_mask(aoi_proj.geometry, out_shape=arr.shape, transform=transform)
    arr = np.where(outside | ~(arr > 0), np.nan, arr)
    return arr, transform, crs, profile


def settings_tags(aoi_label=""):
    """Written into every output GeoTIFF; a resumed run only skips files made with the same."""
    return {"omnisar_lee_window": str(config.SPECKLE_FILTER_SIZE), "omnisar_db_floor": str(config.DB_FLOOR),
            "omnisar_aoi": aoi_label}


def _done_with(path, tags):
    if not Path(path).exists():
        return False
    try:
        with rasterio.open(path) as src:
            have = src.tags()
    except rasterio.errors.RasterioIOError:      # half-written or corrupt: redo it
        return False
    return all(have.get(k) == v for k, v in tags.items())


def process_date(date, scenes, aoi_geom_4326, out_dir, skip_existing=False, aoi_label=""):
    """Mosaic, clip, filter and dB-convert both polarizations for one date.
    skip_existing: keep outputs already written with the same settings (filter window, dB
    floor, AOI label), so an interrupted run resumes instead of starting over."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tags = settings_tags(aoi_label)
    planned = {pol: out_dir / f"{date}_{pol}.tif" for pol in ("VV", "VH")}
    if skip_existing and all(_done_with(p, tags) for p in planned.values()):
        return planned

    results = {}
    for pol, key in [("VV", "vv_path"), ("VH", "vh_path")]:
        clipped, transform, crs, profile = mosaic_clip([s[key] for s in scenes], aoi_geom_4326)

        # NaN (outside AOI / no-data) is excluded inside the filter itself;
        # never fill it with 0 first, or the border bleeds (fake drops).
        filtered = lee_filter(clipped, window_size=config.SPECKLE_FILTER_SIZE)

        db = linear_to_db(filtered)

        profile.update({
            "driver": "GTiff",
            "height": db.shape[0],
            "width": db.shape[1],
            "transform": transform,
            "crs": crs,
            "dtype": "float32",
            "nodata": config.DB_FLOOR,
            "count": 1,
            # Lossless; roughly halves disk use for 123 dates x 2 bands.
            "compress": "deflate",
            "predictor": 3,
        })

        out_path = planned[pol]
        tmp = out_path.with_name(out_path.stem + ".part.tif")   # never leave a half-written output
        with rasterio.open(tmp, "w", **profile) as dst:
            dst.write(db.astype("float32"), 1)
            dst.update_tags(**tags)
        os.replace(tmp, out_path)

        results[pol] = out_path

    return results


def preprocess_all(raw_rtc_dir, aoi_geom_4326, out_dir, progress=True, skip_existing=False, aoi_label=""):
    """Preprocess every date found under raw_rtc_dir. Returns {date: {pol: path}}."""
    scenes = find_rtc_band_files(raw_rtc_dir)
    groups = group_scenes_by_date(scenes)
    print(f"Found {len(scenes)} frames over {len(groups)} dates in {raw_rtc_dir}")

    items = groups.items()
    if progress:
        items = tqdm(items, desc="Preprocessing dates")
    return {date: process_date(date, group, aoi_geom_4326, out_dir, skip_existing, aoi_label)
            for date, group in items}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Mosaic, clip, Lee-filter and dB-convert every date.")
    area = ap.add_mutually_exclusive_group()
    area.add_argument("--urban", action="store_true",
                      help="urban test area (config/urban_test_area.geojson) -> data/stacked/preprocessed_urban")
    area.add_argument("--ict", action="store_true",
                      help="all of ICT outside the park (urban engine) -> data/stacked/preprocessed_ict")
    ap.add_argument("--overwrite", action="store_true",
                    help="redo dates already written with the same settings (default: resume)")
    a = ap.parse_args()
    import geopandas as gpd
    if a.ict:
        aoi_geom, label, out_dir = config.load_city_area(), "ict_outside_park", config.STACKED_DIR / "preprocessed_ict"
    else:
        aoi_gdf = gpd.read_file(config.URBAN_AREA_PATH).to_crs(4326) if a.urban else config.load_aoi()
        aoi_geom = aoi_gdf.geometry.union_all()
        label = "urban_test_area" if a.urban else "park"
        out_dir = config.STACKED_DIR / ("preprocessed_urban" if a.urban else "preprocessed")

    out = preprocess_all(config.RAW_RTC_DIR, aoi_geom, out_dir, skip_existing=not a.overwrite, aoi_label=label)
    if not out:
        print("No RTC products found. Run submit_hyp3.py first, or check RAW_RTC_DIR in config.py "
              "(data/raw_rtc points at the USB stick: is it plugged in?).")
    else:
        print(f"\nPreprocessed outputs written to {out_dir}")
