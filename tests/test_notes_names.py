"""Notes, names, sites, "known bright object" suppression and place labels (in-memory SQLite)."""
from datetime import date

import pytest
from shapely.geometry import Point, box

import omnisar_db as db
from .test_omnisar_db import RULES, _forest, _urban, _zones


def _no_place(lat, lon):
    return {"label": None}


@pytest.fixture
def con(monkeypatch):
    monkeypatch.setattr(db, "load_rules", lambda path=None: RULES)     # remove_note re-routes with the rules
    c = db.connect(":memory:")
    db.upsert_zones(c, _zones())
    db.apply_run(c, db.alerts_from_layers(_forest("high", "fire"), _urban("high")), {"forest", "construction"},
                 RULES, today=date(2026, 11, 24), describe_place=_no_place)
    return c


def _ids(con):
    return {r["alert_type"]: r["alert_id"] for r in con.execute("SELECT alert_type, alert_id FROM alerts")}


def _statuses(con, alert_id):
    return sorted(r["status"] for r in con.execute("SELECT status FROM tickets WHERE alert_id=?", (alert_id,)))


# ----------------------------------------------------------------------------- privacy checks
@pytest.mark.parametrize("text", ["call 0300 1234567", "CNIC 61101-1234567-1", "+92 (51) 926-1234 ext",
                                  "owner 03001234567", "0300.1234567", "at 33.65639 73.01743 call 0300 1234567"])
def test_phone_and_cnic_numbers_look_personal(text):
    assert db.looks_personal(text)


@pytest.mark.parametrize("text", ["seen 2026-11-28, 3 trucks", "between 2024-05-29 and 2025-06-01",
                                  "plot 12, street 7, 2 floors", "33.65639 73.01743", "33.65639, 73.01743"])
def test_dates_counts_and_coordinates_are_fine(text):
    assert not db.looks_personal(text)


def test_clean_text_collapses_whitespace_and_checks_length():
    assert db.clean_text("  new   wall\n north side ", 60, "note") == "new wall north side"
    with pytest.raises(ValueError, match="empty"):
        db.clean_text("   ", 60, "note")
    with pytest.raises(ValueError, match="keep it to 10"):
        db.clean_text("x" * 11, 10, "name")
    with pytest.raises(ValueError, match="phone or CNIC"):
        db.clean_text("ask 0300-1234567", 60, "note")


# ----------------------------------------------------------------------------- notes
def test_note_on_alert_takes_the_alert_outline(con):
    aid = _ids(con)["forest"]
    nid = db.add_note(con, "alert", aid, "observation", "burnt scrub on the slope", "forest_beat")
    n = con.execute("SELECT * FROM notes WHERE note_id=?", (nid,)).fetchone()
    a = con.execute("SELECT geom_wkt FROM alerts WHERE alert_id=?", (aid,)).fetchone()
    assert n["geom_wkt"] == a["geom_wkt"] and n["role"] == "forest_beat" and n["active"] == 1


def test_note_checks(con):
    aid = _ids(con)["forest"]
    with pytest.raises(ValueError, match="category"):
        db.add_note(con, "alert", aid, "gossip", "x", "analyst")
    with pytest.raises(ValueError, match="unknown role"):
        db.add_note(con, "alert", aid, "observation", "x", "mayor")
    with pytest.raises(ValueError, match="target_type"):
        db.add_note(con, "parcel", aid, "observation", "x", "analyst")
    with pytest.raises(KeyError):
        db.add_note(con, "alert", "F-00000000", "observation", "x", "analyst")


def test_same_note_twice_makes_two_rows(con):
    aid = _ids(con)["forest"]
    a = db.add_note(con, "alert", aid, "observation", "same text", "analyst")
    b = db.add_note(con, "alert", aid, "observation", "same text", "analyst")
    assert a != b


def test_only_the_author_role_or_analyst_removes_a_note_and_history_stays(con):
    aid = _ids(con)["forest"]
    nid = db.add_note(con, "alert", aid, "site visit", "patrol went 28 Nov", "forest_beat")
    with pytest.raises(PermissionError):
        db.remove_note(con, nid, "cda_control")
    db.remove_note(con, nid, "analyst")
    r = con.execute("SELECT active, removed_at FROM notes WHERE note_id=?", (nid,)).fetchone()
    assert r["active"] == 0 and r["removed_at"]
    with pytest.raises(KeyError):
        db.remove_note(con, nid, "analyst")


# ----------------------------------------------------------------------------- known bright object
def test_only_the_analyst_marks_a_known_bright_object(con):
    with pytest.raises(PermissionError):
        db.add_note(con, "alert", _ids(con)["construction"], "known bright object", "steel shed", "cda_control")


def test_known_bright_object_suppresses_construction_and_release_reopens(con):
    ids = _ids(con)
    c = ids["construction"]
    assert _statuses(con, c) == ["new", "new"]
    nid = db.add_note(con, "alert", c, "known bright object", "metal roofed warehouse, there since 2019", "analyst")
    assert con.execute("SELECT suppressed_by FROM alerts WHERE alert_id=?", (c,)).fetchone()[0] == nid
    assert _statuses(con, c) == ["not_actionable", "not_actionable"]
    last = con.execute("SELECT note FROM ticket_events WHERE ticket_id IN (SELECT ticket_id FROM tickets WHERE "
                       "alert_id=?) ORDER BY event_id DESC LIMIT 1", (c,)).fetchone()[0]
    assert last == db.SUPPRESSED_NOTE
    assert _statuses(con, ids["forest"]) == ["new"]                      # forest alerts are never suppressed

    # a re-run must not open tickets for the suppressed alert
    made = db.apply_run(con, db.alerts_from_layers(_forest("high", "fire"), _urban("high")),
                        {"forest", "construction"}, RULES, today=date(2026, 11, 24), describe_place=_no_place)
    assert made["tickets"] == 0 and made["tickets_reopened"] == 0 and _statuses(con, c) == ["not_actionable"] * 2

    db.remove_note(con, nid, "analyst")
    assert con.execute("SELECT suppressed_by FROM alerts WHERE alert_id=?", (c,)).fetchone()[0] is None
    assert _statuses(con, c) == ["new", "new"]
    assert db.precision(con) == {}                                         # system actions are not inspections


