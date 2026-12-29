"""
EIA Weekly Retail Gasoline Price Data Connector (src/eia_retail_feed.py)
Issue #403: EIA weekly retail prices by PADD/state as evaluation ground truth.

Ingests official U.S. EIA / FRED weekly regular retail gasoline prices ($/gal) across:
- U.S. National Regular Retail (GASREGW / EMM_EPM0_PTE_NUS_DPG)
- PADD 1B Central Atlantic (GASREGW01B / EMM_EPM0_PTE_R1Y_DPG) -> Newark, DE
- PADD 1C Lower Atlantic (GASREGW01C / EMM_EPM0_PTE_R1Z_DPG) -> Greenville, NC / Charlotte, NC / Port St. Lucie, FL
- PADD 2 Midwest (GASREGWMW / EMM_EPM0_PTE_R20_DPG) -> Tulsa, OK / Cincinnati, OH / Cincinnati, KY
- State Series:
  - Oklahoma (GASREGWOK)
  - Ohio (GASREGWOH)
  - Kentucky (GASREGWKY)
  - North Carolina (GASREGWNC)
  - Florida (GASREGWFL)
  - California (GASREGWCA / EMM_EPM0_PTE_SCA_DPG) -> Oakland, CA / Bay Area

Provides lookahead-safe point-in-time querying for prediction backfill evaluation
and bitemporal persistence in data/eia_retail_vintages.json.
"""

import os
import re
import json
import logging
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Any, Optional, List, Set, Tuple, Union
import pandas as pd
from src.http_client import DEFAULT_USER_AGENT, get_session
from src.storage_io import atomic_write_json, file_lock

logger = logging.getLogger("midgley.eia_retail_feed")

_STDLIB_URLOPEN = urllib.request.urlopen


def _fetch_upstream_text(
    url: str,
    timeout_seconds: float = 12.0,
) -> Optional[Tuple[int, str]]:
    """
    Fetches text from official EIA DNAV / FRED endpoints using Midgley's shared
    resilient HTTP session (`src.http_client.get_session`) so `www.eia.gov` does not
    reject requests with HTTP 403, while preserving seamless `urllib.request.urlopen`
    monkeypatch compatibility and strict `TESTING=1` offline isolation (Issue #900).
    """
    if urllib.request.urlopen is not _STDLIB_URLOPEN:
        req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            status = int(getattr(resp, "status", 200))
            raw_bytes = resp.read()
            text = (
                raw_bytes.decode("utf-8", errors="ignore")
                if isinstance(raw_bytes, (bytes, bytearray))
                else str(raw_bytes)
            )
            return status, text

    if (
        os.environ.get("TESTING") == "1" or os.environ.get("PYTEST_CURRENT_TEST")
    ) and os.environ.get("TEST_EIA_FORCE") != "1":
        return None

    sess = get_session(timeout=(3.05, float(timeout_seconds)), retries=2)
    resp = sess.get(url, timeout=(3.05, float(timeout_seconds)))
    return int(resp.status_code), resp.text

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
VINTAGES_FILE = os.path.join(DATA_DIR, "eia_retail_vintages.json")

# Multi-revision bitemporal retail cube (Issue #902): obs_date -> [(published_at, value), ...]
RetailRevisions = Dict[str, List[Tuple[Any, Any]]]
RETAIL_REVISIONS_CACHE_PREFIX = "eia_retail_revisions_"

# Mapping of FRED series IDs to official U.S. EIA API v2 Series IDs (Issue #608, Section 4.1)
FRED_TO_EIA_V2_SERIES: Dict[str, str] = {
    "GASREGW": "EMM_EPMR_PTE_NUS_DPG",
    "GASREGW01B": "EMM_EPMR_PTE_R1Y_DPG",
    "GASREGW01C": "EMM_EPMR_PTE_R1Z_DPG",
    "GASREGWMW": "EMM_EPMR_PTE_R20_DPG",
    "GASREGWOH": "EMM_EPMR_PTE_SOH_DPG",
    "GASREGWFL": "EMM_EPMR_PTE_SFL_DPG",
    "GASREGWCA": "EMM_EPMR_PTE_SCA_DPG",
    "GASREGWSF": "EMM_EPMR_PTE_Y05SF_DPG",
    "GASREGWLA": "EMM_EPMR_PTE_Y05LA_DPG",
    "GASREGWCHI": "EMM_EPMR_PTE_Y03CH_DPG",
    "GASREGWIL": "EMM_EPMR_PTE_SIL_DPG",
    "GASREGWHO": "EMM_EPMR_PTE_Y44HO_DPG",
    "GASREGWTX": "EMM_EPMR_PTE_STX_DPG",
    "GASREGWGC": "EMM_EPMR_PTE_R30_DPG",
    "EMM_EPMR_PTE_NUS_DPG": "EMM_EPMR_PTE_NUS_DPG",
    "EMM_EPMR_PTE_R1Y_DPG": "EMM_EPMR_PTE_R1Y_DPG",
    "EMM_EPMR_PTE_R1Z_DPG": "EMM_EPMR_PTE_R1Z_DPG",
    "EMM_EPMR_PTE_R20_DPG": "EMM_EPMR_PTE_R20_DPG",
    "EMM_EPMR_PTE_SOH_DPG": "EMM_EPMR_PTE_SOH_DPG",
    "EMM_EPMR_PTE_SFL_DPG": "EMM_EPMR_PTE_SFL_DPG",
    "EMM_EPMR_PTE_SCA_DPG": "EMM_EPMR_PTE_SCA_DPG",
    "EMM_EPMR_PTE_Y05SF_DPG": "EMM_EPMR_PTE_Y05SF_DPG",
    "EMM_EPMR_PTE_Y05LA_DPG": "EMM_EPMR_PTE_Y05LA_DPG",
    "EMM_EPMR_PTE_Y03CH_DPG": "EMM_EPMR_PTE_Y03CH_DPG",
    "EMM_EPMR_PTE_SIL_DPG": "EMM_EPMR_PTE_SIL_DPG",
    "EMM_EPMR_PTE_Y44HO_DPG": "EMM_EPMR_PTE_Y44HO_DPG",
    "EMM_EPMR_PTE_STX_DPG": "EMM_EPMR_PTE_STX_DPG",
    "EMM_EPMR_PTE_R30_DPG": "EMM_EPMR_PTE_R30_DPG",
    "GASDESW": "EMD_EPD2D_PTE_NUS_DPG",
    "GASDESW01B": "EMD_EPD2D_PTE_R1Y_DPG",
    "GASDESW01C": "EMD_EPD2D_PTE_R1Z_DPG",
    "GASDESWMW": "EMD_EPD2D_PTE_R20_DPG",
    "GASDESWFL": "EMD_EPD2D_PTE_SFL_DPG",
    "GASDESWCA": "EMD_EPD2D_PTE_SCA_DPG",
    "GASDESWGC": "EMD_EPD2D_PTE_R30_DPG",
    "EMD_EPD2D_PTE_R30_DPG": "EMD_EPD2D_PTE_R30_DPG",
    "GASREGWDEN": "EMM_EPMR_PTE_Y35DE_DPG",
    "GASREGWCO": "EMM_EPMR_PTE_SCO_DPG",
    "GASREGWRM": "EMM_EPMR_PTE_R40_DPG",
    "EMM_EPMR_PTE_Y35DE_DPG": "EMM_EPMR_PTE_Y35DE_DPG",
    "EMM_EPMR_PTE_SCO_DPG": "EMM_EPMR_PTE_SCO_DPG",
    "EMM_EPMR_PTE_R40_DPG": "EMM_EPMR_PTE_R40_DPG",
    "GASDESWRM": "EMD_EPD2D_PTE_R40_DPG",
    "EMD_EPD2D_PTE_R40_DPG": "EMD_EPD2D_PTE_R40_DPG",
    "GASREGWNYC": "EMM_EPMR_PTE_Y35NY_DPG",
    "GASREGWNY": "EMM_EPMR_PTE_SNY_DPG",
    "EMM_EPMR_PTE_Y35NY_DPG": "EMM_EPMR_PTE_Y35NY_DPG",
    "EMM_EPMR_PTE_SNY_DPG": "EMM_EPMR_PTE_SNY_DPG",
    "GASDESWNY": "EMD_EPD2D_PTE_SNY_DPG",
    "EMD_EPD2D_PTE_SNY_DPG": "EMD_EPD2D_PTE_SNY_DPG",
    "GASREGWSEA": "EMM_EPMR_PTE_Y48SE_DPG",
    "GASREGWWA": "EMM_EPMR_PTE_SWA_DPG",
    "EMM_EPMR_PTE_Y48SE_DPG": "EMM_EPMR_PTE_Y48SE_DPG",
    "EMM_EPMR_PTE_SWA_DPG": "EMM_EPMR_PTE_SWA_DPG",
    "GASREGWAZ": "EMM_EPMR_PTE_SAZ_DPG",
    "EMM_EPMR_PTE_SAZ_DPG": "EMM_EPMR_PTE_SAZ_DPG",
    "GASREGWAK": "EMM_EPMR_PTE_SAK_DPG",
    "EMM_EPMR_PTE_SAK_DPG": "EMM_EPMR_PTE_SAK_DPG",
    "GASREGWHI": "EMM_EPMR_PTE_SHI_DPG",
    "EMM_EPMR_PTE_SHI_DPG": "EMM_EPMR_PTE_SHI_DPG",
    "GASREGW5XCA": "EMM_EPMR_PTE_R50XCA_DPG",
    "EMM_EPMR_PTE_R50XCA_DPG": "EMM_EPMR_PTE_R50XCA_DPG",
    "GASDESW5XCA": "EMD_EPD2D_PTE_R50XCA_DPG",
    "EMD_EPD2D_PTE_R50XCA_DPG": "EMD_EPD2D_PTE_R50XCA_DPG",
    "GASREGWBOS": "EMM_EPMR_PTE_Y01BO_DPG",
    "GASREGWMA": "EMM_EPMR_PTE_SMA_DPG",
    "GASREGW01A": "EMM_EPMR_PTE_R1X_DPG",
    "EMM_EPMR_PTE_Y01BO_DPG": "EMM_EPMR_PTE_Y01BO_DPG",
    "EMM_EPMR_PTE_SMA_DPG": "EMM_EPMR_PTE_SMA_DPG",
    "EMM_EPMR_PTE_R1X_DPG": "EMM_EPMR_PTE_R1X_DPG",
    "GASDESW01A": "EMD_EPD2D_PTE_R1X_DPG",
    "EMD_EPD2D_PTE_R1X_DPG": "EMD_EPD2D_PTE_R1X_DPG",
    # Island Territorial Agency Series (Guam GEO & Puerto Rico DACO, Issues #620, #621)
    "GEO_RETAIL_GUAM": "GEO_RETAIL_GUAM",
    "GEODESWGUAM": "GEODESWGUAM",
    "GASREGWGUAM": "GASREGWGUAM",
    "GASDESWGUAM": "GASDESWGUAM",
    "DACO_RETAIL_PR": "DACO_RETAIL_PR",
    "DACODESWPR": "DACODESWPR",
    "GASREGWPR": "GASREGWPR",
    "GASDESWPR": "GASDESWPR",
}

# Mapping of Midgley internal series / EIA v2 codes to official EIA DNAV LeafHandler series codes
# and canonical St. Louis FRED CSV graph series IDs when EIA_API_KEY is not configured.
EIA_DNAV_SERIES_ALIASES: Dict[str, str] = {
    "EMM_EPMR_PTE_Y03CH_DPG": "EMM_EPMR_PTE_YORD_DPG",   # Chicago EIA DNAV code is YORD
    "EMM_EPMR_PTE_Y35DE_DPG": "EMM_EPMR_PTE_YDEN_DPG",   # Denver EIA DNAV code is YDEN
    "EMM_EPMR_PTE_Y01BO_DPG": "EMM_EPMR_PTE_YBOS_DPG",   # Boston EIA DNAV code is YBOS
    "EMM_EPMR_PTE_R50XCA_DPG": "EMM_EPMR_PTE_R5XCA_DPG", # PADD 5 Excl CA DNAV code is R5XCA
    "EMD_EPD2D_PTE_R50XCA_DPG": "EMD_EPD2D_PTE_R5XCA_DPG",
}

CANONICAL_FRED_CSV_SERIES: Dict[str, str] = {
    "GASREGW": "GASREGW",
    "GASREGWMW": "GASREGMWW",
    "GASREGWGC": "GASREGGCW",
    "GASREGWRM": "GASREGRMW",
    "GASREGW01A": "GASREGECW",
    "GASREGW01B": "GASREGECW",
    "GASREGW01C": "GASREGECW",
    "GASDESW": "GASDESW",
    "GASDESWMW": "GASDESMWW",
    "GASDESWGC": "GASDESGCW",
    "GASDESWRM": "GASDESRMW",
    "GASDESW01A": "GASDESECW",
    "GASDESW01B": "GASDESECW",
    "GASDESW01C": "GASDESECW",
}

# Sub-PADD 1 (1A/1B/1C) FRED fallback substitutions that map to entire East Coast PADD 1
# (GASREGECW / GASDESECW) — strictly broader geography and never certified as exact-geography
# observed OOS retail ground truth (Issue #900).
BROADER_GEOGRAPHY_FRED_FALLBACKS = frozenset({
    ("GASREGW01A", "GASREGECW"),
    ("GASREGW01B", "GASREGECW"),
    ("GASREGW01C", "GASREGECW"),
    ("GASDESW01A", "GASDESECW"),
    ("GASDESW01B", "GASDESECW"),
    ("GASDESW01C", "GASDESECW"),
})

# Upstream sources eligible for positive cache provenance verification on `lookup_cache` reads.
# Cached EIA retail series lacking verified companion metadata with one of these sources and
# explicit boolean fallback flags are tagged `is_unverified_legacy_cache=True` and rejected
# from ground-truth evaluation and OOS validation (Issue #900).
VERIFIED_CACHE_ACTUAL_SOURCES = frozenset({
    "eia_api_v2",
    "eia_dnav",
    "fred_csv",
    "vintage_store",
    "vintages_json_history",
})

# Broader PADD-1 aggregate FRED series IDs that must never certify sub-PADD or state/metro targets
BROADER_AGGREGATE_FRED_SERIES = frozenset({
    "GASREGECW",
    "GASDESECW",
})

# National benchmark series IDs (FRED and EIA v2) disallowed for non-national regional hubs
NATIONAL_SERIES_IDS = frozenset({
    "GASREGW",
    "GASDESW",
    "EMM_EPMR_PTE_NUS_DPG",
    "EMD_EPD2D_PTE_NUS_DPG",
})

# Explicit allowlists for attached retail history provenance (`lookup_retail_history_provenance`, Issue #900)
GENUINE_RETAIL_HISTORY_SOURCES = frozenset({
    "eia_weekly_filled",
    "eia_weekly_observed",
    "explicit_test_observed",
})

KNOWN_PROXY_RETAIL_HISTORY_SOURCES = frozenset({
    "static_fallback",
    "isolated_padd_fallback",
    "national_fallback",
    "fred_broader_geography_fallback",
    "eia_snapshot_fallback",
    "legacy_lookup_cache_unverified",
})


def _is_broader_geography_series(requested_sid: str, actual_sid: str, meta_flag: bool = False) -> bool:
    """
    Returns True if `(requested_sid, actual_sid)` represents a broader-geography substitution
    (including `BROADER_GEOGRAPHY_FRED_FALLBACKS` or broader PADD-1 aggregates `GASREGECW`/`GASDESECW`
    when `actual_sid != requested_sid`), case-insensitively even if a cached boolean flag was cleared
    (Issue #900).
    """
    if bool(meta_flag):
        return True
    req = str(requested_sid or "").strip().upper()
    act = str(actual_sid or "").strip().upper()
    if (req, act) in BROADER_GEOGRAPHY_FRED_FALLBACKS:
        return True
    if act in BROADER_AGGREGATE_FRED_SERIES and act != req:
        return True
    return False


def _is_national_series_id(series_id: str) -> bool:
    """Returns True if `series_id` is a U.S. national retail benchmark series (case-insensitive)."""
    return str(series_id or "").strip().upper() in NATIONAL_SERIES_IDS

