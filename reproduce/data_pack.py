"""
The OmniSAR data pack: the inputs of the committed run, in zip parts for Zenodo.

Parts (paths inside each zip are relative to data/):
  reference    WorldCover tiles, Hansen loss tile, building footprints, OpenStreetMap snapshots
  fires        NASA FIRMS hotspots (the merged table and the per-window cache)
  sentinel2    Sentinel-2 winter scenes on the park, test-area and ICT grids (the listed dates only)
  radar_1..n   Sentinel-1 RTC crops from HyP3, VV and VH, in date order, each part < 2 GB

Not packed: anything a pipeline step rebuilds (preprocessed images, cubes, masks, alerts), the
database, site photos, .env, HyP3 job IDs.

    python reproduce/data_pack.py build --out <dir>        # parts + reproduce/data_pack.json
    python reproduce/data_pack.py verify --pack-dir <dir>  # sizes and checksums of the parts
    python reproduce/data_pack.py unpack --pack-dir <dir>  # check, then unpack into data/
    python reproduce/data_pack.py set-record <id>          # after publishing on Zenodo

Standard library only: setup_omnisar.py uses it before any package is installed.
"""
import argparse
import hashlib
import json
import shutil
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

REPO = Path(__file__).resolve().parent.parent
DATA = REPO / "data"
PACK_JSON = REPO / "reproduce" / "data_pack.json"
MAX_PART_BYTES = 2_000_000_000
CHUNK = 1 << 20
STORED = {".tif", ".npz", ".zip", ".gz", ".webp", ".png", ".jpg"}   # already compressed
FIXED_TIME = (1980, 1, 1, 0, 0, 0)          # same content -> same zip bytes -> same checksum
REFERENCE = ["reference/worldcover_tiles/*.tif", "reference/hansen_gfc/*.tif",
             "reference/buildings/ict_buildings.gpkg", "reference/buildings/ict_links.csv",
             "reference/osm_ict_places.json", "reference/osm_ict_police.json"]
FIRES = ["reference/firms_park.csv", "reference/firms_cache/*"]
S2_DIRS = ["stacked/s2_scenes", "stacked/s2_scenes_urban", "stacked/s2_scenes_ict"]


def part_file(name):
    return f"omnisar_data_{name}.zip"


def _glob(data_dir, patterns):
    out = []
    for pat in patterns:
        found = sorted(p for p in data_dir.glob(pat) if p.is_file())
        if not found:
            raise SystemExit(f"data pack: nothing matches data/{pat}")
        out += found
    return out


def collect(data_dir=DATA):
    """content name -> files (Paths under data_dir), in pack order."""
    data_dir = Path(data_dir)
    groups = {"reference": _glob(data_dir, REFERENCE), "fires": _glob(data_dir, FIRES), "sentinel2": []}
    for d in S2_DIRS:
        sel = data_dir / d / "selected.json"
        if not sel.exists():
            raise SystemExit(f"data pack: no data/{d}/selected.json")
        dates = sorted(x for ds in json.loads(sel.read_text()).values() for x in ds)
        groups["sentinel2"] += [sel] + [data_dir / d / f"{x}.npz" for x in dates]
    missing = [p for p in groups["sentinel2"] if not p.is_file()]
    if missing:
        raise SystemExit(f"data pack: listed scenes missing, e.g. {missing[0]}")
    radar = sorted(p for p in (data_dir / "raw_rtc").glob("S1*/*_V[VH].tif"))
    if not radar:
        raise SystemExit("data pack: no radar crops in data/raw_rtc (is the USB stick plugged in?)")
    groups["radar"] = radar
    return groups


def split_parts(groups, size_of, max_bytes=MAX_PART_BYTES):
    """[(part name, files)]: radar cut into radar_1, radar_2, ... (a granule's VV and VH together)."""
    by_granule = {}
    for p in groups["radar"]:
        by_granule.setdefault(p.parent.name, []).append(p)
    chunks, size = [[]], 0
    for files in by_granule.values():
        s = sum(size_of(p) for p in files)
        if chunks[-1] and size + s > max_bytes:
            chunks.append([])
            size = 0
        chunks[-1] += files
        size += s
    return ([(k, v) for k, v in groups.items() if k != "radar"]
            + [(f"radar_{i}", c) for i, c in enumerate(chunks, 1) if c])


def sha256_file(path, progress=None):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while b := f.read(CHUNK):
            h.update(b)
            if progress:
                progress(len(b))
    return h.hexdigest()


