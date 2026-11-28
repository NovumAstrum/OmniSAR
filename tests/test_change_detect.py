"""
Regression tests for change_detect.py's CUSUM logic and, critically, the
multi-scene confirmation fix described in the README: the original check
only required a follow-up scene to be "below zero" (which ordinary noise
satisfies routinely), letting single noisy dips get wrongly confirmed as
real forest loss. The fix requires follow-up scenes to be below a real
fraction of the threshold instead.

These tests use synthetic deviation series (baseline-subtracted VH, dB) and
never touch real Sentinel-1 data, so they run anywhere, instantly, and
should be re-run after any change to change_detect.py, config.VH_DROP_THRESHOLD_DB,
or config.MIN_CONSECUTIVE_CONFIRMATIONS.
"""
import numpy as np
import pytest

import config
from change_detect import cusum_detect, detect_confirmed_loss


class TestCusumDetect:
    def test_catches_a_sustained_drop(self):
        rng = np.random.default_rng(1)
        series = rng.normal(loc=0.0, scale=1.0, size=150)
        series[80:] -= 5.0  # sustained ~5 dB drop starting at index 80

        idx = cusum_detect(series, threshold_db=-3.0)

        assert idx is not None
        # Should trip at or shortly after the true onset, not far off from it.
        assert 80 <= idx <= 85

    def test_returns_none_when_nothing_changes(self):
        rng = np.random.default_rng(2)
        series = rng.normal(loc=0.0, scale=0.5, size=150)  # calm, low-noise, no drop

        idx = cusum_detect(series, threshold_db=-3.0)

        assert idx is None

    def test_all_nan_series_returns_none(self):
        series = np.full(50, np.nan)
        assert cusum_detect(series, threshold_db=-3.0) is None


class TestDetectConfirmedLoss:
    """Tests the actual function called from the per-pixel loop in
    run_change_detection() -- the raw CUSUM trip point plus the
    multi-scene confirmation check together."""

    def test_confirms_a_genuine_sustained_drop(self):
        rng = np.random.default_rng(3)
        series = rng.normal(loc=0.0, scale=1.0, size=150)
        series[80:] -= 5.0

        idx = detect_confirmed_loss(series, threshold_db=-3.0, min_consecutive_confirmations=2)

        assert idx is not None
        assert 80 <= idx <= 85

    def test_rejects_an_isolated_single_scene_spike(self):
        """
        A single unusually noisy scene dips well past threshold, but the
        very next scene is back at baseline. This must NOT be confirmed --
        this is exactly the false-positive pattern the fix targets.
        """
        series = np.zeros(150)
        series[50] = -12.0  # one big isolated dip
        # everything else, including the follow-up scene, is at baseline (0.0)

        idx = detect_confirmed_loss(series, threshold_db=-3.0, min_consecutive_confirmations=2)

        assert idx is None

    def test_regression_old_bug_would_have_confirmed_the_spike_above(self):
        """
        Documents *why* the fix matters, using the same series as the test
        above. The old rule asked only "is the follow-up scene below zero?"
        -- and a follow-up scene sitting exactly at baseline (deviation ==
        0.0) satisfies "<= 0" and would have been wrongly confirmed. The
        reconstruction of the old rule below exists only to prove this;
        it is not used anywhere in the pipeline.
        """
        series = np.zeros(150)
        series[50] = -12.0
        threshold_db = -3.0
        min_consecutive = 2

        change_idx = cusum_detect(series, threshold_db)
        assert change_idx == 50, "sanity check: the spike should still trip raw CUSUM"

        old_follow_up = series[change_idx + 1: change_idx + min_consecutive]
        old_rule_would_confirm = np.sum(old_follow_up <= 0) >= min_consecutive - 1
        assert old_rule_would_confirm, (
            "sanity check: this reproduces the old bug on this input"
        )

        # The current, fixed code must not make the same mistake.
        assert detect_confirmed_loss(series, threshold_db, min_consecutive) is None

    def test_zero_false_positives_on_pure_noise(self):
        """
        The headline claim from the README: across many synthetic
        noise-only pixels (no real change at all), the confirmed-loss rate
        should be zero, using the pipeline's actual configured threshold
        and confirmation window (config.VH_DROP_THRESHOLD_DB,
        config.MIN_CONSECUTIVE_CONFIRMATIONS) so this test reflects
        whatever the real pipeline is currently set to run with.
        """
        rng = np.random.default_rng(7)
        n_trials = 200
        n_time = 150

        false_positives = 0
        for _ in range(n_trials):
            series = rng.normal(loc=0.0, scale=1.0, size=n_time)
            idx = detect_confirmed_loss(
                series, config.VH_DROP_THRESHOLD_DB, config.MIN_CONSECUTIVE_CONFIRMATIONS
            )
            if idx is not None:
                false_positives += 1

        assert false_positives == 0, (
            f"{false_positives}/{n_trials} synthetic noise-only series were "
            "wrongly confirmed as loss -- re-check VH_DROP_THRESHOLD_DB / "
            "MIN_CONSECUTIVE_CONFIRMATIONS, per the README's own warning "
            "about re-running this sanity check after any threshold change."
        )

    def test_short_series_near_end_is_not_confirmed(self):
        """
        A drop starting too close to the end of the series has no room for
        the required follow-up confirmations yet. detect_confirmed_loss
        should return None rather than confirm prematurely or crash on the
        short slice -- this is expected, conservative behavior (the most
        recent real events will always lag a few scenes behind "now").
        """
        series = np.zeros(10)
        series[-1] = -12.0  # drop on the very last scene, no follow-up exists

        idx = detect_confirmed_loss(series, threshold_db=-3.0, min_consecutive_confirmations=2)

        assert idx is None


