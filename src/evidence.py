"""
Evidence for the alert panel: the radar time series behind an alert and Sentinel-2 before /
after images of it.

Radar series (spec A2). For each band (VV, VH) and date: the median over the alert's pixels of
  value_db      the backscatter itself (dB)
  baseline_db   its same-season baseline: earlier years within +-45 days of the same day of year
                (change_detect.compute_same_season_baseline, the detector's own baseline)
  deviation_db  value minus baseline, minus the median deviation of the reference pixels within
                HALO_PX (2 km) around the alert on that date (weather and soil moisture move a
                whole area together; a clearing or a building moves one spot)
Reference pixels: forest pixels (the detector's forest mask) for forest alerts, every pixel with
data for construction alerts, never the alert's own pixels. The detectors remove the shift over
the whole park or tile, so deviation_db can differ from their numbers by a few tenths of a dB.

Sentinel-2 images (spec A3). Two winters per alert: forest = the winter pair the alert compares;
construction = urban_checks.pick_winters (the latest winter ending >= 60 days before detection,
the latest starting >= 60 days after). Per winter the median of the clear scenes (SCL 4-7):
  false_colour  SWIR2 / NIR / red (bare ground and burn scars pink-brown, vegetation green); on the
                ICT grid, which has no SWIR band, NIR / red / red (vegetation red)
  index         NBR for forest alerts, NDVI for construction alerts (fixed colour ranges, so two
                winters compare directly)
No true-colour images: the stored scenes hold no blue or green band (the viewer's satellite
basemap gives true colour).

Areas: park (forest cube + s2_scenes), urban (FAST test area cube + s2_scenes_urban) and ict (the
preprocessed ICT GeoTIFFs + s2_scenes_ict; on demand only, those alerts are not in the database).

Database alerts are precomputed into alert_series / alert_images (PNG files in outputs/evidence/):
Run: python src/evidence.py           (alerts without evidence yet)
     python src/evidence.py --all     (recompute everything)
"""
import argparse
import io
import json
import sys
import warnings
from datetime import date
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402

HALO_PX = 100                 # 2 km of reference pixels around the alert
MAX_REFERENCE_PX = 4000       # random sample (seed 0) of them for the per-date median shift
CHIP_MIN_PX, CHIP_OUT_PX = 32, 256
EVIDENCE_DIR = config.OUTPUTS_DIR / "evidence"
AREAS = {
    "park": {"radar": config.STACKED_DIR / "timeseries_cube.nc", "s2": config.STACKED_DIR / "s2_scenes",
             "reference": "forest"},
    "urban": {"radar": config.URBAN_CUBE_PATH, "s2": config.STACKED_DIR / "s2_scenes_urban", "reference": "all"},
    "ict": {"radar": config.STACKED_DIR / "preprocessed_ict", "s2": config.STACKED_DIR / "s2_scenes_ict",
            "reference": "all"},
}
REFERENCE_TEXT = {"forest": "forest pixels within 2 km", "all": "all pixels with data within 2 km"}
INDEX_RANGE = {"nbr": (-0.3, 0.7), "ndvi": (-0.1, 0.7)}
REFLECTANCE_MAX = 3000        # DN for a full-brightness channel in the false-colour images
_CACHE = {}


def _nanmedian(a, axis):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return np.nanmedian(a, axis=axis)


def _round(a, nd=2):
    return [None if not np.isfinite(v) else round(float(v), nd) for v in a]


