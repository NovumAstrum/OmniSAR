"""
Sentinel-1 and Sentinel-2 images as map layers for the viewer (one WebP image per date, warped to
Web Mercator so it lines up with the basemap; transparent where there is no data). WebP, not PNG:
the ICT NDVI image is 10 MB as PNG and 1.4 MB as WebP (quality 85, alpha kept).

  s1  one radar date, VV or VH in dB on a fixed grey stretch (S1_STRETCH), so dates compare
  s2  one optical scene: false colour (SWIR2/NIR/red; NIR/red/red on the ICT grid) or NDVI;
      clouds, shadows and no-data (SCL outside 4-7) are transparent

Areas: park (forest cube, s2_scenes), urban (FAST test area), ict (all of ICT outside the park:
preprocessed GeoTIFFs, s2_scenes_ict). Images are cached in outputs/imagery/<area>/ the first time
they are asked for; delete the folder to rebuild.

get(...) -> (webp, [[south, west], [north, east]]): the box in degrees to place the image in
(Leaflet imageOverlay / MapLibre image source, whose corners are the same box).
"""
import io
import json
import re
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402
import evidence  # noqa: E402

CACHE_DIR = config.OUTPUTS_DIR / "imagery"
S1_STRETCH = {"VV": (-22.0, 2.0), "VH": (-28.0, -6.0)}
NDVI_RANGE = (-0.1, 0.8)
WEB_MERCATOR = "EPSG:3857"


def s1_dates(area):
    try:
        return [t.date().isoformat() for t in evidence.radar_source(area).times]
    except FileNotFoundError:
        return []


def s2_dates(area):
    """Dates from the scene manifest; the scenes themselves are not opened (loading them all to
    list the dates took ~29 s at start-up for ICT)."""
    import fetch_s2_dry
    scene_dir = Path(evidence.AREAS[area]["s2"])
    return sorted(d for dates in fetch_s2_dry.load_manifest(scene_dir).values() for d in dates
                  if (scene_dir / f"{d}.npz").exists())


def _s1_array(area, day, band):
    src = evidence.radar_source(area)
    dates = s1_dates(area)
    if day not in dates:
        raise KeyError(f"no radar scene on {day} for {area}")
    k = dates.index(day)
    if src.files is None:
        import stack
        with stack.open_cube(src.path) as ds:
            a = ds[band].isel(time=k).values.astype("float32")
    else:
        import rasterio
        with rasterio.open(src.files[src.dates[k]][band]) as s:
            a = s.read(1).astype("float32")
    a[~np.isfinite(a) | (a <= config.DB_FLOOR)] = np.nan
    return a, src.transform, src.crs


def _s2_scene(area, day):
    for items in evidence.load_s2(area).values():
        for d, z in items:
            if d == day:
                return z
    raise KeyError(f"no Sentinel-2 scene on {day} for {area}")


def _grid(area):
    return evidence._grid_of(area)


def _warp(bands, transform, crs, resampling="nearest"):
    """[(h, w) float32 with NaN] -> ([warped arrays], dst_transform, (h, w)) in Web Mercator."""
    from rasterio.enums import Resampling
    from rasterio.transform import array_bounds
    from rasterio.warp import calculate_default_transform, reproject
    h, w = bands[0].shape
    west, south, east, north = array_bounds(h, w, transform)
    dst_tr, dw, dh = calculate_default_transform(crs, WEB_MERCATOR, w, h, left=west, bottom=south,
                                                 right=east, top=north)
    out = []
    for b in bands:
        dst = np.full((dh, dw), np.nan, "float32")
        reproject(b, dst, src_transform=transform, src_crs=crs, dst_transform=dst_tr, dst_crs=WEB_MERCATOR,
                  src_nodata=np.nan, dst_nodata=np.nan, resampling=getattr(Resampling, resampling))
        out.append(dst)
    return out, dst_tr, (dh, dw)


def _bounds_of(dst_tr, shape):
    """[[south, west], [north, east]] in degrees of a Web Mercator grid."""
    from pyproj import Transformer
    from rasterio.transform import array_bounds
    west_m, south_m, east_m, north_m = array_bounds(*shape, dst_tr)
    to_ll = Transformer.from_crs(WEB_MERCATOR, 4326, always_xy=True)
    w, s = to_ll.transform(west_m, south_m)
    e, n = to_ll.transform(east_m, north_m)
    return [[round(s, 6), round(w, 6)], [round(n, 6), round(e, 6)]]


WEBP_QUALITY = 85


def _encode(rgb, alpha):
    from PIL import Image
    buf = io.BytesIO()
    Image.fromarray(np.dstack([rgb, alpha]).astype("uint8"), "RGBA").save(buf, format="WEBP", quality=WEBP_QUALITY,
                                                                          method=6)
    return buf.getvalue()


def render_s1(area, day, band="VV"):
    a, tr, crs = _s1_array(area, day, band)
    (w,), dtr, shape = _warp([a], tr, crs)
    lo, hi = S1_STRETCH[band]
    g = (np.clip((np.nan_to_num(w, nan=lo) - lo) / (hi - lo), 0, 1) * 255).astype("uint8")
    return _encode(np.dstack([g, g, g]), np.where(np.isfinite(w), 255, 0)), _bounds_of(dtr, shape)


