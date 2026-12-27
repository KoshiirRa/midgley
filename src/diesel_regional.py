"""
Ultra-Low Sulfur Diesel (ULSD) Distillate Containment & Counterfactual Shock Module (Issues #41, #880).
Provides distillate crack spread calculations, regional retail illustrative anchors,
explicit unavailable responses for unintegrated live diesel feeds and disabled synthetic
5-day forecasts, and isolated counterfactual distillate shock simulations.
"""

import os
import json
import math
import logging
import pandas as pd
from typing import Dict, Any, Optional
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

DIESEL_VINTAGE_FILE = os.path.join("data", "diesel_vintages.json")


def save_diesel_vintage_record(record: dict, filepath: Optional[str] = None) -> None:
    """Persists a bitemporal point-in-time ULSD / regional diesel price observation (Issue #295)."""
    fp = filepath or DIESEL_VINTAGE_FILE
    if os.environ.get("TESTING") == "1" and os.path.abspath(fp) == os.path.abspath(os.path.join("data", "diesel_vintages.json")) and os.environ.get("TEST_PERSIST_RECORD") != "1":
        return
    try:
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        vintages = []
        if os.path.exists(fp):
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    vintages = json.load(f)
            except Exception:
                vintages = []

        now_str = record.get("as_of", record.get("timestamp", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")))
        day_key = str(now_str)[:10]
        locale = record.get("locale") or record.get("region") or "macro_composite"

        # Deduplicate per locale and day
        vintages = [v for v in vintages if not (v.get("locale") == locale and str(v.get("as_of", ""))[:10] == day_key)]

        entry = {
            "as_of": now_str,
            "valid_date": day_key,
            "locale": locale,
            "price": record.get("price") or record.get("base_retail") or record.get("current_price"),
            "data": record
        }
        vintages.append(entry)
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(vintages, f, indent=2)
    except Exception as e:
        logger.debug(f"Could not persist diesel vintage record: {e}")


def get_diesel_vintages_as_of(as_of_date: str, locale: Optional[str] = None, filepath: str = DIESEL_VINTAGE_FILE) -> list:
    """Retrieves all diesel vintage records available as of a given cutoff date (Issue #295)."""
    if not os.path.exists(filepath):
        return []
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            vintages = json.load(f)
        cutoff = str(as_of_date)[:10]
        matched = [
            v for v in vintages
            if str(v.get("as_of", ""))[:10] <= cutoff and
            (locale is None or v.get("locale") == locale or v.get("locale") == "macro_composite")
        ]
        return sorted(matched, key=lambda x: str(x.get("valid_date", "")))
    except Exception:
        return []


# Federal and State Diesel Excise Tax & Regulatory Baselines ($/gal)
FEDERAL_DIESEL_EXCISE_TAX = 0.244  # Federal diesel tax ($0.244 vs $0.184 gasoline)
CARB_RENEWABLE_DIESEL_OVERHEAD = 1.120  # CA excise (68.9c), Cap-Trade, LCFS & D4 RINs

# Illustrative Wholesale ULSD Anchor ($/gal) — counterfactual simulation fallback only (not live market data)
ILLUSTRATIVE_BASE_ULSD_PRICE = 2.850

# Illustrative Regional Retail Base Anchors ($/gal) — counterfactual simulation fallback only (not live market data)
DIESEL_BASE_ANCHORS = {
    "national": 3.784,
    "tulsa": 3.650,
    "newark": 3.862,
    "cincinnati": 3.790,
    "greenville": 3.710,
    "charlotte": 3.730,
    "oakland": 5.250,
    "port_st_lucie": 3.820,
    "chicago": 3.890,
    "houston": 3.450,
    "los_angeles": 5.190,
    "denver": 3.750,
    "new_york": 4.150,
    "seattle": 4.450,
    "phoenix": 3.750,
    "anchorage": 4.150,
    "honolulu": 5.450,
    "guam": 5.250,
    "san_juan": 3.950,
    "boston": 4.150
}

LOCALE_TO_REGION_MAP = {
    "national": "National",
    "tulsa": "Tulsa_OK",
    "newark": "Newark_DE",
    "cincinnati": "Cincinnati_OH",
    "greenville": "Greenville_NC",
    "charlotte": "Charlotte_NC",
    "oakland": "Oakland_CA",
    "port_st_lucie": "Port_St_Lucie_FL",
    "chicago": "Chicago_IL",
    "houston": "Houston_TX",
    "los_angeles": "Los_Angeles_CA",
    "denver": "Denver_CO",
    "new_york": "New_York_NY",
    "seattle": "Seattle_WA",
    "phoenix": "Phoenix_AZ",
    "anchorage": "Anchorage_AK",
    "honolulu": "Honolulu_HI",
    "guam": "Guam_GU",
    "san_juan": "San_Juan_PR",
    "boston": "Boston_MA"
}


def get_live_or_anchor_diesel_prices(use_live_feed: bool = True) -> Dict[str, float]:
    """
    Dynamically resolves live retail diesel prices across metro calibration hubs.
    Queries multi-grade AAA scraper (fetch_aaa_fuel_prices_all_grades) and falls back
    gracefully to DIESEL_BASE_ANCHORS.
    """
    base_anchors = None
    try:
        from src.benchmark_updater import load_historical_benchmark
        loaded = load_historical_benchmark("diesel")
        if loaded and isinstance(loaded, dict):
            base_anchors = loaded
    except Exception:
        pass

    if base_anchors is None:
        base_anchors = DIESEL_BASE_ANCHORS

    prices = {}
    for locale, base_anchor in base_anchors.items():
        if not use_live_feed:
            prices[locale] = base_anchor
            continue
        try:
            from src.live_fuel_feed import fetch_aaa_fuel_prices_all_grades
            region_key = LOCALE_TO_REGION_MAP.get(locale, "National")
            aaa_grades = fetch_aaa_fuel_prices_all_grades(region_key)
            diesel_p = aaa_grades.get("grades", {}).get("diesel")
            if diesel_p and pd.notna(diesel_p) and float(diesel_p) > 1.50:
                prices[locale] = round(float(diesel_p), 3)
            else:
                prices[locale] = base_anchor
        except Exception as e:
            logger.debug(f"Live diesel resolution notice for {locale}: {e}")
            prices[locale] = base_anchor

    for loc, p in prices.items():
        save_diesel_vintage_record({"locale": loc, "price": p})

    try:
        from src.benchmark_updater import save_historical_benchmark
        save_historical_benchmark("diesel", prices)
    except Exception:
        pass

    return prices

# Counterfactual Distillate Shock Scenarios
DIESEL_SHOCK_SCENARIOS = {
    "colonial_line2_outage": {
        "name": "Colonial Pipeline Line 2 Distillate Outage",
        "description": "Unplanned rupture on Colonial Line 2 (Gulf Coast to East Coast distillate line) halting 850,000 bpd throughput.",
        "shock_delta_gal": 0.285,
        "pct_impact": 7.2
    },
    "northeast_polar_vortex": {
        "name": "Northeast Polar Vortex & Heating Oil Crunch",
        "description": "Sub-zero Arctic freeze across New England and Mid-Atlantic draining heating oil distillate inventories.",
        "shock_delta_gal": 0.340,
        "pct_impact": 8.5
    },
    "midwest_harvest_surge": {
        "name": "Midwest Autumn Harvest Demand Surge",
        "description": "Peak agricultural harvesting across Corn Belt causing localized rack diesel supply bottlenecks.",
        "shock_delta_gal": 0.195,
        "pct_impact": 4.8
    },
    "imo_2020_marine_fuel_spike": {
        "name": "IMO 2020 LSMGO Marine Fuel Rerouting",
        "description": "Maritime low-sulfur gasoil compliance demand surge diverting distillate blendstocks to marine bunkering.",
        "shock_delta_gal": 0.220,
        "pct_impact": 5.5
    },
    "winter_grid_emergency_backup": {
        "name": "Winter Grid Emergency & Backup Diesel Surge",
        "description": "PJM/ERCOT power grid emergency forcing industrial backup diesel generator dispatch.",
        "shock_delta_gal": 0.250,
        "pct_impact": 6.2
    }
}


def compute_distillate_crack_spread(ulsd_price: float, wti_price: float) -> float:
    """
    Computes the ULSD Distillate Crack Spread ($/gal):
    DistillateCrack = ULSD_price - (WTI_price / 42.0)
    """
    return round(float(ulsd_price) - (float(wti_price) / 42.0), 4)


def compute_321_refining_crack_spread(rbob_price: float, ulsd_price: float, wti_price: float) -> float:
    """
    Computes the industry-standard 3-2-1 Refining Crack Margin ($/gal):
    Crack_321 = (2 * RBOB + 1 * ULSD - 3 * (WTI / 42.0)) / 3.0
    """
    wti_gal = float(wti_price) / 42.0
    margin = (2.0 * float(rbob_price) + 1.0 * float(ulsd_price) - 3.0 * wti_gal) / 3.0
    return round(margin, 4)


def compute_distillate_gasoline_ratio(ulsd_price: float, rbob_price: float) -> float:
    """
    Computes the Distillate-to-Gasoline Price Ratio:
    Ratio = ULSD_price / RBOB_price
    """
    if float(rbob_price) <= 0:
        return 1.0
    return round(float(ulsd_price) / float(rbob_price), 4)


def get_live_diesel_prices_unavailable(system: Optional[str] = None) -> Dict[str, Any]:
    """
    Returns an explicit unavailable payload for live diesel endpoints/tools while
    verified live ULSD futures (HO=F) and regional retail diesel feeds remain unintegrated
    (Issue #41 / Issue #880). Contains no hardcoded prices, derived spreads, or observation timestamps.
    """
    payload: Dict[str, Any] = {
        "status": "unavailable",
        "available": False,
        "is_simulation": False,
        "response_generated_at": datetime.now(timezone.utc).isoformat(),
        "observation_timestamp": None,
        "reason": "verified_live_diesel_feed_unavailable",
        "message": (
            "Verified live ULSD futures (HO=F) and regional retail diesel feeds are not yet "
            "integrated (tracked in Issue #41). Hardcoded placeholder prices and derived spreads "
            "have been removed to prevent unverified values from being served as live market data."
        ),
        "tracking_issue": "https://github.com/KoshiirRa/midgley/issues/41",
    }
    if system:
        payload["system"] = system
    return payload


class UltraLowSulfurDieselForecastingAgent:
    """
    Quantitative ULSD Forecasting & Regional Calibration Agent (Issues #41, #880).
    Numeric 5-day forecasts from the synthetic Ridge model are disabled until a diesel
    model validated on the production feature scale is available.
    """
    def __init__(self, alpha: float = 10.0):
        self.alpha = alpha
        self.model = None
        self.is_fitted = False

    def fit_model(self):
        """Disabled: synthetic standard-normal Ridge fitting is not permitted for production inference."""
        self.is_fitted = False
        raise RuntimeError(
            "Synthetic ULSD Ridge model fitting is disabled until a production-validated "
            "diesel model is available (Issue #880)."
        )

    def forecast_ulsd(
        self,
        rbob_price: Optional[float] = None,
        ulsd_price: Optional[float] = None,
        wti_price: Optional[float] = None,
        eia_distillate_draw_mbbl: Optional[float] = None,
        hdd_index: Optional[float] = None,
        live_retail_prices: Optional[Dict[str, float]] = None,
    ) -> Dict[str, Any]:
        """
        Returns an explicit unavailable result without numeric projections.
        Caller-supplied prices do not enable synthetic Ridge inference (Issue #880).
        """
        return {
            "status": "unavailable",
            "available": False,
            "is_simulation": False,
            "response_generated_at": datetime.now(timezone.utc).isoformat(),
            "forecast_horizon_days": 5,
            "wholesale_forecast": None,
            "regional_retail_calibrations": None,
            "reason": "validated_diesel_model_unavailable",
            "message": (
                "5-day ULSD wholesale and regional retail diesel forecasts are disabled until a "
                "diesel forecasting model validated on the production feature scale is available "
                "(Issue #880; live feed integration tracked in Issue #41). Caller-supplied prices "
                "do not enable synthetic Ridge inference."
            ),
            "tracking_issues": [
                "https://github.com/KoshiirRa/midgley/issues/41",
                "https://github.com/KoshiirRa/midgley/issues/880",
            ],
        }

    def save_diesel_vintage_record(self, record: dict, filepath: str = DIESEL_VINTAGE_FILE) -> None:
        """Persists a bitemporal point-in-time diesel observation (Issue #295)."""
        save_diesel_vintage_record(record, filepath=filepath)

    def get_diesel_vintages_as_of(self, as_of_date: str, locale: Optional[str] = None, filepath: str = DIESEL_VINTAGE_FILE) -> list:
        """Retrieves diesel vintage records as of a cutoff date (Issue #295)."""
        return get_diesel_vintages_as_of(as_of_date, locale=locale, filepath=filepath)


def simulate_diesel_shock(
    scenario_key: str,
    base_ulsd_price: Optional[float] = None,
    live_retail_prices: Optional[Dict[str, float]] = None,
    retail_anchors: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """
    Simulates a counterfactual diesel market shock scenario (EXPERIMENTAL_SIMULATION).
    Uses caller-supplied retail anchors when provided and clearly labeled illustrative
    anchors otherwise. Never performs live retail lookups or writes benchmark, vintage,
    or production prediction records (Issue #880).
    """
    if scenario_key not in DIESEL_SHOCK_SCENARIOS:
        scenario_key = "colonial_line2_outage"

    if base_ulsd_price is None:
        base_ulsd_val = ILLUSTRATIVE_BASE_ULSD_PRICE
        wholesale_provenance = "ILLUSTRATIVE_ANCHOR"
    else:
        base_ulsd_val = float(base_ulsd_price)
        if not math.isfinite(base_ulsd_val) or base_ulsd_val <= 0:
            raise ValueError("base_ulsd_price must be a positive finite number.")
        wholesale_provenance = "CALLER_SUPPLIED"

    supplied_retail = retail_anchors if retail_anchors is not None else live_retail_prices
    if supplied_retail is not None:
        if not isinstance(supplied_retail, dict) or len(supplied_retail) == 0:
            raise ValueError("retail_anchors must be a non-empty mapping of locale keys to positive prices.")
        active_retail_anchors: Dict[str, float] = {}
        for locale, price in supplied_retail.items():
            price_val = float(price)
            if not math.isfinite(price_val) or price_val <= 0:
                raise ValueError(f"Retail anchor for locale '{locale}' must be a positive finite number.")
            active_retail_anchors[str(locale)] = round(price_val, 3)
        retail_provenance = "CALLER_SUPPLIED"
    else:
        active_retail_anchors = dict(DIESEL_BASE_ANCHORS)
        retail_provenance = "ILLUSTRATIVE_ANCHOR"

    scenario = DIESEL_SHOCK_SCENARIOS[scenario_key]
    shock_delta = scenario["shock_delta_gal"]
    shocked_wholesale = round(base_ulsd_val + shock_delta, 3)
    pct_impact = round((shock_delta / base_ulsd_val) * 100.0, 2)

    shocked_regional = {}
    for locale, base_retail in active_retail_anchors.items():
        shocked_retail = round(base_retail + shock_delta, 3)
        shocked_regional[locale] = {
            "base_retail": base_retail,
            "shocked_retail": shocked_retail,
            "delta": round(shock_delta, 3),
            "pct_change": pct_impact,
            "baseline_provenance": retail_provenance,
        }

    return {
        "status": "EXPERIMENTAL_SIMULATION",
        "is_simulation": True,
        "is_counterfactual": True,
        "response_generated_at": datetime.now(timezone.utc).isoformat(),
        "provenance": {
            "mode": "COUNTERFACTUAL_SHOCK_SIMULATION",
            "wholesale_baseline": wholesale_provenance,
            "retail_baseline": retail_provenance,
            "uses_live_retail_lookup": False,
            "writes_production_records": False,
        },
        "scenario_key": scenario_key,
        "scenario_name": scenario["name"],
        "description": scenario["description"],
        "base_wholesale": base_ulsd_val,
        "shocked_wholesale": shocked_wholesale,
        "shock_delta_gal": shock_delta,
        "pct_impact": pct_impact,
        "shocked_regional_calibrations": shocked_regional,
    }


DIESEL_REGION_LOG_KEYS = {
    "national": "National_ULSD",
    "tulsa": "Tulsa_ULSD",
    "newark": "Newark_ULSD",
    "cincinnati": "Cincinnati_ULSD",
    "greenville": "Greenville_ULSD",
    "charlotte": "Charlotte_ULSD",
    "oakland": "Oakland_CARB_Diesel",
    "port_st_lucie": "Port_St_Lucie_ULSD",
    "chicago": "Chicago_ULSD",
    "houston": "Houston_ULSD",
    "los_angeles": "Los_Angeles_CARB_Diesel",
    "denver": "Denver_ULSD",
    "new_york": "New_York_ULSD",
    "seattle": "Seattle_ULSD",
    "phoenix": "Phoenix_ULSD",
    "anchorage": "Anchorage_ULSD",
    "honolulu": "Honolulu_ULSD",
    "guam": "Guam_ULSD",
    "san_juan": "San_Juan_ULSD",
    "boston": "Boston_ULSD"
}


def run_daily_diesel_forecast_pipeline(
    model_version: str = "v1.6-Ipatieff-Diesel",
    run_type: str = "SCHEDULED_DAILY",
    rbob_price: Optional[float] = None,
    ulsd_price: Optional[float] = None,
    wti_price: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Daily ULSD multi-regional forecast pipeline entry point.
    Skips numeric projections and production forecast writes while the synthetic Ridge
    model is disabled pending a production-validated diesel model (Issue #880).
    """
    agent = UltraLowSulfurDieselForecastingAgent()
    res = agent.forecast_ulsd(rbob_price=rbob_price, ulsd_price=ulsd_price, wti_price=wti_price)

    return {
        "status": "unavailable",
        "available": False,
        "response_generated_at": datetime.now(timezone.utc).isoformat(),
        "model_version": model_version,
        "run_type": run_type,
        "total_logged": 0,
        "logged_records": {},
        "skipped_production_writes": True,
        "reason": res.get("reason", "validated_diesel_model_unavailable"),
        "message": res.get("message"),
        "forecast": res,
    }
