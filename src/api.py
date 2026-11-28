"""
OmniSAR web API: everything the viewer shows or changes goes through here; the page never
reads the files or the database directly (spec: "Numbers come from the API").

Run:  python src/api.py                 -> http://127.0.0.1:8000  (the viewer; API docs at /docs)
      python src/api.py --port 8010

Demo roles (no logins in the prelim): send the role in the X-Role header (or ?role=):
admin (default; "analyst" is its old name), forest_beat, cda_control, police_area, and for an
office its zone in X-Zone (or ?zone=), e.g. one police station's area. An office sees the alerts,
tickets and watchlist routed to its zone (all zones of its type without X-Zone) and moves only
those tickets. Only the admin approves pending tickets, promotes alerts, draws zones, marks
known bright objects, reads the offices' feedback and makes reports. Tickets and notes name
offices and roles, never people.

Layers:
  db   alerts in the database, routed to offices: forest alerts by tier, construction alerts only
       once the admin promotes them (config/rules.json "construction_routing": "promoted")
  ict  Islamabad-wide construction alerts after the Sentinel-2 / footprint checks: read-only and
       not routed until promoted (their precision is not known yet, review_sites.py); an ICT alert
       that overlaps a database alert by MIN_SHARED is left out (it is the same site)

Endpoint list: GET /api/meta, or /docs.
"""
import argparse
import json
import sys
from contextlib import asynccontextmanager
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402
import omnisar_db as db  # noqa: E402

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import FileResponse, PlainTextResponse  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

API_VERSION = "0.1.0"
ICT_LAYER = config.VECTORS_DIR / "urban_alerts_ict_checked.geojson"
ICT_PREFIX = "ict:"
OPEN_STATUSES = ("pending_approval", "new", "acknowledged")
OUTCOMES = ("inspected_confirmed", "inspected_false", "not_actionable")
CREDITS = ["Contains modified Copernicus Sentinel-1 and Sentinel-2 data (ESA)", "NASA FIRMS fire hotspots",
           "Hansen/UMD/Google/USGS/NASA Global Forest Change", "ESA WorldCover 2021",
           "© OpenStreetMap contributors (ODbL)", "Microsoft Global ML Building Footprints (ODbL)"]
PLACE_BUTTONS = {"margalla": config.AOI_PATH, "ict": config.CROP_AOI_PATH}
DB_PATH = None          # tests point this at a temporary database

@asynccontextmanager
async def _warm_up(app_):
    """Load the ICT layer, the OSM labels and the imagery date list once at start, so the first
    viewer requests do not all build them at the same time (the imagery module's first import
    alone took 21 s on a busy laptop)."""
    try:
        import imagery
        import places
        places.index()
        imagery.catalogue()
        ict_features()
        if Path(DB_PATH or db.DB_PATH).exists():          # never create a database just to warm a cache
            con = db.connect(DB_PATH, check_same_thread=False)
            try:
                _ict_payload(ICT_LAYER.stat().st_mtime if ICT_LAYER.exists() else None, _ict_hidden_now(con))
            finally:
                con.close()
    except Exception as e:                       # a missing file must not stop the server
        print(f"  warm-up skipped: {type(e).__name__}: {e}")
    yield


app = FastAPI(title="OmniSAR API", version=API_VERSION, lifespan=_warm_up,
              description="Radar change detection -> alerts -> offices. Area-level only.")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


# ----------------------------------------------------------------------------- plumbing
def get_con():
    con = db.connect(DB_PATH, check_same_thread=False)
    try:
        yield con
    finally:
        con.close()


def get_role(x_role: Optional[str] = Header(None), role: Optional[str] = Query(None)):
    r = x_role or role or "admin"
    try:
        return db.check_role(r)
    except ValueError:
        raise HTTPException(400, f"unknown role {r!r}; use one of {list(db.ROLES)}")


def get_zone(x_zone: Optional[str] = Header(None), zone: Optional[str] = Query(None)):
    return x_zone or zone or None


def _scope(con, role, zone):
    """(zone_type, zone_id) the role may see: (None, None) for the admin; zone_id None = every
    zone of the office's type. A zone of another type is refused."""
    zt = db.ROLES[role]
    if zt is None:
        return None, None
    if zone:
        z = con.execute("SELECT zone_type FROM zones WHERE zone_id=?", (zone,)).fetchone()
        if z is None or z["zone_type"] != zt:
            raise HTTPException(400, f"zone {zone!r} is not a {zt} zone")
    return zt, zone


def _routed_to(con, zt, zid):
    """Alert IDs with a ticket or a watchlist row in the office's zone(s)."""
    q = """SELECT alert_id FROM tickets t JOIN zones z USING (zone_id) WHERE z.zone_type=? {z1}
           UNION SELECT alert_id FROM watchlist w JOIN zones z USING (zone_id) WHERE z.zone_type=? {z2}"""
    if zid:
        return {r[0] for r in con.execute(q.format(z1="AND z.zone_id=?", z2="AND z.zone_id=?"), (zt, zid, zt, zid))}
    return {r[0] for r in con.execute(q.format(z1="", z2=""), (zt, zt))}


def _fail(e):
    """Database-layer errors -> HTTP errors with the same message."""
    code = 404 if isinstance(e, KeyError) else 403 if isinstance(e, PermissionError) else 400
    raise HTTPException(code, str(e).strip("'\""))


COORD_DECIMALS = 6           # 0.1 m: full float precision only makes the GeoJSON bigger


def _round_coords(c):
    if isinstance(c, (list, tuple)):
        if c and isinstance(c[0], (int, float)):
            return [round(float(v), COORD_DECIMALS) for v in c]
        return [_round_coords(x) for x in c]
    return c


def _mapping(geom):
    from shapely.geometry import mapping
    m = mapping(geom)
    if "coordinates" in m:
        m = {**m, "coordinates": _round_coords(m["coordinates"])}
    elif "geometries" in m:
        m = {**m, "geometries": [_mapping(g) for g in geom.geoms]}
    return m


def _geojson(wkt_text):
    from shapely import wkt
    return _mapping(wkt.loads(wkt_text))


def _bbox(bbox):
    if not bbox:
        return None
    try:
        v = [float(x) for x in bbox.split(",")]
        assert len(v) == 4 and v[0] < v[2] and v[1] < v[3]
        return v
    except (ValueError, AssertionError):
        raise HTTPException(400, "bbox must be 'west,south,east,north' in degrees")


def _in_bbox(lon, lat, b):
    return b is None or (b[0] <= lon <= b[2] and b[1] <= lat <= b[3])


def _names(con, target_type):
    return {r["target_id"]: r["name"] for r in con.execute("SELECT target_id, name FROM names WHERE target_type=?",
                                                         (target_type,))}


def _rules():
    return db.load_rules()


# ----------------------------------------------------------------------------- alerts (database layer)
STATUS_ORDER = ("suppressed", "open ticket", "watchlist", "closed")     # the first that applies wins


def _alert_status(con):
    """alert_id -> 'suppressed' / 'open ticket' / 'watchlist' / 'closed' (missing: 'none').
    An alert lowered to medium has a system-closed ticket AND watchlist rows: it shows 'watchlist'."""
    found = {}
    for r in con.execute("SELECT alert_id, status FROM tickets"):
        found.setdefault(r["alert_id"], set()).add("open ticket" if r["status"] in OPEN_STATUSES else "closed")
    for r in con.execute("SELECT DISTINCT alert_id FROM watchlist"):
        found.setdefault(r["alert_id"], set()).add("watchlist")
    for r in con.execute("SELECT alert_id FROM alerts WHERE suppressed_by IS NOT NULL"):
        found.setdefault(r["alert_id"], set()).add("suppressed")
    return {a: next(s for s in STATUS_ORDER if s in v) for a, v in found.items()}


def _db_feature(r, status, names):
    props = {k: r[k] for k in ("alert_id", "source_id", "alert_type", "period", "window_start", "detected", "tier",
                               "cause", "area_ha", "lat", "lon", "sources", "place", "promoted_at", "origin")}
    props.update(json.loads(r["details_json"] or "{}"))
    props.update({"layer": "db", "status": status.get(r["alert_id"], "none"), "name": names.get(r["alert_id"]),
                  "suppressed_by": r["suppressed_by"]})
    return {"type": "Feature", "id": r["alert_id"], "geometry": _geojson(r["geom_wkt"]), "properties": props}


def _show(show):
    """'db:forest:high,ict:construction:medium' -> {(layer, type, tier)}; None = everything."""
    if not show:
        return None
    out = set()
    for part in show.split(","):
        bits = tuple(part.strip().split(":"))
        if len(bits) != 3 or bits[0] not in ("db", "ict") or bits[1] not in ("forest", "construction") \
                or bits[2] not in ("high", "medium"):
            raise HTTPException(400, "show must list layer:type:tier, e.g. db:forest:high,ict:construction:medium")
        out.add(bits)
    return out


STATUSES = ("open ticket", "watchlist", "closed", "suppressed", "none", "not routed")


def _statuses(status):
    """'open ticket,watchlist' -> {'open ticket', 'watchlist'}; None = all."""
    if not status:
        return None
    out = {x.strip() for x in status.split(",") if x.strip()}
    bad = out - set(STATUSES)
    if bad:
        raise HTTPException(400, f"unknown status {sorted(bad)}; use any of {list(STATUSES)}")
    return out


