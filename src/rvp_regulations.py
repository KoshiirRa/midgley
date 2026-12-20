"""
EPA Reid Vapor Pressure (RVP) Regulatory Standards & Seasonal Blend Engine (src/rvp_regulations.py)
Models Title 40 CFR Part 1090 statutory volatility limits, CARB Phase 3 CaRFG regulations,
and jurisdiction-specific seasonal blend transition countdowns across regional metro hubs (Issue #366).
"""

import os
import re
import json
import logging
from datetime import datetime, date, timedelta
from typing import Dict, Any, Optional, List
import pandas as pd
import numpy as np

logger = logging.getLogger(__name__)

_STRICT_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_strict_iso_calendar_date(raw_val: Any) -> Optional[date]:
    """
    Strictly parses an ISO-8601 calendar date string (`YYYY-MM-DD`) into `datetime.date`.
    Rejects non-strings (`int`, `float`, `bool`, `None`), purely numeric strings such as
    `"20261011"`, and invalid calendar dates so pandas never interprets numeric timestamps
    as 1970 Unix epoch nanoseconds (Issue #900).
    """
    if not isinstance(raw_val, str):
        return None
    text = raw_val.strip()
    if not _STRICT_ISO_DATE_RE.match(text):
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None

RVP_RULES_FILE = os.path.join("data", "regulatory_rvp_rules.json")

