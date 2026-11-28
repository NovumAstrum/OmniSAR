"""Governance store: routing, idempotency, lifecycle, precision (in-memory SQLite, no files)."""
import json
from datetime import date

import geopandas as gpd
import pytest
from shapely.geometry import box

import omnisar_db as db

RULES = {"require_admin_approval": False, "acknowledge_within_days": 7, "rules": [
    {"alert_type": "forest", "cause": "fire", "route_to": ["forest_beat"]},
    {"alert_type": "forest", "cause": "no fire detected", "route_to": ["forest_beat", "police_area"]},
    {"alert_type": "construction", "route_to": ["cda_control", "police_area"]}]}


def _zones():
    rows = [("Z-001", "forest_beat", "Beat 1", "Forest dept", box(73.00, 33.70, 73.05, 33.75)),
            ("Z-002", "police_area", "Area A", "Kohsar PS", box(72.95, 33.60, 73.05, 33.80)),
            ("Z-003", "cda_control", "CDA", "CDA building control", box(72.90, 33.55, 73.20, 33.80))]
    return gpd.GeoDataFrame([dict(zone_id=a, zone_type=b, name=c, owner=d, illustrative=True, source="test")
                             for a, b, c, d, _ in rows], geometry=[g for *_, g in rows], crs=4326)


def _forest(tier, cause, lon=73.02, period="winter 2024-2025 -> 2025-2026"):
    return gpd.GeoDataFrame([dict(alert_id="FA-0001", period=period, change_after="2024-12-05",
                                  change_before="2025-11-22", tier=tier, cause=cause, area_ha=1.0, lat=33.72, lon=lon,
                                  sources="sentinel-2+firms", s2_dnbr_median=-0.5, radar_change_db=None,
                                  fires_nearby=3, hansen_loss_years_nearby="none")],
                            geometry=[box(lon, 33.72, lon + 0.001, 33.721)], crs=4326)


def _urban(tier):
    return gpd.GeoDataFrame([dict(alert_id="UA-0032", type="construction", detected="2024-05-29", tier=tier,
                                  pattern="transient", peak_rise_db=6.4, latest_rise_db=0.2, days_elevated=324,
                                  area_ha=3.56, lat=33.65639, lon=73.01743)],
                            geometry=[box(73.017, 33.656, 73.018, 33.657)], crs=4326)


@pytest.fixture
def con():
    c = db.connect(":memory:")
    db.upsert_zones(c, _zones())
    return c


def _load(con, forest=None, urban=None):
    db.upsert_alerts(con, db.alerts_from_layers(forest, urban))
    db.intersect_zones(con)
    return db.open_tickets(con, RULES, today=date(2026, 11, 24))


def test_fire_goes_to_forest_beat_only(con):
    made = _load(con, forest=_forest("high", "fire"))
    owners = [r["assigned_to"] for r in con.execute("SELECT assigned_to FROM tickets")]
    assert made == {"tickets": 1, "tickets_reopened": 0, "watchlist": 0} and owners == ["Forest dept"]


def test_non_fire_forest_loss_also_goes_to_police(con):
    _load(con, forest=_forest("high", "no fire detected"))
    owners = sorted(r["assigned_to"] for r in con.execute("SELECT assigned_to FROM tickets"))
    assert owners == ["Forest dept", "Kohsar PS"]


def test_construction_goes_to_cda_and_police(con):
    _load(con, urban=_urban("high"))
    owners = sorted(r["assigned_to"] for r in con.execute("SELECT assigned_to FROM tickets"))
    assert owners == ["CDA building control", "Kohsar PS"]


def test_medium_tier_is_watchlist_not_ticket(con):
    made = _load(con, urban=_urban("medium"))
    assert made == {"tickets": 0, "tickets_reopened": 0, "watchlist": 2}


def test_resync_never_duplicates(con):
    _load(con, forest=_forest("high", "fire"), urban=_urban("high"))
    made = _load(con, forest=_forest("high", "fire"), urban=_urban("high"))
    assert made == {"tickets": 0, "tickets_reopened": 0, "watchlist": 0}
    assert con.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 2


def test_stable_ids_ignore_run_numbering():
    a = db.stable_alert_id("forest", "2024-12-05/2025-11-22", 33.72, 73.02)
    assert a == db.stable_alert_id("forest", "2024-12-05/2025-11-22", 33.720001, 73.020002)
    assert a != db.stable_alert_id("forest", "2025-12-05/2026-11-22", 33.72, 73.02)


