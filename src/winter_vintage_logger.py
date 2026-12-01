"""
Winter Weather & Holiday Travel Bitemporal Vintage Logger (src/winter_vintage_logger.py)

Captures daily point-in-time (PIT) vintages for:
1. NOAA NWS winter alerts separated into:
   - supply_hub_freeze_alerts (refinery/production freeze-off risk)
   - local_winter_storm_demand_alerts (blizzard/ice storm retail demand suppression)
2. TSA daily checkpoint traveler throughput (zero-cost high-frequency holiday travel proxy).

Strictly enforces:
- TESTING=1 network suppression (no live sockets in test mode).
- Genuine observations only (never fabricates synthetic fallback values).
- Atomic locked JSON writes via src/storage_io.py.
- Bitemporal (observation_date, as_of) filtering for PIT-safe backtesting.
"""

from datetime import datetime, timezone
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional
import urllib.request

from src.lookup_cache import global_cache
from src.storage_io import atomic_write_json, file_lock

logger = logging.getLogger(__name__)

WINTER_WEATHER_VINTAGE_FILE = "data/winter_weather_vintages.json"
TSA_TRAVEL_VINTAGE_FILE = "data/tsa_travel_vintages.json"
TSA_VOLUMES_URL = "https://www.tsa.gov/travel/passenger-volumes"

SUPPLY_HUB_STATES = {"TX", "LA", "OK", "IL", "IN", "OH", "CO", "DE", "PA", "NJ", "CA"}

FREEZE_ALERT_KEYWORDS = (
    "hard freeze",
    "freeze warning",
    "extreme cold",
    "wind chill warning",
    "cold weather advisory",
)

WINTER_STORM_DEMAND_KEYWORDS = (
    "blizzard warning",
    "winter storm warning",
    "ice storm warning",
    "winter weather advisory",
    "lake effect snow",
)


