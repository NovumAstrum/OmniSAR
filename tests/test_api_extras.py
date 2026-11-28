"""API features from the spec's "Later" list (2026-11-28): cached ICT layer, approval switch,
exports, official zone boundaries, inspection photos, Hansen reference layer. Same temp-DB fixture
as test_api.py; no real data."""
import base64
import io
import json
from datetime import date

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

import api  # noqa: E402
import omnisar_db as db  # noqa: E402

from .test_api import _get, env  # noqa: E402,F401  (env is a fixture)
from .test_omnisar_db import RULES, _zones  # noqa: E402


def test_ict_layer_is_served_from_cache_and_gzipped(env):
    c, _, _ = env
    r = c.get("/api/alerts", params={"layer": "ict"}, headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200 and r.headers.get("content-encoding") == "gzip"
    assert [f["id"] for f in r.json()["features"]] == ["ict:UA-0032"]          # the client decodes it
    assert _get(c, "/api/alerts", layer="ict", tier="medium")["features"] == []  # filters skip the cache


def test_approval_switch_lives_in_the_database(env):
    c, ids, p = env
    assert _get(c, "/api/rules")["require_admin_approval"] is False
    assert c.put("/api/settings/approval", json={"on": True}, headers={"X-Role": "cda_control"}).status_code == 403
    assert c.put("/api/settings/approval", json={"on": True}).json()["require_admin_approval"] is True
    con = db.connect(p)
    con.execute("DELETE FROM tickets")
    db.open_tickets(con, RULES, today=date(2026, 11, 28))            # rules.json says off, the switch says on
    assert {r[0] for r in con.execute("SELECT status FROM tickets")} == {"pending_approval"}
    con.close()
    assert c.put("/api/settings/approval", json={"on": False}).json()["require_admin_approval"] is False


def test_exports_follow_the_filters_and_the_role(env):
    c, ids, _ = env
    r = _get(c, "/api/alerts/export", fmt="csv", layer="all")
    lines = r.text.strip().splitlines()
    assert lines[0].startswith("alert_id,layer,alert_type") and len(lines) == 4
    assert "attachment" in r.headers["content-disposition"]
    g = json.loads(_get(c, "/api/alerts/export", fmt="geojson", type="construction").text)
    assert [f["id"] for f in g["features"]] == [ids["construction"], "ict:UA-0032"]     # default layer: all
    assert _get(c, "/api/alerts/export", fmt="kml", layer="db").text.count("<Placemark>") == 2
    office = c.get("/api/alerts/export", params={"fmt": "csv", "layer": "all"}, headers={"X-Role": "forest_beat"})
    assert len(office.text.strip().splitlines()) == 2 and "ict:" not in office.text      # its one alert, no ICT
    t = _get(c, "/api/tickets", format="csv", status="open").text.strip().splitlines()
    assert t[0].startswith("ticket_id,alert_id") and len(t) == 1 + len(_get(c, "/api/tickets")["tickets"])
    _get(c, "/api/alerts/export", code=422, fmt="xlsx")


def _fc(*feats):
    return {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": p, "geometry": {"type": "Polygon", "coordinates": [[list(x) for x in ring]]}}
        for p, ring in feats]}


SQ = [(73.016, 33.655), (73.019, 33.655), (73.019, 33.658), (73.016, 33.658), (73.016, 33.655)]


def test_official_boundaries_upload_edit_replace_and_restore(env, monkeypatch, tmp_path):
    import zones as zones_mod
    c, ids, _ = env
    zp = tmp_path / "zones.geojson"
    _zones().to_file(zp, driver="GeoJSON")
    monkeypatch.setattr(zones_mod, "ZONES_PATH", zp)
    good = {"zone_type": "police_area", "name": "Sector H-11", "owner": "Golra PS"}

    def up(body, role=None):
        return c.post("/api/zones/upload", json=body, headers={"X-Role": role} if role else {})
    assert up({"geojson": _fc((good, SQ))}, "police_area").status_code == 403
    bad = up({"geojson": _fc((good, SQ), ({**good, "zone_type": "army"}, SQ))})
    assert bad.status_code == 400 and "feature 2" in bad.json()["detail"]
    utm = [(300000, 3725000), (301000, 3725000), (301000, 3726000), (300000, 3725000)]
    assert "EPSG:4326" in up({"geojson": _fc((good, utm))}).json()["detail"]
    assert up({"geojson": {"type": "Feature"}}).status_code == 400
    assert len(_get(c, "/api/zones")["features"]) == 3                      # all or nothing: nothing added
    r = up({"geojson": _fc((good, SQ)), "replace": True, "file_name": "C:/maps/police_official.geojson"})
    assert r.status_code == 200, r.text
    assert r.json()["zone_ids"] == ["Z-A01"] and r.json()["replaced_zone_types"] == ["police_area"]
    zs = {f["id"]: f["properties"] for f in _get(c, "/api/zones")["features"]}
    assert "Z-002" not in zs and zs["Z-A01"]["added"] == "upload: police_official.geojson"
    d = _get(c, f"/api/alerts/{ids['construction']}")
    assert {t["zone_id"] for t in d["tickets"] if t["status"] == "new"} == {"Z-003", "Z-A01"}
    e = c.patch("/api/zones/Z-A01", json={"owner": "Golra Police Station"})
    assert e.status_code == 200 and e.json()["owner"] == "Golra Police Station"
    assert c.patch("/api/zones/Z-002", json={"name": "x"}).status_code == 404          # illustrative: read-only
    assert c.patch("/api/zones/Z-A01", json={"name": "x"}, headers={"X-Role": "police_area"}).status_code == 403
    t = [t for t in _get(c, f"/api/alerts/{ids['construction']}")["tickets"] if t["zone_id"] == "Z-A01"][0]
    assert t["assigned_to"] == "Golra Police Station"
    back = c.post("/api/zones/restore", json={})
    assert back.status_code == 200 and back.json()["replaced_zone_types"] == []
    assert "Z-002" in {f["id"] for f in _get(c, "/api/zones")["features"]}