# Mapping of Midgley regional metro identifier to primary & fallback EIA / FRED series
# Strictly NO cross-geography national fallbacks for regional targets (Issue #608)
REGION_TO_EIA_SERIES: Dict[str, List[Tuple[str, str]]] = {
    "National": [("GASREGW", "U.S. Regular All Formulations Retail Price")],
    "Tulsa_OK": [("GASREGWMW", "PADD 2 Midwest Regular Retail Price (Official Regional Benchmark for OK)")],
    "Newark_DE": [("GASREGW01B", "PADD 1B Central Atlantic Regular Retail Price (Official Regional Benchmark for DE/NJ)")],
    "New_York_NY": [("GASREGWNYC", "New York City Regular All Formulations Retail Price (EIA City Tier)"), ("GASREGWNY", "New York State Regular Conventional Retail Price"), ("GASREGW01B", "PADD 1B Central Atlantic Regular Retail Price")],
    "Cincinnati_OH": [("GASREGWOH", "Ohio Regular Conventional Retail Price"), ("GASREGWMW", "PADD 2 Midwest Regular Retail Price")],
    "Cincinnati_KY": [("GASREGWMW", "PADD 2 Midwest Regular Retail Price (Official Regional Benchmark for KY)")],
    "Chicago_IL": [("GASREGWCHI", "Chicago Regular All Formulations Retail Price (EIA City Tier)"), ("GASREGWIL", "Illinois Regular Conventional Retail Price"), ("GASREGWMW", "PADD 2 Midwest Regular Retail Price")],
    "Houston_TX": [("GASREGWHO", "Houston Regular All Formulations Retail Price (EIA City Tier)"), ("GASREGWTX", "Texas Regular Conventional Retail Price"), ("GASREGWGC", "PADD 3 Gulf Coast Regular Retail Price")],
    "Los_Angeles_CA": [("GASREGWLA", "Los Angeles Regular All Formulations Retail Price (EIA City Tier)"), ("GASREGWCA", "California Regular Reformulated Retail Price")],
    "Denver_CO": [("GASREGWDEN", "Denver Regular All Formulations Retail Price (EIA City Tier)"), ("GASREGWCO", "Colorado Regular Conventional Retail Price"), ("GASREGWRM", "PADD 4 Rocky Mountain Regular Retail Price")],
    "Greenville_NC": [("GASREGW01C", "PADD 1C Lower Atlantic Regular Retail Price (Official Regional Benchmark for NC)")],
    "Charlotte_NC": [("GASREGW01C", "PADD 1C Lower Atlantic Regular Retail Price (Official Regional Benchmark for NC)")],
    "Port_St_Lucie_FL": [("GASREGWFL", "Florida Regular Conventional Retail Price"), ("GASREGW01C", "PADD 1C Lower Atlantic Regular Retail Price")],
    "Oakland_CA": [("GASREGWSF", "San Francisco All Formulations Retail Price (EIA City Tier)"), ("GASREGWCA", "California Regular Reformulated Retail Price")],
    "BayArea_CA": [("GASREGWSF", "San Francisco All Formulations Retail Price (EIA City Tier)"), ("GASREGWCA", "California Regular Reformulated Retail Price")],
    "SanFrancisco_CA": [("GASREGWSF", "San Francisco All Formulations Retail Price (EIA City Tier)"), ("GASREGWCA", "California Regular Reformulated Retail Price")],
    "SanJose_CA": [("GASREGWSF", "San Francisco All Formulations Retail Price (EIA City Tier)"), ("GASREGWCA", "California Regular Reformulated Retail Price")],
    "NorthBay_CA": [("GASREGWSF", "San Francisco All Formulations Retail Price (EIA City Tier)"), ("GASREGWCA", "California Regular Reformulated Retail Price")],
    "Seattle_WA": [("GASREGWSEA", "Seattle Regular All Formulations Retail Price (EIA City Tier)"), ("GASREGWWA", "Washington Regular Conventional Retail Price"), ("GASREGW5XCA", "PADD 5 West Coast Excluding California Regular Retail Price")],
    "Phoenix_AZ": [("GASREGWAZ", "Arizona Regular Conventional Retail Price"), ("GASREGW5XCA", "PADD 5 West Coast Excluding California Regular Retail Price")],
    "Anchorage_AK": [("GASREGWAK", "Alaska Regular Conventional Retail Price"), ("GASREGW5XCA", "PADD 5 West Coast Excluding California Regular Retail Price")],
    "Honolulu_HI": [("GASREGWHI", "Hawaii Regular Conventional Retail Price"), ("GASREGW5XCA", "PADD 5 West Coast Excluding California Regular Retail Price")],
    "Guam_GU": [("GEO_RETAIL_GUAM", "Guam Energy Office Monthly Petroleum Monitor"), ("GASREGW5XCA", "PADD 5 West Coast Excluding California Regular Retail Price")],
    "San_Juan_PR": [("DACO_RETAIL_PR", "Puerto Rico DACO Daily Fuel Price Survey"), ("GASREGWGC", "PADD 3 Gulf Coast Regular Retail Price")],
    "Boston_MA": [("GASREGWBOS", "Boston Regular All Formulations Retail Price (EIA City Tier)"), ("GASREGWMA", "Massachusetts Regular Conventional Retail Price"), ("GASREGW01A", "PADD 1A New England Regular Retail Price")],
    # On-Highway Diesel series (Unified _ULSD and _Diesel aliases, Issues #461, #478, #608)
    "National_ULSD": [("GASDESW", "U.S. No 2 Diesel Retail Price")],
    "National_Diesel": [("GASDESW", "U.S. No 2 Diesel Retail Price")],
    "Tulsa_ULSD": [("GASDESWMW", "PADD 2 Midwest No 2 Diesel Retail Price (Official Regional Benchmark for OK)")],
    "Tulsa_Diesel": [("GASDESWMW", "PADD 2 Midwest No 2 Diesel Retail Price (Official Regional Benchmark for OK)")],
    "Newark_ULSD": [("GASDESW01B", "PADD 1B No 2 Diesel Retail Price (Official Regional Benchmark for DE/NJ)")],
    "Newark_Diesel": [("GASDESW01B", "PADD 1B No 2 Diesel Retail Price (Official Regional Benchmark for DE/NJ)")],
    "New_York_ULSD": [("GASDESWNY", "New York No 2 Diesel Retail Price"), ("GASDESW01B", "PADD 1B Central Atlantic No 2 Diesel Retail Price")],
    "New_York_Diesel": [("GASDESWNY", "New York No 2 Diesel Retail Price"), ("GASDESW01B", "PADD 1B Central Atlantic No 2 Diesel Retail Price")],
    "Cincinnati_ULSD": [("GASDESWMW", "PADD 2 Midwest No 2 Diesel Retail Price (Official Regional Benchmark for OH/KY)")],
    "Cincinnati_Diesel": [("GASDESWMW", "PADD 2 Midwest No 2 Diesel Retail Price (Official Regional Benchmark for OH/KY)")],
    "Chicago_ULSD": [("GASDESWMW", "PADD 2 Midwest No 2 Diesel Retail Price (Official Regional Benchmark for IL/IN)")],
    "Chicago_Diesel": [("GASDESWMW", "PADD 2 Midwest No 2 Diesel Retail Price (Official Regional Benchmark for IL/IN)")],
    "Houston_ULSD": [("GASDESWGC", "PADD 3 Gulf Coast No 2 Diesel Retail Price (Official Regional Benchmark for TX)")],
    "Houston_Diesel": [("GASDESWGC", "PADD 3 Gulf Coast No 2 Diesel Retail Price (Official Regional Benchmark for TX)")],
    "Los_Angeles_ULSD": [("GASDESWCA", "California No 2 Diesel Retail Price")],
    "Los_Angeles_Diesel": [("GASDESWCA", "California No 2 Diesel Retail Price")],
    "Denver_ULSD": [("GASDESWRM", "PADD 4 Rocky Mountain No 2 Diesel Retail Price (Official Regional Benchmark for CO)")],
    "Denver_Diesel": [("GASDESWRM", "PADD 4 Rocky Mountain No 2 Diesel Retail Price (Official Regional Benchmark for CO)")],
    "Greenville_ULSD": [("GASDESW01C", "PADD 1C Lower Atlantic No 2 Diesel Retail Price (Official Regional Benchmark for NC)")],
    "Greenville_Diesel": [("GASDESW01C", "PADD 1C Lower Atlantic No 2 Diesel Retail Price (Official Regional Benchmark for NC)")],
    "Charlotte_ULSD": [("GASDESW01C", "PADD 1C Lower Atlantic No 2 Diesel Retail Price (Official Regional Benchmark for NC)")],
    "Charlotte_Diesel": [("GASDESW01C", "PADD 1C Lower Atlantic No 2 Diesel Retail Price (Official Regional Benchmark for NC)")],
    "Oakland_ULSD": [("GASDESWCA", "California No 2 Diesel Retail Price")],
    "Oakland_Diesel": [("GASDESWCA", "California No 2 Diesel Retail Price")],
    "Oakland_CARB_Diesel": [("GASDESWCA", "California No 2 Diesel Retail Price")],
    "Port_St_Lucie_ULSD": [("GASDESWFL", "Florida No 2 Diesel Retail Price"), ("GASDESW01C", "PADD 1C Lower Atlantic No 2 Diesel Retail Price")],
    "Port_St_Lucie_Diesel": [("GASDESWFL", "Florida No 2 Diesel Retail Price"), ("GASDESW01C", "PADD 1C Lower Atlantic No 2 Diesel Retail Price")],
    "Seattle_ULSD": [("GASDESW5XCA", "PADD 5 West Coast Excluding California No 2 Diesel Retail Price")],
    "Seattle_Diesel": [("GASDESW5XCA", "PADD 5 West Coast Excluding California No 2 Diesel Retail Price")],
    "Phoenix_ULSD": [("GASDESW5XCA", "PADD 5 West Coast Excluding California No 2 Diesel Retail Price")],
    "Phoenix_Diesel": [("GASDESW5XCA", "PADD 5 West Coast Excluding California No 2 Diesel Retail Price")],
    "Anchorage_ULSD": [("GASDESW5XCA", "PADD 5 West Coast Excluding California No 2 Diesel Retail Price")],
    "Anchorage_Diesel": [("GASDESW5XCA", "PADD 5 West Coast Excluding California No 2 Diesel Retail Price")],
    "Honolulu_ULSD": [("GASDESW5XCA", "PADD 5 West Coast Excluding California No 2 Diesel Retail Price")],
    "Honolulu_Diesel": [("GASDESW5XCA", "PADD 5 West Coast Excluding California No 2 Diesel Retail Price")],
    "Guam_ULSD": [("GEODESWGUAM", "Guam Energy Office Diesel Retail Price"), ("GASDESW5XCA", "PADD 5 West Coast Excluding California No 2 Diesel Retail Price")],
    "Guam_Diesel": [("GEODESWGUAM", "Guam Energy Office Diesel Retail Price"), ("GASDESW5XCA", "PADD 5 West Coast Excluding California No 2 Diesel Retail Price")],
    "San_Juan_ULSD": [("DACODESWPR", "Puerto Rico DACO Daily Diesel Price Survey"), ("GASDESWGC", "PADD 3 Gulf Coast No 2 Diesel Retail Price")],
    "San_Juan_Diesel": [("DACODESWPR", "Puerto Rico DACO Daily Diesel Price Survey"), ("GASDESWGC", "PADD 3 Gulf Coast No 2 Diesel Retail Price")],
    "Boston_ULSD": [("GASDESW01A", "PADD 1A New England No 2 Diesel Retail Price")],
    "Boston_Diesel": [("GASDESW01A", "PADD 1A New England No 2 Diesel Retail Price")],
}

# Baseline realistic fallback prices by series if offline
FALLBACK_RETAIL_PRICES: Dict[str, float] = {
    "GASREGW": 3.450,
    "GASREGW01B": 3.390,
    "GASREGW01C": 3.250,
    "GASREGWMW": 3.200,
    "GASREGWOH": 3.220,
    "GASREGWFL": 3.320,
    "GASREGWCA": 4.850,
    "GASREGWSF": 4.950,
    "GASREGWLA": 4.890,
    "GASREGWCHI": 3.850,
    "GASREGWIL": 3.650,
    "GASREGWHO": 2.850,
    "GASREGWTX": 2.820,
    "GASREGWGC": 2.800,
    "EMM_EPMR_PTE_NUS_DPG": 3.450,
    "EMM_EPMR_PTE_R1Y_DPG": 3.390,
    "EMM_EPMR_PTE_R1Z_DPG": 3.250,
    "EMM_EPMR_PTE_R20_DPG": 3.200,
    "EMM_EPMR_PTE_SOH_DPG": 3.220,
    "EMM_EPMR_PTE_SFL_DPG": 3.320,
    "EMM_EPMR_PTE_SCA_DPG": 4.850,
    "EMM_EPMR_PTE_Y05SF_DPG": 4.950,
    "EMM_EPMR_PTE_Y05LA_DPG": 4.890,
    "EMM_EPMR_PTE_Y03CH_DPG": 3.850,
    "EMM_EPMR_PTE_SIL_DPG": 3.650,
    "EMM_EPMR_PTE_Y44HO_DPG": 2.850,
    "EMM_EPMR_PTE_STX_DPG": 2.820,
    "EMM_EPMR_PTE_R30_DPG": 2.800,
    "GASDESW": 3.850,
    "GASDESWMW": 3.750,
    "GASDESW01B": 3.920,
    "GASDESW01C": 3.790,
    "GASDESWFL": 3.820,
    "GASDESWCA": 5.150,
    "GASDESWGC": 3.450,
    "EMD_EPD2D_PTE_R30_DPG": 3.450,
    "GASREGWDEN": 3.150,
    "GASREGWCO": 3.100,
    "GASREGWRM": 3.120,
    "EMM_EPMR_PTE_Y35DE_DPG": 3.150,
    "EMM_EPMR_PTE_SCO_DPG": 3.100,
    "EMM_EPMR_PTE_R40_DPG": 3.120,
    "GASDESWRM": 3.750,
    "EMD_EPD2D_PTE_R40_DPG": 3.750,
    "GASREGWNYC": 3.480,
    "GASREGWNY": 3.420,
    "EMM_EPMR_PTE_Y35NY_DPG": 3.480,
    "EMM_EPMR_PTE_SNY_DPG": 3.420,
    "GASDESWNY": 4.150,
    "EMD_EPD2D_PTE_SNY_DPG": 4.150,
    "GASREGWSEA": 4.150,
    "GASREGWWA": 4.100,
    "EMM_EPMR_PTE_Y48SE_DPG": 4.150,
    "EMM_EPMR_PTE_SWA_DPG": 4.100,
    "GASREGWAZ": 3.250,
    "EMM_EPMR_PTE_SAZ_DPG": 3.250,
    "GASREGWAK": 3.850,
    "EMM_EPMR_PTE_SAK_DPG": 3.850,
    "GASREGWHI": 4.650,
    "EMM_EPMR_PTE_SHI_DPG": 4.650,
    "GASREGW5XCA": 3.950,
    "EMM_EPMR_PTE_R50XCA_DPG": 3.950,
    "GASDESW5XCA": 4.450,
    "EMD_EPD2D_PTE_R50XCA_DPG": 4.450,
    "GEO_RETAIL_GUAM": 4.890,
    "GEODESWGUAM": 5.250,
    "GASREGWGUAM": 4.890,
    "GASDESWGUAM": 5.250,
    "DACO_RETAIL_PR": 3.490,
    "DACODESWPR": 3.950,
    "GASREGWPR": 3.490,
    "GASDESWPR": 3.950,
    "GASREGWBOS": 3.450,
    "GASREGWMA": 3.420,
    "GASREGW01A": 3.450,
    "EMM_EPMR_PTE_Y01BO_DPG": 3.450,
    "EMM_EPMR_PTE_SMA_DPG": 3.420,
    "EMM_EPMR_PTE_R1X_DPG": 3.450,
    "GASDESW01A": 4.150,
    "EMD_EPD2D_PTE_R1X_DPG": 4.150
}



# Isolated-basis / non-contiguous markets that must not substitute PADD-level retail
# averages (e.g., GASREGW5XCA or GASREGWGC) as local ground truth (Issues #774, #781).
ISOLATED_BASIS_REGIONS = frozenset({
    "Phoenix_AZ",
    "Anchorage_AK",
    "Honolulu_HI",
    "Guam_GU",
    "San_Juan_PR",
})

_FRED_TO_EIA_V2_UPPER: Dict[str, str] = {
    k.strip().upper(): v.strip().upper() for k, v in FRED_TO_EIA_V2_SERIES.items()
}
_EIA_DNAV_ALIASES_UPPER: Dict[str, str] = {
    k.strip().upper(): v.strip().upper() for k, v in EIA_DNAV_SERIES_ALIASES.items()
}
_CANONICAL_FRED_CSV_UPPER: Dict[str, str] = {
    k.strip().upper(): v.strip().upper() for k, v in CANONICAL_FRED_CSV_SERIES.items()
}
_NATIONAL_REGION_KEYS = frozenset({"National", "National_ULSD", "National_Diesel"})


def _allowed_actual_series_ids(
    requested_sid: str,
    region: Optional[str] = None,
) -> frozenset[str]:
    """
    Returns the uppercase canonical set of permitted `actual_series_id` codes for
    `requested_sid` (optionally scoped to `region`, enforcing `REGION_TO_EIA_SERIES`
    and `ISOLATED_BASIS_REGIONS` primary-only rules) (Issue #900).

    Permits:
    - Exact `requested_sid.strip().upper()`
    - Official `FRED_TO_EIA_V2_SERIES` forward mapping and reverse non-broader FRED mapping
    - Official `EIA_DNAV_SERIES_ALIASES` alias
    - Non-broader `CANONICAL_FRED_CSV_SERIES` mapping

    Strictly excludes `BROADER_GEOGRAPHY_FRED_FALLBACKS`, `BROADER_AGGREGATE_FRED_SERIES`,
    and (for non-national regions / non-national requested series) all `NATIONAL_SERIES_IDS`.
    """
    req = str(requested_sid or "").strip().upper()
    if not req or req in BROADER_AGGREGATE_FRED_SERIES:
        return frozenset()

    region_clean = str(region).strip() if region is not None and str(region).strip() else None
    is_national_region = False
    if region_clean is not None:
        series_configs = REGION_TO_EIA_SERIES.get(region_clean)
        if not series_configs:
            return frozenset()
        is_national_region = region_clean in _NATIONAL_REGION_KEYS
        allowed_configs = (
            series_configs[:1] if region_clean in ISOLATED_BASIS_REGIONS else series_configs
        )
        allowed_region_reqs: Set[str] = set()
        for cfg_sid, _ in allowed_configs:
            cfg_u = str(cfg_sid).strip().upper()
            if not cfg_u:
                continue
            allowed_region_reqs.add(cfg_u)
            mapped_v2 = _FRED_TO_EIA_V2_UPPER.get(cfg_u)
            if mapped_v2:
                allowed_region_reqs.add(mapped_v2)
        if req not in allowed_region_reqs:
            return frozenset()

    allowed: Set[str] = {req}

    v2_id = _FRED_TO_EIA_V2_UPPER.get(req)
    if v2_id:
        allowed.add(v2_id)

    target_v2 = v2_id or (req if req.startswith(("EMM_", "EMD_")) else None)
    fred_keys: Set[str] = set()
    if not req.startswith(("EMM_", "EMD_")):
        fred_keys.add(req)
    if target_v2:
        for k_u, v_u in _FRED_TO_EIA_V2_UPPER.items():
            if v_u == target_v2 and not _is_broader_geography_series(req, k_u, False):
                allowed.add(k_u)
                if not k_u.startswith(("EMM_", "EMD_")):
                    fred_keys.add(k_u)

    for cand in list(allowed):
        dnav_alias = _EIA_DNAV_ALIASES_UPPER.get(cand)
        if dnav_alias:
            allowed.add(dnav_alias)
        for orig_k, alias_v in _EIA_DNAV_ALIASES_UPPER.items():
            if alias_v == cand:
                allowed.add(orig_k)

    for fk in fred_keys:
        csv_sid = _CANONICAL_FRED_CSV_UPPER.get(fk)
        if (
            csv_sid
            and not _is_broader_geography_series(fk, csv_sid, False)
            and not _is_broader_geography_series(req, csv_sid, False)
        ):
            allowed.add(csv_sid)

    allow_national = (
        is_national_region if region_clean is not None else (req in NATIONAL_SERIES_IDS)
    )
    filtered: Set[str] = set()
    for cand in allowed:
        if cand in BROADER_AGGREGATE_FRED_SERIES:
            continue
        if _is_broader_geography_series(req, cand, False):
            continue
        if any((fk, cand) in BROADER_GEOGRAPHY_FRED_FALLBACKS for fk in fred_keys):
            continue
        if (not allow_national) and (cand in NATIONAL_SERIES_IDS):
            continue
        filtered.add(cand)

    return frozenset(filtered)

