"""
Sentinel-2 L2A early-winter scenes over the park, read straight onto the radar cube's 20 m
grid (same CRS, EPSG:32643). Public COGs on AWS via Earth Search; no key, no credits.

Per winter (Nov-Dec of each year) it keeps the 3 clearest scenes, preferring dates closest to
1 December, so every year is compared at a similar sun angle and vegetation stage. (Before
2026-11-24 it took the 3 clearest Nov-Feb scenes, which gave 2023-24 Dec 31 / Jan 10 / Feb 9
against Nov scenes in other years.)

Writes one data/stacked/s2_scenes/<date>.npz per scene (red, nir, swir22, scl on the cube grid)
and data/stacked/s2_scenes/selected.json ({season: [dates]}) -- readers must use only the
dates listed there. Resumable: skips scenes already saved.

--ict (all of ICT, for src/urban_checks.py): the grid of data/stacked/preprocessed_ict, output
data/stacked/s2_scenes_ict. Reads 20 m data only -- red (B04) from its 20 m COG overview, nir08
(B8A, native 20 m) instead of B08, scl -- and stores uint16: about a quarter of the full-resolution
download (~37 s per scene on 2026-11-26, where one full 10 m band timed out). Readers cast to
float before any arithmetic (uint16 differences wrap around).

--manifest FILE (a selected.json from an earlier run, e.g. reproduce/manifests/s2_scenes.json):
fetch exactly the dates listed there instead of choosing the clearest scenes again. That is how a
new machine gets the scenes behind the committed results.

Run: python src/fetch_s2_dry.py   (needs the cube from stack.py)
     python src/fetch_s2_dry.py --urban | --ict
     python src/fetch_s2_dry.py --manifest reproduce/manifests/s2_scenes.json
"""
import json
import sys
import time
from datetime import date
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402

OUT_DIR = config.STACKED_DIR / "s2_scenes"
MANIFEST = OUT_DIR / "selected.json"
TILE = "43SCT"                       # Sentinel-2 tile covering the whole park
FIRST_WINTER = 2021
# The current winter counts once its first clear scenes exist (from mid-November): that is what
# makes the newest fire season (e.g. 2026) show up in the alerts.
_today = date.today()
LAST_WINTER = _today.year if (_today.month, _today.day) >= (11, 15) else _today.year - 1
MAX_CLOUD = 5.0
CLEAR_CLOUD = 1.0                    # scenes under this count as "clear"; prefer them
TARGET_MONTH_DAY = (12, 1)
PER_SEASON = 3
# stored name -> (STAC asset, resampling, COG overview level or None for full resolution)
DEFAULT_BANDS = {"red": ("red", "average", None), "nir": ("nir", "average", None),
                 "swir22": ("swir22", "average", None), "scl": ("scl", "mode", None)}
ICT_BANDS = {"red": ("red", "average", 0), "nir08": ("nir08", "average", None), "scl": ("scl", "mode", None)}
ICT_OUT_DIR = config.STACKED_DIR / "s2_scenes_ict"


def season_name(year):
    return f"{year}-{year + 1}"


def select_scenes(candidates, year, k=PER_SEASON):
    """
    candidates: list of (date_str 'YYYY-MM-DD', cloud_cover, payload) for one Nov-Dec window.
    Returns up to k payloads: clear scenes (< CLEAR_CLOUD %) first, closest to 1 December
    first; then hazier ones, least cloudy first (a few days matter less than cloud). One scene
    per date (duplicates from reprocessing dropped).
    """
    target = date(year, *TARGET_MONTH_DAY)
    best_per_date = {}
    for d, cloud, payload in candidates:
        if cloud >= MAX_CLOUD:
            continue
        if d not in best_per_date or cloud < best_per_date[d][0]:
            best_per_date[d] = (cloud, payload)

    def rank(item):
        d, (cloud, _) = item
        days = abs((date.fromisoformat(d) - target).days)
        return (0, days, cloud) if cloud < CLEAR_CLOUD else (1, cloud, days)

    return [payload for _, (_, payload) in sorted(best_per_date.items(), key=rank)[:k]]