def _keep(p, type_, tier, cause, status, date_from, date_to, b, pattern=None, show=None):
    """cause applies to forest alerts only (fire / no fire detected), pattern to construction alerts
    only (transient / persistent): filtering forest by cause leaves construction alerts in view.
    status = a set of statuses (any of them) or None."""
    forest = p["alert_type"] == "forest"
    return ((not type_ or p["alert_type"] == type_) and (not tier or p["tier"] == tier)
            and (show is None or (p["layer"], p["alert_type"], p["tier"]) in show)
            and (not cause or not forest or p.get("cause") == cause)
            and (not pattern or forest or p.get("cause") == pattern)
            and (status is None or p.get("status") in status)
            and (not date_from or str(p["detected"]) >= date_from) and (not date_to or str(p["detected"]) <= date_to)
            and _in_bbox(p["lon"], p["lat"], b))


# ----------------------------------------------------------------------------- the ICT layer (file, read-only)
@lru_cache(maxsize=1)
def _ict_layer(mtime=None):
    """Features of the checked ICT layer with place labels; cached until the file changes."""
    import geopandas as gpd

    import places
    if not ICT_LAYER.exists():
        return []
    g = gpd.read_file(ICT_LAYER)
    feats = []
    for r in g.itertuples():
        p = {k: getattr(r, k) for k in g.columns if k != "geometry"}
        p = {k: (None if (isinstance(v, float) and v != v) else (v.item() if hasattr(v, "item") else v)) for k, v in p.items()}
        p["detected"] = str(p["detected"])[:10]
        aid = ICT_PREFIX + p.pop("alert_id")
        p.update({"alert_id": aid, "alert_type": "construction", "layer": "ict", "status": "not routed",
                  "place": places.describe(r.lat, r.lon)["label"], "cause": p.get("pattern")})
        feats.append({"type": "Feature", "id": aid, "geometry": _mapping(r.geometry), "properties": p})
    return feats


def ict_features():
    return _ict_layer(ICT_LAYER.stat().st_mtime if ICT_LAYER.exists() else None)


def _ict_feature(alert_id):
    for f in ict_features():
        if f["id"] == alert_id:
            return f
    raise HTTPException(404, f"no alert {alert_id}")


@lru_cache(maxsize=4)
def _ict_hidden(mtime, db_alerts):
    """ICT alerts that are already in the database (promoted, or the same site as a database
    construction alert): >= MIN_SHARED of the smaller outline in common. db_alerts = ((id, wkt), ...)."""
    import geopandas as gpd
    from shapely import wkt
    from shapely.geometry import shape
    feats = ict_features()
    if not feats or not db_alerts:
        return frozenset()
    ig = gpd.GeoSeries([shape(f["geometry"]) for f in feats], crs=4326).to_crs(db.METRIC_CRS)
    dg = gpd.GeoSeries([wkt.loads(w) for _, w in db_alerts], crs=4326).to_crs(db.METRIC_CRS)
    hidden = set()
    for di, ii in zip(*ig.sindex.query(dg, predicate="intersects")):
        a, b = dg.iloc[di], ig.iloc[ii]
        smaller = min(a.area, b.area)
        if smaller > 0 and a.intersection(b).area / smaller >= db.MIN_SHARED:
            hidden.add(feats[ii]["id"])
    return frozenset(hidden)


def _ict_hidden_now(con):
    rows = tuple((r["alert_id"], r["geom_wkt"]) for r in con.execute(
        "SELECT alert_id, geom_wkt FROM alerts WHERE active=1 AND alert_type='construction' ORDER BY alert_id"))
    return _ict_hidden(ICT_LAYER.stat().st_mtime if ICT_LAYER.exists() else None, rows)


def ict_visible(con):
    hidden = _ict_hidden_now(con)
    return [f for f in ict_features() if f["id"] not in hidden]


@lru_cache(maxsize=2)
def _ict_payload(mtime, hidden):
    """The whole ICT layer as JSON bytes, plain and gzipped: encoding 3,900 features per request
    took seconds, and the viewer asks for the whole layer every time the admin view opens."""
    import gzip
    feats = [f for f in _ict_layer(mtime) if f["id"] not in hidden]
    raw = json.dumps({"type": "FeatureCollection", "features": feats}, separators=(",", ":")).encode()
    return raw, gzip.compress(raw, compresslevel=6)


def _alert_features(con, layer, type_=None, tier=None, cause=None, status=None, date_from=None, date_to=None,
                    bbox=None, pattern=None, show=None, role="admin", zone=None):
    """Offices get only the database alerts routed to their zone(s), never the ICT layer."""
    b, sh = _bbox(bbox), _show(show)
    args = (type_, tier, cause, _statuses(status), date_from, date_to, b, pattern, sh)
    zt, zid = _scope(con, role, zone)
    mine = _routed_to(con, zt, zid) if zt else None
    out = []
    if layer in ("db", "all"):
        st, names = _alert_status(con), _names(con, "alert")
        for r in con.execute("SELECT * FROM alerts WHERE active=1 ORDER BY detected, alert_id"):
            if mine is not None and r["alert_id"] not in mine:
                continue
            f = _db_feature(r, st, names)
            if _keep(f["properties"], *args):
                out.append(f)
    if layer in ("ict", "all") and zt is None:
        out += [f for f in ict_visible(con) if _keep(f["properties"], *args)]
    return out


# ----------------------------------------------------------------------------- endpoints: overview
def _offices(con):
    """Every office (zone) with the number of active alerts routed to it (a ticket or a watchlist
    row there, as /api/alerts scopes them), and per zone type the alerts routed to any of its zones
    (an alert in two zones of a type counts once)."""
    active = {r[0] for r in con.execute("SELECT alert_id FROM alerts WHERE active=1")}
    by_zone = {}
    for zid, aid in con.execute("SELECT zone_id, alert_id FROM tickets UNION SELECT zone_id, alert_id FROM watchlist"):
        if aid in active:
            by_zone.setdefault(zid, set()).add(aid)
    # forest areas west to east (their IDs follow that order), every other office by name
    offices = [dict(r) for r in con.execute("SELECT zone_id, zone_type, name, owner, source FROM zones ORDER BY zone_type, "
                                            "CASE zone_type WHEN 'forest_beat' THEN zone_id ELSE name END")]
    totals = {}
    for o in offices:
        ids = by_zone.get(o["zone_id"], set())
        o["alerts"] = len(ids)
        totals.setdefault(o["zone_type"], set()).update(ids)
    return offices, {k: len(v) for k, v in totals.items()}


@app.get("/api/offices")
def offices(con=Depends(get_con)):
    """The offices behind the demo role picker, with the number of alerts routed to each."""
    rows, totals = _offices(con)
    return {"offices": rows, "totals": totals}


@app.get("/api/meta")
def meta():
    """What the viewer needs to start: layers, areas, roles, categories, credits, endpoints."""
    import geopandas as gpd
    boxes = {}
    for k, p in PLACE_BUTTONS.items():
        if Path(p).exists():
            boxes[k] = [round(float(v), 6) for v in gpd.read_file(p).to_crs(4326).total_bounds]
    con = db.connect(DB_PATH, check_same_thread=False)
    try:
        offices, totals = _offices(con)
    finally:
        con.close()
    return {"version": API_VERSION, "roles": list(db.ROLES), "offices": offices, "office_totals": totals,
            "note_categories": list(db.NOTE_CATEGORIES),
            "target_types": list(db.TARGET_TYPES), "limits": {"note_chars": db.MAX_NOTE_CHARS,
                                                              "name_chars": db.MAX_NAME_CHARS},
            "statuses": list(STATUSES),
            "layers": {"db": "alerts routed to offices (construction only once the admin promotes them)",
                       "ict": "Islamabad-wide construction alerts after checks; not routed"},
            "place_buttons": boxes, "credits": CREDITS,
            "rules": {"cause_words": ["fire", "no fire detected"], "zones_illustrative": True},
            "endpoints": sorted({r.path for r in app.routes if r.path.startswith("/api/")})}


@app.get("/api/freshness")
def freshness():
    import report
    return report.data_freshness()


@app.get("/api/areas")
def areas():
    """Outlines: the Margalla park (OSM) and ICT."""
    import geopandas as gpd
    feats = []
    for name, p in (("margalla_park", config.AOI_PATH), ("ict", config.CROP_AOI_PATH)):
        if Path(p).exists():
            g = gpd.read_file(p).to_crs(4326)
            feats.append({"type": "Feature", "id": name, "geometry": _mapping(g.union_all()), "properties": {"name": name}})
    return {"type": "FeatureCollection", "features": feats}