# Custom island/territorial agency series IDs that are NOT valid St. Louis FRED series IDs.
# Querying FRED fredgraph.csv with these IDs returns unrelated macroeconomic series (e.g., 1947-2001
# Census retail sales in millions of dollars), poisoning caches and breaking ECM calibration (Issue #781).
NON_FRED_SERIES_IDS = frozenset({
    "GEO_RETAIL_GUAM",
    "GEODESWGUAM",
    "GASREGWGUAM",
    "GASDESWGUAM",
    "DACO_RETAIL_PR",
    "DACODESWPR",
    "GASREGWPR",
    "GASDESWPR",
})

# Isolated-basis primary series not published in U.S. EIA weekly retail gasoline surveys
# (EIA weekly retail covers 9 states and 10 cities; AZ, AK, HI, GU, and PR are absent).
# Used for offline PADD-fallback contamination detection when local caches expire (Issue #785).
NON_EIA_WEEKLY_SURVEY_SERIES = frozenset({
    "DACO_RETAIL_PR",
    "GEO_RETAIL_GUAM",
    "GASREGWAZ",
    "GASREGWAK",
    "GASREGWHI",
})

MIN_PLAUSIBLE_FUEL_PRICE = 0.50
MAX_PLAUSIBLE_FUEL_PRICE = 15.00


def _is_plausible_fuel_price(val: Any) -> bool:
    """Returns True if val is a finite numeric fuel price in [$0.50, $15.00]/gal."""
    if isinstance(val, bool) or val is None:
        return False
    try:
        f_val = float(val)
    except (TypeError, ValueError):
        return False
    if pd.isna(f_val) or f_val == float("inf") or f_val == float("-inf"):
        return False
    return MIN_PLAUSIBLE_FUEL_PRICE <= f_val <= MAX_PLAUSIBLE_FUEL_PRICE


def _observed_federal_holiday_date(d: date) -> date:
    """Applies OPM U.S. federal holiday observance rule (Saturday -> Friday, Sunday -> Monday)."""
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def get_us_federal_holidays(year: int) -> Set[date]:
    """
    Returns observed U.S. federal holidays (OPM schedule observed by U.S. EIA) for `year`,
    including New Year's Day observed, MLK Day, Presidents' Day, Memorial Day, Juneteenth
    observed, Independence Day observed, Labor Day, Columbus Day, Veterans Day observed,
    Thanksgiving Day, and Christmas Day observed.
    """
    holidays: Set[date] = set()

    # 1. New Year's Day (Jan 1, observed; if next year's Jan 1 is Saturday, observed Dec 31 of `year`)
    holidays.add(_observed_federal_holiday_date(date(year, 1, 1)))
    next_ny = _observed_federal_holiday_date(date(year + 1, 1, 1))
    if next_ny.year == year:
        holidays.add(next_ny)

    # 2. Birthday of Martin Luther King, Jr. (3rd Monday in Jan)
    jan1 = date(year, 1, 1)
    holidays.add(jan1 + timedelta(days=(0 - jan1.weekday() + 7) % 7 + 14))

    # 3. Washington's Birthday / Presidents' Day (3rd Monday in Feb)
    feb1 = date(year, 2, 1)
    holidays.add(feb1 + timedelta(days=(0 - feb1.weekday() + 7) % 7 + 14))

    # 4. Memorial Day (Last Monday in May)
    may31 = date(year, 5, 31)
    holidays.add(may31 - timedelta(days=(may31.weekday() - 0) % 7))

    # 5. Juneteenth National Independence Day (June 19, observed; federal holiday since 2021)
    if year >= 2021:
        holidays.add(_observed_federal_holiday_date(date(year, 6, 19)))

    # 6. Independence Day (July 4, observed)
    holidays.add(_observed_federal_holiday_date(date(year, 7, 4)))

    # 7. Labor Day (1st Monday in Sept)
    sep1 = date(year, 9, 1)
    holidays.add(sep1 + timedelta(days=(0 - sep1.weekday() + 7) % 7))

    # 8. Columbus Day / Indigenous Peoples' Day (2nd Monday in Oct)
    oct1 = date(year, 10, 1)
    holidays.add(oct1 + timedelta(days=(0 - oct1.weekday() + 7) % 7 + 7))

    # 9. Veterans Day (Nov 11, observed)
    holidays.add(_observed_federal_holiday_date(date(year, 11, 11)))

    # 10. Thanksgiving Day (4th Thursday in Nov)
    nov1 = date(year, 11, 1)
    holidays.add(nov1 + timedelta(days=(3 - nov1.weekday() + 7) % 7 + 21))

    # 11. Christmas Day (Dec 25, observed)
    holidays.add(_observed_federal_holiday_date(date(year, 12, 25)))

    return holidays


def compute_eia_weekly_publication_date(
    obs_date: Union[date, datetime, str, pd.Timestamp],
) -> pd.Timestamp:
    """
    Computes the conservative U.S. EIA weekly retail gasoline publication availability date
    for a weekly survey observation date (Issue #900).

    Beginning April 2025, EIA publishes standard Monday weekly retail gasoline surveys on
    Tuesday morning, and shifts publication to Wednesday following Monday U.S. federal
    holidays (e.g., Labor Day 2026-09-07 -> published 2026-09-09). If the resulting
    publication day itself falls on a weekend or U.S. federal holiday (e.g., July 4 on a
    Tuesday), publication advances to the next non-holiday federal business day.
    """
    if isinstance(obs_date, pd.Timestamp):
        d = obs_date.date()
    elif isinstance(obs_date, datetime):
        d = obs_date.date()
    elif isinstance(obs_date, date):
        d = obs_date
    else:
        d = pd.to_datetime(str(obs_date)[:10]).date()

    holidays = (
        get_us_federal_holidays(d.year - 1)
        | get_us_federal_holidays(d.year)
        | get_us_federal_holidays(d.year + 1)
    )
    if d in holidays:
        pub = d + timedelta(days=2)
    else:
        pub = d + timedelta(days=1)

    while pub.weekday() >= 5 or pub in holidays:
        pub += timedelta(days=1)

    return pd.Timestamp(pub)


# U.S. EIA Gasoline and Diesel Fuel Update release clock (Issue #904). Since the week of
# 2025-04-07 EIA releases the weekly retail survey at ~10:00 a.m. America/New_York on the
# scheduled publication date returned by `compute_eia_weekly_publication_date()` (Tuesday,
# or Wednesday after a Monday federal holiday). Earlier surveys were released Monday afternoon,
# so applying the Tuesday 10:00 ET clock to them is conservative (never earlier than release).
EIA_WEEKLY_RETAIL_RELEASE_TZ = "America/New_York"
EIA_WEEKLY_RETAIL_RELEASE_HOUR_LOCAL = 10
EIA_WEEKLY_RETAIL_RELEASE_MINUTE_LOCAL = 0

# Per-observation availability precision labels (Issue #904)
AVAILABILITY_PRECISION_INTRADAY = "intraday_release_timestamp"
AVAILABILITY_PRECISION_DATE_ONLY = "date_only_schedule_fallback"

_END_OF_DAY_OFFSET = pd.Timedelta(hours=23, minutes=59, seconds=59, microseconds=999999)


def compute_eia_weekly_release_timestamp(
    obs_date: Union[date, datetime, str, pd.Timestamp],
) -> pd.Timestamp:
    """
    Returns the timezone-aware (UTC) scheduled U.S. EIA weekly retail release timestamp for a
    survey observation date (Issue #904): 10:00 America/New_York on the holiday-aware publication
    date from `compute_eia_weekly_publication_date()`, converted to UTC so daylight saving time is
    handled explicitly (14:00Z during EDT, 15:00Z during EST).
    """
    pub_day = compute_eia_weekly_publication_date(obs_date)
    local_release = pd.Timestamp(
        year=pub_day.year,
        month=pub_day.month,
        day=pub_day.day,
        hour=EIA_WEEKLY_RETAIL_RELEASE_HOUR_LOCAL,
        minute=EIA_WEEKLY_RETAIL_RELEASE_MINUTE_LOCAL,
        tz=EIA_WEEKLY_RETAIL_RELEASE_TZ,
    )
    return local_release.tz_convert("UTC")


