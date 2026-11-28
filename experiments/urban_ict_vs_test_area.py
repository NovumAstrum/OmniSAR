"""
Does the all-ICT tiled run (src/urban_ict.py) agree with the validated test-area run
(src/urban_detect.py) inside the test area? The two differ only in the Lee filter's scene
variance (whole city vs the 4 x 4 km clip) and the tile window used for the area median.

Matches by outline overlap (any shared area). Also reports where FAST D block (UA-0032 in the
test-area run) went, and the alert density of each run. Writes outputs/urban_ict_vs_test_area.json.
"""
import json
import sys

import geopandas as gpd

sys.path.insert(0, sys.argv[1])
import config  # noqa: E402

D_BLOCK = (73.01743, 33.65639)          # UA-0032 centre in the test-area run (lon, lat)

test = gpd.read_file(config.VECTORS_DIR / "urban_alerts.geojson").to_crs(32643)
ict = gpd.read_file(config.VECTORS_DIR / "urban_alerts_ict.geojson").to_crs(32643)
area = gpd.read_file(config.URBAN_AREA_PATH).to_crs(32643)
inside = ict[ict.geometry.centroid.within(area.geometry.union_all())]


def matched(a, b):
    """Rows of a whose outline shares area with any outline in b."""
    if a.empty or b.empty:
        return a.iloc[0:0]
    j = gpd.sjoin(a[["geometry"]], b[["geometry"]], predicate="intersects")
    return a.loc[sorted(set(j.index))]


# test-area alerts are matched against ALL tile-run alerts: a site on the test area's edge may
# have its tile-run centre just outside it
m_test, m_ict = matched(test, ict), matched(inside, test)
d = gpd.GeoSeries(gpd.points_from_xy([D_BLOCK[0]], [D_BLOCK[1]]), crs=4326).to_crs(32643).iloc[0]
dblock = ict[ict.geometry.distance(d) <= 50]
summary = json.loads((config.OUTPUTS_DIR / "urban_alerts_ict_summary.json").read_text())
test_summary = json.loads((config.OUTPUTS_DIR / "urban_alerts_summary.json").read_text())
out = {
    "test_area_run": {"alerts": int(len(test)), "high": int((test.tier == "high").sum())},
    "ict_run_inside_test_area": {"alerts": int(len(inside)), "high": int((inside.tier == "high").sum())},
    "test_alerts_also_in_ict_run": {"alerts": int(len(m_test)), "high": int((m_test.tier == "high").sum())},
    "ict_alerts_also_in_test_run": {"alerts": int(len(m_ict)), "high": int((m_ict.tier == "high").sum())},
    "d_block_in_ict_run": dblock.drop(columns="geometry").to_dict("records"),
    "alerts_per_1000_ha": {
        "test_area_run": round(len(test) / test_summary["monitored_area_ha"] * 1000, 1),
        "ict_run_whole_area": round(summary["total_alerts"] / summary["monitored_area_ha"] * 1000, 1),
        "ict_run_high_whole_area": round(summary["by_tier"].get("high", 0) / summary["monitored_area_ha"] * 1000, 2),
    },
}
(config.OUTPUTS_DIR / "urban_ict_vs_test_area.json").write_text(json.dumps(out, indent=2, default=str))
print(json.dumps(out, indent=1, default=str))
