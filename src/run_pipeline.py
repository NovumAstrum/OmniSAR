"""
Pipeline runner: every step from radar scenes to the viewer's database and a report, in order.

Run the steps one at a time first (--only <step>) and check each output; use this to
re-run the chain once every step is trusted. Most steps reuse what earlier runs left on disk.

    python src/run_pipeline.py --list                      # the steps and what each needs
    python src/run_pipeline.py                             # everything except HyP3 (spends nothing)
    python src/run_pipeline.py --from forest_alerts --to report
    python src/run_pipeline.py --only db_sync,evidence
    python src/run_pipeline.py --offline                   # no downloads; report without the LLM
    python src/run_pipeline.py --with-hyp3                 # also search + submit: SPENDS HyP3 CREDITS
    python src/run_pipeline.py --pinned                    # downloads fetch the inputs of the committed run

Steps marked USB read data/raw_rtc (the symlink to the USB stick): plug it in, or start after
them with --from. The database step copies data/omnisar.db to
data/omnisar_backup_<time>_before_sync.db before it syncs.
Stop the viewer server first: forest_alerts was killed for lack of memory at 8.2 GB while the
viewer was running on this 16 GB laptop (2026-11-28; the park cube still unpacks to float64).

--pinned (used by setup_omnisar.py --from-source): Sentinel-2 fetches take the scenes listed in
reproduce/manifests/ instead of choosing the clearest ones again, and FIRMS stops at the date in
reproduce/inputs.json, so a fresh download gets the inputs behind reproduce/expected_figures.json.
"""
import argparse
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402

SRC = Path(__file__).resolve().parent
EXPERIMENTS = SRC.parent / "experiments"
REPRODUCE = SRC.parent / "reproduce"
USB, NET, CREDITS = "USB", "internet", "HyP3 credits"

# step -> (what it needs, the script and arguments; None = run in this process, see run_step)
PLAN = {
    # forest: radar
    "search": ((NET,), None),
    "submit_hyp3": ((NET, CREDITS), None),
    "preprocess": ((USB,), None),
    "landcover_mask": ((), None),
    "stack": ((), None),
    "change_detect": ((), None),
    "vectorize": ((), None),
    "validate": ((), None),
    # forest: Sentinel-2 + FIRMS -> the alert layer
    "fetch_s2": ((NET,), ["fetch_s2_dry.py"]),
    "fetch_firms": ((NET,), ["fetch_firms.py"]),
    "forest_alerts": ((), ["forest_alerts.py"]),
    # construction: the FAST-NUCES test area (D block validation)
    "preprocess_urban": ((USB,), ["preprocess.py", "--urban"]),
    "stack_urban": ((), ["stack.py", "--urban"]),
    "urban_detect": ((), ["urban_detect.py"]),
    "fetch_s2_urban": ((NET,), ["fetch_s2_dry.py", "--urban"]),
    "urban_checks_test_area": ((), ["urban_checks.py", "--test-area"]),
    # construction: all of ICT outside the park (the viewer's ICT layer)
    "preprocess_ict": ((USB,), ["preprocess.py", "--ict"]),
    "urban_ict": ((), ["urban_ict.py"]),
    "fetch_s2_ict": ((NET,), ["fetch_s2_dry.py", "--ict"]),
    "urban_checks": ((), ["urban_checks.py"]),
    # closure loop
    "zones": ((), ["zones.py"]),
    "db_sync": ((), ["omnisar_db.py", "sync"]),
    "evidence": ((), ["evidence.py"]),
    "report": ((NET,), ["report.py", "--days", "30"]),
    "experiments": ((), None),                   # the analyses behind some document figures
    "doc_numbers": ((), ["doc_numbers.py"]),     # every figure the document quotes, with its source
}
STEPS = list(PLAN)
HYP3_STEPS = ("search", "submit_hyp3")
# experiments/ scripts whose outputs src/doc_numbers.py quotes
DOC_EXPERIMENTS = ("hansen_park_loss.py", "s2_vs_radar.py", "firms_match.py",
                   "urban_ict_vs_test_area.py", "urban_ict_plausibility.py")
# Sentinel-2 fetch step -> the committed scene list it takes with --pinned
S2_MANIFESTS = {"fetch_s2": "s2_scenes.json", "fetch_s2_urban": "s2_scenes_urban.json",
                "fetch_s2_ict": "s2_scenes_ict.json"}


def select_steps(from_step=None, to_step=None, only=None, with_hyp3=False, offline=False, pinned=False):
    """The steps to run, in pipeline order. Downloads are dropped offline; HyP3 only on request;
    pinned runs keep the committed granule list (no new search)."""
    if only:
        unknown = [s for s in only if s not in PLAN]
        if unknown:
            raise SystemExit(f"unknown step(s): {', '.join(unknown)} (see --list)")
        steps = [s for s in STEPS if s in only]
    else:
        steps = STEPS[STEPS.index(from_step) if from_step else 0:
                      STEPS.index(to_step) + 1 if to_step else None]
        if not with_hyp3:
            steps = [s for s in steps if s not in HYP3_STEPS]
    if offline:
        steps = [s for s in steps if not (s.startswith("fetch_") or s in HYP3_STEPS)]
    if pinned:
        steps = [s for s in steps if s != "search"]
    return steps