class EIARetailFeed:
    """
    Zero-cost EIA Weekly Retail Gasoline Price Ingestion Engine.
    Queries official weekly retail series, caches series history, and provides
    point-in-time lookups for model evaluation.
    """

    def __init__(self):
        self.is_free_alternative = True
        self.cost_per_query = 0.0
        self._series_cache: Dict[str, Dict[str, float]] = {}
        self._series_meta_cache: Dict[str, Dict[str, Any]] = {}
        # Multi-revision bitemporal cube per series (Issue #902): obs_date -> [(published_at, value)]
        self._series_revisions_cache: Dict[str, RetailRevisions] = {}

    @staticmethod
    def _default_series_meta(
        series_id: str,
        *,
        actual_source: str = "unknown",
        actual_series_id: Optional[str] = None,
        is_broader_geography_fallback: bool = False,
        is_snapshot_fallback: bool = False,
        is_unverified_legacy_cache: bool = False,
        obs_availability_dates: Optional[Dict[str, str]] = None,
        region: Optional[str] = None,
    ) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "requested_series_id": str(series_id),
            "actual_source": str(actual_source),
            "actual_series_id": str(series_id if actual_series_id is None else actual_series_id),
            "is_broader_geography_fallback": bool(is_broader_geography_fallback),
            "is_snapshot_fallback": bool(is_snapshot_fallback),
            "is_unverified_legacy_cache": bool(is_unverified_legacy_cache),
            "obs_availability_dates": dict(obs_availability_dates or {}),
        }
        if region is not None:
            out["region"] = str(region)
        return out

    def get_series_metadata(self, series_id: str) -> Dict[str, Any]:
        """Returns structured provenance metadata recorded for `series_id` (fails closed when unrecorded/unverified)."""
        meta = self._series_meta_cache.get(series_id)
        if isinstance(meta, dict):
            return _normalize_and_verify_series_meta(series_id, meta)
        return self._default_series_meta(
            series_id,
            actual_source="unrecorded_feed_metadata",
            actual_series_id="",
            is_unverified_legacy_cache=True,
        )

    def fetch_series_history_with_metadata(self, series_id: str) -> Tuple[Dict[str, float], Dict[str, Any]]:
        """Fetches weekly price history alongside structured geography/source provenance metadata."""
        history = self.fetch_series_history(series_id)
        return history, self.get_series_metadata(series_id)

    def get_series_revisions(self, series_id: str) -> RetailRevisions:
        """
        Returns the multi-revision bitemporal cube (`obs_date -> [(published_at, value), ...]`)
        recorded by the last `fetch_series_history(series_id)` call, without fetching (Issue #902).
        """
        revs = self._series_revisions_cache.get(series_id)
        if not isinstance(revs, dict):
            return {}
        return {d_k: list(r) for d_k, r in revs.items()}

    def fetch_series_revisions(self, series_id: str) -> RetailRevisions:
        """
        Fetches the multi-revision bitemporal cube for `series_id` (Issue #902). Falls back to the
        flat history wrapped as single revisions when no consistent revision history is recorded.
        """
        history = self.fetch_series_history(series_id)
        return _get_feed_series_revisions(self, series_id, history, self.get_series_metadata(series_id))

    def fetch_series_history_as_of(
        self,
        series_id: str,
        as_of: Optional[Union[str, date, datetime, pd.Timestamp]] = None,
        *,
        causal: bool = True,
    ) -> Tuple[Dict[str, float], Dict[str, str]]:
        """
        Truncation-invariant point-in-time view of `series_id` (Issue #902): every obs_date resolves
        to its latest revision available `<= as_of` (date-only `as_of` means end of that UTC day;
        `None` means latest). Returns `(obs_date -> value, obs_date -> availability UTC ISO)`.
        Obs dates with no revision available by `as_of` are absent; an unparseable `as_of` fails
        closed (empty result). `causal=True` uses intraday-safe availability
        (`resolve_eia_obs_causal_availability`).
        """
        cutoff: Optional[pd.Timestamp] = None
        if as_of is not None:
            cutoff = _parse_utc_timestamp(as_of, date_only_end_of_day=True)
            if cutoff is None:
                return {}, {}
        values: Dict[str, float] = {}
        published: Dict[str, str] = {}
        for d_k, revs in self.fetch_series_revisions(series_id).items():
            res = resolve_retail_revision_as_of(d_k, revs, cutoff, causal=causal)
            if res is None or not _is_plausible_fuel_price(res[0]):
                continue
            values[d_k] = float(res[0])
            published[d_k] = _format_revision_timestamp(res[1])
        return values, published

    @staticmethod
    def _load_vintage_store_revisions(entity: str, db: Any = None) -> RetailRevisions:
        """
        Loads every genuine `eia_retail` revision recorded for `entity` in the `data_vintages`
        table as `RetailRevisions` (Issue #902). Each revision's availability is
        `max(published_at, fetched_at)` (conservative); rows with malformed timestamps,
        unparseable values, or implausible prices are skipped.
        """
        if db is None:
            from src.db.client import get_db
            db = get_db()
        v_rows = db.execute(
            "SELECT obs_date, published_at, fetched_at, values_json "
            "FROM data_vintages "
            "WHERE feed = 'eia_retail' AND entity = ? "
            "AND quality IN ('LIVE', 'CACHED', 'BENCHMARK') "
            "ORDER BY obs_date ASC, published_at ASC, fetched_at ASC",
            (entity,),
        )
        staged: List[Tuple[str, pd.Timestamp, pd.Timestamp, Optional[str], float]] = []
        epoch = pd.Timestamp("1970-01-01")
        for r in (v_rows or []):
            od_raw = str(r.get("obs_date", "") or "")[:10]
            obs_ts = _parse_normalized_timestamp_date(od_raw)
            vj = r.get("values_json")
            if obs_ts is None or not vj:
                continue
            od = obs_ts.strftime("%Y-%m-%d")
            raw_pub = r.get("published_at")
            raw_fetch = r.get("fetched_at")
            has_pub = raw_pub is not None and (not isinstance(raw_pub, str) or bool(raw_pub.strip()))
            has_fetch = raw_fetch is not None and (not isinstance(raw_fetch, str) or bool(raw_fetch.strip()))
            pub_ts = _parse_utc_timestamp(raw_pub, date_only_end_of_day=False) if has_pub else None
            fetch_ts = _parse_utc_timestamp(raw_fetch, date_only_end_of_day=False) if has_fetch else None
            if (has_pub and pub_ts is None) or (has_fetch and fetch_ts is None):
                continue
            if pub_ts is not None and fetch_ts is not None:
                avail_ts: Optional[pd.Timestamp] = max(pub_ts, fetch_ts)
            else:
                avail_ts = pub_ts if pub_ts is not None else fetch_ts
            try:
                parsed_v = json.loads(vj) if isinstance(vj, str) else vj
                p_raw = parsed_v.get("price") if isinstance(parsed_v, dict) else None
            except Exception:
                continue
            if not _is_plausible_fuel_price(p_raw):
                continue
            staged.append((
                od,
                avail_ts if avail_ts is not None else epoch,
                fetch_ts if fetch_ts is not None else epoch,
                _format_revision_timestamp(avail_ts) if avail_ts is not None else None,
                round(float(p_raw), 3),
            ))
        staged.sort(key=lambda item: (item[0], item[1], item[2]))
        raw_revs: Dict[str, List[Tuple[Optional[str], float]]] = {}
        for od, _, _, pub_str, price in staged:
            raw_revs.setdefault(od, []).append((pub_str, price))
        return normalize_retail_revisions(raw_revs)

    def _merge_v2_with_vintage_revisions(
        self,
        eia_v2_id: str,
        v2_history: Dict[str, float],
        v2_obs_avail: Dict[str, str],
    ) -> RetailRevisions:
        """
        Merges the current EIA API v2 snapshot with the persisted `eia_retail` revision history for
        `eia_v2_id` (Issue #902). The API only serves the latest value of each survey, so the
        original publication keeps its scheduled release stamp while later persisted revisions
        keep their detection stamps. If the API value differs from the latest persisted revision
        (persistence unavailable), it is appended at the current detection time; it is never
        back-dated onto the original release stamp.
        """
        try:
            store_revs = self._load_vintage_store_revisions(eia_v2_id)
        except Exception as e:
            logger.debug(f"VintageStore revision merge notice for {eia_v2_id}: {e}")
            store_revs = {}
        now_str = _format_revision_timestamp(pd.Timestamp(datetime.now(timezone.utc).replace(tzinfo=None)))
        merged: Dict[str, List[Tuple[Any, Any]]] = {}
        for d_k, val in v2_history.items():
            api_pub = v2_obs_avail.get(d_k)
            persisted = store_revs.get(d_k) or []
            if persisted:
                revs: List[Tuple[Any, Any]] = [(api_pub, persisted[0][1])] + list(persisted[1:])
                if abs(float(persisted[-1][1]) - float(val)) > 1e-9:
                    revs.append((now_str, val))
            else:
                revs = [(api_pub, val)]
            merged[d_k] = revs
        return normalize_retail_revisions(merged)

    @staticmethod
    def _load_cached_revisions(
        cache: Any,
        revisions_key: str,
        flat_hist: Dict[str, Any],
        series_meta: Dict[str, Any],
    ) -> RetailRevisions:
        """
        Rebuilds `RetailRevisions` from a lookup-cache hit (Issue #902): the flat history wrapped as
        single revisions, overridden by cached multi-revision entries whose latest value matches the
        cached flat value (stale or malformed revision entries are ignored).
        """
        revisions = _single_retail_revisions_from_flat(flat_hist, series_meta.get("obs_availability_dates"))
        try:
            cached_revs = cache.get(revisions_key)
        except Exception:
            cached_revs = None
        if isinstance(cached_revs, dict):
            multi = normalize_retail_revisions(
                {k: v for k, v in cached_revs.items() if not str(k).startswith("_")}
            )
            for d_k, revs in multi.items():
                if d_k not in revisions or len(revs) < 2:
                    continue
                try:
                    if abs(float(revs[-1][1]) - float(revisions[d_k][0][1])) <= 1e-9:
                        revisions[d_k] = revs
                except (TypeError, ValueError):
                    continue
        return revisions

    def fetch_series_history(self, series_id: str) -> Dict[str, float]:
        """
        Fetches historical weekly prices for a FRED/EIA series ID.
        Returns a dictionary mapping 'YYYY-MM-DD' -> price ($/gal) and records
        structured provenance metadata in `self._series_meta_cache[series_id]`.
        """
        if series_id in self._series_cache:
            if series_id not in self._series_meta_cache:
                is_testing_env = bool(os.environ.get("TESTING") or os.environ.get("PYTEST_CURRENT_TEST"))
                if is_testing_env and os.environ.get("TEST_EIA_FORCE") != "1":
                    self._series_meta_cache[series_id] = self._default_series_meta(
                        series_id, actual_source="testing_mock", actual_series_id=series_id
                    )
                else:
                    self._series_meta_cache[series_id] = self._default_series_meta(
                        series_id,
                        actual_source="memory_cache_unverified",
                        actual_series_id="",
                        is_unverified_legacy_cache=True,
                    )
            return self._series_cache[series_id]

        date_map: Dict[str, float] = {}
        series_meta = self._default_series_meta(series_id, actual_source="none")

        # If in testing mode and not forced, return deterministic mock history
        if (os.environ.get("TESTING") or os.environ.get("PYTEST_CURRENT_TEST")) and os.environ.get("TEST_EIA_FORCE") != "1":
            base = FALLBACK_RETAIL_PRICES.get(series_id, 3.40)
            # Generate sample historical dates (every Monday for the last 52 weeks)
            d = pd.date_range(end=datetime.now(), periods=52, freq="W-MON")
            for i, dt in enumerate(d):
                date_str = dt.strftime("%Y-%m-%d")
                date_map[date_str] = round(base + ((i % 10) - 5) * 0.02, 3)
            self._series_cache[series_id] = date_map
            self._series_meta_cache[series_id] = self._default_series_meta(
                series_id, actual_source="testing_mock", actual_series_id=series_id
            )
            self._series_revisions_cache[series_id] = _single_retail_revisions_from_flat(date_map, {})
            return date_map

        # Check lookup cache (strip internal LookupCache `_cache_*` decoration keys before
        # plausibility validation so real SQLite/memory cache hits are never discarded; reject
        # corrupted non-fuel entries such as FRED retail sales $275k, Issues #781, #900).
        cache_key = f"eia_retail_series_{series_id}"
        meta_cache_key = f"eia_retail_series_meta_{series_id}"
        revisions_cache_key = f"{RETAIL_REVISIONS_CACHE_PREFIX}{series_id}"
        revisions: RetailRevisions = {}
        try:
            from src.lookup_cache import global_cache
            cached = global_cache.get(cache_key)
            clean_cached = (
                {
                    str(k): v
                    for k, v in cached.items()
                    if not str(k).startswith("_")
                }
                if isinstance(cached, dict)
                else {}
            )
            if (
                clean_cached
                and all(_is_plausible_fuel_price(v) for v in clean_cached.values())
            ):
                cached_meta = global_cache.get(meta_cache_key)
                if isinstance(cached_meta, dict):
                    resolved_meta = _normalize_and_verify_series_meta(
                        series_id,
                        cached_meta,
                        allow_testing_mock=False,
                    )
                    if (
                        resolved_meta["is_unverified_legacy_cache"]
                        and not resolved_meta["is_snapshot_fallback"]
                        and not resolved_meta["is_broader_geography_fallback"]
                    ):
                        resolved_meta["actual_source"] = "legacy_lookup_cache_unverified"
                else:
                    resolved_meta = self._default_series_meta(
                        series_id,
                        actual_source="legacy_lookup_cache_unverified",
                        actual_series_id="",
                        is_unverified_legacy_cache=True,
                    )
                self._series_cache[series_id] = clean_cached
                self._series_meta_cache[series_id] = resolved_meta
                self._series_revisions_cache[series_id] = self._load_cached_revisions(
                    global_cache, revisions_cache_key, clean_cached, resolved_meta
                )
                return clean_cached
        except Exception:
            pass

        # 1. Attempt official EIA API v2 client first (Section 4.1)
        eia_v2_id = FRED_TO_EIA_V2_SERIES.get(series_id, series_id if series_id.startswith(("EMM_", "EMD_")) else None)
        if eia_v2_id and eia_v2_id.startswith(("EMM_", "EMD_")):
            try:
                from src.eia_api_client import get_eia_client
                eia_client = get_eia_client()
                v2_data, v2_pub_map = _fetch_eia_v2_retail_with_release_timestamps(eia_client, eia_v2_id)
                if v2_data:
                    v2_obs_avail: Dict[str, str] = {}
                    for d_k, p_v in v2_data.items():
                        if _is_plausible_fuel_price(p_v):
                            d_key = str(d_k)[:10]
                            date_map[d_key] = round(float(p_v), 3)
                            # Propagate per-observation intraday release timestamps recorded by the
                            # EIA API v2 client (Issue #904); omit malformed entries so they fall back
                            # to the date-only publication schedule instead of the observation date.
                            raw_pub = v2_pub_map.get(str(d_k), v2_pub_map.get(d_key))
                            pub_ts = _parse_utc_timestamp(raw_pub, date_only_end_of_day=False)
                            if pub_ts is not None and _has_time_of_day_component(raw_pub):
                                v2_obs_avail[d_key] = pub_ts.strftime("%Y-%m-%dT%H:%M:%SZ")
                    if date_map:
                        # Merge persisted revision history so earlier publications survive later
                        # API-side revisions (Issue #902).
                        revisions = self._merge_v2_with_vintage_revisions(eia_v2_id, date_map, v2_obs_avail)
                        date_map, v2_obs_avail = _flatten_retail_revisions(revisions)
                    if date_map:
                        series_meta = self._default_series_meta(
                            series_id,
                            actual_source="eia_api_v2",
                            actual_series_id=eia_v2_id,
                            obs_availability_dates=v2_obs_avail,
                        )
            except Exception as e:
                logger.debug(f"Direct EIA API v2 query for {eia_v2_id} failed: {e}")

        # 2. Query official U.S. EIA DNAV public historical series page (zero-API-key required)
        if not date_map and eia_v2_id and eia_v2_id.startswith(("EMM_", "EMD_")):
            dnav_candidates = [EIA_DNAV_SERIES_ALIASES.get(eia_v2_id, eia_v2_id)]
            if eia_v2_id not in dnav_candidates:
                dnav_candidates.append(eia_v2_id)
            for dnav_sid in dnav_candidates:
                try:
                    dnav_url = f"https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s={dnav_sid}&f=W"
                    fetched_dnav = _fetch_upstream_text(dnav_url, timeout_seconds=12.0)
                    if fetched_dnav is not None and fetched_dnav[0] == 200:
                        html = fetched_dnav[1]
                        for row_match in re.finditer(r"<td class=['\"]B6['\"]>[^<]*?(\d{4})-[A-Za-z]{3}</td>(.*?)</tr>", html, re.S):
                            yr = row_match.group(1)
                            cells = row_match.group(2)
                            for m in re.finditer(r"<td class=['\"]B5['\"]>\s*(\d{2})/(\d{2})[^<]*</td>\s*<td class=['\"]B3['\"]>\s*([0-9.]+)[^<]*</td>", cells):
                                mm, dd, val_s = m.group(1), m.group(2), m.group(3)
                                try:
                                    val = float(val_s)
                                    if _is_plausible_fuel_price(val):
                                        date_map[f"{yr}-{mm}-{dd}"] = round(val, 3)
                                except ValueError:
                                    continue
                    if date_map:
                        series_meta = self._default_series_meta(
                            series_id,
                            actual_source="eia_dnav",
                            actual_series_id=dnav_sid,
                        )
                        break
                except Exception as e:
                    logger.debug(f"EIA DNAV LeafHandler fetch failed for {dnav_sid} ({e}), trying fallback.")

        # 3. Query FRED CSV endpoint if EIA v2 / DNAV are unavailable (skip non-FRED territorial IDs)
        if not date_map and series_id not in NON_FRED_SERIES_IDS:
            fred_id = series_id if not series_id.startswith(("EMM_", "EMD_")) else None
            if not fred_id:
                for k, v in FRED_TO_EIA_V2_SERIES.items():
                    if v == series_id and not k.startswith(("EMM_", "EMD_")):
                        fred_id = k
                        break
            if fred_id and fred_id not in NON_FRED_SERIES_IDS:
                fred_query_id = CANONICAL_FRED_CSV_SERIES.get(fred_id, fred_id)
                is_broader_geo = (
                    _is_broader_geography_series(fred_id, fred_query_id, False)
                    or _is_broader_geography_series(series_id, fred_query_id, False)
                )
                try:
                    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={fred_query_id}"
                    fetched_fred = _fetch_upstream_text(url, timeout_seconds=12.0)
                    if fetched_fred is not None and fetched_fred[0] == 200:
                        lines = fetched_fred[1].strip().split('\n')
                        parsed_fred: Dict[str, float] = {}
                        implausible_count = 0
                        for line in lines[1:]:  # Skip header
                            parts = line.split(',')
                            if len(parts) == 2 and parts[1] != '.' and parts[1].strip():
                                try:
                                    d_str = parts[0].strip()
                                    val = float(parts[1].strip())
                                    if _is_plausible_fuel_price(val):
                                        parsed_fred[d_str] = round(val, 3)
                                    else:
                                        implausible_count += 1
                                except ValueError:
                                    continue
                        # Reject series entirely if FRED returned an unrelated non-fuel dataset
                        if parsed_fred and implausible_count == 0:
                            date_map.update(parsed_fred)
                            series_meta = self._default_series_meta(
                                series_id,
                                actual_source="fred_csv",
                                actual_series_id=fred_query_id,
                                is_broader_geography_fallback=is_broader_geo,
                            )
                except Exception as e:
                    logger.debug(f"FRED fetch failed for {fred_query_id} ({e}), trying fallback.")

        # 4. Fallback to VintageStore (data_vintages table where feed='eia_retail'), preserving every
        #    recorded revision keyed by (obs_date, published_at) (Issue #902).
        if not date_map:
            try:
                from src.db.client import get_db
                db = get_db()
                target_entities = [series_id]
                if eia_v2_id and eia_v2_id not in target_entities:
                    target_entities.append(eia_v2_id)
                obs_avail: Dict[str, Any] = {}
                matched_ent = series_id
                for ent in target_entities:
                    ent_revs = self._load_vintage_store_revisions(ent, db=db)
                    if ent_revs:
                        revisions = ent_revs
                        date_map, obs_avail = _flatten_retail_revisions(ent_revs)
                        matched_ent = ent
                        break
                if date_map:
                    series_meta = self._default_series_meta(
                        series_id,
                        actual_source="vintage_store",
                        actual_series_id=matched_ent,
                        obs_availability_dates=obs_avail,
                    )
            except Exception as e:
                logger.debug(f"VintageStore fallback notice for {series_id}: {e}")

        # 5. Fallback to stored JSON vintages (data/eia_retail_vintages.json)
        if not date_map:
            vintages = self.load_eia_retail_vintages()
            # Map series_id back to regions that use it as primary series
            matching_regions = [
                reg for reg, s_list in REGION_TO_EIA_SERIES.items()
                if s_list and (s_list[0][0] == series_id or FRED_TO_EIA_V2_SERIES.get(s_list[0][0]) == series_id)
            ]
            # First pass: exact per-series historical observations keyed by survey date
            # Preserve record-level (`as_of`/`published_at`/`fetched_at`/`timestamp`) and per-date
            # availability timestamps as full UTC ISO strings; skip malformed availability cleanly.
            json_obs_avail: Dict[str, Any] = {}
            json_raw_revisions: Dict[str, List[Tuple[Optional[str], float]]] = {}
            for rec in vintages:
                if not isinstance(rec, dict):
                    continue
                if rec.get("series_id") == series_id and isinstance(rec.get("history"), dict):
                    # Validate record-level provenance metadata if present (reject contradictory/synthetic records)
                    if "actual_source" in rec and rec.get("actual_source") is not None:
                        rec_src = rec.get("actual_source")
                        if not isinstance(rec_src, str) or rec_src.strip() not in VERIFIED_CACHE_ACTUAL_SOURCES:
                            continue
                    if "actual_series_id" in rec and rec.get("actual_series_id") is not None:
                        rec_asid = rec.get("actual_series_id")
                        if (
                            not isinstance(rec_asid, str)
                            or not rec_asid.strip()
                            or rec_asid.strip().upper() not in _allowed_actual_series_ids(series_id)
                        ):
                            continue
                    if "region" in rec and rec.get("region") is not None:
                        rec_reg = rec.get("region")
                        if (
                            not isinstance(rec_reg, str)
                            or not rec_reg.strip()
                            or not _allowed_actual_series_ids(series_id, region=rec_reg.strip())
                        ):
                            continue
                    bad_flag = False
                    for flag_k in (
                        "is_proxy_or_fallback",
                        "is_broader_geography_fallback",
                        "is_snapshot_fallback",
                        "is_unverified_legacy_cache",
                    ):
                        if flag_k in rec and rec.get(flag_k) is not None:
                            flag_v = rec.get(flag_k)
                            if not isinstance(flag_v, bool) or flag_v is True:
                                bad_flag = True
                                break
                    if bad_flag:
                        continue

                    rec_avail_ts: Optional[pd.Timestamp] = None
                    rec_ts_malformed = False
                    for tk in ("as_of", "published_at", "fetched_at", "timestamp"):
                        if tk in rec and rec.get(tk) is not None:
                            parsed_rec_ts = _parse_utc_timestamp(rec.get(tk), date_only_end_of_day=False)
                            if parsed_rec_ts is None:
                                rec_ts_malformed = True
                                break
                            if rec_avail_ts is None or parsed_rec_ts > rec_avail_ts:
                                rec_avail_ts = parsed_rec_ts
                    if rec_ts_malformed:
                        continue

                    raw_per_date_avail = rec.get("obs_availability_dates")
                    if raw_per_date_avail is not None and not isinstance(raw_per_date_avail, dict):
                        continue
                    per_date_avail = raw_per_date_avail if isinstance(raw_per_date_avail, dict) else {}

                    for d_k, p_v in rec["history"].items():
                        if not _is_plausible_fuel_price(p_v):
                            continue
                        obs_ts = _parse_normalized_timestamp_date(str(d_k)[:10])
                        if obs_ts is None:
                            continue
                        d_str = obs_ts.strftime("%Y-%m-%d")

                        date_avail_ts: Optional[pd.Timestamp] = None
                        has_per_date = (d_k in per_date_avail) or (d_str in per_date_avail)
                        if has_per_date:
                            raw_da = per_date_avail[d_k] if d_k in per_date_avail else per_date_avail[d_str]
                            date_avail_ts = _parse_utc_timestamp(raw_da, date_only_end_of_day=False)
                            if date_avail_ts is None:
                                # Reject malformed per-date availability cleanly instead of falling back to obs date
                                continue

                        if date_avail_ts is not None and rec_avail_ts is not None:
                            eff_avail_ts: Optional[pd.Timestamp] = max(date_avail_ts, rec_avail_ts)
                        else:
                            eff_avail_ts = date_avail_ts if date_avail_ts is not None else rec_avail_ts

                        rounded_p = round(float(p_v), 3)
                        # Every (obs_date, availability) pair is a revision in the bitemporal cube
                        # (Issue #902); later revisions never overwrite earlier publications.
                        json_raw_revisions.setdefault(d_str, []).append((
                            _format_revision_timestamp(eff_avail_ts) if eff_avail_ts is not None else None,
                            rounded_p,
                        ))
            if json_raw_revisions:
                revisions = normalize_retail_revisions(json_raw_revisions)
                date_map, json_obs_avail = _flatten_retail_revisions(revisions)
            if date_map:
                series_meta = self._default_series_meta(
                    series_id,
                    actual_source="vintages_json_history",
                    actual_series_id=series_id,
                    obs_availability_dates=json_obs_avail,
                )
            else:
                # Second pass: collection-date snapshot fallback {"valid_date": "YYYY-MM-DD", "regional_retail_prices": {...}}
                # Explicitly tagged `is_snapshot_fallback=True` because `valid_date` is the snapshot
                # collection date rather than the underlying EIA survey observation date (Issue #900).
                for rec in vintages:
                    if not isinstance(rec, dict):
                        continue
                    v_date = str(rec.get("valid_date", rec.get("timestamp", "")))[:10]
                    reg_prices = rec.get("regional_retail_prices")
                    if v_date and len(v_date) == 10 and isinstance(reg_prices, dict):
                        for reg_k in matching_regions:
                            raw_p = reg_prices.get(reg_k)
                            if _is_plausible_fuel_price(raw_p):
                                f_p = float(raw_p)
                                # Reject synthetic fallback constants stored in offline snapshots
                                fallback_const = FALLBACK_RETAIL_PRICES.get(series_id)
                                if fallback_const is None or abs(f_p - fallback_const) > 1e-4:
                                    date_map[v_date] = round(f_p, 3)
                                    break
                if date_map:
                    series_meta = self._default_series_meta(
                        series_id,
                        actual_source="vintages_json_snapshot",
                        actual_series_id=series_id,
                        is_snapshot_fallback=True,
                    )

        if not revisions:
            revisions = _single_retail_revisions_from_flat(date_map, series_meta.get("obs_availability_dates"))
        self._series_cache[series_id] = date_map
        self._series_meta_cache[series_id] = series_meta
        self._series_revisions_cache[series_id] = revisions

        if (
            date_map
            and not series_meta.get("is_snapshot_fallback")
            and not series_meta.get("is_unverified_legacy_cache")
        ):
            try:
                from src.lookup_cache import global_cache
                # Cache parity (Issue #902): persist multi-revision entries alongside the flat view
                # (written first so the flat/meta pair stays the last write). Cached revision entries
                # are only honored when their latest value matches the cached flat value.
                multi_revs = {
                    d_k: [[pub, val] for pub, val in revs]
                    for d_k, revs in revisions.items()
                    if len(revs) > 1
                }
                if multi_revs:
                    global_cache.set(revisions_cache_key, multi_revs, ttl_seconds=86400)
                global_cache.set(cache_key, date_map, ttl_seconds=86400)
                global_cache.set(meta_cache_key, series_meta, ttl_seconds=86400)
            except Exception:
                pass

        return date_map

    def get_retail_price_with_metadata_for_date(
        self,
        region: str,
        target_date_str: str,
    ) -> Optional[Tuple[float, Optional[str]]]:
        """
        Retrieves the observed weekly retail price and UTC publication availability timestamp
        (`%Y-%m-%dT%H:%M:%SZ`) for `region` as of `target_date_str` (Issues #427, #461, #900).

        Strictly enforces:
        - No national/broader-geography/wrong-product/snapshot/unverified cache substitutions.
        - Fail-closed rejection when `obs_availability_dates` container is malformed (non-dict).
        - If an exact survey observation exists for `target_date_str[:10]` but is malformed or
          not yet published (`pub_ts > now_utc`), returns None rather than settling using an
          older prior-week survey.
        """
        series_configs = REGION_TO_EIA_SERIES.get(region)
        if not series_configs:
            # Fail closed: Do not fallback to national gasoline for unmapped or diesel keys (Issue #461)
            logger.debug(f"No EIA retail series mapped for region: {region}")
            return None

        try:
            target_dt = pd.to_datetime(target_date_str).normalize()
        except Exception:
            target_dt = pd.to_datetime(datetime.now().strftime("%Y-%m-%d")).normalize()

        target_key = str(target_date_str)[:10]
        now_utc = pd.Timestamp(datetime.now(timezone.utc).replace(tzinfo=None))
        today_dt = pd.to_datetime(datetime.now().strftime("%Y-%m-%d")).normalize()
        # Strict maturity check: Cannot provide actuals for future target dates
        if target_dt > today_dt:
            return None

        is_national = region in _NATIONAL_REGION_KEYS
        eval_series_configs = series_configs[:1] if region in ISOLATED_BASIS_REGIONS else series_configs

        for series_id, _ in eval_series_configs:
            if not is_national and _is_national_series_id(series_id):
                continue
            history = self.fetch_series_history(series_id)
            if not history:
                continue
            s_meta = _get_feed_series_meta(self, series_id, region=region)
            actual_sid = str(s_meta.get("actual_series_id") or "").strip()
            allowed_sids = _allowed_actual_series_ids(series_id, region=region)
            if (
                not actual_sid
                or actual_sid.upper() not in allowed_sids
                or _is_broader_geography_series(
                    series_id,
                    actual_sid,
                    bool(s_meta.get("is_broader_geography_fallback")),
                )
                or bool(s_meta.get("is_snapshot_fallback"))
                or bool(s_meta.get("is_unverified_legacy_cache"))
            ):
                continue
            if not is_national and _is_national_series_id(actual_sid):
                continue

            raw_avail = s_meta.get("obs_availability_dates")
            if raw_avail is not None and not isinstance(raw_avail, dict):
                continue
            obs_avail_map = raw_avail if isinstance(raw_avail, dict) else {}
            # Multi-revision cube (Issue #902): each survey date resolves to its latest revision
            # published by `now_utc` (never dropping an earlier publication of a revised survey).
            revisions = _get_feed_series_revisions(
                self, series_id, history, {"obs_availability_dates": obs_avail_map}
            )

            def _resolve_available(obs_d_str: str) -> Optional[Tuple[Any, pd.Timestamp]]:
                res = resolve_retail_revision_as_of(obs_d_str, revisions.get(obs_d_str), now_utc, causal=False)
                if res is None:
                    return None
                return res[0], res[1]

            if target_key in revisions:
                exact_res = _resolve_available(target_key)
                if exact_res is not None and _is_plausible_fuel_price(exact_res[0]):
                    return (
                        float(exact_res[0]),
                        exact_res[1].strftime("%Y-%m-%dT%H:%M:%SZ"),
                    )
                # Exact survey date exists in history but is unpublished or malformed:
                # never fall back to settling this date with a prior week's survey.
                continue

            # Strictly prioritize lookahead-safe, already-published dates within 7-day weekly survey cycle
            past_dates: List[Tuple[pd.Timestamp, Any, pd.Timestamp]] = []
            for d_str in revisions.keys():
                d_ts = _parse_normalized_timestamp_date(d_str)
                if d_ts is None:
                    continue
                if 0 <= (target_dt - d_ts).days <= 7:
                    res_d = _resolve_available(d_str)
                    if res_d is not None:
                        past_dates.append((d_ts, res_d[0], res_d[1]))
            if past_dates:
                _, closest_val, closest_pub_ts = max(past_dates, key=lambda pair: pair[0])
                if _is_plausible_fuel_price(closest_val):
                    return (
                        float(closest_val),
                        closest_pub_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    )

        # Return None when no valid historical ground truth observation is found (Issue #427, #461)
        return None

    def get_retail_price_for_date(self, region: str, target_date_str: str) -> Optional[float]:
        """
        Retrieves the observed weekly retail price for a given region as of target_date_str.
        Issue #427, #461: Strictly lookahead-safe and fuel/region mapped.
        Never defaults diesel to gasoline or returns synthetic constants.
        If target_date is in the future or no observation exists, returns None.
        """
        res = self.get_retail_price_with_metadata_for_date(region, target_date_str)
        return float(res[0]) if res is not None else None


    def fetch_all_retail_series(self) -> Dict[str, Any]:
        """Fetches the latest snapshot across all regional retail series."""
        timestamp_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        valid_date_str = datetime.now().strftime("%Y-%m-%d")

        latest_prices: Dict[str, float] = {}
        for region, series_list in REGION_TO_EIA_SERIES.items():
            primary_sid = series_list[0][0]
            history = self.fetch_series_history(primary_sid)
            if history:
                latest_date = max(history.keys())
                latest_prices[region] = history[latest_date]
            else:
                latest_prices[region] = FALLBACK_RETAIL_PRICES.get(primary_sid, 3.40)

        record = {
            "source": "U.S. EIA / FRED Weekly Retail Gasoline Prices",
            "is_free_alternative": True,
            "cost_per_query": 0.0,
            "timestamp": timestamp_str,
            "as_of": timestamp_str,
            "valid_date": valid_date_str,
            "regional_retail_prices": latest_prices,
            "status": "SUCCESS"
        }

        try:
            self.save_eia_retail_vintage_record(record)
        except Exception:
            pass

        return record

    @staticmethod
    def save_eia_retail_vintage_record(record: dict, filepath: str = VINTAGES_FILE) -> None:
        """Appends a new retail vintage record to JSON storage."""
        if os.environ.get("TESTING") == "1" and os.environ.get("TEST_PERSIST_RECORD") != "1":
            return
        os.makedirs(os.path.dirname(filepath), exist_ok=True)
        with file_lock(filepath):
            records = []
            if os.path.exists(filepath):
                try:
                    with open(filepath, "r", encoding="utf-8") as f:
                        records = json.load(f)
                        if not isinstance(records, list):
                            records = []
                except Exception:
                    records = []
            records.append(record)
            if len(records) > 200:
                records = records[-200:]
            atomic_write_json(filepath, records, indent=2)

    @staticmethod
    def load_eia_retail_vintages(filepath: str = VINTAGES_FILE) -> List[dict]:
        """Loads historical EIA retail vintage records."""
        if not os.path.exists(filepath):
            return []
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                records = json.load(f)
                return records if isinstance(records, list) else []
        except Exception:
            return []


