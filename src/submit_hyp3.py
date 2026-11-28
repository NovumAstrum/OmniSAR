"""
Step 2: Submit Sentinel-1 granules to ASF HyP3 for RTC (Radiometric Terrain
Correction) processing, then download the results.

This is the slow, credit-consuming step -- HyP3 jobs queue and can take
minutes to hours depending on system load. This script is built to be
RESUMABLE: it tracks job state in a local JSON file, so if it crashes or you
Ctrl-C it, re-running picks up where it left off instead of re-submitting
duplicate jobs (which would burn credits for no reason).

Requires a NASA Earthdata Login account (free): https://urs.earthdata.nasa.gov
Credentials are read from a local .env file -- see .env.example.

Run standalone (after search.py has produced data/granule_list.json):
    python src/submit_hyp3.py

Cost note: RTC_GAMMA jobs cost HyP3 credits per scene (varies with area/
resolution). HyP3 Basic gives 10,000 free credits/month. Check job cost
estimates in the HyP3 docs before submitting a large batch; this script
prints a granule count up front and asks for confirmation.
"""
import json
import os
import time
import zipfile
from pathlib import Path

import requests

from dotenv import load_dotenv
import hyp3_sdk as sdk

import clip_rtc
import config
import tracks

load_dotenv(config.PROJECT_ROOT / ".env")  # repo-root .env, whatever the cwd

JOB_STATE_PATH = config.DATA_DIR / "hyp3_job_state.json"


def get_hyp3_client():
    """
    Authenticate against HyP3 using Earthdata Login credentials.

    hyp3_sdk also supports reading from a ~/.netrc file automatically if you
    prefer that over environment variables -- either works.
    """
    username = os.environ.get("EARTHDATA_USERNAME")
    password = os.environ.get("EARTHDATA_PASSWORD")

    if not username or not password:
        raise RuntimeError(
            "EARTHDATA_USERNAME / EARTHDATA_PASSWORD not set.\n"
            "Copy .env.example to .env and fill in your Earthdata Login credentials.\n"
            "(Free account: https://urs.earthdata.nasa.gov/users/new)"
        )

    return sdk.HyP3(username=username, password=password)


def load_granule_list():
    granule_path = config.DATA_DIR / "granule_list.json"
    if not granule_path.exists():
        raise FileNotFoundError(
            f"{granule_path} not found -- run src/search.py first."
        )
    with open(granule_path) as f:
        granules = json.load(f)
    # Refuse to spend credits on a mixed-track list (e.g. one saved by an
    # older search.py). Mixed geometry = false alarms on slopes.
    tracks.assert_single_track(granules)
    return granules


def load_job_state():
    """Local record of {fileID: hyp3_job_id} for submitted jobs, so reruns don't duplicate."""
    if JOB_STATE_PATH.exists():
        with open(JOB_STATE_PATH) as f:
            return json.load(f)
    return {}


def save_job_state(state):
    with open(JOB_STATE_PATH, "w") as f:
        json.dump(state, f, indent=2)


def hyp3_granule_name(record):
    """
    Scene name HyP3 accepts, e.g. 'S1A_IW_GRDH_1SDV_..._3FDF'. ASF's fileID
    adds a product suffix ('..._3FDF-GRD_HD') that HyP3 rejects with a 400
    (seen 2026-11-21, no credits charged).
    """
    name = record.get("sceneName") or record["fileID"]
    return name.split("-")[0]


def adopt_existing_jobs(hyp3, granules, job_state):
    """
    Add jobs already on the HyP3 account for these granules to job_state, so
    they are never paid for twice (e.g. after a crash between submit and save,
    or when job state was lost). Matches on scene name + RTC_GAMMA + our
    resolution; skips FAILED jobs so those can be retried.
    """
    by_scene = {hyp3_granule_name(g): g["fileID"] for g in granules}
    adopted = 0
    for job in hyp3.find_jobs(job_type=config.HYP3_JOB_TYPE, name=config.HYP3_JOB_NAME_PREFIX):
        params = job.job_parameters or {}
        scene = (params.get("granules") or [None])[0]
        fid = by_scene.get(scene)
        if (fid and fid not in job_state and job.status_code != "FAILED"
                and int(params.get("resolution", config.HYP3_RESOLUTION)) == config.HYP3_RESOLUTION):
            job_state[fid] = job.job_id
            adopted += 1
    if adopted:
        print(f"Found {adopted} job(s) already on the account for these granules; not resubmitting them.")
        save_job_state(job_state)
    return job_state