def _photo(w=2400, h=1200):
    from PIL import Image
    im = Image.new("RGB", (w, h), (90, 120, 60))
    ex = Image.Exif()
    ex[0x010F] = "TestCam"                      # camera make: must not survive
    buf = io.BytesIO()
    im.save(buf, format="JPEG", exif=ex.tobytes())
    return buf.getvalue()


def test_inspection_photos(env):
    from PIL import Image
    c, ids, _ = env
    tid = [t["ticket_id"] for t in _get(c, "/api/tickets")["tickets"] if t["zone_type"] == "cda_control"][0]
    data = "data:image/jpeg;base64," + base64.b64encode(_photo()).decode()
    cda = {"X-Role": "cda_control"}
    assert c.post(f"/api/tickets/{tid}/photos", json={"data": data}, headers={"X-Role": "forest_beat"}).status_code == 404
    assert c.post(f"/api/tickets/{tid}/photos", json={"data": "bm90IGFuIGltYWdl"}, headers=cda).status_code == 400
    r = c.post(f"/api/tickets/{tid}/photos", json={"data": data}, headers=cda)
    assert r.status_code == 200, r.text
    ph = r.json()["photos"]
    assert len(ph) == 1 and (ph[0]["width"], ph[0]["height"]) == (1600, 800) and ph[0]["removable"]
    img = c.get(ph[0]["url"], headers=cda)
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg"
    assert dict(Image.open(io.BytesIO(img.content)).getexif()) == {}          # metadata gone
    assert c.get(ph[0]["url"], headers={"X-Role": "forest_beat"}).status_code == 404
    assert _get(c, f"/api/tickets/{tid}")["photos"][0]["removable"]          # the admin may remove it
    assert c.delete(ph[0]["url"], headers={"X-Role": "police_area"}).status_code == 404
    assert c.delete(ph[0]["url"], headers=cda).json()["photos"] == []
    assert not any(api.PHOTOS_DIR.iterdir())


def test_hansen_layer_is_for_the_admin(env, tmp_path, monkeypatch):
    import numpy as np
    import rasterio
    from rasterio.transform import from_origin

    import imagery
    d = tmp_path / "hansen"
    d.mkdir()
    a = np.zeros((500, 600), "uint8")
    a[100:110, 100:110] = 23                    # 2023: recent
    a[200:210, 300:310] = 10                    # 2010: older
    with rasterio.open(d / "Hansen_GFC-2025-v1.13_lossyear_40N_070E.tif", "w", driver="GTiff", height=500, width=600,
                       count=1, dtype="uint8", crs="EPSG:4326", transform=from_origin(72.8, 33.9, 0.001, 0.001)) as dst:
        dst.write(a, 1)
    monkeypatch.setattr(imagery, "HANSEN_DIR", d)
    monkeypatch.setattr(imagery, "CACHE_DIR", tmp_path / "cache")
    c, _, _ = env
    assert c.get("/api/hansen/ict", headers={"X-Role": "police_area"}).status_code == 403
    assert c.get("/api/hansen/moon").status_code == 404
    r = c.get("/api/hansen/ict")
    assert r.status_code == 200 and r.headers["content-type"] == "image/webp"
    assert json.loads(r.headers["x-meta"]) == {"recent_from": 2022, "years": [2010, 2023]}
    assert (tmp_path / "cache" / "hansen" / "ict.webp").exists()


def test_viewer_files_are_revalidated(env):
    """No heuristic caching of the viewer: an update must never mix an old page with new scripts."""
    c, ids, p = env
    r = c.get("/js/app.js")
    assert r.status_code == 200
    assert r.headers.get("cache-control") == "no-cache"
