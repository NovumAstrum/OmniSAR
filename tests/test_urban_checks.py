"""urban_checks.py: Sentinel-2 can only rule a site out (green or water now), footprints that
predate the alerts mark changes on existing buildings, and no check ever raises a tier."""
import json

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import box

import config
import fetch_s2_dry
import forest_alerts
import urban_checks as uc

TR = from_origin(300_000, 3_740_000, 20, 20)


def test_ndvi_from_uint16_bands_does_not_wrap_around():
    assert uc.ndvi(np.array([3000], "uint16"), np.array([1000], "uint16"))[0] == pytest.approx(-0.5)


def test_scene_layers_mask_clouds_and_mark_water():
    z = {"red": np.array([[500, 500, 300]], "uint16"), "nir08": np.array([[2500, 2500, 200]], "uint16"),
         "scl": np.array([[4, 9, 6]], "uint8")}                      # vegetation, cloud, water
    nd, wa = uc.scene_layers(z)
    assert nd[0, 0] == pytest.approx(2000 / 3000) and np.isnan(nd[0, 1]) and nd[0, 2] < 0
    assert wa[0, 0] == 0 and np.isnan(wa[0, 1]) and wa[0, 2] == 1


def test_scene_layers_fall_back_to_b08_nir():
    z = {"red": np.array([[1000]], "uint16"), "nir": np.array([[3000]], "uint16"), "scl": np.array([[4]], "uint8")}
    assert uc.scene_layers(z)[0][0, 0] == pytest.approx(0.5)


def test_winter_composite_is_the_median_of_the_clear_scenes():
    def scene(red, scl=4):
        return {"red": np.full((2, 2), red, "uint16"), "nir08": np.full((2, 2), 3000, "uint16"),
                "scl": np.full((2, 2), scl, "uint8")}
    w = uc.winter_composites({2025: [("2025-11-22", scene(1000)), ("2025-11-25", scene(3000, scl=9)),
                                     ("2025-11-30", scene(2000))]})[2025]
    assert w["ndvi"][0, 0] == pytest.approx(np.median([0.5, 0.2])) and w["n"] == 3
    assert (w["first"], w["last"]) == ("2025-11-22", "2025-11-30")


def _winters():
    def mk(a, b):
        return {"first": a, "last": b, "n": 3}
    return {2022: mk("2022-11-21", "2022-12-06"), 2023: mk("2023-11-11", "2023-12-31"),
            2024: mk("2024-11-20", "2024-12-05"), 2025: mk("2025-11-22", "2025-11-30")}


@pytest.mark.parametrize("detected, before, now", [
    ("2024-05-29", 2023, 2025),          # D block: winter 2023 before, the latest winter now
    ("2024-01-15", 2022, 2025),          # winter 2023 ended < 60 days before: one more back
    ("2025-11-01", 2024, None),          # the latest winter starts 21 days after: no verdict yet
    ("2022-12-01", None, 2025),
])
def test_pick_winters_keeps_60_days_from_the_detection(detected, before, now):
    assert uc.pick_winters(detected, _winters()) == (before, now)


def test_outline_pixels_and_building_share():
    a, b = box(300_000, 3_739_900, 300_060, 3_740_000), box(300_200, 3_739_800, 300_240, 3_739_840)
    pix = uc.outline_pixels([a, b], (20, 20), TR)
    assert [len(p) for p in pix] == [15, 4] and sorted(pix[1]) == [170, 171, 190, 191]
    fp = [box(300_000, 3_739_900, 300_030, 3_740_000), box(400_000, 0, 400_010, 10)]
    assert np.allclose(uc.building_share([a, b], fp), [0.5, 0.0])
    assert np.allclose(uc.building_share([a, b], []), [0.0, 0.0])


def test_checks_only_lower_tiers_and_exclude_green_or_water_sites():
    df = pd.DataFrame({
        "alert_id": list("abcdef"),
        "tier": ["high", "high", "medium", "high", "high", "medium"],
        "ndvi_now": [0.2, 0.2, 0.7, 0.1, np.nan, np.nan],
        "water_now": [0.0, 0.0, 0.0, 0.9, np.nan, np.nan],
        "now_winter": pd.array([2025, 2025, 2025, 2025, None, 2025], dtype="Int64"),
        "building_share": [0.1, 0.8, 0.0, 0.0, 0.0, 0.6]})
    kept, out = uc.apply_checks(df)
    k = kept.set_index("alert_id")
    assert list(out.alert_id) == ["c", "d"] and list(out.s2_now) == ["green", "water"]
    assert tuple(k.loc["a", ["tier", "site", "s2_now"]]) == ("high", "open land", "not green")
    assert tuple(k.loc["b", ["tier", "radar_tier", "site"]]) == ("medium", "high", "existing building")
    assert tuple(k.loc["e", ["tier", "s2_now"]]) == ("high", "no winter yet")
    assert k.loc["f", "s2_now"] == "no S2 data"
    rank = {"medium": 0, "high": 1}
    assert all(rank[t] <= rank[r] for t, r in zip(kept.tier, kept.radar_tier))


def test_remove_offset_stores_uint16_without_wrapping():
    a = np.array([0, 999, 1000, 1500, 70000])
    assert fetch_s2_dry.remove_offset(a, 1000, "uint16").tolist() == [0, 0, 0, 500, 65535]
    assert fetch_s2_dry.remove_offset(a, 1000).dtype == np.float32


