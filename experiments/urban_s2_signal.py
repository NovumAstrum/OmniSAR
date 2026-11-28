"""
Can winter Sentinel-2 confirm or refute the radar construction alerts? Test area around
FAST-NUCES (scenes already on disk: python src/fetch_s2_dry.py --urban). This is the evidence
behind the design of src/urban_checks.py.

1. Were the high-tier sites already bare before? Winter NDVI of each high alert's outline minus
   the area median, every winter 2021-2026; "bare in 2021" = at least 0.05 below the median.
2. Vegetation loss as confirmation: NDVI / NBR change from the winter before detection to the
   latest winter (minus the area-median change), alerts vs chance (the same outline moved to 50
   random places in the area).
3. Green now as refutation: NDVI of the outline in the last complete winter (2025, 3 scenes)
   vs chance.

Writes outputs/urban_s2_signal.json.
Run: .venv/bin/python experiments/urban_s2_signal.py "$PWD/src"
"""
import json
import sys
import warnings

import geopandas as gpd
import numpy as np

sys.path.insert(0, sys.argv[1])
import config  # noqa: E402
import fetch_s2_dry  # noqa: E402
import urban_checks as uc  # noqa: E402

SCENES = config.STACKED_DIR / "s2_scenes_urban"
D_BLOCK = "UA-0032"
REPEATS = 50
rng = np.random.default_rng(0)

crs, tr, (h, w) = fetch_s2_dry.grid_of(cube_path=config.URBAN_CUBE_PATH)
scenes = uc.load_scenes(SCENES)
comp = {}
for year, items in scenes.items():
    nb = []
    for date, z in items:
        with np.load(SCENES / f"{date}.npz") as f:
            sw = f["swir22"].astype("float32")
        nir = z["nir"].astype("float32")
        ok = np.isin(z["scl"], uc.VALID_SCL) & (nir > 0) & (sw > 0)
        with np.errstate(all="ignore"):
            nb.append(np.where(ok, (nir - sw) / (nir + sw), np.nan))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        comp[year] = {"nbr": np.nanmedian(nb, axis=0)}
for year, c in uc.winter_composites(scenes).items():
    comp[year].update(c)
latest = max(comp)

alerts = gpd.read_file(config.VECTORS_DIR / "urban_alerts.geojson").to_crs(crs)
alerts["detected"] = alerts["detected"].astype(str).str[:10]
pix = uc.outline_pixels(list(alerts.geometry), (h, w), tr)


def med(a):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return float(np.nanmedian(a))


def shifted(p):
    """The same outline moved to a random place inside the grid."""
    ys, xs = np.divmod(p, w)
    dy, dx = rng.integers(-ys.min(), h - ys.max()), rng.integers(-xs.min(), w - xs.max())
    return (ys + dy) * w + xs + dx


# 1. history of the high-tier sites
area_med = {y: med(c["ndvi"]) for y, c in comp.items()}
high = []
for k in np.flatnonzero(alerts.tier.values == "high"):
    rel = {int(y): round(med(comp[y]["ndvi"].ravel()[pix[k]]) - area_med[y], 3) for y in sorted(comp)}
    high.append({"alert_id": alerts.alert_id.iloc[k], "detected": alerts.detected.iloc[k],
                 "ndvi_minus_area_median": rel, "bare_in_2021": bool(rel[min(rel)] <= -0.05)})

# 2. vegetation loss before -> latest winter, alerts vs chance
loss = {"nbr": {"alerts": [], "chance": []}, "ndvi": {"alerts": [], "chance": []}}
dblock = {}
for k, p in enumerate(pix):
    before, _ = uc.pick_winters(alerts.detected.iloc[k], comp)
    if before is None or before == latest:
        continue
    for idx in loss:
        d = comp[latest][idx] - comp[before][idx]
        d = d - med(d)
        v = med(d.ravel()[p])
        loss[idx]["alerts"].append((v, alerts.tier.iloc[k]))
        loss[idx]["chance"] += [med(d.ravel()[shifted(p)]) for _ in range(REPEATS)]
        if alerts.alert_id.iloc[k] == D_BLOCK:
            dblock[f"d{idx}_before_to_latest"] = round(v, 3)
            dblock["before_winter"] = int(before)
loss_rates = {}
for idx, v in loss.items():
    a = np.array([x for x, _ in v["alerts"]])
    hi = np.array([x for x, t in v["alerts"] if t == "high"])
    c = np.array(v["chance"])
    loss_rates[idx] = {str(t): {"alerts": round(float(np.mean(a <= t)), 3), "high": round(float(np.mean(hi <= t)), 3),
                                "chance": round(float(np.nanmean(c <= t)), 3)} for t in (-0.05, -0.1, -0.15, -0.2)}

# 3. green in the last complete winter, alerts vs chance
full = max(y for y, c in comp.items() if c["n"] >= 3)
nd = comp[full]["ndvi"].ravel()
a_now = np.array([med(nd[p]) for p in pix])
c_now = np.array([med(nd[shifted(p)]) for p in pix for _ in range(REPEATS)])
green = {str(t): {"alerts": round(float(np.mean(a_now >= t)), 3), "chance": round(float(np.nanmean(c_now >= t)), 3)}
         for t in (0.35, 0.4, 0.45, 0.5)}

# 4. is D block (built 2024-25) in the footprints? If not, they predate the alerts.
d_geom = alerts.loc[alerts.alert_id == D_BLOCK, "geometry"].iloc[0]
fp = gpd.read_file(uc.FOOTPRINTS, bbox=tuple(gpd.GeoSeries([d_geom.buffer(500)], crs=crs).to_crs(4326).total_bounds)).to_crs(crs)
near = fp.distance(d_geom.centroid).sort_values()
dblock["footprints"] = {"share_of_outline": round(float(uc.building_share([d_geom], fp.geometry.values)[0]), 3),
                        "nearest_to_centre_m": round(float(near.iloc[0]), 1),
                        "nearest_area_m2": round(float(fp.area[near.index[0]]), 1)}

out = {"alerts": int(len(alerts)), "winters": {int(y): comp[y]["n"] for y in sorted(comp)},
       "high_alerts": high, "high_bare_in_2021": int(sum(r["bare_in_2021"] for r in high)),
       "d_block": dblock | {"ndvi_minus_area_median": next(r["ndvi_minus_area_median"] for r in high
                                                           if r["alert_id"] == D_BLOCK)},
       "vegetation_loss_rate_vs_chance": loss_rates,
       "green_now_rate_vs_chance": {"winter": int(full), "ndvi_thresholds": green,
                                    "alerts_median_ndvi": round(float(np.nanmedian(a_now)), 3),
                                    "chance_median_ndvi": round(float(np.nanmedian(c_now)), 3)},
       "chance_repeats": REPEATS}
(config.OUTPUTS_DIR / "urban_s2_signal.json").write_text(json.dumps(out, indent=2))
print(json.dumps({k: v for k, v in out.items() if k != "high_alerts"}, indent=1))