@app.get("/api/alerts")
def alerts(layer: str = Query("db", pattern="^(db|ict|all)$"), type: Optional[str] = None, tier: Optional[str] = None,
           cause: Optional[str] = None, pattern: Optional[str] = None, status: Optional[str] = None,
           date_from: Optional[str] = None, date_to: Optional[str] = None, bbox: Optional[str] = None,
           show: Optional[str] = None, request: Request = None, role: str = Depends(get_role),
           zone: Optional[str] = Depends(get_zone), con=Depends(get_con)):
    """Alerts as GeoJSON. Filters: type (forest / construction), tier, cause (forest only: fire / no
    fire detected), pattern (construction only: transient / persistent), status (comma list of
    open ticket / watchlist / closed / suppressed / none / not routed), detected date range, bbox,
    and show = the layer:type:tier combinations the map has switched on."""
    unfiltered = not any((type, tier, cause, pattern, status, date_from, date_to, bbox, show))
    if layer == "ict" and unfiltered and _scope(con, role, zone)[0] is None:
        raw, gz = _ict_payload(ICT_LAYER.stat().st_mtime if ICT_LAYER.exists() else None, _ict_hidden_now(con))
        if request is not None and "gzip" in request.headers.get("accept-encoding", ""):
            return Response(gz, media_type="application/json", headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
        return Response(raw, media_type="application/json", headers={"Vary": "Accept-Encoding"})
    return {"type": "FeatureCollection",
            "features": _alert_features(con, layer, type, tier, cause, status, date_from, date_to, bbox, pattern, show,
                                        role, zone)}


@app.get("/api/summary")
def summary(layer: str = Query("db", pattern="^(db|ict|all)$"), type: Optional[str] = None, tier: Optional[str] = None,
            cause: Optional[str] = None, pattern: Optional[str] = None, status: Optional[str] = None,
            date_from: Optional[str] = None, date_to: Optional[str] = None, bbox: Optional[str] = None,
            show: Optional[str] = None, role: str = Depends(get_role), zone: Optional[str] = Depends(get_zone),
            con=Depends(get_con)):
    """Counts and hectares for the alerts in view (the map's summary strip); same filters as /api/alerts."""
    fs = _alert_features(con, layer, type, tier, cause, status, date_from, date_to, bbox, pattern, show, role, zone)
    out = {"alerts": len(fs), "area_ha": round(sum(f["properties"]["area_ha"] or 0 for f in fs), 2),
           "by_tier": {}, "by_type": {}, "by_status": {}}
    for f in fs:
        p = f["properties"]
        for k, v in (("by_tier", p["tier"]), ("by_type", p["alert_type"]), ("by_status", p["status"])):
            out[k][v] = out[k].get(v, 0) + 1
    return out


@app.get("/api/alerts/export")
def alerts_export(fmt: str = Query("csv", pattern="^(csv|geojson|kml)$"), layer: str = Query("all", pattern="^(db|ict|all)$"),
                  type: Optional[str] = None, tier: Optional[str] = None, cause: Optional[str] = None,
                  pattern: Optional[str] = None, status: Optional[str] = None, date_from: Optional[str] = None,
                  date_to: Optional[str] = None, bbox: Optional[str] = None, show: Optional[str] = None,
                  role: str = Depends(get_role), zone: Optional[str] = Depends(get_zone), con=Depends(get_con)):
    """The alerts the map shows (same filters as /api/alerts, usually with the view's bbox) as CSV,
    GeoJSON or KML. Area-level fields only: notes are not exported."""
    feats = _alert_features(con, layer, type, tier, cause, status, date_from, date_to, bbox, pattern, show, role, zone)
    stem = f"omnisar_alerts_{date.today().isoformat()}"
    if fmt == "csv":
        rows = [{**f["properties"], "alert_id": f["id"], "layer": "ict" if str(f["id"]).startswith(ICT_PREFIX) else "db"}
                for f in feats]
        return _csv(rows, EXPORT_COLS, f"{stem}.csv")
    if fmt == "geojson":
        slim = [{"type": "Feature", "id": f["id"], "geometry": f["geometry"],
                 "properties": {k: f["properties"].get(k) for k in EXPORT_COLS if k != "alert_id"}} for f in feats]
        return Response(json.dumps({"type": "FeatureCollection", "features": slim}), media_type="application/geo+json",
                        headers={"Content-Disposition": f'attachment; filename="{stem}.geojson"'})
    styles = "".join(f'<Style id="{t}"><LineStyle><color>{c}</color><width>2</width></LineStyle>'
                     f'<PolyStyle><color>4d{c[2:]}</color></PolyStyle></Style>'
                     for t, c in (("high", "ff3434c9"), ("medium", "ff0a92d4")))
    body = "".join(_kml_placemark({**f["properties"], "alert_id": f["id"]}, f["geometry"]) for f in feats)
    kml = ('<?xml version="1.0" encoding="UTF-8"?><kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
           f"<name>OmniSAR alerts {date.today().isoformat()}</name>{styles}{body}</Document></kml>")
    return Response(kml, media_type="application/vnd.google-earth.kml+xml",
                    headers={"Content-Disposition": f'attachment; filename="{stem}.kml"'})


@app.get("/api/alerts/{alert_id}")
def alert_detail(alert_id: str, con=Depends(get_con)):
    """One alert: its fields, zones, tickets or watchlist entries, notes and name."""
    if alert_id.startswith(ICT_PREFIX):
        f = _ict_feature(alert_id)
        return {**f, "zones": [], "tickets": [], "watchlist": [], "notes": _notes(con, "alert", alert_id),
                "routing": "not routed", "promoted_note": None,
                "evidence": {"series": f"/api/alerts/{alert_id}/series", "images": f"/api/alerts/{alert_id}/images",
                             "kml": f"/api/alerts/{alert_id}/kml"}}
    r = con.execute("SELECT * FROM alerts WHERE alert_id=? OR source_id=? ORDER BY active DESC LIMIT 1",
                    (alert_id, alert_id)).fetchone()
    if r is None:
        raise HTTPException(404, f"no alert {alert_id}")
    f = _db_feature(r, _alert_status(con), _names(con, "alert"))
    f["properties"]["active"] = bool(r["active"])
    aid = r["alert_id"]
    zones = [dict(z) for z in con.execute("""SELECT z.zone_id, z.zone_type, z.name, z.owner, az.overlap_ha, z.illustrative
                                             FROM alert_zones az JOIN zones z USING (zone_id) WHERE az.alert_id=?
                                             ORDER BY az.overlap_ha DESC""", (aid,))]
    tickets = [dict(t) for t in con.execute("SELECT * FROM tickets WHERE alert_id=?", (aid,))]
    watch = [dict(w) for w in con.execute("SELECT * FROM watchlist WHERE alert_id=?", (aid,))]
    routing = "promoted" if r["promoted_at"] else "by tier" if r["active"] else "retired"
    return {**f, "zones": zones, "tickets": tickets, "watchlist": watch, "notes": _notes(con, "alert", aid),
            "routing": routing, "promoted_note": r["promoted_note"],
            "evidence": {"series": f"/api/alerts/{aid}/series", "images": f"/api/alerts/{aid}/images",
                         "kml": f"/api/alerts/{aid}/kml"}}


ICT_CHECKS = ("site", "building_share", "ndvi_before", "before_winter", "ndvi_now", "now_winter", "radar_tier")


class PromoteIn(BaseModel):
    note: Optional[str] = Field(None, max_length=db.MAX_NOTE_CHARS * 2)


@app.post("/api/alerts/{alert_id}/promote")
def alert_promote(alert_id: str, body: PromoteIn, role: str = Depends(get_role), con=Depends(get_con)):
    """The admin sends an alert to its offices as a ticket, whatever its tier. An ICT-layer alert
    enters the database (with a new, stable ID) and gets its radar and Sentinel-2 evidence."""
    import evidence
    row, origin, aid = None, None, alert_id
    if alert_id.startswith(ICT_PREFIX):
        import geopandas as gpd
        from shapely.geometry import shape
        f = _ict_feature(alert_id)
        p = f["properties"]
        g = gpd.GeoDataFrame([{**p, "alert_id": alert_id[len(ICT_PREFIX):]}], geometry=[shape(f["geometry"])], crs=4326)
        row, origin = db.alerts_from_layers(None, g)[0], "ict"
        checks = {k: p.get(k) for k in ICT_CHECKS if p.get(k) is not None}
        row["details_json"] = json.dumps({**json.loads(row["details_json"]), **checks})
        aid = row["alert_id"]
    try:
        made = db.promote(con, aid, role, body.note, row=row, origin=origin)
    except (KeyError, ValueError, PermissionError) as e:
        _fail(e)
    if origin:                                     # notes left on the ICT alert follow it
        con.execute("UPDATE notes SET target_id=? WHERE target_type='alert' AND target_id=?", (aid, alert_id))
        con.commit()
    try:
        evidence.precompute(con, only=[aid], progress=False)
    except Exception as e:                         # evidence is a nice-to-have; routing is done
        print(f"  evidence for {aid} failed: {type(e).__name__}: {e}")
    return {**alert_detail(aid, con), "made": made}


@app.delete("/api/alerts/{alert_id}/promote")
def alert_unpromote(alert_id: str, role: str = Depends(get_role), con=Depends(get_con)):
    """Take a promotion back (untouched tickets close with a system note)."""
    try:
        made = db.unpromote(con, alert_id, role)
    except (KeyError, ValueError, PermissionError) as e:
        _fail(e)
    return {**alert_detail(alert_id, con), "made": made}


def _ict_evidence_dir(alert_id):
    import hashlib
    f = _ict_feature(alert_id)
    p = f["properties"]
    key = hashlib.sha1(f"{alert_id}|{p['detected']}|{p['lat']}|{p['lon']}".encode()).hexdigest()[:10]
    return f, config.OUTPUTS_DIR / "evidence" / "ict" / f"{alert_id[len(ICT_PREFIX):]}-{key}"


@app.get("/api/alerts/{alert_id}/series")
def alert_series(alert_id: str, con=Depends(get_con)):
    """Radar time series (VV, VH): value, same-season baseline, deviation; see evidence.py."""
    import evidence
    if alert_id.startswith(ICT_PREFIX):
        from shapely.geometry import shape
        f, d = _ict_evidence_dir(alert_id)
        cache = d / "series.json"
        if not cache.exists():
            s = evidence.radar_series("ict", shape(f["geometry"]))
            d.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(s))
        s = json.loads(cache.read_text())
        return {"alert_id": alert_id, "detected": f["properties"]["detected"], **s}
    r = con.execute("SELECT alert_id, detected, window_start FROM alerts WHERE alert_id=?", (alert_id,)).fetchone()
    if r is None:
        raise HTTPException(404, f"no alert {alert_id}")
    rows = con.execute("SELECT band, series_json FROM alert_series WHERE alert_id=?", (alert_id,)).fetchall()
    if not rows:
        raise HTTPException(404, f"no radar series for {alert_id} yet: run python src/evidence.py")
    bands = {x["band"]: json.loads(x["series_json"]) for x in rows}
    first = next(iter(bands.values()))
    return {"alert_id": alert_id, "detected": r["detected"], "window_start": r["window_start"],
            **{k: first[k] for k in ("dates", "pixels", "area", "reference")},
            "bands": {b: {k: v[k] for k in ("value_db", "baseline_db", "deviation_db")} for b, v in bands.items()}}


