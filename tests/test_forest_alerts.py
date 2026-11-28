"""forest_alerts.py rules on synthetic data (no network, no real cube)."""
import json

import numpy as np
import pandas as pd
import pytest

import forest_alerts as fa


def test_scene_wide_offset_is_removed_local_drop_kept():
    before = np.full((20, 20), 0.5)
    after = before - 0.2                       # whole scene darker (illumination / dryness)
    after[5:9, 5:9] -= 0.5                     # a real burn scar
    d = fa.relative_change(after, before, np.ones((20, 20), bool))
    assert abs(d[15, 15]) < 1e-9 and d[6, 6] == pytest.approx(-0.5)


def test_patches_respect_threshold_size_and_zone():
    d = np.zeros((30, 30))
    d[2:5, 2:5] = -0.6                         # 9 px: kept
    d[10:12, 10:12] = -0.6                     # 4 px: too small
    d[20:24, 20:24] = -0.2                     # weak: below threshold
    d[2:5, 25:28] = -0.6                       # 9 px but outside zone
    zone = np.ones((30, 30), bool)
    zone[:, 24:] = False
    lab, keep = fa.change_patches(d, zone)
    assert len(keep) == 1 and (lab == keep[0]).sum() == 9 and lab[3, 3] == keep[0]


@pytest.mark.parametrize("s2,radar,fire,tier,cause", [
    (True, False, False, "medium", "no fire detected"),
    (True, True, False, "high", "no fire detected"),
    (True, False, True, "high", "fire"),
    (False, True, False, "medium", "no fire detected"),   # strict radar alone
    (False, True, True, "high", "fire"),
])
def test_tier_and_cause(s2, radar, fire, tier, cause):
    assert fa.classify(s2, radar, fire) == (tier, cause)


def test_fires_must_be_near_and_in_the_window():
    m = np.zeros((10, 10), bool)
    m[4:6, 4:6] = True
    yy, xx = np.indices(m.shape)
    px_x, px_y = xx * 20.0 + 10, -(yy * 20.0 + 10)          # 20 m grid
    fires = pd.DataFrame({"x": [100.0, 100.0, 2000.0], "y": [-100.0, -100.0, -100.0],
                          "t": pd.to_datetime(["2024-05-10", "2023-05-10", "2024-05-10"])})
    near = fa.fires_near(m, px_x, px_y, fires, pd.Timestamp("2024-01-01"), pd.Timestamp("2024-12-31"))
    assert len(near) == 1 and near.t.iloc[0] == pd.Timestamp("2024-05-10")


def test_composites_use_only_manifest_dates_and_mask_clouds(tmp_path):
    def scene(name, nir, swir, scl):
        sh = (4, 4)
        np.savez(tmp_path / f"{name}.npz", red=np.full(sh, 500.0), nir=np.full(sh, nir),
                 swir22=np.full(sh, swir), scl=np.full(sh, scl, dtype="uint8"))
    scene("2024-12-05", 3000.0, 1000.0, 4)    # NBR 0.5
    scene("2024-12-20", 3000.0, 1000.0, 9)    # cloud: masked
    scene("2025-01-10", 1000.0, 3000.0, 4)    # on disk but NOT in manifest: ignored
    comps = fa.load_s2_composites(np.ones((4, 4), bool), scene_dir=tmp_path,
                                  manifest={"2024-2025": ["2024-12-05", "2024-12-20"]})
    assert comps["2024-2025"]["dates"] == ["2024-12-05", "2024-12-20"]
    assert np.allclose(comps["2024-2025"]["nbr"], 0.5)


def test_radar_event_mostly_inside_an_s2_alert_leaves_no_fragment_alert():
    loss = np.full((30, 30), -1)
    loss[2:5, 2:5] = 7                         # 9 px, nowhere near S2: its own radar-only alert
    loss[15:17, 10:13] = 9                     # 6 px; only column 12 (2 px) lies past the S2 patch + 1 px slack
    covered = np.zeros((30, 30), bool)
    covered[12:20, 4:11] = True                # S2 alert covering most of the second event
    got = fa.radar_only_patches(loss, covered, min_px=4)
    assert len(got) == 1 and got[0].sum() == 9 and got[0][3, 3]
    assert len(fa.radar_only_patches(loss, covered, min_px=2)) == 2      # the 2 px remnant counts at min 2


def test_zero_swir_is_no_data_not_healthy_forest(tmp_path):
    sh = (4, 4)
    swir = np.full(sh, 1000.0)
    swir[0, 0] = 0.0                           # missing band value: NBR would read exactly 1
    np.savez(tmp_path / "2024-12-05.npz", red=np.full(sh, 500.0), nir=np.full(sh, 3000.0),
             swir22=swir, scl=np.full(sh, 4, dtype="uint8"))
    comps = fa.load_s2_composites(np.ones(sh, bool), scene_dir=tmp_path, manifest={"2024-2025": ["2024-12-05"]})
    nbr = comps["2024-2025"]["nbr"]
    assert np.isnan(nbr[0, 0]) and np.allclose(nbr[1:, 1:], 0.5)