_DEFAULT_GET_RETAIL_PRICE_FOR_DATE = EIARetailFeed.get_retail_price_for_date


def validate_eia_ground_truth_coverage(feed: Optional[EIARetailFeed] = None) -> bool:
    """
    Validates EIA ground truth series mapping integrity (Issue #608):
    1. Asserts no non-national region maps or falls back to national GASREGW / GASDESW.
    2. Verifies every mapped series resolves to official EIA v2 mapping.
    3. Verifies that all mapped series resolve to historical or fallback observations.
    """
    if feed is None:
        feed = EIARetailFeed()

    for region, series_list in REGION_TO_EIA_SERIES.items():
        is_national = region in ("National", "National_ULSD", "National_Diesel")
        for sid, desc in series_list:
            if not is_national and sid in ("GASREGW", "GASDESW"):
                raise ValueError(
                    f"Violation in {region}: regional metro mapped to national benchmark {sid} ('{desc}')"
                )
            if sid not in FRED_TO_EIA_V2_SERIES:
                raise ValueError(f"Series ID {sid} for region {region} lacks official EIA v2 mapping")

            history = feed.fetch_series_history(sid)
            if not history and sid not in FALLBACK_RETAIL_PRICES:
                raise ValueError(f"Series ID {sid} for region {region} has no historical data or fallback price")

    return True