def write_part(zip_path, files, data_dir):
    """Write one zip; returns {relative path: sha256} of its members (read once: hashed while written)."""
    data_dir = Path(data_dir)
    members = {}
    tmp = zip_path.with_name(zip_path.name + ".part")
    with zipfile.ZipFile(tmp, "w", allowZip64=True) as zf:
        for p in files:
            rel = p.relative_to(data_dir).as_posix()
            zi = zipfile.ZipInfo(rel, date_time=FIXED_TIME)
            zi.compress_type = zipfile.ZIP_STORED if p.suffix.lower() in STORED else zipfile.ZIP_DEFLATED
            zi.external_attr = 0o644 << 16
            h = hashlib.sha256()
            with open(p, "rb") as src, zf.open(zi, "w", force_zip64=True) as dst:
                while b := src.read(CHUNK):
                    h.update(b)
                    dst.write(b)
            members[rel] = h.hexdigest()
    tmp.replace(zip_path)
    return members


def build(out_dir, data_dir=DATA, max_bytes=MAX_PART_BYTES, pack_json=PACK_JSON, log=print):
    out_dir, data_dir = Path(out_dir), Path(data_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    old = json.loads(pack_json.read_text()) if pack_json.exists() else {}
    parts = []
    for name, files in split_parts(collect(data_dir), lambda p: p.stat().st_size, max_bytes):
        zp = out_dir / part_file(name)
        t = time.time()
        members = write_part(zp, files, data_dir)
        parts.append({"name": name, "file": zp.name, "bytes": zp.stat().st_size,
                      "sha256": sha256_file(zp), "unpacked_bytes": sum(p.stat().st_size for p in files),
                      "files": members})
        log(f"  {zp.name}: {len(members)} files, {zp.stat().st_size / 1e9:.2f} GB, {time.time() - t:.0f} s")
    manifest = {"about": "OmniSAR data pack: the inputs of the committed run. Made by reproduce/data_pack.py build.",
                "zenodo_record": old.get("zenodo_record"), "doi": old.get("doi"),
                "parts": parts}
    pack_json.write_text(json.dumps(manifest, indent=1) + "\n")
    return manifest


def load(pack_json=PACK_JSON):
    if not Path(pack_json).exists():
        raise SystemExit("reproduce/data_pack.json is missing from this copy of the code, so the data pack "
                         "cannot be checked (maintainers: python reproduce/data_pack.py build, then commit it)")
    return json.loads(Path(pack_json).read_text())


def part_url(manifest, part):
    rec = manifest.get("zenodo_record")
    if not rec:
        return None
    return f"https://zenodo.org/records/{rec}/files/{part['file']}?download=1"


def check_part(path, part, progress=None):
    """True when the file has the part's size and checksum."""
    path = Path(path)
    return (path.is_file() and path.stat().st_size == part["bytes"]
            and sha256_file(path, progress) == part["sha256"])


def safe_target(data_dir, name):
    """data_dir / name, or None when name is absolute or climbs out of data_dir (zip slip)."""
    pp = PurePosixPath(name)
    if pp.is_absolute() or ".." in pp.parts or "\\" in name or (pp.parts and ":" in pp.parts[0]):
        return None
    return Path(data_dir).joinpath(*pp.parts)


def unpack(zip_path, part, data_dir=DATA, log=print):
    """
    Unpack one checked part into data_dir. Every member must be listed in the part with its
    checksum; a file already in place with the right checksum is kept. Returns files written.
    """
    data_dir = Path(data_dir)
    want, written = part["files"], 0
    with zipfile.ZipFile(zip_path) as zf:
        names = [i.filename for i in zf.infolist() if not i.is_dir()]
        extra = sorted(set(names) - set(want))
        if extra:
            raise SystemExit(f"{zip_path.name}: unexpected member {extra[0]}; not unpacking it")
        lacking = sorted(set(want) - set(names))
        if lacking:
            raise SystemExit(f"{zip_path.name}: member {lacking[0]} is missing")
        for name in names:
            dst = safe_target(data_dir, name)
            if dst is None:
                raise SystemExit(f"{zip_path.name}: unsafe path {name!r}; not unpacking it")
            if dst.is_file() and sha256_file(dst) == want[name]:
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".part")
            h = hashlib.sha256()
            with zf.open(name) as src, open(tmp, "wb") as out:
                while b := src.read(CHUNK):
                    h.update(b)
                    out.write(b)
            if h.hexdigest() != want[name]:
                tmp.unlink()
                raise SystemExit(f"{zip_path.name}: {name} does not match its checksum")
            tmp.replace(dst)
            written += 1
    log(f"  {zip_path.name}: {written} files unpacked, {len(names) - written} already in place")
    return written


