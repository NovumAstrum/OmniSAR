"""
Urban branch: new construction from a sustained rise in Sentinel-1 VV backscatter.

Physics: buildings, and even more so bare concrete/steel frames and scaffolding during
construction, act as corner reflectors (double bounce), so VV jumps by several dB. Validated
first on FAST-NUCES D block (H-11/4, built from early 2024): the most-changed campus pixels
rose ~10 dB from Mar-Apr 2024, peaked mid-2024 and faded back in 2025 as the frame was closed
in (outputs/urban_first_look.png). So the detector looks for a sustained RISE, and each alert
also says whether it stayed bright ("persistent") or faded ("transient": a construction
phase, sheds, stacked material).

Same machinery as the forest detector (change_detect.py), sign flipped:
  dev = VV - same-season baseline (earlier years, +-45 days), minus the area-wide median
  per date (weather, soil moisture); CUSUM on -dev with VH_DROP-style confirmation:
  trip + 3 follow-ups each at >= 2/3 of the rise threshold.

Area-level only: an alert is a place where something was built, not a judgement about who
built it or whether it was allowed (that is for the zone owner, e.g. CDA, to decide).

Inputs: an urban cube built by stack.build_cube from preprocess output for config.URBAN_AREA_PATH
(python src/preprocess.py --urban, then python src/stack.py --urban). Outputs:
  data/vectors/urban_alerts.geojson, outputs/urban_alerts.csv, outputs/urban_alerts.kml,
  outputs/urban_alerts_summary.json
Run: python src/urban_detect.py
"""
import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import ndimage

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402

URBAN_RISE_DB = 3.0          # sustained VV rise vs same-season baseline
URBAN_MIN_PATCH_PX = 4       # 4 x 20 m px = 0.16 ha (a large house is sub-pixel)
HIGH_TIER_PEAK_DB = 6.0      # peak rise needed for "high"...
HIGH_TIER_MIN_DAYS = 90      # ...and at least this long bright (a parked truck lasts days)
PERSIST_FRACTION = 0.5       # "persistent" if the last 6 scenes keep >= half the peak rise
EIGHT = np.ones((3, 3), dtype=bool)


def rise_deviation(vv, times, valid):
    """VV minus same-season baseline, minus the area-wide median per date. (time, y, x) array."""
    import xarray as xr

    import change_detect as cd
    da = xr.DataArray(vv, dims=("time", "y", "x"), coords={"time": pd.to_datetime(times)})
    dev = (da - cd.compute_same_season_baseline(da)).values
    return cd.remove_common_shift(dev, valid)


def detect_rises(dev, valid, rise_db=URBAN_RISE_DB):
    """First confirmed index of a sustained rise per pixel (-1 = none), via the forest
    detector on the negated deviation (identical rules, sign flipped)."""
    import change_detect as cd
    out = np.full(valid.shape, -1, dtype="int32")
    out[valid] = cd.detect_confirmed_loss_cube(-dev[:, valid], -rise_db, config.MIN_CONSECUTIVE_CONFIRMATIONS)
    return out


def rise_patches(first_idx, min_px=URBAN_MIN_PATCH_PX):
    hit = first_idx >= 0
    lab, n = ndimage.label(hit, structure=EIGHT)
    if n == 0:
        return lab, []
    sizes = ndimage.sum(hit, lab, range(1, n + 1))
    keep = [i + 1 for i, s in enumerate(sizes) if s >= min_px]
    lab[~np.isin(lab, keep)] = 0
    return lab, keep


def describe_patch(dev_patch_series, detect_idx):
    """Peak rise (dB), persistent or transient, from the patch's median deviation series."""
    s = np.asarray(dev_patch_series, dtype=float)
    after = s[detect_idx:]
    peak = float(np.nanmax(after)) if np.isfinite(after).any() else float("nan")
    tail = s[-6:]
    tail_level = float(np.nanmedian(tail)) if np.isfinite(tail).any() else float("nan")
    persistent = bool(np.isfinite(peak) and np.isfinite(tail_level) and tail_level >= PERSIST_FRACTION * peak)
    return peak, tail_level, persistent