def _normalize_and_verify_series_meta(
    series_id: str,
    meta: Dict[str, Any],
    *,
    region: Optional[str] = None,
    allow_testing_mock: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Normalizes and positively verifies structured series provenance metadata (Issue #900).

    Fails closed (`is_unverified_legacy_cache=True`) whenever:
    - `actual_source` is not in `VERIFIED_CACHE_ACTUAL_SOURCES` (or `"testing_mock"` under
      `TESTING=1` / pytest when `allow_testing_mock` permits it),
    - `actual_series_id` is missing/blank or NOT in `_allowed_actual_series_ids(series_id, region=region)`,
    - boolean fallback flags are missing/non-boolean, or
    - wrapper metadata contains contradictory fields (`requested_series_id` mismatch,
      `region` mismatch, `is_proxy_or_fallback` True/non-bool, non-genuine `retail_source`,
      or non-bool/True `is_unverified_legacy_cache`).
    """
    is_testing_env = (os.environ.get("TESTING") == "1") or bool(os.environ.get("PYTEST_CURRENT_TEST"))
    if allow_testing_mock is None:
        allow_testing_mock = is_testing_env
    allowed_sources = VERIFIED_CACHE_ACTUAL_SOURCES | ({"testing_mock"} if allow_testing_mock else set())

    raw_source = meta.get("actual_source")
    source_clean = raw_source.strip() if isinstance(raw_source, str) else ""
    raw_actual_sid = meta.get("actual_series_id")
    actual_sid_clean = raw_actual_sid.strip() if isinstance(raw_actual_sid, str) else ""

    broader_raw = meta.get("is_broader_geography_fallback")
    snap_raw = meta.get("is_snapshot_fallback")
    unver_raw = meta.get("is_unverified_legacy_cache")
    flags_valid = (
        isinstance(broader_raw, bool)
        and isinstance(snap_raw, bool)
        and (unver_raw is None or isinstance(unver_raw, bool))
    )
    is_snap = snap_raw if isinstance(snap_raw, bool) else False
    is_broader = _is_broader_geography_series(
        series_id,
        actual_sid_clean,
        broader_raw if isinstance(broader_raw, bool) else False,
    )

    contradictory = False
    meta_region_clean: Optional[str] = None
    if "requested_series_id" in meta and meta.get("requested_series_id") is not None:
        raw_req_sid = meta.get("requested_series_id")
        if not isinstance(raw_req_sid, str) or raw_req_sid.strip().upper() != str(series_id).strip().upper():
            contradictory = True
    if "region" in meta and meta.get("region") is not None:
        raw_meta_reg = meta.get("region")
        if not isinstance(raw_meta_reg, str) or not raw_meta_reg.strip():
            contradictory = True
        else:
            meta_region_clean = raw_meta_reg.strip()
            if region is not None and meta_region_clean != str(region).strip():
                contradictory = True
            if not _allowed_actual_series_ids(series_id, region=meta_region_clean):
                contradictory = True
    if "is_proxy_or_fallback" in meta and meta.get("is_proxy_or_fallback") is not None:
        raw_proxy = meta.get("is_proxy_or_fallback")
        if not isinstance(raw_proxy, bool) or raw_proxy is True:
            contradictory = True
    if "retail_source" in meta and meta.get("retail_source") is not None:
        raw_rs = meta.get("retail_source")
        if not isinstance(raw_rs, str) or raw_rs.strip() not in ("eia_weekly_filled", "eia_weekly_observed"):
            contradictory = True
    raw_obs_avail = meta.get("obs_availability_dates")
    if "obs_availability_dates" in meta and raw_obs_avail is not None and not isinstance(raw_obs_avail, dict):
        contradictory = True

    allowed_sids = _allowed_actual_series_ids(
        series_id,
        region=region if region is not None else meta_region_clean,
    )
    source_valid = bool(source_clean) and (source_clean in allowed_sources)
    sid_valid = bool(actual_sid_clean) and (actual_sid_clean.upper() in allowed_sids)
    is_unverified = (
        (unver_raw is True)
        or (unver_raw is not None and not isinstance(unver_raw, bool))
        or contradictory
        or ((not is_snap) and (not (source_valid and sid_valid and flags_valid)))
    )

    return EIARetailFeed._default_series_meta(
        series_id,
        actual_source=source_clean or "unrecorded_feed_metadata",
        actual_series_id=actual_sid_clean,
        is_broader_geography_fallback=is_broader,
        is_snapshot_fallback=is_snap,
        is_unverified_legacy_cache=is_unverified,
        obs_availability_dates=raw_obs_avail if isinstance(raw_obs_avail, dict) else None,
        region=meta_region_clean,
    )


def _get_feed_series_meta(
    feed: Any,
    series_id: str,
    *,
    region: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Safely extracts and positively verifies structured provenance metadata from `feed` (Issue #900).

    - Real `EIARetailFeed` instances and subclasses fail closed (`is_unverified_legacy_cache=True`)
      if `fetch_series_history()` returned data without recording verified provenance metadata.
    - Non-`EIARetailFeed` objects with a dict-returning `get_series_metadata()` are verified through
      the same contract (including canonical per-series product/geography allowlists and
      contradictory-metadata checks).
    - `unittest.mock.NonCallableMock` test doubles (e.g., `MagicMock`) under `TESTING=1` / pytest
      default to `testing_mock` (still verified against `_allowed_actual_series_ids`) ONLY when
      `get_series_metadata()` was not explicitly configured to return a dict/non-mock value or raise.
    - All other external feeds without verified metadata fail closed (`is_unverified_legacy_cache=True`).
    """
    if isinstance(feed, EIARetailFeed):
        meta = feed.get_series_metadata(series_id)
        if isinstance(meta, dict):
            return _normalize_and_verify_series_meta(series_id, meta, region=region)
        return EIARetailFeed._default_series_meta(
            series_id,
            actual_source="unrecorded_feed_metadata",
            actual_series_id="",
            is_unverified_legacy_cache=True,
        )

    is_testing_env = (os.environ.get("TESTING") == "1") or bool(os.environ.get("PYTEST_CURRENT_TEST"))
    is_mock_feed = False
    if is_testing_env:
        from unittest.mock import NonCallableMock
        is_mock_feed = isinstance(feed, NonCallableMock)

    getter = getattr(feed, "get_series_metadata", None)
    if callable(getter):
        try:
            meta = getter(series_id)
        except Exception:
            return EIARetailFeed._default_series_meta(
                series_id,
                actual_source="unrecorded_feed_metadata",
                actual_series_id="",
                is_unverified_legacy_cache=True,
            )
        if isinstance(meta, dict):
            return _normalize_and_verify_series_meta(series_id, meta, region=region)
        if is_mock_feed:
            from unittest.mock import NonCallableMock
            if isinstance(meta, NonCallableMock):
                return _normalize_and_verify_series_meta(
                    series_id,
                    EIARetailFeed._default_series_meta(
                        series_id,
                        actual_source="testing_mock",
                        actual_series_id=series_id,
                    ),
                    region=region,
                )
        return EIARetailFeed._default_series_meta(
            series_id,
            actual_source="unrecorded_feed_metadata",
            actual_series_id="",
            is_unverified_legacy_cache=True,
        )

    if is_mock_feed:
        return _normalize_and_verify_series_meta(
            series_id,
            EIARetailFeed._default_series_meta(
                series_id,
                actual_source="testing_mock",
                actual_series_id=series_id,
            ),
            region=region,
        )

    return EIARetailFeed._default_series_meta(
        series_id,
        actual_source="unrecorded_feed_metadata",
        actual_series_id="",
        is_unverified_legacy_cache=True,
    )


def attach_retail_history_column(
    market_df: pd.DataFrame,
    col_name: str,
    series: pd.Series,
    alias_cols: Optional[List[str]] = None,
) -> pd.Series:
    """
    Assigns a regional retail history Series onto `market_df` (plus any alias columns)
    and propagates its explicit provenance metadata onto `market_df.attrs["retail_history_provenance"]`
    without relying on approximate fingerprint caches (Issue #900).
    """
    market_df[col_name] = series
    aliases = list(alias_cols or ())
    for alias in aliases:
        market_df[alias] = series

    meta = series.attrs.get("retail_history_meta") if isinstance(series, pd.Series) else None
    if isinstance(meta, dict):
        existing = market_df.attrs.get("retail_history_provenance")
        prov_map: Dict[str, Dict[str, Any]] = (
            {str(k): dict(v) for k, v in existing.items() if isinstance(v, dict)}
            if isinstance(existing, dict)
            else {}
        )
        prov_map[col_name] = dict(meta)
        for alias in aliases:
            prov_map[alias] = dict(meta)
        market_df.attrs["retail_history_provenance"] = prov_map

    return series


def lookup_retail_history_provenance(
    region: str,
    dates: Optional[Union[pd.Series, pd.DatetimeIndex, List[Any]]] = None,
    series: Optional[Union[pd.Series, List[Any]]] = None,
    *,
    market_df: Optional[pd.DataFrame] = None,
    col_name: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Returns explicit provenance metadata attached by `get_regional_retail_history()` /
    `attach_retail_history_column()` (on `series.attrs["retail_history_meta"]` or
    `market_df.attrs["retail_history_provenance"][col_name]`).

    Fails closed (`None`) whenever explicit provenance is missing or belongs to a
    different region. Never uses approximate value fingerprints (Issue #900).
    """
    del dates  # Retained in signature for caller compatibility; provenance is strictly explicit.
    meta: Optional[Dict[str, Any]] = None
    if isinstance(series, pd.Series):
        attr_meta = series.attrs.get("retail_history_meta")
        if isinstance(attr_meta, dict):
            meta = dict(attr_meta)

    if meta is None and market_df is not None and col_name:
        prov_map = market_df.attrs.get("retail_history_provenance")
        if isinstance(prov_map, dict):
            col_meta = prov_map.get(col_name)
            if isinstance(col_meta, dict):
                meta = dict(col_meta)

    if meta is None:
        return None

    retail_source = meta.get("retail_source")
    if not isinstance(retail_source, str) or not retail_source.strip():
        return None
    retail_source_clean = retail_source.strip()

    is_testing_env = (os.environ.get("TESTING") == "1") or bool(os.environ.get("PYTEST_CURRENT_TEST"))
    meta_region = meta.get("region")
    if retail_source_clean == "explicit_test_observed":
        if not is_testing_env:
            return None
        if meta_region is not None:
            if not isinstance(meta_region, str) or not meta_region.strip():
                return None
            if region and meta_region.strip() != str(region).strip():
                return None
        for flag_key in (
            "is_proxy_or_fallback",
            "is_broader_geography_fallback",
            "is_snapshot_fallback",
            "is_unverified_legacy_cache",
        ):
            if flag_key in meta and meta.get(flag_key) is not None:
                raw_flag = meta.get(flag_key)
                if not isinstance(raw_flag, bool) or raw_flag is True:
                    return None
        eff_region = str(region or meta_region or "").strip()
        is_nat_test = eff_region in _NATIONAL_REGION_KEYS
        test_selected_sid = ""
        test_actual_sid = ""
        for sid_key in ("selected_series_id", "actual_series_id"):
            if sid_key in meta and meta.get(sid_key) is not None:
                raw_sid = meta.get(sid_key)
                if not isinstance(raw_sid, str) or not raw_sid.strip():
                    return None
                sid_clean = raw_sid.strip()
                if (not is_nat_test) and _is_national_series_id(sid_clean):
                    return None
                if sid_key == "selected_series_id":
                    test_selected_sid = sid_clean
                else:
                    test_actual_sid = sid_clean
        if test_actual_sid and test_actual_sid.upper() in BROADER_AGGREGATE_FRED_SERIES and test_actual_sid.upper() != test_selected_sid.upper():
            return None
        if test_selected_sid and test_actual_sid and _is_broader_geography_series(test_selected_sid, test_actual_sid, False):
            return None
        if "actual_source" in meta and meta.get("actual_source") is not None:
            raw_test_src = meta.get("actual_source")
            if not isinstance(raw_test_src, str) or raw_test_src.strip().lower() == "synthetic":
                return None
        return meta

    if not isinstance(meta_region, str) or not meta_region.strip():
        return None
    if not region or meta_region.strip() != str(region).strip():
        return None

    is_proxy_flag = meta.get("is_proxy_or_fallback")
    if not isinstance(is_proxy_flag, bool):
        return None

    if is_proxy_flag:
        if retail_source_clean not in KNOWN_PROXY_RETAIL_HISTORY_SOURCES:
            return None
        return meta

    # Genuine non-proxy provenance MUST match explicit EIA allowlist, carry verified actual_source,
    # non-empty canonical actual_series_id allowed for (selected_series_id, region), and strict bool False flags.
    if retail_source_clean not in ("eia_weekly_filled", "eia_weekly_observed"):
        return None

    for bad_flag_key in (
        "is_broader_geography_fallback",
        "is_snapshot_fallback",
        "is_unverified_legacy_cache",
    ):
        raw_flag = meta.get(bad_flag_key)
        if not isinstance(raw_flag, bool) or raw_flag is True:
            return None

    allowed_actual_sources = VERIFIED_CACHE_ACTUAL_SOURCES | ({"testing_mock"} if is_testing_env else set())
    raw_actual_source = meta.get("actual_source")
    if not isinstance(raw_actual_source, str) or raw_actual_source.strip() not in allowed_actual_sources:
        return None

    region_clean = str(region).strip()
    is_national = region_clean in _NATIONAL_REGION_KEYS
    raw_selected_sid = meta.get("selected_series_id")
    raw_actual_sid = meta.get("actual_series_id")
    if not isinstance(raw_selected_sid, str) or not raw_selected_sid.strip():
        return None
    if not isinstance(raw_actual_sid, str) or not raw_actual_sid.strip():
        return None
    selected_sid = raw_selected_sid.strip()
    actual_sid = raw_actual_sid.strip()

    allowed_sids = _allowed_actual_series_ids(selected_sid, region=region_clean)
    if not allowed_sids or actual_sid.upper() not in allowed_sids:
        return None

    if not is_national and (
        _is_national_series_id(selected_sid) or _is_national_series_id(actual_sid)
    ):
        return None
    if _is_broader_geography_series(selected_sid, actual_sid, False):
        return None
    if actual_sid.upper() in BROADER_AGGREGATE_FRED_SERIES and actual_sid.upper() != selected_sid.upper():
        return None
    if region_clean in ISOLATED_BASIS_REGIONS:
        primary_sid = str(meta.get("primary_series_id") or "").strip()
        if primary_sid and selected_sid.upper() != primary_sid.upper():
            return None

    return meta


def _parse_utc_timestamp(
    raw_val: Any,
    *,
    date_only_end_of_day: bool = False,
) -> Optional[pd.Timestamp]:
    """
    Parses a date/timestamp value into a tz-naive UTC pd.Timestamp while preserving
    intraday time-of-day precision (Issue #900).

    - Explicit time-of-day values (e.g., `'2026-09-08T08:00:00Z'`, `'2026-09-08 22:00:00'`,
      tz-aware datetimes, or non-midnight `datetime`/`pd.Timestamp`) retain exact UTC precision.
    - Date-only values (`'2026-09-08'`, `datetime.date`, or tz-naive midnight `pd.Timestamp`
      such as `trading_dates.max()`) resolve to `00:00:00` by default, or `23:59:59.999999`
      when `date_only_end_of_day=True` (for daily `as_of_cutoff` callers).
    """
    if raw_val is None or isinstance(raw_val, (bool, int, float)):
        return None
    try:
        is_date_only = False
        if isinstance(raw_val, date) and not isinstance(raw_val, datetime):
            ts = pd.Timestamp(raw_val)
            is_date_only = True
        elif isinstance(raw_val, (datetime, pd.Timestamp)):
            ts = pd.Timestamp(raw_val)
            if pd.isna(ts):
                return None
            if ts.tzinfo is not None:
                ts = ts.tz_convert("UTC").tz_localize(None)
            elif (
                ts.hour == 0
                and ts.minute == 0
                and ts.second == 0
                and ts.microsecond == 0
                and ts.nanosecond == 0
            ):
                is_date_only = True
        else:
            text = str(raw_val).strip()
            if not text or text.lower() in ("nan", "nat", "none"):
                return None
            is_date_only = (":" not in text) and (re.search(r"\d[Tt]\d", text) is None)
            ts = pd.to_datetime(text, errors="coerce")
            if pd.isna(ts):
                return None
            if getattr(ts, "tzinfo", None) is not None:
                ts = ts.tz_convert("UTC").tz_localize(None)
        if is_date_only and date_only_end_of_day:
            ts = ts.normalize() + pd.Timedelta(hours=23, minutes=59, seconds=59, microseconds=999999)
        return ts
    except Exception:
        return None


def _parse_normalized_timestamp_date(raw_val: Any) -> Optional[pd.Timestamp]:
    """Parses a date/timestamp value into a tz-naive normalized calendar-date pd.Timestamp, or None if invalid."""
    ts = _parse_utc_timestamp(raw_val, date_only_end_of_day=False)
    return ts.normalize() if ts is not None else None


def _has_time_of_day_component(raw_val: Any) -> bool:
    """
    Returns True when `raw_val` carries explicit time-of-day precision (tz-aware or non-midnight
    datetimes, or strings with a clock component such as `'2026-09-15T14:00:00Z'`), mirroring
    the date-only detection in `_parse_utc_timestamp` (Issue #904).
    """
    if raw_val is None or isinstance(raw_val, (bool, int, float)):
        return False
    if isinstance(raw_val, date) and not isinstance(raw_val, datetime):
        return False
    if isinstance(raw_val, (datetime, pd.Timestamp)):
        ts = pd.Timestamp(raw_val)
        if pd.isna(ts):
            return False
        return ts.tzinfo is not None or ts != ts.normalize()
    text = str(raw_val).strip()
    if not text:
        return False
    return (":" in text) or (re.search(r"\d[Tt]\d", text) is not None)


def _fetch_eia_v2_retail_with_release_timestamps(
    eia_client: Any,
    eia_v2_id: str,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Fetches an EIA API v2 retail series together with its per-observation release timestamps
    (Issue #904). Uses `fetch_retail_gasoline_series_with_metadata()` when the client exposes a
    well-formed `(history, published_at_by_obs_date)` result; otherwise falls back to the legacy
    `fetch_retail_gasoline_series()` contract with an empty availability map (date-only schedule).
    """
    with_meta = getattr(eia_client, "fetch_retail_gasoline_series_with_metadata", None)
    if callable(with_meta):
        res = with_meta(eia_v2_id)
        if (
            isinstance(res, tuple)
            and len(res) >= 2
            and isinstance(res[0], dict)
            and isinstance(res[1], dict)
        ):
            return res[0], res[1]
    legacy = eia_client.fetch_retail_gasoline_series(eia_v2_id)
    return (legacy if isinstance(legacy, dict) else {}), {}


def resolve_eia_obs_causal_availability(
    obs_ts: pd.Timestamp,
    d_k: str,
    obs_avail_map: Optional[Dict[str, Any]],
) -> Optional[Tuple[pd.Timestamp, str]]:
    """
    Resolves the strictly causal tz-naive UTC availability timestamp and its precision label for
    an EIA weekly observation, for joins against intraday origins (Issue #904).

    - Verified intraday release timestamp (explicit `obs_avail_map[d_k]` entry with time-of-day
      precision on or after the scheduled publication date): returns
      `max(explicit, compute_eia_weekly_release_timestamp(obs_ts))` labeled
      `AVAILABILITY_PRECISION_INTRADAY`.
    - Otherwise (no explicit entry, a date-only entry, or an explicit timestamp earlier than the
      holiday-aware scheduled publication date): date-only schedule fallback resolved to the END
      of the effective publication day (`23:59:59.999999`), labeled
      `AVAILABILITY_PRECISION_DATE_ONLY`, so it can never leak into an earlier same-day intraday
      origin while remaining visible to daily (end-of-day) origins exactly as before.
    - Malformed explicit entries fail closed (`None`).
    """
    sched_day = compute_eia_weekly_publication_date(obs_ts)
    if isinstance(obs_avail_map, dict) and d_k in obs_avail_map:
        raw_avail = obs_avail_map[d_k]
        avail_ts = _parse_utc_timestamp(raw_avail, date_only_end_of_day=False)
        if avail_ts is None:
            return None
        if _has_time_of_day_component(raw_avail) and avail_ts.normalize() >= sched_day:
            sched_release = compute_eia_weekly_release_timestamp(obs_ts).tz_localize(None)
            return max(avail_ts, sched_release), AVAILABILITY_PRECISION_INTRADAY
        eff_day = max(sched_day, avail_ts.normalize())
        return eff_day + _END_OF_DAY_OFFSET, AVAILABILITY_PRECISION_DATE_ONLY
    return sched_day + _END_OF_DAY_OFFSET, AVAILABILITY_PRECISION_DATE_ONLY


def _resolve_eia_obs_publication_timestamp(
    obs_ts: pd.Timestamp,
    d_k: str,
    obs_avail_map: Optional[Dict[str, Any]],
) -> Optional[pd.Timestamp]:
    """
    Computes the effective UTC publication availability timestamp for an EIA weekly
    observation date `obs_ts` (Issue #900).

    - Always enforces the holiday-aware scheduled U.S. EIA publication floor
      `compute_eia_weekly_publication_date(obs_ts)` (never allowing attached metadata
      to move a Tuesday/Wednesday release earlier to Monday).
    - When `obs_avail_map` contains an explicit entry for `d_k`, parses it with full
      intraday UTC precision (`_parse_utc_timestamp(..., date_only_end_of_day=False)`);
      returns `None` (fail-closed) if the explicit timestamp is malformed.
    - Returns `max(scheduled_pub_ts, explicit_avail_ts)`.
    """
    sched_pub_ts = compute_eia_weekly_publication_date(obs_ts)
    if isinstance(obs_avail_map, dict) and d_k in obs_avail_map:
        avail_ts = _parse_utc_timestamp(obs_avail_map[d_k], date_only_end_of_day=False)
        if avail_ts is None:
            return None
        return max(sched_pub_ts, avail_ts)
    return sched_pub_ts


# ---------------------------------------------------------------------------------------------
# Multi-revision bitemporal retail cube (Issue #902)
#
# `RetailRevisions` maps `obs_date ('YYYY-MM-DD') -> [(published_at, value), ...]`, ordered by causal
# availability. `published_at=None` means "no explicit stamp" (the holiday-aware scheduled EIA
# publication floor applies, exactly like a missing `obs_availability_dates` entry); an explicit
# but missing/malformed stamp is kept verbatim (e.g. `""`) so as-of resolution fails closed.
# For any `as_of`, each obs_date resolves to its latest revision available `<= as_of`; it is absent
# when no revision was available by then. Appending a revision `(d, t2, v2)` therefore never changes
# what any `as_of < t2` sees. (`RetailRevisions` is defined near the top of this module.)
# ---------------------------------------------------------------------------------------------


def _format_revision_timestamp(ts: pd.Timestamp) -> str:
    """Serializes a tz-naive UTC revision stamp, keeping sub-second precision only when present."""
    ts = pd.Timestamp(ts)
    if ts.microsecond or ts.nanosecond:
        return ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def _retail_revision_availability(
    obs_ts: pd.Timestamp,
    d_k: str,
    raw_pub: Any,
    *,
    causal: bool,
) -> Optional[pd.Timestamp]:
    """
    Availability timestamp of one retail revision (Issue #902): the intraday-safe causal
    availability (`resolve_eia_obs_causal_availability`) when `causal=True`, else the date-floor
    publication timestamp (`_resolve_eia_obs_publication_timestamp`). `None` fails closed.
    """
    avail_map: Dict[str, Any] = {} if raw_pub is None else {d_k: raw_pub}
    if causal:
        res = resolve_eia_obs_causal_availability(obs_ts, d_k, avail_map)
        return res[0] if res is not None else None
    return _resolve_eia_obs_publication_timestamp(obs_ts, d_k, avail_map)


def normalize_retail_revisions(raw: Any) -> RetailRevisions:
    """
    Normalizes a raw `obs_date -> [(published_at, value), ...]` mapping into `RetailRevisions`
    (Issue #902): canonical `YYYY-MM-DD` keys, plausible fuel prices only, a stable sort by causal
    availability, and consecutive identical values collapsed onto their earliest publication.
    Structurally malformed observation entries are dropped; observations carrying an unresolvable
    stamp are kept in recorded order so as-of resolution fails closed for them.
    """
    if not isinstance(raw, dict):
        return {}
    grouped: Dict[str, List[Any]] = {}
    bad_keys: Set[str] = set()
    for d_k, revs in raw.items():
        obs_ts = _parse_normalized_timestamp_date(str(d_k)[:10])
        if obs_ts is None:
            continue
        d_str = obs_ts.strftime("%Y-%m-%d")
        if not isinstance(revs, (list, tuple)) or any(
            not isinstance(rev, (list, tuple)) or len(rev) != 2 for rev in revs
        ):
            bad_keys.add(d_str)
            continue
        grouped.setdefault(d_str, []).extend(revs)

    out: RetailRevisions = {}
    for d_str, revs in grouped.items():
        if d_str in bad_keys:
            continue
        obs_ts = pd.Timestamp(d_str)
        parsed: List[Tuple[Optional[pd.Timestamp], Any, float]] = []
        malformed = False
        for raw_pub, raw_val in revs:
            if not _is_plausible_fuel_price(raw_val):
                continue
            avail = _retail_revision_availability(obs_ts, d_str, raw_pub, causal=True)
            if avail is None:
                malformed = True
            parsed.append((avail, raw_pub, float(raw_val)))
        if not parsed:
            continue
        if not malformed:
            parsed.sort(key=lambda item: item[0])
        collapsed: List[Tuple[Any, Any]] = []
        for _, raw_pub, val in parsed:
            if collapsed and abs(float(collapsed[-1][1]) - val) <= 1e-9:
                continue
            collapsed.append((raw_pub, val))
        out[d_str] = collapsed
    return out


def _flatten_retail_revisions(revisions: RetailRevisions) -> Tuple[Dict[str, float], Dict[str, Any]]:
    """
    Collapses `RetailRevisions` into the legacy flat `(obs_date -> latest value,
    obs_date -> latest revision's explicit stamp)` view (Issue #902). The flat view is
    leak-free (the latest value always carries the latest revision's stamp) but drops revised
    observations at origins before their latest revision; use the revision-aware resolvers for
    truncation-invariant point-in-time reads.
    """
    date_map: Dict[str, float] = {}
    avail: Dict[str, Any] = {}
    for d_k, revs in revisions.items():
        if not revs:
            continue
        pub, val = revs[-1]
        date_map[d_k] = float(val)
        if pub is not None:
            avail[d_k] = pub
    return date_map, avail


def _single_retail_revisions_from_flat(
    flat_hist: Dict[str, Any],
    obs_avail_map: Optional[Dict[str, Any]],
) -> RetailRevisions:
    """
    Wraps a legacy flat history as single-revision `RetailRevisions` (Issue #902), preserving raw
    values and availability entries verbatim so downstream plausibility/malformed-stamp checks are
    unchanged (an explicit `None` stamp becomes `""`, which fails closed).
    """
    avail = obs_avail_map if isinstance(obs_avail_map, dict) else {}
    out: RetailRevisions = {}
    for k, v in (flat_hist or {}).items():
        d_k = str(k)[:10]
        if d_k in avail:
            raw_pub = avail[d_k]
            pub = raw_pub if raw_pub is not None else ""
        else:
            pub = None
        out[d_k] = [(pub, v)]
    return out


def _revisions_consistent_with_flat(revisions: RetailRevisions, flat_hist: Dict[str, Any]) -> bool:
    """True when `revisions` covers exactly the flat history's dates with matching latest values."""
    flat_norm = {str(k)[:10]: v for k, v in (flat_hist or {}).items()}
    if not revisions or set(revisions.keys()) != set(flat_norm.keys()):
        return False
    for d_k, revs in revisions.items():
        if not revs:
            return False
        try:
            if abs(float(revs[-1][1]) - float(flat_norm[d_k])) > 1e-9:
                return False
        except (TypeError, ValueError):
            return False
    return True


def _get_feed_series_revisions(
    feed: Any,
    series_id: str,
    flat_hist: Dict[str, Any],
    series_meta: Optional[Dict[str, Any]],
) -> RetailRevisions:
    """
    Returns the multi-revision cube for `series_id` recorded on `feed` (via
    `get_series_revisions()`), provided it is consistent with the flat history the feed returned;
    otherwise (legacy/mock feeds, overridden `fetch_series_history`, stale caches) wraps the flat
    history as single revisions so behavior is exactly the legacy flat contract (Issue #902).
    """
    obs_avail = series_meta.get("obs_availability_dates") if isinstance(series_meta, dict) else None
    getter = getattr(feed, "get_series_revisions", None)
    if callable(getter):
        try:
            raw = getter(series_id)
        except Exception:
            raw = None
        if isinstance(raw, dict) and raw:
            revs = normalize_retail_revisions(raw)
            if _revisions_consistent_with_flat(revs, flat_hist):
                return revs
    return _single_retail_revisions_from_flat(flat_hist, obs_avail if isinstance(obs_avail, dict) else {})


def resolve_retail_revision_as_of(
    d_k: str,
    revisions: Optional[List[Tuple[Any, Any]]],
    as_of: Optional[pd.Timestamp],
    *,
    causal: bool = False,
) -> Optional[Tuple[Any, pd.Timestamp, Any]]:
    """
    Resolves observation `d_k` to its latest revision available `<= as_of` (Issue #902), returning
    `(value, availability_ts, raw_published_at)`; `as_of=None` returns the latest revision.
    Returns `None` when no revision was available by `as_of` (the obs is absent at that origin) or
    when any revision carries an unresolvable stamp (fail closed). Equal availability ties resolve
    to the later-recorded revision.
    """
    obs_ts = _parse_normalized_timestamp_date(d_k)
    if obs_ts is None or not revisions:
        return None
    best: Optional[Tuple[Any, pd.Timestamp, Any]] = None
    for raw_pub, val in revisions:
        avail = _retail_revision_availability(obs_ts, str(d_k)[:10], raw_pub, causal=causal)
        if avail is None:
            return None
        if as_of is not None and avail > as_of:
            continue
        if best is None or avail >= best[1]:
            best = (val, avail, raw_pub)
    return best


def _retail_revision_first_availability(
    d_k: str,
    revisions: Optional[List[Tuple[Any, Any]]],
) -> Optional[pd.Timestamp]:
    """Causal availability of an observation's first revision (when it first became known)."""
    obs_ts = _parse_normalized_timestamp_date(d_k)
    if obs_ts is None or not revisions:
        return None
    avails: List[pd.Timestamp] = []
    for raw_pub, _ in revisions:
        avail = _retail_revision_availability(obs_ts, str(d_k)[:10], raw_pub, causal=True)
        if avail is None:
            return None
        avails.append(avail)
    return min(avails)


def get_observed_regional_retail_observations_with_metadata(
    region: str,
    dates: Union[pd.Series, pd.DatetimeIndex, List[Any]],
    feed: Optional[EIARetailFeed] = None,
    include_cached_aaa: bool = True,
    history_df: Optional[pd.DataFrame] = None,
    as_of_cutoff: Optional[Union[str, date, datetime, pd.Timestamp]] = None,
) -> Tuple[Dict[str, float], Dict[str, str], str]:
    """
    Collects strictly genuine, geography-matched, unshifted observed retail prices
    mapped by exact observation date `'YYYY-MM-DD' -> price` together with per-observation
    publication availability dates `'YYYY-MM-DD' -> pub_YYYY-MM-DD` (Issue #900).

    Strictly enforces:
    - No backward-filling, no forward-filling onto non-observation dates.
    - No static `FALLBACK_RETAIL_PRICES` constants.
    - No national-for-local substitution (`GASREGW` / `GASDESW` for non-national hubs).
    - No PADD-level fallback substitution for `ISOLATED_BASIS_REGIONS`.
    - No FRED broader-geography substitutions (e.g. `GASREGW01B -> GASREGECW`).
    - No collection-date snapshot fallbacks (`eia_retail_vintages.json` `valid_date` snapshots).
    - Strictly offline/local cache lookups for AAA daily historical snapshots (zero network calls):
      * Verifies cached CSV internal `Date` column (when present) strictly matches the cache date key.
      * Verifies AAA ledger provenance region/state token matches `region` (or its 2-letter state code).
      * Verifies `actual_generation_timestamp` / collection timestamp `<= as_of_cutoff` (rejecting
        future timestamps) and enforces conservative `obs_date + 1 day` availability whenever
        publication/collection timestamp is missing or unverified.
    - Holiday-aware U.S. EIA publication dates (`compute_eia_weekly_publication_date`).

    Returns:
        (obs_dict, pub_dates_dict, source_label)
    """
    parsed_input_cutoffs = [
        _parse_utc_timestamp(d, date_only_end_of_day=True) for d in dates
    ]
    valid_cutoffs = [ts for ts in parsed_input_cutoffs if ts is not None]
    if not valid_cutoffs:
        return {}, {}, "none"
    min_str = min(valid_cutoffs).strftime("%Y-%m-%d")
    max_str = max(valid_cutoffs).strftime("%Y-%m-%d")
    date_strs = sorted({ts.strftime("%Y-%m-%d") for ts in valid_cutoffs})
    default_cutoff_dt = max(valid_cutoffs)
    if as_of_cutoff is not None:
        parsed_cutoff = _parse_utc_timestamp(as_of_cutoff, date_only_end_of_day=True)
        if parsed_cutoff is None:
            return {}, {}, "invalid_cutoff_rejected"
        cutoff_dt = parsed_cutoff
    else:
        cutoff_dt = default_cutoff_dt

    # 1. Check genuine local daily AAA historical CSV snapshots (strictly local cache + exact-date ledger rows)
    #    Prioritized for AAA_DAILY_GROUND_TRUTH_REGIONS (Phoenix_AZ, Anchorage_AK, Honolulu_HI) which lack EIA weekly surveys.
    aaa_obs: Dict[str, float] = {}
    aaa_pub_dates: Dict[str, str] = {}
    if include_cached_aaa:
        try:
            from src.live_fuel_feed import (
                AAA_DAILY_GROUND_TRUTH_REGIONS,
                REGION_METADATA,
                _parse_aaa_regular_with_metadata,
            )
            from src.lookup_cache import global_cache

            is_aaa_region = region in AAA_DAILY_GROUND_TRUTH_REGIONS
            if is_aaa_region:
                meta = REGION_METADATA.get(region, {})
                state_code = str(meta.get("state", "") or "").strip().upper()
                for d_str in date_strs:
                    obs_ts = pd.Timestamp(d_str).normalize()
                    for is_state_mode, prefix in (
                        (False, "aaa_daily_csv"),
                        (True, "aaa_state_csv"),
                    ):
                        if is_state_mode and not state_code:
                            continue
                        cache_key = f"{prefix}_table_{d_str}"
                        try:
                            cached = global_cache.get(cache_key, local_only=True)
                        except TypeError:
                            cached = global_cache.get(cache_key)
                        if not isinstance(cached, dict) or cached.get("missing"):
                            continue
                        csv_text = cached.get("csv_text")
                        if not csv_text:
                            continue
                        # Exact-date observation only (zero lookback/ffill)
                        cached_date = str(cached.get("date", d_str))[:10]
                        if cached_date != d_str:
                            continue
                        parsed_info = _parse_aaa_regular_with_metadata(
                            csv_text,
                            region,
                            is_state=is_state_mode,
                            cache_key=cache_key,
                        )
                        if parsed_info is None:
                            continue
                        # Strict internal CSV Date column verification: reject mismatched CSV rows
                        row_dates = parsed_info.get("row_dates") or []
                        if parsed_info.get("has_date_column"):
                            if not row_dates:
                                continue
                            date_mismatch = False
                            for rd in row_dates:
                                rd_ts = _parse_normalized_timestamp_date(rd)
                                if rd_ts is None or rd_ts.strftime("%Y-%m-%d") != d_str:
                                    date_mismatch = True
                                    break
                            if date_mismatch:
                                continue

                        parsed_p = parsed_info.get("price")
                        if parsed_p is None or not _is_plausible_fuel_price(parsed_p):
                            continue

                        # Verified collection/publication UTC timestamp check (preserving intraday precision);
                        # default conservative +1d when absent.
                        ts_candidates: List[Any] = [
                            cached.get(k)
                            for k in ("fetched_at", "collected_at", "published_at", "as_of", "timestamp")
                            if cached.get(k) is not None
                        ]
                        ts_candidates.extend(parsed_info.get("row_timestamps") or [])
                        verified_ts: Optional[pd.Timestamp] = None
                        invalid_explicit_ts = False
                        for cand_ts in ts_candidates:
                            parsed_ts = _parse_utc_timestamp(cand_ts, date_only_end_of_day=False)
                            if parsed_ts is None:
                                invalid_explicit_ts = True
                                break
                            if verified_ts is None or parsed_ts > verified_ts:
                                verified_ts = parsed_ts
                        if invalid_explicit_ts:
                            continue

                        if verified_ts is not None:
                            if verified_ts < obs_ts:
                                continue
                            if cutoff_dt is not None and verified_ts > cutoff_dt:
                                continue
                            pub_ts = verified_ts
                        else:
                            # Missing/unverified collection timestamp -> conservative obs_date + 1 day lag
                            pub_ts = obs_ts + pd.Timedelta(days=1)

                        aaa_obs[d_str] = round(float(parsed_p), 4)
                        aaa_pub_dates[d_str] = pub_ts.strftime("%Y-%m-%dT%H:%M:%SZ")
                        break

                # Supplement with exact-date AAA provenance rows already persisted in prediction history
                if history_df is not None and not history_df.empty and "data_source_provenance" in history_df.columns:
                    reg_rows = history_df[
                        (history_df["region"].astype(str) == str(region))
                        & history_df["actual_5d_price"].notna()
                    ]
                    has_gen_ts_col = "actual_generation_timestamp" in history_df.columns
                    for _, r in reg_rows.iterrows():
                        prov = str(r.get("data_source_provenance", "") or "").strip()
                        if not prov.startswith(("aaa_daily_csv:", "aaa_state_csv:")):
                            continue
                        parts = prov.split(":")
                        if len(parts) < 3:
                            continue
                        prefix = parts[0].strip()
                        geo_token = parts[1].strip()
                        obs_d = str(parts[-1]).strip()[:10]
                        tgt_d = str(r.get("forecast_target_date", "") or "").strip()[:10]

                        # Strict geography token verification
                        if prefix == "aaa_daily_csv":
                            if geo_token.lower() != str(region).lower():
                                continue
                        elif prefix == "aaa_state_csv":
                            state_match = bool(state_code and geo_token.upper() == state_code)
                            region_match = geo_token.lower() == str(region).lower()
                            if not (state_match or region_match):
                                continue
                        else:
                            continue

                        # Only accept exact-date observations (reject lookback-filled copies)
                        if obs_d != tgt_d or not (min_str <= obs_d <= max_str):
                            continue
                        obs_ts = _parse_normalized_timestamp_date(obs_d)
                        if obs_ts is None:
                            continue

                        # Strict actual_generation_timestamp UTC availability check (preserving intraday precision)
                        raw_gen_ts = r.get("actual_generation_timestamp") if has_gen_ts_col else None
                        raw_gen_str = str(raw_gen_ts).strip() if raw_gen_ts is not None else ""
                        if raw_gen_str and raw_gen_str.lower() not in ("nan", "nat", "none"):
                            gen_ts = _parse_utc_timestamp(raw_gen_str, date_only_end_of_day=False)
                            if gen_ts is None or gen_ts < obs_ts:
                                continue
                            if cutoff_dt is not None and gen_ts > cutoff_dt:
                                continue
                            pub_ts = gen_ts
                        else:
                            pub_ts = obs_ts + pd.Timedelta(days=1)

                        p_val = r.get("actual_5d_price")
                        if _is_plausible_fuel_price(p_val) and obs_d not in aaa_obs:
                            aaa_obs[obs_d] = round(float(p_val), 4)
                            aaa_pub_dates[obs_d] = pub_ts.strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception as exc:
            logger.debug(f"Offline AAA observed retail lookup notice for {region}: {exc}")

    if aaa_obs:
        return aaa_obs, aaa_pub_dates, "aaa_daily_observed"

    # 2. Check genuine geography-matched EIA weekly survey observations (strictly no static/national/PADD-for-isolated/broader-FRED/snapshot fallbacks)
    series_info = REGION_TO_EIA_SERIES.get(region)
    if not series_info:
        return {}, {}, "none"
    is_national = region in ("National", "National_ULSD", "National_Diesel")
    eval_configs = series_info[:1] if region in ISOLATED_BASIS_REGIONS else series_info
    is_testing_env = bool(os.environ.get("TESTING") or os.environ.get("PYTEST_CURRENT_TEST"))
    allow_eia_fetch = (feed is not None) or (not is_testing_env) or (os.environ.get("TEST_EIA_FORCE") == "1")
    if not allow_eia_fetch:
        return {}, {}, "none"

    active_feed = feed if feed is not None else EIARetailFeed()
    for sid, _ in eval_configs:
        if not is_national and _is_national_series_id(sid):
            continue
        raw_hist = active_feed.fetch_series_history(sid)
        if not raw_hist or not isinstance(raw_hist, dict):
            continue
        s_meta = _get_feed_series_meta(active_feed, sid, region=region)
        actual_sid = str(s_meta.get("actual_series_id") or "").strip()
        allowed_sids = _allowed_actual_series_ids(sid, region=region)
        if (
            not actual_sid
            or actual_sid.upper() not in allowed_sids
            or _is_broader_geography_series(
                sid,
                actual_sid,
                bool(s_meta.get("is_broader_geography_fallback")),
            )
            or bool(s_meta.get("is_snapshot_fallback"))
            or bool(s_meta.get("is_unverified_legacy_cache"))
        ):
            continue
        if not is_national and _is_national_series_id(actual_sid):
            continue
        obs_avail_map = s_meta.get("obs_availability_dates")
        if not isinstance(obs_avail_map, dict):
            obs_avail_map = {}
        # Multi-revision cube (Issue #902): each survey date resolves to its latest revision
        # published `<= cutoff_dt`, so later revisions never leak into, or drop dates from,
        # earlier cutoffs.
        revisions = _get_feed_series_revisions(
            active_feed, sid, raw_hist, {"obs_availability_dates": obs_avail_map}
        )
        obs: Dict[str, float] = {}
        pub_dates: Dict[str, str] = {}
        for d_k, revs in revisions.items():
            res = resolve_retail_revision_as_of(d_k, revs, cutoff_dt, causal=False)
            if res is None or not _is_plausible_fuel_price(res[0]):
                continue
            obs[d_k] = round(float(res[0]), 4)
            pub_dates[d_k] = res[1].strftime("%Y-%m-%dT%H:%M:%SZ")
        if obs:
            return obs, pub_dates, f"eia_weekly_observed:{sid}"

    return {}, {}, "none"


def get_observed_regional_retail_observations(
    region: str,
    dates: Union[pd.Series, pd.DatetimeIndex, List[Any]],
    feed: Optional[EIARetailFeed] = None,
    include_cached_aaa: bool = True,
    history_df: Optional[pd.DataFrame] = None,
    as_of_cutoff: Optional[Union[str, date, datetime, pd.Timestamp]] = None,
) -> Tuple[Dict[str, float], str]:
    """
    Backwards-compatible wrapper returning `(obs_dict, source_label)` from
    `get_observed_regional_retail_observations_with_metadata()`.
    """
    obs_dict, _, source_label = get_observed_regional_retail_observations_with_metadata(
        region=region,
        dates=dates,
        feed=feed,
        include_cached_aaa=include_cached_aaa,
        history_df=history_df,
        as_of_cutoff=as_of_cutoff,
    )
    return obs_dict, source_label


# Minimum number of distinct published observations (inside the eligibility window) a candidate
# retail series needs before it can be selected for an origin (Issues #900, #903).
RETAIL_SERIES_MIN_PUBLISHED_OBS = 2
# Candidate observations dated earlier than `min(origin dates) - buffer` never count toward
# eligibility, so stale/discontinued histories are skipped (Issue #781).
RETAIL_SERIES_ELIGIBILITY_WINDOW_BUFFER_DAYS = 14
RETAIL_SERIES_SELECTION_POLICY = "per_origin_causal_publication_coverage"
SERIES_ELIGIBILITY_MIN_PUBLISHED = "min_published_observations"
SERIES_ELIGIBILITY_SINGLE_PUBLISHED = "single_published_observation"
SERIES_ELIGIBILITY_UNPUBLISHED = "no_published_observations"
SERIES_ELIGIBILITY_UNPARSEABLE_ORIGIN = "unparseable_origin"


def _format_origin_cutoff(ts: pd.Timestamp) -> str:
    """Serializes a tz-naive UTC origin cutoff with microsecond precision (end-of-day safe)."""
    return pd.Timestamp(ts).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _candidate_publication_availability(
    candidate_hist: Dict[str, float],
    obs_avail_map: Dict[str, Any],
    revisions: Optional[RetailRevisions] = None,
) -> List[Tuple[pd.Timestamp, pd.Timestamp]]:
    """
    Returns `(obs_date, causal_availability_ts)` pairs for every candidate observation with a
    resolvable intraday-safe availability timestamp, sorted by availability (Issue #903).
    Observations with malformed explicit availability fail closed (excluded). Revised observations
    count from their FIRST revision's availability (Issue #902), so appending a later revision never
    delays eligibility at earlier origins.
    """
    pairs: List[Tuple[pd.Timestamp, pd.Timestamp]] = []
    for d_k in candidate_hist.keys():
        obs_dt = _parse_normalized_timestamp_date(d_k)
        if obs_dt is None:
            continue
        revs = revisions.get(d_k) if isinstance(revisions, dict) else None
        if revs and len(revs) > 1:
            first_avail = _retail_revision_first_availability(d_k, revs)
            if first_avail is None:
                continue
            pairs.append((obs_dt, first_avail))
            continue
        causal = resolve_eia_obs_causal_availability(obs_dt, d_k, obs_avail_map)
        if causal is None:
            continue
        pairs.append((obs_dt, causal[0]))
    pairs.sort(key=lambda p: (p[1], p[0]))
    return pairs


def _classify_retail_series_selection(
    region: str,
    selected_sid: str,
    primary_sid: str,
    selected_meta: Dict[str, Any],
    has_history: bool,
) -> Dict[str, Any]:
    """
    Classifies one selected retail series into explicit geographic/proxy provenance flags and a
    `retail_source` label (Issue #900). Applied per selected series so every per-origin regime
    carries its own provenance (Issue #903).
    """
    is_national = region in _NATIONAL_REGION_KEYS
    actual_sid = str(selected_meta.get("actual_series_id") or "").strip()
    is_static_fallback = not has_history
    is_isolated_padd_fallback = (region in ISOLATED_BASIS_REGIONS) and (selected_sid != primary_sid)
    is_national_for_local = (not is_national) and (
        _is_national_series_id(selected_sid) or _is_national_series_id(actual_sid)
    )
    is_broader_geo_fallback = _is_broader_geography_series(
        selected_sid,
        actual_sid,
        bool(selected_meta.get("is_broader_geography_fallback", False)),
    )
    is_snapshot_fallback = bool(selected_meta.get("is_snapshot_fallback", False))
    allowed_actual_sids = _allowed_actual_series_ids(
        selected_sid,
        region=region if region in REGION_TO_EIA_SERIES else None,
    )
    is_disallowed_actual_sid = has_history and (
        not is_isolated_padd_fallback
        and not is_national_for_local
        and not is_broader_geo_fallback
        and not is_snapshot_fallback
        and (not actual_sid or actual_sid.upper() not in allowed_actual_sids)
    )
    is_unverified_legacy_cache = (
        bool(selected_meta.get("is_unverified_legacy_cache", False))
        or (has_history and not actual_sid)
        or is_disallowed_actual_sid
    )
    is_proxy_or_fallback = bool(
        is_static_fallback
        or is_isolated_padd_fallback
        or is_national_for_local
        or is_broader_geo_fallback
        or is_snapshot_fallback
        or is_unverified_legacy_cache
    )

    if is_static_fallback:
        retail_source = "static_fallback"
    elif is_isolated_padd_fallback:
        retail_source = "isolated_padd_fallback"
    elif is_national_for_local:
        retail_source = "national_fallback"
    elif is_broader_geo_fallback:
        retail_source = "fred_broader_geography_fallback"
    elif is_snapshot_fallback:
        retail_source = "eia_snapshot_fallback"
    elif is_unverified_legacy_cache:
        retail_source = "legacy_lookup_cache_unverified"
    else:
        retail_source = "eia_weekly_filled"

    return {
        "retail_source": retail_source,
        "actual_source": str(selected_meta.get("actual_source", "unknown")),
        "actual_series_id": actual_sid,
        "is_broader_geography_fallback": bool(is_broader_geo_fallback),
        "is_snapshot_fallback": bool(is_snapshot_fallback),
        "is_unverified_legacy_cache": bool(is_unverified_legacy_cache),
        "is_proxy_or_fallback": is_proxy_or_fallback,
    }


def _retail_series_observation_provenance(
    selected_meta: Dict[str, Any],
    history_dict: Dict[str, float],
    is_proxy_or_fallback: bool,
    revisions: Optional[RetailRevisions] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Builds the raw genuine observation provenance maps (`raw_observed_prices`,
    `raw_observed_pub_dates`, `raw_observed_published_at`, `raw_observed_pub_precision`) for one
    selected series (Issues #900, #904). Proxy/fallback series record no observations.

    Flat maps carry each observation's latest revision with that revision's availability (leak-free).
    `raw_observed_revisions` additionally lists, for every observation with more than one revision,
    `[[causal_published_at, value], ...]` in availability order so causal joins resolve each origin
    to the revision available at that origin (Issue #902).
    """
    raw_obs_prices: Dict[str, float] = {}
    obs_pub_dates: Dict[str, str] = {}
    obs_causal_published_at: Dict[str, str] = {}
    obs_pub_precision: Dict[str, str] = {}
    obs_revisions: Dict[str, List[List[Any]]] = {}
    if not is_proxy_or_fallback and history_dict:
        obs_avail_map = selected_meta.get("obs_availability_dates")
        if not isinstance(obs_avail_map, dict):
            obs_avail_map = {}
        for d_k, p_v in history_dict.items():
            obs_ts = _parse_normalized_timestamp_date(d_k)
            if obs_ts is None:
                continue
            pub_ts = _resolve_eia_obs_publication_timestamp(obs_ts, d_k, obs_avail_map)
            if pub_ts is None:
                # Fail closed: drop observation with malformed explicit availability timestamp
                continue
            raw_obs_prices[d_k] = p_v
            obs_pub_dates[d_k] = pub_ts.strftime("%Y-%m-%dT%H:%M:%SZ")
            # Intraday-safe causal availability distinguishing verified release timestamps
            # from date-only schedule fallbacks (Issue #904)
            causal_avail = resolve_eia_obs_causal_availability(obs_ts, d_k, obs_avail_map)
            if causal_avail is not None:
                obs_causal_published_at[d_k] = causal_avail[0].strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                obs_pub_precision[d_k] = causal_avail[1]
            revs = revisions.get(d_k) if isinstance(revisions, dict) else None
            if revs and len(revs) > 1:
                rev_rows: List[List[Any]] = []
                for raw_pub, rev_val in revs:
                    rev_avail = _retail_revision_availability(obs_ts, d_k, raw_pub, causal=True)
                    if rev_avail is None or not _is_plausible_fuel_price(rev_val):
                        rev_rows = []
                        break
                    rev_rows.append([rev_avail.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), float(rev_val)])
                if rev_rows:
                    obs_revisions[d_k] = rev_rows
    return {
        "raw_observed_prices": raw_obs_prices,
        "raw_observed_pub_dates": obs_pub_dates,
        "raw_observed_published_at": obs_causal_published_at,
        "raw_observed_pub_precision": obs_pub_precision,
        "raw_observed_revisions": obs_revisions,
    }


def get_regional_retail_history(
    region: str,
    dates: Union[pd.Series, pd.DatetimeIndex, List[Any]],
    live_price: Optional[float] = None,
    feed: Optional[EIARetailFeed] = None
) -> pd.Series:
    """
    Constructs an authentic regional retail price history series aligned to target dates.
    Uses EIA/FRED official regional survey series (Issues #607, #608).
    Optionally level-anchors to live pump price while strictly preserving genuine historical variance.
    Records explicit observation provenance metadata on `result.attrs["retail_history_meta"]` so
    OOS retail validation gates never score static fallback constants, backward-filled prefixes,
    forward-filled plateaus, broader-geography FRED fallbacks, collection-date snapshots, or
    PADD proxies on isolated-basis markets as realized outcomes (Issue #900).
    Provenance also carries intraday-safe per-observation availability
    (`raw_observed_published_at`) and its precision (`raw_observed_pub_precision`: verified
    intraday release timestamp vs. end-of-day date-only schedule fallback) for strict causal
    joins against intraday market bars (Issue #904).

    Causal per-origin series selection (Issue #903): the candidate series (metro -> state ->
    PADD -> national order from `REGION_TO_EIA_SERIES`) used for each origin row `t` depends
    strictly on observations published `<= t`. A candidate becomes eligible at the causal
    availability timestamp of its `RETAIL_SERIES_MIN_PUBLISHED_OBS`-th observation dated inside
    `[min(dates) - 14d, ...)`; each origin uses the highest-priority eligible candidate (else the
    highest-priority candidate with one published observation, else the legacy first non-empty
    candidate, flagged `no_published_observations`). A later publication on a higher-priority
    series therefore only switches origins at or after that publication and never rewrites
    earlier rows. Consecutive origins on the same series form `series_regimes`, each with its own
    geographic provenance flags; `series_observations` holds the raw genuine observations per
    selected series, and `series_handoffs` lists every series transition. Top-level
    `selected_series_id` / flags / `raw_observed_*` keys describe the latest origin's series
    (unchanged single-series contract when no handoff occurs).
    """
    if feed is None:
        feed = EIARetailFeed()

    series_info = REGION_TO_EIA_SERIES.get(region)
    candidate_sids = [sid for sid, _ in series_info] if series_info else ["GASREGW"]
    primary_sid = candidate_sids[0]
    meta_region = region if region in REGION_TO_EIA_SERIES else None

    origin_cutoffs: List[Optional[pd.Timestamp]] = [
        _parse_utc_timestamp(d, date_only_end_of_day=True) for d in dates
    ]
    valid_origin_cutoffs = [ts for ts in origin_cutoffs if ts is not None]
    min_origin_cutoff: Optional[pd.Timestamp] = min(valid_origin_cutoffs) if valid_origin_cutoffs else None

    dt_index_raw = pd.to_datetime(dates)
    if getattr(dt_index_raw, "tz", None) is not None:
        dt_index = dt_index_raw.tz_convert("UTC").tz_localize(None)
    elif isinstance(dt_index_raw, pd.Series) and getattr(dt_index_raw.dt, "tz", None) is not None:
        dt_index = dt_index_raw.dt.tz_convert("UTC").dt.tz_localize(None)
    else:
        dt_index = dt_index_raw
    min_dt = dt_index.min() if len(dt_index) > 0 else None
    window_start: Optional[pd.Timestamp] = None
    if min_origin_cutoff is not None and min_dt is not None and pd.notna(min_dt):
        window_start = pd.Timestamp(min_dt).normalize() - pd.Timedelta(
            days=RETAIL_SERIES_ELIGIBILITY_WINDOW_BUFFER_DAYS
        )

    # 1. Gather candidates in priority order with value-independent, publication-aware eligibility
    #    timestamps. Stop fetching once a candidate is eligible at the earliest origin: eligibility
    #    is monotone in time, so lower-priority candidates can then never be selected.
    candidates: List[Dict[str, Any]] = []
    legacy_cand: Optional[Dict[str, Any]] = None
    for sid in candidate_sids:
        raw_hist = feed.fetch_series_history(sid)
        if not raw_hist:
            continue
        cand_meta = _get_feed_series_meta(feed, sid, region=meta_region)
        candidate_hist = {
            str(k)[:10]: float(v)
            for k, v in raw_hist.items()
            if _is_plausible_fuel_price(v)
        }
        if not candidate_hist:
            continue
        cand_obs_avail_map = cand_meta.get("obs_availability_dates")
        if not isinstance(cand_obs_avail_map, dict):
            cand_obs_avail_map = {}
        cand_revisions = {
            d_k: revs
            for d_k, revs in _get_feed_series_revisions(
                feed, sid, raw_hist, {"obs_availability_dates": cand_obs_avail_map}
            ).items()
            if d_k in candidate_hist
        }
        avail_pairs = _candidate_publication_availability(candidate_hist, cand_obs_avail_map, cand_revisions)
        windowed_avail = [
            a_ts for obs_dt, a_ts in avail_pairs if window_start is None or obs_dt >= window_start
        ]
        min_n = RETAIL_SERIES_MIN_PUBLISHED_OBS
        cand = {
            "sid": sid,
            "hist": candidate_hist,
            "meta": cand_meta,
            "revisions": cand_revisions,
            "first_published_at": windowed_avail[0] if windowed_avail else None,
            "eligible_at": windowed_avail[min_n - 1] if len(windowed_avail) >= min_n else None,
        }
        candidates.append(cand)
        # Legacy (no parseable origins) selection: unwindowed value-independent coverage.
        if legacy_cand is None and len(avail_pairs) >= min_n:
            legacy_cand = cand
        if (
            min_origin_cutoff is not None
            and cand["eligible_at"] is not None
            and cand["eligible_at"] <= min_origin_cutoff
        ):
            break
    if legacy_cand is None and candidates:
        legacy_cand = candidates[0]

    def _select_for_origin(tau: Optional[pd.Timestamp]) -> Tuple[Optional[Dict[str, Any]], str]:
        if not candidates:
            return None, SERIES_ELIGIBILITY_UNPUBLISHED
        if tau is None:
            return legacy_cand, SERIES_ELIGIBILITY_UNPARSEABLE_ORIGIN
        for c in candidates:
            if c["eligible_at"] is not None and c["eligible_at"] <= tau:
                return c, SERIES_ELIGIBILITY_MIN_PUBLISHED
        for c in candidates:
            if c["first_published_at"] is not None and c["first_published_at"] <= tau:
                return c, SERIES_ELIGIBILITY_SINGLE_PUBLISHED
        return candidates[0], SERIES_ELIGIBILITY_UNPUBLISHED

    selections = [_select_for_origin(tau) for tau in origin_cutoffs]

    # 2. Per-row filled values drawn strictly from each origin's own selected series.
    n_rows = len(origin_cutoffs)
    aligned_vals: List[float] = [FALLBACK_RETAIL_PRICES.get(primary_sid, 3.40)] * n_rows
    rows_by_sid: Dict[str, List[int]] = {}
    cand_by_sid: Dict[str, Dict[str, Any]] = {}
    for i, (c, _) in enumerate(selections):
        if c is not None:
            rows_by_sid.setdefault(c["sid"], []).append(i)
            cand_by_sid[c["sid"]] = c
    for sid, row_ids in rows_by_sid.items():
        c = cand_by_sid[sid]
        eia_series = pd.Series(c["hist"], name="retail_price", dtype=float)
        eia_series.index = pd.to_datetime(eia_series.index)
        eia_series = eia_series.sort_index()
        # Union index with target dates to properly forward-fill weekly survey to daily business dates
        combined_index = eia_series.index.union(dt_index).sort_values()
        sid_aligned = eia_series.reindex(combined_index).ffill().bfill().reindex(dt_index)
        sid_fallback = FALLBACK_RETAIL_PRICES.get(sid, FALLBACK_RETAIL_PRICES.get(primary_sid, 3.40))
        sid_values = sid_aligned.fillna(sid_fallback).tolist()
        # Revised surveys (Issue #902): each row uses the revision available at its own origin, or
        # the survey's first publication when none was available yet, so appending a revision
        # (d, t2, v2) never changes rows whose origin precedes t2.
        multi_revs = {d_k: revs for d_k, revs in c.get("revisions", {}).items() if len(revs) > 1}
        if multi_revs:
            src_dates = pd.Series(eia_series.index, index=eia_series.index)
            src_aligned = src_dates.reindex(combined_index).ffill().bfill().reindex(dt_index).tolist()
            for i in row_ids:
                src_ts = src_aligned[i]
                if src_ts is None or pd.isna(src_ts):
                    continue
                d_key = pd.Timestamp(src_ts).strftime("%Y-%m-%d")
                revs = multi_revs.get(d_key)
                if not revs:
                    continue
                res = (
                    resolve_retail_revision_as_of(d_key, revs, origin_cutoffs[i], causal=True)
                    if origin_cutoffs[i] is not None
                    else None
                )
                sid_values[i] = float(res[0]) if res is not None else float(revs[0][1])
        for i in row_ids:
            aligned_vals[i] = float(sid_values[i])

    # If live_price provided, level-anchor to live pump price while preserving historical variance
    offset = 0.0
    if live_price is not None and n_rows > 0 and pd.notna(live_price):
        offset = float(live_price) - float(aligned_vals[-1])
        aligned_vals = [v + offset for v in aligned_vals]

    # 3. Chronological series regimes (maximal runs of origins sharing one selected series).
    chrono_rows = sorted(
        (i for i in range(n_rows) if origin_cutoffs[i] is not None),
        key=lambda i: origin_cutoffs[i],
    )
    regimes: List[Dict[str, Any]] = []
    for i in chrono_rows:
        c, eligibility = selections[i]
        sid = c["sid"] if c is not None else primary_sid
        tau_iso = _format_origin_cutoff(origin_cutoffs[i])
        if regimes and regimes[-1]["series_id"] == sid:
            regimes[-1]["end_origin"] = tau_iso
            regimes[-1]["n_origins"] += 1
            continue
        regimes.append({
            "regime_index": len(regimes),
            "series_id": str(sid),
            "start_origin": tau_iso,
            "end_origin": tau_iso,
            "n_origins": 1,
            "eligibility_at_start": eligibility,
            "handoff_from_series_id": regimes[-1]["series_id"] if regimes else None,
        })

    final_cand: Optional[Dict[str, Any]] = selections[chrono_rows[-1]][0] if chrono_rows else legacy_cand

    series_classes: Dict[str, Dict[str, Any]] = {}
    series_observations: Dict[str, Dict[str, Any]] = {}

    def _describe_series(c: Optional[Dict[str, Any]]) -> Tuple[str, Dict[str, Any]]:
        sid = c["sid"] if c is not None else primary_sid
        if sid not in series_classes:
            s_meta = c["meta"] if c is not None else EIARetailFeed._default_series_meta(primary_sid, actual_source="none")
            s_hist = c["hist"] if c is not None else {}
            s_revs = c.get("revisions") if c is not None else None
            cls = _classify_retail_series_selection(region, sid, primary_sid, s_meta, bool(s_hist))
            series_classes[sid] = cls
            series_observations[sid] = {
                "series_id": str(sid),
                **cls,
                **_retail_series_observation_provenance(s_meta, s_hist, cls["is_proxy_or_fallback"], s_revs),
            }
        return sid, series_classes[sid]

    for regime in regimes:
        _, cls = _describe_series(cand_by_sid.get(regime["series_id"]))
        regime.update({
            "retail_source": cls["retail_source"],
            "actual_series_id": cls["actual_series_id"],
            "actual_source": cls["actual_source"],
            "is_broader_geography_fallback": cls["is_broader_geography_fallback"],
            "is_snapshot_fallback": cls["is_snapshot_fallback"],
            "is_unverified_legacy_cache": cls["is_unverified_legacy_cache"],
            "is_proxy_or_fallback": cls["is_proxy_or_fallback"],
        })
    selected_sid, final_cls = _describe_series(final_cand)
    final_obs = series_observations[selected_sid]

    series_handoffs = [
        {
            "origin": r["start_origin"],
            "regime_index": r["regime_index"],
            "from_series_id": r["handoff_from_series_id"],
            "to_series_id": r["series_id"],
        }
        for r in regimes
        if r["handoff_from_series_id"] is not None
    ]

    prov_meta: Dict[str, Any] = {
        "region": str(region),
        "retail_source": final_cls["retail_source"],
        "selected_series_id": str(selected_sid),
        "primary_series_id": str(primary_sid),
        "actual_source": final_cls["actual_source"],
        "actual_series_id": final_cls["actual_series_id"],
        "is_broader_geography_fallback": final_cls["is_broader_geography_fallback"],
        "is_snapshot_fallback": final_cls["is_snapshot_fallback"],
        "is_unverified_legacy_cache": final_cls["is_unverified_legacy_cache"],
        "is_proxy_or_fallback": final_cls["is_proxy_or_fallback"],
        "live_price_offset": float(offset),
        "raw_observed_prices": dict(final_obs["raw_observed_prices"]),
        "raw_observed_pub_dates": dict(final_obs["raw_observed_pub_dates"]),
        "raw_observed_published_at": dict(final_obs["raw_observed_published_at"]),
        "raw_observed_pub_precision": dict(final_obs["raw_observed_pub_precision"]),
        "raw_observed_revisions": {
            d_k: [list(r) for r in revs] for d_k, revs in final_obs["raw_observed_revisions"].items()
        },
        "selection_policy": RETAIL_SERIES_SELECTION_POLICY,
        "min_published_observations": RETAIL_SERIES_MIN_PUBLISHED_OBS,
        "eligibility_window_start": window_start.strftime("%Y-%m-%d") if window_start is not None else None,
        "series_regimes": regimes,
        "series_observations": series_observations,
        "series_handoffs": series_handoffs,
        "has_series_handoff": bool(series_handoffs),
    }

    orig_index = dates.index if isinstance(dates, pd.Series) else None
    result = pd.Series(aligned_vals, index=orig_index, dtype=float)
    result.attrs["retail_history_meta"] = prov_meta

    return result
