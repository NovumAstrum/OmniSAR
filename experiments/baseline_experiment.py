"""Compare baseline variants on the real cube: events, Nov-Dec 2024 clustering, Hansen agreement."""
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
arr = vh.values.astype("float32")


def same_season(arr, times, half_days=45, min_scenes=3):
    """Median of scenes from earlier years within +-half_days of the same day of year."""
    out = np.full(arr.shape, np.nan, "float32")
    doy = times.dayofyear.values
    for i, t in enumerate(times):
        d = np.abs(((doy - doy[i] + 182) % 365) - 182)
        sel = (d <= half_days) & (times <= t - pd.Timedelta(days=365 - half_days))
        if sel.sum() >= min_scenes:
            out[i] = np.nanmedian(arr[sel], axis=0)
    return out


def detect(dev):
    loss = np.full(forest.shape, -1, "int32")
    ys, xs = np.where(forest)
    for y, x in zip(ys, xs):
        k = cd.detect_confirmed_loss(dev[:, y, x], config.VH_DROP_THRESHOLD_DB,
                                     config.MIN_CONSECUTIVE_CONFIRMATIONS)
        if k is not None:
            loss[y, x] = k
    lab, n = ndimage.label(loss >= 0)
    sizes = ndimage.sum(loss >= 0, lab, range(1, n + 1))
    for i, s in enumerate(sizes):
        if s < config.MIN_PATCH_PIXELS:
            loss[lab == i + 1] = -1
    return loss


def normalise(dev):
    """Remove each date's park-wide shift (weather), keep local change."""
    shift = np.nanmedian(np.where(forest[None], dev, np.nan), axis=(1, 2))
    return dev - shift[:, None, None]


tr, crs = mask.rio.transform(), mask.rio.crs
paths, version = validate.download_gfc_lossyear(config.load_aoi(), config.HANSEN_GFC_DIR)
hansen = validate.hansen_on_grid(paths, forest.shape, tr, crs)
aoi = ~geometry_mask(config.load_aoi().to_crs(crs).geometry, out_shape=forest.shape, transform=tr)

base = {
    "trailing 8 mo": cd.compute_rolling_baseline(vh, 8).values,
    "trailing 12 mo": cd.compute_rolling_baseline(vh, 12).values,
    "same season": same_season(arr, times),
}
results = []
for bname, b in base.items():
    for norm in (False, True):
        dev = arr - b
        if norm:
            dev = normalise(dev)
        loss = detect(dev)
        name = bname + (" + park-wide shift removed" if norm else "")
        lab, n_ev = ndimage.label(loss >= 0)
        ev_dates = [times[int(np.median(loss[lab == i]))] for i in range(1, n_ev + 1)]
        nd24 = sum(pd.Timestamp("2024-11-01") <= d <= pd.Timestamp("2024-12-31") for d in ev_dates)
        r = validate.compare(validate.detection_years(loss, times), hansen, forest & aoi, 2023, 2025)
        row = {"variant": name, "loss_px": int((loss >= 0).sum()), "events": n_ev,
               "events_NovDec2024": nd24, "TP": r["pixels"]["true_positive"],
               "FP": r["pixels"]["false_positive"], "FN": r["pixels"]["false_negative"],
               "patch_prec": r["patches"]["patch_precision"], "patch_rec": r["patches"]["patch_recall"],
               "ours_patches": r["patches"]["ours"], "hansen_patches": r["patches"]["hansen"],
               "far_stable": r["pixels"]["false_alarm_rate_on_stable_forest"]}
        results.append(row)
        print(json.dumps(row), flush=True)

out = config.OUTPUTS_DIR / "baseline_experiment.csv"
pd.DataFrame(results).to_csv(out, index=False)
print("wrote", out)
