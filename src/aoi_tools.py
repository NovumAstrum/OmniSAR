"""
AOI checks and import of an authoritative park boundary.

Why: every hectare figure the system reports inherits the AOI's error. The
original config/aoi_margalla.geojson is hand-traced and measures about
15,050 ha against the official 17,386 ha (about 13% short); it appears to
stop west of Rawal Lake, which the park includes.

Usage:
    python src/aoi_tools.py check
        Print the current AOI area and its error against the official figure.

    python src/aoi_tools.py import path/to/WDPA_file.(shp|gpkg|geojson) [--wdpa-id 837]
        Take the park polygon from a World Database on Protected Areas
        download (Margalla Hills National Park is WDPA ID 837, from
        protectedplanet.net/837), check its area, back up the old AOI and
        write the new one to config/aoi_margalla.geojson.

Downloading the WDPA file means accepting the WDPA terms of use; do that
yourself on protectedplanet.net. This script only reads a file you already
have and makes no network calls.
"""
import argparse
import shutil
import sys
from pathlib import Path

import geopandas as gpd

import config

EQUAL_AREA_CRS = "EPSG:6933"  # same equal-area CRS vectorize.py uses for area_ha


def area_ha(gdf):
    """Total area of a GeoDataFrame in hectares (equal-area projection)."""
    return float(gdf.to_crs(EQUAL_AREA_CRS).geometry.area.sum() / 10_000)


def check_aoi(gdf, official_ha=None, tolerance=None):
    """Return (area_ha, relative_error, within_tolerance)."""
    official_ha = official_ha or config.OFFICIAL_AOI_AREA_HA
    tolerance = config.AOI_AREA_TOLERANCE if tolerance is None else tolerance
    a = area_ha(gdf)
    rel = (a - official_ha) / official_ha
    return a, rel, abs(rel) <= tolerance


def load_wdpa_polygon(path, wdpa_id=837):
    """
    Read a WDPA download and return the park as a one-row GeoDataFrame in
    EPSG:4326. Raises ValueError if the ID is missing or only a point exists
    (WDPA stores a point when no boundary was reported).
    """
    gdf = gpd.read_file(path)
    id_col = next((c for c in gdf.columns if c.upper() == "WDPAID"), None)
    if id_col is not None:
        gdf = gdf[gdf[id_col].astype(float) == float(wdpa_id)]
    if gdf.empty:
        raise ValueError(f"No feature with WDPAID {wdpa_id} in {path}")

    polys = gdf[gdf.geometry.geom_type.isin(["Polygon", "MultiPolygon"])]
    if polys.empty:
        raise ValueError(
            f"WDPAID {wdpa_id} in {path} has no polygon (only "
            f"{sorted(set(gdf.geometry.geom_type))}); WDPA has no reported boundary."
        )
    if gdf.crs is None:
        raise ValueError(f"{path} has no CRS; cannot place it on the map")

    geom = polys.to_crs("EPSG:4326").geometry.union_all()
    return gpd.GeoDataFrame(
        [{"name": "Margalla Hills National Park", "source": f"WDPA ID {wdpa_id} ({Path(path).name})",
          "official_area_ha": config.OFFICIAL_AOI_AREA_HA}],
        geometry=[geom], crs="EPSG:4326",
    )


def import_aoi(path, wdpa_id=837, aoi_path=None, force=False):
    """Replace the AOI file with the WDPA polygon, keeping a backup of the old one."""
    aoi_path = Path(aoi_path or config.AOI_PATH)
    new = load_wdpa_polygon(path, wdpa_id)
    a, rel, ok = check_aoi(new)
    print(f"WDPA {wdpa_id}: {a:,.0f} ha ({rel:+.1%} vs official {config.OFFICIAL_AOI_AREA_HA:,} ha)")
    if not ok and not force:
        raise ValueError(
            f"Imported boundary is {rel:+.1%} off the official area (tolerance "
            f"{config.AOI_AREA_TOLERANCE:.0%}). Check it on a basemap; rerun with --force to accept."
        )

    if aoi_path.exists():
        backup = aoi_path.with_name(aoi_path.stem + "_handtraced_backup.geojson")
        if not backup.exists():
            shutil.copy2(aoi_path, backup)
            print(f"Backed up old AOI to {backup}")
    new.to_file(aoi_path, driver="GeoJSON")
    print(f"Wrote {aoi_path}")
    return aoi_path


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    imp = sub.add_parser("import")
    imp.add_argument("path")
    imp.add_argument("--wdpa-id", type=int, default=837)
    imp.add_argument("--force", action="store_true")
    args = p.parse_args(argv)

    if args.cmd == "check":
        a, rel, ok = check_aoi(config.load_aoi())
        print(f"AOI {config.AOI_PATH.name}: {a:,.0f} ha ({rel:+.1%} vs official "
              f"{config.OFFICIAL_AOI_AREA_HA:,} ha) -> {'OK' if ok else 'OUT OF TOLERANCE'}")
        return 0 if ok else 1
    import_aoi(args.path, args.wdpa_id, force=args.force)
    return 0


if __name__ == "__main__":
    sys.exit(main())
