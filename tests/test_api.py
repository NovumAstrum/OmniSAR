"""The web API on a temporary database and synthetic files (no real data, no network)."""
import json
from datetime import date

import geopandas as gpd
import pytest
from shapely.geometry import box

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

import api  # noqa: E402
import buildings  # noqa: E402
import config  # noqa: E402
import omnisar_db as db  # noqa: E402
import places  # noqa: E402
import report  # noqa: E402

from .test_omnisar_db import RULES, _forest, _urban, _zones  # noqa: E402

RULES_API = {**RULES, "require_note_for_outcomes": True}
D = 0.0001


@pytest.fixture
def env(tmp_path, monkeypatch):
    # database: one forest fire alert (high) + D block (high)
    p = tmp_path / "t.db"
    con = db.connect(p)
    db.upsert_zones(con, _zones())
    db.apply_run(con, db.alerts_from_layers(_forest("high", "fire"), _urban("high")), {"forest", "construction"},
                 RULES, today=date(2020, 1, 1), describe_place=lambda lat, lon: {"label": "G-9/4"})  # due 2020: overdue
    ids = {r["alert_type"]: r["alert_id"] for r in con.execute("SELECT alert_type, alert_id FROM alerts")}
    con.close()
    monkeypatch.setattr(api, "DB_PATH", str(p))
    monkeypatch.setattr(api, "_rules", lambda: RULES_API)
    monkeypatch.setattr(db, "load_rules", lambda path=None: RULES)

    # OSM labels
    monkeypatch.setattr(places, "_INDEX", places.Index([("place", "neighbourhood", "G-9/4", 73.0175, 33.6565),
                                                        ("landmark", "university", "FAST-NUCES", 73.0164, 33.6565)]))
    # ICT layer: one alert whose run ID repeats the test-area one
    ict = tmp_path / "ict.geojson"
    gpd.GeoDataFrame([dict(alert_id="UA-0032", detected="2024-06-10", tier="high", pattern="transient", area_ha=0.8,
                           lat=33.6702, lon=73.0402, peak_rise_db=6.1, latest_rise_db=0.4, days_elevated=120,
                           site="open land", building_share=0.0)],
                     geometry=[box(73.040, 33.670, 73.0405, 33.6705)], crs=4326).to_file(ict, driver="GeoJSON")
    monkeypatch.setattr(api, "ICT_LAYER", ict)
    for f in (api._ict_layer, api._ict_hidden, api._ict_payload):
        f.cache_clear()
    # building footprints: one under D block, one elsewhere
    bp = tmp_path / "b.gpkg"
    gpd.GeoDataFrame(geometry=[box(73.0172, 33.6562, 73.0172 + D, 33.6562 + D), box(73.03, 33.66, 73.03 + D, 33.66 + D)],
                     crs=4326).to_file(bp, driver="GPKG")
    monkeypatch.setattr(buildings, "FOOTPRINTS", bp)
    monkeypatch.setattr(buildings, "INDEX", tmp_path / "b_index.npz")
    monkeypatch.setattr(buildings, "_IX", None)
    # outputs: evidence files and reports
    monkeypatch.setattr(config, "OUTPUTS_DIR", tmp_path / "outputs")
    monkeypatch.setattr(report, "REPORT_DIR", tmp_path / "outputs" / "reports")
    monkeypatch.setattr(api, "PHOTOS_DIR", tmp_path / "photos")
    yield TestClient(api.app), ids, p
    for f in (api._ict_layer, api._ict_hidden, api._ict_payload):
        f.cache_clear()


def _get(c, url, role=None, code=200, **params):
    r = c.get(url, params=params, headers={"X-Role": role} if role else {})
    assert r.status_code == code, (url, r.status_code, r.text[:300])
    return r.json() if r.headers.get("content-type", "").startswith("application/json") else r


# ----------------------------------------------------------------------------- overview and alerts
def test_meta_lists_roles_and_endpoints(env):
    c, _, _ = env
    m = _get(c, "/api/meta")
    assert m["roles"] == list(db.ROLES) and "/api/alerts" in m["endpoints"]
    assert m["rules"]["cause_words"] == ["fire", "no fire detected"]


