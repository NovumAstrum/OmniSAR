"""The data pack, the starter's key prompt and the figure check, on small synthetic files."""
import http.server
import json
import stat
import sys
import threading
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "reproduce"))
sys.path.insert(0, str(REPO))
import data_pack as dp  # noqa: E402
import figures  # noqa: E402
import setup_omnisar as so  # noqa: E402


def fake_data(root):
    """A data/ folder shaped like the real one, a few bytes per file."""
    d = root / "data"
    files = {
        "reference/worldcover_tiles/ESA_WorldCover_10m_2021_v200_N33E072_Map.tif": b"wc" * 50,
        "reference/hansen_gfc/Hansen_GFC-2025-v1.13_lossyear_40N_070E.tif": b"gfc" * 40,
        "reference/buildings/ict_buildings.gpkg": b"gpkg" * 100,
        "reference/buildings/ict_links.csv": b"QuadKey,Url\n",
        "reference/buildings/ict_buildings_index.npz": b"rebuilt, not packed",
        "reference/osm_ict_places.json": b"{}",
        "reference/osm_ict_police.json": b"{}",
        "reference/dem/unused.tif": b"not packed",
        "reference/firms_park.csv": b"latitude,longitude\n",
        "reference/firms_cache/VIIRS_SNPP_SP_2022-06-01_5.csv": b"x\n",
        "stacked/s2_scenes/2021-11-26.npz": b"s2a",
        "stacked/s2_scenes/2021-01-10.npz": b"old scene, not listed",
        "stacked/s2_scenes_urban/2021-11-26.npz": b"s2u",
        "stacked/s2_scenes_ict/2021-11-26.npz": b"s2i",
        "stacked/preprocessed/2022-06-09_VV.tif": b"rebuilt, not packed",
    }
    for s2 in ("s2_scenes", "s2_scenes_urban", "s2_scenes_ict"):
        files[f"stacked/{s2}/selected.json"] = json.dumps({"2021-2022": ["2021-11-26"]}).encode()
    for i, day in enumerate(["20220609", "20220621", "20220703"]):
        g = f"raw_rtc/S1A_IW_{day}T010722_DVP_RTC20_G_gpuned_{i:04d}"
        files[f"{g}/S1A_{day}_VV.tif"] = bytes([i]) * 300
        files[f"{g}/S1A_{day}_VH.tif"] = bytes([i + 1]) * 300
    files["raw_rtc/0387587f-6380-4cfe-9ed2-37af7f704b86.done"] = b""
    for rel, b in files.items():
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b)
    return d


def test_pack_round_trip(tmp_path):
    src = fake_data(tmp_path / "src")
    out, pj = tmp_path / "pack", tmp_path / "data_pack.json"
    m = dp.build(out, src, max_bytes=1300, pack_json=pj, log=lambda *a: None)
    names = [p["name"] for p in m["parts"]]
    assert names == ["reference", "fires", "sentinel2", "radar_1", "radar_2"]
    packed = {f for p in m["parts"] for f in p["files"]}
    assert "stacked/s2_scenes/2021-01-10.npz" not in packed           # not in the manifest
    assert not [f for f in packed if f.endswith((".done", "_index.npz")) or "/dem/" in f or "preprocessed" in f]
    for p in m["parts"]:
        if p["name"].startswith("radar"):                              # a granule's VV and VH together
            granules = {Path(f).parent.name for f in p["files"]}
            assert all(sum(Path(f).parent.name == g for f in p["files"]) == 2 for g in granules)
    # same content -> same bytes, so the published checksums can be rebuilt
    m2 = dp.build(tmp_path / "pack2", src, max_bytes=1300, pack_json=tmp_path / "pj2.json", log=lambda *a: None)
    assert [p["sha256"] for p in m["parts"]] == [p["sha256"] for p in m2["parts"]]

    dst = tmp_path / "fresh" / "data"
    dp.fetch_parts(names, pack_dir=out, data_dir=dst, manifest=m, log=lambda *a: None)
    for f in packed:
        assert (dst / f).read_bytes() == (src / f).read_bytes()
    # a second unpack keeps what is already in place
    assert dp.unpack(out / dp.part_file("fires"), m["parts"][1], dst, log=lambda *a: None) == 0


def test_a_damaged_or_foreign_part_is_refused(tmp_path):
    src = fake_data(tmp_path / "src")
    out = tmp_path / "pack"
    m = dp.build(out, src, pack_json=tmp_path / "pj.json", log=lambda *a: None)
    part = m["parts"][0]
    zp = out / part["file"]
    raw = bytearray(zp.read_bytes())
    raw[40] ^= 1
    zp.write_bytes(bytes(raw))
    assert not dp.check_part(zp, part)
    with pytest.raises(SystemExit, match="does not match"):
        dp.fetch_parts([part["name"]], pack_dir=out, data_dir=tmp_path / "d", manifest=m, log=lambda *a: None)

    evil = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../outside.txt", "x")
    with pytest.raises(SystemExit, match="unexpected member"):
        dp.unpack(evil, {"files": {"reference/a.txt": "0"}}, tmp_path / "d", log=lambda *a: None)
    with pytest.raises(SystemExit, match="unsafe path"):
        dp.unpack(evil, {"files": {"../outside.txt": "0"}}, tmp_path / "d", log=lambda *a: None)
    assert not (tmp_path / "outside.txt").exists()


