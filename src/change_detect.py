"""
Step 5: Classical change detection on the VH backscatter time series.

Approach (deliberately classical, no deep learning -- see project README for
why this comes first): for every pixel already flagged as forest by the
WorldCover mask, we

  1. Compute a rolling baseline: the median VH backscatter over a trailing
     reference window (config.BASELINE_MONTHS). Volume scattering from a
     healthy canopy gives a relatively stable, moderate-to-high VH return;
     this baseline is "what normal forest looks like at this pixel."

  2. Compute the deviation of each subsequent scene's VH value from that
     baseline.

  3. Run a CUSUM (cumulative sum) change-point detector on the deviation
     series per pixel. Why CUSUM instead of naive "is today's value below
     threshold": a single noisy/speckled scene dipping below threshold is
     common and NOT evidence of clearing. CUSUM accumulates persistent small
     deviations, so it only fires when there's a SUSTAINED shift in the
     signal, which is what an actual clear-cut or dieback looks like across
     several revisits. This is conceptually similar to what GLAD/RADD-style
     alert systems do.

  4. Require MIN_CONSECUTIVE_CONFIRMATIONS separate scenes to agree before
     calling a pixel "confirmed loss," and drop change blobs under
     MIN_PATCH_PIXELS (raw speckle-sized noise, not a real clearing).

Run standalone (after stack.py and fetch_landcover_mask.py have both run):
    python src/change_detect.py

Output:
  data/vectors/loss_raster.tif       -- per-pixel: -1 = no loss, else = time
                                         index (0..N-1) of first confirmed loss
  data/vectors/loss_events.csv       -- flat list of confirmed loss events
                                         (pixel-cluster-level, with approx.
                                         date and area)
"""
from pathlib import Path
import warnings

import numpy as np
import pandas as pd
import xarray as xr
import rasterio
from scipy import ndimage

import config


def load_cube_and_mask():
    cube_path = config.STACKED_DIR / "timeseries_cube.nc"
    if not cube_path.exists():
        raise FileNotFoundError(f"{cube_path} not found -- run stack.py first.")
    import stack
    ds = stack.open_cube(cube_path)

    if not config.FOREST_MASK_PATH.exists():
        raise FileNotFoundError(
            f"{config.FOREST_MASK_PATH} not found -- run fetch_landcover_mask.py first."
        )
    with rasterio.open(config.FOREST_MASK_PATH) as src:
        forest_mask = src.read(1)
        mask_transform = src.transform
        mask_crs = src.crs

    # The forest mask and the cube were clipped to the same AOI but may not
    # share an identical pixel grid (different source resolutions/grids from
    # HyP3 vs. WorldCover). Reproject the mask onto the cube's grid using
    # rioxarray's reproject_match so array shapes and pixel alignment are
    # guaranteed correct -- grid-mismatch is the single most common source of
    # silently wrong results in this kind of pipeline, so this step is
    # explicit rather than assumed. See notebooks/01_explore.ipynb for a
    # visual grid-alignment sanity check before trusting this.
    import rioxarray  # noqa: F401

    mask_aligned = align_forest_mask(forest_mask, mask_transform, mask_crs, ds["VH"].isel(time=0))
    return ds, mask_aligned


def align_forest_mask(forest_mask, mask_transform, mask_crs, target):
    """
    Put the 0/1 forest mask (WorldCover, 10 m) on the cube's 20 m grid.

    Each 20 m pixel is forest only if at least half of the WorldCover cells
    under it are trees (average resampling, then >= 0.5). Nearest-neighbour
    instead picked one arbitrary 10 m cell, so mixed edge pixels (a classic
    false-alarm source) counted as forest. Checked on the real cube
    (2026-11-23): forest-vs-VH correlation peaks within half a pixel of zero
    shift with either rule; averaging matches slightly better.

    Cells the mask does not cover come out as 0 (rioxarray otherwise fills
    them with 255 for uint8, which every "> 0" test read as forest).
    """
    import rioxarray  # noqa: F401
    from rasterio.enums import Resampling

    mask_da = (
        xr.DataArray(np.asarray(forest_mask, dtype="float32"), dims=("y", "x"))
        .rio.write_crs(mask_crs)
        .rio.write_transform(mask_transform)
        .rio.write_nodata(-1.0)
    )
    frac = mask_da.rio.reproject_match(target, resampling=Resampling.average)
    forest = (frac >= 0.5) & (frac <= 1.0)          # nodata (-1) and NaN -> not forest
    return forest.astype("uint8").rio.write_crs(target.rio.crs).rio.write_nodata(0)


