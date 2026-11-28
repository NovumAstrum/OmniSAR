"""
OmniSAR governance store: zones, alerts, routing, tickets, watchlist, feedback.

SQLite for the prototype (data/omnisar.db); the schema is plain SQL with WKT geometry so it
moves to PostgreSQL/PostGIS (Huawei Cloud RDS) without redesign: spatial joins are done in
Python with shapely here, ST_Intersects there.

Flow (master doc 5.3 / 6.6):
  alert layers (forest_alerts.geojson, urban_alerts.geojson)
    -> alerts table (stable IDs: re-running detection never duplicates)
    -> alert_zones (which zones each alert falls in, with overlap ha)
    -> rules (config/rules.json): high tier -> ticket per owning zone, medium -> watchlist
    -> ticket lifecycle with history; inspections feed precision metrics.

Re-runs: a re-run can move an outline by a few metres (one more scene, a trip one revisit later),
which changes the coordinate hash in the ID. So a new alert first takes the ID of an ACTIVE alert
it continues: same type, same winter pair (forest) or detected within MATCH_DAYS (construction),
and at least MIN_SHARED of the smaller outline in common. Its tickets and history carry on.
An alert that a newer detection run no longer produces is RETIRED (active=0, kept for
history): it leaves the watchlist, and its tickets that no office has touched yet ('new',
'pending_approval') close as 'not_actionable' with a system note saying why (not an inspection,
so precision is unaffected). Tickets an office already acknowledged or inspected stay as they are.
The same goes for an alert a re-run lowers from high to medium: its untouched tickets close with
DOWNGRADED_NOTE and it joins the watchlist; one raised to high leaves the watchlist. A ticket the
system closed that way reopens (REOPENED_NOTE) if a later run has its alert at high tier again;
tickets an office closed never reopen.
zones and alert_zones are rebuilt from the current files on every sync, so nothing routes to
a zone that has left config/zones.geojson.

Statuses: pending_approval -> new -> acknowledged -> inspected_confirmed | inspected_false |
not_actionable -> resolved. Invalid moves are refused.

Notes, names and sites (2026-11-28; the viewer's click-to-annotate): anyone can name an alert,
a building or a site of their own and leave a note on it (a category plus one short line). A
"known bright object" note (admin only: it changes routing) suppresses every construction alert
under it: no ticket, no watchlist, untouched tickets close with SUPPRESSED_NOTE, and they reopen if
the note is removed. Each alert also carries a place label from OpenStreetMap (places.py).

Area-level only: tickets name an office and a place, never a person or parcel owner. Notes and
names are checked for phone and CNIC numbers and kept short, and they record a role, not a person.

CLI:
  python src/omnisar_db.py sync                      # load zones + alerts, route, open tickets
  python src/omnisar_db.py tickets [--status new]    # list tickets
  python src/omnisar_db.py move T-... acknowledged --note "patrol scheduled"
"""
import argparse
import hashlib
import secrets
import json
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402

DB_PATH = config.DATA_DIR / "omnisar.db"
RULES_PATH = config.CONFIG_DIR / "rules.json"
METRIC_CRS = "EPSG:32643"