def test_lifecycle_valid_moves_and_history(con):
    _load(con, forest=_forest("high", "fire"))
    tid = con.execute("SELECT ticket_id FROM tickets").fetchone()[0]
    db.move_ticket(con, tid, "acknowledged", "patrol scheduled")
    with pytest.raises(ValueError, match="cannot go from acknowledged to resolved"):
        db.move_ticket(con, tid, "resolved")
    db.move_ticket(con, tid, "inspected_confirmed", "burn scar seen")
    db.move_ticket(con, tid, "resolved")
    hist = [r["to_status"] for r in con.execute("SELECT to_status FROM ticket_events ORDER BY event_id")]
    assert hist == ["new", "acknowledged", "inspected_confirmed", "resolved"]
    assert db.precision(con) == {"forest/high": {"confirmed": 1, "false_alarm": 0, "inspected": 1, "precision": 1.0}}


def test_admin_approval_gate(con):
    rules = {**RULES, "require_admin_approval": True}
    db.upsert_alerts(con, db.alerts_from_layers(_forest("high", "fire"), None))
    db.intersect_zones(con)
    db.open_tickets(con, rules, today=date(2026, 11, 24))
    assert con.execute("SELECT status FROM tickets").fetchone()[0] == "pending_approval"


def test_rules_file_is_valid():
    rules = json.loads(db.RULES_PATH.read_text())
    assert {r["alert_type"] for r in rules["rules"]} == {"forest", "construction"}


def test_layers_read_back_from_geojson_with_timestamps_and_nans(con):
    """geopandas returns date columns as Timestamps and empty numbers as NaN."""
    import pandas as pd
    f = _forest("high", "fire")
    f["change_after"], f["change_before"] = pd.Timestamp("2024-12-05"), pd.Timestamp("2025-11-22")
    f["radar_change_db"] = float("nan")
    u = _urban("high")
    u["detected"] = pd.Timestamp("2024-05-29")
    rows = db.alerts_from_layers(f, u)
    assert rows[0]["detected"] == "2025-11-22" and rows[1]["detected"] == "2024-05-29"
    assert json.loads(rows[0]["details_json"])["radar_change_db"] is None
    db.upsert_alerts(con, rows)
    assert rows[0]["alert_id"] == db.alerts_from_layers(_forest("high", "fire"), None)[0]["alert_id"]


# ----------------------------------------------------------------------------- re-runs (2026-11-25)
def _resync(con, forest=None, urban=None, types=("forest", "construction"), full=False):
    """What sync() does with the layers it read (types = layers whose file existed)."""
    made = db.apply_run(con, db.alerts_from_layers(forest, urban), types, RULES, today=date(2026, 11, 24),
                        describe_place=_no_place)
    return made if full else made["alerts_retired"]


def _no_place(lat, lon):
    return {"label": None}


def _status(con):
    return {r["assigned_to"]: r["status"] for r in con.execute("SELECT assigned_to, status FROM tickets")}


def test_alert_dropped_by_a_later_run_is_retired_and_untouched_tickets_close(con):
    _resync(con, forest=_forest("high", "fire"), urban=_urban("high"))
    forest_tid = con.execute("SELECT ticket_id FROM tickets WHERE assigned_to='Forest dept'").fetchone()[0]
    db.move_ticket(con, forest_tid, "acknowledged", "patrol scheduled")
    assert _resync(con) == 2                                   # the new run found neither alert
    assert con.execute("SELECT COUNT(*) FROM alerts WHERE active=1").fetchone()[0] == 0
    assert _status(con) == {"Forest dept": "acknowledged",     # the office's work is left alone
                            "CDA building control": "not_actionable", "Kohsar PS": "not_actionable"}
    notes = [r["note"] for r in con.execute("SELECT note FROM ticket_events WHERE to_status='not_actionable'")]
    assert notes == [db.WITHDRAWN_NOTE] * 2 and "not an inspection" in db.WITHDRAWN_NOTE
    assert db.precision(con) == {}                             # a withdrawal is not a false alarm
    assert _resync(con) == 0                                   # nothing reopens, nothing retires twice
    assert con.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 3


def test_a_layer_that_was_not_read_retires_nothing(con):
    _resync(con, forest=_forest("high", "fire"), urban=_urban("medium"))
    assert _resync(con, forest=_forest("high", "fire"), types=("forest",)) == 0   # no urban file this time
    assert con.execute("SELECT COUNT(*) FROM alerts WHERE active=1").fetchone()[0] == 2
    assert con.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 2


