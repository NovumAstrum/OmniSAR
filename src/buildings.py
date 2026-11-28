"""
Building footprints for the viewer: stable IDs, lookups by map view, by ID and by click.

Source: Microsoft Global ML Building Footprints, release 2026-02-03, clipped to ICT
(data/reference/buildings/ict_buildings.gpkg, 250,256 outlines, ODbL). The file has no IDs, so a
building's ID is a hash of its centroid (6 decimals, ~0.1 m): the same outline gets the same ID
on every machine and every run. A newer footprint release changes outlines, so IDs from it are
new IDs (names and notes stay attached to the old outline's ID and geometry).

The footprints come from imagery older than most alerts (D block is not in them): a building
that is missing here may simply be new. Outlines carry no heights.

Index: data/reference/buildings/ict_buildings_index.npz (IDs + centroids, built on first use).
"""
import hashlib
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402

FOOTPRINTS = config.REFERENCE_DIR / "buildings" / "ict_buildings.gpkg"
INDEX = config.REFERENCE_DIR / "buildings" / "ict_buildings_index.npz"
RELEASE = "Microsoft Global ML Building Footprints, release 2026-02-03"
METRIC_CRS = "EPSG:32643"
MAX_BBOX_DEG2 = 0.0025       # about 5 x 5 km: larger views ask for too many outlines
_IX = None


def building_id(lon, lat):
    return "B-" + hashlib.sha1(f"{lon:.6f}|{lat:.6f}".encode()).hexdigest()[:10]


def _centroids(gdf):
    c = gdf.to_crs(METRIC_CRS).centroid.to_crs(4326)
    return c.x.to_numpy(), c.y.to_numpy()


def with_ids(gdf):
    """Footprints (EPSG:4326) with building_id and area_m2."""
    gdf = gdf.to_crs(4326)
    lon, lat = _centroids(gdf)
    out = gdf[["geometry"]].copy()
    out.insert(0, "building_id", [building_id(x, y) for x, y in zip(lon, lat)])
    out["area_m2"] = gdf.to_crs(METRIC_CRS).area.round(1).to_numpy()
    out["lon"], out["lat"] = lon.round(6), lat.round(6)
    return out


def build_index(src=None, dst=None):
    import geopandas as gpd
    src, dst = src or FOOTPRINTS, dst or INDEX
    gdf = gpd.read_file(src)
    lon, lat = _centroids(gdf)
    ids = np.array([building_id(x, y) for x, y in zip(lon, lat)])
    dst.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(dst, ids=ids, lon=lon, lat=lat)
    return ids, lon, lat


def index(src=None, dst=None):
    global _IX
    src, dst = src or FOOTPRINTS, dst or INDEX
    if _IX is None:
        if dst.exists():
            with np.load(dst) as z:
                _IX = (z["ids"], z["lon"], z["lat"])
        elif src.exists():
            _IX = build_index(src, dst)
        else:
            return None
        _IX = (_IX[0], _IX[1], _IX[2], {b: i for i, b in enumerate(_IX[0])})
    return _IX


def in_bbox(minx, miny, maxx, maxy, limit=5000, src=None):
    """Footprints intersecting a lon/lat box; refuses views over MAX_BBOX_DEG2."""
    import geopandas as gpd
    if (maxx - minx) * (maxy - miny) > MAX_BBOX_DEG2:
        raise ValueError("view too large for building outlines: zoom in (max about 5 x 5 km)")
    gdf = gpd.read_file(src or FOOTPRINTS, bbox=(minx, miny, maxx, maxy))
    if len(gdf) > limit:
        gdf = gdf.iloc[:limit]
    return with_ids(gdf)


def by_id(bid, src=None):
    """One footprint (GeoDataFrame row) or None."""
    import geopandas as gpd
    ix = index(src)
    if ix is None or bid not in ix[3]:
        return None
    i = ix[3][bid]
    lon, lat = float(ix[1][i]), float(ix[2][i])
    d = 0.0005
    g = with_ids(gpd.read_file(src or FOOTPRINTS, bbox=(lon - d, lat - d, lon + d, lat + d)))
    hit = g[g.building_id == bid]
    return hit.iloc[0] if len(hit) else None


def at_point(lon, lat, src=None):
    """The footprint containing a clicked point, or None."""
    import geopandas as gpd
    from shapely.geometry import Point
    d = 0.0003
    g = gpd.read_file(src or FOOTPRINTS, bbox=(lon - d, lat - d, lon + d, lat + d))
    if not len(g):
        return None
    g = with_ids(g)
    hit = g[g.contains(Point(lon, lat))]
    return hit.iloc[0] if len(hit) else None


if __name__ == "__main__":
    ids, lon, lat = build_index()
    print(f"{len(ids)} building IDs, {len(set(ids))} unique -> {INDEX}")