def mask_nodata(vh_db, floor_db=None):
    """
    preprocess.py stores no-data (outside AOI, holes, shadow) as DB_FLOOR
    (-30 dB). Fed in as a value, one missing date looks like a 15-20 dB
    drop. Turn it back into NaN so the baseline skips it and CUSUM ignores
    it; a NaN follow-up scene never counts as a confirmation.
    """
    floor_db = config.DB_FLOOR if floor_db is None else floor_db
    return vh_db.where(vh_db > floor_db)


def compute_rolling_baseline(vh, baseline_months, min_scenes=3):
    """
    For each scene, the per-pixel median VH over the trailing window of
    baseline_months (30-day months), excluding the scene itself.

    A scene gets a baseline only once a FULL window of history exists
    (window start >= first scene) with at least min_scenes valid scenes;
    before that it is NaN, so nothing can be detected. Until 2026-11-23 the
    code accepted any 3 earlier scenes, i.e. detections from ~1 month in,
    against a one-season baseline -- a seasonal false-alarm source -- and it
    crashed on a real cube (mixed 'time' coordinates in concat).
    """
    days = np.timedelta64(int(baseline_months * 30), "D")
    times = vh.time.values
    arr = np.asarray(vh.values, dtype="float32")
    out = np.full(arr.shape, np.nan, dtype="float32")

    for i, t in enumerate(times):
        start = t - days
        if start < times[0]:
            continue                                   # no full window yet
        lo = int(np.searchsorted(times, start, side="left"))
        window = arr[lo:i]                             # excludes scene i
        if window.shape[0] < min_scenes:
            continue
        with np.errstate(all="ignore"), warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)   # all-NaN pixels stay NaN
            out[i] = np.nanmedian(window, axis=0)
            n_valid = np.sum(np.isfinite(window), axis=0)
        out[i][n_valid < min_scenes] = np.nan

    return xr.DataArray(out, coords=vh.coords, dims=vh.dims)


def cusum_detect(deviation_series, threshold_db):
    """
    Simple one-sided CUSUM for detecting a sustained downward shift.

    deviation_series: 1D array over time for a single pixel, where negative
    values indicate VH below baseline.
    Returns the time index of first confirmed change, or None.
    """
    s = 0.0
    k = threshold_db / 2  # slack parameter -- standard CUSUM convention

    for i, dev in enumerate(deviation_series):
        if np.isnan(dev):
            continue
        s = min(0, s + dev - k)  # accumulate downward drift
        if s < threshold_db:
            return i
    return None