@app.get("/api/alerts/{alert_id}/images")
def alert_images(alert_id: str, con=Depends(get_con)):
    """Sentinel-2 before / after images (false colour and index), with their winters and scenes."""
    import evidence
    if alert_id.startswith(ICT_PREFIX):
        from shapely.geometry import shape
        f, d = _ict_evidence_dir(alert_id)
        idx = d / "images.json"
        if not idx.exists():
            d.mkdir(parents=True, exist_ok=True)
            items = []
            for role, kind, year, png, m in evidence.s2_images("ict", "construction", shape(f["geometry"]),
                                                               f["properties"]["detected"]):
                (d / f"{role}_{kind}.png").write_bytes(png)
                items.append({"role": role, "kind": kind, "winter": year, **m,
                              "url": f"/api/evidence/{(d / f'{role}_{kind}.png').relative_to(config.OUTPUTS_DIR / 'evidence')}"})
            idx.write_text(json.dumps(items))
        return {"alert_id": alert_id, "images": json.loads(idx.read_text())}
    rows = con.execute("SELECT * FROM alert_images WHERE alert_id=? ORDER BY role DESC, kind", (alert_id,)).fetchall()
    if not rows and con.execute("SELECT 1 FROM alerts WHERE alert_id=?", (alert_id,)).fetchone() is None:
        raise HTTPException(404, f"no alert {alert_id}")
    return {"alert_id": alert_id, "images": [
        {"role": r["role"], "kind": r["kind"], "winter": r["winter"], **json.loads(r["meta_json"]),
         "url": f"/api/evidence/{Path(r['path']).relative_to('evidence')}"} for r in rows]}


@app.get("/api/evidence/{path:path}")
def evidence_file(path: str):
    base = (config.OUTPUTS_DIR / "evidence").resolve()
    p = (base / path).resolve()
    if base not in p.parents or not p.is_file():
        raise HTTPException(404, "no such evidence file")
    return FileResponse(p)


@app.get("/api/alerts/{alert_id}/kml", response_class=PlainTextResponse)
def alert_kml(alert_id: str, con=Depends(get_con)):
    """One alert as KML, to check historical imagery in Google Earth."""
    from xml.sax.saxutils import escape

    from shapely.geometry import shape
    f = alert_detail(alert_id, con)
    p, g = f["properties"], shape(f["geometry"])
    parts = list(g.geoms) if g.geom_type == "MultiPolygon" else [g]
    polys = "".join("<Polygon><outerBoundaryIs><LinearRing><coordinates>"
                    + " ".join(f"{x:.6f},{y:.6f},0" for x, y in q.exterior.coords)
                    + "</coordinates></LinearRing></outerBoundaryIs></Polygon>" for q in parts)
    name = f"{p.get('name') or p['alert_id']} [{p['tier']}] {p['alert_type']}, {p['area_ha']} ha"
    desc = f"Detected {p['detected']}. {p.get('place') or ''} Cause: {p.get('cause')}."
    kml = ('<?xml version="1.0" encoding="UTF-8"?><kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
           f"<name>{escape(name)}</name><Placemark><name>{escape(name)}</name><description>{escape(desc)}</description>"
           f"<MultiGeometry><Point><coordinates>{p['lon']},{p['lat']},0</coordinates></Point>{polys}</MultiGeometry>"
           "</Placemark></Document></kml>")
    fname = p["alert_id"].replace(":", "-")
    return Response(kml, media_type="application/vnd.google-earth.kml+xml",
                    headers={"Content-Disposition": f'attachment; filename="{fname}.kml"'})


@app.get("/api/search")
def search(q: str = Query(..., min_length=1), role: str = Depends(get_role), zone: Optional[str] = Depends(get_zone),
           con=Depends(get_con)):
    """Alert ID (database or run ID), ticket ID, 'lat, lon', a user-given name or an OSM place name.
    Offices find only their own alerts and tickets."""
    out = _search(q.strip(), con)
    zt, zid = _scope(con, role, zone)
    if zt:
        mine = _routed_to(con, zt, zid)
        out = [x for x in out if (x["kind"] != "alert" or x["id"] in mine)
               and (x["kind"] != "ticket" or x["alert_id"] in mine)]
    return {"q": q.strip(), "results": out}


def _search(q0, con):
    out = []
    try:
        lat, lon = (float(x) for x in q0.replace(";", ",").split(","))
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            out.append({"kind": "point", "lat": lat, "lon": lon})
    except ValueError:
        pass
    for r in con.execute("SELECT alert_id, lat, lon FROM alerts WHERE alert_id=? OR source_id=? COLLATE NOCASE "
                         "ORDER BY active DESC", (q0, q0)):
        out.append({"kind": "alert", "id": r["alert_id"], "lat": r["lat"], "lon": r["lon"]})
    for f in ict_visible(con):        # only with the prefix: run IDs repeat between the two layers
        if f["id"].lower() == q0.lower():
            out.append({"kind": "alert", "id": f["id"], "lat": f["properties"]["lat"], "lon": f["properties"]["lon"]})
    for r in con.execute("SELECT ticket_id, alert_id FROM tickets WHERE ticket_id=? COLLATE NOCASE", (q0,)):
        out.append({"kind": "ticket", "id": r["ticket_id"], "alert_id": r["alert_id"]})
    like = f"%{q0}%"
    import buildings
    bix = None
    for r in con.execute("SELECT target_type, target_id, name FROM names WHERE name LIKE ? LIMIT 20", (like,)):
        hit = {"kind": r["target_type"], "id": r["target_id"], "name": r["name"]}
        if r["target_type"] == "alert":
            a = con.execute("SELECT lat, lon FROM alerts WHERE alert_id=?", (r["target_id"],)).fetchone()
            if a:
                hit.update(lat=a["lat"], lon=a["lon"])
        elif r["target_type"] == "building":
            bix = bix or buildings.index()
            if bix and r["target_id"] in bix[3]:
                i = bix[3][r["target_id"]]
                hit.update(lat=float(bix[2][i]), lon=float(bix[1][i]))
        out.append(hit)
    for r in con.execute("SELECT site_id, name, geom_wkt FROM sites WHERE active=1 AND name LIKE ? LIMIT 20", (like,)):
        from shapely import wkt
        c = wkt.loads(r["geom_wkt"]).centroid
        out.append({"kind": "site", "id": r["site_id"], "name": r["name"], "lat": c.y, "lon": c.x})
    import places
    ix = places.index()
    if ix is not None and len(q0) >= 2:
        seen = set()
        for kind in ("place", "landmark"):
            for it in ix.items[kind][0]:
                if q0.lower() in it[2].lower() and it[2] not in seen:
                    seen.add(it[2])
                    out.append({"kind": kind, "name": it[2], "osm_type": it[1], "lat": it[4], "lon": it[3]})
                if len(seen) >= 20:
                    break
    return out


@app.get("/api/places/describe")
def place_describe(lat: float, lon: float):
    """The nearest OpenStreetMap place and landmark of a point ("G-13/1, near FAST-NUCES")."""
    import places
    return places.describe(lat, lon)


@app.get("/api/fires")
def fires(date_from: Optional[str] = None, date_to: Optional[str] = None, bbox: Optional[str] = None):
    """NASA FIRMS hotspots (park area) as GeoJSON points."""
    import pandas as pd
    p = config.REFERENCE_DIR / "firms_park.csv"
    if not p.exists():
        return {"type": "FeatureCollection", "features": []}
    f = pd.read_csv(p)
    b = _bbox(bbox)
    if date_from:
        f = f[f.acq_date >= date_from]
    if date_to:
        f = f[f.acq_date <= date_to]
    feats = []
    for r in f.itertuples():
        if _in_bbox(r.longitude, r.latitude, b):
            feats.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [r.longitude, r.latitude]},
                          "properties": {"date": r.acq_date, "time": str(r.acq_time).zfill(4), "satellite": r.satellite,
                                         "instrument": r.instrument, "confidence": str(r.confidence), "frp": r.frp,
                                         "daynight": r.daynight}})
    return {"type": "FeatureCollection", "features": feats}


