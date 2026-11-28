"""
Validation: compare our SAR loss detections with Hansen Global Forest Change
(GFC), an independent optical (Landsat), annual, 30 m forest-loss product.

What this is and is not: different sensor, different minimum mapping unit,
annual vs ~6-12 day timing. Agreement numbers are a consistency check, not a
formal accuracy assessment. They are still the most defensible "does it work"
figure available before field reports exist, so they are computed carefully:

  * Only pixels that can be judged count: inside the AOI, inside the forest
    mask, and not already cleared (Hansen loss) before the comparison window.
  * Only years both products cover count. Our detections dated after the last
    Hansen year are reported separately as "not yet checkable", not as false
    alarms.
  * Pixel metrics (precision, recall, IoU) are reported alongside PATCH
    metrics, which are more meaningful for alerts: what fraction of our
    patches touch Hansen loss (within a small tolerance for 20 m vs 30 m
    grids and edge effects), and what fraction of Hansen patches we caught.

Hansen tiles are public (no login). Naming: 10x10 degree tiles named by the
north-west corner, latitude first, e.g. Hansen_GFC-2024-v1.12_lossyear_40N_070E.tif.
lossyear values: 0 = no loss, k = loss in year 2000 + k.

Run (after change_detect.py):
    python src/validate.py                    # auto window, download tile
    python src/validate.py --years 2024 2025  # explicit window
    python src/validate.py --hansen path.tif  # use an already-downloaded tile

Writes outputs/validation_hansen.json so numbers in the write-up come from a
file, not from a console screenshot.
"""
import argparse
import json
import math
from pathlib import Path

import numpy as np
import rasterio
from rasterio.warp import reproject, Resampling
from scipy import ndimage

import config

# Newest first. The downloader falls back to the next if a tile is missing.
GFC_VERSIONS = ["GFC-2025-v1.13", "GFC-2024-v1.12"]
GFC_BUCKET = "https://storage.googleapis.com/earthenginepartners-hansen"


# --------------------------------------------------------------------------
# Tiles and download
# --------------------------------------------------------------------------
def gfc_tile_name(lon, lat):
    """Name of the 10-degree Hansen tile containing (lon, lat): NW corner, e.g. '40N_070E'."""
    lat_tile = int(math.ceil(lat / 10.0) * 10)
    lon_tile = int(math.floor(lon / 10.0) * 10)
    lat_part = f"{abs(lat_tile):02d}{'N' if lat_tile >= 0 else 'S'}"
    lon_part = f"{abs(lon_tile):03d}{'E' if lon_tile >= 0 else 'W'}"
    return f"{lat_part}_{lon_part}"


def gfc_tiles_for_bounds(minx, miny, maxx, maxy):
    """All tile names touched by a lon/lat bounding box (an AOI can straddle tiles)."""
    eps = 1e-9
    lons = range(int(math.floor(minx / 10)), int(math.floor((maxx - eps) / 10)) + 1)
    lats = range(int(math.ceil((miny + eps) / 10)), int(math.ceil(maxy / 10)) + 1)
    return sorted({gfc_tile_name(lo * 10 + 5, la * 10 - 5) for lo in lons for la in lats})


def gfc_last_year(version):
    """'GFC-2025-v1.13' -> 2025 (last loss year the release covers)."""
    return int(version.split("-")[1])


def version_from_filename(path):
    """'Hansen_GFC-2025-v1.13_lossyear_40N_070E.tif' -> 'GFC-2025-v1.13'."""
    import re
    m = re.search(r"(GFC-\d{4}-v[\d.]+?)_", Path(path).name)
    if not m:
        raise ValueError(f"Can't tell the Hansen version from {Path(path).name}; pass --hansen-version")
    return m.group(1)


def gfc_url(version, tile, layer="lossyear"):
    return f"{GFC_BUCKET}/{version}/Hansen_{version}_{layer}_{tile}.tif"