class TestRescanAfterUnconfirmedTrip:
    """
    Before 2026-11-22 an unconfirmed CUSUM trip ended the search for that
    pixel: one rainy dip early on made it blind to a real clearing later.
    Re-scanning gives noise more chances, so the confirmation was tightened
    at the same time (config.MIN_CONSECUTIVE_CONFIRMATIONS / CONFIRM_FRACTION).
    """

    def _detect(self, series):
        return detect_confirmed_loss(series, config.VH_DROP_THRESHOLD_DB,
                                     config.MIN_CONSECUTIVE_CONFIRMATIONS)

    def test_real_drop_after_an_isolated_spike_is_still_found(self):
        series = np.zeros(150)
        series[30] = -12.0      # one-scene dip (rain), not confirmed
        series[90:] = -5.0      # real sustained clearing later
        idx = self._detect(series)
        assert idx is not None and 90 <= idx <= 92

    def test_several_spikes_then_a_real_drop(self):
        series = np.zeros(150)
        series[[10, 40, 70]] = -12.0
        series[110:] = -5.0
        idx = self._detect(series)
        assert idx is not None and 110 <= idx <= 112

    def test_spikes_alone_are_still_rejected(self):
        series = np.zeros(150)
        series[[10, 40, 70, 100, 130]] = -12.0
        assert self._detect(series) is None

    def test_two_scene_dip_is_not_enough(self):
        """Trip + one follow-up below the bar used to confirm; now two are needed."""
        series = np.zeros(150)
        series[50:52] = -6.0
        assert self._detect(series) is None

    def test_false_alarms_with_rain_spikes_stay_low_and_below_old_rule(self):
        """
        Noise (sd 1 dB) plus four one-scene -8 dB dips per pixel. Measured
        2026-11-22 on 5,000 pixels: old rule 9.4%, current rule 0.04%.
        Guard: current <= 0.5% and far below the old rule on the same series.
        """
        rng = np.random.default_rng(11)
        series_set = []
        for _ in range(2000):
            s = rng.normal(0.0, 1.0, size=150)
            s[rng.choice(150, size=4, replace=False)] -= 8.0
            series_set.append(s)

        def old_rule(s):  # no re-scan, one follow-up <= threshold/2
            i = cusum_detect(s, -3.0)
            return i is not None and i + 1 < len(s) and s[i + 1] <= -1.5

        new_rate = np.mean([self._detect(s) is not None for s in series_set])
        old_rate = np.mean([old_rule(s) for s in series_set])
        assert new_rate <= 0.005, f"{new_rate:.2%} of noise+spike pixels confirmed"
        assert new_rate < old_rate / 20, (new_rate, old_rate)