@app.get("/api/zones")
def zones(zone_type: Optional[str] = None, con=Depends(get_con)):
    """Zones (illustrative, from OSM; source 'admin' = drawn by the admin) with their open-ticket counts."""
    open_ = {r["zone_id"]: r["n"] for r in con.execute(
        f"SELECT zone_id, COUNT(*) n FROM tickets WHERE status IN {OPEN_STATUSES} GROUP BY zone_id")}
    feats = []
    how = {r["zone_id"]: r["source"] for r in con.execute("SELECT zone_id, source FROM custom_zones")}
    for r in con.execute("SELECT * FROM zones ORDER BY zone_id"):
        if zone_type and r["zone_type"] != zone_type:
            continue
        feats.append({"type": "Feature", "id": r["zone_id"], "geometry": _geojson(r["geom_wkt"]),
                      "properties": {"zone_id": r["zone_id"], "zone_type": r["zone_type"], "name": r["name"],
                                     "owner": r["owner"], "illustrative": bool(r["illustrative"]), "source": r["source"],
                                     "editable": r["source"] == "admin", "added": how.get(r["zone_id"]),
                                     "open_tickets": open_.get(r["zone_id"], 0)}})
    return {"type": "FeatureCollection", "features": feats}


class ZoneIn(BaseModel):
    zone_type: str
    name: str = Field(..., max_length=db.MAX_NAME_CHARS * 2)
    owner: str = Field(..., max_length=db.MAX_NAME_CHARS * 2)
    geometry: dict


@app.post("/api/zones")
def zone_add(body: ZoneIn, role: str = Depends(get_role), con=Depends(get_con)):
    """The admin draws a zone (GeoJSON polygon in degrees); alerts in it are routed again."""
    from shapely.errors import ShapelyError
    from shapely.geometry import shape
    try:
        g = shape(body.geometry)
    except (KeyError, IndexError, AttributeError, TypeError, ValueError, ShapelyError) as e:
        raise HTTPException(400, f"geometry must be a GeoJSON polygon in degrees ({type(e).__name__}: {e})")
    try:
        zid, made = db.add_zone(con, body.zone_type, body.name, body.owner, g.wkt, role)
    except (KeyError, ValueError, PermissionError) as e:
        _fail(e)
    return {"zone_id": zid, "made": made}


@app.delete("/api/zones/{zone_id}")
def zone_remove(zone_id: str, role: str = Depends(get_role), con=Depends(get_con)):
    try:
        made = db.remove_zone(con, zone_id, role)
    except (KeyError, ValueError, PermissionError) as e:
        _fail(e)
    return {"removed": zone_id, "made": made}


class ZoneEdit(BaseModel):
    name: Optional[str] = Field(None, max_length=db.MAX_NAME_CHARS * 2)
    owner: Optional[str] = Field(None, max_length=db.MAX_NAME_CHARS * 2)


@app.patch("/api/zones/{zone_id}")
def zone_edit(zone_id: str, body: ZoneEdit, role: str = Depends(get_role), con=Depends(get_con)):
    try:
        return db.edit_zone(con, zone_id, role, body.name, body.owner)
    except (KeyError, ValueError, PermissionError) as e:
        _fail(e)


class ZoneUpload(BaseModel):
    geojson: dict
    replace: bool = False
    file_name: Optional[str] = Field(None, max_length=200)


@app.post("/api/zones/upload")
def zone_upload(body: ZoneUpload, role: str = Depends(get_role), con=Depends(get_con)):
    """Official boundaries (GeoJSON FeatureCollection in degrees; properties zone_type, name, owner).
    replace=true takes the illustrative zones of the uploaded types out of routing."""
    feats = body.geojson.get("features") if body.geojson.get("type") == "FeatureCollection" else None
    if feats is None:
        raise HTTPException(400, "expected a GeoJSON FeatureCollection")
    name = Path(body.file_name).name[:db.MAX_NAME_CHARS] if body.file_name else None
    try:
        ids, made = db.upload_zones(con, feats, role, body.replace, name)
    except (KeyError, ValueError, PermissionError) as e:
        _fail(e)
    return {"zone_ids": ids, "made": made, "replaced_zone_types": db.get_setting(con, "replaced_zone_types", [])}


class ZoneRestore(BaseModel):
    zone_types: Optional[list[str]] = None


@app.post("/api/zones/restore")
def zone_restore(body: ZoneRestore, role: str = Depends(get_role), con=Depends(get_con)):
    """Put the illustrative zones (config/zones.geojson) of these types (default: all) back into routing."""
    import geopandas as gpd
    import zones as zones_mod
    if not zones_mod.ZONES_PATH.exists():
        raise HTTPException(404, "config/zones.geojson missing: run python src/zones.py")
    try:
        made = db.restore_illustrative(con, role, gpd.read_file(zones_mod.ZONES_PATH), body.zone_types)
    except (KeyError, ValueError, PermissionError) as e:
        _fail(e)
    return {"made": made, "replaced_zone_types": db.get_setting(con, "replaced_zone_types", [])}


# ----------------------------------------------------------------------------- tickets
def _ticket_rows(con, zt=None, zid=None):
    """Tickets with their zone and alert; a zone the admin removed still names its ticket's type."""
    q = """SELECT t.*, COALESCE(z.zone_type, cz.zone_type) AS zone_type, COALESCE(z.name, cz.name) AS zone_name,
                  a.alert_type, a.tier, a.area_ha, a.place, a.lat, a.lon, a.detected, a.cause, a.source_id,
                  a.promoted_at
           FROM tickets t LEFT JOIN zones z USING (zone_id) LEFT JOIN custom_zones cz ON cz.zone_id = t.zone_id
           JOIN alerts a USING (alert_id) WHERE COALESCE(z.zone_type, cz.zone_type) IS NOT NULL"""
    args = []
    if zt:
        q, args = q + " AND COALESCE(z.zone_type, cz.zone_type)=?", args + [zt]
    if zid:
        q, args = q + " AND t.zone_id=?", args + [zid]
    rows = [dict(r) for r in con.execute(q, args)]
    today = date.today().isoformat()
    for r in rows:
        r["overdue"] = bool(r["status"] in ("pending_approval", "new") and r["due_by"] and r["due_by"] < today)
    return rows


def allowed_moves(ticket, role, rules=None):
    """Statuses this role may move the ticket to (what the action buttons show)."""
    nxt = sorted(db.TRANSITIONS[ticket["status"]])
    if ticket["status"] == "pending_approval":
        return nxt if role == "admin" else []
    return nxt if db.ROLES[role] == ticket["zone_type"] else []


@app.get("/api/tickets")
def tickets(status: Optional[str] = None, zone_type: Optional[str] = None, alert_type: Optional[str] = None,
            overdue: bool = False, sort: str = Query("due_by", pattern="^(due_by|created_at|area_ha)$"),
            format: str = Query("json", pattern="^(json|csv)$"),
            role: str = Depends(get_role), zone: Optional[str] = Depends(get_zone), con=Depends(get_con)):
    """Tickets the role can see; an office sees its zone (or all zones of its type) only.
    status 'open' = pending approval, new or acknowledged. format=csv downloads the filtered list."""
    ok = (lambda s: s in OPEN_STATUSES) if status == "open" else (lambda s: not status or s == status)
    rows = [r for r in _ticket_rows(con, *_scope(con, role, zone))
            if ok(r["status"]) and (not zone_type or r["zone_type"] == zone_type)
            and (not alert_type or r["alert_type"] == alert_type) and (not overdue or r["overdue"])]
    rows.sort(key=lambda r: (r[sort] is None, r[sort] if sort != "area_ha" else -(r[sort] or 0)))
    if format == "csv":
        cols = ("ticket_id", "alert_id", "alert_type", "tier", "cause", "detected", "area_ha", "lat", "lon", "place",
                "assigned_to", "zone_id", "zone_name", "status", "created_at", "due_by", "overdue")
        return _csv(rows, cols, f"omnisar_tickets_{date.today().isoformat()}.csv")
    return {"role": role, "tickets": rows, "counts": {"open": sum(r["status"] in OPEN_STATUSES for r in rows),
                                                      "overdue": sum(r["overdue"] for r in rows)}}