def download_gfc_lossyear(aoi_gdf, out_dir, versions=GFC_VERSIONS):
    """
    Download the lossyear tile(s) covering the AOI. Tries each version in
    order and returns (list_of_paths, version) for the first that has every
    tile. Re-uses files already on disk.
    """
    import urllib.error
    import urllib.request

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tiles = gfc_tiles_for_bounds(*aoi_gdf.to_crs("EPSG:4326").total_bounds)

    last_error = None
    for version in versions:
        paths = []
        try:
            for tile in tiles:
                path = out_dir / Path(gfc_url(version, tile)).name
                if not path.exists():
                    print(f"  downloading {gfc_url(version, tile)}")
                    tmp = path.with_suffix(".part")
                    urllib.request.urlretrieve(gfc_url(version, tile), tmp)
                    tmp.rename(path)
                else:
                    print(f"  using cached {path.name}")
                paths.append(path)
            return paths, version
        except urllib.error.HTTPError as e:
            print(f"  {version} not available ({e.code}); trying an older release")
            last_error = e
    raise RuntimeError(f"No Hansen release found for tiles {tiles}: {last_error}")


# --------------------------------------------------------------------------
# Put everything on our grid
# --------------------------------------------------------------------------
def hansen_on_grid(lossyear_paths, shape, transform, crs):
    """Reproject (and mosaic) Hansen lossyear onto our raster grid. Returns int16 codes."""
    from rasterio.merge import merge

    srcs = [rasterio.open(p) for p in lossyear_paths]
    try:
        if len(srcs) == 1:
            src_arr, src_transform, src_crs = srcs[0].read(1), srcs[0].transform, srcs[0].crs
        else:
            mosaic, src_transform = merge(srcs)
            src_arr, src_crs = mosaic[0], srcs[0].crs
    finally:
        for s in srcs:
            s.close()

    # 0 is a real value in Hansen ("no loss"), so it must not be the no-data
    # marker. Pixels the tile(s) don't cover come back as -1 = not judgeable.
    nodata = -32768
    out = np.full(shape, nodata, dtype="int16")
    reproject(
        source=src_arr.astype("int16"), destination=out,
        src_transform=src_transform, src_crs=src_crs,
        dst_transform=transform, dst_crs=crs,
        resampling=Resampling.nearest, src_nodata=None, dst_nodata=nodata,
    )
    out[out == nodata] = -1
    return out


def raster_on_grid(path, shape, transform, crs, resampling=Resampling.nearest):
    out = np.zeros(shape, dtype="float32")
    with rasterio.open(path) as src:
        reproject(
            source=rasterio.band(src, 1), destination=out,
            dst_transform=transform, dst_crs=crs, resampling=resampling,
        )
    return out


def forest_mask_on_grid(path, shape, transform, crs):
    """The detector's own forest rule on this grid (change_detect.align_forest_mask: a 20 m
    pixel is forest if at least half of the 10 m WorldCover cells under it are trees), so the
    judgeable pixels are exactly the ones detection looked at. Nearest-neighbour picked one
    arbitrary cell and judged a slightly different set of edge pixels."""
    import rioxarray  # noqa: F401
    import xarray as xr

    import change_detect
    with rasterio.open(path) as src:
        mask, mask_tr, mask_crs = src.read(1), src.transform, src.crs
    h, w = shape
    target = xr.DataArray(np.zeros(shape, dtype="float32"), dims=("y", "x"),
                          coords={"y": transform.f + (np.arange(h) + 0.5) * transform.e,
                                  "x": transform.c + (np.arange(w) + 0.5) * transform.a}).rio.write_crs(crs)
    return change_detect.align_forest_mask(mask, mask_tr, mask_crs, target).values > 0


def aoi_mask_on_grid(aoi_gdf, shape, transform, crs):
    from rasterio.features import geometry_mask
    return geometry_mask(aoi_gdf.to_crs(crs).geometry, out_shape=shape, transform=transform, invert=True)


def detection_years(loss_idx, times):
    """loss_raster time indices (-1 = none) -> calendar year (0 = none)."""
    years = np.asarray([t.year for t in times], dtype="int16")
    out = np.zeros(loss_idx.shape, dtype="int16")
    hit = loss_idx >= 0
    out[hit] = years[loss_idx[hit]]
    return out


# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------
def _ratio(a, b):
    return round(float(a) / float(b), 4) if b else None