def test_alerts_layers_filters_and_status(env):
    c, ids, _ = env
    fs = _get(c, "/api/alerts")["features"]
    assert {f["id"] for f in fs} == set(ids.values())
    assert all(f["properties"]["status"] == "open ticket" and f["properties"]["place"] == "G-9/4" for f in fs)
    assert [f["id"] for f in _get(c, "/api/alerts", type="construction")["features"]] == [ids["construction"]]
    assert _get(c, "/api/alerts", tier="medium")["features"] == []
    assert len(_get(c, "/api/alerts", bbox="73.01,33.65,73.019,33.66")["features"]) == 1
    assert len(_get(c, "/api/alerts", date_from="2025-01-01")["features"]) == 1          # only the forest one
    _get(c, "/api/alerts", code=400, bbox="73.1,33.6,73.0,33.7")
    _get(c, "/api/alerts", code=422, layer="secret")
    ict = _get(c, "/api/alerts", layer="ict")["features"]
    assert [f["id"] for f in ict] == ["ict:UA-0032"] and ict[0]["properties"]["status"] == "not routed"
    assert len(_get(c, "/api/alerts", layer="all")["features"]) == 3


def test_alert_lowered_to_medium_shows_watchlist_not_closed(env):
    c, ids, p = env
    con = db.connect(p)
    db.apply_run(con, db.alerts_from_layers(_forest("high", "fire"), _urban("medium")), {"forest", "construction"},
                 RULES, today=date(2020, 1, 1), describe_place=lambda lat, lon: {"label": "G-9/4"})
    con.close()
    d = _get(c, f"/api/alerts/{ids['construction']}")
    assert {t["status"] for t in d["tickets"]} == {"not_actionable"} and len(d["watchlist"]) == 2
    assert d["properties"]["status"] == "watchlist"


def test_coordinates_are_rounded(env):
    c, _, _ = env
    ring = _get(c, "/api/alerts")["features"][0]["geometry"]["coordinates"][0]
    assert all(len(str(v).split(".")[-1]) <= 6 for pt in ring for v in pt)


def test_summary_counts(env):
    c, _, _ = env
    s = _get(c, "/api/summary", layer="all")
    assert s["alerts"] == 3 and s["by_type"] == {"forest": 1, "construction": 2}
    assert s["by_status"] == {"open ticket": 2, "not routed": 1} and s["area_ha"] == round(1.0 + 3.56 + 0.8, 2)


def test_alert_detail(env):
    c, ids, _ = env
    d = _get(c, f"/api/alerts/{ids['construction']}")
    assert {z["zone_type"] for z in d["zones"]} == {"cda_control", "police_area"}
    assert len(d["tickets"]) == 2 and d["properties"]["active"] is True
    assert d["evidence"]["series"].endswith("/series")
    assert _get(c, "/api/alerts/UA-0032")["id"] == ids["construction"]                 # run ID works too
    assert _get(c, "/api/alerts/ict:UA-0032")["routing"].startswith("not routed")
    _get(c, "/api/alerts/C-00000000", code=404)
    _get(c, "/api/alerts/ict:UA-9999", code=404)


def test_kml(env):
    c, ids, _ = env
    r = c.get(f"/api/alerts/{ids['construction']}/kml")
    assert r.status_code == 200 and "<Placemark>" in r.text and "73.017000,33.656000,0" in r.text
    assert r.headers["content-disposition"].endswith(f'{ids["construction"]}.kml"')
    assert c.get("/api/alerts/ict:UA-0032/kml").headers["content-disposition"].endswith('ict-UA-0032.kml"')


