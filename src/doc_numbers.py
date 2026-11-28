"""
Every figure the competition document quotes, each with the file it comes from (rule 5: numbers
in reports come from files, never from memory). Reads the run outputs and the database (read-only)
and writes outputs/doc_numbers.md (a table to copy from) and outputs/doc_numbers.json.

    python src/doc_numbers.py
    python src/doc_numbers.py --db <copy>.db

A figure whose file is missing is listed as "missing" with the command that makes it, so a gap
shows up instead of a stale number. Shares and sums are computed here from the file's own values.
"""
import argparse
import csv
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402

MAKES = {  # file -> the command that writes it
    "validation_hansen.json": "python src/validate.py",
    "s2_vs_radar.csv": "python experiments/s2_vs_radar.py \"$PWD/src\"",
    "firms_match.csv": "python experiments/firms_match.py \"$PWD/src\"",
    "hansen_park_loss_by_year.csv": "(no script in the repo makes it: an ad-hoc analysis)",
    "forest_alerts_summary.json": "python src/forest_alerts.py",
    "urban_alerts_summary.json": "python src/urban_detect.py",
    "urban_alerts.csv": "python src/urban_detect.py",
    "urban_alerts_checked_summary.json": "python src/urban_checks.py --test-area",
    "urban_alerts_ict_summary.json": "python src/urban_ict.py",
    "urban_alerts_ict_checked_summary.json": "python src/urban_checks.py",
    "urban_ict_plausibility.json": "python experiments/urban_ict_plausibility.py \"$PWD/src\"",
    "urban_ict_vs_test_area.json": "python experiments/urban_ict_vs_test_area.py \"$PWD/src\"",
    "review_results.json": "python src/review_sites.py score (after the desk review)",
}


def fmt(v):
    if isinstance(v, bool) or v is None:
        return "none yet" if v is None else str(v)
    if isinstance(v, int):
        return f"{v:,}"
    return str(v)


class Sheet:
    def __init__(self, outputs):
        self.outputs, self.rows, self.section = Path(outputs), [], ""

    def add(self, label, value, source):
        self.rows.append({"section": self.section, "figure": label, "value": fmt(value), "source": source})

    def missing(self, name):
        self.add(f"(all figures from {name})", "missing", f"run {MAKES.get(name, '?')}")

    def json(self, name):
        p = self.outputs / name
        if not p.exists():
            self.missing(name)
            return None
        return json.loads(p.read_text())

    def csv(self, name):
        p = self.outputs / name
        if not p.exists():
            self.missing(name)
            return None
        with p.open(newline="") as f:
            return list(csv.DictReader(f))

    def keys(self, name, data, items):
        """items = (label, "dotted.key.path") pairs read from one JSON file."""
        for label, path in items:
            v = data
            for k in path.split("."):
                v = v[int(k)] if isinstance(v, list) else v[k]
            self.add(label, v, f"outputs/{name}: {path}")


def forest(s):
    s.section = "Forest: radar detector vs Hansen"
    name = "validation_hansen.json"
    if (d := s.json(name)) is not None:
        s.add("Hansen check window (years)", f"{d['window'][0]}-{d['window'][1]}", f"outputs/{name}: window")
        s.keys(name, d, [("Hansen version", "hansen_version"), ("Park area (OSM outline), ha", "aoi.area_ha"),
                         ("Judgeable forest pixels", "pixels.judgeable"), ("Pixel precision", "pixels.precision"),
                         ("Pixel recall", "pixels.recall"),
                         ("False-alarm rate on stable forest", "pixels.false_alarm_rate_on_stable_forest"),
                         ("Our patches", "patches.ours"), ("Our patches touching Hansen loss", "patches.ours_touching_hansen_loss"),
                         ("Hansen loss patches", "patches.hansen"), ("Hansen patches we detected", "patches.hansen_detected_by_us")])
    s.section = "Forest: sensors compared (share of Hansen loss pixels flagged at 1% false alarms)"
    name = "s2_vs_radar.csv"
    for r in s.csv(name) or []:
        s.add(f"Hansen {r['hansen_year']} loss, {r['sensor']}",
              f"{r['loss_px_flagged']} px ({r['share_flagged']}), patches {r['hansen_patches_touched']}",
              f"outputs/{name}: row hansen_year={r['hansen_year']}, sensor={r['sensor']}")
    s.section = "Forest: fires (FIRMS hotspot within 400 m vs chance)"
    name = "firms_match.csv"
    for r in s.csv(name) or []:
        s.add(r["alerts"], f"{r['with_fire_nearby']} of {r['n']} ({r['share']}); chance {r['chance_share']}",
              f"outputs/{name}: row alerts={r['alerts']}")
    name = "hansen_park_loss_by_year.csv"
    if (rows := s.csv(name)) is not None:
        years = [int(r["year"]) for r in rows]
        note = " (no script in the repo makes this file)"
        s.add(f"Hansen loss inside the park {min(years)}-{max(years)}, ha",
              round(sum(float(r["ha"]) for r in rows), 2), f"outputs/{name}: sum of column ha{note}")
        last = max(rows, key=lambda r: int(r["year"]))
        s.add(f"Hansen loss inside the park in {last['year']}, ha", float(last["ha"]),
              f"outputs/{name}: row year={last['year']}{note}")