class TestPriorHansenLoss:
    """WorldCover is a 2021 map; patches cleared 2021-22 must not be monitored."""

    def test_removes_only_loss_in_the_gap_years(self):
        from change_detect import drop_prior_loss
        forest = np.ones(6, dtype=bool)
        # no loss, 2019, 2021, 2022, 2023, no Hansen data
        hansen = np.array([0, 19, 21, 22, 23, -1])
        kept, n = drop_prior_loss(forest, hansen, 2021, 2022)
        assert kept.tolist() == [True, True, False, False, True, True]
        assert n == 2

    def test_nothing_removed_when_window_is_empty(self):
        from change_detect import drop_prior_loss
        forest = np.ones(3, dtype=bool)
        kept, n = drop_prior_loss(forest, np.array([21, 22, 23]), 2021, 2020)
        assert kept.all() and n == 0

    def test_first_detectable_year_for_our_cube(self):
        from change_detect import first_detectable_year
        times = np.array(["2022-06-09", "2026-11-10"], dtype="datetime64[ns]")
        assert first_detectable_year(times, baseline_months=8) == 2023


def test_exclude_prior_hansen_loss_on_real_grids(tmp_path, monkeypatch):
    """Hansen (EPSG:4326, 30 m) reprojected onto a UTM forest mask; a 2022
    clearing is removed, a 2024 one is kept for detection."""
    import rasterio
    import rioxarray  # noqa: F401
    import xarray as xr
    from rasterio.transform import from_origin
    import change_detect
    import validate

    utm_x0, utm_y0, res = 300_000.0, 3_740_000.0, 20.0
    mask = (xr.DataArray(np.ones((50, 50), dtype="uint8"), dims=("y", "x"))
            .rio.write_crs("EPSG:32643").rio.write_transform(from_origin(utm_x0, utm_y0, res, res)))

    # Hansen tile covering the mask: west part cleared 2022, east part 2024.
    hp = tmp_path / "Hansen_GFC-2025-v1.13_lossyear_40N_070E.tif"
    code = np.zeros((200, 200), dtype="uint8")
    code[:, :22], code[:, 22:] = 22, 24   # split at ~72.8455E, mid-mask
    lon0, lat1 = 72.84, 33.80   # around (300000, 3740000) in UTM 43N
    with rasterio.open(hp, "w", driver="GTiff", height=200, width=200, count=1, dtype="uint8",
                       crs="EPSG:4326", transform=from_origin(lon0, lat1, 0.00025, 0.00025)) as dst:
        dst.write(code, 1)
    monkeypatch.setattr(validate, "download_gfc_lossyear", lambda aoi, d: ([hp], "GFC-2025-v1.13"))

    times = np.array(["2022-06-09", "2026-11-10"], dtype="datetime64[ns]")
    out = change_detect.exclude_prior_hansen_loss(mask, times)
    assert out.shape == mask.shape and out.rio.crs == mask.rio.crs
    removed = (mask.values > 0) & ~(out.values > 0)
    assert 0 < removed.sum() < mask.size          # 2022 part gone, 2024 part kept


class TestGridAndNodata:
    def test_uncovered_cube_cells_are_not_forest(self):
        """reproject_match used to fill cells the mask doesn't cover with 255."""
        import xarray as xr
        import rioxarray  # noqa: F401
        from rasterio.transform import from_origin
        from change_detect import align_forest_mask

        mask = np.ones((10, 10), dtype="uint8")                     # ~1 km x 1 km, all forest
        # Like the real cube (rioxarray.open_rasterio): pixel-centre x/y coords.
        target = (xr.DataArray(np.zeros((40, 40), dtype="float32"), dims=("y", "x"),
                               coords={"x": 305010 + 20 * np.arange(40),
                                       "y": 3741490 - 20 * np.arange(40)})
                  .rio.write_crs("EPSG:32643"))  # 800 m square, partly outside the mask
        out = align_forest_mask(mask, from_origin(72.9, 33.8, 0.001, 0.001), "EPSG:4326", target)
        vals = set(np.unique(out.values).tolist())
        assert vals <= {0, 1}, vals
        assert 0 < (out.values == 1).sum() < out.size
        assert out.rio.crs == target.rio.crs and out.rio.transform() == target.rio.transform()
        assert out.shape == target.shape

    def test_floor_values_become_nan(self):
        import xarray as xr
        from change_detect import mask_nodata
        vh = xr.DataArray(np.array([-14.0, -30.0, -18.0, -30.0]))
        out = mask_nodata(vh, floor_db=-30.0)
        assert np.isnan(out.values[[1, 3]]).all() and out.values[0] == -14.0

    def test_one_missing_date_is_not_a_drop(self):
        """With -30 dB kept as a value, a gap date is a ~16 dB 'drop'; as NaN it's skipped."""
        series = np.zeros(150)
        series[60] = np.nan
        assert detect_confirmed_loss(series, config.VH_DROP_THRESHOLD_DB,
                                     config.MIN_CONSECUTIVE_CONFIRMATIONS) is None