# ----------------------------------------------------------------------------- evidence
def test_series_and_images_come_from_the_database(env):
    c, ids, p = env
    aid = ids["construction"]
    _get(c, f"/api/alerts/{aid}/series", code=404)                        # not precomputed yet
    con = db.connect(p)
    for band in ("VV", "VH"):
        con.execute("INSERT INTO alert_series VALUES (?,?,?,?)", (aid, band, json.dumps(
            {"dates": ["2024-05-29"], "pixels": 9, "area": "urban", "reference": "all pixels with data within 2 km",
             "value_db": [-5.0], "baseline_db": [-11.0], "deviation_db": [6.0]}), db.now()))
    ev = config.OUTPUTS_DIR / "evidence" / aid
    ev.mkdir(parents=True)
    (ev / "after_index.png").write_bytes(b"\x89PNG fake")
    con.execute("INSERT INTO alert_images VALUES (?,?,?,?,?,?,?)", (aid, "after", "index", 2025,
                f"evidence/{aid}/after_index.png", json.dumps({"index": "ndvi"}), db.now()))
    con.commit()
    s = _get(c, f"/api/alerts/{aid}/series")
    assert s["pixels"] == 9 and s["bands"]["VV"]["deviation_db"] == [6.0]
    imgs = _get(c, f"/api/alerts/{aid}/images")["images"]
    assert imgs[0]["url"] == f"/api/evidence/{aid}/after_index.png"
    assert c.get(imgs[0]["url"]).content == b"\x89PNG fake"
    assert _get(c, f"/api/alerts/{ids['forest']}/images")["images"] == []
    _get(c, "/api/alerts/F-00000000/images", code=404)


@pytest.mark.parametrize("path", ["../t.db", "..%2Ft.db", "%2e%2e/%2e%2e/t.db", "/etc/passwd", "nothing.png"])
def test_evidence_files_stay_inside_the_evidence_folder(env, path):
    c, _, _ = env
    (config.OUTPUTS_DIR / "evidence").mkdir(parents=True, exist_ok=True)
    assert c.get(f"/api/evidence/{path}").status_code == 404


# ----------------------------------------------------------------------------- tickets and roles
def test_office_roles_see_their_own_tickets(env):
    c, _, _ = env
    assert len(_get(c, "/api/tickets")["tickets"]) == 3
    assert {t["zone_type"] for t in _get(c, "/api/tickets", role="cda_control")["tickets"]} == {"cda_control"}
    assert len(_get(c, "/api/tickets", role="forest_beat")["tickets"]) == 1
    _get(c, "/api/tickets", role="mayor", code=400)
    assert _get(c, "/api/tickets", role="police_area")["counts"] == {"open": 1, "overdue": 1}
    assert len(_get(c, "/api/tickets", overdue=True)["tickets"]) == 3


def test_moves_are_checked_by_role_and_lifecycle(env):
    c, ids, _ = env
    t = next(x for x in _get(c, "/api/tickets", role="cda_control")["tickets"])
    tid = t["ticket_id"]
    assert _get(c, f"/api/tickets/{tid}", role="analyst")["allowed_moves"] == []          # not the analyst's office
    _get(c, f"/api/tickets/{tid}", role="police_area", code=404)
    assert c.post(f"/api/tickets/{tid}/move", json={"to_status": "acknowledged"}).status_code == 403
    assert c.post(f"/api/tickets/{tid}/move", json={"to_status": "resolved"},
                  headers={"X-Role": "cda_control"}).status_code == 403
    r = c.post(f"/api/tickets/{tid}/move", json={"to_status": "acknowledged", "note": "team sent"},
               headers={"X-Role": "cda_control"})
    assert r.status_code == 200 and r.json()["status"] == "acknowledged"
    assert r.json()["history"][-1]["note"] == "[cda_control] team sent"
    bad = c.post(f"/api/tickets/{tid}/move", json={"to_status": "inspected_confirmed", "note": "owner 0300 1234567"},
                 headers={"X-Role": "cda_control"})
    assert bad.status_code == 400 and "CNIC" in bad.json()["detail"]
    need = c.post(f"/api/tickets/{tid}/move", json={"to_status": "inspected_confirmed"},
                  headers={"X-Role": "cda_control"})
    assert need.status_code == 400 and "note is required" in need.json()["detail"]
    ok = c.post(f"/api/tickets/{tid}/move", json={"to_status": "inspected_confirmed", "note": "frame up, 2 floors"},
                headers={"X-Role": "cda_control"})
    assert ok.status_code == 200
    prec = _get(c, "/api/precision")["by_type_tier"]
    assert prec["construction/high"] == {"confirmed": 1, "false_alarm": 0, "inspected": 1, "precision": 1.0}