def download(url, dest, expected_bytes, log=print, tries=8):
    """Download url to dest, resuming a dest.part left by an earlier try (HTTP Range)."""
    dest = Path(dest)
    tmp = dest.with_name(dest.name + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, tries + 1):
        have = tmp.stat().st_size if tmp.exists() else 0
        if have > expected_bytes:                   # not this file: start again
            tmp.unlink()
            have = 0
        if have == expected_bytes:
            break
        req = urllib.request.Request(url, headers={"User-Agent": "omnisar-setup", **({"Range": f"bytes={have}-"} if have else {})})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                if have and r.status != 206:          # the server ignored the range: start again
                    have = 0
                with open(tmp, "ab" if have else "wb") as out:
                    last = time.time()
                    while b := r.read(CHUNK):
                        out.write(b)
                        have += len(b)
                        if time.time() - last > 10:
                            log(f"    {dest.name}: {have / 1e9:.2f} of {expected_bytes / 1e9:.2f} GB")
                            last = time.time()
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500 and e.code not in (408, 429):
                raise SystemExit(f"{url} answered {e.code}: check zenodo_record in reproduce/data_pack.json")
            log(f"    {dest.name}: server error {e.code}, try {attempt} of {tries}")
            time.sleep(min(60, 5 * attempt))
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            log(f"    {dest.name}: connection problem ({str(e)[:60]}), try {attempt} of {tries}; resuming")
            time.sleep(min(60, 5 * attempt))
    if not tmp.exists() or tmp.stat().st_size != expected_bytes:
        raise SystemExit(f"could not download {dest.name}; run the same command again to resume")
    tmp.replace(dest)
    return dest


def free_bytes(path):
    """Free space on the disk that holds path (or its nearest existing parent)."""
    path = Path(path).resolve()
    while not path.exists():
        path = path.parent
    return shutil.disk_usage(path).free


def fetch_parts(names, pack_dir=None, work_dir=None, data_dir=DATA, manifest=None, log=print):
    """
    Get, check and unpack the named parts. A part found in pack_dir is used as it is; others are
    downloaded from Zenodo into work_dir and deleted once unpacked.
    """
    manifest = manifest or load()
    work_dir = Path(work_dir or Path(data_dir) / "download_tmp")
    by_name = {p["name"]: p for p in manifest["parts"]}
    for name in names:
        part = by_name[name]
        local = Path(pack_dir) / part["file"] if pack_dir else None
        if local is not None and local.is_file():
            path, downloaded = local, False
        else:
            url = part_url(manifest, part)
            if url is None:
                raise SystemExit("the data pack is not on Zenodo yet (reproduce/data_pack.json has no "
                                 "zenodo_record): pass --pack-dir with the folder that holds the parts")
            free = free_bytes(work_dir)
            if free < part["bytes"] + part["unpacked_bytes"] + 500e6:
                raise SystemExit(f"not enough disk space for {part['file']}: "
                                 f"{(part['bytes'] + part['unpacked_bytes']) / 1e9:.1f} GB needed, {free / 1e9:.1f} GB free")
            path, downloaded = work_dir / part["file"], True
            if not path.exists():
                log(f"  downloading {part['file']} ({part['bytes'] / 1e9:.2f} GB)")
                download(url, path, part["bytes"], log=log)
        log(f"  checking {part['file']}")
        if not check_part(path, part):
            if downloaded:
                path.unlink()
            raise SystemExit(f"{part['file']} does not match reproduce/data_pack.json (size or checksum); "
                             f"{'deleted it: run again to download it afresh' if downloaded else 'replace it'}")
        unpack(path, part, data_dir, log=log)
        if downloaded:
            path.unlink()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="write the parts and reproduce/data_pack.json")
    b.add_argument("--out", type=Path, required=True)
    b.add_argument("--max-gb", type=float, default=MAX_PART_BYTES / 1e9)
    for name in ("verify", "unpack"):
        s = sub.add_parser(name)
        s.add_argument("--pack-dir", type=Path, required=name == "verify")
        s.add_argument("--parts", help="comma-separated part names (default: all)")
    r = sub.add_parser("set-record", help="store the Zenodo record ID after publishing")
    r.add_argument("record")
    r.add_argument("--doi")
    a = ap.parse_args(argv)
    if a.cmd == "build":
        m = build(a.out, max_bytes=int(a.max_gb * 1e9))
        print(f"{len(m['parts'])} parts, {sum(p['bytes'] for p in m['parts']) / 1e9:.2f} GB -> {a.out}; "
              f"manifest {PACK_JSON.relative_to(REPO)}")
        return
    m = load()
    if a.cmd == "set-record":
        m["zenodo_record"] = a.record.strip()
        if a.doi:
            m["doi"] = a.doi.strip()
        PACK_JSON.write_text(json.dumps(m, indent=1) + "\n")
        print(f"zenodo_record = {m['zenodo_record']}; first part: {part_url(m, m['parts'][0])}")
        return
    names = a.parts.split(",") if a.parts else [p["name"] for p in m["parts"]]
    if a.cmd == "verify":
        bad = [p["file"] for p in m["parts"] if p["name"] in names and not check_part(a.pack_dir / p["file"], p)]
        print("all parts match" if not bad else f"do not match: {', '.join(bad)}")
        sys.exit(1 if bad else 0)
    fetch_parts(names, pack_dir=a.pack_dir, manifest=m)


if __name__ == "__main__":
    main()
