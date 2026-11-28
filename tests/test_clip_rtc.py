"""
clip_rtc.py: crop HyP3 RTC zips to the AOI so the disk only holds a few MB
per date instead of a full scene, and so preprocess.py can find the bands
(hyp3_sdk leaves products zipped).

The key check: preprocessing the cropped files gives the same result inside
the AOI as preprocessing the full scene, so cropping saves space without
changing any detection.
"""
import zipfile

import geopandas as gpd
import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import box

import clip_rtc
import preprocess

CRS = "EPSG:32643"
RES = 20.0
X0, Y0 = 300_000.0, 3_740_000.0
SIZE = 300  # 6 km x 6 km "scene"
PRODUCT = "S1A_IW_20240105T011200_DVP_RTC20_G_gpuned_ABCD"


def _make_scene(folder, seed=0):
    """Write a full-size speckled VV/VH scene into folder/PRODUCT/. Returns that dir."""
    rng = np.random.default_rng(seed)
    d = folder / PRODUCT
    d.mkdir(parents=True, exist_ok=True)
    for pol, mean in (("VV", 0.1), ("VH", 0.02)):
        data = rng.gamma(4.0, mean / 4.0, size=(SIZE, SIZE)).astype("float32")
        with rasterio.open(d / f"{PRODUCT}_{pol}.tif", "w", driver="GTiff", height=SIZE, width=SIZE,
                           count=1, dtype="float32", crs=CRS,
                           transform=from_origin(X0, Y0, RES, RES), nodata=0) as dst:
            dst.write(data, 1)
    (d / f"{PRODUCT}.README.md.txt").write_text("readme")
    return d


def _zip_dir(d, zip_path):
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zf:
        for f in d.iterdir():
            zf.write(f, f"{d.name}/{f.name}")
    return zip_path


def _aoi(xmin, ymin, xmax, ymax):
    return gpd.GeoSeries([box(xmin, ymin, xmax, ymax)], crs=CRS).to_crs("EPSG:4326").iloc[0]


# AOI: 2 km x 1.5 km in the middle of the 6 km scene
AOI = _aoi(X0 + 2000, Y0 - 4000, X0 + 4000, Y0 - 2500)


@pytest.fixture
def scene_zip(tmp_path):
    src = _make_scene(tmp_path / "full")
    raw = tmp_path / "raw"
    raw.mkdir()
    return src, _zip_dir(src, raw / f"{PRODUCT}.zip"), raw


def test_crops_to_aoi_plus_buffer_and_deletes_zip(scene_zip):
    _, z, raw = scene_zip
    out = clip_rtc.shrink_product_zip(z, raw, AOI, buffer_m=1000)

    assert not z.exists()
    assert set(out) == {"VV", "VH"}
    for p in out.values():
        assert p.parent == raw / PRODUCT
        with rasterio.open(p) as r:
            # 2 km + 2 x 1 km buffer = 4 km = 200 px wide; 1.5 km + 2 km = 175 px high
            # (AOI went through EPSG:4326 and back, so allow a pixel or two).
            assert abs(r.width - 200) <= 2 and abs(r.height - 175) <= 2
            assert str(r.crs) == CRS and r.res == (RES, RES)


def test_values_are_unchanged(scene_zip):
    src, z, raw = scene_zip
    out = clip_rtc.shrink_product_zip(z, raw, AOI)
    with rasterio.open(out["VH"]) as small, rasterio.open(src / f"{PRODUCT}_VH.tif") as full:
        win = full.window(*small.bounds)
        np.testing.assert_array_equal(small.read(1), full.read(1, window=win.round_offsets().round_lengths()))


def test_preprocess_finds_cropped_bands(scene_zip):
    _, z, raw = scene_zip
    clip_rtc.shrink_product_zip(z, raw, AOI)
    scenes = preprocess.find_rtc_band_files(raw)
    assert len(scenes) == 1 and scenes[0]["date"] == "20240105"


def test_cropping_does_not_change_preprocessed_result(scene_zip, tmp_path):
    src, z, raw = scene_zip
    clip_rtc.shrink_product_zip(z, raw, AOI)

    full = preprocess.process_date("20240105", preprocess.find_rtc_band_files(src.parent), AOI,
                                   tmp_path / "pp_full")
    small = preprocess.process_date("20240105", preprocess.find_rtc_band_files(raw), AOI,
                                    tmp_path / "pp_small")
    for pol in ("VV", "VH"):
        with rasterio.open(full[pol]) as a, rasterio.open(small[pol]) as b:
            assert a.transform == b.transform and a.shape == b.shape
            np.testing.assert_allclose(a.read(1), b.read(1), atol=1e-4)


def test_frame_outside_aoi_is_skipped(scene_zip):
    _, z, raw = scene_zip
    far = _aoi(X0 + 50_000, Y0 - 3000, X0 + 52_000, Y0 - 1000)
    assert clip_rtc.shrink_product_zip(z, raw, far) == {}
    assert not (raw / PRODUCT).exists()


def test_zip_without_bands_is_refused_and_kept(tmp_path):
    z = tmp_path / "junk.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("x/readme.txt", "nothing here")
    with pytest.raises(ValueError):
        clip_rtc.shrink_product_zip(z, tmp_path, AOI)
    assert z.exists()


def test_shrink_all_handles_folder(scene_zip):
    _, z, raw = scene_zip
    assert clip_rtc.shrink_all(raw, AOI) == 1
    assert not z.exists() and len(preprocess.find_rtc_band_files(raw)) == 1


def test_shrink_all_skips_half_downloaded_zip(scene_zip):
    _, z, raw = scene_zip
    (raw / "partial.zip").write_bytes(b"PK\x03\x04 truncated")
    assert clip_rtc.shrink_all(raw, AOI) == 2
    assert (raw / "partial.zip").exists() and not z.exists()