def test_mask_pixel_is_forest_only_if_mostly_trees():
    """Four 10 m WorldCover cells per 20 m cube pixel: forest only if >= half are trees."""
    import xarray as xr
    import rioxarray  # noqa: F401
    from rasterio.transform import from_origin
    from change_detect import align_forest_mask

    fine = np.array([[1, 0, 1, 1],
                     [0, 0, 1, 0],      # top-left 1/4 trees, top-right 3/4
                     [0, 0, 0, 1],
                     [0, 0, 1, 0]],     # bottom-left 0/4, bottom-right exactly 2/4
                    dtype="uint8")
    target = (xr.DataArray(np.zeros((2, 2), dtype="float32"), dims=("y", "x"),
                           coords={"x": [300010.0, 300030.0], "y": [3740030.0, 3740010.0]})
              .rio.write_crs("EPSG:32643"))
    out = align_forest_mask(fine, from_origin(300000, 3740040, 10, 10), "EPSG:32643", target)
    assert out.values.tolist() == [[0, 1], [0, 1]]


class TestRollingBaseline:
    """compute_rolling_baseline never ran on a real cube before 2026-11-23 (it crashed)."""

    def _cube(self, n=30, step_days=12):
        import pandas as pd
        import xarray as xr
        t = pd.date_range("2022-06-09", periods=n, freq=f"{step_days}D")
        vals = np.arange(n, dtype="float32")[:, None, None] * np.ones((n, 2, 3), "float32")
        return xr.DataArray(vals, dims=("time", "y", "x"), coords={"time": t})

    def test_shape_and_full_window_requirement(self):
        from change_detect import compute_rolling_baseline
        vh = self._cube()
        b = compute_rolling_baseline(vh, baseline_months=2)        # 60 days = 5 scenes back
        assert b.shape == vh.shape and list(b.time.values) == list(vh.time.values)
        first = int(np.argmax(np.isfinite(b.values[:, 0, 0])))
        assert vh.time.values[first] - vh.time.values[0] >= np.timedelta64(60, "D")
        assert np.isnan(b.values[:first]).all()                   # no detection before a full window

    def test_median_of_previous_scenes_only(self):
        from change_detect import compute_rolling_baseline
        b = compute_rolling_baseline(self._cube(), baseline_months=2)
        # scene 10 at day 120: window [day 60, day 120) = scenes 5..9 -> median 7, scene 10 excluded
        assert b.values[10, 0, 0] == 7.0

    def test_missing_values_are_skipped(self):
        from change_detect import compute_rolling_baseline
        vh = self._cube()
        vh.values[5:9, 0, 0] = np.nan                             # gaps in the window
        b = compute_rolling_baseline(vh, baseline_months=2)
        assert np.isnan(b.values[10, 0, 0])                       # only 1 valid scene left < 3
        assert b.values[10, 1, 1] == 7.0                          # other pixels unaffected