def pick_dates(candidates, dates):
    """
    candidates as for select_scenes. The scene for each date in dates (the least cloudy when a
    date has several, as select_scenes keeps), in date order; no cloud limit, since these dates
    were chosen before. Dates with no scene are left out.
    """
    best = {}
    for d, cloud, payload in candidates:
        if d in dates and (d not in best or cloud < best[d][0]):
            best[d] = (cloud, payload)
    return [best[d][1] for d in sorted(best)]


def load_manifest(out_dir=None):
    m = Path(out_dir) / "selected.json" if out_dir else MANIFEST
    return json.loads(m.read_text()) if m.exists() else {}


def listed_scenes(out_dir=None):
    """The scene files selected.json lists, in date order. Other .npz files in the folder (left by
    an older selection rule) are ignored: they are not in the data pack either."""
    out_dir = Path(out_dir or OUT_DIR)
    dates = sorted(d for ds in load_manifest(out_dir).values() for d in ds)
    return [out_dir / f"{d}.npz" for d in dates if (out_dir / f"{d}.npz").exists()]


def remove_offset(a, offset, store_dtype="float32"):
    """Reflectance DN minus the L2A offset, clipped at 0, as float32 or uint16."""
    if store_dtype == "uint16":
        return np.clip(a.astype("int32") - offset, 0, 65535).astype("uint16")
    return np.clip(a.astype("float32") - offset, 0, None)


def grid_of(cube_path=None, grid_path=None):
    """(crs, transform, (height, width)) of a GeoTIFF (grid_path) or of the cube."""
    if grid_path:
        import rasterio
        with rasterio.open(grid_path) as s:
            return s.crs, s.transform, (s.height, s.width)
    import stack
    with stack.open_cube(cube_path) as ds:
        g = ds["VH"].isel(time=0)
        return g.rio.crs, g.rio.transform(), g.shape