def test_watchlist_rules_zones_precision(env):
    c, _, _ = env
    assert _get(c, "/api/watchlist")["entries"] == []
    assert _get(c, "/api/rules")["require_note_for_outcomes"] is True
    z = _get(c, "/api/zones")["features"]
    assert {f["id"]: f["properties"]["open_tickets"] for f in z} == {"Z-001": 1, "Z-002": 1, "Z-003": 1}
    assert _get(c, "/api/precision")["message"] == "no inspections recorded yet"


# ----------------------------------------------------------------------------- notes, names, sites
def test_notes_and_known_bright_object(env):
    c, ids, _ = env
    aid = ids["construction"]
    n = c.post("/api/notes", json={"target_type": "alert", "target_id": aid, "category": "observation",
                                   "text": "crane on site"}, headers={"X-Role": "cda_control"})
    assert n.status_code == 200 and n.json()["geometry"]["type"] == "Polygon"
    assert c.post("/api/notes", json={"target_type": "alert", "target_id": aid, "category": "observation",
                                      "text": "call 03001234567"}).status_code == 400
    assert c.post("/api/notes", json={"target_type": "alert", "target_id": aid, "category": "known bright object",
                                      "text": "shed"}, headers={"X-Role": "cda_control"}).status_code == 403
    kbo = c.post("/api/notes", json={"target_type": "alert", "target_id": aid, "category": "known bright object",
                                     "text": "steel shed since 2019"})
    assert kbo.status_code == 200
    assert _get(c, f"/api/alerts/{aid}")["properties"]["status"] == "suppressed"
    assert _get(c, "/api/alerts", status="suppressed")["features"][0]["id"] == aid
    assert len(_get(c, "/api/notes", target_id=aid)["notes"]) == 2
    assert c.delete(f"/api/notes/{kbo.json()['note_id']}", headers={"X-Role": "cda_control"}).status_code == 403
    assert c.delete(f"/api/notes/{kbo.json()['note_id']}").status_code == 200
    assert _get(c, f"/api/alerts/{aid}")["properties"]["status"] == "open ticket"
    assert len(_get(c, "/api/notes", target_id=aid, include_removed=True)["notes"]) == 2
    assert len(_get(c, "/api/notes", target_id=aid)["notes"]) == 1
    assert len(_get(c, "/api/notes", bbox="73.1,33.7,73.2,33.8")["notes"]) == 0


def test_note_on_an_ict_alert_uses_its_outline(env):
    c, _, _ = env
    r = c.post("/api/notes", json={"target_type": "alert", "target_id": "ict:UA-0032", "category": "observation",
                                   "text": "new boundary wall"})
    assert r.status_code == 200 and r.json()["geometry"]["coordinates"][0][0][0] == pytest.approx(73.0405)
    assert len(_get(c, "/api/alerts/ict:UA-0032")["notes"]) == 1


def test_names_show_on_alerts_and_in_search(env):
    c, ids, _ = env
    aid = ids["construction"]
    assert c.put(f"/api/names/alert/{aid}", json={"name": "FAST  D block"}).json()["name"] == "FAST D block"
    f = next(x for x in _get(c, "/api/alerts")["features"] if x["id"] == aid)
    assert f["properties"]["name"] == "FAST D block"
    hits = _get(c, "/api/search", q="d block")["results"]
    assert {"kind": "alert", "id": aid, "name": "FAST D block", "lat": 33.65639, "lon": 73.01743} in hits
    assert c.put("/api/names/alert/ict:UA-0032", json={"name": "x"}).status_code == 400
    assert c.put("/api/names/alert/C-00000000", json={"name": "x"}).status_code == 404
    assert c.put(f"/api/names/alert/{aid}", json={"name": "0300 1234567"}).status_code == 400
    assert c.delete(f"/api/names/alert/{aid}").status_code == 200
    assert next(x for x in _get(c, "/api/alerts")["features"] if x["id"] == aid)["properties"]["name"] is None