@app.get("/api/tickets/{ticket_id}")
def ticket_detail(ticket_id: str, role: str = Depends(get_role), zone: Optional[str] = Depends(get_zone),
                  con=Depends(get_con)):
    zt, zid = _scope(con, role, zone)
    t = next((r for r in _ticket_rows(con) if r["ticket_id"] == ticket_id), None)
    if t is None or (zt and t["zone_type"] != zt) or (zid and t["zone_id"] != zid):
        raise HTTPException(404, f"no ticket {ticket_id} for this office")
    events = [dict(e) for e in con.execute("SELECT * FROM ticket_events WHERE ticket_id=? ORDER BY event_id", (ticket_id,))]
    photos = [{"photo_id": r["photo_id"], "url": f"/api/photos/{r['photo_id']}", "width": r["width"],
               "height": r["height"], "role": r["role"], "created_at": r["created_at"],
               "removable": role in ("admin", r["role"])}
              for r in con.execute("SELECT * FROM ticket_photos WHERE ticket_id=? AND active=1 ORDER BY created_at",
                                   (ticket_id,))]
    return {**t, "history": events, "allowed_moves": allowed_moves(t, role), "photos": photos,
            "can_add_photo": len(photos) < db.MAX_PHOTOS_PER_TICKET and (role == "admin" or db.ROLES[role] == t["zone_type"]),
            "note_required_for": list(OUTCOMES) if _rules().get("require_note_for_outcomes") else [],
            "counts_toward_precision": ["inspected_confirmed", "inspected_false"]}


class Move(BaseModel):
    to_status: str
    note: Optional[str] = Field(None, max_length=db.MAX_NOTE_CHARS)


@app.post("/api/tickets/{ticket_id}/move")
def ticket_move(ticket_id: str, body: Move, role: str = Depends(get_role), zone: Optional[str] = Depends(get_zone),
                con=Depends(get_con)):
    """Status change with an optional note; refuses moves the role or the lifecycle does not allow."""
    t = ticket_detail(ticket_id, role, zone, con)
    if body.to_status not in t["allowed_moves"]:
        raise HTTPException(403, f"role {role} cannot move {ticket_id} from {t['status']} to {body.to_status}")
    note = None
    if body.note:
        try:
            note = db.clean_text(body.note, db.MAX_NOTE_CHARS, "note")
        except ValueError as e:
            _fail(e)
    if body.to_status in t["note_required_for"] and not note:
        raise HTTPException(400, f"a note is required for {body.to_status}")
    try:
        db.move_ticket(con, ticket_id, body.to_status, f"[{role}] {note}" if note else f"[{role}]")
    except (KeyError, ValueError) as e:
        _fail(e)
    return ticket_detail(ticket_id, role, zone, con)


@app.get("/api/watchlist")
def watchlist(role: str = Depends(get_role), zone: Optional[str] = Depends(get_zone), con=Depends(get_con)):
    """Medium-tier alerts per zone (one row per alert AND zone)."""
    zt, zid = _scope(con, role, zone)
    q = """SELECT w.*, z.zone_type, z.name AS zone_name, a.alert_type, a.tier, a.area_ha, a.detected, a.place, a.cause,
                  a.lat, a.lon, a.source_id
           FROM watchlist w JOIN zones z USING (zone_id) JOIN alerts a USING (alert_id) WHERE 1=1"""
    args = []
    if zt:
        q, args = q + " AND z.zone_type=?", args + [zt]
    if zid:
        q, args = q + " AND w.zone_id=?", args + [zid]
    rows = [dict(r) for r in con.execute(q + " ORDER BY w.added_at", args)]
    return {"role": role, "entries": rows, "alerts": len({r["alert_id"] for r in rows}),
            "note": "entries are per alert and zone: an alert crossing two zones appears twice"}


SYSTEM_NOTES = set(db.SYSTEM_CLOSE_NOTES) | {db.REOPENED_NOTE, "opened by OmniSAR routing"}


@app.get("/api/feedback")
def feedback(limit: int = Query(200, ge=1, le=2000), role: str = Depends(get_role), con=Depends(get_con)):
    """What the offices did with their tickets (admin): their moves and notes, newest first, and
    per office: open, overdue, acknowledged, inspected (confirmed / false alarm), not actionable,
    and the median days from opening to acknowledgement."""
    from statistics import median
    if role != "admin":
        raise HTTPException(403, "only the admin reads the offices' feedback")
    rows = _ticket_rows(con)
    by_id = {r["ticket_id"]: r for r in rows}
    events = []
    for e in con.execute("SELECT * FROM ticket_events WHERE from_status IS NOT NULL ORDER BY event_id DESC"):
        if e["note"] in SYSTEM_NOTES or e["ticket_id"] not in by_id:
            continue
        t = by_id[e["ticket_id"]]
        events.append({**dict(e), **{k: t[k] for k in ("alert_id", "assigned_to", "zone_id", "zone_type", "zone_name",
                                                         "alert_type", "tier", "place")}})
    offices = {}
    for r in rows:
        o = offices.setdefault(r["zone_id"], {"zone_id": r["zone_id"], "zone_type": r["zone_type"], "office": r["assigned_to"],
                                              "zone_name": r["zone_name"], "tickets": 0, "open": 0, "overdue": 0,
                                              "acknowledged": 0, "inspected_confirmed": 0, "inspected_false": 0,
                                              "not_actionable": 0, "_ack_days": []})
        o["tickets"] += 1
        o["open"] += r["status"] in OPEN_STATUSES
        o["overdue"] += r["overdue"]
    for e in events:
        o = offices[e["zone_id"]]
        if e["to_status"] in ("acknowledged", "inspected_confirmed", "inspected_false", "not_actionable"):
            o[e["to_status"]] += 1
        if e["to_status"] == "acknowledged":
            created = by_id[e["ticket_id"]]["created_at"]
            o["_ack_days"].append((date.fromisoformat(e["at"][:10]) - date.fromisoformat(created[:10])).days)
    out = []
    for o in offices.values():
        days = o.pop("_ack_days")
        o["median_days_to_acknowledge"] = median(days) if days else None
        out.append(o)
    out.sort(key=lambda o: (-o["overdue"], -o["open"], o["office"]))
    return {"events": events[:limit], "events_total": len(events), "offices": out}


@app.get("/api/precision")
def precision(con=Depends(get_con)):
    p = db.precision(con)
    return {"by_type_tier": p, "message": None if p else "no inspections recorded yet"}


@app.get("/api/rules")
def rules(con=Depends(get_con)):
    """config/rules.json with the settings changed in the viewer (approval gate, replaced zone types)."""
    return db.effective_rules(con, _rules())


class GateIn(BaseModel):
    on: bool


@app.put("/api/settings/approval")
def set_approval(body: GateIn, role: str = Depends(get_role), con=Depends(get_con)):
    """The approval gate: when on, new tickets wait as 'pending approval' until the admin sends them.
    Tickets already waiting stay waiting when it is switched off (the admin sends them)."""
    try:
        db.set_setting(con, "require_admin_approval", body.on, role)
    except (ValueError, PermissionError) as e:
        _fail(e)
    return db.effective_rules(con, _rules())


# ----------------------------------------------------------------------------- reports
@app.get("/api/reports")
def reports():
    import report
    out = []
    for p in sorted(report.REPORT_DIR.glob("report_*.json"), reverse=True):
        d = json.loads(p.read_text())
        out.append({"as_of": d.get("as_of"), "days": d.get("days"), "text_source": d.get("text_source"),
                    "json": f"/api/reports/{d.get('as_of')}?format=json", "markdown": f"/api/reports/{d.get('as_of')}"})
    return {"reports": out}


@app.get("/api/reports/{as_of}")
def report_get(as_of: str, format: str = Query("md", pattern="^(md|json)$")):
    import report
    p = report.REPORT_DIR / f"report_{as_of}.{'json' if format == 'json' else 'md'}"
    if not p.exists():
        raise HTTPException(404, f"no report for {as_of}")
    if format == "json":
        return json.loads(p.read_text())
    return PlainTextResponse(p.read_text(), media_type="text/markdown")


class ReportRequest(BaseModel):
    days: int = Field(30, ge=1, le=365)
    use_llm: bool = True


@app.post("/api/reports")
def report_make(body: ReportRequest, role: str = Depends(get_role), con=Depends(get_con)):
    """Generate a report (admin): numbers from the database; LLM text only if every number and
    checklist item checks out, else the template."""
    import report
    if role != "admin":
        raise HTTPException(403, "only the admin generates reports")
    d = report.build_report_data(con, date.today(), body.days)
    stem, source = report.write_report(d, use_llm=body.use_llm)
    return {"as_of": d["as_of"], "text_source": source, "markdown": f"/api/reports/{d['as_of']}"}


# ----------------------------------------------------------------------------- buildings, notes, names, sites
def _building_or_404(bid):
    import buildings
    b = buildings.by_id(bid)
    if b is None:
        raise HTTPException(404, f"no building {bid}")
    return b


def _building_feature(b, con=None):
    p = {"building_id": b.building_id, "area_m2": float(b.area_m2), "lat": float(b.lat), "lon": float(b.lon)}
    if con is not None:
        n = con.execute("SELECT name FROM names WHERE target_type='building' AND target_id=?", (b.building_id,)).fetchone()
        p["name"] = n["name"] if n else None
    return {"type": "Feature", "id": b.building_id, "geometry": _mapping(b.geometry), "properties": p}


@app.get("/api/buildings")
def buildings_view(bbox: str, con=Depends(get_con)):
    """Footprints in a view of up to about 5 x 5 km (Microsoft, release 2026-02-03), with stable IDs."""
    import buildings
    b = _bbox(bbox)
    try:
        g = buildings.in_bbox(*b)
    except ValueError as e:
        _fail(e)
    names = _names(con, "building")
    feats = [_building_feature(r) for r in g.itertuples()]
    for f in feats:
        f["properties"]["name"] = names.get(f["id"])
    return {"type": "FeatureCollection", "features": feats, "source": buildings.RELEASE}


