"""
Forest alert layer: Sentinel-2 + radar + FIRMS -> dated alert patches with a confidence tier
and a cause, ready for zones/tickets.

Why three sensors (evidence in experiments/, figures in outputs/doc_numbers.md):
  * Sentinel-2 dry-season NBR change sees the partial canopy loss (fire scars, thinning) that
    dominates in Margalla: 80-100% of Hansen 2023-25 loss pixels at 1% false alarms.
  * FIRMS active-fire hotspots say whether a fire was seen there in between: 41 of 44 S2
    alerts in the 2024 fire season had one. Cause decides who gets the ticket.
  * Radar (Sentinel-1) works through cloud and confirms a drop independently; its strict
    detector (change_detect.py) also yields alerts on its own.

For each pair of consecutive winters (Nov-Dec composites, src/fetch_s2_dry.py):
  1. dNBR = NBR(after) - NBR(before), minus its median over stable forest (scene offsets);
  2. alert patch = connected pixels with dNBR <= S2_DNBR_THRESHOLD, >= S2_MIN_PATCH_PX, inside
     park forest;
  3. radar agrees if the patch's median VH change between the same two winter windows
     (park-wide shift removed) is <= RADAR_AGREE_DB;
  4. fire if a FIRMS hotspot (non-low confidence) lies within FIRE_RADIUS_M of the patch
     between the last 'before' image and the first 'after' image;
  5. tier: "high" if a second independent source agrees (radar or fire), else "medium";
     cause: "fire" or "no fire detected" (never "illegal cutting": area-level only, it
     flags a place to inspect, it accuses nobody).
Radar-only strict events (data/vectors/loss_raster.tif) not inside an S2 patch are added as
"medium" (or "high" with a fire).

Outputs:
  data/vectors/forest_alerts.geojson   map layer (EPSG:4326)
  outputs/forest_alerts.csv            one row per alert (no geometry)
  outputs/forest_alerts.kml            for Google Earth review
  outputs/forest_alerts_summary.json   counts per period x tier x cause (quote numbers from here)
Hansen loss near each alert is recorded for validation only; it never changes a tier.

Run (after stack.py, fetch_landcover_mask.py, change_detect.py, fetch_s2_dry.py, fetch_firms.py):
    python src/forest_alerts.py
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

S2_VALID_SCL = (4, 5, 6, 7)       # vegetation, bare soil, water, unclassified (no cloud/shadow/dark)
S2_DNBR_THRESHOLD = -0.35         # USGS-style moderate burn severity is ~0.27-0.44 dNBR
S2_MIN_PATCH_PX = 6               # 6 x 20 m px = 0.24 ha
RADAR_AGREE_DB = -0.5             # patch median VH change between the two winter windows
FIRE_RADIUS_M = 400               # VIIRS pixel is 375 m
EIGHT = np.ones((3, 3), dtype=bool)


# ----------------------------------------------------------------------------- pure helpers
def nbr(nir, swir):
    with np.errstate(all="ignore"):
        return (nir - swir) / (nir + swir)


def relative_change(after, before, stable):
    """after - before, minus its median over stable forest (removes scene-wide offsets)."""
    d = after - before
    ref = d[stable & np.isfinite(d)]
    return d - (np.median(ref) if ref.size else 0.0)


def change_patches(d, zone, threshold=S2_DNBR_THRESHOLD, min_px=S2_MIN_PATCH_PX):
    """Label 8-connected patches of d <= threshold inside zone; drop those under min_px."""
    cand = zone & np.isfinite(d) & (d <= threshold)
    lab, n = ndimage.label(cand, structure=EIGHT)
    if n == 0:
        return lab, []
    sizes = ndimage.sum(cand, lab, range(1, n + 1))
    keep = [i + 1 for i, s in enumerate(sizes) if s >= min_px]
    lab[~np.isin(lab, keep)] = 0
    return lab, keep


def radar_only_patches(radar_loss, covered, min_px=None):
    """Strict radar events (loss raster index >= 0) not already inside an S2 alert, with one
    pixel of slack. What is left of an event that mostly lies in an S2 alert can be 1-3 px;
    under min_px (the detector's own minimum) it is dropped, so one place never gets two alerts."""
    min_px = config.MIN_PATCH_PIXELS if min_px is None else min_px
    lab, n = ndimage.label((radar_loss >= 0) & ~ndimage.binary_dilation(covered, iterations=1), structure=EIGHT)
    if n == 0:
        return []
    sizes = ndimage.sum(lab > 0, lab, range(1, n + 1))
    return [lab == i + 1 for i, s in enumerate(sizes) if s >= min_px]


def classify(s2, radar, fire):
    """(tier, cause). A second independent source makes it 'high'."""
    sources = int(bool(s2)) + int(bool(radar)) + int(bool(fire))
    tier = "high" if sources >= 2 else "medium"
    return tier, ("fire" if fire else "no fire detected")


def fires_near(mask, px_x, px_y, fires, t0, t1, radius=FIRE_RADIUS_M):
    """FIRMS rows (with x, y, t) within radius of any pixel in mask, between t0 and t1."""
    if fires is None or fires.empty:
        return fires.iloc[0:0] if fires is not None else None
    f = fires[(fires.t >= t0) & (fires.t <= t1)]
    if f.empty:
        return f
    px, py = px_x[mask], px_y[mask]
    # nearest pixel distance per fire; chunked to keep memory small
    near = np.zeros(len(f), dtype=bool)
    fx, fy = f.x.values, f.y.values
    for k in range(0, len(px), 2000):
        d2 = (px[k:k + 2000, None] - fx[None]) ** 2 + (py[k:k + 2000, None] - fy[None]) ** 2
        near |= (d2 <= radius ** 2).any(axis=0)
    return f[near]


# ----------------------------------------------------------------------------- data loading
def load_s2_composites(stable, scene_dir=None, manifest=None):
    """{season: {"nbr": median NBR, "dates": [...]}} from the scenes listed in the manifest."""
    import fetch_s2_dry
    scene_dir = Path(scene_dir or fetch_s2_dry.OUT_DIR)
    manifest = manifest if manifest is not None else fetch_s2_dry.load_manifest()
    out = {}
    for season, dates in sorted(manifest.items()):
        stacks, used = [], []
        for d in dates:
            f = scene_dir / f"{d}.npz"
            if not f.exists():
                continue
            with np.load(f) as z:
                # a 0 band is no-data: SWIR 0 would make NBR exactly 1 and the next winter a "loss"
                ok = (np.isin(z["scl"], S2_VALID_SCL) & (z["red"] > 0) & (z["nir"] > 0)
                      & (z["swir22"] > 0))
                stacks.append(np.where(ok, nbr(z["nir"].astype("float32"), z["swir22"].astype("float32")), np.nan))
            used.append(d)
        if stacks:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                out[season] = {"nbr": np.nanmedian(stacks, axis=0), "dates": used}
    return out


def load_fires(crs):
    path = config.REFERENCE_DIR / "firms_park.csv"
    if not path.exists():
        print("  WARNING: no FIRMS file (run src/fetch_firms.py); cause will read 'no fire detected'")
        return None
    from pyproj import Transformer
    f = pd.read_csv(path)
    if "confidence" in f:
        f = f[~f.confidence.astype(str).str.lower().isin(["l", "low"])]
    f = f.assign(t=pd.to_datetime(f.acq_date))
    x, y = Transformer.from_crs(4326, crs, always_xy=True).transform(f.longitude.values, f.latitude.values)
    return f.assign(x=x, y=y)


def radar_window_mean(vh, times, dates, stable):
    """Mean VH over the radar scenes within the S2 composite's date span (+-15 days),
    minus its median over stable forest."""
    t0, t1 = pd.Timestamp(min(dates)) - pd.Timedelta(days=15), pd.Timestamp(max(dates)) + pd.Timedelta(days=15)
    sel = (times >= t0) & (times <= t1)
    if not sel.any():
        return None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        a = np.nanmean(vh[sel], axis=0)
    return a - np.nanmedian(a[stable])


# ----------------------------------------------------------------------------- main
def build_alerts():
    import geopandas as gpd
    import rasterio
    from pyproj import Transformer
    from rasterio.features import geometry_mask, shapes
    from shapely.geometry import shape
    from shapely.ops import unary_union

    import change_detect as cd
    import validate

    ds, mask = cd.load_cube_and_mask()
    vh = cd.mask_nodata(ds["VH"]).values
    times = pd.to_datetime(ds.time.values)
    forest = mask.values > 0
    tr, crs = mask.rio.transform(), mask.rio.crs
    pixel_ha = abs(tr.a * tr.e) / 10_000            # 0.04 on the 20 m cube
    park = ~geometry_mask(config.load_aoi().to_crs(crs).geometry, out_shape=forest.shape, transform=tr)
    zone = forest & park
    try:
        paths, _ = validate.download_gfc_lossyear(config.load_aoi(), config.HANSEN_GFC_DIR)
        hansen = validate.hansen_on_grid(paths, forest.shape, tr, crs)
    except Exception as e:
        print(f"  WARNING: Hansen unavailable ({e}); validation column left empty")
        hansen = np.zeros(forest.shape, dtype="int16")
    stable = zone & (hansen == 0)

    yy, xx = np.indices(forest.shape)
    px_x, px_y = tr.c + (xx + 0.5) * tr.a, tr.f + (yy + 0.5) * tr.e
    to_ll = Transformer.from_crs(crs, 4326, always_xy=True)
    fires = load_fires(crs)
    comps = load_s2_composites(stable)
    seasons = sorted(comps)
    print(f"Sentinel-2 winters: { {s: c['dates'] for s, c in comps.items()} }")

    radar_loss = None
    loss_path = config.VECTORS_DIR / "loss_raster.tif"
    if loss_path.exists():
        with rasterio.open(loss_path) as s:
            radar_loss = s.read(1)

    records, geoms = [], []

    def add(pmask, period, t0, t1, s2_flag, radar_flag, dnbr_med, radar_med, extra_source=None):
        near = fires_near(pmask, px_x, px_y, fires, t0, t1)
        fire_flag = near is not None and not near.empty
        tier, cause = classify(s2_flag, radar_flag, fire_flag)
        ys, xs = np.where(pmask)
        cx, cy = xs.mean() + 0.5, ys.mean() + 0.5        # patch centre (affine's `tr * (x, y)` is deprecated)
        lon, lat = to_ll.transform(tr.c + cx * tr.a + cy * tr.b, tr.f + cx * tr.d + cy * tr.e)
        hy = hansen[ndimage.binary_dilation(pmask, iterations=1) & (hansen > 0)]
        sources = [s for s, f in (("sentinel-2", s2_flag), ("radar", radar_flag), ("firms", fire_flag)) if f]
        records.append({
            "period": period, "change_after": t0.date().isoformat(), "change_before": t1.date().isoformat(),
            "tier": tier, "cause": cause, "sources": "+".join(sources) + (f" ({extra_source})" if extra_source else ""),
            "area_ha": round(int(pmask.sum()) * pixel_ha, 2), "lat": round(lat, 5), "lon": round(lon, 5),
            "s2_dnbr_median": None if dnbr_med is None else round(float(dnbr_med), 3),
            "radar_change_db": None if radar_med is None or not np.isfinite(radar_med) else round(float(radar_med), 2),
            "fires_nearby": 0 if not fire_flag else int(len(near)),
            "first_fire": None if not fire_flag else near.t.min().date().isoformat(),
            "last_fire": None if not fire_flag else near.t.max().date().isoformat(),
            "hansen_loss_years_nearby": ",".join(str(2000 + v) for v in sorted(set(hy.tolist()))) or "none",
        })
        geoms.append(unary_union([shape(g) for g, v in shapes(pmask.astype("uint8"), mask=pmask, transform=tr)]))

    covered = np.zeros(forest.shape, dtype=bool)
    for s0, s1 in zip(seasons, seasons[1:]):
        d = relative_change(comps[s1]["nbr"], comps[s0]["nbr"], stable)
        lab, keep = change_patches(d, zone)
        r0 = radar_window_mean(vh, times, comps[s0]["dates"], stable)
        r1 = radar_window_mean(vh, times, comps[s1]["dates"], stable)
        rchange = None if r0 is None or r1 is None else r1 - r0
        t0, t1 = pd.Timestamp(max(comps[s0]["dates"])), pd.Timestamp(min(comps[s1]["dates"]))
        for i in keep:
            pm = lab == i
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                rmed = None if rchange is None else np.nanmedian(rchange[pm])
            in_radar_event = radar_loss is not None and bool((radar_loss[pm] >= 0).any())
            radar_flag = in_radar_event or (rmed is not None and np.isfinite(rmed) and rmed <= RADAR_AGREE_DB)
            add(pm, f"winter {s0} -> {s1}", t0, t1, True, radar_flag, np.median(d[pm]), rmed)
            covered |= pm

    if radar_loss is not None:                     # radar-only strict events
        for pm in radar_only_patches(radar_loss, covered):
            t_det = times[int(np.median(radar_loss[pm]))]
            add(pm, f"radar {t_det.date().isoformat()}", t_det - pd.Timedelta(days=180), t_det,
                False, True, None, None, extra_source="strict radar detector")

    gdf = gpd.GeoDataFrame(records, geometry=geoms, crs=crs)
    gdf.insert(0, "alert_id", [f"FA-{k + 1:04d}" for k in range(len(gdf))])
    return gdf


def write_outputs(gdf):
    config.VECTORS_DIR.mkdir(parents=True, exist_ok=True)
    config.OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
    gdf.to_crs(4326).to_file(config.VECTORS_DIR / "forest_alerts.geojson", driver="GeoJSON")
    gdf.drop(columns="geometry").to_csv(config.OUTPUTS_DIR / "forest_alerts.csv", index=False)
    summary = {
        "total_alerts": int(len(gdf)),
        "total_area_ha": round(float(gdf.area_ha.sum()), 2) if len(gdf) else 0.0,
        "by_tier": gdf.tier.value_counts().to_dict(),
        "by_cause": gdf.cause.value_counts().to_dict(),
        "by_period": {p: {"alerts": int(len(g)), "high": int((g.tier == "high").sum()),
                          "fire": int((g.cause == "fire").sum()), "area_ha": round(float(g.area_ha.sum()), 2),
                          "on_hansen_loss": int((g.hansen_loss_years_nearby != "none").sum())}
                      for p, g in gdf.groupby("period")},
        "settings": {"S2_DNBR_THRESHOLD": S2_DNBR_THRESHOLD, "S2_MIN_PATCH_PX": S2_MIN_PATCH_PX,
                     "RADAR_AGREE_DB": RADAR_AGREE_DB, "FIRE_RADIUS_M": FIRE_RADIUS_M},
    }
    (config.OUTPUTS_DIR / "forest_alerts_summary.json").write_text(json.dumps(summary, indent=2))
    write_kml(gdf.to_crs(4326), config.OUTPUTS_DIR / "forest_alerts.kml")
    return summary


def describe_forest(r):
    """(placemark name, description) for one forest alert row."""
    name = f"{r.alert_id} [{r.tier}] {r.cause}, {r.area_ha} ha"
    desc = (f"Period: {r.period} (between {r.change_after} and {r.change_before}). Sources: {r.sources}. "
            f"dNBR {r.s2_dnbr_median}, radar {r.radar_change_db} dB, fires nearby {r.fires_nearby}. "
            f"Hansen loss nearby (validation only): {r.hansen_loss_years_nearby}.")
    return name, desc


def write_kml(gdf, path, doc_name="OmniSAR forest alerts", describe=describe_forest):
    """gdf in EPSG:4326 with alert_id, tier, lat, lon; describe(row) -> (name, description)."""
    from xml.sax.saxutils import escape
    colours = {"high": "ff0000ff", "medium": "ff00a5ff"}   # KML aabbggrr: red, orange
    pms = []
    for r in gdf.itertuples():
        parts = list(r.geometry.geoms) if r.geometry.geom_type == "MultiPolygon" else [r.geometry]
        polys = "".join("<Polygon><outerBoundaryIs><LinearRing><coordinates>"
                        + " ".join(f"{x:.6f},{y:.6f},0" for x, y in p.exterior.coords)
                        + "</coordinates></LinearRing></outerBoundaryIs></Polygon>" for p in parts)
        name, desc = describe(r)
        pms.append(f"<Placemark><name>{escape(name)}</name><description>{escape(desc)}</description>"
                   f"<styleUrl>#{r.tier}</styleUrl><MultiGeometry><Point><coordinates>{r.lon},{r.lat},0"
                   f"</coordinates></Point>{polys}</MultiGeometry></Placemark>")
    styles = "".join(f'<Style id="{t}"><LineStyle><color>{c}</color><width>3</width></LineStyle>'
                     f'<PolyStyle><fill>0</fill></PolyStyle><IconStyle><color>{c}</color></IconStyle></Style>'
                     for t, c in colours.items())
    path.write_text('<?xml version="1.0" encoding="UTF-8"?><kml xmlns="http://www.opengis.net/kml/2.2">'
                    f"<Document><name>{escape(doc_name)}</name>{styles}{''.join(pms)}</Document></kml>")


if __name__ == "__main__":
    alerts = build_alerts()
    s = write_outputs(alerts)
    print(json.dumps({k: s[k] for k in ("total_alerts", "total_area_ha", "by_tier", "by_cause")}, indent=1))
    for p, v in s["by_period"].items():
        print(f"  {p}: {v}")