# Default statutory RVP baselines (Title 40 CFR Part 1090 & CARB)
DEFAULT_RVP_RULES = {
    "rules_version": "2026.1",
    "citation": "EPA Title 40 CFR Part 1090 & CARB Phase 3 CaRFG",
    "default_schedule": {
        "spring_ramp_start": "03-01",
        "refinery_terminal_deadline": "05-01",
        "retail_compliance_start": "06-01",
        "retail_compliance_end": "09-15",
        "winter_transition_start": "09-16"
    },
    "regions": {
        "National": {
            "name": "National Conventional Baseline",
            "program": "Conventional Gasoline (CG)",
            "summer_rvp_psi": 9.0,
            "winter_rvp_psi": 13.5,
            "summer_compliance_premium_per_gal": 0.08,
            "is_rfg": False,
            "is_carb": False
        },
        "Tulsa_OK": {
            "name": "Tulsa Metro & Mid-Continent",
            "program": "EPA Non-Attainment / 7.8 psi Region",
            "summer_rvp_psi": 7.8,
            "winter_rvp_psi": 13.5,
            "summer_compliance_premium_per_gal": 0.14,
            "is_rfg": False,
            "is_carb": False
        },
        "Cincinnati_OH": {
            "name": "Cincinnati Tri-State (OH/KY/IN)",
            "program": "EPA Non-Attainment / Low-RVP Control Area",
            "summer_rvp_psi": 7.8,
            "winter_rvp_psi": 13.5,
            "summer_compliance_premium_per_gal": 0.15,
            "is_rfg": False,
            "is_carb": False
        },
        "Dallas_TX": {
            "name": "Dallas-Fort Worth Metroplex",
            "program": "EPA Non-Attainment Control Area",
            "summer_rvp_psi": 7.8,
            "winter_rvp_psi": 13.5,
            "summer_compliance_premium_per_gal": 0.13,
            "is_rfg": False,
            "is_carb": False
        },
        "Houston_TX": {
            "name": "Houston-Galveston-Brazoria (PADD 3)",
            "program": "EPA Low-RVP Area / Texas Low Emission Diesel",
            "summer_rvp_psi": 7.8,
            "winter_rvp_psi": 13.0,
            "summer_compliance_premium_per_gal": 0.08,
            "is_rfg": False,
            "is_carb": False
        },
        "Newark_NJ": {
            "name": "Newark & NY Harbor (PADD 1B)",
            "program": "EPA Reformulated Gasoline (RFG)",
            "summer_rvp_psi": 7.4,
            "winter_rvp_psi": 12.0,
            "summer_compliance_premium_per_gal": 0.18,
            "is_rfg": True,
            "is_carb": False
        },
        "Newark_DE": {
            "name": "Newark & Delaware Valley (PADD 1B)",
            "program": "EPA Reformulated Gasoline (RFG)",
            "summer_rvp_psi": 7.4,
            "winter_rvp_psi": 12.0,
            "summer_compliance_premium_per_gal": 0.18,
            "is_rfg": True,
            "is_carb": False
        },
        "Oakland_CA": {
            "name": "Oakland & SF Bay Area (PADD 5)",
            "program": "CARB Phase 3 CaRFG",
            "summer_rvp_psi": 6.99,
            "winter_rvp_psi": 9.0,
            "summer_compliance_premium_per_gal": 0.28,
            "is_rfg": False,
            "is_carb": True
        },
        "BayArea_CA": {
            "name": "San Francisco Bay Area Regional Hub",
            "program": "CARB Phase 3 CaRFG",
            "summer_rvp_psi": 6.99,
            "winter_rvp_psi": 9.0,
            "summer_compliance_premium_per_gal": 0.28,
            "is_rfg": False,
            "is_carb": True
        },
        "Greenville_NC": {
            "name": "Greenville / Eastern NC (PADD 1C)",
            "program": "Conventional Low-RVP Area",
            "summer_rvp_psi": 7.8,
            "winter_rvp_psi": 13.5,
            "summer_compliance_premium_per_gal": 0.12,
            "is_rfg": False,
            "is_carb": False
        },
        "Charlotte_NC": {
            "name": "Charlotte Metro (PADD 1C)",
            "program": "Conventional Low-RVP Area",
            "summer_rvp_psi": 7.8,
            "winter_rvp_psi": 13.5,
            "summer_compliance_premium_per_gal": 0.12,
            "is_rfg": False,
            "is_carb": False
        },
        "Port_St_Lucie_FL": {
            "name": "Port St. Lucie & South Florida",
            "program": "Conventional Gasoline (PADD 1C Waterborne)",
            "summer_rvp_psi": 9.0,
            "winter_rvp_psi": 13.5,
            "summer_compliance_premium_per_gal": 0.10,
            "is_rfg": False,
            "is_carb": False
        },
        "Chicago_IL": {
            "name": "Greater Chicago Metro (PADD 2)",
            "program": "EPA Reformulated Gasoline (RFG)",
            "summer_rvp_psi": 7.4,
            "winter_rvp_psi": 13.0,
            "summer_compliance_premium_per_gal": 0.18,
            "is_rfg": True,
            "is_carb": False
        },
        "Los_Angeles_CA": {
            "name": "Los Angeles Basin & South Coast (PADD 5)",
            "program": "CARB Phase 3 CaRFG",
            "summer_rvp_psi": 6.99,
            "winter_rvp_psi": 9.0,
            "summer_compliance_premium_per_gal": 0.28,
            "is_rfg": False,
            "is_carb": True
        },
        "Denver_CO": {
            "name": "Denver Metro & Front Range (PADD 4)",
            "program": "EPA Front Range Ozone Nonattainment / High-Altitude RVP",
            "summer_rvp_psi": 7.8,
            "winter_rvp_psi": 13.5,
            "summer_compliance_premium_per_gal": 0.16,
            "is_rfg": True,
            "is_carb": False
        },
        "New_York_NY": {
            "name": "New York Harbor & NYC Metro (PADD 1B)",
            "program": "EPA Reformulated Gasoline (RFG) & NY Low RVP Program",
            "summer_rvp_psi": 7.4,
            "winter_rvp_psi": 13.0,
            "summer_compliance_premium_per_gal": 0.16,
            "is_rfg": True,
            "is_carb": False
        },
        "Seattle_WA": {
            "name": "Seattle-Tacoma & Puget Sound (PADD 5B)",
            "program": "EPA Conventional / WA Clean Fuel Standard",
            "summer_rvp_psi": 9.0,
            "winter_rvp_psi": 13.5,
            "summer_compliance_premium_per_gal": 0.10,
            "is_rfg": False,
            "is_carb": False
        },
        "Phoenix_AZ": {
            "name": "Phoenix Metro & Desert Southwest (PADD 5C)",
            "program": "Arizona Cleaner Burning Gasoline (CBG) / Maricopa County",
            "summer_rvp_psi": 7.0,
            "winter_rvp_psi": 13.5,
            "summer_compliance_premium_per_gal": 0.18,
            "is_rfg": False,
            "is_carb": False
        },
        "Anchorage_AK": {
            "name": "Anchorage & Southcentral Alaska Hub (PADD 5D)",
            "program": "Alaska Sub-Arctic Extreme Winter RVP Specification",
            "summer_rvp_psi": 9.0,
            "winter_rvp_psi": 15.0,
            "summer_compliance_premium_per_gal": 0.05,
            "is_rfg": False,
            "is_carb": False
        },
        "Honolulu_HI": {
            "name": "Honolulu & Oahu Island Hub (PADD 5D)",
            "program": "Hawaii Tropical Island Conventional Baseline",
            "summer_rvp_psi": 9.0,
            "winter_rvp_psi": 11.5,
            "summer_compliance_premium_per_gal": 0.04,
            "is_rfg": False,
            "is_carb": False
        },
        "Guam_GU": {
            "name": "Hagåtña & Apra Harbor Hub (PADD 7)",
            "program": "Tropical Western Pacific Flat RVP Specification",
            "summer_rvp_psi": 9.0,
            "winter_rvp_psi": 9.0,
            "summer_compliance_premium_per_gal": 0.00,
            "is_rfg": False,
            "is_carb": False
        },
        "San_Juan_PR": {
            "name": "San Juan Metro & Caribbean Hub (PADD 6)",
            "program": "Tropical Caribbean Maritime Flat RVP Specification",
            "summer_rvp_psi": 9.0,
            "winter_rvp_psi": 9.0,
            "summer_compliance_premium_per_gal": 0.00,
            "is_rfg": False,
            "is_carb": False
        },
        "Boston_MA": {
            "name": "Boston Metro & Massachusetts (PADD 1A)",
            "program": "EPA Reformulated Gasoline (RFG) Program",
            "summer_rvp_psi": 7.4,
            "winter_rvp_psi": 13.0,
            "summer_compliance_premium_per_gal": 0.15,
            "is_rfg": True,
            "is_carb": False
        }
    },
    "emergency_waivers": []
}