def submit_jobs(hyp3, granules, job_state, dry_run=False):
    """Submit an RTC job for every granule not already tracked in job_state."""
    job_state = adopt_existing_jobs(hyp3, granules, job_state)
    to_submit = [g for g in granules if g["fileID"] not in job_state]

    print(f"{len(granules)} granules total, {len(to_submit)} not yet submitted.")

    if not to_submit:
        print("Nothing new to submit.")
        return job_state

    if dry_run:
        print("[DRY RUN] Would submit the following granules:")
        for g in to_submit:
            print(f"  {g['fileID']}")
        return job_state

    # Confirm before spending credits
    print(f"About to submit {len(to_submit)} RTC_GAMMA jobs to HyP3.")
    confirm = input("Proceed? [y/N] ").strip().lower()
    if confirm != "y":
        print("Aborted.")
        return job_state

    for g in to_submit:
        file_id = g["fileID"]
        job_name = f"{config.HYP3_JOB_NAME_PREFIX}"
        try:
            job = hyp3.submit_rtc_job(
                granule=hyp3_granule_name(g),
                name=job_name,
                dem_name=config.HYP3_DEM_NAME,
                resolution=config.HYP3_RESOLUTION,
                radiometry="gamma0",
                scale="power",
                speckle_filter=False,   # we do our own speckle filtering in preprocess.py
                dem_matching=False,
                include_dem=False,
                include_inc_map=False,
            )
            # hyp3_sdk >= 7 returns a Batch of one job, older versions a Job.
            # Reading .job_id off a Batch crashed AFTER the job was charged,
            # so nothing was saved and a rerun would pay again.
            job = job.jobs[0] if hasattr(job, "jobs") else job
            job_state[file_id] = job.job_id
            print(f"Submitted {file_id} -> job {job.job_id}")
        except Exception as e:
            print(f"FAILED to submit {file_id}: {e}")

        save_job_state(job_state)  # persist after every submission, not just at the end

    return job_state


MIN_FREE_BYTES = 2_000_000_000  # one full-scene zip (~1 GB) plus headroom
NETWORK_ERRORS = (requests.exceptions.RequestException,)
TIMEOUT_S = (30, 120)  # connect, and max silence mid-download before giving up on it


class IncompleteDownload(requests.exceptions.RequestException):
    """Connection ended before the whole file arrived."""


class DownloadStopped(Exception):
    """Ctrl+C asked the download to stop; the .part file is kept for resuming."""


def download_with_resume(url, dest, session=None, timeout=TIMEOUT_S, chunk=8 * 2**20, log=print,
                         stop=None):
    """
    Download url to dest, resuming a partial download instead of starting
    over. Bytes go to '<dest>.part' and it is renamed only once complete,
    so a half file never looks finished. Raises a requests exception on any
    network problem (dropped Wi-Fi, stall longer than timeout[1] s); call
    again later to continue from where it stopped.

    hyp3_sdk's own downloader has no timeout (a dropped connection can hang
    forever) and restarts a 1 GB file from zero after any error.
    """
    dest = Path(dest)
    part = dest.with_name(dest.name + ".part")
    have = part.stat().st_size if part.exists() else 0
    session = session or requests.Session()
    headers = {"Range": f"bytes={have}-"} if have else {}

    with session.get(url, stream=True, timeout=timeout, headers=headers) as r:
        if r.status_code == 416 and have:      # nothing left to send: already complete
            part.replace(dest)
            return dest
        r.raise_for_status()
        if have and r.status_code != 206:      # server ignored the range: start over
            have = 0
        total = have + int(r.headers.get("content-length", 0) or 0)
        if have:
            log(f"    resuming {dest.name} at {have / 1e6:,.0f} / {total / 1e6:,.0f} MB")
        # next 25% step above where we are (a resumed file starts part-way)
        next_mark = (int(4 * have / total) + 1) / 4 if total else 0.25
        with open(part, "ab" if have else "wb") as f:
            for block in r.iter_content(chunk_size=chunk):
                if stop is not None and stop.is_set():
                    raise DownloadStopped(dest.name)
                f.write(block)
                have += len(block)
                if total and have / total >= next_mark:
                    log(f"    {dest.name[:40]}... {have / total:4.0%} of {total / 1e6:,.0f} MB")
                    next_mark += 0.25
    if total and have != total:
        raise IncompleteDownload(f"{dest.name}: got {have} of {total} bytes")
    part.replace(dest)
    return dest


