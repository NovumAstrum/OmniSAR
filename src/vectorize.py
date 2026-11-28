"""
Vectorization: turn the classified loss raster into dated vector features
(polygons + their outline boundaries) for map overlay.

This is the module behind your "boundary lines over vegetation, like the
front-line lines on occupied-territory maps" request. The idea:

  - Instead of just shading lost-forest pixels as a heatmap, we trace the
    OUTLINE of each contiguous loss patch as a polygon/line.
  - Each feature carries a `date_detected` property, so a web map can filter
    or animate "show me the loss boundary as of March 2024" vs "as of now" --
    same interaction pattern as sequential front-line maps.
  - We also emit a cumulative "current forest extent" boundary (the inverse:
    outline of what's STILL forest), which is the steady reference line
    against which new loss boundaries appear, echoing how territory maps
    show a stable line plus incremental changes.

Run standalone (after change_detect.py has produced loss_raster.tif):
    python src/vectorize.py

Output (all in data/vectors/):
  loss_polygons.geojson   -- filled polygons per loss event, dated
  loss_outlines.geojson   -- just the boundary lines of those polygons
  forest_extent.geojson   -- current remaining-forest boundary (from the
                              forest mask minus all confirmed loss)
"""
import numpy as np
import pandas as pd
import rasterio
from rasterio.features import shapes
import geopandas as gpd
from shapely.geometry import shape as shapely_shape

import config


def raster_to_dated_polygons(loss_raster_path, time_index, simplify_tolerance=None):
    """
    Convert the loss_raster.tif (pixel values = time-index of first confirmed
    loss, or -1 for no loss) into a GeoDataFrame of polygons, one row per
    contiguous same-date-index blob, each tagged with its detected date.
    """
    with rasterio.open(loss_raster_path) as src:
        arr = src.read(1)
        transform = src.transform
        crs = src.crs

    records = []
    # rasterio.features.shapes groups by identical pixel value automatically,
    # which conveniently gives us one polygon per (contiguous-region, date-index)
    # combination for free.
    for geom, value in shapes(arr, mask=(arr >= 0), transform=transform):
        value = int(value)
        poly = shapely_shape(geom)
        if simplify_tolerance:
            poly = poly.simplify(simplify_tolerance, preserve_topology=True)
        records.append({
            "date_detected": time_index[value].date().isoformat(),
            "time_index": value,
            "geometry": poly,
        })

    gdf = gpd.GeoDataFrame(records, crs=crs)
    return gdf


def compute_areas_ha(gdf):
    """Add a geodesic-accurate area_ha column (reprojects to an equal-area CRS)."""
    # EPSG:6933 is a global equal-area projection -- appropriate for area
    # calculations anywhere, avoiding the distortion of computing area
    # directly in a lat/lon or even most UTM zones at scale.
    gdf_ea = gdf.to_crs("EPSG:6933")
    gdf = gdf.copy()
    gdf["area_ha"] = gdf_ea.geometry.area / 10_000
    return gdf


def build_outlines(gdf):
    """Extract just the boundary lines from filled polygons -- the 'front line' view."""
    outlines = gdf.copy()
    outlines["geometry"] = outlines.geometry.boundary
    return outlines


