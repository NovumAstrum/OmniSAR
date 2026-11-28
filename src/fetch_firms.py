"""
NASA FIRMS active-fire hotspots for the park (plus a margin), for a date range.

Why: Margalla loses canopy mostly to fire (press: 146 fires in 3 years), much of it partial
(scorch), which radar barely sees and Hansen often does not count. FIRMS says where and when a
fire was burning from space, so it can confirm or explain other alerts, and it is a fire alert
layer in its own right (master doc, Branch C).

Needs a free key in .env as FIRMS_MAP_KEY (https://firms.modaps.eosdis.nasa.gov/api/map_key/).
The key is never printed or logged.

Sources: VIIRS (375 m; S-NPP, NOAA-20, NOAA-21) and MODIS (1 km); standard-processing (SP)
archives where available, near-real-time (NRT) after. Area API returns at most 5 days per call.

Run:
    python src/fetch_firms.py                       # 2022-06-01 .. today
    python src/fetch_firms.py --start 2024-01-01 --end 2024-12-31
Writes data/reference/firms_park.csv (resumable: cached per source and 5-day window). A cached
window counts as final only if it was written more than SETTLE_DAYS after its last day:
near-real-time files for recent days keep growing, so those are fetched again on the next run.
"""
import argparse
import io
import os
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import requests
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402

API = "https://firms.modaps.eosdis.nasa.gov/api"
SOURCES = ["VIIRS_SNPP", "VIIRS_NOAA20", "VIIRS_NOAA21", "MODIS"]
MARGIN_DEG = 0.02           # ~2 km around the park
MAX_DAYS = 5                # area API: "Invalid day range. Expects [1..5]" (checked 2026-11-23)
CACHE_DIR = config.REFERENCE_DIR / "firms_cache"
OUT_PATH = config.REFERENCE_DIR / "firms_park.csv"
SETTLE_DAYS = 2             # NRT data for a day can still arrive a day or two later


def get_key():
    load_dotenv(config.PROJECT_ROOT / ".env")
    key = os.environ.get("FIRMS_MAP_KEY", "").strip()
    if not key:
        raise RuntimeError("FIRMS_MAP_KEY not set in .env (free key: firms.modaps.eosdis.nasa.gov/api/map_key/)")
    return key


def _redact(text, key):
    return str(text).replace(key, "<KEY>")


