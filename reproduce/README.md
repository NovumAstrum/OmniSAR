# Reproducing the committed run

`setup_omnisar.py` in the repo root does everything below for a new machine. This folder holds
what it checks against.

| File | What it is |
|---|---|
| `inputs.json` | The run's inputs: radar track and dates, HyP3 options, Sentinel-2 scene lists, FIRMS window |
| `manifests/granule_list.json` | The 123 Sentinel-1 scenes (path 107, descending, 2022-06-09 to 2026-11-10) |
| `manifests/s2_scenes*.json` | The Sentinel-2 dates used for the park, the FAST test area and all of ICT |
| `expected_figures.json` | Every document figure of the committed run (`outputs/doc_numbers.json` without the database and desk-review sections) |
| `data_pack.json` | The data pack's parts with sizes and SHA-256 checksums, per part and per file, and the Zenodo record |
| `data_pack.py` | Builds, checks, downloads and unpacks the data pack |
| `figures.py` | Compares a run's figures with `expected_figures.json` |

`../requirements-lock.txt` pins every package version of the run (Python 3.14.4, GDAL 3.12.2).

## Two routes

- **Data pack** (`python3 setup_omnisar.py --pack`): the exact input files from Zenodo, checked
  file by file, then the pipeline offline. Every compared figure should match.
- **From source** (`python3 setup_omnisar.py --from-source`): the same scenes ordered again from
  HyP3 (the user's own Earthdata account and credits), Sentinel-2 from Earth Search by the listed
  dates, FIRMS for the same window. Only the reference files (OpenStreetMap snapshots, building
  footprints, WorldCover, Hansen) come from the pack. Figures can differ slightly: HyP3 runs
  today's processing software, and FIRMS replaces near-real-time hotspots with final ones.

## Making a new data pack (maintainers)

After a run whose figures should become the reference:

```bash
python src/doc_numbers.py
python reproduce/figures.py snapshot                       # -> expected_figures.json
python reproduce/data_pack.py build --out <folder with ~5 GB free>
python reproduce/data_pack.py verify --pack-dir <that folder>
```

`build` writes zip parts under 2 GB each (fine on FAT32 sticks) and `data_pack.json`. Zips are
written with fixed timestamps, so the same files always give the same checksums.

## Publishing on Zenodo

1. Sign in at https://zenodo.org. To practise first, use https://sandbox.zenodo.org, a separate
   test site whose records are not permanent.
2. Click **New upload** and drag in every `omnisar_data_*.zip` part. A record holds up to 50 GB.
3. Fill in the form:
   - **Resource type:** Dataset.
   - **Title:** "OmniSAR data pack: radar, optical and reference inputs for Islamabad Capital Territory, 2021–2026".
   - **Creators:** the team.
   - **Description:** the text below.
   - **Licence:** Open Data Commons Open Database License (ODbL) 1.0. The footprints and the
     OpenStreetMap data are ODbL, and the other sources allow redistribution with attribution.
4. Click **Reserve DOI**. The record number is the last part of the DOI, and it also appears in
   the address bar (`/uploads/<number>`).
5. Click **Publish**. Published files cannot be changed afterwards; a changed pack needs a
   **New version**, which gets a new record number.
6. Store the record number in the repo, then commit `reproduce/data_pack.json`:

   ```bash
   python reproduce/data_pack.py set-record <number> --doi 10.5281/zenodo.<number>
   ```

7. Check from a second machine (or a fresh clone): `python3 setup_omnisar.py --pack`.

Description for the record:

> Input data of OmniSAR (Huawei ICT Competition 2026–27, team OKB 634): everything needed to
> rerun its forest-loss and construction alerts for Islamabad Capital Territory without accounts
> or processing credits. Code and instructions: <repository URL>. Parts: Sentinel-1 RTC crops
> (123 scenes, path 107 descending, 2022-06-09 to 2026-11-10, processed by ASF HyP3, RTC_GAMMA,
> 20 m, gamma0 power); Sentinel-2 L2A early-winter scenes 2021–2026 resampled to the project grids;
> NASA FIRMS hotspots 2022-06 to 2026-11; ESA WorldCover 2021 tile N33E072; Hansen/UMD Global
> Forest Change v1.13 loss year; Microsoft Global ML Building Footprints (2026-02-03 release)
> clipped to ICT; OpenStreetMap places and police stations. Sources and licences: contains
> modified Copernicus Sentinel data [2021–2026] (ESA); NASA FIRMS (NASA open data); ESA
> WorldCover 2021 (CC BY 4.0); Hansen et al. 2013, Global Forest Change (CC BY 4.0); Microsoft
> building footprints (ODbL); © OpenStreetMap contributors (ODbL).