def test_forest_kml_keeps_its_name_and_description(tmp_path):
    g = gpd.GeoDataFrame({"alert_id": ["FA-0001"], "tier": ["high"], "cause": ["fire"], "area_ha": [1.0],
                          "period": ["2024-2025"], "change_after": ["2024-12-01"], "change_before": ["2025-12-01"],
                          "sources": ["S2+radar"], "s2_dnbr_median": [-0.4], "radar_change_db": [-1.0],
                          "fires_nearby": [2], "hansen_loss_years_nearby": ["none"], "lat": [33.7], "lon": [73.0]},
                         geometry=[box(73.0, 33.7, 73.001, 33.701)], crs=4326)
    forest_alerts.write_kml(g, tmp_path / "f.kml")
    text = (tmp_path / "f.kml").read_text()
    assert "<name>OmniSAR forest alerts</name>" in text and "dNBR -0.4" in text


@pytest.fixture
def setup(tmp_path, monkeypatch):
    """30 x 30 px grid with three alerts: A open land (stays high), B under a footprint (high ->
    medium), C still green in the latest winter (excluded)."""
    vec, out, s2 = tmp_path / "vectors", tmp_path / "outputs", tmp_path / "s2"
    for d in (vec, out, s2):
        d.mkdir()
    monkeypatch.setattr(config, "VECTORS_DIR", vec)
    monkeypatch.setattr(config, "OUTPUTS_DIR", out)
    grid = tmp_path / "grid.tif"
    with rasterio.open(grid, "w", driver="GTiff", height=30, width=30, count=1, dtype="float32",
                       crs="EPSG:32643", transform=TR) as dst:
        dst.write(np.zeros((1, 30, 30), "float32"))

    def cell_box(r0, r1, c0, c1):
        return box(300_000 + c0 * 20, 3_740_000 - r1 * 20, 300_000 + c1 * 20, 3_740_000 - r0 * 20)

    sites = {"UA-0001": ((2, 7, 2, 7), "2024-05-29", "high"), "UA-0002": ((10, 15, 10, 15), "2024-03-01", "high"),
             "UA-0003": ((20, 25, 20, 25), "2023-06-01", "medium")}
    rows = [{"alert_id": k, "type": "construction", "detected": d, "tier": t, "pattern": "transient",
             "peak_rise_db": 7.0, "latest_rise_db": 0.5, "days_elevated": 200, "area_ha": 1.0, "lat": 33.7, "lon": 73.0}
            for k, (_, d, t) in sites.items()]
    gpd.GeoDataFrame(rows, geometry=[cell_box(*w) for w, _, _ in sites.values()], crs=32643).to_crs(4326) \
        .to_file(vec / "urban_alerts_x.geojson", driver="GeoJSON")
    (out / "urban_alerts_x_summary.json").write_text(json.dumps({"monitored_area_ha": 36.0,
                                                                  "scenes": ["2022-06-09", "2026-11-10"]}))
    red = np.full((30, 30), 1000, "uint16")                      # NDVI 0.3 everywhere ...
    nir = np.full((30, 30), 1857, "uint16")
    manifest = {}
    for season, dates in (("2023-2024", ["2023-11-20", "2023-11-25"]), ("2025-2026", ["2025-11-22", "2025-11-25"])):
        r, n = red.copy(), nir.copy()
        if season == "2025-2026":
            r[2:7, 2:7], n[2:7, 2:7] = 1500, 2000                # ... A bare now (NDVI 0.14)
            r[20:25, 20:25], n[20:25, 20:25] = 500, 2833         # ... C green now (NDVI 0.7)
        for d in dates:
            np.savez_compressed(s2 / f"{d}.npz", red=r, nir08=n, scl=np.full((30, 30), 4, "uint8"))
        manifest[season] = dates
    (s2 / "selected.json").write_text(json.dumps(manifest))
    fp = tmp_path / "fp.gpkg"
    gpd.GeoDataFrame({"source": ["test"]}, geometry=[cell_box(10, 15, 10, 15)], crs=32643).to_crs(4326) \
        .to_file(fp, driver="GPKG")
    return {"scene_dir": s2, "grid_path": grid, "footprints_path": fp}, out, vec


def test_run_and_write_on_a_small_grid(setup):
    kw, out, vec = setup
    kept, excluded, meta = uc.run("urban_alerts_x", **kw)
    k = kept.set_index("alert_id")
    assert list(excluded.alert_id) == ["UA-0003"] and excluded.s2_now.iloc[0] == "green"
    assert tuple(k.loc["UA-0001", ["tier", "site", "s2_now"]]) == ("high", "open land", "not green")
    assert k.loc["UA-0001", "ndvi_now"] == pytest.approx(0.143, abs=0.001)
    assert k.loc["UA-0001", "ndvi_before"] == pytest.approx(0.3, abs=0.001)
    assert (k.loc["UA-0001", "before_winter"], k.loc["UA-0001", "now_winter"]) == (2023, 2025)
    assert tuple(k.loc["UA-0002", ["tier", "radar_tier", "site"]]) == ("medium", "high", "existing building")
    assert k.loc["UA-0002", "building_share"] == pytest.approx(1.0, abs=0.01)
    assert meta["checks"]["excluded"] == {"green": 1} and meta["checks"]["high_lowered_existing_building"] == 1

    s = uc.write(kept, excluded, meta, "urban_alerts_x")
    assert s["total_alerts"] == 2 and s["by_tier"] == {"high": 1, "medium": 1}
    assert json.loads((out / "urban_alerts_x_checked_summary.json").read_text())["checks"]["radar_alerts"] == 3
    back = gpd.read_file(vec / "urban_alerts_x_checked.geojson")
    assert sorted(back.alert_id) == ["UA-0001", "UA-0002"] and "now_winter" in back.columns
    assert pd.read_csv(out / "urban_alerts_x_checked_excluded.csv").alert_id.tolist() == ["UA-0003"]
    kml = (out / "urban_alerts_x_checked.kml").read_text()
    assert "OmniSAR urban construction alerts" in kml and "existing building" in kml and "dNBR" not in kml