def _job_statuses(hyp3, job_ids):
    """{job_id: Job} for our tracked jobs, in one listing call where possible."""
    wanted = set(job_ids)
    jobs = {j.job_id: j for j in hyp3.find_jobs(job_type=config.HYP3_JOB_TYPE,
                                                 name=config.HYP3_JOB_NAME_PREFIX)
            if j.job_id in wanted}
    for jid in wanted - set(jobs):  # not in the listing (renamed, other type): ask directly
        jobs[jid] = hyp3.get_job_by_id(jid)
    return jobs


# One full-scene RTC zip, rounded up. Measured at 20 m: ~1.0 GB. A 10 m product has 4x the
# pixels; 4.5 GB is an estimate until one is measured. The staging guard uses this, so it must
# follow the resolution or a 10 m run could fill the laptop.
ZIP_BYTES_BY_RES = {30: 600_000_000, 20: 1_100_000_000, 10: 4_500_000_000}


def zip_bytes(resolution=None):
    res = int(resolution or config.HYP3_RESOLUTION)
    if res not in ZIP_BYTES_BY_RES:
        raise ValueError(f"No zip size estimate for {res} m; add one to ZIP_BYTES_BY_RES")
    return ZIP_BYTES_BY_RES[res]


STAGING_RESERVE = 1_000_000_000  # never let staging downloads push the laptop below this


def _staged_bytes(stage_dir):
    """
    Bytes in the staging folder. Worker threads delete zips after cropping,
    so a file listed here can vanish before it is measured; that must not
    crash the run (it did in a test on 2026-11-23).
    """
    total = 0
    for f in list(stage_dir.iterdir()):
        try:
            total += f.stat().st_size
        except FileNotFoundError:
            pass
    return total


def _download_and_crop(job, stage_dir, out_dir, aoi_geom, download):
    """Fetch one job's zip into stage_dir (fast local disk), crop it into out_dir, delete the zip."""
    for f in job.files:
        stale = out_dir / f["filename"]          # left by an interrupted older run
        stale.unlink(missing_ok=True)
        path = Path(download(f["url"], stage_dir / f["filename"]))
        if path.suffix == ".zip":
            try:
                clip_rtc.shrink_product_zip(path, out_dir, aoi_geom)
            except zipfile.BadZipFile:
                path.unlink(missing_ok=True)     # corrupt: fetch it fresh next time
                raise IncompleteDownload(f"{path.name} was corrupt; will re-download")
    (out_dir / f"{job.job_id}.done").touch()