def usb_ready():
    """data/raw_rtc is a symlink to the USB stick; when the stick is out the link dangles."""
    return config.RAW_RTC_DIR.is_dir()


def backup_db(db_path=None):
    """Copy the database before a sync (SQLite's own backup, safe while the viewer is running)."""
    if db_path is None:
        db_path = config.DATA_DIR / "omnisar.db"
    if not db_path.exists():
        return None
    dst = db_path.with_name(f"omnisar_backup_{datetime.now():%Y-%m-%d_%H%M%S}_before_sync.db")
    with closing(sqlite3.connect(db_path)) as a, closing(sqlite3.connect(dst)) as b:
        a.backup(b)
    return dst


def pinned_args(step, reproduce=REPRODUCE):
    """Extra arguments that make a download step fetch the committed run's inputs."""
    if step in S2_MANIFESTS:
        return ["--manifest", str(reproduce / "manifests" / S2_MANIFESTS[step])]
    if step == "fetch_firms":
        inputs = json.loads((reproduce / "inputs.json").read_text())
        return ["--start", inputs["firms_start"], "--end", inputs["firms_end"]]
    return []


def run_script(step, argv, base=SRC):
    r = subprocess.run([sys.executable, str(base / argv[0]), *argv[1:]], cwd=config.PROJECT_ROOT)
    if r.returncode != 0:
        raise SystemExit(f"step {step} failed (exit {r.returncode}); fix it and resume with --from {step}")


def run_step(step, offline=False, pinned=False):
    print(f"\n{'=' * 60}\nSTEP: {step}\n{'=' * 60}", flush=True)
    needs, argv = PLAN[step]
    if USB in needs and not usb_ready():
        raise SystemExit(f"step {step} reads {config.RAW_RTC_DIR}, which is not there: plug in the USB "
                         f"stick, or start after this step with --from")
    if argv is not None:
        if step == "db_sync":
            print("database backed up to", backup_db(), flush=True)
        if step == "report" and offline:
            argv = [*argv, "--no-llm"]
        if pinned:
            argv = [*argv, *pinned_args(step)]
        run_script(step, argv)
    elif step == "experiments":
        for name in DOC_EXPERIMENTS:
            print(f"-- experiments/{name}", flush=True)
            run_script(step, [name, str(SRC)], base=EXPERIMENTS)
    elif step == "search":
        import search
        results = search.search_granules()
        search.summarize_and_save(results)
    elif step == "submit_hyp3":
        import submit_hyp3
        hyp3 = submit_hyp3.get_hyp3_client()
        granules = submit_hyp3.load_granule_list()
        job_state = submit_hyp3.load_job_state()
        job_state = submit_hyp3.submit_jobs(hyp3, granules, job_state)
        submit_hyp3.poll_and_download(hyp3, job_state, workers=3)
    elif step == "preprocess":
        import preprocess
        aoi = config.load_aoi().geometry
        aoi_geom = aoi.union_all() if hasattr(aoi, "union_all") else aoi.unary_union
        preprocess.preprocess_all(config.RAW_RTC_DIR, aoi_geom, config.STACKED_DIR / "preprocessed")
    elif step == "landcover_mask":
        import fetch_landcover_mask
        fetch_landcover_mask.build_forest_mask()
    elif step == "stack":
        import stack
        stack.build_cube()
    elif step == "change_detect":
        import change_detect
        change_detect.run_change_detection()
    elif step == "vectorize":
        import vectorize
        vectorize.run_vectorization()
    elif step == "validate":
        import validate
        validate.run_validation()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="print the steps and what each needs, then stop")
    ap.add_argument("--from", dest="from_step", choices=STEPS, help="start at this step")
    ap.add_argument("--to", dest="to_step", choices=STEPS, help="stop after this step")
    ap.add_argument("--only", help="comma-separated steps to run (in pipeline order)")
    ap.add_argument("--offline", action="store_true", help="skip downloads (cached data); report without the LLM")
    ap.add_argument("--with-hyp3", action="store_true", help="also run search + submit_hyp3 (SPENDS CREDITS)")
    ap.add_argument("--pinned", action="store_true",
                    help="downloads fetch the committed run's inputs (reproduce/manifests, reproduce/inputs.json)")
    ap.add_argument("--skip-hyp3", action="store_true", help=argparse.SUPPRESS)   # the old flag; now the default
    ap.add_argument("--dry-run", action="store_true", help="print the steps that would run, then stop")
    a = ap.parse_args(argv)
    if a.list:
        for s in STEPS:
            print(f"  {s:<24} {', '.join(PLAN[s][0])}")
        return
    if a.from_step and a.to_step and STEPS.index(a.from_step) > STEPS.index(a.to_step):
        raise SystemExit("--from comes after --to")
    steps = select_steps(a.from_step, a.to_step, a.only.split(",") if a.only else None,
                         with_hyp3=a.with_hyp3 and not a.skip_hyp3, offline=a.offline, pinned=a.pinned)
    print("Running pipeline steps:", ", ".join(steps) or "none")
    if a.dry_run:
        return
    for step in steps:
        run_step(step, offline=a.offline, pinned=a.pinned)
    print("\nPipeline complete.")


if __name__ == "__main__":
    main()