# ----------------------------------------------------------------------------- radar sources
class RadarSource:
    """One radar grid: a cube (park, urban) or the preprocessed ICT GeoTIFFs."""

    def __init__(self, area, path=None):
        import pandas as pd
        self.area = area
        self.path = Path(path or AREAS[area]["radar"])
        self.reference = AREAS.get(area, {}).get("reference", "all")
        if self.path.suffix == ".nc":
            import stack
            with stack.open_cube(self.path) as ds:
                self.transform, self.crs = ds["VV"].rio.transform(), ds["VV"].rio.crs
                self.shape = (ds.sizes["y"], ds.sizes["x"])
                self.times = pd.to_datetime(ds.time.values)
            self.files = None
        else:
            import rasterio

            import stack
            self.files = stack.collect_preprocessed_files(self.path)
            dates = sorted(self.files)
            if not dates:
                raise FileNotFoundError(f"no preprocessed dates in {self.path}")
            self.times = pd.to_datetime(dates, format="%Y%m%d")
            self.dates = dates
            with rasterio.open(self.files[dates[0]]["VV"]) as s:
                self.transform, self.crs, self.shape = s.transform, s.crs, (s.height, s.width)
        self._forest = None

    def read(self, band, r0, r1, c0, c1):
        """(time, rows, cols) float32 dB, NaN where there is no data."""
        if self.files is None:
            import stack
            with stack.open_cube(self.path) as ds:
                a = ds[band].isel(y=slice(r0, r1), x=slice(c0, c1)).values.astype("float32")
        else:
            import rasterio
            from rasterio.windows import Window
            win = Window(c0, r0, c1 - c0, r1 - r0)
            a = np.empty((len(self.dates), r1 - r0, c1 - c0), "float32")
            for k, d in enumerate(self.dates):
                with rasterio.open(self.files[d][band]) as s:
                    a[k] = s.read(1, window=win)
        a[~np.isfinite(a) | (a <= config.DB_FLOOR)] = np.nan
        return a

    def reference_mask(self, r0, r1, c0, c1):
        if self.reference != "forest":
            return np.ones((r1 - r0, c1 - c0), bool)
        if self._forest is None:
            import rasterio

            import change_detect as cd
            import stack
            with rasterio.open(config.FOREST_MASK_PATH) as src, stack.open_cube(self.path) as ds:
                aligned = cd.align_forest_mask(src.read(1), src.transform, src.crs, ds["VH"].isel(time=0))
                self._forest = np.asarray(getattr(aligned, "values", aligned)) == 1
        return self._forest[r0:r1, c0:c1]


def radar_source(area):
    key = ("radar", area)
    if key not in _CACHE:
        _CACHE[key] = RadarSource(area)
    return _CACHE[key]


def _window(geom, transform, shape, halo):
    """Pixel window (r0, r1, c0, c1) of geom's bounds plus halo, clipped to the grid."""
    from rasterio.transform import rowcol
    minx, miny, maxx, maxy = geom.bounds
    rows, cols = rowcol(transform, [minx, maxx], [maxy, miny])
    r0, r1 = max(min(rows) - halo, 0), min(max(rows) + 1 + halo, shape[0])
    c0, c1 = max(min(cols) - halo, 0), min(max(cols) + 1 + halo, shape[1])
    if r0 >= r1 or c0 >= c1:
        raise ValueError("the alert lies outside this grid")
    return r0, r1, c0, c1


def _patch(geom, transform, shape):
    from rasterio.features import rasterize
    m = rasterize([(geom, 1)], out_shape=shape, transform=transform, fill=0, dtype="uint8").astype(bool)
    if not m.any():                       # an outline smaller than a pixel
        m = rasterize([(geom, 1)], out_shape=shape, transform=transform, fill=0, dtype="uint8",
                      all_touched=True).astype(bool)
    return m


def _to_grid(geom_4326, crs):
    import geopandas as gpd
    return gpd.GeoSeries([geom_4326], crs=4326).to_crs(crs).iloc[0]


