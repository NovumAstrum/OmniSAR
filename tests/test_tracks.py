"""
Fix 1 (repo issue: search.py -> stack.py mixed multiple orbit tracks).

A time series must come from a single track (relative orbit + flight
direction); otherwise shadow/layover shifts on slopes read as clearing.
"""
import pytest

from tracks import assert_single_track, count_tracks, select_single_track


def _g(file_id, path, direction, t="2024-01-01T01:00:00Z"):
    return {"fileID": file_id, "pathNumber": path, "flightDirection": direction, "startTime": t}


@pytest.fixture
def mixed():
    # Typical Islamabad situation: one descending and two ascending tracks.
    return (
        [_g(f"D{i}", 100, "DESCENDING") for i in range(5)]
        + [_g(f"A{i}", 27, "ASCENDING") for i in range(3)]
        + [_g(f"B{i}", 129, "ASCENDING") for i in range(2)]
    )


def test_auto_selects_dominant_track_only(mixed):
    kept, chosen = select_single_track(mixed)
    assert chosen == (100, "DESCENDING")
    assert len(kept) == 5
    assert len(count_tracks(kept)) == 1


def test_same_path_but_other_direction_is_a_different_track():
    recs = [_g("x", 100, "DESCENDING"), _g("y", 100, "ASCENDING"), _g("z", 100, "DESCENDING")]
    kept, chosen = select_single_track(recs)
    assert chosen == (100, "DESCENDING")
    assert [r["fileID"] for r in kept] == ["x", "z"]


def test_configured_track_is_respected(mixed):
    kept, chosen = select_single_track(mixed, path_number=27, flight_direction="ascending")
    assert chosen == (27, "ASCENDING")
    assert {r["fileID"] for r in kept} == {"A0", "A1", "A2"}


def test_direction_only_picks_dominant_path_within_it(mixed):
    _, chosen = select_single_track(mixed, flight_direction="ASCENDING")
    assert chosen == (27, "ASCENDING")


def test_unknown_track_raises(mixed):
    with pytest.raises(ValueError, match="No granules"):
        select_single_track(mixed, path_number=999)


def test_tie_is_deterministic():
    recs = [_g("a", 129, "ASCENDING"), _g("b", 27, "ASCENDING")]
    assert select_single_track(recs)[1] == (27, "ASCENDING")
    assert select_single_track(list(reversed(recs)))[1] == (27, "ASCENDING")


def test_missing_track_metadata_raises():
    with pytest.raises(ValueError, match="pathNumber"):
        select_single_track([{"fileID": "x", "pathNumber": None, "flightDirection": "ASCENDING"}])


def test_empty_list():
    assert select_single_track([]) == ([], None)


def test_submit_guard_rejects_mixed_list(mixed):
    with pytest.raises(ValueError, match="mixes 3 tracks"):
        assert_single_track(mixed)


def test_submit_guard_accepts_single_track(mixed):
    kept, chosen = select_single_track(mixed)
    assert assert_single_track(kept) == chosen


# --- Coverage: a track that only grazes the area must not win on count ---
# Real case (2026-11-21): path 5 DESC had 107 dates over ICT + park, path 107
# DESC 95, but path 5's frames stop at 72.88E and cover ~2% of the area.

from shapely.geometry import box

from tracks import annotate_date_coverage, drop_low_coverage_dates

AREA = box(72.79, 33.48, 73.38, 33.80)
GRAZING = box(69.8, 32.4, 72.88, 34.4)      # path-5-like: ends at 72.88E
FULL = box(72.0, 33.0, 74.0, 34.5)
WEST_HALF, EAST_HALF = box(72.0, 33.0, 73.1, 34.5), box(73.0, 33.0, 74.0, 34.5)


def _dated(n, path, direction, start_day=1):
    return [_g(f"{path}-{i}", path, direction, t=f"2024-01-{start_day + i:02d}T01:00:00Z")
            for i in range(n)]


def test_grazing_track_loses_to_covering_track_despite_more_granules():
    graze, full = _dated(7, 5, "DESCENDING"), _dated(5, 107, "DESCENDING")
    recs = annotate_date_coverage(graze + full, [GRAZING] * 7 + [FULL] * 5, AREA)

    assert select_single_track(recs)[1] == (5, "DESCENDING")  # the old failure
    kept, dropped = drop_low_coverage_dates(recs, 0.99)
    assert dropped == {(5, "DESCENDING"): 7}
    assert select_single_track(kept)[1] == (107, "DESCENDING")


def test_two_frames_of_one_pass_count_together():
    recs = [_g("w", 100, "ASCENDING", "2024-01-05T13:04:00Z"),
            _g("e", 100, "ASCENDING", "2024-01-05T13:04:25Z")]
    annotate_date_coverage(recs, [WEST_HALF, EAST_HALF], AREA)
    assert all(r["date_coverage"] == 1.0 for r in recs)
    assert len(drop_low_coverage_dates(recs, 0.99)[0]) == 2


def test_partial_date_within_a_good_track_is_dropped():
    recs = _dated(3, 107, "DESCENDING")
    annotate_date_coverage(recs, [FULL, WEST_HALF, FULL], AREA)
    kept, dropped = drop_low_coverage_dates(recs, 0.99)
    assert [r["fileID"] for r in kept] == ["107-0", "107-2"]
    assert dropped == {(107, "DESCENDING"): 1}


# --- HyP3 wants the scene name, not ASF's fileID with '-GRD_HD' ---

def test_hyp3_granule_name_strips_product_suffix():
    pytest.importorskip("hyp3_sdk")
    from submit_hyp3 import hyp3_granule_name
    scene = "S1D_IW_GRDH_1SDV_20261110T010631_20261110T010656_005398_00A4C0_E8A7"
    assert hyp3_granule_name({"fileID": scene + "-GRD_HD", "sceneName": scene}) == scene
    assert hyp3_granule_name({"fileID": scene + "-GRD_HD"}) == scene
