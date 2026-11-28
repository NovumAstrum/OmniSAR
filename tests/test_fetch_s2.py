"""Scene choice for the Sentinel-2 winter composites (no network)."""
from fetch_s2_dry import select_scenes


def test_prefers_clear_scenes_nearest_1_december():
    c = [("2023-11-11", 0.0, "nov11"), ("2023-12-21", 4.7, "dec21"),
         ("2023-12-26", 2.7, "dec26"), ("2023-12-31", 0.0, "dec31")]
    # clear (< 1%) first by distance to Dec 1 (Nov 11: 20 d, Dec 31: 30 d), then the hazier ones
    assert select_scenes(c, 2023) == ["nov11", "dec31", "dec26"]


def test_many_clear_scenes_pick_those_closest_to_1_december():
    c = [(f"2025-11-{d:02d}", 0.0, d) for d in (2, 10, 15, 20, 22, 25, 30)] + [("2025-12-25", 0.0, 99)]
    assert sorted(select_scenes(c, 2025)) == [22, 25, 30]


def test_duplicate_dates_keep_the_clearer_and_cloudy_scenes_are_dropped():
    c = [("2021-12-21", 0.2, "a"), ("2021-12-21", 0.0, "b"), ("2021-12-01", 6.0, "cloudy")]
    assert select_scenes(c, 2021) == ["b"]


def test_pick_dates_takes_exactly_the_listed_dates():
    from fetch_s2_dry import pick_dates
    c = [("2021-11-26", 0.2, "a"), ("2021-11-26", 0.1, "a-reprocessed"), ("2021-12-01", 9.0, "cloudy-but-listed"),
         ("2021-12-06", 0.0, "not-listed")]
    assert pick_dates(c, {"2021-11-26", "2021-12-01", "2021-12-11"}) == ["a-reprocessed", "cloudy-but-listed"]
    assert pick_dates(c, set()) == []


def test_listed_scenes_ignores_files_the_manifest_does_not_list(tmp_path):
    import json
    from fetch_s2_dry import listed_scenes
    (tmp_path / "selected.json").write_text(json.dumps({"2021-2022": ["2021-12-06", "2021-11-26"]}))
    for d in ("2021-11-26", "2021-12-06", "2022-01-10"):
        (tmp_path / f"{d}.npz").write_bytes(b"")
    assert [p.name for p in listed_scenes(tmp_path)] == ["2021-11-26.npz", "2021-12-06.npz"]