def series_from_arrays(arrays, times, patch, reference):
    """arrays: {band: (time, h, w) dB}; patch / reference: (h, w) bool -> the series dict per band."""
    import pandas as pd
    import xarray as xr

    import change_detect as cd
    out = {}
    rng = np.random.default_rng(0)
    for band, arr in arrays.items():
        ref = np.flatnonzero((reference & (np.isfinite(arr).mean(axis=0) > 0.8)).ravel())
        if len(ref) > MAX_REFERENCE_PX:            # the median shift needs a sample, not every pixel
            ref = np.sort(rng.choice(ref, MAX_REFERENCE_PX, replace=False))
        pix = np.flatnonzero(patch.ravel())
        cols = arr.reshape(len(arr), -1)[:, np.concatenate([pix, ref])]          # (time, n)
        da = xr.DataArray(cols, dims=("time", "px"), coords={"time": pd.to_datetime(times)})
        base = cd.compute_same_season_baseline(da).values
        dev = cols - base
        shift = _nanmedian(dev[:, len(pix):], axis=1) if len(ref) else np.zeros(len(arr))
        dev = dev - shift[:, None]
        n = len(pix)
        out[band] = {"value_db": _round(_nanmedian(cols[:, :n], axis=1)),
                     "baseline_db": _round(_nanmedian(base[:, :n], axis=1)),
                     "deviation_db": _round(_nanmedian(dev[:, :n], axis=1))}
    return out


def radar_series(area, geom_4326, bands=("VV", "VH"), halo=HALO_PX, source=None):
    """{"dates", "pixels", "area", "reference", "bands": {band: {...}}} for one alert outline."""
    from scipy import ndimage
    src = source or radar_source(area)
    g = _to_grid(geom_4326, src.crs)
    r0, r1, c0, c1 = _window(g, src.transform, src.shape, halo)
    from rasterio.windows import Window
    from rasterio.windows import transform as wtransform
    tr = wtransform(Window(c0, r0, c1 - c0, r1 - r0), src.transform)
    patch = _patch(g, tr, (r1 - r0, c1 - c0))
    ref = src.reference_mask(r0, r1, c0, c1) & ~ndimage.binary_dilation(patch, iterations=3)
    arrays = {b: src.read(b, r0, r1, c0, c1) for b in bands}
    return {"dates": [t.date().isoformat() for t in src.times], "pixels": int(patch.sum()), "area": area,
            "reference": REFERENCE_TEXT[src.reference],
            "bands": series_from_arrays(arrays, src.times, patch, ref)}


# ----------------------------------------------------------------------------- Sentinel-2 images
def load_s2(area, scene_dir=None):
    """{winter_year: [(date, {band: array})]} from the manifest of the area's scene folder."""
    import fetch_s2_dry
    scene_dir = Path(scene_dir or AREAS[area]["s2"])
    key = ("s2", str(scene_dir))
    if key in _CACHE:
        return _CACHE[key]
    scenes = {}
    for season, dates in fetch_s2_dry.load_manifest(scene_dir).items():
        items = []
        for d in dates:
            f = scene_dir / f"{d}.npz"
            if f.exists():
                with np.load(f) as z:
                    items.append((d, {k: z[k] for k in z.files}))
        if items:
            scenes[int(season[:4])] = items
    _CACHE[key] = scenes
    return scenes


def winter_of(day):
    """Winter season year of a date: Nov-Dec 2024 and Jan-Feb 2025 are both winter 2024."""
    d = date.fromisoformat(str(day)[:10])
    return d.year if d.month >= 7 else d.year - 1


def composite(items, rows=slice(None), cols=slice(None)):
    """Median of the clear (SCL 4-7) observations per band over one winter's scenes, as float32."""
    import urban_checks as uc
    bands = [b for b in ("red", "nir", "nir08", "swir22") if b in items[0][1]]
    stack_ = {b: [] for b in bands}
    for _, z in items:
        ok = np.isin(z["scl"][rows, cols], uc.VALID_SCL)
        for b in bands:
            a = z[b][rows, cols].astype("float32")
            stack_[b].append(np.where(ok & (a > 0), a, np.nan))
    out = {b: _nanmedian(np.stack(v), axis=0) for b, v in stack_.items()}
    out["nir"] = out.get("nir", out.get("nir08"))
    return out