@app.get("/api/buildings/at")
def building_at(lat: float, lon: float, con=Depends(get_con)):
    """The footprint under a clicked point (null if none)."""
    import buildings
    b = buildings.at_point(lon, lat)
    return None if b is None else _building_feature(b, con)


@app.get("/api/buildings/{building_id}")
def building_detail(building_id: str, con=Depends(get_con)):
    """A building: outline, place, the alerts touching it (both layers), notes, name."""
    from shapely import wkt
    from shapely.geometry import shape

    import places
    b = _building_or_404(building_id)
    f = _building_feature(b, con)
    g = b.geometry
    hits = []
    for r in con.execute("SELECT alert_id, alert_type, tier, detected, geom_wkt FROM alerts WHERE active=1"):
        if wkt.loads(r["geom_wkt"]).intersects(g):
            hits.append({"alert_id": r["alert_id"], "alert_type": r["alert_type"], "tier": r["tier"],
                         "detected": r["detected"], "layer": "db"})
    for a in ict_visible(con):
        p = a["properties"]
        if abs(p["lat"] - f["properties"]["lat"]) < 0.01 and abs(p["lon"] - f["properties"]["lon"]) < 0.01 \
                and shape(a["geometry"]).intersects(g):
            hits.append({"alert_id": a["id"], "alert_type": "construction", "tier": p["tier"], "detected": p["detected"],
                         "layer": "ict"})
    return {**f, "place": places.describe(f["properties"]["lat"], f["properties"]["lon"]), "alerts": hits,
            "notes": _notes(con, "building", building_id),
            "caveat": "Footprints come from imagery older than most alerts: a new building may be missing"}


def _notes(con, target_type=None, target_id=None, include_removed=False):
    q, args = "SELECT * FROM notes WHERE 1=1", []
    if target_type:
        q, args = q + " AND target_type=?", args + [target_type]
    if target_id:
        q, args = q + " AND target_id=?", args + [target_id]
    if not include_removed:
        q += " AND active=1"
    out = []
    for r in con.execute(q + " ORDER BY created_at", args):
        d = dict(r)
        d["geometry"] = _geojson(d.pop("geom_wkt"))
        out.append(d)
    return out


@app.get("/api/notes")
def notes(target_type: Optional[str] = None, target_id: Optional[str] = None, bbox: Optional[str] = None,
          include_removed: bool = False, con=Depends(get_con)):
    from shapely.geometry import box, shape
    rows = _notes(con, target_type, target_id, include_removed)
    b = _bbox(bbox)
    if b:
        bx = box(*b)
        rows = [n for n in rows if shape(n["geometry"]).intersects(bx)]
    return {"notes": rows, "categories": list(db.NOTE_CATEGORIES)}


class NoteIn(BaseModel):
    target_type: str
    target_id: str
    category: str
    text: str = Field(..., max_length=db.MAX_NOTE_CHARS * 2)


@app.post("/api/notes")
def note_add(body: NoteIn, role: str = Depends(get_role), con=Depends(get_con)):
    """A note on an alert (database or ict:...), a building or a site."""
    from shapely.geometry import shape
    geom = None
    if body.target_type == "building":
        geom = _building_or_404(body.target_id).geometry.wkt
    elif body.target_type == "alert" and body.target_id.startswith(ICT_PREFIX):
        geom = shape(_ict_feature(body.target_id)["geometry"]).wkt
    try:
        nid = db.add_note(con, body.target_type, body.target_id, body.category, body.text, role, geom)
    except (KeyError, ValueError, PermissionError) as e:
        _fail(e)
    return next(n for n in _notes(con) if n["note_id"] == nid)


@app.delete("/api/notes/{note_id}")
def note_remove(note_id: str, role: str = Depends(get_role), con=Depends(get_con)):
    try:
        db.remove_note(con, note_id, role)
    except (KeyError, ValueError, PermissionError) as e:
        _fail(e)
    return {"removed": note_id}


class NameIn(BaseModel):
    name: str = Field(..., max_length=db.MAX_NAME_CHARS * 2)


@app.put("/api/names/{target_type}/{target_id}")
def name_set(target_type: str, target_id: str, body: NameIn, role: str = Depends(get_role), con=Depends(get_con)):
    """Your own name for an alert, a building or a site (shown instead of its ID)."""
    if target_id.startswith(ICT_PREFIX):
        raise HTTPException(400, "ICT-layer alerts have run-local IDs; name the building or make a site instead")
    if target_type == "building":
        _building_or_404(target_id)
    try:
        db.set_name(con, target_type, target_id, body.name, role)
    except (KeyError, ValueError, PermissionError) as e:
        _fail(e)
    return {"target_type": target_type, "target_id": target_id, "name": db.clean_text(body.name, db.MAX_NAME_CHARS, "name")}


@app.delete("/api/names/{target_type}/{target_id}")
def name_clear(target_type: str, target_id: str, role: str = Depends(get_role), con=Depends(get_con)):
    try:
        db.set_name(con, target_type, target_id, None, role)
    except (KeyError, ValueError, PermissionError) as e:
        _fail(e)
    return {"cleared": f"{target_type}/{target_id}"}


class SiteIn(BaseModel):
    name: str = Field(..., max_length=db.MAX_NAME_CHARS * 2)
    geometry: dict


@app.post("/api/sites")
def site_add(body: SiteIn, role: str = Depends(get_role), con=Depends(get_con)):
    """A place of your own (GeoJSON point or polygon in degrees) with a name."""
    from shapely.errors import ShapelyError
    from shapely.geometry import shape

    import places
    try:
        g = shape(body.geometry)
    except (KeyError, IndexError, AttributeError, TypeError, ValueError, ShapelyError) as e:
        raise HTTPException(400, f"geometry must be a GeoJSON point or polygon in degrees ({type(e).__name__}: {e})")
    if g.is_empty or g.geom_type not in ("Point", "Polygon", "MultiPolygon"):
        raise HTTPException(400, "geometry must be a GeoJSON point or polygon in degrees")
    c = g.centroid
    try:
        sid = db.add_site(con, body.name, g.wkt, role, places.describe(c.y, c.x)["label"])
    except (ValueError, PermissionError) as e:
        _fail(e)
    return next(s for s in sites(con)["features"] if s["id"] == sid)


@app.get("/api/sites")
def sites(con=Depends(get_con)):
    return {"type": "FeatureCollection", "features": [
        {"type": "Feature", "id": r["site_id"], "geometry": _geojson(r["geom_wkt"]),
         "properties": {k: r[k] for k in ("site_id", "name", "place", "role", "created_at")}}
        for r in con.execute("SELECT * FROM sites WHERE active=1 ORDER BY created_at")]}


# ----------------------------------------------------------------------------- method and limits
FIGURES = {"forest_event": "event_hansen2025_timeseries.png",
           "hansen_signal": "hansen_loss_radar_signal.png", "forest_map": "forest_alerts_map.png",
           "ict_map": "urban_alerts_ict_map.png"}


def _json_file(name):
    p = config.OUTPUTS_DIR / name
    return json.loads(p.read_text()) if p.exists() else None


@app.get("/api/method")
def method(con=Depends(get_con)):
    """What the Method page quotes, read from the output files (never typed into the page)."""
    import pandas as pd
    v = _json_file("validation_hansen.json")
    fa = _json_file("forest_alerts_summary.json")
    ict = _json_file("urban_alerts_ict_checked_summary.json")
    sensors = None
    p = config.OUTPUTS_DIR / "s2_vs_radar.csv"
    if p.exists():
        sensors = json.loads(pd.read_csv(p).to_json(orient="records"))
    smallest = None
    if fa and v:
        px_ha = abs(v["pixel_size_m"][0] * v["pixel_size_m"][1]) / 10_000
        smallest = {"pixels": fa["settings"]["S2_MIN_PATCH_PX"], "area_ha": round(fa["settings"]["S2_MIN_PATCH_PX"] * px_ha, 2)}
    p = db.precision(con)
    promoted = con.execute("SELECT COUNT(*) FROM alerts WHERE active=1 AND alert_type='construction' "
                           "AND promoted_at IS NOT NULL").fetchone()[0]
    return {"validation_hansen": v, "forest_alerts": fa, "urban_ict": ict, "construction_promoted": promoted,
            "sensors": sensors,
            "smallest_forest_alert": smallest, "precision": p or None,
            "precision_message": None if p else "no inspections recorded yet", "credits": CREDITS,
            "figures": {k: f"/api/figures/{k}" for k, f in FIGURES.items() if (config.OUTPUTS_DIR / f).exists()}}


@app.get("/api/figures/{name}")
def figure(name: str):
    if name not in FIGURES or not (config.OUTPUTS_DIR / FIGURES[name]).exists():
        raise HTTPException(404, f"no figure {name}")
    return FileResponse(config.OUTPUTS_DIR / FIGURES[name])


# ----------------------------------------------------------------------------- imagery layers
@app.get("/api/imagery")
def imagery_catalogue():
    """Dates and kinds per area and sensor; images at /api/imagery/{area}/{sensor}/{date}?kind=..."""
    import imagery
    return imagery.catalogue()