TRANSITIONS = {
    "pending_approval": {"new", "not_actionable"},
    "new": {"acknowledged", "not_actionable"},
    "acknowledged": {"inspected_confirmed", "inspected_false", "not_actionable"},
    "inspected_confirmed": {"resolved"},
    "inspected_false": {"resolved"},
    "not_actionable": {"resolved"},
    "resolved": set(),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS zones (
  zone_id TEXT PRIMARY KEY, zone_type TEXT NOT NULL, name TEXT NOT NULL, owner TEXT NOT NULL,
  illustrative INTEGER NOT NULL, source TEXT, geom_wkt TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS alerts (
  alert_id TEXT PRIMARY KEY, source_id TEXT, alert_type TEXT NOT NULL, period TEXT,
  window_start TEXT, detected TEXT NOT NULL, tier TEXT NOT NULL, cause TEXT, area_ha REAL,
  lat REAL, lon REAL, sources TEXT, details_json TEXT, geom_wkt TEXT NOT NULL, loaded_at TEXT,
  active INTEGER NOT NULL DEFAULT 1, retired_at TEXT);
CREATE TABLE IF NOT EXISTS alert_zones (
  alert_id TEXT, zone_id TEXT, overlap_ha REAL, PRIMARY KEY (alert_id, zone_id));
CREATE TABLE IF NOT EXISTS tickets (
  ticket_id TEXT PRIMARY KEY, alert_id TEXT NOT NULL, zone_id TEXT NOT NULL, assigned_to TEXT NOT NULL,
  status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, due_by TEXT, notes TEXT,
  UNIQUE (alert_id, zone_id));
CREATE TABLE IF NOT EXISTS ticket_events (
  event_id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id TEXT NOT NULL, at TEXT NOT NULL,
  from_status TEXT, to_status TEXT NOT NULL, note TEXT);
CREATE TABLE IF NOT EXISTS watchlist (
  alert_id TEXT, zone_id TEXT, owner TEXT, added_at TEXT, PRIMARY KEY (alert_id, zone_id));
CREATE TABLE IF NOT EXISTS sites (
  site_id TEXT PRIMARY KEY, name TEXT NOT NULL, geom_wkt TEXT NOT NULL, place TEXT, role TEXT NOT NULL,
  created_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS names (
  target_type TEXT NOT NULL, target_id TEXT NOT NULL, name TEXT NOT NULL, role TEXT NOT NULL,
  updated_at TEXT NOT NULL, PRIMARY KEY (target_type, target_id));
CREATE TABLE IF NOT EXISTS notes (
  note_id TEXT PRIMARY KEY, target_type TEXT NOT NULL, target_id TEXT NOT NULL, category TEXT NOT NULL,
  text TEXT NOT NULL, geom_wkt TEXT NOT NULL, role TEXT NOT NULL, created_at TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1, removed_at TEXT);
CREATE TABLE IF NOT EXISTS alert_series (
  alert_id TEXT NOT NULL, band TEXT NOT NULL, series_json TEXT NOT NULL, made_at TEXT NOT NULL,
  PRIMARY KEY (alert_id, band));
CREATE TABLE IF NOT EXISTS alert_images (
  alert_id TEXT NOT NULL, role TEXT NOT NULL, kind TEXT NOT NULL, winter INTEGER, path TEXT NOT NULL,
  meta_json TEXT NOT NULL, made_at TEXT NOT NULL, PRIMARY KEY (alert_id, role, kind));
CREATE TABLE IF NOT EXISTS custom_zones (
  zone_id TEXT PRIMARY KEY, zone_type TEXT NOT NULL, name TEXT NOT NULL, owner TEXT NOT NULL,
  geom_wkt TEXT NOT NULL, created_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, removed_at TEXT);
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY, value_json TEXT NOT NULL, role TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ticket_photos (
  photo_id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL, file TEXT NOT NULL, width INTEGER, height INTEGER,
  bytes INTEGER, role TEXT NOT NULL, created_at TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, removed_at TEXT);
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


WITHDRAWN_NOTE = ("withdrawn by OmniSAR: the latest detection run no longer produces this alert "
                  "(system action, not an inspection)")
DOWNGRADED_NOTE = ("withdrawn by OmniSAR: the latest detection run lowered this alert to medium, so it "
                   "moved to the watchlist (system action, not an inspection)")
REOPENED_NOTE = ("reopened by OmniSAR: the reason OmniSAR withdrew it no longer applies, e.g. the alert "
                 "is at high tier again (system action)")
SUPPRESSED_NOTE = ("withdrawn by OmniSAR: the admin marked this spot as a known bright object, so its "
                   "construction alerts open no tickets (system action, not an inspection)")
NOT_PROMOTED_NOTE = ("withdrawn by OmniSAR: construction alerts open tickets only once the admin promotes "
                     "them (system action, not an inspection)")
UNPROMOTED_NOTE = ("withdrawn by OmniSAR: the admin took back the promotion of this alert "
                   "(system action, not an inspection)")
REROUTED_NOTE = ("withdrawn by OmniSAR: the zones changed and this alert now belongs to another zone "
                 "of this office type (system action, not an inspection)")
SYSTEM_CLOSE_NOTES = (WITHDRAWN_NOTE, DOWNGRADED_NOTE, SUPPRESSED_NOTE, NOT_PROMOTED_NOTE, UNPROMOTED_NOTE,
                      REROUTED_NOTE)
# demo roles: the admin sees everything and changes routing; an office role sees its zone type
# (or one zone of it, see the API's X-Zone header). "analyst" is the admin's old name.
ROLES = {"admin": None, "forest_beat": "forest_beat", "cda_control": "cda_control", "police_area": "police_area"}
ROLE_ALIASES = {"analyst": "admin"}
ZONE_TYPES = ("forest_beat", "cda_control", "police_area")
ADMIN_ZONE_PREFIX = "Z-A"          # zones the admin draws: Z-A01, Z-A02, ...
NOTE_CATEGORIES = ("observation", "site visit", "authorised works", "existing building", "known bright object", "other")
TARGET_TYPES = ("alert", "building", "site")
MAX_NOTE_CHARS, MAX_NAME_CHARS = 200, 60
BRIGHT_OBJECT_BUFFER_M = 20      # a point note covers this radius
# personal identifiers that have no place in an area-level note: a run of >= 10 digits (phone
# numbers, 13-digit CNIC), once ISO dates and decimal coordinates (33.65639 73.01743) are taken out
DIGIT_RUN_RE = re.compile(r"\+?\d[\d\s().-]*\d")
ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
COORD_RE = re.compile(r"(?<![\d.])-?\d{1,3}\.\d{3,}(?![\d.])")


def looks_personal(text):
    t = COORD_RE.sub(" ", ISO_DATE_RE.sub(" ", text))
    return any(sum(ch.isdigit() for ch in m.group()) >= 10 for m in DIGIT_RUN_RE.finditer(t))


MIN_SHARED = 0.5        # share of the smaller outline two runs' alerts must have in common
MATCH_DAYS = 36         # construction: detection dates up to 3 revisits apart are the same event


def connect(path=None, check_same_thread=True):
    """check_same_thread=False for the web API: FastAPI may open a request's connection in one
    worker thread and use it in another (each request still has its own connection)."""
    con = sqlite3.connect(path or DB_PATH, check_same_thread=check_same_thread)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    _migrate(con)
    return con


def _migrate(con):
    """Older database files lack these columns: retirement (2026-11-25), place labels,
    suppression by "known bright object" notes and promotion by the admin (2026-11-28).
    origin = the layer an alert came from (NULL: its type's own layer; 'ict': the ICT-wide layer)."""
    cols = {r["name"] for r in con.execute("PRAGMA table_info(alerts)")}
    for col, decl in (("active", "INTEGER NOT NULL DEFAULT 1"), ("retired_at", "TEXT"), ("place", "TEXT"),
                      ("place_json", "TEXT"), ("suppressed_by", "TEXT"), ("promoted_at", "TEXT"),
                      ("promoted_note", "TEXT"), ("origin", "TEXT")):
        if col not in cols:
            con.execute(f"ALTER TABLE alerts ADD COLUMN {col} {decl}")
    if "source" not in {r["name"] for r in con.execute("PRAGMA table_info(custom_zones)")}:
        con.execute("ALTER TABLE custom_zones ADD COLUMN source TEXT")      # 'drawn' / 'upload: <file>'
    con.commit()


def stable_alert_id(alert_type, when, lat, lon):
    """Same place + same detection period -> same ID on every re-run."""
    key = f"{alert_type}|{when}|{round(float(lat), 4)}|{round(float(lon), 4)}"
    prefix = "F" if alert_type == "forest" else "C"
    return f"{prefix}-{hashlib.sha1(key.encode()).hexdigest()[:8]}"


def load_rules(path=RULES_PATH):
    return json.loads(Path(path).read_text())


def route(alert_type, cause, rules):
    """Zone types that should hear about this alert."""
    for r in rules["rules"]:
        if r["alert_type"] == alert_type and r.get("cause") in (None, cause):
            return list(r["route_to"])
    return []


def needs_promotion(alert, rules):
    """rules["construction_routing"] == "promoted": construction alerts reach offices only once the
    admin promotes them (the ICT-wide layer's precision is not known yet). Default: by tier."""
    return alert["alert_type"] == "construction" and rules.get("construction_routing") == "promoted"


def routes_as_ticket(alert, rules):
    """None: not routed at all; True: ticket; False: watchlist. The admin's promotion opens a
    ticket whatever the tier."""
    if alert["promoted_at"]:
        return True
    if needs_promotion(alert, rules):
        return None
    return alert["tier"] == "high"


# ----------------------------------------------------------------------------- loading
def upsert_zones(con, zones_gdf):
    """Load the zone set from the file, plus the zones the admin drew (custom_zones). Zones no
    longer in either are dropped, so no alert is routed to them (tickets keep the office name
    they were opened with)."""
    z = zones_gdf.to_crs(4326)
    con.execute("DELETE FROM zones")
    for r in z.itertuples():
        con.execute("INSERT OR REPLACE INTO zones VALUES (?,?,?,?,?,?,?)",
                    (r.zone_id, r.zone_type, r.name, r.owner, int(bool(r.illustrative)), r.source, r.geometry.wkt))
    _load_custom_zones(con)
    con.commit()


def _load_custom_zones(con):
    """The admin's zones join the set; the illustrative zones of types the admin replaced with
    official boundaries (setting replaced_zone_types) leave it."""
    con.execute("DELETE FROM zones WHERE source='admin'")
    replaced = get_setting(con, "replaced_zone_types", [])
    if replaced:
        con.execute(f"DELETE FROM zones WHERE source != 'admin' AND zone_type IN ({','.join('?' * len(replaced))})",
                    replaced)
    con.execute("INSERT OR REPLACE INTO zones SELECT zone_id, zone_type, name, owner, 0, 'admin', geom_wkt "
                "FROM custom_zones WHERE active=1")


# ----------------------------------------------------------------------------- settings changed in the viewer
# Kept in the database, not in config/rules.json: a viewer started on a database copy (api.py --db)
# must never change the real configuration.
SETTINGS = {"require_admin_approval": bool, "replaced_zone_types": list}


def get_setting(con, key, default=None):
    r = con.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(r["value_json"]) if r else default


def set_setting(con, key, value, role):
    _admin(role, "change settings")
    if key not in SETTINGS or not isinstance(value, SETTINGS[key]):
        raise ValueError(f"unknown setting {key!r} or wrong type")
    con.execute("INSERT OR REPLACE INTO settings VALUES (?,?,?,?)", (key, json.dumps(value), check_role(role), now()))
    con.commit()


def approval_gate(con, rules):
    """New tickets wait as 'pending_approval' until the admin sends them: the admin's switch in the
    viewer wins over config/rules.json."""
    return bool(get_setting(con, "require_admin_approval", rules.get("require_admin_approval", False)))


def effective_rules(con, rules=None):
    """rules.json with the viewer's settings applied (what the Zones and rules page shows)."""
    rules = dict(rules or load_rules())
    rules["require_admin_approval"] = approval_gate(con, rules)
    rules["replaced_zone_types"] = get_setting(con, "replaced_zone_types", [])
    return rules


def _iso(v):
    """Date-like -> 'YYYY-MM-DD' (GeoJSON readers return Timestamps), None stays None."""
    if v is None or (isinstance(v, float) and v != v):
        return None
    return v.date().isoformat() if hasattr(v, "date") and not isinstance(v, str) else str(v)[:10]


def _num(v):
    """NaN -> None so JSON and SQL get real nulls."""
    try:
        return None if v is None or v != v else float(v)
    except TypeError:
        return v


def alerts_from_layers(forest_gdf=None, urban_gdf=None):
    """Normalise both alert layers to one schema (EPSG:4326)."""
    rows = []
    if forest_gdf is not None and len(forest_gdf):
        for r in forest_gdf.to_crs(4326).itertuples():
            det, start = _iso(r.change_before), _iso(r.change_after)
            rows.append(dict(alert_id=stable_alert_id("forest", f"{start}/{det}", r.lat, r.lon),
                             source_id=r.alert_id, alert_type="forest", period=r.period, window_start=start,
                             detected=det, tier=r.tier, cause=r.cause, area_ha=r.area_ha, lat=r.lat, lon=r.lon,
                             sources=r.sources,
                             details_json=json.dumps({"s2_dnbr_median": _num(r.s2_dnbr_median),
                                                      "radar_change_db": _num(r.radar_change_db),
                                                      "fires_nearby": int(r.fires_nearby or 0),
                                                      "hansen_loss_years_nearby": r.hansen_loss_years_nearby}),
                             geom_wkt=r.geometry.wkt))
    if urban_gdf is not None and len(urban_gdf):
        for r in urban_gdf.to_crs(4326).itertuples():
            det = _iso(r.detected)
            rows.append(dict(alert_id=stable_alert_id("construction", det, r.lat, r.lon),
                             source_id=r.alert_id, alert_type="construction", period=f"detected {det}",
                             window_start=None, detected=det, tier=r.tier, cause=r.pattern,
                             area_ha=r.area_ha, lat=r.lat, lon=r.lon, sources="radar VV rise",
                             details_json=json.dumps({"peak_rise_db": _num(r.peak_rise_db),
                                                      "days_elevated": int(r.days_elevated),
                                                      "latest_rise_db": _num(r.latest_rise_db)}),
                             geom_wkt=r.geometry.wkt))
    return rows


ALERT_COLS = ("alert_id", "source_id", "alert_type", "period", "window_start", "detected", "tier", "cause",
              "area_ha", "lat", "lon", "sources", "details_json", "geom_wkt", "loaded_at")


def _same_event(old, new):
    """Same type and the same detection period (see MATCH_DAYS for construction)."""
    if old["alert_type"] != new["alert_type"]:
        return False
    if new["alert_type"] == "forest":
        return (old["window_start"], old["detected"]) == (new["window_start"], new["detected"])
    days = abs((date.fromisoformat(old["detected"]) - date.fromisoformat(new["detected"])).days)
    return days <= MATCH_DAYS


def carry_over_ids(con, rows):
    """Give each row whose ID is new to the database the ID of the active alert it continues
    (see the module docstring). Best shared share first; each old alert is taken once and an
    exact ID match always wins. Changes rows in place; returns the number carried over."""
    import geopandas as gpd
    from shapely import wkt
    known = {r["alert_id"] for r in con.execute("SELECT alert_id FROM alerts")}
    exact = {a["alert_id"] for a in rows}
    old = [dict(r) for r in con.execute("SELECT alert_id, alert_type, window_start, detected, geom_wkt "
                                        "FROM alerts WHERE active=1") if r["alert_id"] not in exact]
    new = [a for a in rows if a["alert_id"] not in known]
    if not old or not new:
        return 0

    def metric(items):
        return gpd.GeoSeries([wkt.loads(x["geom_wkt"]) for x in items], crs=4326).to_crs(METRIC_CRS)
    og, ng = metric(old), metric(new)
    pairs = []
    for j, i in zip(*og.sindex.query(ng, predicate="intersects")):
        if not _same_event(old[i], new[j]):
            continue
        a, b = og.iloc[i], ng.iloc[j]
        smaller = min(a.area, b.area)
        share = a.intersection(b).area / smaller if smaller > 0 else 0.0
        if share >= MIN_SHARED:
            pairs.append((share, i, j))
    used_old, used_new = set(), set()
    for share, i, j in sorted(pairs, key=lambda p: (-p[0], p[1], p[2])):
        if i in used_old or j in used_new:
            continue
        used_old.add(i)
        used_new.add(j)
        new[j]["alert_id"] = old[i]["alert_id"]
    return len(used_new)


def apply_tier_changes(con):
    """After a re-run: untouched tickets of active alerts that are no longer high close with
    DOWNGRADED_NOTE; watchlist rows of alerts that are now high go (they have tickets).
    Returns the number of tickets closed."""
    stale = con.execute("""SELECT t.ticket_id FROM tickets t JOIN alerts a USING (alert_id)
                           WHERE a.active=1 AND a.tier != 'high' AND a.promoted_at IS NULL
                           AND t.status IN ('new','pending_approval')""").fetchall()
    for tk in stale:
        move_ticket(con, tk["ticket_id"], "not_actionable", DOWNGRADED_NOTE)
    con.execute("DELETE FROM watchlist WHERE alert_id IN (SELECT alert_id FROM alerts WHERE active=1 "
                "AND (tier='high' OR promoted_at IS NOT NULL))")
    con.commit()
    return len(stale)


def upsert_alerts(con, rows):
    """Insert new alerts, refresh known ones (an alert that comes back after retirement is
    active again)."""
    t = now()
    cols = ", ".join(ALERT_COLS)
    vals = ", ".join(f":{c}" for c in ALERT_COLS)
    for a in rows:
        con.execute(f"""INSERT INTO alerts ({cols}) VALUES ({vals})
                       ON CONFLICT(alert_id) DO UPDATE SET source_id=excluded.source_id, period=excluded.period,
                       window_start=excluded.window_start, detected=excluded.detected, tier=excluded.tier, cause=excluded.cause, area_ha=excluded.area_ha, lat=excluded.lat,
                       lon=excluded.lon, sources=excluded.sources, details_json=excluded.details_json,
                       geom_wkt=excluded.geom_wkt, active=1, retired_at=NULL""", {**a, "loaded_at": t})
    con.commit()


def retire_missing(con, rows, alert_types):
    """Alerts of alert_types that are not in rows (the latest layers) are retired: active=0,
    watchlist rows removed, untouched tickets ('new', 'pending_approval') closed as
    'not_actionable' with WITHDRAWN_NOTE. Returns the number retired."""
    alert_types = list(alert_types)
    if not alert_types:
        return 0
    keep = {a["alert_id"] for a in rows}
    marks = ",".join("?" * len(alert_types))
    # an alert the admin promoted from another layer (origin 'ict') is not this run's to retire
    gone = [r["alert_id"] for r in con.execute(
        f"SELECT alert_id FROM alerts WHERE active=1 AND alert_type IN ({marks}) AND origin IS NULL", alert_types)
        if r["alert_id"] not in keep]
    for aid in gone:
        _retire(con, aid, WITHDRAWN_NOTE)
    con.commit()
    return len(gone)


def _retire(con, alert_id, note):
    """active=0, off the watchlist, untouched tickets closed with a system note."""
    con.execute("UPDATE alerts SET active=0, retired_at=? WHERE alert_id=?", (now(), alert_id))
    con.execute("DELETE FROM watchlist WHERE alert_id=?", (alert_id,))
    _close_untouched(con, alert_id, note)


def _close_untouched(con, alert_id, note):
    rows = con.execute("SELECT ticket_id FROM tickets WHERE alert_id=? AND status IN ('new','pending_approval')",
                       (alert_id,)).fetchall()
    for tk in rows:
        move_ticket(con, tk["ticket_id"], "not_actionable", note)
    return len(rows)


def retire_unpromoted(con, rules):
    """Construction alerts that need the admin's promotion and do not have it leave the database's
    active set (NOT_PROMOTED_NOTE); on the map they remain in the not-routed layer."""
    if rules.get("construction_routing") != "promoted":
        return 0
    gone = [r["alert_id"] for r in con.execute("SELECT alert_id FROM alerts WHERE active=1 AND "
                                               "alert_type='construction' AND promoted_at IS NULL")]
    for aid in gone:
        _retire(con, aid, NOT_PROMOTED_NOTE)
    con.commit()
    return len(gone)


def intersect_zones(con):
    """Rebuild alert_zones (overlap in ha) from the current zones and alerts."""
    import geopandas as gpd
    from shapely import wkt

    zones = gpd.GeoDataFrame([dict(r) for r in con.execute("SELECT zone_id, geom_wkt FROM zones")])
    alerts = gpd.GeoDataFrame([dict(r) for r in con.execute("SELECT alert_id, geom_wkt FROM alerts")])
    con.execute("DELETE FROM alert_zones")          # derived: stale pairs would misroute tickets
    con.commit()
    if zones.empty or alerts.empty:
        return 0
    zones = gpd.GeoDataFrame(zones, geometry=zones.geom_wkt.map(wkt.loads), crs=4326).to_crs(METRIC_CRS)
    alerts = gpd.GeoDataFrame(alerts, geometry=alerts.geom_wkt.map(wkt.loads), crs=4326).to_crs(METRIC_CRS)
    n = 0
    for a in alerts.itertuples():
        hits = zones[zones.intersects(a.geometry)]
        for z in hits.itertuples():
            ha = a.geometry.intersection(z.geometry).area / 10_000
            con.execute("INSERT OR REPLACE INTO alert_zones VALUES (?,?,?)", (a.alert_id, z.zone_id, round(ha, 3)))
            n += 1
    con.commit()
    return n


# ----------------------------------------------------------------------------- routing + tickets
def open_tickets(con, rules=None, today=None):
    """High tier -> one ticket per owning zone (largest overlap per zone type); medium -> watchlist.
    Idempotent: existing tickets/watchlist rows are left alone, except a ticket the system itself
    closed (SYSTEM_CLOSE_NOTES), which reopens."""
    rules = rules or load_rules()
    today = today or date.today()
    status0 = "pending_approval" if approval_gate(con, rules) else "new"
    due = (today + timedelta(days=int(rules.get("acknowledge_within_days", 7)))).isoformat()
    made = {"tickets": 0, "tickets_reopened": 0, "watchlist": 0}
    for a in con.execute("SELECT * FROM alerts WHERE active=1 AND suppressed_by IS NULL").fetchall():
        as_ticket = routes_as_ticket(a, rules)
        if as_ticket is None:
            continue
        for zt in route(a["alert_type"], a["cause"], rules):
            z = _best_zone(con, a["alert_id"], zt)
            if z is None:
                continue
            if as_ticket:
                tid = f"T-{a['alert_id'][2:]}-{z['zone_id'][2:]}"
                cur = con.execute("""INSERT OR IGNORE INTO tickets VALUES (?,?,?,?,?,?,?,?,?)""",
                                  (tid, a["alert_id"], z["zone_id"], z["owner"], status0, now(), now(), due, None))
                if cur.rowcount:
                    con.execute("INSERT INTO ticket_events (ticket_id, at, from_status, to_status, note) VALUES (?,?,?,?,?)",
                                (tid, now(), None, status0, "opened by OmniSAR routing"))
                    made["tickets"] += 1
                elif _closed_by_system(con, tid):
                    con.execute("UPDATE tickets SET status=?, updated_at=?, due_by=?, notes=? WHERE ticket_id=?",
                                (status0, now(), due, REOPENED_NOTE, tid))
                    con.execute("INSERT INTO ticket_events (ticket_id, at, from_status, to_status, note) VALUES (?,?,?,?,?)",
                                (tid, now(), "not_actionable", status0, REOPENED_NOTE))
                    made["tickets_reopened"] += 1
            else:
                cur = con.execute("INSERT OR IGNORE INTO watchlist VALUES (?,?,?,?)",
                                  (a["alert_id"], z["zone_id"], z["owner"], now()))
                made["watchlist"] += cur.rowcount
    con.commit()
    return made


def _best_zone(con, alert_id, zone_type):
    """The zone of this type that owns the alert: a zone the admin drew wins over the illustrative
    ones, then the largest overlap."""
    return con.execute("""SELECT z.zone_id, z.owner FROM alert_zones az JOIN zones z USING (zone_id)
                          WHERE az.alert_id=? AND z.zone_type=?
                          ORDER BY (z.source='admin') DESC, az.overlap_ha DESC, z.zone_id LIMIT 1""",
                       (alert_id, zone_type)).fetchone()


def reroute(con, rules=None):
    """After the zones changed: untouched tickets and watchlist rows whose zone no longer owns its
    alert go (REROUTED_NOTE); open_tickets then gives the alert to the zone that owns it now.
    Returns the number of tickets closed."""
    rules = rules or load_rules()
    closed = 0
    for a in con.execute("SELECT * FROM alerts WHERE active=1 AND suppressed_by IS NULL").fetchall():
        best = {}
        for zt in route(a["alert_type"], a["cause"], rules):
            z = _best_zone(con, a["alert_id"], zt)
            best[zt] = z["zone_id"] if z else None
        for t in con.execute("""SELECT t.ticket_id, t.zone_id, z.zone_type FROM tickets t LEFT JOIN zones z USING (zone_id)
                                WHERE t.alert_id=? AND t.status IN ('new','pending_approval')""",
                             (a["alert_id"],)).fetchall():
            if t["zone_type"] is None or (t["zone_type"] in best and best[t["zone_type"]] != t["zone_id"]):
                move_ticket(con, t["ticket_id"], "not_actionable", REROUTED_NOTE)
                closed += 1
        for w in con.execute("""SELECT w.zone_id, z.zone_type FROM watchlist w LEFT JOIN zones z USING (zone_id)
                                WHERE w.alert_id=?""", (a["alert_id"],)).fetchall():
            if w["zone_type"] is None or best.get(w["zone_type"]) != w["zone_id"]:
                con.execute("DELETE FROM watchlist WHERE alert_id=? AND zone_id=?", (a["alert_id"], w["zone_id"]))
    con.commit()
    return closed


def _closed_by_system(con, ticket_id):
    """Is the ticket 'not_actionable' because OmniSAR closed it (not an office)?"""
    t = con.execute("SELECT status FROM tickets WHERE ticket_id=?", (ticket_id,)).fetchone()
    if t is None or t["status"] != "not_actionable":
        return False
    last = con.execute("SELECT note FROM ticket_events WHERE ticket_id=? ORDER BY event_id DESC LIMIT 1",
                       (ticket_id,)).fetchone()
    return last is not None and last["note"] in SYSTEM_CLOSE_NOTES


def move_ticket(con, ticket_id, to_status, note=None):
    row = con.execute("SELECT status FROM tickets WHERE ticket_id=?", (ticket_id,)).fetchone()
    if row is None:
        raise KeyError(f"no ticket {ticket_id}")
    if to_status not in TRANSITIONS[row["status"]]:
        raise ValueError(f"{ticket_id}: cannot go from {row['status']} to {to_status} "
                         f"(allowed: {sorted(TRANSITIONS[row['status']]) or 'none'})")
    con.execute("UPDATE tickets SET status=?, updated_at=?, notes=COALESCE(?, notes) WHERE ticket_id=?",
                (to_status, now(), note, ticket_id))
    con.execute("INSERT INTO ticket_events (ticket_id, at, from_status, to_status, note) VALUES (?,?,?,?,?)",
                (ticket_id, now(), row["status"], to_status, note))
    con.commit()


def precision(con):
    """From inspections only: confirmed / (confirmed + false), per alert type and tier."""
    out = {}
    # outcome = the inspection status a ticket reached (it may since have moved on to 'resolved')
    rows = con.execute("""SELECT a.alert_type, a.tier, e.to_status FROM ticket_events e
                          JOIN tickets t USING (ticket_id) JOIN alerts a USING (alert_id)
                          WHERE e.to_status IN ('inspected_confirmed','inspected_false')""").fetchall()
    for r in rows:
        k = f"{r['alert_type']}/{r['tier']}"
        d = out.setdefault(k, {"confirmed": 0, "false_alarm": 0})
        d["confirmed" if r["to_status"] == "inspected_confirmed" else "false_alarm"] += 1
    for d in out.values():
        n = d["confirmed"] + d["false_alarm"]
        d["inspected"] = n
        d["precision"] = round(d["confirmed"] / n, 3) if n else None
    return out


def apply_run(con, rows, alert_types, rules=None, today=None, describe_place=None):
    """Everything sync does with one detection run's alert rows; alert_types = the types whose
    layer file was read. Order matters: IDs carry over before anything is retired.
    describe_place(lat, lon) -> places.describe-style dict (None: places.describe, if its data exists)."""
    rules = rules or load_rules()
    carried = carry_over_ids(con, rows)
    upsert_alerts(con, rows)
    retired = retire_missing(con, rows, alert_types)
    unpromoted = retire_unpromoted(con, rules)
    downgraded = apply_tier_changes(con)
    suppressed, closed_suppressed = apply_suppressions(con)
    labelled = fill_places(con, describe_place)
    intersect_zones(con)
    rerouted = reroute(con, rules)
    return {**open_tickets(con, rules, today), "alerts_retired": retired, "ids_carried_over": carried,
            "alerts_retired_not_promoted": unpromoted, "tickets_closed_downgraded": downgraded,
            "alerts_suppressed": suppressed, "tickets_closed_suppressed": closed_suppressed,
            "tickets_closed_rerouted": rerouted, "places_labelled": labelled}


# ----------------------------------------------------------------------------- places, notes, names, sites
def fill_places(con, describe_place=None):
    """Label alerts that have no place yet (labels never change for a given spot)."""
    if describe_place is None:
        import places
        if places.index() is None:
            return 0
        describe_place = places.describe
    todo = con.execute("SELECT alert_id, lat, lon FROM alerts WHERE place_json IS NULL").fetchall()
    for r in todo:
        d = describe_place(r["lat"], r["lon"])
        con.execute("UPDATE alerts SET place=?, place_json=? WHERE alert_id=?", (d.get("label"), json.dumps(d), r["alert_id"]))
    con.commit()
    return len(todo)


def check_role(role):
    """The role's canonical name ('analyst' -> 'admin'); unknown roles are refused."""
    role = ROLE_ALIASES.get(role, role)
    if role not in ROLES:
        raise ValueError(f"unknown role {role!r} (allowed: {', '.join(ROLES)})")
    return role


def clean_text(text, limit, what):
    """One short line, no personal identifiers (area-level only)."""
    t = " ".join(str(text or "").split())
    if not t:
        raise ValueError(f"{what} is empty")
    if len(t) > limit:
        raise ValueError(f"{what} is {len(t)} characters; keep it to {limit}")
    if looks_personal(t):
        raise ValueError(f"{what} looks like it holds a phone or CNIC number; notes are area-level only")
    return t


def _new_id(prefix, *parts):
    """A fresh ID for a note or site: a random salt, so the same text saved twice in one second
    (a double click) makes two rows instead of a crash."""
    salt = secrets.token_hex(4)
    return f"{prefix}-{hashlib.sha1('|'.join(map(str, (*parts, salt))).encode()).hexdigest()[:10]}"


def target_geometry(con, target_type, target_id):
    """WKT of an alert or a site from the database (buildings come from buildings.py)."""
    if target_type == "alert":
        r = con.execute("SELECT geom_wkt FROM alerts WHERE alert_id=?", (target_id,)).fetchone()
    elif target_type == "site":
        r = con.execute("SELECT geom_wkt FROM sites WHERE site_id=? AND active=1", (target_id,)).fetchone()
    else:
        raise ValueError("building geometry comes from buildings.py; pass geom_wkt")
    if r is None:
        raise KeyError(f"no {target_type} {target_id}")
    return r["geom_wkt"]


def add_site(con, name, geom_wkt, role, place=None):
    """A place of the user's own (a point or an outline) with a name."""
    from shapely import wkt
    role = check_role(role)
    name = clean_text(name, MAX_NAME_CHARS, "name")
    g = wkt.loads(geom_wkt)
    if g.is_empty or not g.is_valid:
        raise ValueError("site geometry is empty or invalid")
    sid = _new_id("S", name, g.wkt, now())
    con.execute("INSERT INTO sites VALUES (?,?,?,?,?,?,1)", (sid, name, g.wkt, place, role, now()))
    con.commit()
    return sid


def set_name(con, target_type, target_id, name, role, geom_wkt=None):
    """Give an alert, a building or a site a name of the user's own (shown instead of its ID).
    name None removes it."""
    role = check_role(role)
    if target_type not in TARGET_TYPES:
        raise ValueError(f"target_type must be one of {TARGET_TYPES}")
    if target_type != "building":
        target_geometry(con, target_type, target_id)              # must exist
    if name is None:
        con.execute("DELETE FROM names WHERE target_type=? AND target_id=?", (target_type, target_id))
    else:
        con.execute("INSERT OR REPLACE INTO names VALUES (?,?,?,?,?)",
                    (target_type, target_id, clean_text(name, MAX_NAME_CHARS, "name"), role, now()))
    con.commit()


def add_note(con, target_type, target_id, category, text, role, geom_wkt=None):
    """A note on an alert, a building (pass its footprint as geom_wkt) or a site."""
    role = check_role(role)
    if target_type not in TARGET_TYPES:
        raise ValueError(f"target_type must be one of {TARGET_TYPES}")
    if category not in NOTE_CATEGORIES:
        raise ValueError(f"category must be one of {NOTE_CATEGORIES}")
    if category == "known bright object" and role != "admin":
        raise PermissionError("only the admin can mark a known bright object (it changes routing)")
    text = clean_text(text, MAX_NOTE_CHARS, "note")
    if geom_wkt is None:
        geom_wkt = target_geometry(con, target_type, target_id)
    nid = _new_id("N", target_type, target_id, category, text, now())
    con.execute("INSERT INTO notes (note_id, target_type, target_id, category, text, geom_wkt, role, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)", (nid, target_type, target_id, category, text, geom_wkt, role, now()))
    con.commit()
    if category == "known bright object":
        apply_suppressions(con)
    return nid


def remove_note(con, note_id, role):
    """Notes are never deleted, only marked removed (the history stays)."""
    role = check_role(role)
    r = con.execute("SELECT role, category FROM notes WHERE note_id=? AND active=1", (note_id,)).fetchone()
    if r is None:
        raise KeyError(f"no active note {note_id}")
    if role not in ("admin", ROLE_ALIASES.get(r["role"], r["role"])):
        raise PermissionError("only the role that wrote a note, or the admin, can remove it")
    con.execute("UPDATE notes SET active=0, removed_at=? WHERE note_id=?", (now(), note_id))
    con.commit()
    if r["category"] == "known bright object":
        apply_suppressions(con)
        open_tickets(con)                      # released alerts get their system-closed tickets back


def apply_suppressions(con):
    """Construction alerts under an active "known bright object" note get suppressed_by = that
    note: watchlist rows go and untouched tickets close (SUPPRESSED_NOTE). An alert whose note was
    removed is released (its system-closed tickets reopen on the next open_tickets).
    Returns (alerts suppressed now, tickets closed)."""
    import geopandas as gpd
    from shapely import wkt
    notes = [dict(r) for r in con.execute("SELECT note_id, geom_wkt FROM notes WHERE active=1 "
                                          "AND category='known bright object'")]
    alerts = [dict(r) for r in con.execute("SELECT alert_id, geom_wkt, suppressed_by FROM alerts "
                                           "WHERE alert_type='construction'")]
    by = {}
    if notes and alerts:
        ng = gpd.GeoSeries([wkt.loads(n["geom_wkt"]) for n in notes], crs=4326).to_crs(METRIC_CRS)
        ng = ng.where(~ng.geom_type.isin(["Point", "MultiPoint", "LineString"]), ng.buffer(BRIGHT_OBJECT_BUFFER_M))
        ag = gpd.GeoSeries([wkt.loads(a["geom_wkt"]) for a in alerts], crs=4326).to_crs(METRIC_CRS)
        for ai, ni in zip(*ng.sindex.query(ag, predicate="intersects")):
            by.setdefault(alerts[ai]["alert_id"], notes[ni]["note_id"])
    closed = 0
    for a in alerts:
        new = by.get(a["alert_id"])
        if new == a["suppressed_by"]:
            continue
        con.execute("UPDATE alerts SET suppressed_by=? WHERE alert_id=?", (new, a["alert_id"]))
        if new:
            con.execute("DELETE FROM watchlist WHERE alert_id=?", (a["alert_id"],))
            for tk in con.execute("SELECT ticket_id FROM tickets WHERE alert_id=? AND status IN "
                                  "('new','pending_approval')", (a["alert_id"],)).fetchall():
                move_ticket(con, tk["ticket_id"], "not_actionable", SUPPRESSED_NOTE)
                closed += 1
    con.commit()
    return len(by), closed


# ----------------------------------------------------------------------------- the admin's routing decisions
def _admin(role, what):
    if check_role(role) != "admin":
        raise PermissionError(f"only the admin can {what}")


def _refresh_routing(con, rules, today=None, describe_place=None):
    fill_places(con, describe_place)
    intersect_zones(con)
    closed = reroute(con, rules)
    return {**open_tickets(con, rules, today), "tickets_closed_rerouted": closed}


def promote(con, alert_id, role, note=None, row=None, origin=None, rules=None, today=None, describe_place=None):
    """The admin sends an alert to its offices as a ticket, whatever its tier (a human decision:
    e.g. a construction alert the admin checked, or a medium alert worth an inspection).
    row = an alerts_from_layers() row for an alert not in the database yet (from the ICT-wide
    layer: origin='ict'). Returns what open_tickets made."""
    _admin(role, "promote an alert")
    rules = rules or load_rules()
    note = clean_text(note, MAX_NOTE_CHARS, "note") if note and note.strip() else None
    a = con.execute("SELECT alert_id, suppressed_by FROM alerts WHERE alert_id=?", (alert_id,)).fetchone()
    if a is None:
        if row is None:
            raise KeyError(f"no alert {alert_id}")
        upsert_alerts(con, [{**row, "alert_id": alert_id}])
        con.execute("UPDATE alerts SET origin=? WHERE alert_id=?", (origin, alert_id))
        apply_suppressions(con)
        a = con.execute("SELECT alert_id, suppressed_by FROM alerts WHERE alert_id=?", (alert_id,)).fetchone()
    if a["suppressed_by"]:
        raise ValueError(f"{alert_id} lies under a known bright object note; remove the note first")
    con.execute("UPDATE alerts SET promoted_at=?, promoted_note=?, active=1, retired_at=NULL WHERE alert_id=?",
                (now(), note, alert_id))
    con.execute("DELETE FROM watchlist WHERE alert_id=?", (alert_id,))
    con.commit()
    return _refresh_routing(con, rules, today, describe_place)


def unpromote(con, alert_id, role, rules=None, today=None):
    """Take a promotion back: untouched tickets close (UNPROMOTED_NOTE). A construction alert that
    needs promotion then leaves the active set; any other alert goes back to routing by tier."""
    _admin(role, "take back a promotion")
    rules = rules or load_rules()
    a = con.execute("SELECT * FROM alerts WHERE alert_id=?", (alert_id,)).fetchone()
    if a is None or not a["promoted_at"]:
        raise KeyError(f"{alert_id} is not a promoted alert")
    con.execute("UPDATE alerts SET promoted_at=NULL, promoted_note=NULL WHERE alert_id=?", (alert_id,))
    if needs_promotion(a, rules):
        _retire(con, alert_id, UNPROMOTED_NOTE)
    elif a["tier"] != "high":
        _close_untouched(con, alert_id, UNPROMOTED_NOTE)
    con.commit()
    return _refresh_routing(con, rules, today)


def add_zone(con, zone_type, name, owner, geom_wkt, role, rules=None, today=None):
    """A zone the admin draws (kept in custom_zones, so a sync keeps it). It wins over the
    illustrative zones of its type where they overlap. Returns (zone_id, routing changes)."""
    from shapely import wkt
    _admin(role, "create zones")
    if zone_type not in ZONE_TYPES:
        raise ValueError(f"zone_type must be one of {ZONE_TYPES}")
    name, owner = clean_text(name, MAX_NAME_CHARS, "name"), clean_text(owner, MAX_NAME_CHARS, "office")
    g = wkt.loads(geom_wkt)
    if g.geom_type not in ("Polygon", "MultiPolygon") or g.is_empty or not g.is_valid or g.area == 0:
        raise ValueError("a zone must be a valid polygon (its edges must not cross)")
    n = [int(r[0][len(ADMIN_ZONE_PREFIX):]) for r in con.execute("SELECT zone_id FROM custom_zones")]
    zid = f"{ADMIN_ZONE_PREFIX}{max(n, default=0) + 1:02d}"
    con.execute("INSERT INTO custom_zones (zone_id, zone_type, name, owner, geom_wkt, created_at, source) "
                "VALUES (?,?,?,?,?,?,?)", (zid, zone_type, name, owner, g.wkt, now(), "drawn"))
    _load_custom_zones(con)
    con.commit()
    return zid, _refresh_routing(con, rules or load_rules(), today)


def remove_zone(con, zone_id, role, rules=None, today=None):
    """Only zones the admin drew can go; their alerts return to the zones that own them now."""
    _admin(role, "remove zones")
    if con.execute("SELECT 1 FROM custom_zones WHERE zone_id=? AND active=1", (zone_id,)).fetchone() is None:
        raise KeyError(f"no admin zone {zone_id} (zones from config/zones.geojson are read-only)")
    con.execute("UPDATE custom_zones SET active=0, removed_at=? WHERE zone_id=?", (now(), zone_id))
    _load_custom_zones(con)
    con.commit()
    return _refresh_routing(con, rules or load_rules(), today)


MAX_UPLOAD_ZONES = 300
ICT_REGION = (72.5, 33.3, 73.6, 34.0)     # lon/lat box around ICT: uploads outside it are in another CRS or place


def _zone_geom(geometry):
    from shapely.errors import ShapelyError
    from shapely.geometry import shape
    from shapely.validation import make_valid
    try:
        g = shape(geometry)
    except (KeyError, IndexError, AttributeError, TypeError, ValueError, ShapelyError) as e:
        raise ValueError(f"not a GeoJSON geometry ({type(e).__name__})")
    if not g.is_valid:
        g = make_valid(g)
        if g.geom_type == "GeometryCollection":
            from shapely.ops import unary_union
            g = unary_union([p for p in g.geoms if p.geom_type in ("Polygon", "MultiPolygon")])
    if g.geom_type not in ("Polygon", "MultiPolygon") or g.is_empty or g.area == 0:
        raise ValueError("zones must be polygons")
    w, s, e, n = g.bounds
    lw, ls, le, ln = ICT_REGION
    if w > le or e < lw or s > ln or n < ls:
        raise ValueError("lies outside Islamabad; boundaries must be in longitude / latitude (EPSG:4326)")
    return g


def upload_zones(con, features, role, replace=False, source=None, rules=None, today=None):
    """Official boundaries from an authority: a GeoJSON FeatureCollection whose features carry
    zone_type, name and owner (the columns of config/zones.geojson). All or nothing: one bad
    feature refuses the file. replace=True drops the illustrative zones of the uploaded types from
    routing. Returns (new zone IDs, routing changes)."""
    _admin(role, "upload zones")
    if not features:
        raise ValueError("the file has no features")
    if len(features) > MAX_UPLOAD_ZONES:
        raise ValueError(f"at most {MAX_UPLOAD_ZONES} zones per file")
    rows = []
    for i, f in enumerate(features, 1):
        p = (f or {}).get("properties") or {}
        zt = p.get("zone_type")
        if zt not in ZONE_TYPES:
            raise ValueError(f"feature {i}: zone_type must be one of {', '.join(ZONE_TYPES)}")
        try:
            name = clean_text(str(p.get("name") or ""), MAX_NAME_CHARS, "name")
            owner = clean_text(str(p.get("owner") or ""), MAX_NAME_CHARS, "office")
            g = _zone_geom(f.get("geometry"))
        except ValueError as e:
            raise ValueError(f"feature {i}: {e}")
        rows.append((zt, name, owner, g.wkt))
    src = f"upload: {clean_text(source, MAX_NAME_CHARS, 'file name')}" if source else "upload"
    n0 = max([int(r[0][len(ADMIN_ZONE_PREFIX):]) for r in con.execute("SELECT zone_id FROM custom_zones")], default=0)
    ids = []
    for k, (zt, name, owner, w) in enumerate(rows, 1):
        zid = f"{ADMIN_ZONE_PREFIX}{n0 + k:02d}"
        con.execute("INSERT INTO custom_zones (zone_id, zone_type, name, owner, geom_wkt, created_at, source) "
                    "VALUES (?,?,?,?,?,?,?)", (zid, zt, name, owner, w, now(), src))
        ids.append(zid)
    if replace:
        types = sorted(set(get_setting(con, "replaced_zone_types", [])) | {r[0] for r in rows})
        set_setting(con, "replaced_zone_types", types, role)
    _load_custom_zones(con)
    con.commit()
    return ids, _refresh_routing(con, rules or load_rules(), today)


def restore_illustrative(con, role, zones_gdf, zone_types=None, rules=None, today=None):
    """Bring the illustrative zones of these types (default: all) back into routing."""
    _admin(role, "change zones")
    keep = [] if zone_types is None else [t for t in get_setting(con, "replaced_zone_types", []) if t not in zone_types]
    set_setting(con, "replaced_zone_types", keep, role)
    upsert_zones(con, zones_gdf)
    return _refresh_routing(con, rules or load_rules(), today)


def edit_zone(con, zone_id, role, name=None, owner=None):
    """Rename an admin zone or its office. Open tickets and watchlist rows follow the new office
    name; closed tickets keep the name they had."""
    _admin(role, "edit zones")
    z = con.execute("SELECT * FROM custom_zones WHERE zone_id=? AND active=1", (zone_id,)).fetchone()
    if z is None:
        raise KeyError(f"no admin zone {zone_id} (zones from config/zones.geojson are read-only)")
    name = clean_text(name, MAX_NAME_CHARS, "name") if name is not None else z["name"]
    owner = clean_text(owner, MAX_NAME_CHARS, "office") if owner is not None else z["owner"]
    con.execute("UPDATE custom_zones SET name=?, owner=? WHERE zone_id=?", (name, owner, zone_id))
    con.execute("UPDATE zones SET name=?, owner=? WHERE zone_id=?", (name, owner, zone_id))
    con.execute("UPDATE tickets SET assigned_to=? WHERE zone_id=? AND status IN ('pending_approval','new','acknowledged')",
                (owner, zone_id))
    con.execute("UPDATE watchlist SET owner=? WHERE zone_id=?", (owner, zone_id))
    con.commit()
    return {"zone_id": zone_id, "name": name, "owner": owner}


# ----------------------------------------------------------------------------- inspection photos
MAX_PHOTOS_PER_TICKET = 6


def add_photo(con, ticket_id, role, file, width, height, nbytes):
    """Record a photo already saved by the API (re-encoded, so no camera metadata or GPS)."""
    if con.execute("SELECT 1 FROM tickets WHERE ticket_id=?", (ticket_id,)).fetchone() is None:
        raise KeyError(f"no ticket {ticket_id}")
    n = con.execute("SELECT COUNT(*) FROM ticket_photos WHERE ticket_id=? AND active=1", (ticket_id,)).fetchone()[0]
    if n >= MAX_PHOTOS_PER_TICKET:
        raise ValueError(f"at most {MAX_PHOTOS_PER_TICKET} photos per ticket")
    pid = "P-" + hashlib.sha1(f"{ticket_id}|{file}|{now()}".encode()).hexdigest()[:10]
    con.execute("INSERT INTO ticket_photos (photo_id, ticket_id, file, width, height, bytes, role, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)", (pid, ticket_id, file, width, height, nbytes, check_role(role), now()))
    con.commit()
    return pid


def remove_photo(con, photo_id, role):
    """The role that added a photo, or the admin, removes it. Returns the file to delete."""
    r = con.execute("SELECT * FROM ticket_photos WHERE photo_id=? AND active=1", (photo_id,)).fetchone()
    if r is None:
        raise KeyError(f"no photo {photo_id}")
    if check_role(role) not in ("admin", r["role"]):
        raise PermissionError("only the office that added a photo, or the admin, can remove it")
    con.execute("UPDATE ticket_photos SET active=0, removed_at=? WHERE photo_id=?", (now(), photo_id))
    con.commit()
    return r["file"]


def sync(con=None):
    import geopandas as gpd
    import zones as zones_mod
    con = con or connect()
    if not zones_mod.ZONES_PATH.exists():
        raise FileNotFoundError("config/zones.geojson missing: run python src/zones.py")
    upsert_zones(con, gpd.read_file(zones_mod.ZONES_PATH))
    rules = load_rules()
    # construction alerts by promotion only: they enter the database through promote(), not the layer file
    names = ("forest_alerts",) if rules.get("construction_routing") == "promoted" else ("forest_alerts", "urban_alerts")
    layers = {"forest_alerts": None, "urban_alerts": None}
    for name in names:
        p = config.VECTORS_DIR / f"{name}.geojson"
        layers[name] = gpd.read_file(p) if p.exists() else None
    rows = alerts_from_layers(layers["forest_alerts"], layers["urban_alerts"])
    # retire only types whose layer file was read: a missing file is "not run", not "no alerts"
    loaded = [t for name, t in (("forest_alerts", "forest"), ("urban_alerts", "construction"))
              if layers[name] is not None]
    made = apply_run(con, rows, loaded, rules)
    counts = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("zones", "alerts", "alert_zones", "tickets", "watchlist")}
    counts["alerts_active"] = con.execute("SELECT COUNT(*) FROM alerts WHERE active=1").fetchone()[0]
    return made, counts


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sync")
    lt = sub.add_parser("tickets")
    lt.add_argument("--status")
    mv = sub.add_parser("move")
    mv.add_argument("ticket_id")
    mv.add_argument("status", choices=sorted(TRANSITIONS))
    mv.add_argument("--note")
    a = ap.parse_args(argv)
    con = connect()
    if a.cmd == "sync":
        made, counts = sync(con)
        print("opened:", made, "| table sizes:", counts)
    elif a.cmd == "tickets":
        q = "SELECT ticket_id, status, assigned_to, due_by, alert_id FROM tickets"
        rows = con.execute(q + (" WHERE status=?" if a.status else "") + " ORDER BY created_at",
                           (a.status,) if a.status else ()).fetchall()
        for r in rows:
            print(dict(r))
    else:
        move_ticket(con, a.ticket_id, a.status, a.note)
        print(f"{a.ticket_id} -> {a.status}")


if __name__ == "__main__":
    main()