class RVPRegulatoryEngine:
    """
    Zero-Cost EPA / CARB Reid Vapor Pressure (RVP) Regulatory Engine (Issue #366).
    Calculates jurisdiction-specific volatility limits, summer/winter transition countdowns,
    refinery compliance deadlines, and seasonal cost premiums.
    """
    def __init__(self, rules_path: str = RVP_RULES_FILE):
        self.rules_path = rules_path
        self.is_free_alternative = True
        self.cost_per_query = 0.0
        self.rules = self._load_rules()

    def _load_rules(self) -> dict:
        if os.path.exists(self.rules_path):
            try:
                with open(self.rules_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict) and "regions" in data:
                        return data
            except Exception as e:
                logger.warning(f"Could not load RVP rules from {self.rules_path}: {e}")
        return DEFAULT_RVP_RULES

    def get_regional_rvp_spec(self, region: str = "National", as_of_date: Optional[str] = None) -> dict:
        """
        Calculates active RVP specifications and transition countdowns for a given region and date.
        """
        if as_of_date is None:
            dt = datetime.now().date()
        elif isinstance(as_of_date, str):
            dt = datetime.strptime(as_of_date[:10], "%Y-%m-%d").date()
        elif isinstance(as_of_date, datetime):
            dt = as_of_date.date()
        elif isinstance(as_of_date, date):
            dt = as_of_date
        else:
            dt = datetime.now().date()

        year = dt.year

        reg_key = region
        regions = self.rules.get("regions", DEFAULT_RVP_RULES["regions"])
        if reg_key not in regions:
            alias_map = {
                "Tulsa": "Tulsa_OK",
                "Cincinnati": "Cincinnati_OH",
                "Dallas": "Dallas_TX",
                "Houston": "Houston_TX",
                "houston": "Houston_TX",
                "houston_tx": "Houston_TX",
                "Newark": "Newark_DE",
                "Newark_DE": "Newark_DE",
                "Newark_NJ": "Newark_NJ",
                "Oakland": "Oakland_CA",
                "Los_Angeles": "Los_Angeles_CA",
                "los_angeles": "Los_Angeles_CA",
                "los_angeles_ca": "Los_Angeles_CA",
                "la": "Los_Angeles_CA",
                "la_basin": "Los_Angeles_CA",
                "socal": "Los_Angeles_CA",
                "Greenville": "Greenville_NC",
                "Charlotte": "Charlotte_NC",
                "Port_St_Lucie": "Port_St_Lucie_FL",
                "Chicago": "Chicago_IL",
                "chicago": "Chicago_IL",
                "chicago_il": "Chicago_IL",
                "PADD1B": "Newark_NJ",
                "PADD5": "Oakland_CA",
                "PADD2": "Tulsa_OK",
                "PADD3": "Houston_TX",
                "PADD1C": "Charlotte_NC"
            }
            reg_key = alias_map.get(region, "National")
            if reg_key not in regions:
                reg_key = "National"

        reg_conf = regions.get(reg_key, regions["National"])
        summer_psi = float(reg_conf.get("summer_rvp_psi", 9.0))
        winter_psi = float(reg_conf.get("winter_rvp_psi", 13.5))
        max_premium = float(reg_conf.get("summer_compliance_premium_per_gal", 0.10))

        retail_start = date(year, 6, 1)
        retail_end = date(year, 9, 15)
        terminal_deadline = date(year, 5, 1)
        spring_ramp_start = date(year, 3, 1)

        is_summer_active = False
        is_terminal_transition = False
        is_spring_ramp = False
        spring_ramp_factor = 0.0

        if retail_start <= dt <= retail_end:
            is_summer_active = True
            current_max_psi = summer_psi
            compliance_premium = max_premium
            summer_days_remaining = 0
            terminal_days_remaining = 0
            spring_ramp_factor = 1.0
        elif terminal_deadline <= dt < retail_start:
            is_terminal_transition = True
            current_max_psi = summer_psi
            days_into_terminal = (dt - terminal_deadline).days
            terminal_factor = min(1.0, (days_into_terminal + 1) / 31.0)
            compliance_premium = round(max_premium * (0.70 + 0.30 * terminal_factor), 3)
            summer_days_remaining = (retail_start - dt).days
            terminal_days_remaining = 0
            spring_ramp_factor = 1.0
        elif spring_ramp_start <= dt < terminal_deadline:
            is_spring_ramp = True
            current_max_psi = winter_psi
            total_ramp_days = (terminal_deadline - spring_ramp_start).days
            days_into_ramp = (dt - spring_ramp_start).days
            spring_ramp_factor = round(min(1.0, max(0.0, days_into_ramp / float(total_ramp_days))), 3)
            compliance_premium = round(max_premium * 0.70 * spring_ramp_factor, 3)
            summer_days_remaining = (retail_start - dt).days
            terminal_days_remaining = (terminal_deadline - dt).days
        else:
            current_max_psi = winter_psi
            compliance_premium = 0.0
            spring_ramp_factor = 0.0
            target_year = year if dt < spring_ramp_start else year + 1
            next_retail_start = date(target_year, 6, 1)
            next_terminal_deadline = date(target_year, 5, 1)
            summer_days_remaining = (next_retail_start - dt).days
            terminal_days_remaining = (next_terminal_deadline - dt).days

        waiver_active = False
        waiver_reason = None
        waivers = self.rules.get("emergency_waivers", [])
        dt_str = dt.strftime("%Y-%m-%d")
        for w in waivers:
            w_reg = w.get("region")
            if w_reg in ["all", "National", reg_key, region]:
                s_dt = w.get("start_date", "1970-01-01")
                e_dt = w.get("end_date", "2099-12-31")
                if s_dt <= dt_str <= e_dt:
                    waiver_active = True
                    waiver_reason = w.get("reason", "Emergency Fuel Waiver")
                    temp_psi = float(w.get("temporary_psi", current_max_psi))
                    current_max_psi = max(current_max_psi, temp_psi)
                    compliance_premium = max(0.0, compliance_premium - 0.08)

        return {
            "region": reg_key,
            "program": reg_conf.get("program", "Conventional"),
            "as_of_date": dt_str,
            "rvp_max_allowable_psi": round(current_max_psi, 2),
            "rvp_summer_limit_psi": summer_psi,
            "rvp_winter_limit_psi": winter_psi,
            "rvp_is_summer_active": is_summer_active,
            "rvp_is_terminal_transition": is_terminal_transition,
            "rvp_is_spring_ramp": is_spring_ramp,
            "rvp_summer_transition_days_remaining": summer_days_remaining,
            "rvp_terminal_deadline_days_remaining": terminal_days_remaining,
            "rvp_spring_ramp_factor": spring_ramp_factor,
            "rvp_seasonal_compliance_premium": round(compliance_premium, 3),
            "is_rfg": reg_conf.get("is_rfg", False),
            "is_carb": reg_conf.get("is_carb", False),
            "emergency_waiver_active": waiver_active,
            "emergency_waiver_reason": waiver_reason
        }

    def compute_rvp_feature_dataframe(self, dates: pd.Series, region: str = "National") -> pd.DataFrame:
        """
        Generates full RVP feature columns for a given date series.
        """
        records = []
        for d in dates:
            spec = self.get_regional_rvp_spec(region=region, as_of_date=d)
            records.append({
                "date": pd.to_datetime(spec["as_of_date"]),
                "rvp_max_allowable_psi": spec["rvp_max_allowable_psi"],
                "rvp_is_summer_active": 1.0 if spec["rvp_is_summer_active"] else 0.0,
                "rvp_summer_transition_days_remaining": float(spec["rvp_summer_transition_days_remaining"]),
                "rvp_terminal_deadline_days_remaining": float(spec["rvp_terminal_deadline_days_remaining"]),
                "rvp_spring_ramp_factor": float(spec["rvp_spring_ramp_factor"]),
                "rvp_seasonal_compliance_premium": float(spec["rvp_seasonal_compliance_premium"]),
                "rvp_emergency_waiver_active": 1.0 if spec["emergency_waiver_active"] else 0.0
            })
        return pd.DataFrame(records)

    def apply_emergency_waiver(self, region: str, temporary_psi: float, start_date: str, end_date: str, reason: str = "Emergency Supply Waiver") -> dict:
        """
        Applies and records an emergency fuel waiver relaxing RVP standards (Issue #366).
        """
        waiver = {
            "region": region,
            "temporary_psi": float(temporary_psi),
            "start_date": start_date,
            "end_date": end_date,
            "reason": reason,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        }
        if "emergency_waivers" not in self.rules:
            self.rules["emergency_waivers"] = []
        self.rules["emergency_waivers"].append(waiver)

        try:
            os.makedirs(os.path.dirname(self.rules_path), exist_ok=True)
            with open(self.rules_path, "w", encoding="utf-8") as f:
                json.dump(self.rules, f, indent=2)
        except Exception as e:
            logger.warning(f"Could not persist emergency waiver to {self.rules_path}: {e}")
        return waiver


DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
DEFAULT_EVENTS_PATH = os.path.join(DATA_DIR, "known_future_events.json")


def get_known_future_tax_deltas(
    region: str,
    as_of_date: str,
    horizon_days: int = 5,
    events_path: Optional[str] = None
) -> float:
    """
    Computes cumulative deterministic statutory excise tax / regulatory fee deltas
    scheduled to take effect within the forecast horizon business-day window
    (as_of_date < effective_date <= target_date) (Issues #451, #601).
    """
    if events_path is None:
        events_path = DEFAULT_EVENTS_PATH
    elif not os.path.isabs(events_path) and not os.path.exists(events_path):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        candidate = os.path.join(repo_root, events_path)
        if os.path.exists(candidate):
            events_path = candidate

    if not os.path.exists(events_path):
        return 0.0

    try:
        with open(events_path, "r", encoding="utf-8") as f:
            events = json.load(f)
    except Exception as e:
        logger.debug(f"Could not load known future events: {e}")
        return 0.0

    if not isinstance(events, list):
        return 0.0

    try:
        from src.market_calendar import get_trading_calendar
        as_of_dt = pd.to_datetime(as_of_date).date()
        # Evaluate over NYMEX trading-day forecast horizon window (consistent with models.py & prediction_logger.py)
        target_dt = get_trading_calendar().add_trading_days(as_of_dt, int(horizon_days))
    except Exception:
        return 0.0

    reg_clean = region.lower().strip()
    for suffix in ["_diesel", "_ulsd", "_carb_diesel"]:
        if reg_clean.endswith(suffix):
            reg_clean = reg_clean[:-len(suffix)]
            break

    total_delta = 0.0

    for ev in events:
        ev_reg = str(ev.get("region", "")).lower().strip()
        # Require exact region key matching (or national / all scoping)
        if ev_reg not in ["national", "all", reg_clean]:
            continue

        try:
            # Strict fail-closed point-in-time announcement gate: reject events with missing,
            # empty, non-ISO/numeric, unparseable, or future `announced_on` (Issue #900).
            announced_dt = _parse_strict_iso_calendar_date(ev.get("announced_on"))
            if announced_dt is None or announced_dt > as_of_dt:
                continue

            eff_dt = _parse_strict_iso_calendar_date(ev.get("effective_date"))
            if eff_dt is None:
                continue

            # Validate explicit `expiration_date` fail-closed BEFORE applying `effective_date` delta
            # so malformed expirations (e.g., 20261011, "20261011", float, bool, invalid string)
            # never emit a phantom tax-cut delta that contradicts `resolve_point_in_time_tax_rate()`
            # (Issues #632, #900).
            raw_exp = ev.get("expiration_date")
            has_explicit_exp = raw_exp is not None and (not isinstance(raw_exp, str) or bool(raw_exp.strip()))
            exp_dt: Optional[date] = None
            if has_explicit_exp:
                exp_dt = _parse_strict_iso_calendar_date(raw_exp)
                if exp_dt is None or exp_dt < eff_dt:
                    continue

            delta = float(ev.get("delta_tax_dollars", 0.0))
            if as_of_dt < eff_dt <= target_dt:
                total_delta += delta

            # `expiration_date` is inclusive ("suspended through expiration_date", matching
            # `eff_dt <= t_dt <= exp_dt` in `resolve_point_in_time_tax_rate()`), so statutory
            # tax restoration takes effect on `restore_dt = exp_dt + 1 day`.
            if exp_dt is not None:
                restore_dt = exp_dt + timedelta(days=1)
                if as_of_dt < restore_dt <= target_dt:
                    total_delta += abs(delta)
        except Exception:
            continue

    return round(total_delta, 4)