def availability(key, session, attempts=4):
    """Which datasets cover which dates. Retries (the FIRMS server can be slow) and caches
    the last good answer in CACHE_DIR so a rerun works even when this endpoint stalls."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache = CACHE_DIR / "availability.csv"
    for attempt in range(1, attempts + 1):
        try:
            r = session.get(f"{API}/data_availability/csv/{key}/all", timeout=(30, 120))
            r.raise_for_status()
            cache.write_text(r.text)
            break
        except Exception as e:
            print(f"  availability attempt {attempt} failed: {_redact(e, key)[:100]}", flush=True)
            time.sleep(15 * attempt)
    if not cache.exists():
        raise RuntimeError("FIRMS availability unreachable and no cached copy; try again later")
    df = pd.read_csv(io.StringIO(cache.read_text()))
    return {row.data_id: (pd.Timestamp(row.min_date).date(), pd.Timestamp(row.max_date).date())
            for row in df.itertuples()}


def cache_is_final(path, d, n, settle_days=SETTLE_DAYS):
    """True if the cached window [d, d+n-1] was written more than settle_days after its last
    day. Earlier copies may miss late NRT hotspots (before 2026-11-25 they were kept forever)."""
    if not path.exists():
        return False
    written = date.fromtimestamp(path.stat().st_mtime)
    return (written - (d + timedelta(days=n - 1))).days > settle_days


def windows(start, end, days=MAX_DAYS):
    d = start
    while d <= end:
        n = min(days, (end - d).days + 1)
        yield d, n
        d += timedelta(days=n)


def plan_requests(avail, start, end):
    """(dataset_id, window_start, n_days): SP where it exists, NRT for later dates."""
    jobs = []
    for src in SOURCES:
        for kind in ("SP", "NRT"):
            did = f"{src}_{kind}"
            if did not in avail:
                continue
            lo, hi = avail[did]
            if kind == "NRT" and f"{src}_SP" in avail:
                lo = max(lo, avail[f"{src}_SP"][1] + timedelta(days=1))   # don't double up
            a, b = max(start, lo), min(end, hi)
            if a <= b:
                jobs += [(did, d, n) for d, n in windows(a, b)]
    return jobs


RATE_LIMIT_TEXT = "exceeding allowed transaction limit"
RATE_LIMIT_WAIT_S = 60
RATE_LIMIT_MAX_WAITS = 15       # the limit is per 10 minutes; 15 one-minute waits is plenty


def get_window(session, key, did, area, n, d, attempts=4, sleep=time.sleep):
    """
    One area request. Returns the CSV text, or None if the network kept failing.
    FIRMS answers 400 "Exceeding allowed transaction limit" when the key's
    5,000-transactions-per-10-minutes budget is spent (each request counts as
    several); that means WAIT and retry, not fail (crashed at request ~800 on
    2026-11-24). Any other 4xx is a real error and is raised.
    """
    url = f"{API}/area/csv/{key}/{did}/{area}/{n}/{d.isoformat()}"
    tries = waits = 0
    while tries < attempts:
        try:
            r = session.get(url, timeout=(30, 120))
            if r.status_code == 400 and RATE_LIMIT_TEXT in r.text.lower():
                waits += 1
                if waits > RATE_LIMIT_MAX_WAITS:
                    raise RuntimeError("FIRMS transaction limit did not reset; try again later")
                print(f"  FIRMS usage limit reached; waiting {RATE_LIMIT_WAIT_S} s for it to reset "
                      f"({waits}/{RATE_LIMIT_MAX_WAITS})", flush=True)
                sleep(RATE_LIMIT_WAIT_S)
                continue
            r.raise_for_status()
            if r.text.lstrip().lower().startswith(("invalid", "error")):
                raise RuntimeError(r.text[:120])
            return r.text
        except requests.HTTPError as e:
            if e.response is not None and 400 <= e.response.status_code < 500:
                raise RuntimeError(f"{did} {d}: FIRMS rejected the request ({e.response.status_code}): "
                                   f"{_redact(e.response.text, key)[:120]}") from None
            tries += 1
            print(f"  {did} {d}: attempt {tries} failed: {_redact(e, key)[:120]}", flush=True)
            sleep(10 * tries)
        except requests.RequestException as e:   # network hiccup: back off, retry
            tries += 1
            print(f"  {did} {d}: attempt {tries} failed: {_redact(e, key)[:120]}", flush=True)
            sleep(10 * tries)
    return None


def fetch(start, end, session=None, pause_s=0.3):
    key = get_key()
    session = session or requests.Session()
    minx, miny, maxx, maxy = config.load_aoi().to_crs("EPSG:4326").total_bounds
    area = f"{minx - MARGIN_DEG:.4f},{miny - MARGIN_DEG:.4f},{maxx + MARGIN_DEG:.4f},{maxy + MARGIN_DEG:.4f}"
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    print("Asking FIRMS which datasets cover the period...", flush=True)
    jobs = plan_requests(availability(key, session), start, end)
    print(f"{len(jobs)} requests over {start}..{end} for area {area}", flush=True)
    frames = []
    for i, (did, d, n) in enumerate(jobs, 1):
        cache = CACHE_DIR / f"{did}_{d.isoformat()}_{n}.csv"
        if not cache_is_final(cache, d, n):
            text = get_window(session, key, did, area, n, d)
            if text is None:
                if not cache.exists():
                    print(f"  {did} {d}: SKIPPED; rerun later", flush=True)
                    continue
                print(f"  {did} {d}: refresh failed; using the earlier copy", flush=True)
            else:
                cache.write_text(text)
            time.sleep(pause_s)
        txt = cache.read_text()
        if txt.strip() and len(txt.strip().splitlines()) > 1:
            df = pd.read_csv(io.StringIO(txt))
            df["dataset"] = did
            frames.append(df)
        if i % 50 == 0:
            print(f"  {i}/{len(jobs)} requests done", flush=True)
    if not frames:
        out = pd.DataFrame(columns=["latitude", "longitude", "acq_date", "acq_time", "dataset", "confidence", "frp"])
    else:
        out = pd.concat(frames, ignore_index=True)
        keep = [c for c in ["latitude", "longitude", "acq_date", "acq_time", "satellite", "instrument",
                            "confidence", "frp", "daynight", "dataset"] if c in out.columns]
        out = out[keep].drop_duplicates().sort_values(["acq_date", "acq_time"])
    out.to_csv(OUT_PATH, index=False)
    print(f"Wrote {len(out)} hotspots to {OUT_PATH}")
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", default="2022-06-01")
    ap.add_argument("--end", default=date.today().isoformat())
    a = ap.parse_args()
    fetch(date.fromisoformat(a.start), date.fromisoformat(a.end))
