"""
Sentinel-2 and building-footprint checks on the urban construction alerts (radar VV rise).

What the evidence supports (test area around FAST-NUCES, 2026-11-26; experiments/urban_s2_signal.py
-> outputs/urban_s2_signal.json):
  * Sentinel-2 cannot CONFIRM construction here. 6 of the 8 high-tier test-area sites, D block
    included, were already bare or bright in winter 2021, years before their radar rise:
    Islamabad builds on plots cleared long before, so there is little vegetation left to lose
    (D block's winter NDVI dipped in 2024, during construction, and mostly recovered in 2025).
  * Sentinel-2 can REFUTE it. A building or a construction site is neither densely green nor
    water. An alert whose outline is still densely vegetated (median NDVI >= GREEN_NDVI) or
    mostly water in the latest winter that starts >= MIN_LAG_DAYS after its detection is not a
    building: it is left out of the layer (listed in <stem>_excluded.csv for audit).
  * The Microsoft footprints (release 2026-02-03) come from imagery older than these alerts:
    D block (built 2024-25) is not in them. An alert whose outline lies mostly under footprints
    (share >= EXISTING_SHARE) is a change on a building that already stood (roof work, an extra
    floor, solar panels, vehicles), not new construction on open land: it stays, but at most
    "medium" (watchlist, no ticket).
Every other alert keeps its radar tier. Nothing here can make an alert "high".

Columns added: ndvi_now / now_winter, water_now, ndvi_before / before_winter (context only),
building_share, site ("open land" / "existing building"), s2_now ("not green", "green",
"water", "no winter yet", "no S2 data"), radar_tier (the tier before the checks).

Inputs: the radar layer data/vectors/<stem>.geojson and its summary, Sentinel-2 winter scenes on
the same grid (python src/fetch_s2_dry.py --ict, or --urban for the test area), the footprints
data/reference/buildings/ict_buildings.gpkg.
Outputs: data/vectors/<stem>_checked.geojson, outputs/<stem>_checked.{csv,kml,_summary.json},
outputs/<stem>_checked_excluded.csv.

Run: python src/urban_checks.py               (all of ICT: urban_alerts_ict)
     python src/urban_checks.py --test-area   (urban_alerts, the 4 x 4 km FAST-NUCES area)
"""
import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402

GREEN_NDVI = 0.5          # dense vegetation; no building or construction site is this green
WATER_SHARE = 0.5         # half of the outline's valid S2 observations classed water (SCL 6)
EXISTING_SHARE = 0.5      # half of the outline under footprints that predate the alerts
MIN_LAG_DAYS = 60         # "now" winter starts >= this long after detection, "before" ends >= this long before
VALID_SCL = (4, 5, 6, 7)  # vegetation, bare, water, unclassified (same as forest_alerts)
WATER_SCL = 6
FOOTPRINTS = config.REFERENCE_DIR / "buildings" / "ict_buildings.gpkg"


# ----------------------------------------------------------------------------- pure helpers
def ndvi(red, nir):
    red, nir = red.astype("float32"), nir.astype("float32")      # stored uint16: never subtract as ints
    with np.errstate(all="ignore"):
        return (nir - red) / (nir + red)


def scene_layers(z):
    """(ndvi, water) of one scene: NaN where SCL says cloud, shadow, snow or no data."""
    nir = z["nir08"] if "nir08" in z else z["nir"]
    scl, red = z["scl"], z["red"]
    ok = np.isin(scl, VALID_SCL) & (red > 0) & (nir > 0)
    return (np.where(ok, ndvi(red, nir), np.nan),
            np.where(np.isin(scl, VALID_SCL), (scl == WATER_SCL).astype("float32"), np.nan))


def winter_composites(scenes):
    """scenes: {winter_year: [(date_str, npz-like mapping), ...]} -> {year: {"ndvi", "water",
    "first", "last", "n"}}: per-pixel median NDVI and water share over the winter's scenes."""
    out = {}
    for year, items in sorted(scenes.items()):
        if not items:
            continue
        nd, wa = zip(*(scene_layers(z) for _, z in items))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            out[year] = {"ndvi": np.nanmedian(np.stack(nd), axis=0), "water": np.nanmean(np.stack(wa), axis=0),
                         "first": min(d for d, _ in items), "last": max(d for d, _ in items), "n": len(items)}
    return out


