"""
Operational test of Sentinel-2 dry-season alerts: consecutive winters, dNBR threshold,
minimum patch size. Counts alert patches per year and how many touch Hansen loss
(year Y-1..Y+1, 1-pixel tolerance). Optional: require radar agreement.
"""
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
zone = forest & park
stable = zone & (hansen == 0)

VALID_SCL = (4, 5, 6, 7)
per = {}
for f in fetch_s2_dry.listed_scenes():          # the scenes selected.json lists, nothing else
    z = np.load(f)
    ok = np.isin(z["scl"], VALID_SCL) & (z["red"] > 0) & (z["nir"] > 0)
    nir, sw = (np.where(ok, z[b], np.nan).astype("float32") for b in ("nir", "swir22"))
    with np.errstate(all="ignore"):
        per.setdefault(str(z["season"]), []).append((nir - sw) / (nir + sw))
nbr = {s: np.nanmedian(v, axis=0) for s, v in per.items()}
seasons = sorted(nbr)


def radar_drop(y0, y1):
    """Radar VH change between the same two winters, park-wide shift removed (dB)."""
    def m(y):
        sel = (times >= pd.Timestamp(f"{y}-11-01")) & (times <= pd.Timestamp(f"{y + 1}-02-28"))
        if not sel.any():
            return None
        a = np.nanmean(vh[sel], axis=0)
        return a - np.nanmedian(a[stable])
    a, b = m(y0), m(y1)
    return None if a is None or b is None else b - a


rows = []
for s0, s1 in zip(seasons, seasons[1:]):
    y0, y1 = int(s0[:4]), int(s1[:4])
    Y = y1                                   # loss between winters y0/y0+1 and y1/y1+1 ~ year y1
    d = nbr[s1] - nbr[s0]
    d = d - np.nanmedian(d[stable])
    near_hansen = zone & np.isin(hansen, [Y - 1 - 2000, Y - 2000, Y + 1 - 2000])
    near_hansen = ndimage.binary_dilation(near_hansen, iterations=1)
    rdrop = radar_drop(y0, y1)
    for thr in (-0.25, -0.35):
        for min_px in (4, 6):
            for need_radar in (False, True):
                if need_radar and rdrop is None:
                    continue
                cand = zone & np.isfinite(d) & (d <= thr)
                lab, n = ndimage.label(cand, structure=np.ones((3, 3)))
                sizes = ndimage.sum(cand, lab, range(1, n + 1))
                keep = [i + 1 for i, sz in enumerate(sizes) if sz >= min_px]
                if need_radar:   # patch median radar change must be a drop of >= 0.5 dB
                    keep = [i for i in keep if np.nanmedian(rdrop[lab == i]) <= -0.5]
                on_h = sum(bool((near_hansen & (lab == i)).any()) for i in keep)
                area = sum(int((lab == i).sum()) for i in keep) * 0.04
                rows.append({"winters": f"{s0} -> {s1}", "dNBR_thr": thr, "min_px": min_px,
                             "radar_agrees": need_radar, "alerts": len(keep), "alerts_on_hansen": on_h,
                             "alerts_not_on_hansen": len(keep) - on_h, "alert_area_ha": round(area, 1)})
df = pd.DataFrame(rows)
df.to_csv(config.OUTPUTS_DIR / "s2_alert_rules.csv", index=False)
pd.set_option("display.width", 220)
print(df.to_string(index=False))
