# OmniSAR

Team OKB 634, Huawei ICT Competition 2026–27 (Innovation track, Middle East & Central Asia).

OmniSAR watches Islamabad Capital Territory with Sentinel-1 radar, which sees through cloud and
monsoon rain. It turns sustained changes into alerts and sends each alert to the office that owns
the land: a forest office, CDA building control or a police station. Every figure in its reports is
checked against the database before it goes out.

Two detectors share one pipeline:

- **Forest loss** in Margalla Hills National Park. Sentinel-2 dry-season burn index (dNBR) finds
  partial canopy loss; radar (VH) is the all-weather, high-confidence check; NASA FIRMS hotspots
  say whether a fire caused it. An alert is *high* when a second independent source agrees.
- **New construction** across ICT outside the park. A sustained rise in radar VV backscatter:
  an open concrete or steel frame acts as a corner reflector and lights up. Sentinel-2 and building
  footprints then exclude alerts on green land, water and existing buildings.

```
Sentinel-1 (HyP3 RTC) ─► preprocess ─► change detection ─┐
Sentinel-2, FIRMS, WorldCover, footprints ───────────────┴─► alerts ─► zones ─► tickets / watchlist
                                                                             │
                                          viewer (admin + offices) ◄─────────┤
                                          report (numbers verified) ◄────────┘
```

The figures the competition document quotes are in `outputs/doc_numbers.md`, each with the file
and key it comes from (`python src/doc_numbers.py` rebuilds it). This README quotes none, so it
cannot go stale.

## Reproduce the results

```bash
python3 setup_omnisar.py --pack
```

The starter installs the exact package versions (`requirements-lock.txt`), downloads the data pack
from Zenodo (4.47 GB in 5 parts, checked file by file against `reproduce/data_pack.json`), runs the whole
pipeline offline and the tests, and then compares every figure in `outputs/doc_numbers.md` with the
committed run (`reproduce/expected_figures.json`). It ends with the command that starts the viewer.
No accounts, keys or credits are needed. Expect about an hour plus the download. It needs about
16 GB of RAM and 15 GB of free disk, and was made on Python 3.14 (with another version, add
`--loose`). If it is interrupted, run it again: it resumes.

- `--pack-dir DIR`: the data pack's zip parts are already on disk (a USB stick, a shared drive).
- `--from-source`: fetch the inputs from the original services with your own accounts. It asks
  for your NASA Earthdata login and FIRMS key, orders the same 123 radar scenes from HyP3 (1,845 of
  your HyP3 credits; it asks before submitting), and fetches the listed Sentinel-2 scenes. Figures
  can differ slightly from the committed run, because HyP3 runs today's processing software.

What is pinned, and how to publish a new data pack: `reproduce/README.md`.

## Setup (development)

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env        # then fill in the keys (never commit .env)
```

Keys in `.env`: `EARTHDATA_USERNAME` / `EARTHDATA_PASSWORD` (NASA Earthdata: Sentinel-1 search and
HyP3), `FIRMS_MAP_KEY` (free NASA FIRMS key), `GEMINI_API_KEY` (optional; without it the report
uses its template).

## Run

```bash
python src/run_pipeline.py --list            # every step and what it needs (USB, internet, credits)
python src/run_pipeline.py                   # the whole chain except HyP3; spends nothing
python src/run_pipeline.py --offline         # no downloads: cached data, template report
python src/run_pipeline.py --from forest_alerts --to report
python src/run_pipeline.py --with-hyp3       # also orders radar scenes: SPENDS HyP3 CREDITS
```

The database step backs `data/omnisar.db` up first. Stop the viewer before a full run: on a 16 GB
laptop the forest step ran out of memory while the viewer was running. Each script's docstring
says what it reads and writes; `--only <step>` runs one step on its own.

Viewer and API:

```bash
python src/api.py                            # http://127.0.0.1:8000 (API docs at /docs)
python src/api.py --db <copy>.db             # on a copy of the database, for demos and testing
```

The viewer has an admin view and one view per office (demo roles, no logins). The admin promotes
construction alerts to offices; forest alerts route by tier (high → ticket, medium → watchlist).
Offices move tickets through acknowledged → inspected (confirmed / false) → resolved, and precision
is computed from those inspections only.

## Tests

```bash
pytest tests/                                # no data or keys needed
```

One expected `xfail`: the park outline from OpenStreetMap covers the forested ridge only, about half
the official park area. Hectares are reported "within the OSM park boundary".

## Repository

| Path | What it holds |
|---|---|
| `src/search.py`, `submit_hyp3.py`, `clip_rtc.py` | Sentinel-1 scene search, HyP3 RTC orders and downloads, cropping |
| `src/preprocess.py`, `stack.py` | Mosaic, mask-aware Lee filter, dB; time-series cube |
| `src/change_detect.py`, `vectorize.py`, `validate.py` | Radar forest-loss detector, polygons, check against Hansen GFC |
| `src/fetch_s2_dry.py`, `fetch_firms.py`, `fetch_landcover_mask.py` | Sentinel-2 winter scenes, FIRMS hotspots, WorldCover forest mask |
| `src/forest_alerts.py` | The forest alert layer (S2 + radar + FIRMS, tiers, cause) |
| `src/urban_detect.py`, `urban_ict.py`, `urban_checks.py` | Construction detector (test area, all of ICT in tiles), S2 and footprint checks |
| `src/zones.py`, `omnisar_db.py` | Office zones; alerts → zones → tickets / watchlist, lifecycle, precision |
| `src/report.py` | Briefing from the database; LLM text only if every number and rule checks out |
| `src/api.py`, `evidence.py`, `imagery.py`, `places.py`, `buildings.py`, `web/` | Viewer backend and front end |
| `src/review_sites.py` | Desk-review sheet (Google Earth) and its scoring |
| `src/doc_numbers.py`, `run_pipeline.py` | Document figures with sources; the whole chain in one command |
| `setup_omnisar.py`, `reproduce/` | Starter script; pinned inputs, data pack, expected figures |
| `experiments/` | The analyses behind design choices (see its README) |
| `config/` | Park and ICT outlines, routing rules, zones |

`data/` and `outputs/` hold downloads and results and are not committed.

## Limits, stated plainly

- Zones are illustrative, built from OpenStreetMap (official beat, sector and police boundaries are
  not public). The admin can upload official boundaries in the viewer.
- Radar alone misses most partial canopy loss in Margalla; Sentinel-2 carries forest recall and
  radar carries confidence and the monsoon months.
- Construction precision is not known yet: the ICT-wide layer is shown to the admin but sends
  nothing to offices until the admin promotes an alert. A Google Earth desk review
  (`src/review_sites.py`) is the first check; field inspections recorded in the viewer are the real one.
- Area-level only: no owner, parcel or personal data anywhere in the system.

## Data and licences

The code is under the MIT licence (`LICENSE`). The data keep their own licences:

Contains modified Copernicus Sentinel-1 and Sentinel-2 data (ESA), processed by ASF HyP3. NASA
FIRMS fire hotspots. Hansen/UMD/Google/USGS/NASA Global Forest Change. ESA WorldCover 2021.
© OpenStreetMap contributors (ODbL). Microsoft Global ML Building Footprints (ODbL). Basemaps:
Stadia Maps / OpenMapTiles, EOX Sentinel-2 cloudless (CC BY-NC-SA).