def classify_winter_noaa_alerts(alerts: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Separates NOAA NWS alerts into supply-hub freeze-off risk vs. local
    winter-storm demand-destruction alerts so downstream models do not
    conflate refinery supply shocks with retail driving suppression.
    """
    supply_hub_freeze: List[Dict[str, Any]] = []
    local_storm_demand: List[Dict[str, Any]] = []

    for alert in alerts or []:
        event_text = f"{alert.get('event', '')} {alert.get('headline', '')}".lower()
        area = str(alert.get("area", "")).strip().upper()
        state_code = area[:2] if len(area) >= 2 else area

        is_freeze = any(kw in event_text for kw in FREEZE_ALERT_KEYWORDS)
        is_storm = any(kw in event_text for kw in WINTER_STORM_DEMAND_KEYWORDS)

        if is_freeze and state_code in SUPPLY_HUB_STATES:
            supply_hub_freeze.append(alert)
        if is_storm:
            local_storm_demand.append(alert)

    return {
        "supply_hub_freeze_alert_count": len(supply_hub_freeze),
        "local_winter_storm_alert_count": len(local_storm_demand),
        "supply_hub_freeze_areas": sorted({str(a.get("area", "")).upper() for a in supply_hub_freeze if a.get("area")}),
        "local_winter_storm_areas": sorted({str(a.get("area", "")).upper() for a in local_storm_demand if a.get("area")}),
    }


def parse_tsa_throughput_html(html: str) -> List[Dict[str, Any]]:
    """
    Parses daily checkpoint traveler throughput rows from TSA passenger volumes HTML.
    Returns rows with observation_date (YYYY-MM-DD), traveler_throughput,
    prior_year_throughput (if present), and yoy_pct_change.
    """
    rows: List[Dict[str, Any]] = []
    if not html:
        return rows

    # Match table rows containing MM/DD/YYYY and one or more comma-formatted integers
    tr_blocks = re.findall(r"<tr[^>]*>(.*?)</tr>", html, flags=re.IGNORECASE | re.DOTALL)
    for tr in tr_blocks:
        cells = re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.IGNORECASE | re.DOTALL)
        if len(cells) < 2:
            continue
        cleaned = [re.sub(r"<[^>]+>", "", c).strip() for c in cells]
        date_match = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", cleaned[0])
        if not date_match:
            continue
        month, day, year = int(date_match.group(1)), int(date_match.group(2)), int(date_match.group(3))
        obs_date = f"{year:04d}-{month:02d}-{day:02d}"

        curr_digits = re.sub(r"[^\d]", "", cleaned[1])
        if not curr_digits:
            continue
        curr_val = int(curr_digits)

        prior_val: Optional[int] = None
        yoy_pct: Optional[float] = None
        if len(cleaned) >= 3:
            prior_digits = re.sub(r"[^\d]", "", cleaned[2])
            if prior_digits:
                prior_val = int(prior_digits)
                if prior_val > 0:
                    yoy_pct = round(((curr_val - prior_val) / prior_val) * 100.0, 3)

        rows.append({
            "observation_date": obs_date,
            "traveler_throughput": curr_val,
            "prior_year_throughput": prior_val,
            "yoy_pct_change": yoy_pct,
        })

    return rows


def fetch_tsa_daily_throughput(timeout: int = 8) -> Dict[str, Any]:
    """
    Fetches genuine daily TSA checkpoint throughput (zero-cost public HTML).
    Returns honest unavailable status under TESTING=1 or network failure;
    never manufactures synthetic observations.
    """
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if os.environ.get("TESTING") == "1":
        return {
            "status": "suppressed_testing",
            "as_of": now_iso,
            "source": TSA_VOLUMES_URL,
            "is_genuine_observation": False,
            "records": [],
        }

    cache_key = f"tsa_throughput:{now_iso[:10]}"
    cached = global_cache.get(cache_key)
    if cached:
        return cached

    try:
        req = urllib.request.Request(
            TSA_VOLUMES_URL,
            headers={"User-Agent": "MidgleyGasPriceForecaster/1.0"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                html = resp.read().decode("utf-8", errors="ignore")
                records = parse_tsa_throughput_html(html)
                payload = {
                    "status": "ok" if records else "empty_parse",
                    "as_of": now_iso,
                    "source": TSA_VOLUMES_URL,
                    "is_genuine_observation": bool(records),
                    "records": records,
                }
                if records:
                    global_cache.set(cache_key, payload, ttl_seconds=21600)
                return payload
    except Exception as e:
        logger.debug(f"TSA throughput fetch notice: {e}")

    return {
        "status": "unavailable",
        "as_of": now_iso,
        "source": TSA_VOLUMES_URL,
        "is_genuine_observation": False,
        "records": [],
    }


def save_bitemporal_vintage_record(record: Dict[str, Any], filepath: str) -> None:
    """
    Appends or idempotently deduplicates a bitemporal vintage record by
    (observation_date, as_of) using a file lock and atomic JSON write.
    """
    os.makedirs(os.path.dirname(os.path.abspath(filepath)), exist_ok=True)
    with file_lock(filepath):
        existing: List[Dict[str, Any]] = []
        if os.path.exists(filepath):
            try:
                with open(filepath, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, list):
                        existing = loaded
            except Exception:
                existing = []

        obs_key = (record.get("observation_date"), record.get("as_of"))
        if not any((r.get("observation_date"), r.get("as_of")) == obs_key for r in existing):
            existing.append(record)
            atomic_write_json(filepath, existing)


def get_vintages_as_of(as_of_cutoff: str, filepath: str) -> List[Dict[str, Any]]:
    """
    Returns all genuine vintage records with as_of <= as_of_cutoff, keeping the
    latest available revision per observation_date (strictly PIT-safe).
    """
    if not os.path.exists(filepath):
        return []
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            records = json.load(f)
    except Exception:
        return []

    if not isinstance(records, list):
        return []

    latest_by_obs: Dict[str, Dict[str, Any]] = {}
    for rec in records:
        if not rec.get("is_genuine_observation", True):
            continue
        rec_as_of = str(rec.get("as_of", ""))
        obs_date = str(rec.get("observation_date", ""))
        if not obs_date or not rec_as_of:
            continue
        if rec_as_of <= as_of_cutoff:
            prev = latest_by_obs.get(obs_date)
            if prev is None or str(prev.get("as_of", "")) < rec_as_of:
                latest_by_obs[obs_date] = rec

    return [latest_by_obs[k] for k in sorted(latest_by_obs.keys())]


def log_daily_winter_vintages(
    zones: Optional[List[str]] = None,
    weather_filepath: str = WINTER_WEATHER_VINTAGE_FILE,
    tsa_filepath: str = TSA_TRAVEL_VINTAGE_FILE,
) -> Dict[str, Any]:
    """
    Collects and persists today's genuine winter weather alert classification
    and TSA daily travel throughput vintages. Suppresses live network calls
    when TESTING=1.
    """
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    today_str = now_iso[:10]

    if os.environ.get("TESTING") == "1":
        return {
            "status": "suppressed_testing",
            "as_of": now_iso,
            "weather_logged": False,
            "tsa_records_logged": 0,
        }

    from src.noaa_weather import fetch_live_noaa_alerts

    target_zones = zones or ["TX", "LA", "OK", "IL", "IN", "OH", "CO", "DE", "PA", "NY", "MA"]
    alerts = fetch_live_noaa_alerts(zones=target_zones)
    classified = classify_winter_noaa_alerts(alerts)
    weather_record = {
        "observation_date": today_str,
        "as_of": now_iso,
        "source": "NOAA NWS Active Alerts (api.weather.gov)",
        "is_genuine_observation": True,
        **classified,
    }
    save_bitemporal_vintage_record(weather_record, weather_filepath)

    tsa_payload = fetch_tsa_daily_throughput()
    tsa_logged = 0
    if tsa_payload.get("is_genuine_observation"):
        for row in tsa_payload.get("records", [])[:14]:
            rec = {
                "observation_date": row["observation_date"],
                "as_of": tsa_payload["as_of"],
                "source": tsa_payload["source"],
                "is_genuine_observation": True,
                "traveler_throughput": row["traveler_throughput"],
                "prior_year_throughput": row["prior_year_throughput"],
                "yoy_pct_change": row["yoy_pct_change"],
            }
            save_bitemporal_vintage_record(rec, tsa_filepath)
            tsa_logged += 1

    return {
        "status": "ok",
        "as_of": now_iso,
        "weather_logged": True,
        "tsa_records_logged": tsa_logged,
    }
