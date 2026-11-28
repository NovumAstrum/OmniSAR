"""Building IDs and lookups on a tiny synthetic footprint file."""
import geopandas as gpd
import pytest
from shapely.geometry import box

import buildings

D = 0.0001                                  # ~10 m


def _footprints():
    geoms = [box(73.0164, 33.6565, 73.0164 + D, 33.6565 + D),
             box(73.0170, 33.6565, 73.0170 + 2 * D, 33.6565 + D),
             box(73.0180, 33.6570, 73.0180 + D, 33.6570 + D)]
    return gpd.GeoDataFrame(geometry=geoms, crs=4326)


@pytest.fixture
def gpkg(tmp_path, monkeypatch):
    p = tmp_path / "b.gpkg"
    _footprints().to_file(p, driver="GPKG")
    monkeypatch.setattr(buildings, "FOOTPRINTS", p)
    monkeypatch.setattr(buildings, "INDEX", tmp_path / "b_index.npz")
    monkeypatch.setattr(buildings, "_IX", None)
    return p


def test_ids_are_stable_and_distinct():
    a = buildings.building_id(73.0164, 33.6565)
    assert a == buildings.building_id(73.0164, 33.6565) and a.startswith("B-") and len(a) == 12
    assert a != buildings.building_id(73.016401, 33.6565)


def test_with_ids_adds_area_and_centroid():
    g = buildings.with_ids(_footprints())
    assert list(g.columns) == ["building_id", "geometry", "area_m2", "lon", "lat"]
    assert g.building_id.is_unique
    assert 80 < g.area_m2.iloc[0] < 110                      # ~9.3 x 11.1 m
    assert abs(g.lon.iloc[0] - (73.0164 + D / 2)) < 1e-6


def test_big_views_are_refused_before_reading():
    with pytest.raises(ValueError, match="zoom in"):
        buildings.in_bbox(72.9, 33.6, 73.1, 33.8, src="/nonexistent.gpkg")


def test_index_by_id_and_click(gpkg):
    ids, lon, lat, lookup = buildings.index()
    assert len(ids) == 3 and buildings.INDEX.exists()
    hit = buildings.by_id(ids[1])
    assert hit is not None and hit.building_id == ids[1] and 190 < hit.area_m2 < 220
    assert buildings.by_id("B-0000000000") is None
    assert buildings.at_point(73.0164 + D / 2, 33.6565 + D / 2).building_id == ids[0]
    assert buildings.at_point(73.0175, 33.6575) is None


def test_view_returns_only_what_is_in_it(gpkg):
    g = buildings.in_bbox(73.0160, 33.6560, 73.0175, 33.6568)
    assert len(g) == 2
