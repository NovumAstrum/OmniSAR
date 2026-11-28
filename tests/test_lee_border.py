"""
Fix 3 (repo issue: preprocess.py replaced NaN with 0 before the Lee filter).

Pixels outside the AOI (or no-data holes inside it) were set to zero power
before filtering, so every window touching them mixed in zeros. Results:
  * pixels near the border were biased down by several dB, and
  * the zero/non-zero contrast looked like "structure", so the filter backed
    off and border pixels kept their raw speckle.
Where the valid footprint changes between dates (frame edges, no-data
strips), that bias appears on one date and not the other: a fake VH drop of
exactly the kind change detection calls clearing. These tests pin the fix.
"""
import numpy as np
import pytest
from scipy.ndimage import uniform_filter

from preprocess import lee_filter, linear_to_db

THRESHOLD_DB = -3.0  # config.VH_DROP_THRESHOLD_DB default


def _old_lee_with_zero_fill(img, window_size=5):
    """The pre-fix behaviour, reproduced for comparison only."""
    valid = np.isfinite(img)
    x = np.where(valid, img, 0.0)
    m = uniform_filter(x, size=window_size)
    v = uniform_filter(x ** 2, size=window_size) - m ** 2
    w = v / (v + np.var(x) + 1e-10)
    return np.where(valid, m + w * (x - m), np.nan)


def _disc_aoi(n=60, r=24):
    yy, xx = np.mgrid[:n, :n]
    return (yy - n / 2) ** 2 + (xx - n / 2) ** 2 <= r ** 2


def _border_ring(aoi, width=2):
    from scipy.ndimage import binary_erosion
    return aoi & ~binary_erosion(aoi, iterations=width)


def test_no_bias_at_aoi_border_on_flat_scene():
    aoi = _disc_aoi()
    img = np.where(aoi, 0.05, np.nan)  # -13 dB, typical forest VH

    new_db = linear_to_db(lee_filter(img, 5))
    old_db = linear_to_db(_old_lee_with_zero_fill(img, 5))
    ring = _border_ring(aoi)

    assert np.nanmax(np.abs(new_db[aoi] - (-13.0103))) < 1e-6
    # Sanity: the old code really was biased here (measured: about -1.4 dB).
    assert np.min(old_db[ring] - (-13.0103)) < -1.0


def test_outside_aoi_stays_nan():
    aoi = _disc_aoi()
    out = lee_filter(np.where(aoi, 0.05, np.nan), 5)
    assert np.all(np.isnan(out[~aoi]))
    assert np.all(np.isfinite(out[aoi]))


def test_explicit_valid_mask_is_honoured():
    img = np.full((20, 20), 0.05)
    img[:, :10] = 0.0  # zeros that are really no-data
    out = lee_filter(img, 5, valid_mask=img > 0)
    assert np.all(np.isnan(out[:, :10]))
    assert np.allclose(out[:, 10:], 0.05)


def test_border_pixels_are_actually_despeckled():
    """Speckle variance in the border ring should drop as much as in the interior."""
    rng = np.random.default_rng(7)
    aoi = _disc_aoi()
    ring = _border_ring(aoi)
    speckle = rng.gamma(4.0, 0.25, size=(200,) + aoi.shape)
    raw = np.where(aoi, 0.05 * speckle, np.nan)

    new = np.stack([lee_filter(r, 5) for r in raw])

    raw_var = np.nanvar(raw[:, ring])
    assert np.all(np.isfinite(new[:, ring]))
    assert np.nanvar(new[:, ring]) < 0.5 * raw_var


def test_nodata_strip_on_one_date_adds_no_false_alarms():
    """
    Stable forest, 200 trials. On one date a no-data strip (e.g. a frame
    edge) appears. Compare single-scene pixel alarms (VH more than 3 dB below
    the true level) next to the strip, with and without the strip, on the
    same speckle draws. Single-pixel alarms from pure speckle are expected
    (CUSUM + confirmation remove those later); the strip must not add many.
    Measured: old code 3277 vs 164 (20x); new code 195 vs 164.
    """
    rng = np.random.default_rng(11)
    n = 60
    strip = np.zeros((n, n), bool)
    strip[:, 28:32] = True
    neighbours = np.zeros((n, n), bool)
    neighbours[:, 24:28] = True
    neighbours[:, 32:36] = True
    base_db = linear_to_db(np.full((n, n), 0.05))

    counts = {"new_with": 0, "new_without": 0, "old_with": 0, "old_without": 0}
    shift_new = []
    for _ in range(200):
        clean = 0.05 * rng.gamma(4.0, 0.25, size=(n, n))
        holed = np.where(strip, np.nan, clean)
        for name, f in (("new", lee_filter), ("old", _old_lee_with_zero_fill)):
            d_with = linear_to_db(f(holed, 5)) - base_db
            d_without = linear_to_db(f(clean, 5)) - base_db
            counts[f"{name}_with"] += int(np.sum(d_with[neighbours] < THRESHOLD_DB))
            counts[f"{name}_without"] += int(np.sum(d_without[neighbours] < THRESHOLD_DB))
            if name == "new":
                shift_new.append(np.mean(d_with[neighbours] - d_without[neighbours]))

    assert counts["new_with"] <= 1.5 * counts["new_without"]
    assert abs(np.mean(shift_new)) < 0.05  # no systematic dB shift next to the strip
    assert counts["old_with"] > 5 * counts["old_without"]  # the bug this guards against


def test_matches_original_filter_when_nothing_is_masked():
    rng = np.random.default_rng(3)
    img = 0.05 * rng.gamma(4.0, 0.25, size=(40, 40))
    np.testing.assert_allclose(lee_filter(img, 5), _old_lee_with_zero_fill(img, 5), rtol=1e-6)


def test_all_invalid_returns_all_nan():
    assert np.all(np.isnan(lee_filter(np.full((5, 5), np.nan), 3)))
