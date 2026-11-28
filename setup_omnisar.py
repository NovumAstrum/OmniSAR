#!/usr/bin/env python3
"""
OmniSAR starter: from a fresh clone to the figures of the committed run and a working viewer.

    python3 setup_omnisar.py                  # asks how to get the data
    python3 setup_omnisar.py --pack           # data pack from Zenodo: exact inputs, no accounts, no credits
    python3 setup_omnisar.py --pack-dir DIR   # the data pack's zip parts already on disk (USB stick, drive)
    python3 setup_omnisar.py --from-source    # your own accounts: Sentinel-1 through HyP3 (spends your
                                              # HyP3 credits), Sentinel-2, NASA FIRMS

In order (run it again after an interruption: every step resumes):
  1. .venv with the package versions of the committed run (requirements-lock.txt)
  2. keys: asks only for the ones missing from .env, writes .env readable by you alone, never prints them
  3. data: the data pack, checked against reproduce/data_pack.json and unpacked into data/;
     or, with --from-source, the original services, fetching the inputs listed in reproduce/
  4. the pipeline (src/run_pipeline.py): about an hour; ~10 GB of memory and ~15 GB of disk
  5. the tests, then every document figure compared with the committed run (reproduce/figures.py)
  6. how to start the viewer

Standard library only (it runs before anything is installed).
"""
import argparse
import getpass
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO / "reproduce"))
import data_pack  # noqa: E402
import figures  # noqa: E402

ENV = REPO / ".env"
VENV = REPO / ".venv"
LOCK = REPO / "requirements-lock.txt"
LOOSE = REPO / "requirements.txt"
LOCK_PYTHON = (3, 14)
INPUTS = json.loads((REPO / "reproduce" / "inputs.json").read_text())
RUN_DISK_BYTES = 8e9           # what the pipeline writes on top of the inputs (images, cubes, outputs)

# key -> (question, secret, needed for: "source" = --from-source only, "optional")
KEYS = {
    "EARTHDATA_USERNAME": ("NASA Earthdata username (https://urs.earthdata.nasa.gov)", False, "source"),
    "EARTHDATA_PASSWORD": ("NASA Earthdata password", True, "source"),
    "FIRMS_MAP_KEY": ("NASA FIRMS map key (free: https://firms.modaps.eosdis.nasa.gov/api/map_key/)", True, "source"),
    "GEMINI_API_KEY": ("Gemini API key for the report text (optional: Enter skips it, the report "
                       "then uses its template)", True, "optional"),
}


def say(*a):
    print(*a, flush=True)


def heading(text):
    say(f"\n=== {text} ===")


def venv_python():
    win = VENV / "Scripts" / "python.exe"
    return win if win.exists() else VENV / "bin" / "python"


def run(cmd, what):
    say("  $", " ".join(str(c) for c in cmd))
    r = subprocess.run([str(c) for c in cmd], cwd=REPO)
    if r.returncode != 0:
        raise SystemExit(f"{what} failed (exit {r.returncode}). Fix the problem above and run "
                         f"setup_omnisar.py again: finished steps are kept.")


def ask_yes(question):
    if not sys.stdin.isatty():
        return False
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


# ---------------------------------------------------------------- 1. packages
def install(loose=False):
    heading("1. Python packages")
    if sys.version_info[:2] != LOCK_PYTHON and not loose:
        say(f"  note: the committed run used Python {'.'.join(map(str, LOCK_PYTHON))}; this is "
            f"{sys.version.split()[0]}. Exact versions may not install; then rerun with --loose.")
    if not venv_python().exists():
        run([sys.executable, "-m", "venv", VENV], "creating .venv")
    run([venv_python(), "-m", "pip", "install", "--upgrade", "pip"], "updating pip")
    run([venv_python(), "-m", "pip", "install", "-r", LOOSE if loose else LOCK], "installing packages")


# ---------------------------------------------------------------- 2. keys
def is_placeholder(v):
    v = v.strip().strip("'\"")
    return not v or v.startswith("your_") or v.endswith("_here")


def read_env(path=ENV):
    """KEY -> raw value text of each KEY=VALUE line (quotes kept); comments and blanks ignored."""
    out = {}
    if path.exists():
        for line in path.read_text().splitlines():
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k, v = s.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def quote(value):
    """A value as python-dotenv reads it back unchanged: single quotes (no $ expansion)."""
    if "\n" in value or "\r" in value:
        raise ValueError("a key cannot contain a line break")
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def write_env(new, path=ENV):
    """Set the keys in new (KEY -> plain value), keep every other line, file mode 600."""
    lines = path.read_text().splitlines() if path.exists() else []
    done = set()
    for i, line in enumerate(lines):
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in new:
                lines[i] = f"{k}={quote(new[k])}"
                done.add(k)
    lines += [f"{k}={quote(v)}" for k, v in new.items() if k not in done]
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(path, 0o600)


def keys(route, prompt=getpass.getpass, plain=input, path=None):
    """Ask for the keys this route needs that are not set yet. Returns the names that were set."""
    heading("2. Keys")
    path = path or ENV
    have = read_env(path)
    new = {}
    for k, (question, secret, need) in KEYS.items():
        if need == "source" and route != "source":
            continue
        if not is_placeholder(have.get(k, "")) or os.environ.get(k, "").strip():
            say(f"  {k}: already set")
            continue
        if not sys.stdin.isatty() and prompt is getpass.getpass:
            if need != "optional":
                raise SystemExit(f"{k} is not set in .env, and there is no terminal to ask: add it to .env")
            continue
        v = (prompt if secret else plain)(f"  {question}: ").strip()
        if not v and need != "optional":
            raise SystemExit(f"{k} is needed for --from-source")
        if v:
            new[k] = v
    if new:
        write_env(new, path)
        say(f"  saved {', '.join(new)} to .env (only you can read it; never commit it)")
    return sorted(new)