def days_elevated(series, detect_idx, times, level=URBAN_RISE_DB / 2):
    """Longest unbroken run (in days) after detection with the patch at >= level above baseline."""
    s = np.asarray(series, dtype=float)[detect_idx:]
    t = pd.to_datetime(times)[detect_idx:]
    best = run = 0
    best_end = 0
    for k, v in enumerate(s):
        run = run + 1 if (np.isfinite(v) and v >= level) else 0
        if run > best:
            best, best_end = run, k
    if best == 0:
        return 0
    revisit = 12
    return int((t[best_end] - t[best_end - best + 1]).days + revisit)


def tier_for(peak_db, days=None):
    """'high' needs a strong rise that also lasted (construction lasts months, vehicles don't)."""
    long_enough = days is None or days >= HIGH_TIER_MIN_DAYS
    return "high" if peak_db >= HIGH_TIER_PEAK_DB and long_enough else "medium"


def alerts_from_vv(vv, times, tr, crs, keep_window=None):
    """
    Alert records and outlines from a VV stack in dB (time, y, x; NaN = no data) on grid tr/crs.
    keep_window = (row0, row1, col0, col1): only patches whose centre lies inside it are returned,
    so a tile read with a halo reports each edge patch exactly once (urban_ict.py).
    Returns (records, geometries, valid): valid = pixels with data on > 80% of the dates.
    """
    from pyproj import Transformer
    from rasterio.features import shapes
    from shapely.geometry import shape
    from shapely.ops import unary_union

    pixel_ha = abs(tr.a * tr.e) / 10_000            # 0.04 on the 20 m cube
    valid = np.isfinite(vv).mean(axis=0) > 0.8
    if not valid.any():
        return [], [], valid
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        dev = rise_deviation(vv, times, valid)
        first = detect_rises(dev, valid)
    lab, keep = rise_patches(first)
    to_ll = Transformer.from_crs(crs, 4326, always_xy=True)
    rows, geoms = [], []
    for i in keep:
        pm = lab == i
        ys, xs = np.where(pm)
        if keep_window is not None:
            r0, r1, c0, c1 = keep_window
            if not (r0 <= ys.mean() < r1 and c0 <= xs.mean() < c1):
                continue
        idx = int(np.median(first[pm]))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            series = np.nanmedian(dev[:, pm], axis=1)
        peak, tail, persistent = describe_patch(series, idx)
        days = days_elevated(series, idx, times)
        cx, cy = xs.mean() + 0.5, ys.mean() + 0.5        # patch centre (affine's `tr * (x, y)` is deprecated)
        lon, lat = to_ll.transform(tr.c + cx * tr.a + cy * tr.b, tr.f + cx * tr.d + cy * tr.e)
        rows.append({"type": "construction", "detected": times[idx].date().isoformat(),
                     "tier": tier_for(peak, days), "pattern": "persistent" if persistent else "transient",
                     "peak_rise_db": round(peak, 1), "latest_rise_db": round(tail, 1), "days_elevated": days,
                     "area_ha": round(int(pm.sum()) * pixel_ha, 2), "lat": round(lat, 5), "lon": round(lon, 5)})
        geoms.append(unary_union([shape(g) for g, v in shapes(pm.astype("uint8"), mask=pm, transform=tr)]))
    return rows, geoms, valid


def to_layer(rows, geoms, crs):
    """GeoDataFrame sorted by detection date with run-local IDs UA-0001... (the database gives
    each alert a stable ID of its own)."""
    import geopandas as gpd
    gdf = gpd.GeoDataFrame(rows, geometry=geoms, crs=crs)
    if len(gdf):
        gdf = gdf.sort_values("detected").reset_index(drop=True)
    gdf.insert(0, "alert_id", [f"UA-{k + 1:04d}" for k in range(len(gdf))])
    return gdf


