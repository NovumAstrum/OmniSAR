"""The document's figures: read from files with their source, gaps shown as missing."""
import json

import doc_numbers
import omnisar_db


def test_figures_carry_their_source_and_gaps_show(tmp_path):
    (tmp_path / "forest_alerts_summary.json").write_text(json.dumps({
        "total_alerts": 3, "total_area_ha": 1.5, "by_tier": {"high": 2, "medium": 1},
        "by_cause": {"fire": 1, "no fire detected": 2},
        "by_period": {"winter 2024-2025 -> 2025-2026": {"alerts": 3, "high": 2, "fire": 1, "area_ha": 1.5}}}))
    rows = doc_numbers.build(outputs=tmp_path, db_path=tmp_path / "none.db")
    by = {(r["section"], r["figure"]): r for r in rows}
    alerts = by[("Forest alert layer (Sentinel-2 + radar + FIRMS)", "Alerts")]
    assert alerts["value"] == "3" and alerts["source"] == "outputs/forest_alerts_summary.json: total_alerts"
    missing = [r for r in rows if r["value"] == "missing"]
    assert any("validation_hansen.json" in r["figure"] and "validate.py" in r["source"] for r in missing)
    assert any("database" in r["figure"] for r in missing)
    md = doc_numbers.write(rows, outputs=tmp_path).read_text()
    assert "| Alerts | 3 | outputs/forest_alerts_summary.json: total_alerts |" in md
    assert json.loads((tmp_path / "doc_numbers.json").read_text()) == rows


def test_database_figures_say_none_yet_without_inspections(tmp_path):
    p = tmp_path / "omnisar.db"
    omnisar_db.connect(p).close()
    rows = doc_numbers.build(outputs=tmp_path, db_path=p)
    prec = [r for r in rows if r["figure"] == "Precision from field inspections"]
    assert prec and prec[0]["value"] == "none yet"
    assert any(r["figure"] == "Watchlist rows" and r["value"] == "0" for r in rows)