def test_retired_alert_leaves_the_watchlist_and_comes_back_if_found_again(con):
    _resync(con, urban=_urban("medium"))
    assert con.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 2
    _resync(con)
    assert con.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 0
    _resync(con, urban=_urban("medium"))
    assert tuple(con.execute("SELECT active, retired_at FROM alerts").fetchone()) == (1, None)
    assert con.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 2


def test_zones_that_leave_the_file_get_no_more_alerts(con):
    _resync(con, forest=_forest("medium", "no fire detected"))
    assert {r[0] for r in con.execute("SELECT zone_id FROM alert_zones")} == {"Z-001", "Z-002", "Z-003"}
    z = _zones()
    db.upsert_zones(con, z[z.zone_id != "Z-002"])               # police area removed from zones.geojson
    _resync(con, forest=_forest("high", "no fire detected", lon=73.03))
    assert {r[0] for r in con.execute("SELECT zone_id FROM alert_zones")} == {"Z-001", "Z-003"}
    assert "Kohsar PS" not in _status(con)


def test_old_database_files_are_migrated(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript("""CREATE TABLE alerts (alert_id TEXT PRIMARY KEY, source_id TEXT, alert_type TEXT NOT NULL,
        period TEXT, window_start TEXT, detected TEXT NOT NULL, tier TEXT NOT NULL, cause TEXT, area_ha REAL,
        lat REAL, lon REAL, sources TEXT, details_json TEXT, geom_wkt TEXT NOT NULL, loaded_at TEXT);
        INSERT INTO alerts VALUES ('F-00000001','FA-0001','forest','p',NULL,'2025-11-22','high','fire',1.0,
        33.72,73.02,'s2','{}','POINT (73.02 33.72)','2026-11-24');""")
    old.commit()
    old.close()
    con = db.connect(path)
    assert tuple(con.execute("SELECT active, retired_at FROM alerts").fetchone()) == (1, None)
    db.upsert_alerts(con, db.alerts_from_layers(_forest("high", "fire"), None))   # named-column insert works
    assert con.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 2


# ----------------------------------------------------------------------------- IDs across re-runs (2026-11-28)
def _ids(con, active=1):
    return [r[0] for r in con.execute("SELECT alert_id FROM alerts WHERE active=? ORDER BY alert_id", (active,))]


def test_a_few_metres_of_outline_change_keeps_the_id_and_the_tickets(con):
    """Real case: one more winter scene moved a 3.08 ha alert to 3.04 ha, 1e-5 deg away."""
    _resync(con, forest=_forest("high", "no fire detected"))
    first = _ids(con)
    tid = con.execute("SELECT ticket_id FROM tickets WHERE assigned_to='Forest dept'").fetchone()[0]
    db.move_ticket(con, tid, "acknowledged", "patrol scheduled")
    moved = _forest("high", "no fire detected", lon=73.02006)          # rounds to 73.0201: a new hash
    assert db.alerts_from_layers(moved)[0]["alert_id"] != first[0]
    made = _resync(con, forest=moved, full=True)
    assert (made["ids_carried_over"], made["alerts_retired"], made["tickets"]) == (1, 0, 0)
    assert _ids(con) == first and _ids(con, active=0) == []
    assert _status(con) == {"Forest dept": "acknowledged", "Kohsar PS": "new"}
    lon = con.execute("SELECT lon FROM alerts").fetchone()[0]
    assert lon == pytest.approx(73.02006)                            # the record follows the latest run


def test_overlap_alone_is_not_enough_period_and_shared_area_must_match(con):
    _resync(con, forest=_forest("high", "fire"))
    first = _ids(con)
    later = _forest("high", "fire", lon=73.02006, period="winter 2025-2026 -> 2026-2027")
    later["change_after"], later["change_before"] = "2025-11-30", "2026-11-17"
    assert _resync(con, forest=later, full=True)["ids_carried_over"] == 0   # another winter pair = another event
    assert _ids(con, active=0) == first
    con2 = db.connect(":memory:")
    db.upsert_zones(con2, _zones())
    _resync(con2, forest=_forest("high", "fire"))
    edge = _forest("high", "fire", lon=73.0207)                      # shares 30% of the outline
    assert _resync(con2, forest=edge, full=True)["ids_carried_over"] == 0


@pytest.mark.parametrize("days, carried", [(12, 1), (36, 1), (48, 0)])
def test_construction_dates_may_move_up_to_three_revisits(con, days, carried):
    import pandas as pd
    _resync(con, urban=_urban("high"))
    u = _urban("high")
    u["detected"] = (pd.Timestamp("2024-05-29") + pd.Timedelta(days=days)).date().isoformat()
    assert _resync(con, urban=u, full=True)["ids_carried_over"] == carried
    if carried:
        assert con.execute("SELECT detected, period FROM alerts").fetchone()[:] == (u.detected[0], f"detected {u.detected[0]}")


def test_a_merged_patch_continues_the_best_overlapping_alert_only(con):
    import pandas as pd
    a, b = _forest("high", "fire", lon=73.020), _forest("high", "fire", lon=73.0215)
    b["alert_id"] = "FA-0002"
    _resync(con, forest=pd.concat([a, b], ignore_index=True))
    id_a, id_b = (db.alerts_from_layers(x)[0]["alert_id"] for x in (a, b))
    merged = _forest("high", "fire", lon=73.0201)
    merged.geometry = [box(73.0201, 33.72, 73.0216, 33.721)]         # all of a but 10%, half of b
    made = _resync(con, forest=merged, full=True)
    assert (made["ids_carried_over"], made["alerts_retired"]) == (1, 1)
    assert _ids(con) == [id_a] and _ids(con, active=0) == [id_b]


def test_an_exact_id_match_wins_over_an_overlap(con):
    _resync(con, forest=_forest("high", "fire"))
    assert _resync(con, forest=_forest("high", "fire"), full=True)["ids_carried_over"] == 0
    assert len(_ids(con)) == 1


def test_downgrade_withdraws_untouched_tickets_and_upgrade_leaves_the_watchlist(con):
    _resync(con, forest=_forest("high", "no fire detected"))
    tid = con.execute("SELECT ticket_id FROM tickets WHERE assigned_to='Kohsar PS'").fetchone()[0]
    db.move_ticket(con, tid, "acknowledged", "patrol scheduled")
    made = _resync(con, forest=_forest("medium", "no fire detected", lon=73.02006), full=True)
    assert (made["ids_carried_over"], made["tickets_closed_downgraded"], made["watchlist"]) == (1, 1, 2)
    assert _status(con) == {"Forest dept": "not_actionable", "Kohsar PS": "acknowledged"}
    note = con.execute("SELECT note FROM ticket_events WHERE to_status='not_actionable'").fetchone()[0]
    assert note == db.DOWNGRADED_NOTE and db.precision(con) == {}
    made = _resync(con, forest=_forest("high", "no fire detected", lon=73.02006), full=True)
    assert con.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 0
    assert (made["tickets_closed_downgraded"], made["tickets"], made["tickets_reopened"]) == (0, 0, 1)
    assert _status(con) == {"Forest dept": "new", "Kohsar PS": "acknowledged"}   # system-closed -> reopened
    hist = [r[0] for r in con.execute("SELECT to_status FROM ticket_events WHERE ticket_id="
                                      "(SELECT ticket_id FROM tickets WHERE assigned_to='Forest dept') ORDER BY event_id")]
    assert hist == ["new", "not_actionable", "new"]


def test_a_ticket_an_office_closed_never_reopens(con):
    _resync(con, forest=_forest("high", "fire"))
    tid = con.execute("SELECT ticket_id FROM tickets").fetchone()[0]
    db.move_ticket(con, tid, "not_actionable", "private land, outside our remit")
    made = _resync(con, forest=_forest("high", "fire"), full=True)
    assert made["tickets_reopened"] == 0 and _status(con) == {"Forest dept": "not_actionable"}


def test_a_withdrawn_alert_that_comes_back_high_gets_its_ticket_back(con):
    _resync(con, forest=_forest("high", "fire"))
    _resync(con)                                                     # a run without it: withdrawn
    assert _status(con) == {"Forest dept": "not_actionable"}
    assert _resync(con, forest=_forest("high", "fire"), full=True)["tickets_reopened"] == 1
    assert _status(con) == {"Forest dept": "new"}


# ----------------------------------------------------------------------------- promotion and admin zones (2026-11-28 b)
PROMOTED = {**RULES, "construction_routing": "promoted"}


def _run(con, forest=None, urban=None, rules=PROMOTED):
    return db.apply_run(con, db.alerts_from_layers(forest, urban), ("forest", "construction"), rules,
                        today=date(2026, 11, 24), describe_place=_no_place)


def test_construction_needs_promotion_and_promotion_opens_tickets_whatever_the_tier(con):
    _resync(con, urban=_urban("high"))                                   # routed by tier before the switch
    made = _run(con, urban=_urban("high"))
    assert made["alerts_retired_not_promoted"] == 1 and _ids(con) == []
    assert set(_status(con).values()) == {"not_actionable"}
    assert {r[0] for r in con.execute("SELECT note FROM ticket_events WHERE to_status='not_actionable'")} == {db.NOT_PROMOTED_NOTE}
    aid = _ids(con, active=0)[0]
    with pytest.raises(PermissionError):
        db.promote(con, aid, "cda_control", rules=PROMOTED)
    made = db.promote(con, aid, "analyst", "seen on site", rules=PROMOTED, describe_place=_no_place)
    assert made["tickets_reopened"] == 2 and set(_status(con).values()) == {"new"}
    assert _run(con, urban=_urban("medium"))["alerts_retired_not_promoted"] == 0   # medium, but promoted
    assert set(_status(con).values()) == {"new"} and con.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 0
    db.unpromote(con, aid, "admin", rules=PROMOTED)
    assert _ids(con) == [] and set(_status(con).values()) == {"not_actionable"}
    assert db.precision(con) == {}


def test_a_promoted_medium_forest_alert_goes_back_to_the_watchlist(con):
    _run(con, forest=_forest("medium", "fire"))
    aid = _ids(con)[0]
    assert con.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 1
    db.promote(con, aid, "admin", rules=PROMOTED)
    assert _status(con) == {"Forest dept": "new"} and con.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 0
    assert _run(con, forest=_forest("medium", "fire"))["tickets_closed_downgraded"] == 0
    db.unpromote(con, aid, "admin", rules=PROMOTED)
    assert _status(con) == {"Forest dept": "not_actionable"} and _ids(con) == [aid]
    assert con.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] == 1


