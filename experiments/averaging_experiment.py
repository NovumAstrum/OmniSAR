"""Neighbourhood averaging x threshold on the real cube (same-season baseline + shift removal)."""
import json
import sys
import warnings

import numpy as np
import pandas as pd
from scipy import ndimage

sys.path.insert(0, sys.argv[1])
import config  # noqa: E402
import change_detect as cd  # noqa: E402
import validate  # noqa: E402
from rasterio.features import geometry_mask  # noqa: E402

warnings.filterwarnings("ignore")
ds, mask = cd.load_cube_and_mask()
vh = cd.mask_nodata(ds["VH"])
times = pd.to_datetime(vh.time.values)
mask = cd.exclude_prior_hansen_loss(mask, vh.time.values)
forest = mask.values > 0
dev = (vh - cd.compute_same_season_baseline(vh)).values
dev = cd.remove_common_shift(dev, forest)

tr, crs = mask.rio.transform(), mask.rio.crs
paths, _ = validate.download_gfc_lossyear(config.load_aoi(), config.HANSEN_GFC_DIR)
hansen = validate.hansen_on_grid(paths, forest.shape, tr, crs)
aoi = ~geometry_mask(config.load_aoi().to_crs(crs).geometry, out_shape=forest.shape, transform=tr)


def neighbourhood_mean(dev, size):
    if size == 1:
        return np.where(forest[None], dev, np.nan)
    out = np.full(dev.shape, np.nan, dtype="float32")
    for t in range(dev.shape[0]):
        v = np.isfinite(dev[t]) & forest
        num = ndimage.uniform_filter(np.where(v, dev[t], 0.0), size)
        den = ndimage.uniform_filter(v.astype(float), size)
        with np.errstate(all="ignore"):
            out[t] = np.where(forest & (den > 0.5), num / den, np.nan)   # need >half the window valid
    return out


rows = []
for size in (1, 3, 5):
    avg = neighbourhood_mean(dev, size)
    for thr in (-3.0, -2.0, -1.5, -1.0):
        loss = np.full(forest.shape, -1, "int32")
        loss[forest] = cd.detect_confirmed_loss_cube(avg[:, forest], thr, config.MIN_CONSECUTIVE_CONFIRMATIONS)
        lab, n = ndimage.label(loss >= 0)
        sizes = ndimage.sum(loss >= 0, lab, range(1, n + 1))
        for i, s in enumerate(sizes):
            if s < config.MIN_PATCH_PIXELS:
                loss[lab == i + 1] = -1
        lab, n_ev = ndimage.label(loss >= 0, structure=np.ones((3, 3)))
        ev_t = pd.to_datetime([times[int(np.median(loss[lab == i]))] for i in range(1, n_ev + 1)])
        busiest = max((((ev_t >= d) & (ev_t < d + pd.Timedelta(days=60))).sum() for d in ev_t), default=0)
        r = validate.compare(validate.detection_years(loss, times), hansen, forest & aoi, 2023, 2025)
        row = {"window_m": size * 20, "threshold_db": thr, "loss_ha": round((loss >= 0).sum() * 0.04, 2),
               "events": n_ev, "busiest_60d_events": int(busiest),
               "TP_px": r["pixels"]["true_positive"], "FP_px": r["pixels"]["false_positive"],
               "pixel_precision": r["pixels"]["precision"], "pixel_recall": r["pixels"]["recall"],
               "our_patches_on_hansen": f'{r["patches"]["ours_touching_hansen_loss"]}/{r["patches"]["ours"]}',
               "hansen_patches_caught": f'{r["patches"]["hansen_detected_by_us"]}/{r["patches"]["hansen"]}',
               "false_alarm_rate_stable": r["pixels"]["false_alarm_rate_on_stable_forest"]}
        rows.append(row)
        print(json.dumps(row), flush=True)
pd.DataFrame(rows).to_csv(config.OUTPUTS_DIR / "averaging_experiment.csv", index=False)
print("wrote outputs/averaging_experiment.csv")