def get_forward_regulatory_covariates(
    dates: pd.Series,
    region: str = "National",
    horizon_days: int = 5
) -> pd.DataFrame:
    """
    Constructs a DataFrame of forward statutory tax and regulatory covariates for feature engineering (Issue #451).
    """
    records = []
    for d in dates:
        d_str = pd.to_datetime(d).strftime("%Y-%m-%d")
        tax_delta = get_known_future_tax_deltas(region=region, as_of_date=d_str, horizon_days=horizon_days)
        records.append({
            "date": pd.to_datetime(d_str),
            "known_future_tax_delta": tax_delta,
            "has_forward_tax_event": 1.0 if abs(tax_delta) > 0.001 else 0.0
        })
    return pd.DataFrame(records)


def resolve_point_in_time_tax_rate(
    region: str,
    baseline_tax_rate: float,
    target_date: Optional[str] = None,
    as_of_date: Optional[str] = None,
    events_path: Optional[str] = None
) -> float:
    """
    Resolves the point-in-time statutory motor fuel tax rate for target_date,
    incorporating any active emergency motor fuel tax suspensions or tax holidays (Issue #632).

    Enforces point-in-time observational safety:
    1. Strictly parses ISO calendar dates (`YYYY-MM-DD`) and rejects non-string/numeric or
       unparseable dates across `announced_on`, `effective_date`, and `expiration_date`.
    2. Only considers events whose announcement date is on or before as_of_date
       (`announced_on <= as_of_date <= forecast_origin`).
    3. Validates that target_date falls within the inclusive active window:
       `effective_date <= target_date <= expiration_date` (restoring on `expiration_date + 1 day`,
       consistent with `get_known_future_tax_deltas()`).
    4. Handles both single-entry range specifications (with `expiration_date`) and paired
       HOLIDAY / RESTORATION events. When an announced holiday has no `expiration_date` and its
       paired restoration has missing, invalid, or future `announced_on > as_of_date`, failing
       closed on the unannounced/invalid restoration intentionally preserves the already-announced
       holiday rate rather than inventing or leaking an unannounced restoration date.
    5. Guarantees non-negative tax output (clamped at 0.0).
    """
    if events_path is None:
        events_path = DEFAULT_EVENTS_PATH
    elif not os.path.isabs(events_path) and not os.path.exists(events_path):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        candidate = os.path.join(repo_root, events_path)
        if os.path.exists(candidate):
            events_path = candidate

    if not os.path.exists(events_path):
        return round(float(baseline_tax_rate), 4)

    try:
        with open(events_path, "r", encoding="utf-8") as f:
            events = json.load(f)
    except Exception as e:
        logger.debug(f"Could not load known future events: {e}")
        return round(float(baseline_tax_rate), 4)

    if not isinstance(events, list):
        return round(float(baseline_tax_rate), 4)

    try:
        t_dt = pd.to_datetime(target_date).date() if target_date else pd.Timestamp.now().date()
        as_of_dt = pd.to_datetime(as_of_date).date() if as_of_date else t_dt
    except Exception:
        return round(float(baseline_tax_rate), 4)

    reg_clean = region.lower().strip()
    for suffix in ["_diesel", "_ulsd", "_carb_diesel"]:
        if reg_clean.endswith(suffix):
            reg_clean = reg_clean[:-len(suffix)]
            break

    # Look for active tax holiday / emergency suspension events
    applicable_relief = 0.0

    for ev in events:
        ev_reg = str(ev.get("region", "")).lower().strip()
        # Direct match, national/all match, or state/hub alias match (e.g. NC -> Charlotte_NC, Greenville_NC)
        matches_region = (
            ev_reg in ["national", "all", reg_clean]
            or (len(reg_clean) == 2 and ev_reg.endswith(f"_{reg_clean}"))
            or (ev_reg.endswith(f"_{reg_clean}") or ev_reg.startswith(f"{reg_clean}_"))
            or (reg_clean in ev_reg)
        )
        if not matches_region:
            continue

        # Strict fail-closed point-in-time check: reject events with missing, empty,
        # non-ISO/numeric, unparseable, or future `announced_on` relative to as_of_dt (Issue #900).
        ann_dt = _parse_strict_iso_calendar_date(ev.get("announced_on"))
        if ann_dt is None or ann_dt > as_of_dt:
            continue  # Leakage prevention: missing/invalid/unannounced future event

        ev_type = str(ev.get("event_type", "")).upper()
        delta_val = float(ev.get("delta_tax_dollars", 0.0))

        # Check 1: Explicit Date-Bounded Holiday / Emergency Suspension
        # Supports events with effective_date and inclusive expiration_date.
        eff_dt = _parse_strict_iso_calendar_date(ev.get("effective_date"))
        if eff_dt is None:
            continue
        raw_exp = ev.get("expiration_date")
        has_explicit_exp = raw_exp is not None and (not isinstance(raw_exp, str) or bool(raw_exp.strip()))

        if has_explicit_exp:
            # Fail closed on malformed explicit expiration_date (never fall through to unbounded holiday).
            exp_dt = _parse_strict_iso_calendar_date(raw_exp)
            if exp_dt is None:
                continue
            if eff_dt <= t_dt <= exp_dt:
                # Target falls within inclusive active holiday window
                relief = abs(delta_val)
                if relief > applicable_relief:
                    applicable_relief = relief
        elif "HOLIDAY" in ev_type or "SUSPENSION" in ev_type:
            # Unbounded holiday paired with a separate RESTORATION event:
            # If the paired restoration has missing, invalid, or future announced_on (> as_of_dt),
            # failing closed on that restoration intentionally preserves the already-announced
            # holiday rate rather than inventing or leaking an unannounced restoration date.
            if t_dt >= eff_dt:
                is_restored = False
                for rest_ev in events:
                    rest_reg = str(rest_ev.get("region", "")).lower().strip()
                    if rest_reg not in ["national", "all", reg_clean, ev_reg]:
                        continue
                    if "RESTORATION" in str(rest_ev.get("event_type", "")).upper():
                        rest_ann_dt = _parse_strict_iso_calendar_date(rest_ev.get("announced_on"))
                        if rest_ann_dt is None or rest_ann_dt > as_of_dt:
                            continue
                        rest_eff_dt = _parse_strict_iso_calendar_date(rest_ev.get("effective_date"))
                        if rest_eff_dt is None or rest_eff_dt < eff_dt:
                            continue
                        if t_dt >= rest_eff_dt:
                            is_restored = True
                            break
                if not is_restored:
                    relief = abs(delta_val)
                    if relief > applicable_relief:
                        applicable_relief = relief

    effective_rate = max(0.0, float(baseline_tax_rate) - applicable_relief)
    return round(effective_rate, 4)