def test_sites(env):
    c, _, _ = env
    r = c.post("/api/sites", json={"name": "New housing scheme",
                                   "geometry": {"type": "Point", "coordinates": [73.0165, 33.6566]}})
    assert r.status_code == 200 and r.json()["properties"]["place"] == "G-9/4, near FAST-NUCES"
    assert len(_get(c, "/api/sites")["features"]) == 1
    for g in ({"type": "Blob"}, {"type": "Point"}, {"type": "LineString", "coordinates": [[73, 33.6], [73.1, 33.7]]},
              {"type": "Polygon", "coordinates": [[[0, 0], [1, 1], [1, 0], [0, 1], [0, 0]]]}):
        assert c.post("/api/sites", json={"name": "x", "geometry": g}).status_code == 400, g
    assert _get(c, "/api/search", q="housing")["results"][0]["kind"] == "site"


def test_search(env):
    c, ids, _ = env
    r = _get(c, "/api/search", q="33.65, 73.01")["results"]
    assert r[0] == {"kind": "point", "lat": 33.65, "lon": 73.01}
    assert [x["id"] for x in _get(c, "/api/search", q=ids["forest"])["results"] if x["kind"] == "alert"] == [ids["forest"]]
    run = [x["id"] for x in _get(c, "/api/search", q="UA-0032")["results"] if x["kind"] == "alert"]
    assert run == [ids["construction"]]                                  # the ICT layer needs its prefix
    assert [x["id"] for x in _get(c, "/api/search", q="ict:ua-0032")["results"]] == ["ict:UA-0032"]
    tid = _get(c, "/api/tickets")["tickets"][0]["ticket_id"]
    assert {"kind": "ticket", "id": tid} .items() <= _get(c, "/api/search", q=tid)["results"][0].items()
    assert _get(c, "/api/search", q="fast")["results"][0]["name"] == "FAST-NUCES"


# ----------------------------------------------------------------------------- buildings
def test_buildings(env):
    c, ids, _ = env
    _get(c, "/api/buildings", code=400, bbox="72.9,33.6,73.1,33.8")
    fs = _get(c, "/api/buildings", bbox="73.015,33.655,73.035,33.665")["features"]
    assert len(fs) == 2 and all(f["id"].startswith("B-") for f in fs)
    hit = _get(c, "/api/buildings/at", lat=33.6562 + D / 2, lon=73.0172 + D / 2)
    assert hit["id"] in {f["id"] for f in fs}
    assert _get(c, "/api/buildings/at", lat=33.70, lon=73.10) is None
    assert c.put(f"/api/names/building/{hit['id']}", json={"name": "D block annexe"}).status_code == 200
    d = _get(c, f"/api/buildings/{hit['id']}")
    assert d["properties"]["name"] == "D block annexe"
    assert [a["alert_id"] for a in d["alerts"]] == [ids["construction"]]
    assert d["place"]["label"] == "G-9/4, near FAST-NUCES"
    assert c.post("/api/notes", json={"target_type": "building", "target_id": hit["id"], "category": "existing building",
                                      "text": "there in 2023 imagery"}).status_code == 200
    _get(c, "/api/buildings/B-0000000000", code=404)
    assert c.put("/api/names/building/B-0000000000", json={"name": "x"}).status_code == 404


# ----------------------------------------------------------------------------- reports and imagery
def test_reports_list_get_and_make(env):
    c, _, _ = env
    assert _get(c, "/api/reports")["reports"] == []
    assert c.post("/api/reports", json={"days": 30, "use_llm": False}, headers={"X-Role": "forest_beat"}).status_code == 403
    r = c.post("/api/reports", json={"days": 30, "use_llm": False})
    assert r.status_code == 200 and r.json()["text_source"] == "template"
    as_of = r.json()["as_of"]
    assert _get(c, "/api/reports")["reports"][0]["as_of"] == as_of
    md = c.get(f"/api/reports/{as_of}")
    assert md.status_code == 200 and md.headers["content-type"].startswith("text/markdown")
    assert _get(c, f"/api/reports/{as_of}", format="json")["as_of"] == as_of
    _get(c, "/api/reports/1999-01-01", code=404)