def winters_for(alert_type, detected, window_start, scenes):
    """(before_year, after_year) for one alert, either None if that winter has no scenes."""
    import urban_checks as uc
    if alert_type == "forest":
        b, a = winter_of(window_start) if window_start else None, winter_of(detected)
        return (b if b in scenes else None), (a if a in scenes else None)
    meta = {y: {"first": min(d for d, _ in it), "last": max(d for d, _ in it)} for y, it in scenes.items()}
    return uc.pick_winters(detected, meta)


def _png(rgb, mask, up):
    """uint8 (h, w, 3) -> PNG bytes, upscaled by `up` with the outline drawn white."""
    from PIL import Image
    from scipy import ndimage
    big = np.kron(rgb, np.ones((up, up, 1), dtype="uint8"))
    m = np.kron(mask.astype("uint8"), np.ones((up, up), dtype="uint8")).astype(bool)
    edge = m & ~ndimage.binary_erosion(m, iterations=2)
    big[edge] = 255
    buf = io.BytesIO()
    Image.fromarray(big).save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render(comp, kind, index_name, mask, up):
    """PNG bytes of one composite: kind 'false_colour' or 'index'."""
    import matplotlib
    nodata = np.array([200, 200, 200], "uint8")
    if kind == "false_colour":
        chans = ("swir22", "nir", "red") if "swir22" in comp else ("nir", "red", "red")
        rgb = np.stack([comp[c] for c in chans], axis=-1) / REFLECTANCE_MAX
        bad = ~np.isfinite(rgb).all(axis=-1)
        rgb = (np.clip(np.nan_to_num(rgb), 0, 1) * 255).astype("uint8")
    else:
        other = comp["swir22"] if index_name == "nbr" else comp["red"]
        with np.errstate(all="ignore"):
            v = (comp["nir"] - other) / (comp["nir"] + other)
        lo, hi = INDEX_RANGE[index_name]
        bad = ~np.isfinite(v)
        rgb = (matplotlib.colormaps["RdYlGn"](np.clip((np.nan_to_num(v) - lo) / (hi - lo), 0, 1))[..., :3] * 255).astype("uint8")
    rgb[bad] = nodata
    return _png(rgb, mask, up)


def _grid_of(area):
    if area == "ict":
        src = radar_source("ict")
        return src.transform, src.crs, src.shape
    import fetch_s2_dry
    crs, tr, shape = fetch_s2_dry.grid_of(cube_path=AREAS[area]["radar"])
    return tr, crs, shape


