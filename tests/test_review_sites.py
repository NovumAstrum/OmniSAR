"""review_sites.py: rule-based site selection, samples outside the test area, no overwrite of a
sheet that may hold verdicts, and scoring that ignores unclear rows and the known reference."""
import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from shapely.geometry import box

import config
import review_sites as rs

X0, Y0 = 300_000, 3_730_000          # UTM 43N metres


def cell(x, y, size=40):
    return box(X0 + x, Y0 + y, X0 + x + size, Y0 + y + size)


def urban(ids, tiers, xs, **extra):
    n = len(ids)
    cols = {"alert_id": ids, "tier": tiers, "detected": ["2024-05-29"] * n, "pattern": ["transient"] * n,
            "peak_rise_db": [7.0] * n, "days_elevated": [120] * n, "area_ha": [0.2] * n, "lat": [33.7] * n,
            "lon": [73.0] * n, "building_share": [0.0] * n, "ndvi_before": [0.2] * n, "before_winter": [2023] * n,
            "ndvi_now": [0.25] * n, "now_winter": [2025] * n, "s2_now": ["not green"] * n, "radar_tier": tiers}
    cols.update(extra)
    return gpd.GeoDataFrame(cols, geometry=[cell(x, 0) for x in xs], crs=32643)


def test_forest_rows_pick_non_fire_in_the_last_two_winters_or_big_ones():
    periods = ["winter 2021-2022 -> 2022-2023"] * 2 + ["winter 2023-2024 -> 2024-2025", "winter 2024-2025 -> 2025-2026",
                                                         "winter 2024-2025 -> 2025-2026", "radar 2026-06-12"]
    f = gpd.GeoDataFrame({
        "alert_id": [f"FA-{k}" for k in range(6)], "period": periods,
        "cause": ["no fire detected", "no fire detected", "no fire detected", "fire", "no fire detected", "no fire detected"],
        "area_ha": [5.0, 0.3, 0.3, 0.3, 0.3, 0.2], "tier": ["medium", "medium", "high", "high", "medium", "medium"],
        "change_after": ["2021-12-06"] * 6, "change_before": ["2022-11-21"] * 6, "s2_dnbr_median": [-0.4] * 5 + [np.nan],
        "radar_change_db": [np.nan] + [-0.6] * 5, "fires_nearby": [0] * 6, "hansen_loss_years_nearby": ["none"] * 6,
        "sources": ["sentinel-2"] * 6, "lat": [33.7] * 6, "lon": [73.0] * 6},
        geometry=[cell(k * 100, 0) for k in range(6)], crs=32643)
    rows = {r["alert_id"]: r for r in rs.forest_rows(f)}
    # FA-0 big (earlier winter), FA-2 + FA-4 last two winters; FA-3 fire; FA-1 small and early; FA-5 not a winter pair
    assert sorted(rows) == ["FA-0", "FA-2", "FA-4"]
    assert (rows["FA-0"]["priority"], rows["FA-2"]["priority"], rows["FA-4"]["priority"]) == (1, 1, 2)
    assert "radar VH change n/a;" in rows["FA-0"]["features"] and "-0.60 dB" in rows["FA-2"]["features"]


def test_test_area_rows_prefill_the_reference_and_rank_near_campus_sites():
    kept = urban(["UA-0032", "UA-0001", "UA-0002", "UA-0003", "UA-0004"], ["high", "high", "medium", "medium", "medium"],
                 [0, 2000, 60, 300, 3000])
    excluded = urban(["UA-0009"], ["high"], [5000], s2_now=["green"], ndvi_now=[0.6])
    campus = gpd.GeoDataFrame(geometry=[cell(0, 0)], crs=32643)
    rows = {r["alert_id"]: r for r in rs.test_area_rows(kept, excluded, campus)}
    assert sorted(rows) == ["UA-0001", "UA-0002", "UA-0003", "UA-0009", "UA-0032"]     # UA-0004: medium, far
    assert rows["UA-0032"]["group"] == "reference" and rows["UA-0032"]["verdict"] == "yes"
    assert (rows["UA-0002"]["priority"], rows["UA-0003"]["priority"]) == (1, 2)       # 20 m vs 260 m from campus
    assert "REMOVED because the site is green" in rows["UA-0009"]["look_for"]