def forest_alerts(s):
    s.section = "Forest alert layer (Sentinel-2 + radar + FIRMS)"
    name = "forest_alerts_summary.json"
    if (d := s.json(name)) is None:
        return
    s.keys(name, d, [("Alerts", "total_alerts"), ("Area, ha", "total_area_ha"), ("High tier", "by_tier.high"),
                     ("Medium tier", "by_tier.medium"), ("Cause: fire", "by_cause.fire"),
                     ("Cause: no fire detected", "by_cause.no fire detected")])
    for period, v in d["by_period"].items():
        s.add(f"{period}: alerts / high / fire / ha", f"{v['alerts']} / {v['high']} / {v['fire']} / {v['area_ha']}",
              f"outputs/{name}: by_period.{period}")


def urban(s):
    s.section = "Construction: FAST-NUCES test area"
    name = "urban_alerts_summary.json"
    if (d := s.json(name)) is not None:
        s.keys(name, d, [("Monitored area, ha", "monitored_area_ha"), ("Alerts", "total_alerts"),
                         ("Area, ha", "total_area_ha"), ("High tier", "by_tier.high")])
    name = "urban_alerts.csv"
    for r in s.csv(name) or []:
        if r["alert_id"] == "UA-0032":
            s.add("D block: detected / tier / peak rise dB / days bright / ha",
                  f"{r['detected'][:10]} / {r['tier']} / {r['peak_rise_db']} / {r['days_elevated']} / {r['area_ha']}",
                  f"outputs/{name}: row alert_id=UA-0032")
    name = "urban_alerts_checked_summary.json"
    if (d := s.json(name)) is not None:
        s.keys(name, d, [("After Sentinel-2 + footprint checks: alerts", "total_alerts"),
                         ("After checks: high tier", "by_tier.high"), ("High alerts excluded", "checks.high_excluded")])

    s.section = "Construction: all of ICT outside the park"
    name = "urban_alerts_ict_summary.json"
    if (d := s.json(name)) is not None:
        s.keys(name, d, [("Monitored area, ha", "monitored_area_ha"), ("Radar alerts", "total_alerts"),
                         ("Area, ha", "total_area_ha"), ("High tier", "by_tier.high")]
               + [(f"Alerts detected in {y}", f"by_year.{y}") for y in d["by_year"]])
    name = "urban_alerts_ict_checked_summary.json"
    if (d := s.json(name)) is not None:
        s.keys(name, d, [("After checks: alerts", "total_alerts"), ("After checks: area, ha", "total_area_ha"),
                         ("After checks: high tier", "by_tier.high"), ("Excluded as green", "checks.excluded.green"),
                         ("Excluded as water", "checks.excluded.water"),
                         ("On an existing building", "checks.site.existing building"),
                         ("High lowered to medium (existing building)", "checks.high_lowered_existing_building")])
    name = "urban_ict_plausibility.json"
    if (d := s.json(name)) is not None:
        s.keys(name, d, [("Alerts touching a 2026 building footprint", "building_hit_rate.all"),
                         ("Same outlines at random spots (mean of 20)", "chance_hit_rate.mean"),
                         ("Spearman, alert vs building density (4 km cells)", "cells_4km.spearman_alert_vs_building_density")]
               + [(f"Alerts per 1,000 ha, {t['cells']} cells", f"cells_4km.terciles.{i}.alerts_per_1000_ha")
                  for i, t in enumerate(d["cells_4km"]["terciles"])])
    name = "urban_ict_vs_test_area.json"
    if (d := s.json(name)) is not None:
        for k, label in (("alerts", "Test-area alerts found again by the ICT run"), ("high", "Test-area high alerts found again")):
            s.add(label, f"{d['test_alerts_also_in_ict_run'][k]} of {d['test_area_run'][k]}",
                  f"outputs/{name}: test_alerts_also_in_ict_run.{k}, test_area_run.{k}")
        s.keys(name, d, [("D block in the ICT run: alert", "d_block_in_ict_run.0.alert_id"),
                         ("D block in the ICT run: peak rise, dB", "d_block_in_ict_run.0.peak_rise_db")])