def main(cube_path=None, out_dir=None, area_path=None, grid_path=None, bands=None, store_dtype="float32",
         fixed=None):
    """fixed: {season: [dates]} to fetch exactly those scenes (see --manifest); None chooses them."""
    import pystac_client
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.vrt import WarpedVRT

    import geopandas as gpd

    out_dir = Path(out_dir or OUT_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    dst_crs, dst_tr, (h, w) = grid_of(cube_path, grid_path)
    bands = bands or DEFAULT_BANDS

    cat = pystac_client.Client.open("https://earth-search.aws.element84.com/v1")
    area = gpd.read_file(area_path).to_crs(4326) if area_path else config.load_aoi()
    bbox = list(area.total_bounds)
    picked, manifest = [], {}
    years = sorted(int(s[:4]) for s in fixed) if fixed is not None else range(FIRST_WINTER, LAST_WINTER + 1)
    for y in years:
        want = fixed.get(season_name(y), []) if fixed is not None else None
        items = [it for it in cat.search(collections=["sentinel-2-l2a"], bbox=bbox,
                                         datetime=f"{y}-11-01/{y}-12-31",
                                         query=None if fixed is not None else {"eo:cloud_cover": {"lt": MAX_CLOUD}},
                                         max_items=200).items() if f"_{TILE}_" in it.id]
        cands = [(it.properties["datetime"][:10], it.properties["eo:cloud_cover"], it) for it in items]
        chosen = pick_dates(cands, set(want)) if fixed is not None else select_scenes(cands, y)
        manifest[season_name(y)] = sorted(it.properties["datetime"][:10] for it in chosen)
        if fixed is not None and manifest[season_name(y)] != sorted(want):
            print(f"  {season_name(y)}: not found on Earth Search: "
                  f"{sorted(set(want) - set(manifest[season_name(y)]))}", flush=True)
        picked += [(season_name(y), it) for it in chosen]
    print("selected:", manifest, flush=True)

    with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif",
                      GDAL_HTTP_MAX_RETRY="5", GDAL_HTTP_RETRY_DELAY="5",
                      # without these a stalled connection hangs forever (seen 2026-11-23)
                      GDAL_HTTP_TIMEOUT="60", GDAL_HTTP_CONNECTTIMEOUT="30",
                      GDAL_HTTP_LOW_SPEED_TIME="60", GDAL_HTTP_LOW_SPEED_LIMIT="1000"):
        for season, it in picked:
            d = it.properties["datetime"][:10]
            f = out_dir / f"{d}.npz"
            if f.exists():
                continue
            arrs = None
            for attempt in range(1, 5):            # flaky connections truncate tiles mid-read
                try:
                    arrs = {}
                    for name, (asset, rs, ovr) in bands.items():
                        kw = {} if ovr is None else {"overview_level": ovr}
                        with rasterio.open(it.assets[asset].href, **kw) as src, \
                                WarpedVRT(src, crs=dst_crs, transform=dst_tr, width=w, height=h,
                                          resampling=Resampling[rs]) as vrt:
                            arrs[name] = vrt.read(1)
                    break
                except rasterio.errors.RasterioIOError as e:
                    print(f"  {d}: read failed (attempt {attempt}/4): {str(e)[:80]}", flush=True)
                    arrs = None
                    time.sleep(20 * attempt)
            if arrs is None:
                print(f"  {d}: SKIPPED after 4 attempts; run again later", flush=True)
                continue
            # ESA added +1000 DN to L2A from processing baseline 04.00 (Jan 2022). Earth Search
            # removes it unless earthsearch:boa_offset_applied is False -- then remove it here.
            offset = 0
            pb = float(it.properties.get("s2:processing_baseline", "0") or 0)
            if pb >= 4.0 and it.properties.get("earthsearch:boa_offset_applied") is False:
                offset = 1000
            for b in arrs:
                if b != "scl":
                    arrs[b] = remove_offset(arrs[b], offset, store_dtype)
            tmp = f.with_name(f.stem + ".part.npz")
            np.savez_compressed(tmp, season=season, date=d, offset=offset, **arrs)
            tmp.replace(f)                           # never leave a half-written scene
            print(f"  saved {d} ({season}), offset removed: {offset}", flush=True)

    missing = {s: [d for d in ds_ if not (out_dir / f"{d}.npz").exists()] for s, ds_ in manifest.items()}
    (out_dir / "selected.json").write_text(json.dumps(manifest, indent=1))
    print("done; missing:", {s: m for s, m in missing.items() if m} or "none")


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--urban", action="store_true",
                   help="urban test area: grid of data/stacked/urban_cube.nc, output data/stacked/s2_scenes_urban")
    g.add_argument("--ict", action="store_true",
                   help="all of ICT: grid of data/stacked/preprocessed_ict, output data/stacked/s2_scenes_ict")
    ap.add_argument("--manifest", type=Path,
                    help="fetch exactly the scenes in this selected.json (e.g. reproduce/manifests/s2_scenes.json)")
    a = ap.parse_args()
    fixed = json.loads(a.manifest.read_text()) if a.manifest else None
    if a.urban:
        main(config.URBAN_CUBE_PATH, config.STACKED_DIR / "s2_scenes_urban", config.URBAN_AREA_PATH, fixed=fixed)
    elif a.ict:
        tifs = sorted((config.STACKED_DIR / "preprocessed_ict").glob("*_VV.tif"))
        if not tifs:
            sys.exit("no data/stacked/preprocessed_ict/*_VV.tif: run python src/preprocess.py --ict first")
        main(out_dir=ICT_OUT_DIR, area_path=config.CROP_AOI_PATH, grid_path=tifs[0], bands=ICT_BANDS,
             store_dtype="uint16", fixed=fixed)
    else:
        main(fixed=fixed)