def s2_images(area, alert_type, geom_4326, detected, window_start=None, scenes=None, grid=None):
    """[(role, kind, winter, png_bytes, meta)] for the before / after winters of one alert."""
    from rasterio.windows import Window
    from rasterio.windows import transform as wtransform
    scenes = load_s2(area) if scenes is None else scenes
    if not scenes:
        return []
    tr, crs, shape = grid or _grid_of(area)
    g = _to_grid(geom_4326, crs)
    r0, r1, c0, c1 = _window(g, tr, shape, 0)
    side = max(r1 - r0, c1 - c0)
    side = max(CHIP_MIN_PX, int(side * 2.2))
    rc, cc = (r0 + r1) // 2, (c0 + c1) // 2
    r0, c0 = max(rc - side // 2, 0), max(cc - side // 2, 0)
    r1, c1 = min(r0 + side, shape[0]), min(c0 + side, shape[1])
    wtr = wtransform(Window(c0, r0, c1 - c0, r1 - r0), tr)
    mask = _patch(g, wtr, (r1 - r0, c1 - c0))
    up = max(1, int(np.ceil(CHIP_OUT_PX / max(r1 - r0, c1 - c0))))
    index_name = "nbr" if (alert_type == "forest" and "swir22" in next(iter(scenes.values()))[0][1]) else "ndvi"
    before, after = winters_for(alert_type, detected, window_start, scenes)
    out = []
    import geopandas as gpd
    from rasterio.transform import array_bounds
    from shapely.geometry import box
    bounds = list(gpd.GeoSeries([box(*array_bounds(r1 - r0, c1 - c0, wtr))], crs=crs).to_crs(4326).total_bounds.round(6))
    for role, year in (("before", before), ("after", after)):
        if year is None:
            continue
        comp = composite(scenes[year], slice(r0, r1), slice(c0, c1))
        meta = {"winter": int(year), "scenes": [d for d, _ in scenes[year]], "bounds_4326": [float(b) for b in bounds],
                "index": index_name, "pixel_m": abs(tr.a)}
        for kind in ("false_colour", "index"):
            m = {**meta, "bands": ("SWIR2/NIR/red" if "swir22" in comp else "NIR/red/red") if kind == "false_colour"
                 else index_name.upper()}
            out.append((role, kind, int(year), render(comp, kind, index_name, mask, up), m))
    return out


# ----------------------------------------------------------------------------- database precompute
def area_of(alert_type, origin=None):
    """Database alerts: forest alerts lie on the park grid, construction alerts on the test area's,
    alerts the admin promoted from the ICT-wide layer (origin 'ict') on the ICT grid."""
    if origin == "ict":
        return "ict"
    return "park" if alert_type == "forest" else "urban"


def precompute(con, force=False, progress=True, only=None):
    """Radar series and Sentinel-2 images for active database alerts that lack them (only = IDs)."""
    from shapely import wkt

    import omnisar_db as db
    rows = con.execute("SELECT alert_id, alert_type, detected, window_start, geom_wkt, origin FROM alerts "
                       "WHERE active=1").fetchall()
    if only is not None:
        rows = [r for r in rows if r["alert_id"] in set(only)]
    have_s = {r[0] for r in con.execute("SELECT DISTINCT alert_id FROM alert_series")}
    have_i = {r[0] for r in con.execute("SELECT DISTINCT alert_id FROM alert_images")}
    made = {"series": 0, "images": 0, "failed": []}
    for k, r in enumerate(rows, 1):
        g = wkt.loads(r["geom_wkt"])
        area = area_of(r["alert_type"], r["origin"])
        try:
            if force or r["alert_id"] not in have_s:
                s = radar_series(area, g)
                for band, v in s["bands"].items():
                    payload = {k_: s[k_] for k_ in ("dates", "pixels", "area", "reference")} | v
                    con.execute("INSERT OR REPLACE INTO alert_series VALUES (?,?,?,?)",
                                (r["alert_id"], band, json.dumps(payload), db.now()))
                made["series"] += 1
            if force or r["alert_id"] not in have_i:
                d = EVIDENCE_DIR / r["alert_id"]
                d.mkdir(parents=True, exist_ok=True)
                con.execute("DELETE FROM alert_images WHERE alert_id=?", (r["alert_id"],))
                for role, kind, year, png, meta in s2_images(area, r["alert_type"], g, r["detected"], r["window_start"]):
                    p = d / f"{role}_{kind}.png"
                    p.write_bytes(png)
                    con.execute("INSERT OR REPLACE INTO alert_images VALUES (?,?,?,?,?,?,?)",
                                (r["alert_id"], role, kind, year, str(p.relative_to(config.OUTPUTS_DIR)),
                                 json.dumps(meta), db.now()))
                made["images"] += 1
            con.commit()
        except Exception as e:                      # one bad outline must not stop the rest
            made["failed"].append((r["alert_id"], f"{type(e).__name__}: {e}"))
        if progress and k % 25 == 0:
            print(f"  {k}/{len(rows)} alerts")
    return made


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--all", action="store_true", help="recompute evidence that already exists")
    a = ap.parse_args()
    import omnisar_db
    m = precompute(omnisar_db.connect(), force=a.all)
    print(json.dumps({k: (v if k != "failed" else v[:10]) for k, v in m.items()}, indent=1))
