"""
Desk review: a short list of alert sites to check by eye on Google Earth historical imagery (or
on the ground, for the sites around FAST-NUCES). Each row says what the alert is based on, which
imagery dates to compare and what to look for; the reviewer writes yes / no / unclear.

The one question for every row: is the change the alert claims really there?
  forest rows: trees gone or thinned inside the outline between the two dates
  urban rows:  something built or being built inside the outline
  excluded rows (removed by urban_checks as green / water): yes = there IS construction, so the
               exclusion was wrong

Groups (selection rules, nothing hand-picked except that D block is a known reference):
  forest-radar      the radar forest-loss events (outputs/loss_events_review.csv)
  forest-no-fire    non-fire forest alerts of the last two winter pairs, plus earlier ones >= 2 ha
  test-area         FAST-NUCES test area: high-tier alerts, alerts within 500 m of the campus
                    (you can check these on the ground), and the ones the checks excluded
  ict-high          random sample of high-tier Islamabad alerts outside the test area: their
                    precision decides whether this layer can open tickets
  ict-medium        random sample of medium-tier Islamabad alerts
  ict-excluded      the largest excluded alert plus a random few (were the exclusions right?)
  reference         D block (UA-0032): construction known (began 2024); prefilled, never scored

Outputs: outputs/review_sites.csv (the sheet to fill in), outputs/review_sites.kml (open in Google
Earth: one folder per group), outputs/review_sites_meta.json (seed, sample and population sizes).
build refuses to overwrite a sheet that exists (it may hold verdicts): pass --force to replace it.

score reads the filled sheet -> outputs/review_results.json: per group yes / no / unclear and the
share of yes among yes + no (unclear rows are left out), with a 95% Wilson interval. A desk review
is not a field inspection, so nothing here is written to the database.

Run: python src/review_sites.py            (build)
     python src/review_sites.py score
"""
import argparse
import json
import sys
from math import sqrt
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402

SHEET, KML, META, RESULTS = "review_sites.csv", "review_sites.kml", "review_sites_meta.json", "review_results.json"
SEED = 0
N_ICT_HIGH, N_ICT_MEDIUM, N_ICT_EXCLUDED_RANDOM = 20, 10, 3
FOREST_BIG_HA = 2.0
CAMPUS_NEAR_M = 500
CAMPUS_CLOSE_M = 100          # these near-campus ones are priority 1
REFERENCE = {"UA-0032": "known construction: FAST D block, construction began 2024, 1st-2nd floor by Aug 2024"}
VERDICTS = ("yes", "no", "unclear")
METRIC_CRS = "EPSG:32643"

LOOK_FOR = {
    "forest": ("Trees gone or thinned inside the outline between the two dates: cut patch, stumps, new "
               "track or building, landslide, or a burn scar (no satellite fire was detected, so a small "
               "ground fire is still possible). no = the same canopy on both dates."),
    "forest-radar": ("Canopy turning into grass, scrub or bare ground around the detected date (radar saw "
                     "a lasting drop). no = the same canopy before and after."),
    "urban": ("Something built or being built inside the outline: cleared plot, foundations, concrete "
              "frame, scaffolding, a new roof, stacked material. The radar is brightest while the frame "
              "is open, so look at images from that time. no = field, crops, unchanged buildings, water "
              "or only parked vehicles."),
    "excluded": ("This alert was REMOVED because the site is {why} now. yes = there is construction after "
                 "all (the removal was wrong); no = no construction (the removal was right)."),
}

COLUMNS = ["review_id", "priority", "group", "alert_id", "layer", "db_alert_id", "kind", "tier", "area_ha", "lat", "lon",
           "when", "image_before", "image_after", "features", "look_for", "google_maps", "verdict", "notes"]


def _date(s, days=0):
    return (pd.Timestamp(str(s)[:10]) + pd.Timedelta(days=days)).date().isoformat()


def _maps(lat, lon):
    return f"https://www.google.com/maps/@{lat:.5f},{lon:.5f},300m/data=!3m1!1e3"


def _fmt(v, spec, missing="n/a"):
    return missing if v is None or pd.isna(v) else format(v, spec)


