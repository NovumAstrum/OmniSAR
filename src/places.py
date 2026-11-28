"""
OpenStreetMap place labels, so every alert, building and note says WHERE it is in words people
use ("G-13/1", "near FAST-NUCES") and not only as coordinates.

Two kinds of label, both from OSM (ODbL, credit "© OpenStreetMap contributors"):
  places     place=city/town/suburb/quarter/neighbourhood/village/hamlet/locality: Islamabad's
             sectors and sub-sectors (G-9, G-9/4) and the villages around them
  landmarks  named universities, colleges, schools, hospitals, parks, peaks, dams/lakes and
             tourist sites: "near ..." when one is close

describe(lat, lon) -> {"place": "G-13/1", "place_m": 240, "landmark": "FAST-NUCES", "landmark_m": 80,
                       "area": None, "label": "G-13/1, near FAST-NUCES"}
Inside the Margalla park outline the label starts with the park ("Margalla Hills National Park,
near Ghea"): the ridge has few named places. Places are OSM points, so the label is the nearest
mapped place (place_m says how far), not the sector polygon the spot lies in, and never an address
or a parcel (area-level only).

Data: data/reference/osm_ict_places.json (one Overpass query, ~1 MB, cached; free).
Run: python src/places.py     (fetches if not cached; prints a few labels)
"""
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402

CACHE = config.REFERENCE_DIR / "osm_ict_places.json"
PLACE_TAGS = ("city", "town", "suburb", "quarter", "neighbourhood", "village", "hamlet", "locality")
LANDMARK_TAGS = {"amenity": ("university", "college", "school", "hospital"),
                 "leisure": ("park", "nature_reserve", "stadium"),
                 "natural": ("peak", "water"), "waterway": ("dam",), "tourism": ("attraction", "viewpoint")}
PLACE_MAX_M = 3000          # farther than this, no place name (open country)
LANDMARK_MAX_M = 500        # "near X" only within this distance
# a smaller place type wins over a bigger one when it is close: G-9/4 over G-9 over Islamabad
PLACE_RANK = {"neighbourhood": 0, "quarter": 1, "hamlet": 1, "village": 2, "locality": 2, "suburb": 3,
              "town": 4, "city": 5}
RANK_SLACK_M = 400          # each rank step may be this much farther and still win
METRIC_CRS = "EPSG:32643"
EXTRA_MIRRORS = ["https://overpass.private.coffee/api/interpreter",
                 "https://maps.mail.ru/osm/tools/overpass/api/interpreter"]
ROUNDS = 5
BBOX = "33.47,72.80,33.82,73.40"      # south,west,north,east: ICT with a margin
MIN_ELEMENTS = 50                     # ICT has hundreds of named places; fewer means a failed answer
_INDEX = None


def fetch(cache=CACHE):
    if cache.exists():
        return json.loads(cache.read_text())
    import requests

    import zones
    sel = "".join(f'nwr["place"="{t}"]["name"];' for t in PLACE_TAGS)
    sel += "".join(f'nwr["{k}"="{v}"]["name"];' for k, vs in LANDMARK_TAGS.items() for v in vs)
    # a bounding box, not an area lookup: some mirrors have no area index and answer "0 elements"
    q = f'[out:json][timeout:120][bbox:{BBOX}];({sel});out center tags;'
    import time
    wait = 15
    for attempt in range(ROUNDS):
        for url in zones.OVERPASS + EXTRA_MIRRORS:
            try:
                r = requests.post(url, data={"data": q}, timeout=(30, 180),
                                  headers={"User-Agent": "sar-research-script/1.0"})
                r.raise_for_status()
                data = r.json()
                if len(data.get("elements", [])) < MIN_ELEMENTS:     # an error page or an empty answer
                    raise ValueError(f"only {len(data.get('elements', []))} elements: {data.get('remark', '')[:120]}")
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_text(json.dumps(data))
                return data
            except Exception as e:
                print(f"  Overpass {url} failed: {type(e).__name__}: {str(e)[:100]}")
        if attempt < ROUNDS - 1:                 # the servers ask for exponential backoff when busy
            print(f"  all Overpass servers busy; retrying in {wait} s")
            time.sleep(wait)
            wait *= 2
    raise RuntimeError("OpenStreetMap Overpass unreachable; try again later")


