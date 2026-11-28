"""zones.py: station filtering and illustrative zone geometry (no network)."""
from shapely.geometry import Polygon, box

import zones


def _el(name, lon=73.0, lat=33.7, **tags):
    return {"type": "node", "lon": lon, "lat": lat, "tags": {"amenity": "police", "name": name, **tags}}


def test_only_territorial_police_stations_are_kept():
    osm = {"elements": [_el("Margalla Police Station", 73.01), _el("تھانہ کوہسار", 73.02),
                        _el("Police checkpoint", 73.03), _el("Traffic Police Office", 73.04),
                        _el("Rescue 15", 73.05), _el("Police Station Special Branch", 73.06),
                        _el("Women Police Station", 73.07), _el("Unnamed post", 73.08, police="station"),
                        _el("Margalla Police Station", 73.0101)]}      # duplicate location
    names = [n for n, _, _ in zones.police_stations(osm)]
    assert names == ["Margalla Police Station", "تھانہ کوہسار", "Unnamed post"]


def test_voronoi_cells_tile_the_boundary_one_per_station():
    boundary = box(0, 0, 1000, 1000)
    cells = zones.voronoi_cells([(100, 100), (900, 100), (500, 900)], boundary)
    assert len(cells) == 3
    assert abs(sum(c.area for c in cells) - boundary.area) < 1e-6
    assert cells[0].contains(box(90, 90, 110, 110)) and cells[2].contains(box(490, 890, 510, 910))


def test_forest_beats_cover_the_park_exactly():
    park = Polygon([(0, 0), (400, 0), (400, 100), (0, 100)])
    beats = zones.forest_beats(park, n=4)
    assert len(beats) == 4 and all(abs(b.area - 10_000) < 1e-6 for b in beats)


def test_generic_station_names_get_a_location_label():
    osm = {"elements": [_el("police station", 73.0123, 33.6543), _el("police station mandi", 73.1, 33.6)]}
    names = [n for n, _, _ in zones.police_stations(osm)]
    assert names == ["Police station at 33.654N 73.012E (unnamed in OSM)", "police station mandi"]