def detect_confirmed_loss(series, threshold_db, min_consecutive_confirmations, confirm_fraction=None):
    """
    Run CUSUM on a single pixel's deviation series and apply the multi-scene
    confirmation check. Returns the time index of the first CONFIRMED loss,
    or None if nothing was confirmed.

    Factored out of run_change_detection() so it can be unit-tested in
    isolation (see tests/test_change_detect.py) without needing a real
    xarray cube or forest mask. This is the exact logic that turns a raw
    CUSUM trip into a "confirmed loss" call -- including the fix for the
    single-noisy-scene false-positive bug: follow-up scenes must be below a
    real fraction of the threshold (confirm_bar), not merely below zero,
    which ordinary noise satisfies about half the time.

    An unconfirmed trip does not end the search: CUSUM restarts (s = 0) on
    the scene after it and keeps scanning. Before this, one rainy dip in 2023
    made the pixel blind for the rest of the series, so a real clearing in
    2025 on the same pixel was never reported.
    """
    series = np.asarray(series, dtype="float64")
    confirm_fraction = config.CONFIRM_FRACTION if confirm_fraction is None else confirm_fraction
    confirm_bar = threshold_db * confirm_fraction
    start = 0
    while start < len(series):
        trip = cusum_detect(series[start:], threshold_db)
        if trip is None:
            return None
        change_idx = start + trip

        follow_up = series[change_idx + 1: change_idx + min_consecutive_confirmations]
        n_confirmed = np.sum(follow_up <= confirm_bar)
        if n_confirmed >= min_consecutive_confirmations - 1:
            return change_idx
        start = change_idx + 1  # unconfirmed: reset CUSUM and keep looking
    return None


WORLDCOVER_YEAR = 2021  # epoch of the ESA WorldCover map behind the forest mask


def baseline_lag_days():
    """How much history the configured baseline needs before a scene can be judged."""
    if config.BASELINE_MODE == "same_season":
        return 365 - config.SAME_SEASON_HALF_DAYS
    return 30 * config.BASELINE_MONTHS


def first_detectable_year(times, baseline_months=None):
    """Calendar year of the first scene that has a full baseline behind it."""
    days = 30 * baseline_months if baseline_months else baseline_lag_days()
    return (pd.Timestamp(times[0]) + pd.Timedelta(days=days)).year


def compute_same_season_baseline(vh, half_days=None, min_scenes=3):
    """
    Per-pixel median of scenes from EARLIER YEARS within +-half_days of the
    same day of year (a winter scene is compared with earlier winters, not
    with the summer before it). NaN until at least min_scenes such scenes
    exist. Chosen over the 8-month trailing baseline on 2026-11-23: see the
    table in config.py.
    """
    half_days = config.SAME_SEASON_HALF_DAYS if half_days is None else half_days
    times = pd.to_datetime(vh.time.values)
    doy = times.day_of_year.values
    arr = np.asarray(vh.values, dtype="float32")
    out = np.full(arr.shape, np.nan, dtype="float32")
    for i, t in enumerate(times):
        circ = np.abs(((doy - doy[i] + 182) % 365) - 182)          # day-of-year distance
        sel = (circ <= half_days) & (times <= t - pd.Timedelta(days=365 - half_days))
        if sel.sum() < min_scenes:
            continue
        with np.errstate(all="ignore"), warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            out[i] = np.nanmedian(arr[sel], axis=0)
            n_valid = np.sum(np.isfinite(arr[sel]), axis=0)
        out[i][n_valid < min_scenes] = np.nan
    return xr.DataArray(out, coords=vh.coords, dims=vh.dims)


def remove_common_shift(deviation, forest):
    """
    Subtract, per date, the median deviation over all forest pixels. Weather
    (a dry winter, a soaked canopy) moves the whole park together; a clearing
    moves one spot. deviation: (time, y, x) array; forest: (y, x) bool.
    """
    with np.errstate(all="ignore"), warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        shift = np.nanmedian(np.where(forest[None], deviation, np.nan), axis=(1, 2))
    shift = np.nan_to_num(shift, nan=0.0)
    return deviation - shift[:, None, None]


def drop_prior_loss(forest, hansen_code, first_year, last_year):
    """
    forest: bool array. hansen_code: Hansen lossyear (0 none, k = 2000+k,
    -1 no data). Returns (forest without pixels Hansen says were cleared in
    [first_year, last_year], number removed).

    Why: WorldCover is a 2021 map. A patch cleared in 2021-22 is still
    "forest" in it; once it is grass or crops, its seasonal cycle can trip
    the detector before our first detectable date. validate.py already
    excludes these from scoring; this keeps them out of detection too.
    """
    if last_year < first_year:
        return forest, 0
    lossyear = np.where(hansen_code > 0, hansen_code.astype("int32") + 2000, 0)
    gone = forest & (lossyear >= first_year) & (lossyear <= last_year)
    return forest & ~gone, int(gone.sum())