def compare(our_year, hansen_code, judgeable, year_start, year_end, tolerance_px=1):
    """
    our_year: calendar year of our first detection (0 = none).
    hansen_code: Hansen lossyear codes (0 = none, k = 2000 + k, -1 = no Hansen data).
    judgeable: bool mask of pixels in AOI and forest mask.
    Window [year_start, year_end] inclusive; must be within Hansen coverage.
    """
    hansen_year = np.where(hansen_code > 0, hansen_code.astype("int32") + 2000, 0)

    # Already cleared before the window: not forest any more, can't be judged.
    cleared_before = (hansen_year > 0) & (hansen_year < year_start)
    judgeable = judgeable & (hansen_code >= 0)
    valid = judgeable & ~cleared_before

    ours_in = valid & (our_year >= year_start) & (our_year <= year_end)
    ours_later = valid & (our_year > year_end)          # after Hansen coverage
    ref = valid & (hansen_year >= year_start) & (hansen_year <= year_end)

    tp = int(np.sum(ours_in & ref))
    fp = int(np.sum(ours_in & ~ref))
    fn = int(np.sum(~ours_in & ref))
    tn = int(np.sum(valid & ~ours_in & ~ref))

    struct = ndimage.generate_binary_structure(2, 2)  # 8-connected patches
    grow = (lambda m: ndimage.binary_dilation(m, structure=struct, iterations=tolerance_px)
            if tolerance_px > 0 else m)
    ref_grown, ours_grown = grow(ref), grow(ours_in)

    our_lab, n_our = ndimage.label(ours_in, structure=struct)
    ref_lab, n_ref = ndimage.label(ref, structure=struct)
    our_hit = set(np.unique(our_lab[ref_grown & (our_lab > 0)]))
    ref_hit = set(np.unique(ref_lab[ours_grown & (ref_lab > 0)]))

    return {
        "window": [int(year_start), int(year_end)],
        "tolerance_px": int(tolerance_px),
        "pixels": {
            "judgeable": int(valid.sum()),
            "excluded_cleared_before_window": int((judgeable & cleared_before).sum()),
            "true_positive": tp, "false_positive": fp, "false_negative": fn, "true_negative": tn,
            "precision": _ratio(tp, tp + fp),
            "recall": _ratio(tp, tp + fn),
            "iou": _ratio(tp, tp + fp + fn),
            "false_alarm_rate_on_stable_forest": _ratio(fp, fp + tn),
        },
        "patches": {
            "ours": n_our,
            "ours_touching_hansen_loss": len(our_hit),
            "patch_precision": _ratio(len(our_hit), n_our),
            "hansen": n_ref,
            "hansen_detected_by_us": len(ref_hit),
            "patch_recall": _ratio(len(ref_hit), n_ref),
        },
        "not_yet_checkable": {
            "our_pixels_detected_after_window": int(ours_later.sum()),
        },
    }


def default_window(times, hansen_last_year, baseline_months=None):
    """
    First year our detector can fire (first date with a full baseline) to the
    last year both products cover.
    """
    import change_detect
    import pandas as pd
    start = change_detect.first_detectable_year(times, baseline_months)
    end = min(pd.Timestamp(times[-1]).year, hansen_last_year)
    if end < start:
        raise ValueError(
            f"No overlap: our detections start {start}, Hansen ends {hansen_last_year}."
        )
    return start, end


