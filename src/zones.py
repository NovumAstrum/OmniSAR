"""
Zones = who owns which area, so an alert becomes a ticket for the right office.

Official police-station, CDA-sector and forest-beat boundaries are not public, so the
prototype builds CLEARLY ILLUSTRATIVE zones from open data. Every
zone carries illustrative=True and its source; reports and maps must say so. Real deployments
replace config/zones.geojson with authority-supplied boundaries (same columns).

  police_area   Voronoi cells around OpenStreetMap police STATIONS (checkpoints, traffic
                offices, Rescue 15 etc. filtered out), clipped to Islamabad Capital Territory.
  forest_beat   the park (config/aoi_margalla.geojson) cut into N west-to-east sections.
  cda_control   one zone: ICT outside the park (CDA building control).

Area-level only: no owners, parcels or people.
Run: python src/zones.py   -> config/zones.geojson
"""
import json
import re
import sys
from pathlib import Path

import geopandas as gpd
import requests
from shapely.geometry import MultiPoint, Point, box
from shapely.ops import unary_union, voronoi_diagram

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402

ZONES_PATH = config.CONFIG_DIR / "zones.geojson"
OSM_CACHE = config.REFERENCE_DIR / "osm_ict_police.json"
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter"]
# shown names of the park's sections, west to east (the type key stays forest_beat; "beat" is
# forestry jargon most readers don't know)
FOREST_AREA_NAMES = ("west", "west-central", "east-central", "east")
N_FOREST_BEATS = len(FOREST_AREA_NAMES)

STATION_RE = re.compile(r"police\s*station|polie\s*station|\bthana\b|تھانہ", re.I)
NOT_STATION_RE = re.compile(r"check\s*post|checkpoint|traffic|licen[cs]e|rescue|post office|anf|motorway|"
                            r"special\s*branch|women|ڈرائیونگ|لائسنس", re.I)   # last two: not territorial


def fetch_osm_police(cache=OSM_CACHE):
    if cache.exists():
        return json.loads(cache.read_text())
    q = ('[out:json][timeout:90];area["name:en"="Islamabad Capital Territory"]->.a;'
         '(node["amenity"="police"](area.a);way["amenity"="police"](area.a););out center tags;')
    for url in OVERPASS:
        try:
            r = requests.post(url, data={"data": q}, timeout=(30, 150),
                              headers={"User-Agent": "sar-research-script/1.0"})
            r.raise_for_status()
            data = r.json()
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(data))
            return data
        except Exception as e:
            print(f"  Overpass {url} failed: {type(e).__name__}")
    raise RuntimeError("OpenStreetMap Overpass unreachable; try again later")


def police_stations(osm):
    """[(name, lon, lat)] for elements that look like actual police stations."""
    out = []
    for e in osm.get("elements", []):
        t = e.get("tags", {})
        name = t.get("name:en") or t.get("name") or ""
        is_station = t.get("police") == "station" or bool(STATION_RE.search(name))
        if not is_station or NOT_STATION_RE.search(name):
            continue
        lon, lat = (e["lon"], e["lat"]) if "lon" in e else (e["center"]["lon"], e["center"]["lat"])
        generic = name.strip().lower() in ("", "police station", "police", "thana")
        label = f"Police station at {lat:.3f}N {lon:.3f}E (unnamed in OSM)" if generic else name.strip()
        out.append((label, lon, lat))
    # one station per location (OSM sometimes has a node and a building for the same station)
    seen, uniq = set(), []
    for n, lon, lat in out:
        key = (round(lon, 3), round(lat, 3))
        if key not in seen:
            seen.add(key)
            uniq.append((n, lon, lat))
    return uniq


def voronoi_cells(points_xy, boundary):
    """One cell per point, clipped to boundary (same order as points)."""
    pts = [Point(xy) for xy in points_xy]
    env = box(*boundary.buffer(10_000).bounds)
    cells = list(voronoi_diagram(MultiPoint(pts), envelope=env).geoms)
    out = []
    for p in pts:
        cell = next(c for c in cells if c.covers(p))
        out.append(cell.intersection(boundary))
    return out


def forest_beats(park, n=N_FOREST_BEATS):
    """Cut the park into n west-to-east sections of equal width."""
    minx, miny, maxx, maxy = park.bounds
    step = (maxx - minx) / n
    return [park.intersection(box(minx + i * step, miny - 1, minx + (i + 1) * step, maxy + 1)) for i in range(n)]


def build_zones():
    crs_m = "EPSG:32643"
    ict = gpd.read_file(config.CROP_AOI_PATH).to_crs(crs_m).geometry.union_all()
    park = config.load_aoi().to_crs(crs_m).geometry.union_all()
    rows = []

    stations = police_stations(fetch_osm_police())
    pts = gpd.GeoSeries([Point(lon, lat) for _, lon, lat in stations], crs=4326).to_crs(crs_m)
    for (name, _, _), cell in zip(stations, voronoi_cells([(p.x, p.y) for p in pts], ict)):
        if cell.is_empty:
            continue
        rows.append({"zone_type": "police_area", "name": f"Area nearest {name} (illustrative)",
                     "owner": name, "source": "Voronoi cell around OpenStreetMap police station (ODbL)",
                     "geometry": cell})
    for part, beat in zip(FOREST_AREA_NAMES, forest_beats(park)):
        rows.append({"zone_type": "forest_beat", "name": f"Margalla {part} (illustrative)",
                     "owner": "Islamabad Wildlife Management Board / forest department (illustrative)",
                     "source": "OSM park outline cut into equal west-to-east sections", "geometry": beat})
    rows.append({"zone_type": "cda_control", "name": "CDA building control, ICT outside the park (illustrative)",
                 "owner": "Capital Development Authority, building control (illustrative)",
                 "source": "OSM ICT boundary minus OSM park outline", "geometry": ict.difference(park)})

    gdf = gpd.GeoDataFrame(rows, crs=crs_m)
    gdf.insert(0, "zone_id", [f"Z-{k + 1:03d}" for k in range(len(gdf))])
    gdf["illustrative"] = True
    return gdf


if __name__ == "__main__":
    z = build_zones()
    z.to_crs(4326).to_file(ZONES_PATH, driver="GeoJSON")
    print(z.groupby("zone_type").size().to_dict(), "->", ZONES_PATH)
    print("police stations:", sorted(z[z.zone_type == "police_area"].owner.tolist()))
