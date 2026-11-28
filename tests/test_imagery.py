"""Map image layers: warping, encoding, and the cache's checks on URL-given names."""
import io
import json

import numpy as np
import pytest
from rasterio.crs import CRS
from rasterio.transform import from_origin

import imagery

UTM = CRS.from_epsg(32643)
TR = from_origin(300_000, 3_730_000, 20, 20)        # ~33.70N 72.86E, 20 m pixels


def test_warp_keeps_no_data_and_bounds_cover_the_grid():
    from pyproj import Transformer
    a = np.full((50, 60), -15.0, "float32")
    a[:, :10] = np.nan
    (w,), dtr, shape = imagery._warp([a], TR, UTM)
    assert w.shape == shape and np.isnan(w).any() and np.isfinite(w).any()
    (s, west), (n, e) = imagery._bounds_of(dtr, shape)
    to_ll = Transformer.from_crs(UTM, 4326, always_xy=True)
    lon0, lat0 = to_ll.transform(300_000, 3_730_000 - 50 * 20)
    lon1, lat1 = to_ll.transform(300_000 + 60 * 20, 3_730_000)
    assert s <= lat0 + 1e-4 and n >= lat1 - 1e-4 and west <= lon0 + 1e-4 and e >= lon1 - 1e-4
    assert n - s < 0.02 and e - west < 0.02


def test_encode_is_webp_with_alpha():
    from PIL import Image
    rgb = np.zeros((4, 4, 3), "uint8")
    alpha = np.full((4, 4), 255, "uint8")
    alpha[0, 0] = 0
    data = imagery._encode(rgb, alpha)
    assert data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    img = Image.open(io.BytesIO(data))
    assert img.mode == "RGBA" and img.getpixel((0, 0))[3] == 0 and img.getpixel((3, 3))[3] == 255


@pytest.mark.parametrize("area, sensor, day, kind", [("mars", "s1", "2024-01-01", "VV"),
                                                     ("park", "s3", "2024-01-01", "VV"),
                                                     ("park", "s1", "2024-01-01", "../../x"),
                                                     ("park", "s2", "2024-01-01", "VV"),
                                                     ("park", "s1", "../2024-01-01", "VV"),
                                                     ("park", "s1", "20240101", "VV")])
def test_bad_names_are_refused_before_touching_files(tmp_path, area, sensor, day, kind):
    with pytest.raises(KeyError):
        imagery.get(area, sensor, day, kind, cache_dir=tmp_path)
    assert not any(tmp_path.iterdir())


def test_cached_images_are_served_without_rendering(tmp_path, monkeypatch):
    d = tmp_path / "park"
    d.mkdir()
    (d / "s1_2024-01-01_VV.webp").write_bytes(b"cached")
    (d / "s1_2024-01-01_VV.json").write_text(json.dumps({"bounds": [[33.6, 72.8], [33.8, 73.1]]}))

    def boom(*a, **k):
        raise AssertionError("rendered although cached")

    monkeypatch.setattr(imagery, "render_s1", boom)
    assert imagery.get("park", "s1", "2024-01-01", "VV", cache_dir=tmp_path) == (b"cached", [[33.6, 72.8], [33.8, 73.1]])


def test_new_images_are_cached(tmp_path, monkeypatch):
    calls = []

    def fake(area, day, kind):
        calls.append((area, day, kind))
        return b"img", [[1, 2], [3, 4]]

    monkeypatch.setattr(imagery, "render_s2", fake)
    for _ in range(2):
        assert imagery.get("urban", "s2", "2025-11-20", "ndvi", cache_dir=tmp_path) == (b"img", [[1, 2], [3, 4]])
    assert calls == [("urban", "2025-11-20", "ndvi")]