def test_promoting_a_new_row_from_another_layer(con):
    row = db.alerts_from_layers(None, _urban("medium"))[0]
    db.promote(con, row["alert_id"], "admin", row=row, origin="ict", rules=PROMOTED, describe_place=_no_place)
    assert con.execute("SELECT origin, active FROM alerts").fetchone()[:] == ("ict", 1)
    assert sorted(_status(con)) == ["CDA building control", "Kohsar PS"]
    assert _run(con)["alerts_retired"] == 0                               # a run of its own layer does not own it
    with pytest.raises(KeyError):
        db.promote(con, "C-00000000", "admin", rules=PROMOTED)


def test_an_admin_zone_takes_over_and_gives_back(con):
    _resync(con, forest=_forest("high", "no fire detected"))
    tid = con.execute("SELECT ticket_id FROM tickets WHERE assigned_to='Forest dept'").fetchone()[0]
    db.move_ticket(con, tid, "acknowledged", "patrol scheduled")          # an office's work stays
    zid, made = db.add_zone(con, "police_area", "Ridge north", "Margalla PS", box(73.01, 33.715, 73.03, 33.725).wkt,
                            "admin", rules=RULES, today=date(2026, 11, 24))
    assert zid == "Z-A01" and (made["tickets_closed_rerouted"], made["tickets"]) == (1, 1)
    assert _status(con) == {"Forest dept": "acknowledged", "Kohsar PS": "not_actionable", "Margalla PS": "new"}
    db.upsert_zones(con, _zones())                                        # a sync keeps the admin's zones
    assert con.execute("SELECT COUNT(*) FROM zones WHERE source='admin'").fetchone()[0] == 1
    with pytest.raises(KeyError):
        db.remove_zone(con, "Z-002", "admin", rules=RULES)
    with pytest.raises(PermissionError):
        db.add_zone(con, "police_area", "x", "y", box(73, 33.7, 73.1, 33.8).wkt, "police_area", rules=RULES)
    with pytest.raises(ValueError, match="valid polygon"):
        db.add_zone(con, "police_area", "x", "y", "POLYGON ((0 0, 1 1, 1 0, 0 1, 0 0))", "admin", rules=RULES)
    db.remove_zone(con, zid, "admin", rules=RULES, today=date(2026, 11, 24))
    assert _status(con) == {"Forest dept": "acknowledged", "Kohsar PS": "new", "Margalla PS": "not_actionable"}
    assert db.add_zone(con, "cda_control", "New sector", "CDA", box(73.0, 33.7, 73.01, 33.71).wkt, "admin",
                       rules=RULES)[0] == "Z-A02"                          # IDs are never reused
