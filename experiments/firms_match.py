"""
Do our alerts sit on fires? For each alert patch: any FIRMS hotspot within RADIUS_M during
the window between the two winters (S2) or in the 6 months up to detection (radar)?
Compared with the chance rate for random stable-forest spots of the same count.
"""
import sys
import warnings

import numpy as np
import pandas as pd
from pyproj import Transformer
from scipy import ndimage

sys.path.insert(0, sys.argv[1])
import config  # noqa: E402
import fetch_s2_dry  # noqa: E402
import change_detect as cd  # noqa: E402
import validate  # noqa: E402
from rasterio.features import geometry_mask  # noqa: E402

warnings.filterwarnings("ignore")
RADIUS_M = 400            # VIIRS pixel is 375 m; allow for its footprint
rng = np.random.default_rng(0)

ds, mask = cd.load_cube_and_mask()
times = pd.to_datetime(ds.time.values)
forest = mask.values > 0
tr, crs = mask.rio.transform(), mask.rio.crs
park = ~geometry_mask(config.load_aoi().to_crs(crs).geometry, out_shape=forest.shape, transform=tr)
paths, _ = validate.download_gfc_lossyear(config.load_aoi(), config.HANSEN_GFC_DIR)
hansen = validate.hansen_on_grid(paths, forest.shape, tr, crs)
zone, stable = forest & park, forest & park & (hansen == 0)

fires = pd.read_csv(config.REFERENCE_DIR / "firms_park.csv")
fires["t"] = pd.to_datetime(fires.acq_date)
if "confidence" in fires:     # drop VIIRS low-confidence detections
    fires = fires[~fires.confidence.astype(str).str.lower().isin(["l", "low"])]
fx, fy = Transformer.from_crs(4326, crs, always_xy=True).transform(fires.longitude.values, fires.latitude.values)
fires["x"], fires["y"] = fx, fy
yy, xx = np.indices(forest.shape)
px_x, px_y = tr.c + (xx + 0.5) * tr.a, tr.f + (yy + 0.5) * tr.e


def fire_near(pix_mask, t0, t1):
    f = fires[(fires.t >= t0) & (fires.t <= t1)]
    if f.empty:
        return False
    px, py = px_x[pix_mask], px_y[pix_mask]
    d2 = (px[:, None] - f.x.values[None]) ** 2 + (py[:, None] - f.y.values[None]) ** 2
    return bool((d2 <= RADIUS_M ** 2).any())


def chance(n_spots, t0, t1, trials=300):
    sy, sx = np.where(stable)
    hits = 0
    for _ in range(trials):
        i = rng.integers(len(sy))
        m = np.zeros(forest.shape, bool)
        m[max(sy[i] - 1, 0):sy[i] + 2, max(sx[i] - 1, 0):sx[i] + 2] = True   # 3x3 spot ~ small patch
        hits += fire_near(m & stable, t0, t1)
    return hits / trials


rows = []
# --- Sentinel-2 alert patches (dNBR <= -0.35, >= 6 px), consecutive winters ---
per = {}
for f in fetch_s2_dry.listed_scenes():          # the scenes selected.json lists, nothing else
    z = np.load(f)
    ok = np.isin(z["scl"], (4, 5, 6, 7)) & (z["red"] > 0) & (z["nir"] > 0)
    nir, sw = (np.where(ok, z[b], np.nan).astype("float32") for b in ("nir", "swir22"))
    with np.errstate(all="ignore"):
        per.setdefault(str(z["season"]), []).append((nir - sw) / (nir + sw))
nbr = {s: np.nanmedian(v, axis=0) for s, v in per.items()}
ss = sorted(nbr)
for s0, s1 in zip(ss, ss[1:]):
    d = nbr[s1] - nbr[s0]
    d = d - np.nanmedian(d[stable])
    cand = zone & np.isfinite(d) & (d <= -0.35)
    lab, n = ndimage.label(cand, structure=np.ones((3, 3)))
    sizes = ndimage.sum(cand, lab, range(1, n + 1))
    keep = [i + 1 for i, s in enumerate(sizes) if s >= 6]
    t0, t1 = pd.Timestamp(f"{int(s0[:4]) + 1}-03-01"), pd.Timestamp(f"{s1[:4]}-10-31")
    hits = sum(fire_near(lab == i, t0, t1) for i in keep)
    rows.append({"alerts": f"Sentinel-2 dNBR {s0}->{s1}", "n": len(keep), "with_fire_nearby": hits,
                 "share": round(hits / max(len(keep), 1), 2), "chance_share": round(chance(len(keep), t0, t1), 2)})

# --- Radar events (official run) and Hansen loss patches ---
import rasterio  # noqa: E402
with rasterio.open(config.VECTORS_DIR / "loss_raster.tif") as s:
    loss = s.read(1)
lab, n = ndimage.label(loss >= 0, structure=np.ones((3, 3)))
hits, ch = 0, []
for i in range(1, n + 1):
    t_det = times[int(np.median(loss[lab == i]))]
    t0, t1 = t_det - pd.Timedelta(days=180), t_det
    hits += fire_near(lab == i, t0, t1)
    ch.append(chance(1, t0, t1, trials=100))
rows.append({"alerts": "Radar events (official run)", "n": n, "with_fire_nearby": hits,
             "share": round(hits / max(n, 1), 2), "chance_share": round(float(np.mean(ch)), 2)})
for Y in (2023, 2024, 2025):
    hl = zone & (hansen == Y - 2000)
    lab, n = ndimage.label(hl, structure=np.ones((3, 3)))
    t0, t1 = pd.Timestamp(f"{Y}-01-01"), pd.Timestamp(f"{Y}-12-31")
    hits = sum(fire_near(lab == i, t0, t1) for i in range(1, n + 1))
    rows.append({"alerts": f"Hansen {Y} loss patches", "n": n, "with_fire_nearby": hits,
                 "share": round(hits / max(n, 1), 2), "chance_share": round(chance(n, t0, t1), 2)})

df = pd.DataFrame(rows)
df.to_csv(config.OUTPUTS_DIR / "firms_match.csv", index=False)
print(f"{len(fires)} hotspots used (low-confidence VIIRS dropped); radius {RADIUS_M} m")
print(df.to_string(index=False))