def pick_winters(detected, winters, lag_days=MIN_LAG_DAYS):
    """(before_year, now_year), either None. before = latest winter whose last scene is >= lag
    days before detection; now = latest winter whose first scene is >= lag days after it."""
    t = pd.Timestamp(detected)
    lag = pd.Timedelta(days=lag_days)
    before = [y for y, c in winters.items() if pd.Timestamp(c["last"]) <= t - lag]
    now = [y for y, c in winters.items() if pd.Timestamp(c["first"]) >= t + lag]
    return (max(before) if before else None), (max(now) if now else None)


def outline_pixels(geoms, shape, transform):
    """Flat pixel indices of each outline on the grid (pixel centre inside), one array per geometry."""
    from rasterio.features import rasterize
    n = len(geoms)
    if n == 0:
        return []
    lab = rasterize(((g, k + 1) for k, g in enumerate(geoms)), out_shape=shape, transform=transform,
                    dtype="int32", fill=0)
    flat = lab.ravel()
    idx = np.flatnonzero(flat)
    labs = flat[idx]
    order = np.argsort(labs, kind="stable")
    idx, labs = idx[order], labs[order]
    cuts = np.searchsorted(labs, np.arange(1, n + 2))
    return [idx[cuts[k]:cuts[k + 1]] for k in range(n)]


def building_share(geoms, footprints):
    """Share of each outline's area under footprints (footprints assumed not to overlap)."""
    import shapely
    geoms = np.asarray(geoms, dtype=object)
    out = np.zeros(len(geoms))
    if len(geoms) == 0 or len(footprints) == 0:
        return out
    fp = np.asarray(footprints, dtype=object)
    a, b = shapely.STRtree(fp).query(geoms, predicate="intersects")
    if len(a):
        inter = shapely.area(shapely.intersection(geoms[a], fp[b]))
        out = np.bincount(a, weights=inter, minlength=len(geoms)) / shapely.area(geoms)
    return np.clip(out, 0, 1)


def s2_state(ndvi_now, water_now, has_winter):
    if not has_winter:
        return "no winter yet"
    if np.isfinite(water_now) and water_now >= WATER_SHARE:
        return "water"
    if not np.isfinite(ndvi_now):
        return "no S2 data"
    return "green" if ndvi_now >= GREEN_NDVI else "not green"


def apply_checks(df):
    """df with tier, ndvi_now, water_now, now_winter, building_share -> (kept, excluded) with
    site, s2_now and radar_tier added. Only ever lowers a tier."""
    df = df.copy()
    df["radar_tier"] = df["tier"]
    df["site"] = np.where(df["building_share"] >= EXISTING_SHARE, "existing building", "open land")
    df["s2_now"] = [s2_state(n, w, pd.notna(y)) for n, w, y in zip(df.ndvi_now, df.water_now, df.now_winter)]
    df.loc[df.site == "existing building", "tier"] = "medium"
    out = df.s2_now.isin(["green", "water"])
    return df[~out], df[out]


# ----------------------------------------------------------------------------- run
def load_scenes(scene_dir):
    """{winter_year: [(date, {band: array}), ...]} for the scenes the manifest lists and that exist."""
    import fetch_s2_dry
    scenes = {}
    for season, dates in fetch_s2_dry.load_manifest(scene_dir).items():
        items = []
        for d in dates:
            f = Path(scene_dir) / f"{d}.npz"
            if f.exists():
                with np.load(f) as z:
                    items.append((d, {k: z[k] for k in ("red", "nir", "nir08", "scl") if k in z.files}))
        scenes[int(season[:4])] = items
    return scenes