def build_alerts(cube_path=None):
    import change_detect as cd
    import stack

    cube_path = cube_path or config.URBAN_CUBE_PATH
    with stack.open_cube(cube_path) as ds:
        vv = cd.mask_nodata(ds["VV"]).values
        times = pd.to_datetime(ds.time.values)
        tr, crs = ds["VV"].rio.transform(), ds["VV"].rio.crs
    rows, geoms, valid = alerts_from_vv(vv, times, tr, crs)
    gdf = to_layer(rows, geoms, crs)
    meta = {"area_ha": round(float(valid.sum()) * abs(tr.a * tr.e) / 10_000, 1),
            "first_scene": str(times[0].date()), "last_scene": str(times[-1].date())}
    return gdf, meta


def write_outputs(gdf, meta, stem="urban_alerts"):
    """stem: file names (urban_alerts = the layer omnisar_db syncs). Extra meta keys (e.g. tiles)
    are copied into the summary."""
    import forest_alerts
    config.VECTORS_DIR.mkdir(parents=True, exist_ok=True)
    config.OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
    gdf.to_crs(4326).to_file(config.VECTORS_DIR / f"{stem}.geojson", driver="GeoJSON")
    gdf.drop(columns="geometry").to_csv(config.OUTPUTS_DIR / f"{stem}.csv", index=False)
    summary = {"monitored_area_ha": meta["area_ha"], "scenes": [meta["first_scene"], meta["last_scene"]],
               "total_alerts": int(len(gdf)), "total_area_ha": round(float(gdf.area_ha.sum()), 2) if len(gdf) else 0.0,
               "by_tier": gdf.tier.value_counts().to_dict() if len(gdf) else {},
               "by_pattern": gdf.pattern.value_counts().to_dict() if len(gdf) else {},
               "by_year": gdf.detected.str[:4].value_counts().sort_index().to_dict() if len(gdf) else {},
               "settings": {"URBAN_RISE_DB": URBAN_RISE_DB, "URBAN_MIN_PATCH_PX": URBAN_MIN_PATCH_PX,
                            "HIGH_TIER_PEAK_DB": HIGH_TIER_PEAK_DB, "HIGH_TIER_MIN_DAYS": HIGH_TIER_MIN_DAYS}}
    summary.update({k: v for k, v in meta.items() if k not in ("area_ha", "first_scene", "last_scene")})
    (config.OUTPUTS_DIR / f"{stem}_summary.json").write_text(json.dumps(summary, indent=2))
    forest_alerts.write_kml(gdf.to_crs(4326), config.OUTPUTS_DIR / f"{stem}.kml",
                            doc_name="OmniSAR urban construction alerts", describe=describe_urban)
    return summary


def describe_urban(r):
    """(placemark name, description) for one urban alert row; adds the urban_checks columns
    when the row has them."""
    name = f"{r.alert_id} [{r.tier}] construction?, {r.area_ha} ha"
    desc = (f"Radar VV rise detected {str(r.detected)[:10]}: peak +{r.peak_rise_db} dB, now "
            f"{r.latest_rise_db:+} dB, bright {r.days_elevated} days ({r.pattern}).")
    if hasattr(r, "site"):
        def ndvi(v, y):
            return "n/a" if pd.isna(v) else f"{v:.2f} (winter {int(y)})"
        desc += (f" Site: {r.site} ({r.building_share:.0%} of the outline under building footprints)."
                 f" Sentinel-2 NDVI before {ndvi(r.ndvi_before, r.before_winter)}, now"
                 f" {ndvi(r.ndvi_now, r.now_winter)}. Radar-only tier: {r.radar_tier}.")
    return name, desc


if __name__ == "__main__":
    alerts, meta = build_alerts()
    s = write_outputs(alerts, meta)
    print(json.dumps(s, indent=1))