def forest_rows(alerts):
    """Non-fire forest alerts of the last two winter pairs, plus earlier non-fire ones >= 2 ha."""
    winters = sorted(p for p in alerts.period.unique() if str(p).startswith("winter"))
    nf = alerts[alerts.cause != "fire"]
    pick = nf[nf.period.isin(winters[-2:]) | (nf.area_ha >= FOREST_BIG_HA)]
    rows = []
    for r in pick.itertuples():
        hansen = str(r.hansen_loss_years_nearby)
        rows.append({
            "priority": 1 if (r.tier == "high" or r.area_ha >= FOREST_BIG_HA or hansen not in ("none", "nan")) else 2,
            "group": "forest-no-fire", "alert_id": r.alert_id, "layer": "forest_alerts", "kind": "forest", "tier": r.tier,
            "area_ha": r.area_ha, "lat": r.lat, "lon": r.lon, "when": r.period,
            "image_before": f"on or before {str(r.change_after)[:10]}",
            "image_after": f"on or after {str(r.change_before)[:10]} (or the latest image)",
            "features": (f"Sentinel-2 dNBR {_fmt(r.s2_dnbr_median, '+.2f')} (<= -0.35 flags loss); radar VH change "
                         f"{_fmt(r.radar_change_db, '+.2f')}{'' if pd.isna(r.radar_change_db) else ' dB'}; satellite fire hotspots nearby: {int(r.fires_nearby)}; "
                         f"Hansen loss nearby: {hansen}; sources: {r.sources}."),
            "look_for": LOOK_FOR["forest"], "geometry": r.geometry})
    return rows


def radar_event_rows(events, outlines):
    """One row per radar loss event; its outline = the detected pieces within 150 m of the event."""
    import geopandas as gpd
    ol = outlines.to_crs(METRIC_CRS)
    rows = []
    for e in events.itertuples():
        pt = gpd.GeoSeries(gpd.points_from_xy([e.lon], [e.lat]), crs=4326).to_crs(METRIC_CRS).iloc[0]
        near = ol[ol.distance(pt) <= 150]
        geom = (gpd.GeoSeries([near.union_all()], crs=METRIC_CRS).to_crs(4326).iloc[0] if len(near)
                else gpd.GeoSeries([pt.buffer(30)], crs=METRIC_CRS).to_crs(4326).iloc[0])
        rows.append({
            "priority": 1, "group": "forest-radar", "alert_id": f"event {e.event}", "layer": "loss_events_review",
            "kind": "forest-radar",
            "tier": "high", "area_ha": e.ha, "lat": e.lat, "lon": e.lon, "when": f"detected {e.detected}",
            "image_before": f"on or before {_date(e.detected, -365)}",
            "image_after": f"on or after {_date(e.detected, 30)}",
            "features": (f"Radar VH drop confirmed on {e.detected} ({e.pixels} px of 20 m); Hansen loss years "
                         f"nearby: {e.hansen_loss_years_nearby}."),
            "look_for": LOOK_FOR["forest-radar"], "geometry": geom})
    return rows


def urban_row(r, group, priority, layer):
    excluded = isinstance(getattr(r, "s2_now", None), str) and r.s2_now in ("green", "water")
    detected, days = str(r.detected)[:10], int(r.days_elevated)
    ndvi = (f"Sentinel-2 NDVI {_fmt(r.ndvi_before, '.2f')} (winter {_fmt(r.before_winter, '.0f')}) -> "
            f"{_fmt(r.ndvi_now, '.2f')} (winter {_fmt(r.now_winter, '.0f')})")
    return {
        "priority": priority, "group": group, "alert_id": r.alert_id, "layer": layer, "kind": "urban", "tier": r.tier,
        "area_ha": r.area_ha, "lat": r.lat, "lon": r.lon, "when": f"detected {detected}",
        "image_before": f"on or before {_date(detected, -120)}",
        "image_after": f"{detected} to {_date(detected, days)} (radar bright), or later",
        "features": (f"Radar VV rise peak +{r.peak_rise_db} dB, bright {days} days ({r.pattern}); "
                     f"{r.building_share:.0%} of the outline under the Feb 2026 building footprints; {ndvi}; "
                     f"Sentinel-2 now: {r.s2_now}; radar-only tier {r.radar_tier}."),
        "look_for": LOOK_FOR["excluded"].format(why=r.s2_now) if excluded else LOOK_FOR["urban"],
        "geometry": r.geometry}


def test_area_rows(kept, excluded, campus):
    """High-tier alerts, alerts within CAMPUS_NEAR_M of the campus outline, and the excluded ones."""
    k = kept.to_crs(METRIC_CRS)
    dist = k.distance(campus.to_crs(METRIC_CRS).union_all()).values
    layer = "urban_alerts_checked"
    rows = []
    for r, d in zip(kept.itertuples(), dist):
        if r.alert_id in REFERENCE:
            rows.append(urban_row(r, "reference", 1, layer) | {"verdict": "yes", "notes": f"prefilled: {REFERENCE[r.alert_id]}"})
        elif r.tier == "high" or d <= CAMPUS_NEAR_M:
            rows.append(urban_row(r, "test-area", 1 if (r.tier == "high" or d <= CAMPUS_CLOSE_M) else 2, layer))
    rows += [urban_row(r, "test-area", 1, "urban_alerts (excluded by the checks)") for r in excluded.itertuples()]
    return rows