def test_ict_samples_come_from_outside_the_test_area_and_are_reproducible():
    n = 60
    kept = urban([f"UA-{k:04d}" for k in range(n)], ["high", "medium"] * (n // 2), [k * 100 for k in range(n)])
    excluded = urban(["UA-9000", "UA-9001", "UA-9002"], ["medium"] * 3, [0, 100, 200], s2_now=["water"] * 3,
                     area_ha=[1.0, 50.0, 0.5])
    test_area = gpd.GeoDataFrame(geometry=[box(X0, Y0, X0 + 1000, Y0 + 100)], crs=32643)   # holds the first 10
    a = rs.ict_rows(kept, excluded, test_area, np.random.default_rng(0))
    b = rs.ict_rows(kept, excluded, test_area, np.random.default_rng(0))
    assert [r["alert_id"] for r in a] == [r["alert_id"] for r in b]
    high = [r for r in a if r["group"] == "ict-high"]
    medium = [r for r in a if r["group"] == "ict-medium"]
    assert len(high) == rs.N_ICT_HIGH and len(medium) == rs.N_ICT_MEDIUM
    assert all(int(r["alert_id"][3:]) >= 10 for r in high + medium)
    ex = [r["alert_id"] for r in a if r["group"] == "ict-excluded"]
    assert ex[0] == "UA-9001" and sorted(ex) == ["UA-9000", "UA-9001", "UA-9002"]       # largest first, then the rest


def test_finish_orders_by_priority_and_links_database_ids():
    rows = [{"priority": 2, "group": "ict-medium", "alert_id": "UA-0001", "kind": "urban", "lat": 33.7, "lon": 73.0},
            {"priority": 1, "group": "test-area", "alert_id": "UA-0001", "kind": "urban", "lat": 33.7, "lon": 73.0},
            {"priority": 1, "group": "forest-radar", "alert_id": "event 4", "kind": "forest-radar", "lat": 33.7, "lon": 73.0}]
    df = rs.finish(rows, {("construction", "UA-0001"): "C-1"})
    assert list(df.group) == ["forest-radar", "test-area", "ict-medium"] and list(df.review_id) == ["R-001", "R-002", "R-003"]
    assert list(df.db_alert_id) == ["", "C-1", ""]          # ICT layers are not in the database: no false link


def test_build_never_overwrites_a_sheet(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "OUTPUTS_DIR", tmp_path)
    (tmp_path / rs.SHEET).write_text("review_id,verdict\nR-001,yes\n")
    with pytest.raises(SystemExit, match="--force"):
        rs.build()


def test_score_leaves_out_unclear_rows_and_the_reference(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "OUTPUTS_DIR", tmp_path)
    pd.DataFrame({"review_id": [f"R-{k}" for k in range(6)],
                  "group": ["reference", "ict-high", "ict-high", "ict-high", "ict-high", "ict-excluded"],
                  "verdict": ["yes", "yes", "No ", "unclear", "", "no"]}).to_csv(tmp_path / rs.SHEET, index=False)
    g = rs.score()["groups"]
    assert "reference" not in g
    assert (g["ict-high"]["rows"], g["ict-high"]["reviewed"], g["ict-high"]["share_yes"]) == (4, 3, 0.5)
    assert g["ict-excluded"]["share_yes"] == 0.0 and len(g["ict-high"]["share_yes_95ci"]) == 2
    pd.DataFrame({"review_id": ["R-1"], "group": ["ict-high"], "verdict": ["maybe"]}).to_csv(tmp_path / rs.SHEET, index=False)
    with pytest.raises(SystemExit, match="R-1"):
        rs.score()


def test_wilson_interval():
    assert rs.wilson(0, 0) is None
    lo, hi = rs.wilson(10, 20)
    assert lo == pytest.approx(0.299, abs=0.001) and hi == pytest.approx(0.701, abs=0.001)