def render_s2(area, day, kind="false_colour"):
    import matplotlib

    import urban_checks as uc
    z = _s2_scene(area, day)
    tr, crs, _ = _grid(area)
    ok = np.isin(z["scl"], uc.VALID_SCL)
    nir = (z["nir"] if "nir" in z else z["nir08"]).astype("float32")
    red = z["red"].astype("float32")
    if kind == "false_colour":
        chans = [z["swir22"].astype("float32"), nir, red] if "swir22" in z else [nir, red, red]
        chans = [np.where(ok, c, np.nan) for c in chans]
        warped, dtr, shape = _warp(chans, tr, crs)
        rgb = np.dstack([(np.clip(np.nan_to_num(c) / evidence.REFLECTANCE_MAX, 0, 1) * 255) for c in warped])
        alpha = np.where(np.isfinite(warped[0]), 255, 0)
    elif kind == "ndvi":
        with np.errstate(all="ignore"):
            v = np.where(ok & (red > 0) & (nir > 0), (nir - red) / (nir + red), np.nan)
        (w,), dtr, shape = _warp([v.astype("float32")], tr, crs)
        lo, hi = NDVI_RANGE
        rgb = matplotlib.colormaps["RdYlGn"](np.clip((np.nan_to_num(w) - lo) / (hi - lo), 0, 1))[..., :3] * 255
        alpha = np.where(np.isfinite(w), 255, 0)
    else:
        raise ValueError("kind must be false_colour or ndvi")
    return _encode(rgb, alpha), _bounds_of(dtr, shape)


KINDS = {"s1": tuple(S1_STRETCH), "s2": ("false_colour", "ndvi")}
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def get(area, sensor, day, kind, cache_dir=CACHE_DIR):
    """(webp_bytes, bounds), from the cache when it is there. Every part of the file name is
    checked first: they come from the URL."""
    if area not in evidence.AREAS:
        raise KeyError(f"unknown area {area!r}")
    if sensor not in KINDS:
        raise KeyError("sensor must be s1 or s2")
    if kind not in KINDS[sensor]:
        raise KeyError(f"kind for {sensor} must be one of {KINDS[sensor]}")
    if not DAY_RE.match(str(day)):
        raise KeyError("date must be YYYY-MM-DD")
    d = Path(cache_dir) / area
    stem = d / f"{sensor}_{day}_{kind}"
    png, meta = stem.with_suffix(".webp"), stem.with_suffix(".json")
    if png.exists() and meta.exists():
        return png.read_bytes(), json.loads(meta.read_text())["bounds"]
    data, bounds = (render_s1 if sensor == "s1" else render_s2)(area, day, kind)
    d.mkdir(parents=True, exist_ok=True)
    png.write_bytes(data)
    meta.write_text(json.dumps({"bounds": bounds}))
    return data, bounds


def catalogue():
    """{area: {"s1": {"dates", "kinds"}, "s2": {...}}} for the viewer's layer menu."""
    out = {}
    for area in evidence.AREAS:
        out[area] = {"s1": {"dates": s1_dates(area), "kinds": list(KINDS["s1"])},
                     "s2": {"dates": s2_dates(area), "kinds": list(KINDS["s2"])}}
    return out


# ----------------------------------------------------------------------------- Hansen loss (reference, admin only)
HANSEN_DIR = config.DATA_DIR / "reference" / "hansen_gfc"
HANSEN_RECENT = 2022            # first year of the Sentinel record: loss from here on is drawn dark
HANSEN_COLOURS = {"recent": (37, 74, 196, 230), "older": (143, 168, 232, 150)}
HANSEN_AREAS = {"park": config.AOI_PATH, "ict": config.CROP_AOI_PATH}


def hansen_tile():
    tiles = sorted(HANSEN_DIR.glob("Hansen_GFC-*_lossyear_*.tif"))
    if not tiles:
        raise FileNotFoundError("no Hansen lossyear tile in data/reference/hansen_gfc (python src/validate.py fetches it)")
    return tiles[-1]                                  # newest version


def render_hansen(area):
    """Hansen Global Forest Change loss pixels inside the area's box, in two shades: loss since
    HANSEN_RECENT (dark) and earlier loss (light). Returns (webp, bounds, meta)."""
    import geopandas as gpd
    import rasterio
    from rasterio.windows import from_bounds
    tile = hansen_tile()
    w, s, e, n = gpd.read_file(HANSEN_AREAS[area]).to_crs(4326).total_bounds
    with rasterio.open(tile) as src:
        win = from_bounds(w, s, e, n, src.transform).round_offsets().round_lengths()
        code = src.read(1, window=win).astype("float32")
        tr, crs = src.window_transform(win), src.crs
    year = np.where(code > 0, code + 2000, np.nan).astype("float32")
    (wy,), dtr, shape = _warp([year], tr, crs)
    rgba = np.zeros(shape + (4,), "uint8")
    for key, sel in (("older", wy < HANSEN_RECENT), ("recent", wy >= HANSEN_RECENT)):
        rgba[np.nan_to_num(sel, nan=False).astype(bool)] = HANSEN_COLOURS[key]
    data = _encode(rgba[..., :3], rgba[..., 3])
    years = sorted({int(v) for v in np.unique(year[np.isfinite(year)])})
    meta = {"tile": tile.name, "recent_from": HANSEN_RECENT, "years": [years[0], years[-1]] if years else None}
    return data, _bounds_of(dtr, shape), meta


def get_hansen(area, cache_dir=None):
    if area not in HANSEN_AREAS:
        raise KeyError(f"area must be one of {list(HANSEN_AREAS)}")
    d = Path(cache_dir or CACHE_DIR) / "hansen"
    img, meta_p = d / f"{area}.webp", d / f"{area}.json"
    tile = hansen_tile()
    if img.exists() and meta_p.exists() and json.loads(meta_p.read_text()).get("tile") == tile.name:
        m = json.loads(meta_p.read_text())
        return img.read_bytes(), m["bounds"], m
    data, bounds, meta = render_hansen(area)
    d.mkdir(parents=True, exist_ok=True)
    img.write_bytes(data)
    meta_p.write_text(json.dumps({**meta, "bounds": bounds}))
    return data, bounds, {**meta, "bounds": bounds}