def build_forest_extent(forest_mask_path, loss_raster_path, simplify_tolerance=None):
    """
    Current remaining-forest boundary: forest mask pixels MINUS confirmed-loss
    pixels, vectorized into one boundary layer. This is the stable reference
    line that loss events get drawn against.
    """
    import rioxarray
    from change_detect import align_forest_mask

    with rasterio.open(forest_mask_path) as src:
        forest_raw, f_transform, f_crs = src.read(1), src.transform, src.crs

    # The forest mask is on WorldCover's 10 m lon/lat grid, the loss raster on
    # the 20 m UTM cube grid: put the mask on the loss grid first (same
    # majority rule as detection). Combining them directly crashed on the
    # first real run (2026-11-23: shapes (1099, 2966) vs (492, 1145)).
    target = rioxarray.open_rasterio(loss_raster_path).squeeze("band", drop=True)
    loss = target.values
    transform, crs = target.rio.transform(), target.rio.crs
    forest = align_forest_mask(forest_raw, f_transform, f_crs, target).values

    remaining_forest = (forest > 0) & (loss < 0)

    records = []
    for geom, value in shapes(remaining_forest.astype("uint8"), mask=remaining_forest, transform=transform):
        poly = shapely_shape(geom)
        if simplify_tolerance:
            poly = poly.simplify(simplify_tolerance, preserve_topology=True)
        records.append({"geometry": poly})

    gdf = gpd.GeoDataFrame(records, crs=crs)
    return gdf


def run_vectorization():
    """
    Vectorize loss_raster.tif into the three web-map GeoJSON layers.

    All paths come from config (absolute, anchored on the project root), so
    this works the same whatever the current working directory is. The
    pipeline runner calls this function directly instead of launching
    `python vectorize.py` in a subprocess with cwd="src", which broke when
    the pipeline was started from inside src/.
    """
    loss_raster_path = config.VECTORS_DIR / "loss_raster.tif"
    if not loss_raster_path.exists():
        raise FileNotFoundError(f"{loss_raster_path} not found -- run change_detect.py first.")

    # Rebuild the time index the same way stack.py did, so time_index[i]
    # matches the integer indices baked into loss_raster.tif.
    import xarray as xr
    cube_path = config.STACKED_DIR / "timeseries_cube.nc"
    import stack
    with stack.open_cube(cube_path, require_crs=False) as ds:  # dates only
        time_index = pd.to_datetime(ds.time.values)

    print("Vectorizing loss raster into dated polygons...")
    # simplify_tolerance in raster CRS units (meters, typically, for UTM);
    # ~10m is a reasonable simplification given 20m source resolution.
    loss_polys = raster_to_dated_polygons(loss_raster_path, time_index, simplify_tolerance=10)
    loss_polys = compute_areas_ha(loss_polys)
    print(f"  {len(loss_polys)} loss polygons, {loss_polys['area_ha'].sum():.2f} ha total")

    loss_polys_wgs84 = loss_polys.to_crs("EPSG:4326")
    out_path = config.VECTORS_DIR / "loss_polygons.geojson"
    loss_polys_wgs84.to_file(out_path, driver="GeoJSON")
    print(f"  wrote {out_path}")

    print("Building outline ('front-line') view...")
    outlines = build_outlines(loss_polys)
    outlines_wgs84 = outlines.to_crs("EPSG:4326")
    out_path = config.VECTORS_DIR / "loss_outlines.geojson"
    outlines_wgs84.to_file(out_path, driver="GeoJSON")
    print(f"  wrote {out_path}")

    print("Building current forest extent boundary...")
    forest_extent = build_forest_extent(config.FOREST_MASK_PATH, loss_raster_path, simplify_tolerance=10)
    forest_extent_wgs84 = forest_extent.to_crs("EPSG:4326")
    out_path = config.VECTORS_DIR / "forest_extent.geojson"
    forest_extent_wgs84.to_file(out_path, driver="GeoJSON")
    print(f"  wrote {out_path}")

    print("\nDone. These three GeoJSON files are what the web map (Phase 6) renders:")
    print("  - forest_extent.geojson : stable boundary of current forest (base layer)")
    print("  - loss_polygons.geojson : filled, dated loss areas (toggle/animate by date_detected)")
    print("  - loss_outlines.geojson : boundary-line-only view of the same loss areas")

    return {
        "loss_polygons": config.VECTORS_DIR / "loss_polygons.geojson",
        "loss_outlines": config.VECTORS_DIR / "loss_outlines.geojson",
        "forest_extent": config.VECTORS_DIR / "forest_extent.geojson",
    }


if __name__ == "__main__":
    run_vectorization()
