"""
Regression tests for the two preprocessing primitives called out as
"tested and verified" in the README: the Lee speckle filter and the
linear-to-dB conversion. These don't need real Sentinel-1 data -- they're
pure numeric functions, so synthetic arrays are enough to pin down their
behavior and catch a future regression.
"""
import numpy as np
import pytest

from preprocess import lee_filter, linear_to_db


class TestLeeFilter:
    def test_reduces_variance_on_speckled_data(self):
        """
        Multiplicative speckle noise on a flat true scene should end up with
        much lower variance after filtering -- that's the entire point of
        the filter. Use a fixed seed so the test is deterministic.
        """
        rng = np.random.default_rng(42)
        true_scene = np.full((64, 64), 100.0)
        # Multiplicative speckle: Gamma-distributed noise with mean 1, like
        # real SAR intensity speckle.
        speckle = rng.gamma(shape=4.0, scale=0.25, size=true_scene.shape)
        noisy = true_scene * speckle

        filtered = lee_filter(noisy, window_size=5)

        assert np.var(filtered) < np.var(noisy) * 0.5, (
            "Lee filter should substantially reduce variance on homogeneous "
            "speckled input"
        )
        # Filtering shouldn't drag the mean far from the true value.
        assert filtered.mean() == pytest.approx(true_scene.mean(), rel=0.1)

    def test_preserves_a_strong_edge(self):
        """
        The Lee filter is supposed to smooth flat regions while backing off
        near real structure. A hard step edge should survive filtering,
        not get blurred away like a naive box/Gaussian blur would do.
        """
        img = np.zeros((40, 40))
        img[:, 20:] = 50.0  # sharp vertical edge down the middle

        filtered = lee_filter(img, window_size=5)

        # Far from the edge on each side, values should stay close to the
        # original flat levels.
        left = filtered[:, 5]
        right = filtered[:, 35]
        assert left.mean() == pytest.approx(0.0, abs=1.0)
        assert right.mean() == pytest.approx(50.0, abs=1.0)
        # The transition should still be a real jump, not smeared flat.
        assert filtered[:, 35].mean() - filtered[:, 5].mean() > 40

    def test_zero_variance_input_does_not_divide_by_zero(self):
        """A perfectly flat patch has zero local variance -- must not NaN out."""
        flat = np.full((20, 20), 7.0)
        filtered = lee_filter(flat, window_size=5)
        assert np.all(np.isfinite(filtered))
        assert filtered == pytest.approx(7.0)


class TestLinearToDb:
    def test_known_values(self):
        arr = np.array([1.0, 0.5, 0.1, 0.01])
        db = linear_to_db(arr, floor_db=-30.0)
        expected = 10 * np.log10(arr)
        np.testing.assert_allclose(db, expected, rtol=1e-6)

    def test_zero_and_negative_are_floored(self):
        arr = np.array([0.0, -1.0, -0.001])
        db = linear_to_db(arr, floor_db=-30.0)
        np.testing.assert_allclose(db, [-30.0, -30.0, -30.0])

    def test_extremely_small_values_are_floored_not_negative_infinity(self):
        arr = np.array([1e-12])
        db = linear_to_db(arr, floor_db=-30.0)
        assert np.isfinite(db[0])
        assert db[0] == -30.0

    def test_custom_floor_is_respected(self):
        arr = np.array([0.0])
        db = linear_to_db(arr, floor_db=-40.0)
        assert db[0] == -40.0

    def test_nan_input_is_floored(self):
        arr = np.array([np.nan, 1.0])
        db = linear_to_db(arr, floor_db=-30.0)
        assert db[0] == -30.0
        assert db[1] == pytest.approx(0.0)