def ict_rows(kept, excluded, test_area, rng):
    """Random samples outside the test area (it has its own group), plus the largest exclusion."""
    pool = outside(kept, test_area)
    rows = []
    for tier, n, group, prio in (("high", N_ICT_HIGH, "ict-high", 1), ("medium", N_ICT_MEDIUM, "ict-medium", 2)):
        cand = pool[pool.tier == tier]
        idx = np.sort(rng.choice(len(cand), size=min(n, len(cand)), replace=False))
        rows += [urban_row(r, group, prio, "urban_alerts_ict_checked") for r in cand.iloc[idx].itertuples()]
    if len(excluded):
        ex = excluded.sort_values("area_ha", ascending=False, kind="stable")
        rest = ex.iloc[1:]
        idx = np.sort(rng.choice(len(rest), size=min(N_ICT_EXCLUDED_RANDOM, len(rest)), replace=False))
        rows += [urban_row(r, "ict-excluded", 2, "urban_alerts_ict (excluded by the checks)") for r in pd.concat([ex.iloc[:1], rest.iloc[idx]]).itertuples()]
    return rows


def outside(alerts, area):
    """The alerts whose centre lies outside the area."""
    inside = alerts.to_crs(METRIC_CRS).centroid.within(area.to_crs(METRIC_CRS).union_all()).values
    return alerts[~inside]


def finish(rows, db_ids):
    """Sheet order, review IDs, the database's stable IDs where the alert is in it."""
    order = ["reference", "forest-radar", "forest-no-fire", "test-area", "ict-high", "ict-medium", "ict-excluded"]
    df = pd.DataFrame(rows)
    df["_g"] = df.group.map(order.index)
    df = df.sort_values(["priority", "_g"], kind="stable").drop(columns="_g").reset_index(drop=True)
    df["review_id"] = [f"R-{k + 1:03d}" for k in range(len(df))]
    df["db_alert_id"] = [db_ids.get((("forest" if k.startswith("forest") else "construction"), a), "")
                         if g not in ("ict-high", "ict-medium", "ict-excluded") else ""
                         for k, a, g in zip(df.kind, df.alert_id, df.group)]
    df["google_maps"] = [_maps(a, b) for a, b in zip(df.lat, df.lon)]
    for c in ("verdict", "notes"):
        df[c] = df[c].fillna("") if c in df else ""
    return df


def db_alert_ids(db_path=None):
    """(alert_type, run-local id) -> stable database id, for the active alerts."""
    import sqlite3
    db_path = Path(db_path or config.DATA_DIR / "omnisar.db")
    if not db_path.exists():
        return {}
    with sqlite3.connect(db_path) as con:
        return {(t, s): a for a, s, t in con.execute("SELECT alert_id, source_id, alert_type FROM alerts WHERE active=1")}


def write_kml(df, path):
    from xml.sax.saxutils import escape
    colours = {"reference": "ff00ff00", "forest-radar": "ff0000ff", "forest-no-fire": "ff00a5ff",
               "test-area": "ffff00ff", "ict-high": "ff0000ff", "ict-medium": "ff00a5ff", "ict-excluded": "ffaaaaaa"}
    folders = []
    for group, g in df.groupby("group", sort=False):
        pms = []
        for r in g.itertuples():
            geom = r.geometry
            parts = list(geom.geoms) if geom.geom_type == "MultiPolygon" else [geom]
            polys = "".join("<Polygon><outerBoundaryIs><LinearRing><coordinates>"
                            + " ".join(f"{x:.6f},{y:.6f},0" for x, y in p.exterior.coords)
                            + "</coordinates></LinearRing></outerBoundaryIs></Polygon>" for p in parts)
            desc = (f"{r.when}. Compare imagery {r.image_before} with {r.image_after}. {r.features} "
                    f"LOOK FOR: {r.look_for} Write yes / no / unclear in the sheet, row {r.review_id}.")
            pms.append(f"<Placemark><name>{escape(f'{r.review_id} {r.alert_id} [{r.tier}] {r.area_ha} ha')}</name>"
                       f"<description>{escape(desc)}</description><styleUrl>#{group}</styleUrl><MultiGeometry>"
                       f"<Point><coordinates>{r.lon},{r.lat},0</coordinates></Point>{polys}</MultiGeometry></Placemark>")
        folders.append(f"<Folder><name>{escape(group)} ({len(g)})</name>{''.join(pms)}</Folder>")
    styles = "".join(f'<Style id="{g}"><LineStyle><color>{c}</color><width>3</width></LineStyle>'
                     f'<PolyStyle><fill>0</fill></PolyStyle><IconStyle><color>{c}</color></IconStyle></Style>'
                     for g, c in colours.items())
    path.write_text('<?xml version="1.0" encoding="UTF-8"?><kml xmlns="http://www.opengis.net/kml/2.2">'
                    f"<Document><name>OmniSAR desk review</name>{styles}{''.join(folders)}</Document></kml>")