def exclude_prior_hansen_loss(forest_mask, times):
    """
    Remove pixels cleared between the WorldCover epoch and the year before
    our first detectable scene, using Hansen GFC (downloaded once, shared
    with validate.py). Never fatal: without Hansen it warns and goes on.
    """
    import validate

    last_year = first_detectable_year(times) - 1
    if last_year < WORLDCOVER_YEAR:
        return forest_mask
    try:
        paths, version = validate.download_gfc_lossyear(config.load_aoi(), config.HANSEN_GFC_DIR)
    except Exception as e:  # network down, etc.
        print(f"  WARNING: Hansen not available ({e}); not removing {WORLDCOVER_YEAR}-{last_year} clearings.")
        return forest_mask

    shape = forest_mask.shape
    hansen = validate.hansen_on_grid(paths, shape, forest_mask.rio.transform(), forest_mask.rio.crs)
    kept, n = drop_prior_loss(forest_mask.values > 0, hansen, WORLDCOVER_YEAR, last_year)
    print(f"  Removed {n} forest pixels Hansen ({version}) marks as cleared "
          f"{WORLDCOVER_YEAR}-{last_year}, before our first detectable year.")
    return forest_mask.copy(data=kept.astype(forest_mask.dtype))


def detect_confirmed_loss_cube(deviation, threshold_db, min_consecutive_confirmations,
                               confirm_fraction=None):
    """
    detect_confirmed_loss() for every pixel at once. deviation: (time, ...)
    array. Returns int32 array of the first confirmed index per pixel, -1 if
    none. Same rules exactly (NaN skipped, CUSUM reset after an unconfirmed
    trip, all follow-ups <= confirm bar); tests/test_change_detect.py checks
    it against the per-pixel function. ~100x faster than looping in Python.
    """
    confirm_fraction = config.CONFIRM_FRACTION if confirm_fraction is None else confirm_fraction
    dev = np.asarray(deviation, dtype="float64")
    shape = dev.shape[1:]
    d2 = dev.reshape(dev.shape[0], -1)
    n_time, n_pix = d2.shape
    k = threshold_db / 2
    bar = threshold_db * confirm_fraction
    n_follow = min_consecutive_confirmations - 1

    s = np.zeros(n_pix)
    active = np.ones(n_pix, dtype=bool)
    result = np.full(n_pix, -1, dtype="int32")
    for t in range(n_time):
        d = d2[t]
        upd = active & np.isfinite(d)
        s[upd] = np.minimum(0.0, s[upd] + d[upd] - k)
        trip = np.flatnonzero(upd & (s < threshold_db))
        if trip.size == 0:
            continue
        if t + n_follow < n_time:
            with np.errstate(invalid="ignore"):
                ok = np.all(d2[t + 1:t + 1 + n_follow][:, trip] <= bar, axis=0)
        else:
            ok = np.zeros(trip.size, dtype=bool)       # not enough scenes left to confirm
        result[trip[ok]] = t
        active[trip[ok]] = False
        s[trip[~ok]] = 0.0                              # unconfirmed: reset and keep scanning
    return result.reshape(shape)