def poll_and_download(hyp3, job_state, out_dir=None, stage_dir=None, workers=1, poll_s=60,
                      net_wait_s=60, free_bytes=None, download=None, sleep=time.sleep):
    """
    Download every finished job as soon as it is ready and crop it to the
    AOI. Built for flaky, per-connection-throttled uni Wi-Fi and a slow USB:

      * `workers` downloads run at once (measured 2026-11-23 at FAST: one
        connection 12.4 MB/s, three 21 MB/s);
      * each ~1 GB zip lands in stage_dir on the laptop SSD and is cropped
        there; only the ~34 MB crop is written to out_dir (the USB writes at
        ~13 MB/s, slower than the Wi-Fi);
      * a dropped or stalled connection never kills the run: it waits
        net_wait_s, then resumes the same file where it stopped;
      * Ctrl+C stops within seconds and keeps partial files for resuming;
        a job is marked done only after its crop is written;
      * expired/failed jobs are reported and skipped;
      * stops when out_dir has < MIN_FREE_BYTES free, and never starts a
        staging download that could push the laptop below STAGING_RESERVE.
    """
    import shutil
    import threading
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

    from hyp3_sdk.exceptions import HyP3SDKError

    out_dir = Path(out_dir or config.RAW_RTC_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(stage_dir or (config.DATA_DIR / "download_tmp"))
    stage_dir.mkdir(parents=True, exist_ok=True)
    free_bytes = free_bytes or (lambda path: shutil.disk_usage(path).free)
    stop = threading.Event()
    download = download or (lambda url, dest: download_with_resume(url, dest, stop=stop))

    job_ids = list(job_state.values())
    if not job_ids:
        print("No jobs tracked yet -- run submit_jobs first.")
        return

    aoi_geom = config.load_crop_area()  # ICT + park, see config.CROP_AOI_PATH
    gave_up = set()  # failed or expired
    print(f"Tracking {len(job_ids)} jobs, {workers} download(s) at a time. Zips are staged in "
          f"{stage_dir}, crops go to {out_dir}.")

    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        while True:
            try:
                jobs = _job_statuses(hyp3, job_ids)
            except NETWORK_ERRORS as e:
                print(f"  network down while checking job status ({type(e).__name__}); "
                      f"retrying in {net_wait_s} s")
                sleep(net_wait_s)
                continue

            done = {jid for jid in job_ids if (out_dir / f"{jid}.done").exists()}
            failed = {jid for jid, j in jobs.items() if j.status_code == "FAILED"}
            ready = [jid for jid in job_ids if jobs[jid].status_code == "SUCCEEDED"
                     and jid not in done and jid not in gave_up]
            waiting = [jid for jid in job_ids if jobs[jid].status_code not in ("SUCCEEDED", "FAILED")]
            print(f"  {len(done)}/{len(job_ids)} downloaded, {len(ready)} ready, "
                  f"{len(waiting)} still processing, {len(failed)} failed")

            queue, running, network_trouble, n_ok, halt = list(ready), {}, False, 0, False
            while queue or running:
                # start as many as allowed (workers, disk space, no network trouble)
                while queue and len(running) < workers and not network_trouble:
                    if free_bytes(out_dir) < MIN_FREE_BYTES:
                        print(f"STOPPED: less than {MIN_FREE_BYTES / 1e9:.0f} GB free in {out_dir}. "
                              "Free some space and run again; nothing is lost.")
                        queue.clear()
                        halt = True
                        break
                    # Space still to be claimed: a full zip per running + new download, minus
                    # what their partial files already occupy (free space already shows that).
                    staged = _staged_bytes(stage_dir)
                    still_needed = max(0, (len(running) + 1) * zip_bytes() - staged)
                    if free_bytes(stage_dir) < still_needed + STAGING_RESERVE:
                        if running:
                            break                 # wait for one to finish, then try again
                        print(f"STOPPED: not enough room on the laptop to stage a download in {stage_dir}.")
                        queue.clear()
                        halt = True
                        break
                    jid = queue.pop(0)
                    if jobs[jid].expired():
                        print(f"  SKIPPED job {jid}: expired at HyP3")
                        gave_up.add(jid)
                        continue
                    running[pool.submit(_download_and_crop, jobs[jid], stage_dir, out_dir,
                                        aoi_geom, download)] = jid
                if not running:
                    break
                finished, _ = wait(list(running), return_when=FIRST_COMPLETED)
                for fut in finished:
                    jid = running.pop(fut)
                    try:
                        fut.result()
                    except NETWORK_ERRORS as e:
                        if not network_trouble:
                            print(f"  network problem ({type(e).__name__}); partial files are kept and "
                                  f"resume after a {net_wait_s} s wait")
                        network_trouble = True
                        continue
                    except HyP3SDKError as e:
                        print(f"  SKIPPED job {jid}: {e}")
                        gave_up.add(jid)
                        continue
                    n_ok += 1
                    print(f"  [{len(done) + n_ok}/{len(job_ids)}] downloaded and cropped job {jid}")
                if network_trouble:
                    queue.clear()                 # let running ones finish, then wait it out

            if halt:
                break
            if network_trouble:
                sleep(net_wait_s)
                continue
            if not waiting:
                break
            sleep(poll_s)
    except KeyboardInterrupt:
        print("\nStopping (Ctrl+C): finishing nothing new, keeping partial downloads for next time...")
        stop.set()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    pool.shutdown(wait=True)

    left = [jid for jid in job_ids if not (out_dir / f"{jid}.done").exists()]
    if failed:
        print(f"WARNING: {len(failed)} jobs failed at HyP3: {sorted(failed)}")
    if left:
        print(f"{len(left)} job(s) not downloaded (failed or expired). Re-run to retry.")
    print("Done.")


if __name__ == "__main__":
    hyp3 = get_hyp3_client()
    granules = load_granule_list()
    job_state = load_job_state()

    job_state = submit_jobs(hyp3, granules, job_state)
    poll_and_download(hyp3, job_state, workers=3)
