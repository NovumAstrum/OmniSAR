"""
Does Sentinel-2 (dry-season NDVI / NBR) see the loss Hansen recorded, better than radar?
Fair comparison: per sensor, set the change threshold so that 1% of stable forest is flagged,
then report the share of Hansen-loss pixels flagged. Before/after = clean winters that do
not overlap the loss year (e.g. 2024 loss: winter 2022-23 vs winter 2024-25).
"""
import json
import sys
import warnings

import numpy as np
import pandas as pd
from scipy import ndimage

sys.path.insert(0, sys.argv[1])
import config  # noqa: E402
import fetch_s2_dry  # noqa: E402
import change_detect as cd  # noqa: E402
import validate  # noqa: E402
from rasterio.features import geometry_mask  # noqa: E402

warnings.filterwarnings("ignore")
ds, mask = cd.load_cube_and_mask()
vh = cd.mask_nodata(ds["VH"]).values
times = pd.to_datetime(ds.time.values)
forest = mask.values > 0
tr, crs = mask.rio.transform(), mask.rio.crs
park = ~geometry_mask(config.load_aoi().to_crs(crs).geometry, out_shape=forest.shape, transform=tr)
paths, _ = validate.download_gfc_lossyear(config.load_aoi(), config.HANSEN_GFC_DIR)
hansen = validate.hansen_on_grid(paths, forest.shape, tr, crs)
stable = forest & park & (hansen == 0)

# --- Sentinel-2 seasonal composites (median of up to 3 clear winter scenes) ---
VALID_SCL = (4, 5, 6, 7)   # vegetation, bare soil, water, unclassified; drops cloud, shadow, dark
per_season = {}
for f in fetch_s2_dry.listed_scenes():          # the scenes selected.json lists, nothing else
    z = np.load(f)
    ok = np.isin(z["scl"], VALID_SCL) & (z["red"] > 0) & (z["nir"] > 0)
    red, nir, sw = (np.where(ok, z[b], np.nan).astype("float32") for b in ("red", "nir", "swir22"))
    with np.errstate(all="ignore"):
        ndvi, nbr = (nir - red) / (nir + red), (nir - sw) / (nir + sw)
    per_season.setdefault(str(z["season"]), []).append((ndvi, nbr, ok))
comp = {s: {"ndvi": np.nanmedian([a[0] for a in v], axis=0), "nbr": np.nanmedian([a[1] for a in v], axis=0),
            "valid": np.mean([a[2][park & forest].mean() for a in v])} for s, v in per_season.items()}
print("S2 seasons:", {s: f"{len(v)} scenes, {comp[s]['valid']:.0%} clear park forest" for s, v in per_season.items()})


def season_of(y):            # winter starting in November of year y
    return f"{y}-{y + 1}"


def radar_season_mean(y):    # radar mean VH over the same winter window, park-wide shift removed
    sel = (times >= pd.Timestamp(f"{y}-11-01")) & (times <= pd.Timestamp(f"{y + 1}-02-28"))
    a = np.nanmean(vh[sel], axis=0)
    return a - np.nanmedian(a[stable])


rows = []
for Y in (2023, 2024, 2025):
    before, after = season_of(Y - 2), season_of(Y)
    loss = forest & park & (hansen == Y - 2000)
    lab, n_patches = ndimage.label(loss, structure=np.ones((3, 3)))
    changes = {}
    if before in comp and after in comp:
        for idx in ("ndvi", "nbr"):
            d = comp[after][idx] - comp[before][idx]
            changes[f"S2 {idx.upper()}"] = d - np.nanmedian(d[stable])    # remove scene-to-scene offset
    if pd.Timestamp(f"{Y + 1}-02-28") <= times[-1] and pd.Timestamp(f"{Y - 2}-11-01") >= times[0] - pd.Timedelta(days=200):
        changes["radar VH"] = radar_season_mean(Y) - radar_season_mean(Y - 2)
    for name, d in changes.items():
        st, lo = d[stable & np.isfinite(d)], d[loss & np.isfinite(d)]
        if lo.size == 0:
            continue
        thr = np.percentile(st, 1)                       # flags 1% of stable forest
        flagged = loss & np.isfinite(d) & (d <= thr)
        caught = len(set(np.unique(lab[ndimage.binary_dilation(flagged, iterations=1) & (lab > 0)])))
        rows.append({"hansen_year": Y, "before": before, "after": after, "sensor": name,
                     "loss_px": int(loss.sum()), "loss_px_with_data": int(lo.size),
                     "median_change_loss": round(float(np.median(lo)), 3),
                     "median_change_stable": round(float(np.median(st)), 3),
                     "threshold_at_1pct_FA": round(float(thr), 3),
                     "loss_px_flagged": f"{flagged.sum()}/{lo.size}",
                     "share_flagged": round(float(flagged.sum() / lo.size), 3),
                     "hansen_patches_touched": f"{caught}/{n_patches}"})
df = pd.DataFrame(rows)
df.to_csv(config.OUTPUTS_DIR / "s2_vs_radar.csv", index=False)
pd.set_option("display.width", 250)
print(df.drop(columns=["before", "after"]).to_string(index=False))
