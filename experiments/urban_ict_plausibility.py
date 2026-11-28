"""
Is the all-ICT urban layer (src/urban_ict.py) plausible? Read-only checks; nothing is changed.

1. Building hit rate: share of alerts whose outline touches a Microsoft building footprint
   (release 2026-02-03, data/reference/buildings/ict_buildings.gpkg), against a size-matched chance
   rate: every alert outline moved to a random spot in ICT outside the park, 20 repeats. Construction
   from 2023-25 should usually sit on a footprint by 2026; noise scattered over fields and hills
   should hit footprints no more often than chance.
2. Alert density vs building density in 4 x 4 km cells: real construction concentrates where the
   city is built or growing; noise spreads evenly.

Caveats: the footprints carry no imagery date; a hit is also expected for noise on existing
buildings (bright roofs, vehicles), so a high hit rate alone does not prove construction.

Writes outputs/urban_ict_plausibility.json and the map outputs/urban_alerts_ict_map.png.
Run: .venv/bin/python experiments/urban_ict_plausibility.py "$PWD/src"
"""
import json
import sys

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely

sys.path.insert(0, sys.argv[1])
import config  # noqa: E402

REPEATS = 20
CELL_M = 4000
MIN_CELL_HA = 400                      # cells with less of ICT-outside-park than this are left out
D_BLOCK = (73.01743, 33.65639)
rng = np.random.default_rng(0)

alerts = gpd.read_file(config.VECTORS_DIR / "urban_alerts_ict.geojson").to_crs(32643)
alerts["year"] = alerts["detected"].astype(str).str[:4]
area = gpd.GeoSeries([config.load_city_area()], crs=4326).to_crs(32643).iloc[0]
shapely.prepare(area)
bld = gpd.read_file(config.REFERENCE_DIR / "buildings" / "ict_buildings.gpkg").to_crs(32643)
tree = shapely.STRtree(bld.geometry.values)


def touches_building(geoms):
    out = np.zeros(len(geoms), dtype=bool)
    out[np.unique(tree.query(np.asarray(geoms), predicate="intersects")[0])] = True
    return out


def random_points(n):
    minx, miny, maxx, maxy = area.bounds
    got = []
    while sum(len(g) for g in got) < n:
        x, y = rng.uniform(minx, maxx, 4 * n), rng.uniform(miny, maxy, 4 * n)
        ok = shapely.contains_xy(area, x, y)
        got.append(np.column_stack([x[ok], y[ok]]))
    return np.vstack(got)[:n]


geoms = alerts.geometry.values
cent = shapely.centroid(geoms)
cxy = np.column_stack([shapely.get_x(cent), shapely.get_y(cent)])
alerts["on_building"] = touches_building(geoms)
coords, which = shapely.get_coordinates(geoms, return_index=True)
chance = []
for _ in range(REPEATS):
    shift = random_points(len(geoms)) - cxy
    moved = shapely.set_coordinates(np.array(geoms, dtype=object).copy(), coords + shift[which])
    chance.append(float(touches_building(moved).mean()))

d = gpd.GeoSeries(gpd.points_from_xy([D_BLOCK[0]], [D_BLOCK[1]]), crs=4326).to_crs(32643).iloc[0]
near_d = alerts[alerts.distance(d) <= 50]

# 4 x 4 km cells over ICT outside the park
minx, miny, maxx, maxy = area.bounds
cells = [shapely.box(x, y, x + CELL_M, y + CELL_M)
         for x in np.arange(minx, maxx, CELL_M) for y in np.arange(miny, maxy, CELL_M)]
cg = gpd.GeoDataFrame(geometry=cells, crs=32643)
cg["area_ha"] = cg.intersection(area).area / 1e4
cg = cg[cg.area_ha >= MIN_CELL_HA].reset_index(drop=True)
b_pts = gpd.GeoDataFrame(geometry=bld.geometry.centroid, crs=32643)
b_pts = b_pts[shapely.contains_xy(area, b_pts.geometry.x.values, b_pts.geometry.y.values)]
a_pts = gpd.GeoDataFrame(alerts[["tier"]], geometry=gpd.GeoSeries(cent, crs=32643))
for name, pts in (("buildings", b_pts), ("alerts", a_pts), ("high", a_pts[a_pts.tier == "high"])):
    j = gpd.sjoin(pts, cg[["geometry"]], predicate="within")
    cg[name] = j.groupby("index_right").size().reindex(cg.index, fill_value=0).values
cg["buildings_per_ha"] = cg.buildings / cg.area_ha
cg["tercile"] = pd.qcut(cg.buildings_per_ha.rank(method="first"), 3, labels=["least built", "middle", "most built"])
terciles = []
for t, g in cg.groupby("tercile", observed=True):
    terciles.append({"cells": str(t), "n": int(len(g)), "area_ha": round(float(g.area_ha.sum()), 1),
                     "buildings_per_ha": [round(float(g.buildings_per_ha.min()), 2), round(float(g.buildings_per_ha.max()), 2)],
                     "alerts_per_1000_ha": round(float(g.alerts.sum() / g.area_ha.sum() * 1000), 1),
                     "high_per_1000_ha": round(float(g.high.sum() / g.area_ha.sum() * 1000), 2)})


def rate(mask):
    return round(float(alerts.loc[mask, "on_building"].mean()), 3) if mask.any() else None


out = {
    "alerts": int(len(alerts)),
    "buildings_in_area": int(len(b_pts)),
    "building_hit_rate": {"all": rate(alerts.tier.notna()), "high": rate(alerts.tier == "high"),
                          "medium": rate(alerts.tier == "medium"),
                          "by_year": {y: rate(alerts.year == y) for y in sorted(alerts.year.unique())}},
    "chance_hit_rate": {"mean": round(float(np.mean(chance)), 3), "min": round(min(chance), 3),
                        "max": round(max(chance), 3), "repeats": REPEATS},
    "d_block_alert_on_building": [bool(v) for v in near_d.on_building],
    "cells_4km": {"n": int(len(cg)), "min_cell_ha": MIN_CELL_HA,
                  "spearman_alert_vs_building_density": round(float(
                      (cg.alerts / cg.area_ha).corr(cg.buildings_per_ha, method="spearman")), 2),
                  "terciles": terciles},
}
(config.OUTPUTS_DIR / "urban_ict_plausibility.json").write_text(json.dumps(out, indent=2))
print(json.dumps(out, indent=1))

# map: hue = tier only (team design rule); park grey, test area outlined
import matplotlib  # noqa: E402
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

fig, ax = plt.subplots(figsize=(9, 7.5), dpi=150)
gpd.read_file(config.CROP_AOI_PATH).to_crs(32643).boundary.plot(ax=ax, color="#555", lw=0.8)
config.load_aoi().to_crs(32643).plot(ax=ax, color="#d9d9d9", lw=0)
for tier, colour, size in (("medium", "#f28e2b", 2), ("high", "#c8102e", 6)):
    p = a_pts[a_pts.tier == tier]
    p.plot(ax=ax, color=colour, markersize=size, lw=0, label=f"{tier} ({len(p):,})")
gpd.read_file(config.URBAN_AREA_PATH).to_crs(32643).boundary.plot(ax=ax, color="black", lw=1, ls="--")
ax.set_title("Urban construction alerts, ICT outside the Margalla park, 2023-2026 (Sentinel-1 VV rise)", fontsize=9)
ax.legend(loc="lower left", fontsize=8, frameon=False)
ax.set_axis_off()
fig.savefig(config.OUTPUTS_DIR / "urban_alerts_ict_map.png", bbox_inches="tight")