def _name(tags):
    """English name first (labels in the viewer are English for now), else the local name."""
    return tags.get("name:en") or tags.get("name")


def parse(osm):
    """[(kind, type, name, lon, lat)]; kind = 'place' or 'landmark'."""
    out = []
    for e in osm.get("elements", []):
        tags = e.get("tags", {})
        lon, lat = (e["lon"], e["lat"]) if "lon" in e else (e.get("center", {}).get("lon"), e.get("center", {}).get("lat"))
        name = _name(tags)
        if lon is None or not name:
            continue
        if tags.get("place") in PLACE_TAGS:
            out.append(("place", tags["place"], name, lon, lat))
            continue
        for k, vs in LANDMARK_TAGS.items():
            if tags.get(k) in vs:
                out.append(("landmark", tags[k], name, lon, lat))
                break
    return out


PARK_NAME = "Margalla Hills National Park"


def _areas():
    """[(name, polygon in degrees)] that a label can start with."""
    import geopandas as gpd
    if not config.AOI_PATH.exists():
        return []
    return [(PARK_NAME, gpd.read_file(config.AOI_PATH).to_crs(4326).union_all())]


class Index:
    """Nearest-label lookups in metres (UTM 43N)."""

    def __init__(self, items, areas=()):
        from pyproj import Transformer
        from shapely.prepared import prep
        self.areas = [(n, prep(g)) for n, g in areas]
        self.to_m = Transformer.from_crs(4326, METRIC_CRS, always_xy=True)
        self.items = {}
        for kind in ("place", "landmark"):
            sub = [it for it in items if it[0] == kind]
            xy = np.array([self.to_m.transform(it[3], it[4]) for it in sub]) if sub else np.empty((0, 2))
            self.items[kind] = (sub, xy)

    def nearest(self, kind, lat, lon, max_m):
        sub, xy = self.items[kind]
        if not sub:
            return None, None
        x, y = self.to_m.transform(lon, lat)
        d = np.hypot(xy[:, 0] - x, xy[:, 1] - y)
        if kind == "place":
            score = d + np.array([PLACE_RANK.get(it[1], 3) for it in sub]) * RANK_SLACK_M
        else:
            score = d
        i = int(np.argmin(score))
        return (sub[i], float(d[i])) if d[i] <= max_m else (None, None)

    def describe(self, lat, lon):
        from shapely.geometry import Point
        p, pd_ = self.nearest("place", lat, lon, PLACE_MAX_M)
        lm, ld = self.nearest("landmark", lat, lon, LANDMARK_MAX_M)
        area = next((n for n, g in self.areas if g.contains(Point(lon, lat))), None)
        out = {"place": p[2] if p else None, "place_m": round(pd_) if p else None,
               "landmark": lm[2] if lm else None, "landmark_m": round(ld) if lm else None, "area": area}
        if area:
            near = [x for x in (out["landmark"], out["place"]) if x]
            parts = [area] + ([f"near {near[0]}"] if near else [])
        else:
            parts = [out["place"]] if out["place"] else []
            if out["landmark"] and out["landmark"] != out["place"]:
                parts.append(f"near {out['landmark']}")
        out["label"] = ", ".join(parts) if parts else None
        return out


def index(cache=CACHE, fetch_if_missing=False):
    """The cached index, or None when the OSM file is missing (labels are optional)."""
    global _INDEX
    if _INDEX is None:
        if not cache.exists() and not fetch_if_missing:
            return None
        _INDEX = Index(parse(fetch(cache)), _areas())
    return _INDEX


def describe(lat, lon):
    ix = index()
    return ix.describe(lat, lon) if ix else {"place": None, "place_m": None, "landmark": None,
                                             "landmark_m": None, "area": None, "label": None}


if __name__ == "__main__":
    ix = index(fetch_if_missing=True)
    n = {k: len(v[0]) for k, v in ix.items.items()}
    print(f"OSM labels: {n}")
    for lat, lon, what in ((33.65639, 73.01743, "FAST D block"), (33.73938, 72.96304, "forest event 4"),
                           (33.70804, 73.13802, "Rawal Lake alert")):
        print(f"  {what}: {ix.describe(lat, lon)}")