@pytest.mark.parametrize("name,ok", [("reference/a.tif", True), ("../a", False), ("/etc/passwd", False),
                                     ("a/../../b", False), ("C:/x", False), ("a\\..\\b", False)])
def test_safe_target(tmp_path, name, ok):
    assert (dp.safe_target(tmp_path, name) is not None) == ok


def test_part_urls_need_a_record():
    m = {"zenodo_record": None, "parts": [{"file": "omnisar_data_reference.zip"}]}
    assert dp.part_url(m, m["parts"][0]) is None
    m["zenodo_record"] = "1234567"
    assert dp.part_url(m, m["parts"][0]) == "https://zenodo.org/records/1234567/files/omnisar_data_reference.zip?download=1"
    with pytest.raises(SystemExit, match="not on Zenodo yet"):
        dp.fetch_parts(["reference"], manifest={"zenodo_record": None, "parts": [
            {"name": "reference", "file": "x.zip", "bytes": 1, "unpacked_bytes": 1, "files": {}}]},
            log=lambda *a: None)


class RangeHandler(http.server.BaseHTTPRequestHandler):
    body, honour_range = b"", True

    def do_GET(self):
        start = 0
        rng = self.headers.get("Range")
        if rng and self.honour_range:
            start = int(rng.split("=")[1].rstrip("-"))
            self.send_response(206)
        else:
            self.send_response(200)
        data = self.body[start:]
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@pytest.mark.parametrize("honour_range", [True, False])
def test_download_resumes_a_partial_file(tmp_path, honour_range):
    body = bytes(range(256)) * 40
    handler = type("H", (RangeHandler,), {"body": body, "honour_range": honour_range})
    srv = http.server.HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        dest = tmp_path / "part.zip"
        (tmp_path / "part.zip.part").write_bytes(body[:1000])          # an earlier, broken download
        dp.download(f"http://127.0.0.1:{srv.server_port}/f", dest, len(body), log=lambda *a: None)
        assert dest.read_bytes() == body and not (tmp_path / "part.zip.part").exists()
    finally:
        srv.shutdown()


def test_keys_are_asked_once_written_privately_and_read_back_unchanged(tmp_path, monkeypatch):
    from dotenv import dotenv_values
    for k in so.KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    env = tmp_path / ".env"
    env.write_text("# my notes\nEARTHDATA_USERNAME=your_username_here\nOTHER=keep\n")
    tricky = "pa'ss\\w $HOME #x"
    answers = {"NASA Earthdata password": tricky, "NASA FIRMS": "firms123", "Gemini": ""}
    asked = []

    def prompt(q):
        asked.append(q)
        return next(v for k, v in answers.items() if k in q)

    set_ = so.keys("source", prompt=prompt, plain=lambda q: "alice", path=env)
    assert set_ == ["EARTHDATA_PASSWORD", "EARTHDATA_USERNAME", "FIRMS_MAP_KEY"]   # empty Gemini skipped
    vals = dotenv_values(env)
    assert vals["EARTHDATA_PASSWORD"] == tricky and vals["EARTHDATA_USERNAME"] == "alice"
    assert vals["OTHER"] == "keep" and "# my notes" in env.read_text()
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    asked.clear()
    so.keys("source", prompt=prompt, plain=lambda q: "alice", path=env)
    assert [q for q in asked if "Gemini" not in q] == []                # nothing asked twice
    asked.clear()
    so.keys("pack", prompt=prompt, plain=lambda q: "x", path=tmp_path / "other.env")
    assert len(asked) == 1 and "Gemini" in asked[0]                     # the pack needs no account


def test_figures_compare_skips_what_offices_did():
    rows = [{"section": "Forest alert layer", "figure": "alerts", "value": "114"},
            {"section": "Construction: all of ICT", "figure": "high", "value": "407"},
            {"section": "Closure loop (database)", "figure": "tickets", "value": "107"},
            {"section": "Desk review (Google Earth; not field inspections)", "figure": "share", "value": "none yet"}]
    got = [dict(rows[0]), dict(rows[1], value="406"), dict(rows[2], value="3")]
    ok, diffs = figures.compare(rows, got)
    assert ok == 1 and diffs == [("Construction: all of ICT", "high", "407", "406")]
    ok, diffs = figures.compare(rows, [])
    assert ok == 0 and {d[3] for d in diffs} == {"missing"}


def test_committed_inputs_agree_with_each_other():
    inputs = json.loads((REPO / "reproduce" / "inputs.json").read_text())
    granules = json.loads((REPO / inputs["sentinel1"]["granules"]).read_text())
    assert len(granules) == inputs["sentinel1"]["count"]
    assert {g["pathNumber"] for g in granules} == {107}
    days = sorted(g["startTime"][:10] for g in granules)
    assert (days[0], days[-1]) == (inputs["sentinel1"]["first"], inputs["sentinel1"]["last"])
    for k in ("park", "urban_test_area", "ict"):
        m = json.loads((REPO / inputs["sentinel2"][k]).read_text())
        assert m and all(len(v) == 3 for v in m.values())


def test_the_starter_runs_with_every_step_skipped(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(so, "ENV", tmp_path / ".env")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    so.main(["--pack", "--skip-install", "--skip-data", "--skip-run", "--skip-tests"])
    out = capsys.readouterr().out
    assert "src/api.py" in out and not (tmp_path / ".env").exists()   # nothing asked, nothing written
    with pytest.raises(SystemExit, match="--pack, --pack-dir DIR or --from-source"):
        so.main(["--skip-install", "--skip-run", "--skip-tests"])