# ---------------------------------------------------------------- 3. data
def need_bytes(manifest, names):
    parts = [p for p in manifest["parts"] if p["name"] in names]
    return sum(p["unpacked_bytes"] for p in parts) + max((p["bytes"] for p in parts), default=0)


def get_pack(pack_dir=None, names=None):
    manifest = data_pack.load()
    names = names or [p["name"] for p in manifest["parts"]]
    need = need_bytes(manifest, names) + RUN_DISK_BYTES
    free = data_pack.free_bytes(REPO / "data")
    say(f"  {len(names)} parts; about {need / 1e9:.0f} GB of disk needed with the pipeline's outputs, "
        f"{free / 1e9:.0f} GB free")
    if free < need and not ask_yes("  Less free space than that. Continue anyway?"):
        raise SystemExit("stopped: free some disk space first")
    data_pack.fetch_parts(names, pack_dir=pack_dir, log=say)


def data(route, pack_dir=None):
    heading("3. Data")
    if route == "pack":
        get_pack(pack_dir)
        return
    # from source: what has no download script or changes over time comes from the pack
    say("  OpenStreetMap snapshots, building footprints, WorldCover and Hansen come from the data pack's\n"
        "  'reference' part (OSM changes daily; the footprints have no download script)")
    get_pack(pack_dir, ["reference"])
    gl = REPO / "data" / "granule_list.json"
    src = REPO / INPUTS["sentinel1"]["granules"]
    if not gl.exists():
        gl.write_bytes(src.read_bytes())
    s1 = INPUTS["sentinel1"]
    credits = s1["count"] * s1["hyp3"]["credits_per_job"]
    say(f"\n  Radar: {s1['count']} Sentinel-1 scenes, {s1['track']}, {s1['first']} to {s1['last']},\n"
        f"  processed by ASF HyP3 ({s1['hyp3']['job_type']}, {s1['hyp3']['resolution_m']} m) on YOUR Earthdata\n"
        f"  account: {s1['count']} jobs x {s1['hyp3']['credits_per_job']} credits = {credits:,} HyP3 credits.\n"
        f"  Downloads take hours (each product is cropped to Islamabad and its zip deleted).\n"
        f"  HyP3 runs today's processing software, so radar values can differ slightly from the\n"
        f"  committed run; FIRMS replaces near-real-time hotspots with final ones over time. For the\n"
        f"  exact inputs use --pack.")
    if not ask_yes(f"  Spend {credits:,} HyP3 credits? (submit_hyp3.py asks once more)"):
        raise SystemExit("stopped before spending credits: nothing was submitted")


# ---------------------------------------------------------------- 4-6
def pipeline(route):
    heading("4. Pipeline")
    say("  Close the viewer and other large programs: the forest step needs about 8 GB of memory.")
    args = ["--offline"] if route == "pack" else ["--with-hyp3", "--pinned"]
    run([venv_python(), REPO / "src" / "run_pipeline.py", *args], "the pipeline")


def tests_and_figures():
    heading("5. Tests and figures")
    run([venv_python(), "-m", "pytest", "tests/", "-q"], "the tests")
    return figures.report(out=lambda s: say("  " + s))


def viewer(matched):
    heading("6. Viewer")
    py = venv_python().relative_to(REPO)
    say(f"  Start it:  {py} src/api.py\n  Then open: http://127.0.0.1:8000  (API docs at /docs)\n"
        f"  Figures with their sources: outputs/doc_numbers.md")
    if matched is False:
        say("  Some figures differ from the committed run (listed above).")


def choose_route():
    if not sys.stdin.isatty():
        raise SystemExit("say how to get the data: --pack, --pack-dir DIR or --from-source")
    s1 = INPUTS["sentinel1"]
    credits = s1["count"] * s1["hyp3"]["credits_per_job"]
    say("How should OmniSAR get its input data?\n"
        "  1) Data pack from Zenodo (recommended): the exact inputs of the committed run, no accounts\n"
        f"  2) The original services with your own accounts (NASA Earthdata, FIRMS); spends {credits:,}\n"
        "     of your HyP3 credits and takes hours")
    while (c := input("Choose 1 or 2: ").strip()) not in ("1", "2"):
        pass
    return "pack" if c == "1" else "source"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--pack", action="store_true", help="download the data pack from Zenodo")
    g.add_argument("--pack-dir", type=Path, help="folder that holds the data pack's zip parts")
    g.add_argument("--from-source", action="store_true", help="fetch the inputs from the original services")
    ap.add_argument("--loose", action="store_true", help="install requirements.txt instead of the exact versions")
    for step in ("install", "data", "run", "tests"):
        ap.add_argument(f"--skip-{step}", action="store_true", help=f"skip the {step} step")
    a = ap.parse_args(argv)
    route = "source" if a.from_source else "pack" if (a.pack or a.pack_dir) else None
    if route is None and not a.skip_data:
        route = choose_route()
    if not a.skip_install:
        install(a.loose)
    keys(route or "pack")
    if not a.skip_data:
        data(route, a.pack_dir)
    if not a.skip_run:
        pipeline(route or "pack")
    matched = None if a.skip_tests else tests_and_figures()
    viewer(matched)


if __name__ == "__main__":
    main()
