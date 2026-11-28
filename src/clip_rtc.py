"""
Shrink HyP3 RTC downloads to the AOI as soon as they arrive.

Why: a full Sentinel-1 RTC scene covers about 250 x 170 km and is several
hundred MB per date, but the park is about 30 x 15 km. Keeping whole scenes
for 2+ years of dates needs tens of GB. This reads the VV and VH GeoTIFFs
straight out of the downloaded .zip (no full extraction), keeps only a box
around the AOI plus a buffer, writes them compressed, and deletes the zip.
Each date then takes a few MB, and the disk never holds more than one full
scene at a time.

It also fixes a gap: hyp3_sdk's download_files() leaves products zipped, and
preprocess.py looks for *_VV.tif / *_VH.tif files, so it found nothing.

Output layout matches what preprocess.find_rtc_band_files() expects:
    data/raw_rtc/<product name>/<product name>_VV.tif  (and _VH.tif)

Values are untouched (linear power, original grid and CRS); only the extent
shrinks. The buffer keeps context for the Lee filter at the AOI edge.

Run standalone to shrink zips already sitting in data/raw_rtc/:
    python src/clip_rtc.py
"""
import zipfile
from pathlib import Path

import geopandas as gpd
import rasterio
from rasterio.windows import from_bounds

import config

BUFFER_M = 1000  # metres around the AOI; Lee window is 5 px x 20 m = 100 m
POLS = ("VV", "VH")


def _aoi_geom(aoi_geom_4326=None):
    """Default crop area: ICT + park (config.load_crop_area), not just the park,
    so urban sites and later all-Islamabad runs need no second download."""
    if aoi_geom_4326 is not None:
        return aoi_geom_4326
    return config.load_crop_area()


def clip_band(src_path, dst_path, aoi_geom_4326, buffer_m=BUFFER_M):
    """
    Crop one GeoTIFF (any GDAL path, e.g. /vsizip/...) to the AOI bounds plus
    a buffer. Returns dst_path, or None if the frame does not touch the AOI.
    """
    with rasterio.open(src_path) as src:
        aoi = gpd.GeoSeries([aoi_geom_4326], crs="EPSG:4326").to_crs(src.crs)
        minx, miny, maxx, maxy = aoi.buffer(buffer_m).total_bounds
        b = src.bounds
        minx, miny = max(minx, b.left), max(miny, b.bottom)
        maxx, maxy = min(maxx, b.right), min(maxy, b.top)
        if minx >= maxx or miny >= maxy:
            return None

        window = from_bounds(minx, miny, maxx, maxy, transform=src.transform)
        window = window.round_offsets().round_lengths()
        data = src.read(1, window=window)
        profile = src.profile.copy()
        profile.update(
            driver="GTiff", height=data.shape[0], width=data.shape[1],
            transform=src.window_transform(window),
            compress="deflate", predictor=3 if data.dtype.kind == "f" else 2,
            tiled=True, blockxsize=256, blockysize=256, BIGTIFF="IF_SAFER",
        )
        if data.shape[0] < 256 or data.shape[1] < 256:
            profile.update(tiled=False)
            profile.pop("blockxsize", None)
            profile.pop("blockysize", None)

    dst_path = Path(dst_path)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst_path.with_suffix(".part.tif")
    with rasterio.open(tmp, "w", **profile) as dst:
        dst.write(data, 1)
    tmp.replace(dst_path)
    return dst_path


def shrink_product_zip(zip_path, out_dir=None, aoi_geom_4326=None, buffer_m=BUFFER_M,
                       delete_zip=True):
    """
    Pull the VV and VH bands out of one HyP3 RTC .zip, cropped to the AOI.
    Deletes the zip only after both bands are written. Returns
    {pol: path} or {} if the frame misses the AOI (zip is then deleted too,
    since it holds nothing we can use).
    """
    zip_path = Path(zip_path)
    out_dir = Path(out_dir or zip_path.parent)
    aoi_geom_4326 = _aoi_geom(aoi_geom_4326)

    with zipfile.ZipFile(zip_path) as zf:
        members = {pol: next((n for n in zf.namelist() if n.endswith(f"_{pol}.tif")), None)
                   for pol in POLS}
    missing = [p for p, m in members.items() if m is None]
    if missing:
        raise ValueError(f"{zip_path.name}: no {'/'.join(missing)} band inside; not an RTC dual-pol product?")

    written = {}
    for pol, member in members.items():
        name = Path(member).name
        product = Path(member).parent.name or zip_path.stem
        out = clip_band(f"/vsizip/{zip_path.resolve()}/{member}",
                        out_dir / product / name, aoi_geom_4326, buffer_m)
        if out is None:
            print(f"  {zip_path.name}: frame does not cover the AOI, skipped")
            written = {}
            break
        written[pol] = out

    if delete_zip:
        zip_path.unlink()
    return written


def shrink_all(raw_dir=None, aoi_geom_4326=None):
    """Shrink every .zip in raw_dir. Safe to re-run."""
    raw_dir = Path(raw_dir or config.RAW_RTC_DIR)
    aoi_geom_4326 = _aoi_geom(aoi_geom_4326)
    zips = sorted(raw_dir.glob("*.zip"))
    for z in zips:
        mb = z.stat().st_size / 1e6
        if not zipfile.is_zipfile(z):
            # Left behind by an interrupted download; submit_hyp3.py downloads it again.
            print(f"  {z.name}: incomplete download ({mb:,.0f} MB), skipped")
            continue
        out = shrink_product_zip(z, raw_dir, aoi_geom_4326)
        if out:
            kept = sum(p.stat().st_size for p in out.values()) / 1e6
            print(f"  {z.name}: {mb:,.0f} MB -> {kept:,.1f} MB")
    return len(zips)


if __name__ == "__main__":
    n = shrink_all()
    print(f"Processed {n} zip(s) in {config.RAW_RTC_DIR}")
