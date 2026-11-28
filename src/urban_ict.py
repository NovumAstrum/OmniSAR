"""
Urban construction alerts for all of ICT outside the park, in 4 x 4 km tiles.

Why tiles: one cube for the whole area would be 4.5 GB (123 dates x 2 pols, float32) on disk,
more than the laptop has free and over FAT32's 4 GB file limit on the USB, and twice that in
memory. Instead each tile is read straight from the preprocessed GeoTIFFs (VV only, no cube
file): a 200 x 200 px core (4 x 4 km at 20 m, the size of the validated test area around
FAST-NUCES) plus a 25 px (500 m) halo. A patch belongs to the tile whose core holds its centre,
so a site on a tile edge is reported once and seen whole.

The detection method is urban_detect's, unchanged: same-season baseline, area-wide shift removed
per tile (local weather), VV rise >= 3 dB with confirmation, the same tier rule. The input
    python src/preprocess.py --ict      (needs the USB: reads data/raw_rtc)
Lee-filters every date over the whole area at once, so all tiles are filtered the same way.

Outputs (kept apart from the test-area layer urban_alerts.* that omnisar_db syncs, until the
team decides to switch): data/vectors/urban_alerts_ict.geojson, outputs/urban_alerts_ict.csv,
.kml and _summary.json (quote numbers from the summary).

Run: python src/urban_ict.py
"""
import sys
import time
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402

PRE_DIR = config.STACKED_DIR / "preprocessed_ict"
TILE_PX = 200          # 4 km at 20 m: the validated test area's size
HALO_PX = 25           # 500 m: wider than any site seen so far, so edge sites are seen whole
MIN_VALID_PX = 2500    # 100 ha: fewer pixels make the per-date area median unreliable -> tile skipped
STEM = "urban_alerts_ict"


def tile_windows(height, width, tile=TILE_PX, halo=HALO_PX):
    """[(core, read)] as (row0, row1, col0, col1). Cores tile the grid without overlap; read =
    core plus halo, clipped to the grid."""
    out = []
    for r0 in range(0, height, tile):
        for c0 in range(0, width, tile):
            core = (r0, min(r0 + tile, height), c0, min(c0 + tile, width))
            read = (max(r0 - halo, 0), min(core[1] + halo, height), max(c0 - halo, 0), min(core[3] + halo, width))
            out.append((core, read))
    return out


def dedupe(gdf):
    """Drop alerts that overlap a larger one (a site seen by two tiles in slightly different
    shapes, because each tile removes its own area median). Largest first: an alert is kept
    unless a larger KEPT alert overlaps it, so in a chain A > B > C where only A-B and B-C
    overlap, A and C stay. Returns (gdf, n_dropped)."""
    import geopandas as gpd
    if len(gdf) < 2:
        return gdf, 0
    pairs = gpd.sjoin(gdf[["geometry"]], gdf[["geometry"]], predicate="intersects")
    pairs = pairs[pairs.index != pairs["index_right"]]
    neighbours = pairs.groupby(level=0)["index_right"].agg(set).to_dict()
    kept, dropped = set(), set()
    # explicit order, not sjoin's row order (which geopandas does not promise)
    for idx in gdf.sort_values("area_ha", ascending=False, kind="stable").index:
        if idx in dropped:
            continue
        kept.add(idx)
        dropped |= neighbours.get(idx, set()) - kept
    return gdf.drop(index=sorted(dropped)), len(dropped)


def run(pre_dir=PRE_DIR, tile=TILE_PX, halo=HALO_PX, min_valid_px=MIN_VALID_PX, progress=True):
    """(alerts GeoDataFrame, meta) for every tile of the preprocessed area."""
    import rasterio
    from rasterio.windows import Window
    from rasterio.windows import transform as window_transform

    import stack
    import urban_detect as ud

    files = stack.collect_preprocessed_files(pre_dir)
    dates = sorted(files)
    if not dates:
        raise FileNotFoundError(f"no preprocessed dates in {pre_dir}: run python src/preprocess.py --ict")
    times = pd.to_datetime(dates, format="%Y%m%d")
    srcs = [rasterio.open(files[d]["VV"]) for d in dates]
    t_start = time.time()
    try:
        ref = srcs[0]
        h, w, tr, crs = ref.height, ref.width, ref.transform, ref.crs
        for s in srcs:
            if (s.height, s.width, s.transform, s.crs) != (h, w, tr, crs):
                raise ValueError(f"{s.name}: grid differs from {ref.name}; rerun preprocess.py --ict --overwrite")
        pixel_ha = abs(tr.a * tr.e) / 10_000
        by_band = {}
        for core, read in tile_windows(h, w, tile, halo):
            by_band.setdefault(read[:2], []).append((core, read))
        rows, geoms = [], []
        monitored_px = skipped_px = n_run = n_skipped = 0
        for b, ((r0, r1), group) in enumerate(sorted(by_band.items()), 1):
            # one full-width band of rows per tile row: each file is decompressed once per band
            band = np.stack([s.read(1, window=Window(0, r0, w, r1 - r0)) for s in srcs])
            band[band <= config.DB_FLOOR] = np.nan
            for core, (rr0, rr1, c0, c1) in group:
                vv = band[:, :, c0:c1].astype("float64")
                has_data = np.isfinite(vv).mean(axis=0) > 0.8
                core_px = int(has_data[core[0] - rr0:core[1] - rr0, core[2] - c0:core[3] - c0].sum())
                if core_px == 0:
                    continue
                if has_data.sum() < min_valid_px:
                    skipped_px += core_px
                    n_skipped += 1
                    continue
                keep = (core[0] - rr0, core[1] - rr0, core[2] - c0, core[3] - c0)
                win_tr = window_transform(Window(c0, rr0, c1 - c0, rr1 - rr0), tr)
                r, g, _ = ud.alerts_from_vv(vv, times, win_tr, crs, keep_window=keep)
                rows += r
                geoms += g
                monitored_px += core_px
                n_run += 1
            if progress:
                print(f"  tile row {b}/{len(by_band)}: {n_run} tiles run, {len(rows)} alerts so far "
                      f"({time.time() - t_start:.0f} s)", flush=True)
    finally:
        for s in srcs:
            s.close()
    gdf = ud.to_layer(rows, geoms, crs)
    gdf, n_dup = dedupe(gdf)
    gdf = ud.to_layer(gdf.drop(columns=["alert_id", "geometry"]).to_dict("records"), list(gdf.geometry), crs)
    meta = {"area_ha": round(monitored_px * pixel_ha, 1), "first_scene": str(times[0].date()),
            "last_scene": str(times[-1].date()),
            "tiles": {"core_px": tile, "halo_px": halo, "run": n_run, "skipped_small": n_skipped,
                      "skipped_area_ha": round(skipped_px * pixel_ha, 1), "duplicates_dropped": n_dup,
                      "seconds": round(time.time() - t_start)}}
    return gdf, meta


if __name__ == "__main__":
    import json

    import urban_detect as ud
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        alerts, meta = run()
    s = ud.write_outputs(alerts, meta, stem=STEM)
    print(json.dumps(s, indent=1))