def run(stem="urban_alerts_ict", scene_dir=None, grid_path=None, cube_path=None, footprints_path=FOOTPRINTS):
    """(kept GeoDataFrame, excluded DataFrame, meta) for the radar layer data/vectors/<stem>.geojson."""
    import geopandas as gpd

    import fetch_s2_dry
    crs, tr, shape = fetch_s2_dry.grid_of(cube_path, grid_path)
    alerts = gpd.read_file(config.VECTORS_DIR / f"{stem}.geojson").to_crs(crs)
    alerts["detected"] = alerts["detected"].astype(str).str[:10]   # GeoJSON reads dates back as datetimes
    winters = winter_composites(load_scenes(scene_dir))
    if not winters:
        raise FileNotFoundError(f"no Sentinel-2 scenes in {scene_dir}: run python src/fetch_s2_dry.py first")

    pix = outline_pixels(list(alerts.geometry), shape, tr)
    before, now = zip(*(pick_winters(d, winters) for d in alerts.detected)) if len(alerts) else ((), ())

    def stat(years, layer, fn):
        vals = []
        for p, y in zip(pix, years):
            v = winters[y][layer].ravel()[p] if y is not None and len(p) else np.array([np.nan])
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                vals.append(float(fn(v)) if np.isfinite(v).any() else np.nan)
        return np.round(vals, 3)

    alerts["ndvi_before"], alerts["before_winter"] = stat(before, "ndvi", np.nanmedian), pd.array(before, dtype="Int64")
    alerts["ndvi_now"], alerts["now_winter"] = stat(now, "ndvi", np.nanmedian), pd.array(now, dtype="Int64")
    alerts["water_now"] = stat(now, "water", np.nanmean)
    bounds = tuple(gpd.GeoSeries(alerts.geometry, crs=crs).to_crs(4326).total_bounds) if len(alerts) else None
    fp = gpd.read_file(footprints_path, bbox=bounds).to_crs(crs).geometry.values if bounds else []
    alerts["building_share"] = np.round(building_share(list(alerts.geometry), fp), 3)
    kept, excluded = apply_checks(alerts)

    src = json.loads((config.OUTPUTS_DIR / f"{stem}_summary.json").read_text())
    meta = {"area_ha": src["monitored_area_ha"], "first_scene": src["scenes"][0], "last_scene": src["scenes"][1],
            "checks": {"radar_layer": stem, "radar_alerts": int(len(alerts)),
                       "radar_high": int((alerts.tier == "high").sum()),
                       "excluded": excluded.s2_now.value_counts().to_dict(),
                       "site": kept.site.value_counts().to_dict(),
                       "s2_now": kept.s2_now.value_counts().to_dict(),
                       "high_lowered_existing_building": int(((kept.radar_tier == "high") & (kept.tier != "high")).sum()),
                       "high_excluded": int((excluded.radar_tier == "high").sum()),
                       "winters": {int(y): {"scenes": c["n"], "first": c["first"], "last": c["last"]}
                                   for y, c in winters.items()},
                       "settings": {"GREEN_NDVI": GREEN_NDVI, "WATER_SHARE": WATER_SHARE,
                                    "EXISTING_SHARE": EXISTING_SHARE, "MIN_LAG_DAYS": MIN_LAG_DAYS}}}
    return kept, excluded, meta


def write(kept, excluded, meta, stem):
    import urban_detect as ud
    out_stem = f"{stem}_checked"
    s = ud.write_outputs(kept, meta, stem=out_stem)
    excluded.drop(columns="geometry").to_csv(config.OUTPUTS_DIR / f"{out_stem}_excluded.csv", index=False)
    return s


if __name__ == "__main__":
    import argparse
    import fetch_s2_dry
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--test-area", action="store_true", help="the FAST-NUCES test-area layer (urban_alerts)")
    a = ap.parse_args()
    if a.test_area:
        stem, kw = "urban_alerts", {"scene_dir": config.STACKED_DIR / "s2_scenes_urban",
                                    "cube_path": config.URBAN_CUBE_PATH}
    else:
        tifs = sorted((config.STACKED_DIR / "preprocessed_ict").glob("*_VV.tif"))
        if not tifs:
            sys.exit("no data/stacked/preprocessed_ict/*_VV.tif: run python src/preprocess.py --ict first")
        stem, kw = "urban_alerts_ict", {"scene_dir": fetch_s2_dry.ICT_OUT_DIR, "grid_path": tifs[0]}
    kept, excluded, meta = run(stem, **kw)
    s = write(kept, excluded, meta, stem)
    print(json.dumps({k: s[k] for k in ("total_alerts", "by_tier", "checks")}, indent=1))
