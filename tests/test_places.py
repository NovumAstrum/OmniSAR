"""OpenStreetMap place labels on synthetic places (no network, no cache file)."""
import pytest
from shapely.geometry import box

import places

LAT, LON = 33.69, 73.03
M_PER_DEG_LON = 111_320 * 0.8320            # cos(33.69 deg)


def _east(metres):
    return LON + metres / M_PER_DEG_LON


ITEMS = [("place", "suburb", "G-9", LON, LAT),
         ("place", "neighbourhood", "G-9/4", _east(300), LAT),
         ("place", "city", "Islamabad", LON, LAT),
         ("landmark", "university", "FAST-NUCES", _east(350), LAT)]


@pytest.fixture
def ix():
    return places.Index(ITEMS)


def test_smaller_place_wins_when_close(ix):
    d = ix.describe(LAT, LON)                      # on top of G-9 and Islamabad, 300 m from G-9/4
    assert d["place"] == "G-9/4" and d["place_m"] == 300


def test_bigger_place_wins_when_the_small_one_is_far(ix):
    d = places.Index([ITEMS[0], ("place", "neighbourhood", "G-9/4", _east(2000), LAT)]).describe(LAT, LON)
    assert d["place"] == "G-9"


def test_landmark_only_when_close(ix):
    near = ix.describe(LAT, _east(300))
    assert near["landmark"] == "FAST-NUCES" and near["label"] == "G-9/4, near FAST-NUCES"
    far = ix.describe(LAT, _east(-400))            # 750 m from the landmark
    assert far["landmark"] is None and far["label"] == "G-9/4"


def test_open_country_has_no_label(ix):
    d = ix.describe(LAT, _east(10_000))
    assert d == {"place": None, "place_m": None, "landmark": None, "landmark_m": None, "area": None, "label": None}


def test_park_label_starts_with_the_park():
    park = box(_east(-1000), LAT - 0.01, _east(1000), LAT + 0.01)
    d = places.Index(ITEMS, [(places.PARK_NAME, park)]).describe(LAT, _east(320))
    assert d["area"] == places.PARK_NAME and d["label"] == f"{places.PARK_NAME}, near FAST-NUCES"


def test_landmark_named_like_the_place_is_not_repeated():
    d = places.Index([("place", "suburb", "F-9", LON, LAT), ("landmark", "park", "F-9", LON, LAT)]).describe(LAT, LON)
    assert d["label"] == "F-9"


def test_parse_nodes_ways_english_names_and_unnamed():
    osm = {"elements": [
        {"type": "node", "lon": 73.0, "lat": 33.6, "tags": {"place": "suburb", "name": "جی نائن", "name:en": "G-9"}},
        {"type": "way", "center": {"lon": 73.1, "lat": 33.7}, "tags": {"amenity": "university", "name": "FAST"}},
        {"type": "node", "lon": 73.2, "lat": 33.8, "tags": {"place": "suburb"}},
        {"type": "node", "lon": 73.2, "lat": 33.8, "tags": {"shop": "bakery", "name": "Not a landmark"}}]}
    assert places.parse(osm) == [("place", "suburb", "G-9", 73.0, 33.6), ("landmark", "university", "FAST", 73.1, 33.7)]


def test_describe_without_data_is_all_none(monkeypatch):
    monkeypatch.setattr(places, "index", lambda *a, **k: None)
    assert places.describe(LAT, LON)["label"] is None


def test_failed_overpass_answers_are_not_cached(tmp_path, monkeypatch):
    import requests

    import zones

    class Answer:
        def raise_for_status(self):
            pass

        def json(self):
            return {"elements": [], "remark": "runtime error: Query timed out"}

    monkeypatch.setattr(requests, "post", lambda *a, **k: Answer())
    monkeypatch.setattr(zones, "OVERPASS", ["https://example.invalid/api"])
    monkeypatch.setattr(places, "EXTRA_MIRRORS", [])
    monkeypatch.setattr(places, "ROUNDS", 1)
    cache = tmp_path / "osm.json"
    with pytest.raises(RuntimeError):
        places.fetch(cache)
    assert not cache.exists()