@app.get("/api/imagery/{area}/{sensor}/{day}")
def imagery_image(area: str, sensor: str, day: str, kind: Optional[str] = None):
    """One date as a WebP image in Web Mercator; its box is in the X-Bounds header
    ([[south, west], [north, east]])."""
    import imagery
    kind = kind or ("VV" if sensor == "s1" else "false_colour")
    try:
        data, bounds = imagery.get(area, sensor, day, kind)
    except KeyError as e:
        _fail(e)
    except ValueError as e:
        _fail(e)
    return Response(data, media_type="image/webp", headers={"X-Bounds": json.dumps(bounds),
                                                            "Access-Control-Expose-Headers": "X-Bounds",
                                                            "Cache-Control": "max-age=86400"})


@app.get("/api/imagery/{area}/{sensor}/{day}/bounds")
def imagery_bounds(area: str, sensor: str, day: str, kind: Optional[str] = None):
    import imagery
    kind = kind or ("VV" if sensor == "s1" else "false_colour")
    try:
        return {"bounds": imagery.get(area, sensor, day, kind)[1]}
    except (KeyError, ValueError) as e:
        _fail(e)


# ----------------------------------------------------------------------------- downloads
def _csv(rows, cols, filename):
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for r in rows:
        w.writerow(["" if r.get(k) is None else r.get(k) for k in cols])
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def _kml_placemark(p, geom):
    from xml.sax.saxutils import escape

    from shapely.geometry import shape
    g = shape(geom)
    parts = list(g.geoms) if g.geom_type == "MultiPolygon" else [g]
    polys = "".join("<Polygon><outerBoundaryIs><LinearRing><coordinates>"
                    + " ".join(f"{x:.6f},{y:.6f},0" for x, y in q.exterior.coords)
                    + "</coordinates></LinearRing></outerBoundaryIs></Polygon>" for q in parts)
    name = f"{p.get('name') or p['alert_id']} [{p['tier']}] {p['alert_type']}, {p['area_ha']} ha"
    desc = f"Detected {p['detected']}. {p.get('place') or ''} Cause: {p.get('cause')}. Status: {p.get('status')}."
    style = f"#{p['tier']}"
    return (f"<Placemark><name>{escape(name)}</name><description>{escape(desc)}</description><styleUrl>{style}</styleUrl>"
            f"<MultiGeometry><Point><coordinates>{p['lon']},{p['lat']},0</coordinates></Point>{polys}</MultiGeometry>"
            "</Placemark>")


EXPORT_COLS = ("alert_id", "layer", "alert_type", "tier", "cause", "detected", "area_ha", "lat", "lon", "place", "status")


# ----------------------------------------------------------------------------- inspection photos
PHOTOS_DIR = config.DATA_DIR / "photos"       # configure() moves it next to a database copy
PHOTO_MAX_SIDE = 1600
PHOTO_MAX_UPLOAD = 8 * 1024 * 1024            # bytes of the decoded upload


class PhotoIn(BaseModel):
    data: str = Field(..., max_length=PHOTO_MAX_UPLOAD * 4 // 3 + 100)     # data URL or bare base64


@app.post("/api/tickets/{ticket_id}/photos")
def photo_add(ticket_id: str, body: PhotoIn, role: str = Depends(get_role), zone: Optional[str] = Depends(get_zone),
              con=Depends(get_con)):
    """A site photo for a ticket (its office or the admin). The image is decoded and saved again as
    JPEG of at most 1,600 px: camera metadata, GPS included, does not survive."""
    import base64
    import binascii
    import io

    from PIL import Image, ImageOps, UnidentifiedImageError
    t = ticket_detail(ticket_id, role, zone, con)
    if not t["can_add_photo"]:
        raise HTTPException(403 if len(t["photos"]) < db.MAX_PHOTOS_PER_TICKET else 400,
                            f"at most {db.MAX_PHOTOS_PER_TICKET} photos per ticket" if len(t["photos"]) >= db.MAX_PHOTOS_PER_TICKET
                            else "only the ticket's office or the admin adds photos")
    raw = body.data.split(",", 1)[1] if body.data.startswith("data:") else body.data
    try:
        blob = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(400, "photo must be base64")
    if len(blob) > PHOTO_MAX_UPLOAD:
        raise HTTPException(400, "photo larger than 8 MB")
    try:
        im = Image.open(io.BytesIO(blob))
        if im.format not in ("JPEG", "PNG", "WEBP"):
            raise HTTPException(400, "photo must be JPEG, PNG or WebP")
        im = ImageOps.exif_transpose(im).convert("RGB")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise HTTPException(400, "not a readable image")
    im.thumbnail((PHOTO_MAX_SIDE, PHOTO_MAX_SIDE))
    out = io.BytesIO()
    im.save(out, format="JPEG", quality=82, optimize=True)          # no exif= argument: no metadata
    data = out.getvalue()
    PHOTOS_DIR.mkdir(parents=True, exist_ok=True)
    import hashlib
    fname = f"{ticket_id}_{hashlib.sha1(data).hexdigest()[:12]}.jpg"
    try:
        pid = db.add_photo(con, ticket_id, role, fname, im.width, im.height, len(data))
    except (KeyError, ValueError) as e:
        _fail(e)
    (PHOTOS_DIR / fname).write_bytes(data)
    return ticket_detail(ticket_id, role, zone, con)


def _photo_row(con, photo_id, role, zone):
    r = con.execute("SELECT * FROM ticket_photos WHERE photo_id=? AND active=1", (photo_id,)).fetchone()
    if r is None:
        raise HTTPException(404, f"no photo {photo_id}")
    ticket_detail(r["ticket_id"], role, zone, con)          # 404 unless the role can see the ticket
    return r


@app.get("/api/photos/{photo_id}")
def photo_get(photo_id: str, role: str = Depends(get_role), zone: Optional[str] = Depends(get_zone),
              con=Depends(get_con)):
    r = _photo_row(con, photo_id, role, zone)
    p = (PHOTOS_DIR / r["file"]).resolve()
    if PHOTOS_DIR.resolve() not in p.parents or not p.is_file():
        raise HTTPException(404, "photo file missing")
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


@app.delete("/api/photos/{photo_id}")
def photo_remove(photo_id: str, role: str = Depends(get_role), zone: Optional[str] = Depends(get_zone),
                 con=Depends(get_con)):
    r = _photo_row(con, photo_id, role, zone)
    try:
        f = db.remove_photo(con, photo_id, role)
    except (KeyError, PermissionError) as e:
        _fail(e)
    if not con.execute("SELECT 1 FROM ticket_photos WHERE file=? AND active=1", (f,)).fetchone():
        (PHOTOS_DIR / f).unlink(missing_ok=True)
    return ticket_detail(r["ticket_id"], role, zone, con)


# ----------------------------------------------------------------------------- Hansen reference layer (admin)
@app.get("/api/hansen/{area}")
def hansen_image(area: str, role: str = Depends(get_role)):
    """Hansen Global Forest Change loss as a WebP overlay (validation reference, admin only):
    dark = loss since 2022 (the Sentinel record), light = earlier. Box in X-Bounds, years in X-Meta."""
    import imagery
    if role != "admin":
        raise HTTPException(403, "the Hansen reference layer is for the admin")
    try:
        data, bounds, meta = imagery.get_hansen(area)
    except KeyError as e:
        _fail(e)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    return Response(data, media_type="image/webp",
                    headers={"X-Bounds": json.dumps(bounds), "X-Meta": json.dumps({k: meta[k] for k in ("recent_from", "years")}),
                             "Access-Control-Expose-Headers": "X-Bounds, X-Meta", "Cache-Control": "max-age=86400"})


# ----------------------------------------------------------------------------- the viewer page
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
if WEB_DIR.exists():
    from fastapi.staticfiles import StaticFiles

    class _Revalidated(StaticFiles):
        """The viewer's files are asked for again on every load (a 304 when unchanged): without this
        a browser kept an old index.html next to a new app.js after an update, and the page broke."""
        def file_response(self, *args, **kwargs):
            r = super().file_response(*args, **kwargs)
            r.headers["Cache-Control"] = "no-cache"
            return r

    app.mount("/", _Revalidated(directory=WEB_DIR, html=True), name="web")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--db", help="another database file (a copy, for testing or a demo run); default data/omnisar.db")
    ap.add_argument("--reports", help="folder for generated reports; default outputs/reports, or <db folder>/reports "
                                      "with --db, so a copy's reports never mix with the real ones")
    a = ap.parse_args(argv)
    configure(a.db, a.reports)
    import uvicorn
    uvicorn.run(app, host=a.host, port=a.port)


def configure(db_path=None, reports_dir=None):
    """Point the API at another database (and its own report folder)."""
    import report
    global DB_PATH, PHOTOS_DIR
    if db_path:
        DB_PATH = db_path
        report.REPORT_DIR = Path(reports_dir) if reports_dir else Path(db_path).resolve().parent / "reports"
        PHOTOS_DIR = Path(db_path).resolve().parent / "photos"        # a copy's photos stay with the copy
    elif reports_dir:
        report.REPORT_DIR = Path(reports_dir)


if __name__ == "__main__":
    main()
