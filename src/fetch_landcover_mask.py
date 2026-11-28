"""
Fetch a static a-priori forest mask for the AOI from ESA WorldCover (10m,
2021 epoch -- the latest available full-coverage global product), clipped
to our AOI.

Why we need this at all: without it, change detection would flag backscatter
drops on farmland (seasonal), water level changes, and bare soil moisture
swings as "deforestation." Masking to "was this pixel forest in the first
place" per WorldCover eliminates most of that class of false positive before
we even run change detection.

WorldCover class 10 = "Tree cover". We build a binary mask: 1 = forest,
0 = everything else.

ESA WorldCover is distributed via a public AWS S3 bucket as Cloud-Optimized
GeoTIFFs, indexed by 3x3-degree tiles -- no auth required.

Run standalone:
    python src/fetch_landcover_mask.py
"""
import math
from pathlib import Path

import numpy as np
import rasterio
from rasterio.mask import mask
from rasterio.merge import merge
import geopandas as gpd

import config

WORLDCOVER_BASE_URL = (
    "https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/map"
)
TREE_COVER_CLASS = 10


def worldcover_tile_name(lon, lat):
    """
    ESA WorldCover tiles are named by their SW corner, snapped to a 3-degree
    grid, e.g. 'N33E072' for a tile covering roughly 33-36N, 72-75E.
    """
    lat_tile = int(math.floor(lat / 3) * 3)
    lon_tile = int(math.floor(lon / 3) * 3)
    lat_prefix = "N" if lat_tile >= 0 else "S"
    lon_prefix = "E" if lon_tile >= 0 else "W"
    return f"{lat_prefix}{abs(lat_tile):02d}{lon_prefix}{abs(lon_tile):03d}"


def get_required_tiles(aoi_gdf):
    """Determine which WorldCover tile(s) the AOI bounding box overlaps."""
    minx, miny, maxx, maxy = aoi_gdf.total_bounds
    tiles = set()
    # sample corners + a coarse grid in case AOI spans a tile boundary
    for lon in np.linspace(minx, maxx, 5):
        for lat in np.linspace(miny, maxy, 5):
            tiles.add(worldcover_tile_name(lon, lat))
    return sorted(tiles)


def download_worldcover_tiles(tiles, out_dir):
    import urllib.request

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []

    for tile in tiles:
        filename = f"ESA_WorldCover_10m_2021_v200_{tile}_Map.tif"
        url = f"{WORLDCOVER_BASE_URL}/{filename}"
        out_path = out_dir / filename

        if out_path.exists():
            print(f"  {filename} already downloaded, skipping")
        else:
            print(f"  downloading {url}")
            try:
                urllib.request.urlretrieve(url, out_path)
            except Exception as e:
                print(f"  FAILED to download tile {tile}: {e}")
                print("  Check that the tile name is correct for your AOI's location, "
                      "or download manually from https://esa-worldcover.org/en/data-access")
                continue

        paths.append(out_path)

    return paths


def build_forest_mask(aoi_gdf=None, out_path=None):
    aoi_gdf = aoi_gdf if aoi_gdf is not None else config.load_aoi()
    out_path = out_path or config.FOREST_MASK_PATH
    tile_dir = config.REFERENCE_DIR / "worldcover_tiles"

    tiles = get_required_tiles(aoi_gdf)
    print(f"AOI requires WorldCover tile(s): {tiles}")

    tile_paths = download_worldcover_tiles(tiles, tile_dir)
    if not tile_paths:
        raise RuntimeError("No WorldCover tiles downloaded -- cannot build forest mask.")

    srcs = [rasterio.open(p) for p in tile_paths]
    mosaic_crs = srcs[0].crs
    # Read only the AOI's window (plus a margin), not the whole 3x3 degree
    # tile: the full tile is ~1.3 billion pixels (~1.3 GB in memory and as a
    # temp file) for an AOI of a few hundred thousand.
    minx, miny, maxx, maxy = aoi_gdf.to_crs(mosaic_crs).total_bounds
    pad = 0.01 if mosaic_crs.is_geographic else 1000
    mosaic, mosaic_transform = merge(srcs, bounds=(minx - pad, miny - pad, maxx + pad, maxy + pad))
    for s in srcs:
        s.close()

    # Write mosaic to a temp in-memory-like file so we can use rasterio.mask on it
    profile = {
        "driver": "GTiff",
        "height": mosaic.shape[1],
        "width": mosaic.shape[2],
        "count": 1,
        "dtype": mosaic.dtype,
        "crs": mosaic_crs,
        "transform": mosaic_transform,
    }
    tmp_mosaic_path = tile_dir / "_mosaic_tmp.tif"
    with rasterio.open(tmp_mosaic_path, "w", **profile) as dst:
        dst.write(mosaic[0], 1)

    # Clip mosaic to AOI
    aoi_proj = aoi_gdf.to_crs(mosaic_crs)
    with rasterio.open(tmp_mosaic_path) as src:
        clipped, clipped_transform = mask(src, aoi_proj.geometry, crop=True)
        out_profile = src.profile.copy()

    landcover = clipped[0]
    forest_mask = (landcover == TREE_COVER_CLASS).astype("uint8")

    out_profile.update({
        "height": forest_mask.shape[0],
        "width": forest_mask.shape[1],
        "transform": clipped_transform,
        "dtype": "uint8",
        "count": 1,
        "nodata": 0,
    })

    config.REFERENCE_DIR.mkdir(parents=True, exist_ok=True)
    with rasterio.open(out_path, "w", **out_profile) as dst:
        dst.write(forest_mask, 1)

    forest_frac = forest_mask.mean()
    print(f"Forest mask written to {out_path}")
    print(f"  {forest_frac:.1%} of AOI pixels classified as tree cover (WorldCover 2021)")

    tmp_mosaic_path.unlink(missing_ok=True)

    return out_path


if __name__ == "__main__":
    build_forest_mask()
