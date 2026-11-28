"""
Central configuration for the SAR deforestation pipeline.

Every other script imports constants from here rather than hardcoding
paths/dates/thresholds, so you only ever change one file when you want to
re-target a different AOI, time range, or tune detection sensitivity.
"""
from pathlib import Path
import atexit
import gc
import json
import geopandas as gpd

# Free leftover raster and cube objects while the interpreter is still whole. Freed during
# shutdown instead, their cleanup fails and prints empty "Error in sys.excepthook" lines
# (Python 3.14; seen 2026-11-28 after stack.py and after run_pipeline's in-process steps).
atexit.register(gc.collect)

# --- Paths ---
PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"
DATA_DIR = PROJECT_ROOT / "data"
RAW_RTC_DIR = DATA_DIR / "raw_rtc"
STACKED_DIR = DATA_DIR / "stacked"
REFERENCE_DIR = DATA_DIR / "reference"
VECTORS_DIR = DATA_DIR / "vectors"
OUTPUTS_DIR = PROJECT_ROOT / "outputs"

AOI_PATH = CONFIG_DIR / "aoi_margalla.geojson"
# Official park area (includes Margalla range, Rawal Lake, Shakarparian).
# Hectare figures inherit any AOI error, so the AOI must be within tolerance.
# Check with: python src/aoi_tools.py check
OFFICIAL_AOI_AREA_HA = 17386
AOI_AREA_TOLERANCE = 0.05

# Wider area kept from every download: Islamabad Capital Territory (OSM
# relation 358002, fetched 2026-11-21; not an official survey line). The
# park sticks out west of ICT, so the kept area is ICT + park. Anything cut
# away here costs HyP3 credits to get back, so keep it generous: urban sites
# (FAST H-11) and later all-Islamabad runs read from the same downloads.
CROP_AOI_PATH = CONFIG_DIR / "aoi_islamabad.geojson"


# Urban branch test area (4 x 4 km around FAST-NUCES H-11/4) and its cube.
URBAN_AREA_PATH = CONFIG_DIR / "urban_test_area.geojson"
URBAN_CUBE_PATH = PROJECT_ROOT / "data" / "stacked" / "urban_cube.nc"

# --- AOI ---
def load_aoi():
    """Return the AOI as a GeoDataFrame (EPSG:4326) and its bounding box."""
    gdf = gpd.read_file(AOI_PATH)
    return gdf


def load_crop_area():
    """
    Shapely geometry (EPSG:4326) of everything we search for and keep: ICT +
    current park AOI + the OSM park outline, so whichever park outline ends
    up in use is already inside the downloads (re-downloading costs credits).
    """
    geoms = [load_aoi().geometry.union_all()]
    for extra in (CROP_AOI_PATH, CONFIG_DIR / "aoi_margalla_osm.geojson"):
        if extra.exists():
            geoms.append(gpd.read_file(extra).to_crs("EPSG:4326").geometry.union_all())
    from shapely.ops import unary_union
    return unary_union(geoms)


def load_city_area():
    """
    Shapely geometry (EPSG:4326) of the urban engine's area: ICT outside the park outline.
    Same area as the CDA building-control zone in zones.py; the park belongs to the forest engine.
    """
    ict = gpd.read_file(CROP_AOI_PATH).to_crs("EPSG:4326").geometry.union_all()
    return ict.difference(load_aoi().to_crs("EPSG:4326").geometry.union_all())


# --- Time range ---
# Sentinel-1 6-day repeat cycle (post-2026 constellation shift to 1C/1D).
# Start conservatively inside the current constellation's stable period.
SEARCH_START_DATE = "2022-06-01"  # >1 year before FAST D block (2024); full 2023 for Hansen
SEARCH_END_DATE = None  # None = up to today at run time

# --- Sentinel-1 search parameters ---
S1_PLATFORM = "SENTINEL-1"
S1_BEAM_MODE = "IW"
S1_PRODUCT_TYPE = "GRD_HD"   # High-res dual-pol GRD, what HyP3 RTC expects
S1_POLARIZATIONS = ["VV", "VH"]
# One track only (relative orbit + flight direction): mixing viewing
# geometries moves shadow/layover on slopes and looks like clearing.
# None = pick automatically the track with the most granules over the AOI.
# Pinned 2026-11-21 after checking every track over ICT + park (2023-06..2026-11):
#   path 5 DESC:  107 dates but frames end at 72.88E -> ~2% of the area. Unusable.
#   path 107 DESC: 95 dates, 1 frame/date, 100% cover, 9 gaps of 24-36 days.  <- chosen
#   path 100 ASC: 106 dates, 100% cover, but 2 frames on 17 dates (123 granules,
#                 ~30% more credits, mosaic seams).
#   path 173 ASC: misses ~8% of ICT.
S1_RELATIVE_ORBIT = 107
S1_FLIGHT_DIRECTION = "DESCENDING"
# A date counts only if its frames cover at least this share of the crop area;
# tracks that only graze the area are dropped before choosing.
MIN_DATE_COVERAGE = 0.99