def build(force=False, seed=SEED):
    import geopandas as gpd
    out = config.OUTPUTS_DIR
    if (out / SHEET).exists() and not force:
        raise SystemExit(f"{out / SHEET} exists and may hold verdicts; pass --force to replace it")
    v = config.VECTORS_DIR
    forest = gpd.read_file(v / "forest_alerts.geojson")
    events = pd.read_csv(config.OUTPUTS_DIR / "loss_events_review.csv")
    outlines = gpd.read_file(v / "loss_polygons.geojson")
    ta_kept = gpd.read_file(v / "urban_alerts_checked.geojson")
    ta_excl = _excluded(gpd.read_file(v / "urban_alerts.geojson"), "urban_alerts")
    ict_kept = gpd.read_file(v / "urban_alerts_ict_checked.geojson")
    ict_excl = _excluded(gpd.read_file(v / "urban_alerts_ict.geojson"), "urban_alerts_ict")
    campus = gpd.read_file(config.CONFIG_DIR / "fast_campus.geojson")
    test_area = gpd.read_file(config.URBAN_AREA_PATH)
    rng = np.random.default_rng(seed)
    pool = outside(ict_kept, test_area)
    rows = (radar_event_rows(events, outlines) + forest_rows(forest) + test_area_rows(ta_kept, ta_excl, campus)
            + ict_rows(ict_kept, ict_excl, test_area, rng))
    df = finish(rows, db_alert_ids())
    out.mkdir(parents=True, exist_ok=True)
    df[COLUMNS].to_csv(out / SHEET, index=False)
    write_kml(df, out / KML)
    meta = {"seed": seed, "rows": int(len(df)), "rows_by_group": df.group.value_counts().to_dict(),
            "priority_1": int((df.priority == 1).sum()),
            "population": {"ict-high": int((ict_kept.tier == "high").sum()),
                           "ict-medium": int((ict_kept.tier == "medium").sum()),
                           "ict-excluded": int(len(ict_excl)), "forest_alerts": int(len(forest))},
            "sampled_from": {"ict-high": int((pool.tier == "high").sum()), "ict-medium": int((pool.tier == "medium").sum()),
                             "ict-excluded": int(len(ict_excl))},
            "note": "ict-high / ict-medium are random samples (seed above) of the alerts whose centre is outside "
                    "the test area; ict-excluded = the largest exclusion plus a random few"}
    (out / META).write_text(json.dumps(meta, indent=2))
    return df, meta


def _excluded(radar_layer, stem):
    """Excluded alerts: the outlines from the unchecked layer, the check columns from the CSV."""
    ex = pd.read_csv(config.OUTPUTS_DIR / f"{stem}_checked_excluded.csv")
    geo = radar_layer.set_index("alert_id").geometry
    import geopandas as gpd
    return gpd.GeoDataFrame(ex, geometry=list(geo.loc[ex.alert_id]), crs=radar_layer.crs)


def wilson(k, n, z=1.96):
    if n == 0:
        return None
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [round(c - h, 3), round(c + h, 3)]


def score(sheet=None):
    sheet = Path(sheet or config.OUTPUTS_DIR / SHEET)
    df = pd.read_csv(sheet, dtype=str, keep_default_na=False)
    v = df.verdict.str.strip().str.lower()
    bad = df[(v != "") & ~v.isin(VERDICTS)]
    if len(bad):
        raise SystemExit(f"verdicts must be one of {VERDICTS}; check rows {', '.join(bad.review_id)}")
    df["v"] = v
    out = {}
    for group, g in df[df.group != "reference"].groupby("group", sort=False):
        c = {x: int((g.v == x).sum()) for x in VERDICTS}
        n = c["yes"] + c["no"]
        out[group] = {"rows": int(len(g)), "reviewed": int((g.v != "").sum()), **c,
                      "share_yes": round(c["yes"] / n, 3) if n else None, "share_yes_95ci": wilson(c["yes"], n)}
    res = {"groups": out, "meaning": {
        "share_yes": "of the reviewed rows with a clear answer, the share where the claimed change is visible "
                     "(for *-excluded groups: the share where the exclusion was WRONG)",
        "unclear": "left out of share_yes"}, "source": str(sheet)}
    (config.OUTPUTS_DIR / RESULTS).write_text(json.dumps(res, indent=2))
    return res


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", nargs="?", default="build", choices=("build", "score"))
    ap.add_argument("--force", action="store_true", help="replace an existing sheet (its verdicts are lost)")
    a = ap.parse_args()
    if a.action == "build":
        _, m = build(force=a.force)
        print(json.dumps(m, indent=1))
    else:
        print(json.dumps(score(), indent=1))
