"""
Step 1: Find Sentinel-1 GRD granules over the AOI.

Uses asf_search (ASF's own search library -- separate from, but complementary
to, the hyp3_sdk we use later to actually submit processing jobs).

Run standalone:
    python src/search.py

This just searches and prints/saves a granule list -- it does NOT download
or submit any processing jobs. That happens in submit_hyp3.py, deliberately
kept as a separate step so you can review what you're about to spend HyP3
credits on before committing.
"""
import json
from datetime import datetime, timezone

import asf_search as asf

import config
import tracks


def get_aoi_wkt():
    """
    Search area as WKT: ICT + park (config.load_crop_area), as a convex hull
    because ASF simplifies detailed polygons anyway. Coverage is still
    measured against the exact area in summarize_and_save.
    """
    return config.load_crop_area().convex_hull.wkt


def search_granules(start_date=None, end_date=None):
    """
    Search ASF for Sentinel-1 IW GRD_HD scenes intersecting the AOI.

    Returns an asf_search.ASFSearchResults object (list-like, each item has
    .properties with fileID, startTime, polarization, etc.)
    """
    start_date = start_date or config.SEARCH_START_DATE
    end_date = end_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")

    aoi_wkt = get_aoi_wkt()

    print(f"Searching Sentinel-1 {config.S1_PRODUCT_TYPE} granules")
    print(f"  AOI:   {aoi_wkt[:80]}...")
    print(f"  Dates: {start_date} to {end_date}")

    results = asf.search(
        platform=config.S1_PLATFORM,
        beamMode=config.S1_BEAM_MODE,
        processingLevel=config.S1_PRODUCT_TYPE,
        intersectsWith=aoi_wkt,
        start=start_date,
        end=end_date,
    )

    print(f"Found {len(results)} granules.")
    return results


def summarize_and_save(results, out_path=None):
    """
    Print a quick sanity summary (date range, revisit gaps, polarizations)
    and save the granule list to JSON for the next pipeline step.
    """
    from shapely.geometry import shape

    out_path = out_path or (config.DATA_DIR / "granule_list.json")

    records, footprints = [], []
    for r in results:
        footprints.append(shape(r.geometry))
        props = r.properties
        records.append({
            "fileID": props.get("fileID"),
            "sceneName": props.get("sceneName"),
            "startTime": props.get("startTime"),
            "polarization": props.get("polarization"),
            "orbit": props.get("orbit"),
            "flightDirection": props.get("flightDirection"),
            "pathNumber": props.get("pathNumber"),
        })

    # Drop dates whose frames don't cover the whole area (a track that only
    # grazes the area would otherwise win on granule count) -- see tracks.py.
    tracks.annotate_date_coverage(records, footprints, config.load_crop_area())
    all_counts = tracks.count_tracks(records) if records else {}
    if all_counts:
        print(f"Tracks touching the area (path, direction): granules = {dict(all_counts)}")
    records, dropped = tracks.drop_low_coverage_dates(records, config.MIN_DATE_COVERAGE)
    if dropped:
        print(f"Dropped granules on dates covering < {config.MIN_DATE_COVERAGE:.0%} "
              f"of the area: {dict(dropped)}")

    # Sort chronologically -- important, since later steps assume time order
    records.sort(key=lambda x: x["startTime"])

    # Keep ONE track (relative orbit + flight direction). Mixed viewing
    # geometry over steep terrain produces fake "loss" -- see tracks.py.
    records, chosen = tracks.select_single_track(
        records,
        path_number=config.S1_RELATIVE_ORBIT,
        flight_direction=config.S1_FLIGHT_DIRECTION,
    )
    if chosen:
        print(f"Using single track: path {chosen[0]}, {chosen[1]} ({len(records)} granules)")

    with open(out_path, "w") as f:
        json.dump(records, f, indent=2)

    print(f"\nSaved {len(records)} granule records to {out_path}")

    if records:
        print(f"Date range: {records[0]['startTime']} -> {records[-1]['startTime']}")
        pols = set(r["polarization"] for r in records)
        print(f"Polarizations present: {pols}")

    return records


if __name__ == "__main__":
    results = search_granules()
    summarize_and_save(results)