def test_suppression_leaves_office_decisions_alone(con):
    c = _ids(con)["construction"]
    tid = con.execute("SELECT ticket_id FROM tickets WHERE alert_id=? ORDER BY ticket_id LIMIT 1", (c,)).fetchone()[0]
    db.move_ticket(con, tid, "acknowledged", "[cda_control] team sent")
    db.add_note(con, "alert", c, "known bright object", "steel shed", "analyst")
    assert con.execute("SELECT status FROM tickets WHERE ticket_id=?", (tid,)).fetchone()[0] == "acknowledged"


def test_suppression_drops_watchlist_rows():
    c = db.connect(":memory:")
    db.upsert_zones(c, _zones())
    db.apply_run(c, db.alerts_from_layers(None, _urban("medium")), {"construction"}, RULES,
                 today=date(2026, 11, 24), describe_place=_no_place)
    aid = c.execute("SELECT alert_id FROM alerts").fetchone()[0]
    assert c.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 2
    db.add_note(c, "alert", aid, "known bright object", "billboard frame", "analyst")
    assert c.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 0


@pytest.mark.parametrize("metres, suppressed", [(10, True), (50, False)])
def test_point_note_covers_a_20_m_radius(con, metres, suppressed):
    # the urban alert outline is box(73.017, 33.656, 73.018, 33.657); go east of its east edge
    lon = 73.018 + metres / (111_320 * 0.8322)          # cos(33.66 deg) = 0.8322
    db.add_site(con, "steel yard", Point(lon, 33.6565).wkt, "analyst")
    sid = con.execute("SELECT site_id FROM sites").fetchone()[0]
    db.add_note(con, "site", sid, "known bright object", "steel yard", "analyst")
    got = con.execute("SELECT suppressed_by FROM alerts WHERE alert_type='construction'").fetchone()[0]
    assert (got is not None) == suppressed


# ----------------------------------------------------------------------------- names and sites
def test_names_set_replace_remove(con):
    aid = _ids(con)["construction"]
    db.set_name(con, "alert", aid, "FAST D block", "analyst")
    db.set_name(con, "alert", aid, "FAST  D block  (new wing)", "cda_control")
    r = con.execute("SELECT name, role FROM names WHERE target_id=?", (aid,)).fetchone()
    assert (r["name"], r["role"]) == ("FAST D block (new wing)", "cda_control")
    db.set_name(con, "alert", aid, None, "analyst")
    assert con.execute("SELECT COUNT(*) FROM names").fetchone()[0] == 0


def test_name_checks(con):
    with pytest.raises(KeyError):
        db.set_name(con, "alert", "C-00000000", "ghost", "analyst")
    with pytest.raises(ValueError, match="keep it to 60"):
        db.set_name(con, "alert", _ids(con)["forest"], "x" * 61, "analyst")
    db.set_name(con, "building", "B-0123456789", "Library", "analyst")          # buildings are checked by the API
    assert con.execute("SELECT name FROM names WHERE target_type='building'").fetchone()[0] == "Library"


def test_sites(con):
    sid = db.add_site(con, "New housing scheme", box(73.0, 33.6, 73.01, 33.61).wkt, "analyst", place="G-13")
    r = con.execute("SELECT * FROM sites WHERE site_id=?", (sid,)).fetchone()
    assert (r["name"], r["place"], r["active"]) == ("New housing scheme", "G-13", 1)
    with pytest.raises(ValueError, match="invalid"):
        db.add_site(con, "bow tie", "POLYGON ((0 0, 1 1, 1 0, 0 1, 0 0))", "analyst")
    with pytest.raises(ValueError, match="phone"):
        db.add_site(con, "Mr X 03001234567", Point(73, 33.6).wkt, "analyst")


# ----------------------------------------------------------------------------- place labels
def test_fill_places_labels_new_alerts_once():
    c = db.connect(":memory:")
    db.upsert_zones(c, _zones())
    calls = []

    def describe(lat, lon):
        calls.append((lat, lon))
        return {"label": f"near {lat:.2f}", "place": "X"}

    db.apply_run(c, db.alerts_from_layers(_forest("high", "fire"), None), {"forest"}, RULES,
                 today=date(2026, 11, 24), describe_place=describe)
    assert c.execute("SELECT place FROM alerts").fetchone()[0] == "near 33.72" and len(calls) == 1
    assert db.fill_places(c, describe) == 0 and len(calls) == 1


def test_old_database_files_get_the_new_columns(tmp_path):
    import sqlite3
    p = tmp_path / "old.db"
    old = sqlite3.connect(p)
    old.execute("CREATE TABLE alerts (alert_id TEXT PRIMARY KEY, source_id TEXT, alert_type TEXT NOT NULL, "
                "period TEXT, window_start TEXT, detected TEXT NOT NULL, tier TEXT NOT NULL, cause TEXT, area_ha REAL, "
                "lat REAL, lon REAL, sources TEXT, details_json TEXT, geom_wkt TEXT NOT NULL, loaded_at TEXT)")
    old.commit()
    old.close()
    cols = {r["name"] for r in db.connect(p).execute("PRAGMA table_info(alerts)")}
    assert {"active", "retired_at", "place", "place_json", "suppressed_by"} <= cols