def database(s, db_path):
    s.section = "Closure loop (database)"
    src = f"{Path(db_path).name}"
    if not Path(db_path).exists():
        s.add("(all database figures)", "missing", "run python src/omnisar_db.py sync")
        return
    with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        for r in con.execute("SELECT alert_type, tier, COUNT(*) n FROM alerts WHERE active=1 GROUP BY 1, 2 ORDER BY 1, 2"):
            s.add(f"Active alerts: {r['alert_type']}, {r['tier']}", r["n"], f"{src}: alerts (active)")
        for r in con.execute("SELECT status, COUNT(*) n FROM tickets GROUP BY 1 ORDER BY 1"):
            s.add(f"Tickets: {r['status']}", r["n"], f"{src}: tickets")
        s.add("Watchlist rows", con.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0], f"{src}: watchlist")
        for r in con.execute("SELECT zone_type, COUNT(*) n FROM zones GROUP BY 1 ORDER BY 1"):
            s.add(f"Zones: {r['zone_type']}", r["n"], f"{src}: zones")
        import omnisar_db
        prec = omnisar_db.precision(con)
        if not prec:
            s.add("Precision from field inspections", None, f"{src}: ticket_events (no inspection outcomes)")
        for k, v in sorted(prec.items()):
            s.add(f"Precision from inspections, {k}", f"{v['confirmed']} of {v['inspected']} ({v['precision']})",
                  f"{src}: ticket_events")


def review(s):
    s.section = "Desk review (Google Earth; not field inspections)"
    name = "review_results.json"
    if (d := s.json(name)) is None:
        return
    for g, v in d["groups"].items():
        s.add(f"{g}: yes of yes + no (95% interval); reviewed of rows",
              f"{v['yes']} of {v['yes'] + v['no']} ({v['share_yes']}, {v['share_yes_95ci']}); {v['reviewed']} of {v['rows']}",
              f"outputs/{name}: groups.{g}")


def build(outputs=None, db_path=None):
    s = Sheet(outputs or config.OUTPUTS_DIR)
    forest(s)
    forest_alerts(s)
    urban(s)
    database(s, db_path or config.DATA_DIR / "omnisar.db")
    review(s)
    return s.rows


def write(rows, outputs=None):
    out = Path(outputs or config.OUTPUTS_DIR)
    (out / "doc_numbers.json").write_text(json.dumps(rows, indent=1))
    lines = ["# Figures for the document", "",
             "Generated by `python src/doc_numbers.py`. Quote these, not memory; re-run after any pipeline step.", ""]
    section = None
    for r in rows:
        if r["section"] != section:
            section = r["section"]
            lines += ["", f"## {section}", "", "| Figure | Value | Source |", "|---|---|---|"]
        lines.append(f"| {r['figure']} | {r['value']} | {r['source']} |")
    (out / "doc_numbers.md").write_text("\n".join(lines) + "\n")
    return out / "doc_numbers.md"


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", help="database file (default data/omnisar.db)")
    a = ap.parse_args()
    rows = build(db_path=a.db)
    p = write(rows)
    gaps = [r for r in rows if r["value"] == "missing"]
    print(f"{len(rows)} figures -> {p}" + (f"; {len(gaps)} missing: " + ", ".join(r["figure"] for r in gaps) if gaps else ""))