def test_imagery_refuses_bad_names(env, monkeypatch):
    import imagery
    c, _, _ = env
    monkeypatch.setattr(imagery, "CACHE_DIR", config.OUTPUTS_DIR / "imagery")
    for url in ("/api/imagery/mars/s1/2024-01-01", "/api/imagery/park/s1/2024-01-01?kind=..%2F..%2Fx",
                "/api/imagery/park/s9/2024-01-01", "/api/imagery/park/s1/2024-01-01/bounds?kind=ndvi"):
        assert c.get(url).status_code == 404, url


# ----------------------------------------------------------------------------- map filters for the viewer
def test_show_picks_layer_type_tier_combinations(env):
    c, ids, _ = env
    got = _get(c, "/api/alerts", layer="all", show="db:forest:high,ict:construction:high")["features"]
    assert {f["id"] for f in got} == {ids["forest"], "ict:UA-0032"}
    s = _get(c, "/api/summary", layer="all", show="db:construction:high")
    assert s["alerts"] == 1 and s["by_type"] == {"construction": 1}
    _get(c, "/api/alerts", code=400, show="db:forest")
    _get(c, "/api/alerts", code=400, show="db:forest:low")


def test_cause_filters_forest_only_and_pattern_construction_only(env):
    c, ids, _ = env
    fire = {f["id"] for f in _get(c, "/api/alerts", cause="fire")["features"]}
    assert fire == {ids["forest"], ids["construction"]}                 # construction alerts have no cause
    assert {f["id"] for f in _get(c, "/api/alerts", cause="no fire detected")["features"]} == {ids["construction"]}
    assert {f["id"] for f in _get(c, "/api/alerts", pattern="persistent")["features"]} == {ids["forest"]}
    assert {f["id"] for f in _get(c, "/api/alerts", pattern="transient")["features"]} == set(ids.values())


def test_method_reads_the_output_files(env):
    c, _, _ = env
    out = config.OUTPUTS_DIR
    out.mkdir(parents=True, exist_ok=True)
    (out / "validation_hansen.json").write_text(json.dumps({"pixel_size_m": [20.0, -20.0], "pixels": {"precision": 0.27}}))
    (out / "forest_alerts_summary.json").write_text(json.dumps({"total_alerts": 2, "settings": {"S2_MIN_PATCH_PX": 6}}))
    (out / "s2_vs_radar.csv").write_text("hansen_year,sensor,share_flagged\n2024,S2 NBR,0.905\n")
    (out / "forest_alerts_map.png").write_bytes(b"\x89PNG fake")
    m = _get(c, "/api/method")
    assert m["smallest_forest_alert"] == {"pixels": 6, "area_ha": 0.24}
    assert m["sensors"] == [{"hansen_year": 2024, "sensor": "S2 NBR", "share_flagged": 0.905}]
    assert m["precision"] is None and m["precision_message"] == "no inspections recorded yet"
    assert m["figures"] == {"forest_map": "/api/figures/forest_map"}
    assert c.get("/api/figures/forest_map").content == b"\x89PNG fake"
    assert c.get("/api/figures/secret").status_code == 404 and c.get("/api/figures/dblock").status_code == 404


def test_configure_keeps_copy_reports_apart(tmp_path, monkeypatch):
    import report
    monkeypatch.setattr(api, "DB_PATH", api.DB_PATH)
    monkeypatch.setattr(report, "REPORT_DIR", report.REPORT_DIR)
    copy = tmp_path / "copy.db"
    api.configure(str(copy))
    assert api.DB_PATH == str(copy)
    assert report.REPORT_DIR == tmp_path.resolve() / "reports"
    api.configure(str(copy), str(tmp_path / "elsewhere"))
    assert report.REPORT_DIR == tmp_path / "elsewhere"


# ----------------------------------------------------------------------------- roles, scope, promotion (2026-11-28 b)
def test_analyst_is_the_admins_old_name(env):
    c, _, _ = env
    assert _get(c, "/api/tickets", role="analyst")["role"] == "admin"
    assert _get(c, "/api/tickets")["role"] == "admin"


