"""
Fix 5 (repo issue: AOI is hand-traced; about 13% off the official 17,386 ha).

The real boundary has to come from an authoritative file (WDPA ID 837) that
the user downloads. These tests pin the area check and the import tool, and
one guard test fails loudly once the AOI is fixed so the xfail is removed.
"""
import geopandas as gpd
import pytest
from shapely.geometry import Point, box

import aoi_tools
import config


def _square_ha(ha, x0=73.0, y0=33.7):
    """A UTM-43N square of the given area, returned in EPSG:4326."""
    side = (ha * 10_000) ** 0.5
    utm = gpd.GeoSeries([Point(x0, y0)], crs="EPSG:4326").to_crs("EPSG:32643").iloc[0]
    sq = box(utm.x, utm.y, utm.x + side, utm.y + side)
    return gpd.GeoDataFrame(geometry=[sq], crs="EPSG:32643").to_crs("EPSG:4326")


def test_area_ha_is_accurate():
    assert aoi_tools.area_ha(_square_ha(17386)) == pytest.approx(17386, rel=0.01)


def test_check_flags_a_13_percent_short_aoi():
    _, rel, ok = aoi_tools.check_aoi(_square_ha(15050))
    assert rel == pytest.approx(-0.134, abs=0.01)
    assert not ok


@pytest.mark.xfail(strict=True, reason=(
    "Known, accepted: the AOI is the OSM park outline (relation 5755518, 8,602 ha), "
    "the forested Margalla ridge only. The official 17,386 ha also counts Rawal Lake and "
    "Shakarparian, and no boundary matching it is public (WDPA 837's polygon is 9,912 ha). "
    "Report hectares as 'within the OSM park boundary'. If an official boundary turns up "
    "and passes this check, strict xfail fails -- delete this marker then."))
def test_current_aoi_matches_official_area():
    _, _, ok = aoi_tools.check_aoi(config.load_aoi())
    assert ok


@pytest.fixture
def wdpa_file(tmp_path):
    gdf = gpd.GeoDataFrame(
        {"WDPAID": [837.0, 999.0], "NAME": ["Margalla Hills", "Other"]},
        geometry=[_square_ha(17200).geometry.iloc[0], _square_ha(500, 74.0).geometry.iloc[0]],
        crs="EPSG:4326",
    )
    path = tmp_path / "wdpa.gpkg"
    gdf.to_file(path, driver="GPKG")
    return path


def test_import_selects_park_and_backs_up_old_aoi(wdpa_file, tmp_path):
    aoi_path = tmp_path / "aoi_margalla.geojson"
    _square_ha(15050).to_file(aoi_path, driver="GeoJSON")

    aoi_tools.import_aoi(wdpa_file, 837, aoi_path=aoi_path)

    new = gpd.read_file(aoi_path)
    assert aoi_tools.area_ha(new) == pytest.approx(17200, rel=0.01)
    assert "WDPA ID 837" in new.loc[0, "source"]
    backup = tmp_path / "aoi_margalla_handtraced_backup.geojson"
    assert aoi_tools.area_ha(gpd.read_file(backup)) == pytest.approx(15050, rel=0.01)


def test_import_refuses_out_of_tolerance_without_force(tmp_path):
    path = tmp_path / "wdpa.geojson"
    gdf = _square_ha(12605)
    gdf["WDPAID"] = 837
    gdf.to_file(path, driver="GeoJSON")
    with pytest.raises(ValueError, match="off the official area"):
        aoi_tools.import_aoi(path, 837, aoi_path=tmp_path / "aoi.geojson")
    assert not (tmp_path / "aoi.geojson").exists()


def test_import_refuses_point_only_record(tmp_path):
    path = tmp_path / "wdpa_points.geojson"
    gpd.GeoDataFrame({"WDPAID": [837]}, geometry=[Point(73.0, 33.7)], crs="EPSG:4326").to_file(path)
    with pytest.raises(ValueError, match="no polygon"):
        aoi_tools.load_wdpa_polygon(path, 837)


def test_import_refuses_missing_id(wdpa_file):
    with pytest.raises(ValueError, match="No feature"):
        aoi_tools.load_wdpa_polygon(wdpa_file, 12345)