# --------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------
def run_validation(years=None, hansen_paths=None, hansen_version=None, tolerance_px=1, out_path=None):
    import pandas as pd
    import xarray as xr
    import aoi_tools

    aoi_gdf = config.load_aoi()
    loss_path = config.VECTORS_DIR / "loss_raster.tif"
    if not loss_path.exists():
        raise FileNotFoundError(f"{loss_path} not found -- run change_detect.py first.")

    with rasterio.open(loss_path) as src:
        loss_idx = src.read(1)
        shape, transform, crs = loss_idx.shape, src.transform, src.crs
    import stack
    with stack.open_cube(require_crs=False) as ds:  # dates only
        times = pd.to_datetime(ds.time.values)

    if hansen_paths is None:
        print("Fetching Hansen GFC lossyear tile(s)...")
        hansen_paths, hansen_version = download_gfc_lossyear(aoi_gdf, config.HANSEN_GFC_DIR)
    hansen_version = hansen_version or version_from_filename(hansen_paths[0])
    hansen_last = gfc_last_year(hansen_version)

    year_start, year_end = years or default_window(times, hansen_last)
    if year_end > hansen_last:
        raise ValueError(f"Window ends {year_end} but {hansen_version} only covers to {hansen_last}.")

    forest = forest_mask_on_grid(config.FOREST_MASK_PATH, shape, transform, crs)
    judgeable = forest & aoi_mask_on_grid(aoi_gdf, shape, transform, crs)
    hansen = hansen_on_grid(hansen_paths, shape, transform, crs)
    our_year = detection_years(loss_idx, times)

    result = compare(our_year, hansen, judgeable, year_start, year_end, tolerance_px)
    area, rel, aoi_ok = aoi_tools.check_aoi(aoi_gdf)
    result.update({
        "hansen_version": hansen_version,
        "hansen_files": [Path(p).name for p in hansen_paths],
        "our_scene_dates": [str(times[0].date()), str(times[-1].date()), int(len(times))],
        "pixel_size_m": [abs(transform.a), abs(transform.e)],
        "aoi": {"file": config.AOI_PATH.name, "area_ha": round(area, 1),
                "error_vs_official": round(rel, 4), "within_tolerance": bool(aoi_ok)},
        "settings": {"VH_DROP_THRESHOLD_DB": config.VH_DROP_THRESHOLD_DB,
                     "BASELINE_MODE": config.BASELINE_MODE,
                     "BASELINE_MONTHS": config.BASELINE_MONTHS,
                     "SAME_SEASON_HALF_DAYS": config.SAME_SEASON_HALF_DAYS,
                     "REMOVE_PARK_SHIFT": config.REMOVE_PARK_SHIFT,
                     "CONFIRM_FRACTION": config.CONFIRM_FRACTION,
                     "MIN_CONSECUTIVE_CONFIRMATIONS": config.MIN_CONSECUTIVE_CONFIRMATIONS,
                     "MIN_PATCH_PIXELS": config.MIN_PATCH_PIXELS,
                     "SPECKLE_FILTER_SIZE": config.SPECKLE_FILTER_SIZE},
    })

    out_path = Path(out_path or (config.OUTPUTS_DIR / "validation_hansen.json"))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, indent=2))
    print_summary(result)
    print(f"\nWrote {out_path}")
    return result


def print_summary(r):
    p, q = r["pixels"], r["patches"]
    print(f"\n--- SAR detections vs Hansen {r.get('hansen_version', '')} ({r['window'][0]}-{r['window'][1]}) ---")
    print(f"  Judgeable forest pixels:      {p['judgeable']:>9}")
    print(f"  Both flag loss (TP):          {p['true_positive']:>9}")
    print(f"  Ours only (FP vs Hansen):     {p['false_positive']:>9}")
    print(f"  Hansen only (FN vs Hansen):   {p['false_negative']:>9}")
    print(f"  Pixel precision / recall / IoU: {p['precision']} / {p['recall']} / {p['iou']}")
    print(f"  False-alarm rate on stable forest: {p['false_alarm_rate_on_stable_forest']}")
    print(f"  Patches: {q['ours_touching_hansen_loss']}/{q['ours']} of ours touch Hansen loss "
          f"(precision {q['patch_precision']}); {q['hansen_detected_by_us']}/{q['hansen']} Hansen "
          f"patches caught (recall {q['patch_recall']}); tolerance {r['tolerance_px']} px")
    later = r["not_yet_checkable"]["our_pixels_detected_after_window"]
    if later:
        print(f"  {later} of our loss pixels are dated after the window: not checkable against Hansen yet.")
    print("  Caveat: different sensors, mapping units and timing. 'Ours only' can be real loss Hansen")
    print("  missed (cloud, partial clearing) -- check a sample on high-resolution imagery before")
    print("  calling them false alarms.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Compare SAR loss detections with Hansen GFC.")
    ap.add_argument("--years", nargs=2, type=int, metavar=("START", "END"))
    ap.add_argument("--hansen", nargs="+", help="Already-downloaded lossyear tile(s)")
    ap.add_argument("--hansen-version", help="e.g. GFC-2024-v1.12 (needed with --hansen)")
    ap.add_argument("--tolerance-px", type=int, default=1)
    a = ap.parse_args()
    run_validation(years=a.years, hansen_paths=a.hansen, hansen_version=a.hansen_version,
                   tolerance_px=a.tolerance_px)