def test_an_office_sees_only_its_own_zone(env):
    c, ids, p = env
    con = db.connect(p)
    db.add_zone(con, "police_area", "Area B", "Shalimar PS", box(73.016, 33.655, 73.019, 33.658).wkt, "admin",
                rules=RULES, today=date(2020, 1, 1))                            # D block is in it
    con.close()
    pol = lambda **kw: _get(c, "/api/tickets", role="police_area", **kw)["tickets"]  # noqa: E731
    assert {t["zone_id"]: t["status"] for t in pol()} == {"Z-002": "not_actionable", "Z-A01": "new"}   # Area A's withdrawn
    assert [t["status"] for t in pol(zone="Z-002")] == ["not_actionable"]
    assert [t["alert_id"] for t in pol(zone="Z-A01")] == [ids["construction"]]
    _get(c, "/api/tickets", role="police_area", zone="Z-003", code=400)        # a CDA zone
    fs = _get(c, "/api/alerts", role="police_area", zone="Z-A01", layer="all")["features"]
    assert [f["id"] for f in fs] == [ids["construction"]]                       # no forest fire, no ICT layer
    assert _get(c, "/api/alerts", role="forest_beat", layer="all")["features"][0]["id"] == ids["forest"]
    tid = pol(zone="Z-A01")[0]["ticket_id"]
    _get(c, f"/api/tickets/{tid}", role="police_area", zone="Z-002", code=404)
    assert _get(c, "/api/search", q=ids["forest"], role="police_area")["results"] == []
    assert _get(c, "/api/search", q=ids["forest"])["results"][0]["id"] == ids["forest"]


def test_status_filter_takes_a_list(env):
    c, ids, _ = env
    fs = _get(c, "/api/alerts", layer="all", status="open ticket,not routed")["features"]
    assert len(fs) == 3
    assert [f["id"] for f in _get(c, "/api/alerts", layer="all", status="not routed")["features"]] == ["ict:UA-0032"]
    _get(c, "/api/alerts", status="open ticket,maybe", code=400)


def test_an_ict_alert_on_a_database_alert_is_left_out(env, monkeypatch, tmp_path):
    c, ids, _ = env
    ict = tmp_path / "ict2.geojson"
    gpd.GeoDataFrame([dict(alert_id="UA-1358", detected="2024-05-29", tier="high", pattern="transient", area_ha=3.6,
                           lat=33.65637, lon=73.01732, peak_rise_db=6.2)],
                     geometry=[box(73.0171, 33.6561, 73.0181, 33.6571)], crs=4326).to_file(ict, driver="GeoJSON")
    monkeypatch.setattr(api, "ICT_LAYER", ict)
    api._ict_layer.cache_clear()
    assert _get(c, "/api/alerts", layer="ict")["features"] == []              # 81% of it lies under D block
    assert _get(c, "/api/search", q="ict:UA-1358")["results"] == []


def test_promoting_an_ict_alert_routes_it_and_taking_it_back_withdraws_it(env, monkeypatch):
    c, _, p = env
    rules = {**RULES, "construction_routing": "promoted"}
    monkeypatch.setattr(db, "load_rules", lambda path=None: rules)
    done = []                                       # evidence reads the real cubes: not in tests
    import evidence
    monkeypatch.setattr(evidence, "precompute", lambda con, **kw: done.append(kw["only"]))
    c.post("/api/notes", json={"target_type": "alert", "target_id": "ict:UA-0032", "category": "observation",
                               "text": "boundary wall"})
    assert c.post("/api/alerts/ict:UA-0032/promote", json={}, headers={"X-Role": "cda_control"}).status_code == 403
    r = c.post("/api/alerts/ict:UA-0032/promote", json={"note": "checked on Google Earth"})
    assert r.status_code == 200, r.text
    d = r.json()
    new = d["id"]
    assert new.startswith("C-") and d["routing"] == "promoted" and d["properties"]["origin"] == "ict"
    assert d["promoted_note"] == "checked on Google Earth" and len(d["notes"]) == 1
    assert done == [[new]]
    assert d["properties"]["site"] == "open land" and d["properties"]["source_id"] == "UA-0032"
    assert {t["zone_id"] for t in d["tickets"]} == {"Z-002", "Z-003"} and d["properties"]["status"] == "open ticket"
    assert _get(c, "/api/alerts", layer="ict")["features"] == []              # now in the database
    back = c.delete(f"/api/alerts/{new}/promote")
    assert back.status_code == 200 and back.json()["routing"] == "retired"
    assert {t["status"] for t in back.json()["tickets"]} == {"not_actionable"}
    assert [f["id"] for f in _get(c, "/api/alerts", layer="ict")["features"]] == ["ict:UA-0032"]
    assert c.delete(f"/api/alerts/{new}/promote").status_code == 404