class TestSeasonAndWeather:
    """
    The first real Margalla run (2026-11-23) put 31 of 32 events in one dark
    winter: a park-wide weather drop read against a summer-heavy 8-month
    baseline. These rebuild that situation synthetically.
    """

    def _cube(self, n_y=12, n_x=12, seed=0, dark_winter=True, clearing=True):
        import pandas as pd
        import xarray as xr
        rng = np.random.default_rng(seed)
        t = pd.date_range("2022-06-09", "2026-11-10", freq="12D")
        doy = t.day_of_year.values
        season = 0.7 * np.cos(2 * np.pi * (doy - 200) / 365.25)        # bright Jul, dark Jan
        arr = -14.0 + season[:, None, None] + rng.normal(0, 0.5, (len(t), n_y, n_x))
        if dark_winter:                                                # whole park, one winter
            w = (t >= "2024-11-01") & (t <= "2025-01-15")
            arr[w] -= 1.4
        if clearing:                                                   # one 3x3 clearing
            arr[t >= "2025-03-01", 2:5, 2:5] -= 5.0
        return xr.DataArray(arr.astype("float32"), dims=("time", "y", "x"), coords={"time": t})

    def _detect(self, vh, mode, remove_shift):
        from change_detect import (compute_rolling_baseline, compute_same_season_baseline,
                                   remove_common_shift)
        base = compute_same_season_baseline(vh) if mode == "same_season" else compute_rolling_baseline(vh, 8)
        dev = (vh - base).values
        forest = np.ones(dev.shape[1:], dtype=bool)
        if remove_shift:
            dev = remove_common_shift(dev, forest)
        hits = np.zeros(dev.shape[1:], dtype=bool)
        for y in range(dev.shape[1]):
            for x in range(dev.shape[2]):
                hits[y, x] = detect_confirmed_loss(dev[:, y, x], config.VH_DROP_THRESHOLD_DB,
                                                   config.MIN_CONSECUTIVE_CONFIRMATIONS) is not None
        return hits

    def test_same_season_baseline_cancels_the_seasonal_cycle(self):
        from change_detect import compute_rolling_baseline, compute_same_season_baseline
        vh = self._cube(dark_winter=False, clearing=False)
        same = (vh - compute_same_season_baseline(vh)).values[:, 5, 5]
        trail = (vh - compute_rolling_baseline(vh, 8)).values[:, 5, 5]
        with np.errstate(all="ignore"), __import__("warnings").catch_warnings():
            __import__("warnings").simplefilter("ignore", RuntimeWarning)  # early dates: all NaN
            same_med = np.nanmedian((vh - compute_same_season_baseline(vh)).values, axis=(1, 2))
            trail_med = np.nanmedian((vh - compute_rolling_baseline(vh, 8)).values, axis=(1, 2))
        assert np.nanmax(np.abs(same_med)) < 0.5      # seasonal cycle cancelled
        assert np.nanmin(trail_med) < -0.8            # 8-month baseline sees a fake winter "drop"
        assert np.isfinite(same).sum() > 0 and np.isfinite(trail).sum() > 0

    def test_park_wide_shift_is_removed_local_change_kept(self):
        from change_detect import remove_common_shift
        dev = np.zeros((3, 10, 10), dtype="float32")
        dev[1] -= 1.4                       # weather: whole park on date 1
        dev[2, 0:2, 0:2] -= 5.0             # clearing: 4 pixels on date 2
        out = remove_common_shift(dev, np.ones((10, 10), dtype=bool))
        assert np.allclose(out[1], 0.0)
        assert np.allclose(out[2, 0:2, 0:2], -5.0) and np.allclose(out[2, 5:, 5:], 0.0)

    def test_old_setup_false_alarms_in_dark_winter_new_setup_does_not(self):
        vh = self._cube()
        clearing = np.zeros((12, 12), dtype=bool)
        clearing[2:5, 2:5] = True
        new = self._detect(vh, "same_season", remove_shift=True)
        assert new[clearing].all()                      # the real clearing is found
        assert not new[~clearing].any()                 # nothing else
        old = self._detect(vh, "trailing", remove_shift=False)
        assert old[~clearing].sum() > 10                # the bug this replaces


@pytest.mark.parametrize("threshold,min_conf,frac", [(-3.0, 4, 2 / 3), (-3.0, 2, 0.5), (-1.5, 3, 2 / 3), (-2.0, 1, 0.5)])
def test_cube_detector_matches_per_pixel_detector(threshold, min_conf, frac):
    """The vectorized detector must give exactly the per-pixel answer, NaNs and edge cases included."""
    from change_detect import detect_confirmed_loss_cube
    rng = np.random.default_rng(42)
    dev = rng.normal(0, 1.2, (120, 30, 40))
    dev[rng.random(dev.shape) < 0.05] = np.nan                     # gaps
    dev[rng.random(dev.shape) < 0.03] -= 8.0                       # one-scene dips
    dev[70:, 5:12, 5:12] -= 4.0                                    # a clearing
    dev[115:, 20:25, 30:35] -= 6.0                                 # too late to confirm
    fast = detect_confirmed_loss_cube(dev, threshold, min_conf, frac)
    slow = np.array([[(lambda r: -1 if r is None else r)(
        detect_confirmed_loss(dev[:, y, x], threshold, min_conf, frac))
        for x in range(dev.shape[2])] for y in range(dev.shape[1])])
    assert np.array_equal(fast, slow)
    assert (fast >= 0).sum() > 0