# --- HyP3 job parameters ---
HYP3_JOB_TYPE = "RTC_GAMMA"
HYP3_DEM_NAME = "copernicus"       # Copernicus GLO-30 public DEM
HYP3_RESOLUTION = 20               # meters; 20m keeps file sizes/credit cost reasonable
HYP3_JOB_NAME_PREFIX = "margalla-def-mon"  # public job names -- keep generic, no sensitive info
HYP3_MAX_CONCURRENT_JOBS = 25       # stay well under free-tier throttling

# --- Preprocessing ---
SPECKLE_FILTER_SIZE = 5            # Lee filter window (pixels), odd number
DB_FLOOR = -30.0                   # clip absurdly low dB values (no-data/shadow) to this floor

# --- Change detection ---
BASELINE_MODE = "same_season"       # "same_season" or "trailing"
BASELINE_MONTHS = 8                 # window length, only for BASELINE_MODE = "trailing"
SAME_SEASON_HALF_DAYS = 45          # same_season: scenes within +-45 days of this day-of-year in earlier years
REMOVE_PARK_SHIFT = True            # subtract each date's median deviation over forest (weather)
# Chosen 2026-11-23 on the real 123-date Margalla cube vs Hansen GFC-2025 v1.13, 2023-2025
# (outputs/baseline_experiment.csv). Winter 2024 darkened the whole park by 1.42 dB (vs 0.65-0.84
# other winters), so the 8-month trailing baseline put 31 of its 32 events in Nov-Dec 2024:
#   variant                          loss px  events  Nov-Dec-24  our patches on Hansen  false-alarm rate
#   trailing 8 mo                      220      32        31          1/32                0.11%
#   trailing 12 mo                      43       6         5          1/6                 0.02%
#   same season                         85      10         2          1/7                 0.03%
#   same season + park shift removed    51       6         0          1/5                 0.01%  <- chosen
# (trailing + shift removal found nothing at all.) Recall is the open problem: every variant
# catches 1 of Hansen's 14 patches; Hansen-loss pixels drop only ~0.6-0.9 dB in VH
# (outputs/hansen_loss_radar_signal.csv), far below the -3 dB per-pixel threshold.
VH_DROP_THRESHOLD_DB = -3.0         # candidate-loss threshold: VH drop vs baseline median
MIN_CONSECUTIVE_CONFIRMATIONS = 4   # trip scene + 3 follow-ups must all agree (cuts noise)
# Follow-up scenes must sit below this fraction of the threshold (-2.0 dB at -3.0).
# Chosen 2026-11-22 on synthetic noise (sd 1 dB, 150 scenes, 4 one-scene -8 dB
# "rain" dips per pixel; 5,000 pixels), with re-scanning after unconfirmed trips:
#   rule                          false alarms   real drops found (-3/-4/-5 dB)   delay
#   old: no re-scan, 1 x -1.5      9.4%          0% (an early dip blinded it)    12 d
#   re-scan, 2 x -2.0              0.7%          89 / 99.7 / 99.7%                24 d
#   re-scan, 3 x -2.0  (chosen)    0.04%         79 / 99.7 / 100%                 36 d
# False alarms are worse than misses; clear-cuts typically drop VH by >= 4 dB.
CONFIRM_FRACTION = 2 / 3
MIN_PATCH_PIXELS = 4                # ignore change blobs smaller than this (speckle-sized noise)

# --- Forest mask (a-priori, from a static land cover product) ---
# You'll fetch/clip this once in Phase 1 setup; see src/fetch_landcover_mask.py
FOREST_MASK_PATH = REFERENCE_DIR / "worldcover_forest_mask.tif"

# --- Validation reference ---
HANSEN_GFC_DIR = REFERENCE_DIR / "hansen_gfc"

# --- Credentials ---
# Earthdata Login (EDL) credentials are read from environment variables
# EARTHDATA_USERNAME / EARTHDATA_PASSWORD (loaded via .env, see .env.example).
# Never hardcode credentials in this file.
