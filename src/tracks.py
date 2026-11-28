"""
Single-track selection for Sentinel-1 granule lists.

Why this exists: Sentinel-1 views the AOI from several relative orbits
("paths") and in two flight directions (ascending / descending). Each
combination has a different look angle and look direction. Over steep
terrain like the Margalla Hills, switching geometry between dates moves
radar shadow and layover around, which shows up as a backscatter drop that
looks exactly like clearing. Mixing tracks in one time series is therefore a
direct source of false alarms. A time series must use ONE track: one
relative orbit (pathNumber) in one flight direction.

Pure Python on purpose (no asf_search / hyp3_sdk import), so it is cheap to
unit-test and can be shared by search.py and submit_hyp3.py.
"""
from collections import Counter


def track_key(record):
    """(pathNumber, flightDirection) for one granule record dict."""
    path = record.get("pathNumber")
    direction = record.get("flightDirection")
    if path is None or direction is None:
        raise ValueError(
            f"Granule {record.get('fileID')!r} has no pathNumber/flightDirection; "
            "cannot assign it to a track."
        )
    return int(path), str(direction).upper()


def count_tracks(records):
    """Counter of {(pathNumber, flightDirection): n_granules}."""
    return Counter(track_key(r) for r in records)


def select_single_track(records, path_number=None, flight_direction=None):
    """
    Keep only the granules of one track.

    If path_number / flight_direction are given (e.g. from config), use them.
    Any one left as None is chosen automatically as the track with the most
    granules (ties broken by the lowest path number, then direction name, so
    the result is deterministic).

    Returns (filtered_records, (path_number, flight_direction)).
    Raises ValueError if the requested track has no granules.
    """
    if not records:
        return [], None

    counts = count_tracks(records)
    candidates = {
        k: n for k, n in counts.items()
        if (path_number is None or k[0] == int(path_number))
        and (flight_direction is None or k[1] == str(flight_direction).upper())
    }
    if not candidates:
        raise ValueError(
            f"No granules for path={path_number}, direction={flight_direction}. "
            f"Tracks available: {dict(counts)}"
        )

    chosen = sorted(candidates.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1]))[0][0]
    filtered = [r for r in records if track_key(r) == chosen]
    return filtered, chosen


def annotate_date_coverage(records, footprints, area):
    """
    Set record["date_coverage"]: the share of `area` covered by all frames of
    that record's track on that date (frames of one pass are combined).

    Why: a track can have the most granules yet only graze the area. Path 5
    descending over Islamabad has 107 dates but its frames stop at 72.88E,
    covering ~2% of ICT + park; picking by count alone chose it.

    footprints: shapely geometries (EPSG:4326), same order as records.
    area: shapely geometry (EPSG:4326). Ratios in degrees are fine at city scale.
    """
    from shapely.ops import unary_union

    groups = {}
    for rec, fp in zip(records, footprints):
        groups.setdefault((track_key(rec), rec["startTime"][:10]), []).append(fp)
    cover = {k: unary_union(fps).intersection(area).area / area.area for k, fps in groups.items()}
    for rec in records:
        rec["date_coverage"] = round(cover[(track_key(rec), rec["startTime"][:10])], 4)
    return records


def drop_low_coverage_dates(records, min_coverage):
    """
    Keep only records whose date covers at least min_coverage of the area.
    Returns (kept, Counter of dropped granules per track).
    """
    kept = [r for r in records if r.get("date_coverage", 1.0) >= min_coverage]
    dropped = Counter(track_key(r) for r in records if r.get("date_coverage", 1.0) < min_coverage)
    return kept, dropped


def assert_single_track(records):
    """Raise ValueError if records span more than one track. Returns the track."""
    counts = count_tracks(records)
    if len(counts) > 1:
        raise ValueError(
            f"Granule list mixes {len(counts)} tracks {dict(counts)}. Mixed viewing "
            "geometry causes false alarms on slopes. Re-run search.py, which "
            "filters to a single track."
        )
    return next(iter(counts)) if counts else None