def test_zones_drawn_by_the_admin(env):
    c, ids, _ = env
    poly = {"type": "Polygon", "coordinates": [[[73.016, 33.655], [73.019, 33.655], [73.019, 33.658], [73.016, 33.658],
                                                [73.016, 33.655]]]}
    body = {"zone_type": "police_area", "name": "Area B", "owner": "Shalimar PS", "geometry": poly}
    assert c.post("/api/zones", json=body, headers={"X-Role": "police_area"}).status_code == 403
    assert c.post("/api/zones", json={**body, "zone_type": "army"}).status_code == 400
    r = c.post("/api/zones", json=body)
    assert r.status_code == 200 and r.json()["zone_id"] == "Z-A01" and r.json()["made"]["tickets"] == 1
    z = {f["id"]: f["properties"] for f in _get(c, "/api/zones")["features"]}
    assert z["Z-A01"]["editable"] and not z["Z-002"]["editable"] and z["Z-A01"]["open_tickets"] == 1
    assert c.delete("/api/zones/Z-002").status_code == 404                    # from the file: read-only
    assert c.delete("/api/zones/Z-A01").status_code == 200
    owners = {t["zone_id"]: t["status"] for t in _get(c, "/api/tickets", role="police_area")["tickets"]}
    assert owners == {"Z-002": "new", "Z-A01": "not_actionable"}             # Area A has it back


def test_feedback_lists_office_moves_not_system_ones(env):
    c, ids, _ = env
    assert c.get("/api/feedback", headers={"X-Role": "cda_control"}).status_code == 403
    tid = _get(c, "/api/tickets", role="cda_control")["tickets"][0]["ticket_id"]
    c.post(f"/api/tickets/{tid}/move", json={"to_status": "acknowledged", "note": "team sent"},
           headers={"X-Role": "cda_control"})
    f = _get(c, "/api/feedback")
    assert [(e["ticket_id"], e["to_status"], e["note"]) for e in f["events"]] == [(tid, "acknowledged", "[cda_control] team sent")]
    cda = next(o for o in f["offices"] if o["zone_id"] == "Z-003")
    assert (cda["tickets"], cda["acknowledged"], cda["overdue"]) == (1, 1, 0)
    assert cda["median_days_to_acknowledge"] is not None


def test_meta_lists_offices_for_the_role_picker(env):
    c, _, _ = env
    m = _get(c, "/api/meta")
    assert m["roles"][0] == "admin" and {o["zone_id"] for o in m["offices"]} == {"Z-001", "Z-002", "Z-003"}


def test_offices_count_the_alerts_each_office_sees(env):
    c, _, p = env
    con = db.connect(p)
    db.add_zone(con, "police_area", "Area B", "Shalimar PS", box(73.016, 33.655, 73.019, 33.658).wkt, "admin",
                rules=RULES, today=date(2020, 1, 1))
    con.close()
    r = _get(c, "/api/offices")
    assert r["offices"] and all("alerts" in o for o in r["offices"])
    for o in r["offices"]:                                     # an office role is named after its zone type
        fs = _get(c, "/api/alerts", role=o["zone_type"], zone=o["zone_id"])["features"]
        assert o["alerts"] == len(fs), o["zone_id"]
    for zt, n in r["totals"].items():
        assert n == len(_get(c, "/api/alerts", role=zt)["features"])
    assert _get(c, "/api/meta")["office_totals"] == r["totals"]