def run_change_detection():
    print("Loading time-series cube and forest mask...")
    ds, forest_mask = load_cube_and_mask()

    vh = mask_nodata(ds["VH"])
    print(f"Cube shape: {dict(vh.sizes)}")
    forest_mask = exclude_prior_hansen_loss(forest_mask, vh.time.values)
    print(f"Forest pixels in AOI: {int((forest_mask > 0).sum())} / {forest_mask.size}")

    print("Computing rolling baseline (this is the slow step, scales with #scenes x #pixels)...")
    if config.BASELINE_MODE == "same_season":
        baseline = compute_same_season_baseline(vh)
    else:
        baseline = compute_rolling_baseline(vh, config.BASELINE_MONTHS)
    deviation = vh - baseline  # negative = below-baseline, candidate loss signal

    n_time, n_y, n_x = vh.sizes["time"], vh.sizes["y"], vh.sizes["x"]
    loss_time_idx = np.full((n_y, n_x), -1, dtype="int32")  # -1 = no confirmed loss

    forest_mask_np = forest_mask.values > 0
    deviation_np = deviation.values  # (time, y, x)
    if config.REMOVE_PARK_SHIFT:
        deviation_np = remove_common_shift(deviation_np, forest_mask_np)

    print("Running CUSUM change detection (forest pixels only)...")
    found = detect_confirmed_loss_cube(deviation_np[:, forest_mask_np], config.VH_DROP_THRESHOLD_DB,
                                       config.MIN_CONSECUTIVE_CONFIRMATIONS)
    loss_time_idx[forest_mask_np] = found

    # Remove tiny speckle-sized blobs: label connected confirmed-loss regions
    # and drop any component smaller than MIN_PATCH_PIXELS.
    confirmed_mask = loss_time_idx >= 0
    labeled, n_features = ndimage.label(confirmed_mask)
    sizes = ndimage.sum(confirmed_mask, labeled, range(1, n_features + 1))
    small_labels = [i + 1 for i, s in enumerate(sizes) if s < config.MIN_PATCH_PIXELS]
    for lbl in small_labels:
        loss_time_idx[labeled == lbl] = -1

    print(f"Confirmed loss pixels (post speckle-blob filtering): {(loss_time_idx >= 0).sum()}")

    # --- Write raster output ---
    config.VECTORS_DIR.mkdir(parents=True, exist_ok=True)
    out_raster_path = config.VECTORS_DIR / "loss_raster.tif"

    # Pull CRS/transform from the ALIGNED forest mask, not from `ds` directly --
    # ds was opened from NetCDF and doesn't reliably carry georeferencing on
    # its rio accessor unless stack.py's ds.rio.write_crs() round-trips
    # perfectly through the netcdf write/read. Using forest_mask (which we
    # explicitly rio.reproject_match'd onto the cube's grid in
    # load_cube_and_mask) is the more trustworthy source of truth here.
    transform = forest_mask.rio.transform()
    crs = forest_mask.rio.crs

    profile = {
        "driver": "GTiff",
        "height": n_y,
        "width": n_x,
        "count": 1,
        "dtype": "int32",
        "crs": crs,
        "transform": transform,
        "nodata": -1,
    }
    with rasterio.open(out_raster_path, "w", **profile) as dst:
        dst.write(loss_time_idx, 1)
    print(f"Wrote loss raster to {out_raster_path}")

    # --- Write flat event list (date + approx pixel count per labeled blob) ---
    labeled, n_features = ndimage.label(loss_time_idx >= 0)
    times = pd.to_datetime(vh.time.values)
    events = []
    for lbl in range(1, n_features + 1):
        blob_mask = labeled == lbl
        if not blob_mask.any():
            continue
        # median detected time-index within the blob (robust to a few off pixels)
        idxs = loss_time_idx[blob_mask]
        median_idx = int(np.median(idxs[idxs >= 0]))
        events.append({
            "event_id": lbl,
            "detected_date": times[median_idx].date().isoformat(),
            "n_pixels": int(blob_mask.sum()),
        })

    events_df = pd.DataFrame(events)
    events_path = config.VECTORS_DIR / "loss_events.csv"
    events_df.to_csv(events_path, index=False)
    print(f"Wrote {len(events_df)} loss events to {events_path}")

    return out_raster_path, events_path


if __name__ == "__main__":
    run_change_detection()
