"""
Unified Regional Metro Execution Pipeline Runner (src/locations/runner.py)
Provides a single, parameterized entry point for executing localized 6-step forecasting pipelines
across all registered metropolitan calibration hubs (Issue #433).
"""

from __future__ import annotations

import os
import sys
import logging
import importlib
from typing import Dict, Any, Optional, List, Tuple, Callable
import pandas as pd
import numpy as np

from src.regional_metadata import get_regional_metadata
from src.event_analyzer import process_event_dataset
from src.models import (
    train_multi_horizon_models,
    compute_causal_stage1_gated_wholesale_predictions,
)
from src.prediction_logger import (
    log_predictions,
    backfill_new_region_history,
    resolve_model_tag,
    backfill_actual_prices_and_evaluate
)
from src.live_fuel_feed import fetch_live_metro_retail_price
from src.asymmetric_ecm import AsymmetricECM
from src.rvp_regulations import (
    DEFAULT_EVENTS_PATH,
    get_known_future_tax_deltas,
    resolve_point_in_time_tax_rate,
)

logger = logging.getLogger(__name__)

_DEFAULT_GET_KNOWN_FUTURE_TAX_DELTAS = get_known_future_tax_deltas
_DEFAULT_RESOLVE_POINT_IN_TIME_TAX_RATE = resolve_point_in_time_tax_rate

# Regional module mapping
REGION_MODULE_MAP = {
    "tulsa": ("src.locations.tulsa.regional", "fetch_tulsa_market_data", "get_tulsa_regional_events", "Tulsa_OK"),
    "tulsa_ok": ("src.locations.tulsa.regional", "fetch_tulsa_market_data", "get_tulsa_regional_events", "Tulsa_OK"),
    "newark": ("src.locations.newark.regional", "fetch_newark_market_data", "get_newark_regional_events", "Newark_DE"),
    "newark_de": ("src.locations.newark.regional", "fetch_newark_market_data", "get_newark_regional_events", "Newark_DE"),
    "cincinnati": ("src.locations.cincinnati.regional", "fetch_cincinnati_market_data", "get_cincinnati_regional_events", "Cincinnati_OH"),
    "cincinnati_oh": ("src.locations.cincinnati.regional", "fetch_cincinnati_market_data", "get_cincinnati_regional_events", "Cincinnati_OH"),
    "greenville": ("src.locations.charlotte.regional", "fetch_charlotte_market_data", "get_charlotte_regional_events", "Charlotte_NC"),
    "greenville_nc": ("src.locations.charlotte.regional", "fetch_charlotte_market_data", "get_charlotte_regional_events", "Charlotte_NC"),
    "charlotte": ("src.locations.charlotte.regional", "fetch_charlotte_market_data", "get_charlotte_regional_events", "Charlotte_NC"),
    "charlotte_nc": ("src.locations.charlotte.regional", "fetch_charlotte_market_data", "get_charlotte_regional_events", "Charlotte_NC"),
    "oakland": ("src.locations.oakland.regional", "fetch_oakland_market_data", "get_oakland_regional_events", "Oakland_CA"),
    "oakland_ca": ("src.locations.oakland.regional", "fetch_oakland_market_data", "get_oakland_regional_events", "Oakland_CA"),
    "bay_area": ("src.locations.oakland.regional", "fetch_oakland_market_data", "get_oakland_regional_events", "BayArea_CA"),
    "bayarea": ("src.locations.oakland.regional", "fetch_oakland_market_data", "get_oakland_regional_events", "BayArea_CA"),
    "bayarea_ca": ("src.locations.oakland.regional", "fetch_oakland_market_data", "get_oakland_regional_events", "BayArea_CA"),
    "port_st_lucie": ("src.locations.port_st_lucie.regional", "fetch_port_st_lucie_market_data", "get_port_st_lucie_regional_events", "Port_St_Lucie_FL"),
    "port_st_lucie_fl": ("src.locations.port_st_lucie.regional", "fetch_port_st_lucie_market_data", "get_port_st_lucie_regional_events", "Port_St_Lucie_FL"),
    "chicago": ("src.locations.chicago.regional", "fetch_chicago_market_data", "get_chicago_regional_events", "Chicago_IL"),
    "chicago_il": ("src.locations.chicago.regional", "fetch_chicago_market_data", "get_chicago_regional_events", "Chicago_IL"),
    "houston": ("src.locations.houston.regional", "fetch_houston_market_data", "get_houston_regional_events", "Houston_TX"),
    "houston_tx": ("src.locations.houston.regional", "fetch_houston_market_data", "get_houston_regional_events", "Houston_TX"),
    "los_angeles": ("src.locations.los_angeles.regional", "fetch_los_angeles_market_data", "get_los_angeles_regional_events", "Los_Angeles_CA"),
    "los_angeles_ca": ("src.locations.los_angeles.regional", "fetch_los_angeles_market_data", "get_los_angeles_regional_events", "Los_Angeles_CA"),
    "denver": ("src.locations.denver.regional", "fetch_denver_market_data", "get_denver_regional_events", "Denver_CO"),
    "denver_co": ("src.locations.denver.regional", "fetch_denver_market_data", "get_denver_regional_events", "Denver_CO"),
    "new_york": ("src.locations.new_york.regional", "fetch_new_york_market_data", "get_new_york_regional_events", "New_York_NY"),
    "new_york_ny": ("src.locations.new_york.regional", "fetch_new_york_market_data", "get_new_york_regional_events", "New_York_NY"),
    "nyc": ("src.locations.new_york.regional", "fetch_new_york_market_data", "get_new_york_regional_events", "New_York_NY"),
    "seattle": ("src.locations.seattle.regional", "fetch_seattle_market_data", "get_seattle_regional_events", "Seattle_WA"),
    "seattle_wa": ("src.locations.seattle.regional", "fetch_seattle_market_data", "get_seattle_regional_events", "Seattle_WA"),
    "phoenix": ("src.locations.phoenix.regional", "fetch_phoenix_market_data", "get_phoenix_regional_events", "Phoenix_AZ"),
    "phoenix_az": ("src.locations.phoenix.regional", "fetch_phoenix_market_data", "get_phoenix_regional_events", "Phoenix_AZ"),
    "anchorage": ("src.locations.anchorage.regional", "fetch_anchorage_market_data", "get_anchorage_regional_events", "Anchorage_AK"),
    "anchorage_ak": ("src.locations.anchorage.regional", "fetch_anchorage_market_data", "get_anchorage_regional_events", "Anchorage_AK"),
    "honolulu": ("src.locations.honolulu.regional", "fetch_honolulu_market_data", "get_honolulu_regional_events", "Honolulu_HI"),
    "honolulu_hi": ("src.locations.honolulu.regional", "fetch_honolulu_market_data", "get_honolulu_regional_events", "Honolulu_HI"),
    "guam": ("src.locations.guam.regional", "fetch_guam_market_data", "get_guam_regional_events", "Guam_GU"),
    "guam_gu": ("src.locations.guam.regional", "fetch_guam_market_data", "get_guam_regional_events", "Guam_GU"),
    "san_juan": ("src.locations.san_juan.regional", "fetch_san_juan_market_data", "get_san_juan_regional_events", "San_Juan_PR"),
    "san_juan_pr": ("src.locations.san_juan.regional", "fetch_san_juan_market_data", "get_san_juan_regional_events", "San_Juan_PR"),
    "boston": ("src.locations.boston.regional", "fetch_boston_market_data", "get_boston_regional_events", "Boston_MA"),
    "boston_ma": ("src.locations.boston.regional", "fetch_boston_market_data", "get_boston_regional_events", "Boston_MA"),
}


def _to_naive_utc_dt_series(dates_col: pd.Series) -> pd.Series:
    """Converts a Series/Index of dates or timestamps to tz-naive UTC datetime64[ns] preserving intraday time."""
    from src.eia_retail_feed import _parse_utc_timestamp

    parsed = [_parse_utc_timestamp(v, date_only_end_of_day=False) for v in dates_col]
    return pd.Series(
        [ts if ts is not None else pd.NaT for ts in parsed],
        index=dates_col.index if hasattr(dates_col, "index") else None,
        dtype="datetime64[ns]",
    )


def _has_intraday_origins(dates_col: pd.Series) -> bool:
    """Returns True when any market-bar origin carries a non-midnight UTC time of day (Issue #904)."""
    parsed = _to_naive_utc_dt_series(dates_col).dropna()
    if parsed.empty:
        return False
    return bool((parsed != parsed.dt.normalize()).any())


def _build_date_indexed_series(dates_col: pd.Series, values: pd.Series) -> pd.Series:
    """Builds a deduplicated DatetimeIndex-aligned numeric Series (tz-naive UTC)."""
    dt_idx = pd.DatetimeIndex(_to_naive_utc_dt_series(dates_col))
    s = pd.Series(pd.to_numeric(values, errors="coerce").values, index=dt_idx, dtype=float)
    s = s[s.index.notna()]
    return s[~s.index.duplicated(keep="last")]


def _region_has_configured_tax_events(
    region_key: str,
    events_path: Optional[str] = None,
) -> bool:
    """
    Fast pre-check returning True only when `known_future_events.json` defines at least
    one statutory tax holiday/suspension/restoration event matching `region_key`,
    preserving zero file-open overhead on unaffected hubs (Issue #900).
    """
    import json

    if (
        get_known_future_tax_deltas is not _DEFAULT_GET_KNOWN_FUTURE_TAX_DELTAS
        and resolve_point_in_time_tax_rate is _DEFAULT_RESOLVE_POINT_IN_TIME_TAX_RATE
    ):
        return False
    if resolve_point_in_time_tax_rate is not _DEFAULT_RESOLVE_POINT_IN_TIME_TAX_RATE:
        return True

    path = events_path or DEFAULT_EVENTS_PATH
    if not os.path.isabs(path) and not os.path.exists(path):
        repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        cand = os.path.join(repo_root, path)
        if os.path.exists(cand):
            path = cand
    if not os.path.exists(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as f:
            events = json.load(f)
    except Exception:
        return False
    if not isinstance(events, list):
        return False

    reg_clean = str(region_key or "").lower().strip()
    for suffix in ("_diesel", "_ulsd", "_carb_diesel"):
        if reg_clean.endswith(suffix):
            reg_clean = reg_clean[: -len(suffix)]
            break
    if not reg_clean:
        return False

    for ev in events:
        if not isinstance(ev, dict):
            continue
        ev_reg = str(ev.get("region", "")).lower().strip()
        if not ev_reg:
            continue
        if (
            ev_reg in ("national", "all", reg_clean)
            or (len(reg_clean) == 2 and ev_reg.endswith(f"_{reg_clean}"))
            or ev_reg.endswith(f"_{reg_clean}")
            or ev_reg.startswith(f"{reg_clean}_")
            or (reg_clean in ev_reg)
        ):
            return True
    return False


def _compute_pit_tax_relief_at_origin(
    region_key: Optional[str],
    target_date: Any,
    as_of_date: Optional[Any] = None,
) -> float:
    """
    Computes strictly causal point-in-time statutory tax-holiday relief (`$/gal >= 0.0`)
    active on `target_date` given announcements available on or before
    `min(target_date, as_of_date)` (Issue #900).
    """
    if not region_key or not _region_has_configured_tax_events(region_key):
        return 0.0
    from src.locations.specs import get_region_spec

    spec = get_region_spec(region_key)
    if spec is None or float(spec.baseline_tax_rate) <= 0.0:
        return 0.0
    try:
        t_ts = pd.to_datetime(target_date, errors="coerce")
        if pd.isna(t_ts):
            return 0.0
        t_day = t_ts.strftime("%Y-%m-%d")
        if as_of_date is not None:
            a_ts = pd.to_datetime(as_of_date, errors="coerce")
            a_day = min(t_day, a_ts.strftime("%Y-%m-%d")) if pd.notna(a_ts) else t_day
        else:
            a_day = t_day
        base_tax = float(spec.baseline_tax_rate)
        eff_tax = float(
            resolve_point_in_time_tax_rate(
                region=region_key,
                baseline_tax_rate=base_tax,
                target_date=t_day,
                as_of_date=a_day,
            )
        )
        return round(max(0.0, base_tax - eff_tax), 4)
    except Exception:
        return 0.0


def _compute_pit_tax_relief_series(
    region_key: Optional[str],
    dates_col: pd.Series,
    max_as_of_date: Optional[Any] = None,
    as_of_dates_col: Optional[pd.Series] = None,
) -> pd.Series:
    """
    Constructs a strictly causal per-row statutory tax-holiday relief series (`$/gal`)
    aligned to `dates_col` (the underlying observation date of each retail price),
    evaluating `announced_on <= min(as_of_date, max_as_of_date)` so temporary statutory
    tax holidays (e.g., Ohio -38.5c/gal HB 519) do not distort long-run `AsymmetricECM`
    cointegration margins into false disequilibrium snap-backs (Issue #900).
    """
    zeros = pd.Series(0.0, index=dates_col.index, dtype=float)
    if not region_key or len(dates_col) == 0 or not _region_has_configured_tax_events(region_key):
        return zeros
    from src.locations.specs import get_region_spec

    spec = get_region_spec(region_key)
    if spec is None or float(spec.baseline_tax_rate) <= 0.0:
        return zeros
    base_tax = float(spec.baseline_tax_rate)

    max_day: Optional[str] = None
    if max_as_of_date is not None:
        m_ts = pd.to_datetime(max_as_of_date, errors="coerce")
        if pd.notna(m_ts):
            max_day = m_ts.strftime("%Y-%m-%d")

    dt_norm = _to_naive_utc_dt_series(dates_col).dt.normalize()
    as_of_norm = (
        _to_naive_utc_dt_series(as_of_dates_col).dt.normalize()
        if as_of_dates_col is not None and len(as_of_dates_col) == len(dates_col)
        else dt_norm
    )
    memo: Dict[Tuple[str, str], float] = {}
    out = np.zeros(len(dates_col), dtype=float)
    for idx, (ts, ao_ts) in enumerate(zip(dt_norm, as_of_norm)):
        if pd.isna(ts):
            continue
        d_str = ts.strftime("%Y-%m-%d")
        raw_ao_str = ao_ts.strftime("%Y-%m-%d") if pd.notna(ao_ts) else d_str
        a_str = min(raw_ao_str, max_day) if max_day is not None else raw_ao_str
        key = (d_str, a_str)
        if key not in memo:
            eff_tax = float(
                resolve_point_in_time_tax_rate(
                    region=region_key,
                    baseline_tax_rate=base_tax,
                    target_date=d_str,
                    as_of_date=a_str,
                )
            )
            memo[key] = round(max(0.0, base_tax - eff_tax), 4)
        out[idx] = memo[key]
    return pd.Series(out, index=dates_col.index, dtype=float)


def _resolve_causal_obs_dates_for_series(
    retail_s: pd.Series,
    market_dates: pd.Series,
    oos_info: Optional[Dict[str, Any]] = None,
) -> pd.Series:
    """
    Resolves the underlying observation date for each row of a causal retail series so
    forward-carried weekly surveys spanning a statutory tax transition boundary (e.g., an
    EIA holiday survey carried onto the first post-restoration Monday before Tuesday release)
    receive the statutory tax relief active when that survey price was actually observed.
    """
    dt_norm = _to_naive_utc_dt_series(market_dates).dt.normalize()
    if oos_info is not None:
        obs_aligned = oos_info.get("causal_obs_date_aligned")
        if isinstance(obs_aligned, pd.Series) and len(obs_aligned) == len(market_dates):
            return pd.Series(obs_aligned.to_numpy(dtype="datetime64[ns]"), index=market_dates.index, dtype="datetime64[ns]")
        obs_by_date = oos_info.get("causal_obs_date_by_date")
        if isinstance(obs_by_date, pd.Series) and not obs_by_date.empty:
            reindexed = obs_by_date.reindex(dt_norm)
            return pd.Series(reindexed.to_numpy(dtype="datetime64[ns]"), index=market_dates.index, dtype="datetime64[ns]")

    ret_num = pd.to_numeric(pd.Series(np.asarray(retail_s), index=market_dates.index), errors="coerce")
    changed = ret_num.notna() & (ret_num != ret_num.shift(1))
    inferred = dt_norm.where(changed).ffill().where(ret_num.notna())
    return pd.Series(inferred.to_numpy(dtype="datetime64[ns]"), index=market_dates.index, dtype="datetime64[ns]")


def _fit_train_only_ecm(
    dates_col: pd.Series,
    ret_s: pd.Series,
    whl_s: pd.Series,
    cutoff_dt: Optional[pd.Timestamp],
    region_key: Optional[str] = None,
    oos_info: Optional[Dict[str, Any]] = None,
) -> Optional[AsymmetricECM]:
    """Fits a strictly chronological train-split-only ECM (date < cutoff_dt) for PIT-safe OOS validation (Issues #862, #900)."""
    if cutoff_dt is None or pd.isna(cutoff_dt):
        return None
    try:
        from src.eia_retail_feed import _parse_utc_timestamp

        dt_series = _to_naive_utc_dt_series(dates_col)
        cutoff_naive = _parse_utc_timestamp(cutoff_dt, date_only_end_of_day=False)
        if cutoff_naive is None:
            return None
        train_mask = (dt_series < cutoff_naive).fillna(False).to_numpy(dtype=bool)
        if int(train_mask.sum()) < 30:
            return None
        ret_arr = np.asarray(ret_s, dtype=float)
        tax_norm_applied = False
        if region_key:
            obs_dates_s = _resolve_causal_obs_dates_for_series(ret_s, dates_col, oos_info)
            relief_s = _compute_pit_tax_relief_series(
                region_key,
                obs_dates_s,
                max_as_of_date=cutoff_naive,
                as_of_dates_col=dates_col,
            )
            ret_arr = ret_arr + relief_s.to_numpy(dtype=float)
            tax_norm_applied = True
        r_tr = pd.Series(ret_arr[train_mask])
        w_tr = pd.Series(np.asarray(whl_s, dtype=float)[train_mask])
        tr_ecm = AsymmetricECM(wholesale_lags=3, retail_lags=2)
        tr_ecm.fit(retail_data=r_tr, wholesale_series=w_tr)
        if tax_norm_applied:
            tr_ecm._pit_tax_normalized_region = region_key
        return tr_ecm
    except Exception as exc:
        logger.debug(f"Train-split-only AsymmetricECM fitting skipped: {exc}")
        return None


def _compute_oos_retail_validation_maes(
    base_s: pd.Series,
    ecm_pred_s: pd.Series,
    prop_pred_s: pd.Series,
    horizon_days: int,
    target_s: Optional[pd.Series] = None,
    target_dates: Optional[pd.Series] = None,
    observed_target_mask: Optional[pd.Series] = None,
    as_of_cutoff_date: Optional[pd.Timestamp] = None,
    min_full_samples: int = 5,
    min_recent_30d_samples: int = 4,
    min_short_10d_samples: int = 5,
) -> Dict[str, Optional[float]]:
    """
    Computes strictly matured chronological OOS retail MAEs (full + trailing 30d + trailing 10d
    calendar windows) exclusively on genuinely observed target retail prices (Issues #862, #900).

    - When `target_s` is supplied, scores strictly against `target_s` (never shifting filled/proxy
      `base_s`). Origins with missing (`NaN`) or masked-out targets are excluded.
    - Full (`>= min_full_samples`), trailing 30d (`>= min_recent_30d_samples`), and trailing 10d
      (`>= min_short_10d_samples`) thresholds are evaluated independently so a 4-sample 30d window
      is never blocked by `min_full_samples=5`.
    - When `target_dates` is supplied, trailing 30d and 10d windows are anchored strictly to
      `as_of_cutoff_date` (when provided and valid, else `valid_dts.max()`) over
      `[anchor - window, anchor]` so stale observations from months prior cannot populate recent
      windows. Any window with fewer than its minimum genuine observed targets remains `None`.
    """
    out: Dict[str, Optional[float]] = {
        "ecm_val_mae": None,
        "prop_val_mae": None,
        "persistence_val_mae": None,
        "ecm_recent_val_mae": None,
        "prop_recent_val_mae": None,
        "persistence_recent_val_mae": None,
        "ecm_short_recent_val_mae": None,
        "prop_short_recent_val_mae": None,
        "persistence_short_recent_val_mae": None,
    }
    try:
        b_vals = pd.to_numeric(pd.Series(base_s).reset_index(drop=True), errors="coerce")
        e_vals = pd.to_numeric(pd.Series(ecm_pred_s).reset_index(drop=True), errors="coerce")
        p_vals = pd.to_numeric(pd.Series(prop_pred_s).reset_index(drop=True), errors="coerce")
        if target_s is not None:
            y_true = pd.to_numeric(pd.Series(target_s).reset_index(drop=True), errors="coerce")
        else:
            y_true = b_vals.shift(-int(horizon_days))
        valid = (
            y_true.notna() & np.isfinite(y_true.to_numpy(dtype=float, na_value=np.nan))
            & b_vals.notna() & np.isfinite(b_vals.to_numpy(dtype=float, na_value=np.nan))
            & e_vals.notna() & np.isfinite(e_vals.to_numpy(dtype=float, na_value=np.nan))
            & p_vals.notna() & np.isfinite(p_vals.to_numpy(dtype=float, na_value=np.nan))
        )
        if observed_target_mask is not None:
            obs_m = pd.Series(observed_target_mask).reset_index(drop=True).fillna(False).astype(bool)
            if len(obs_m) == len(valid):
                valid = valid & obs_m
            else:
                return out

        n_valid = int(valid.sum())
        if n_valid == 0:
            return out

        err_ecm = np.abs(e_vals[valid].to_numpy(dtype=float) - y_true[valid].to_numpy(dtype=float))
        err_prop = np.abs(p_vals[valid].to_numpy(dtype=float) - y_true[valid].to_numpy(dtype=float))
        err_pers = np.abs(b_vals[valid].to_numpy(dtype=float) - y_true[valid].to_numpy(dtype=float))

        if n_valid >= min_full_samples:
            out["ecm_val_mae"] = float(np.mean(err_ecm))
            out["prop_val_mae"] = float(np.mean(err_prop))
            out["persistence_val_mae"] = float(np.mean(err_pers))

        if target_dates is not None:
            t_dts = pd.to_datetime(pd.Series(target_dates).reset_index(drop=True), errors="coerce").dt.normalize()
            if len(t_dts) == len(valid):
                valid_dts = t_dts[valid]
                if valid_dts.notna().all() and len(valid_dts) > 0:
                    cutoff_ts = (
                        pd.to_datetime(as_of_cutoff_date, errors="coerce")
                        if as_of_cutoff_date is not None
                        else pd.NaT
                    )
                    anchor_dt = cutoff_ts.normalize() if pd.notna(cutoff_ts) else valid_dts.max()
                    m30 = ((valid_dts <= anchor_dt) & (valid_dts >= (anchor_dt - pd.Timedelta(days=30)))).to_numpy(dtype=bool)
                    if int(m30.sum()) >= min_recent_30d_samples:
                        out["ecm_recent_val_mae"] = float(np.mean(err_ecm[m30]))
                        out["prop_recent_val_mae"] = float(np.mean(err_prop[m30]))
                        out["persistence_recent_val_mae"] = float(np.mean(err_pers[m30]))
                    m10 = ((valid_dts <= anchor_dt) & (valid_dts >= (anchor_dt - pd.Timedelta(days=10)))).to_numpy(dtype=bool)
                    if int(m10.sum()) >= min_short_10d_samples:
                        out["ecm_short_recent_val_mae"] = float(np.mean(err_ecm[m10]))
                        out["prop_short_recent_val_mae"] = float(np.mean(err_prop[m10]))
                        out["persistence_short_recent_val_mae"] = float(np.mean(err_pers[m10]))
                    return out

        if n_valid >= 15:
            tail_n = min(30, n_valid)
            out["ecm_recent_val_mae"] = float(np.mean(err_ecm[-tail_n:]))
            out["prop_recent_val_mae"] = float(np.mean(err_prop[-tail_n:]))
            out["persistence_recent_val_mae"] = float(np.mean(err_pers[-tail_n:]))
        if n_valid >= 10:
            short_n = min(10, n_valid)
            out["ecm_short_recent_val_mae"] = float(np.mean(err_ecm[-short_n:]))
            out["prop_short_recent_val_mae"] = float(np.mean(err_prop[-short_n:]))
            out["persistence_short_recent_val_mae"] = float(np.mean(err_pers[-short_n:]))
    except Exception as exc:
        logger.debug(f"OOS retail validation MAE calculation skipped (h={horizon_days}): {exc}")
    return out


def _select_active_scoreboard(
    pooled_sb: Optional[Dict[str, Any]],
    horizon_sb: Optional[Dict[str, Any]],
    min_evals: int = 10,
) -> Optional[Dict[str, Any]]:
    """
    Selects the exact-horizon live scoreboard whenever it has adequate matured coverage
    (`total_evaluations >= min_evals`), falling back to the pooled scoreboard only when
    the exact-horizon scoreboard is missing or sparse (Issue #900).
    """
    if horizon_sb and int(horizon_sb.get("total_evaluations", 0) or 0) >= min_evals:
        return horizon_sb
    return pooled_sb


def _build_observed_retail_maps(
    obs_dict: Dict[str, float],
    trading_dates: pd.DatetimeIndex,
    max_bridge_days: int = 4,
    max_causal_age_days: Optional[int] = None,
    pub_lag_days: int = 0,
    pub_dates_by_obs_date: Optional[Dict[str, Any]] = None,
    pub_date_fn: Optional[Callable[[pd.Timestamp], pd.Timestamp]] = None,
    as_of_cutoff: Optional[Any] = None,
    origin_cutoffs_by_date: Optional[pd.Series] = None,
) -> Tuple[pd.Series, pd.Series, pd.Series, pd.Series]:
    """
    Maps strictly genuine unshifted retail observations `{YYYY-MM-DD: price}` onto `trading_dates`:
    - `causal_base_by_date`: strictly causal latest genuine observation whose full UTC publication
      availability timestamp `pub_ts <= origin_cutoff_ts` (NO bfill, `NaN` before the first
      published observation or if stale beyond `max_causal_age_days`).
    - `observed_target_by_date`: genuine observed price placed at most once on the first trading
      session `>= obs_date` within `max_bridge_days` (`NaN` on all non-observation sessions).
    - `observed_obs_date_by_date`: exact underlying observation `Timestamp` for each scored target
      date so callers can strictly enforce `obs_date(target) > origin_date`.
    - `observed_pub_date_by_date`: per-observation UTC publication availability `Timestamp` (from
      `pub_dates_by_obs_date` with minimum `pub_date_fn(obs_ts)` floor, `pub_date_fn`, or
      `obs_date + pub_lag_days`; malformed explicit `pub_dates_by_obs_date` entries and
      observations with `pub_ts > as_of_cutoff` are dropped fail-closed).
    """
    from src.eia_retail_feed import _parse_normalized_timestamp_date, _parse_utc_timestamp

    empty_f = pd.Series(np.nan, index=trading_dates, dtype=float)
    empty_dt = pd.Series(pd.NaT, index=trading_dates, dtype="datetime64[ns]")
    if not obs_dict or len(trading_dates) == 0:
        return empty_f, empty_f.copy(), empty_dt, empty_dt.copy()

    as_of_cutoff_ts: Optional[pd.Timestamp] = None
    if as_of_cutoff is not None:
        is_na_cutoff = False
        try:
            is_na_cutoff = bool(pd.isna(as_of_cutoff))
        except Exception:
            is_na_cutoff = False
        if not is_na_cutoff:
            as_of_cutoff_ts = _parse_utc_timestamp(as_of_cutoff, date_only_end_of_day=True)
            if as_of_cutoff_ts is None:
                return empty_f, empty_f.copy(), empty_dt, empty_dt.copy()

    lag_delta = pd.Timedelta(days=int(max(0, pub_lag_days)))
    parsed_items: List[Tuple[pd.Timestamp, float, pd.Timestamp]] = []
    for k, v in obs_dict.items():
        obs_ts = _parse_normalized_timestamp_date(k)
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        if obs_ts is None or not np.isfinite(fv) or not (0.50 <= fv <= 15.00):
            continue
        obs_key = obs_ts.strftime("%Y-%m-%d")

        min_pub_ts = obs_ts
        if pub_date_fn is not None:
            fn_pub = _parse_utc_timestamp(pub_date_fn(obs_ts), date_only_end_of_day=False)
            if fn_pub is None:
                continue
            min_pub_ts = max(min_pub_ts, fn_pub)

        pub_ts: Optional[pd.Timestamp] = None
        if pub_dates_by_obs_date is not None and obs_key in pub_dates_by_obs_date:
            cand_pub = _parse_utc_timestamp(
                pub_dates_by_obs_date[obs_key], date_only_end_of_day=False
            )
            if cand_pub is None:
                # Fail closed: drop observation with malformed explicit publication timestamp
                continue
            pub_ts = max(min_pub_ts, cand_pub)
        elif pub_date_fn is not None:
            pub_ts = min_pub_ts
        else:
            pub_ts = obs_ts + lag_delta

        if as_of_cutoff_ts is not None and pub_ts > as_of_cutoff_ts:
            continue

        parsed_items.append((obs_ts, fv, pub_ts))
    if not parsed_items:
        return empty_f, empty_f.copy(), empty_dt, empty_dt.copy()

    # Deduplicate by observation date keeping last
    dedup_by_obs: Dict[pd.Timestamp, Tuple[float, pd.Timestamp]] = {}
    for obs_ts, fv, pub_ts in parsed_items:
        dedup_by_obs[obs_ts] = (fv, pub_ts)
    sorted_obs = sorted(dedup_by_obs.items(), key=lambda item: item[0])

    # 1. Strictly causal origin base keyed by exact UTC publication availability timestamp
    #    (NEVER bfill, never allow a late-published older survey to overwrite a newer already-published
    #    survey, and align each origin to its exact UTC availability cutoff so 22:00Z never leaks to 08:00Z)
    pub_ordered = sorted(
        [(pub_ts, obs_ts, fv) for obs_ts, (fv, pub_ts) in sorted_obs],
        key=lambda x: (x[0], x[1]),
    )
    causal_pub_dts: List[pd.Timestamp] = []
    causal_pub_vals: List[float] = []
    causal_pub_obs_dts: List[pd.Timestamp] = []
    max_seen_obs: Optional[pd.Timestamp] = None
    for pub_ts, obs_ts, fv in pub_ordered:
        if max_seen_obs is not None and obs_ts < max_seen_obs:
            continue
        max_seen_obs = obs_ts
        if causal_pub_dts and causal_pub_dts[-1] == pub_ts:
            causal_pub_vals[-1] = fv
            causal_pub_obs_dts[-1] = obs_ts
        else:
            causal_pub_dts.append(pub_ts)
            causal_pub_vals.append(fv)
            causal_pub_obs_dts.append(obs_ts)

    if origin_cutoffs_by_date is not None:
        cutoffs_aligned = origin_cutoffs_by_date.reindex(trading_dates)
        cutoff_list: List[pd.Timestamp] = []
        for td, c_val in zip(trading_dates, cutoffs_aligned):
            if pd.notna(c_val):
                parsed_c = _parse_utc_timestamp(c_val, date_only_end_of_day=False)
                if parsed_c is not None:
                    cutoff_list.append(parsed_c)
                    continue
            fallback_c = _parse_utc_timestamp(td, date_only_end_of_day=True)
            cutoff_list.append(fallback_c if fallback_c is not None else pd.Timestamp(td))
    else:
        cutoff_list = [
            _parse_utc_timestamp(td, date_only_end_of_day=True) or pd.Timestamp(td)
            for td in trading_dates
        ]

    pub_ns = np.array([ts.value for ts in causal_pub_dts], dtype=np.int64)
    cutoff_ns = np.array([ts.value for ts in cutoff_list], dtype=np.int64)
    pos_arr = np.searchsorted(pub_ns, cutoff_ns, side="right") - 1
    causal_vals_out = np.full(len(trading_dates), np.nan, dtype=float)
    causal_obs_out = np.full(len(trading_dates), np.datetime64("NaT", "ns"), dtype="datetime64[ns]")
    valid_pos_mask = pos_arr >= 0
    if valid_pos_mask.any():
        chosen_pos = pos_arr[valid_pos_mask]
        chosen_obs_dts = pd.DatetimeIndex([causal_pub_obs_dts[p] for p in chosen_pos])
        causal_vals_out[valid_pos_mask] = np.asarray(causal_pub_vals, dtype=float)[chosen_pos]
        causal_obs_out[valid_pos_mask] = chosen_obs_dts.to_numpy(dtype="datetime64[ns]")
        if max_causal_age_days is not None:
            age_days = (trading_dates[valid_pos_mask] - chosen_obs_dts).days
            stale_mask = age_days > max_causal_age_days
            if stale_mask.any():
                valid_indices = np.flatnonzero(valid_pos_mask)
                causal_vals_out[valid_indices[stale_mask]] = np.nan
                causal_obs_out[valid_indices[stale_mask]] = np.datetime64("NaT", "ns")
    causal_base = pd.Series(causal_vals_out, index=trading_dates, dtype=float)
    causal_base.attrs["causal_obs_date_by_date"] = pd.Series(
        causal_obs_out, index=trading_dates, dtype="datetime64[ns]"
    )

    # 2. Exact independent target observations mapped at most once to first trading session >= obs_dt
    td_arr = trading_dates.to_numpy(dtype="datetime64[ns]")
    tgt_vals = pd.Series(np.nan, index=trading_dates, dtype=float)
    tgt_obs_dts = pd.Series(pd.NaT, index=trading_dates, dtype="datetime64[ns]")
    tgt_pub_dts = pd.Series(pd.NaT, index=trading_dates, dtype="datetime64[ns]")
    for obs_dt, (price, pub_dt) in sorted_obs:
        obs_np = np.datetime64(obs_dt.to_datetime64(), "ns")
        pos = int(np.searchsorted(td_arr, obs_np, side="left"))
        if 0 <= pos < len(td_arr):
            td_ts = pd.Timestamp(td_arr[pos])
            gap_days = int((td_ts - obs_dt).days)
            if 0 <= gap_days <= max_bridge_days:
                tgt_vals.iloc[pos] = float(price)
                tgt_obs_dts.iloc[pos] = obs_dt
                tgt_pub_dts.iloc[pos] = pub_dt

    return causal_base, tgt_vals, tgt_obs_dts, tgt_pub_dts


def _resolve_genuine_oos_retail_series(
    region_key: str,
    market_dates: pd.Series,
    retail_series: pd.Series,
    matched_col: Optional[str],
    market_df: pd.DataFrame,
    history_df: Optional[pd.DataFrame] = None,
    allow_explicit_observed_series: bool = False,
) -> Dict[str, Any]:
    """
    Resolves strictly genuine, geography-matched retail base and target series for OOS ECM
    validation (Issue #900).

    Fail-closed explicit provenance contract:
    - Recovers explicit provenance from `retail_series.attrs["retail_history_meta"]` or
      `market_df.attrs["retail_history_provenance"][matched_col]` (no approximate fingerprint
      caches).
    - For genuine EIA weekly series, enforces holiday-aware U.S. EIA publication dates
      (`compute_eia_weekly_publication_date`: Tuesday after regular Mondays, Wednesday after
      Monday U.S. federal holidays) with zero bfill/ffill plateaus and zero `live_price` shift.
    - For proxy/static/isolated-PADD/broader-FRED/snapshot fallbacks, never scores the proxy;
      checks genuine local offline AAA/primary observations with strict timestamp & geography
      verification, failing closed (`unavailable_proxy_rejected`) if unavailable.
    - Whenever provenance is missing/unverified (including `_generate_synthetic_*_data()` or
      unmarked DataFrames), FAILS CLOSED (`missing_provenance_rejected`, 0 targets accepted)
      unless an isolated unit test explicitly opts in via `allow_explicit_observed_series=True`
      or `retail_source == "explicit_test_observed"`.
    """
    from src.eia_retail_feed import (
        GENUINE_RETAIL_HISTORY_SOURCES,
        _parse_utc_timestamp,
        compute_eia_weekly_publication_date,
        get_observed_regional_retail_observations_with_metadata,
        lookup_retail_history_provenance,
    )

    origin_cutoffs_list = [
        _parse_utc_timestamp(v, date_only_end_of_day=True) for v in market_dates
    ]
    origin_cutoff_series = pd.Series(
        [ts if ts is not None else pd.NaT for ts in origin_cutoffs_list],
        index=market_dates.index,
        dtype="datetime64[ns]",
    )
    dt_series = origin_cutoff_series.dt.normalize()
    trading_dates = pd.DatetimeIndex(dt_series.dropna().unique()).sort_values()
    valid_cutoffs = origin_cutoff_series.dropna()
    as_of_cutoff_dt = valid_cutoffs.max() if len(valid_cutoffs) > 0 else pd.NaT
    as_of_cutoff_iso = (
        as_of_cutoff_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        if pd.notna(as_of_cutoff_dt)
        else None
    )
    origin_cutoffs_by_date = pd.Series(
        origin_cutoff_series.values, index=dt_series, dtype="datetime64[ns]"
    )
    origin_cutoffs_by_date = origin_cutoffs_by_date[origin_cutoffs_by_date.index.notna()]
    origin_cutoffs_by_date = origin_cutoffs_by_date[~origin_cutoffs_by_date.index.duplicated(keep="last")]

    def _empty_result(
        source_label: str,
        uses_unshifted: bool = True,
        training_series_is_genuine: bool = False,
    ) -> Dict[str, Any]:
        empty_f = pd.Series(np.nan, index=trading_dates, dtype=float)
        empty_dt = pd.Series(pd.NaT, index=trading_dates, dtype="datetime64[ns]")
        return {
            "causal_base_by_date": empty_f,
            "causal_base_aligned": pd.Series(np.nan, index=market_dates.index, dtype=float),
            "causal_obs_date_by_date": empty_dt.copy(),
            "causal_obs_date_aligned": pd.Series(pd.NaT, index=market_dates.index, dtype="datetime64[ns]"),
            "observed_target_by_date": empty_f.copy(),
            "observed_obs_date_by_date": empty_dt,
            "observed_pub_date_by_date": empty_dt.copy(),
            "as_of_cutoff_date": as_of_cutoff_dt,
            "uses_unshifted_eval_space": uses_unshifted,
            "has_genuine_observations": False,
            "training_series_is_genuine": bool(training_series_is_genuine),
            "source": source_label,
        }

    def _resolve_explicit_daily_series(source_label: str) -> Dict[str, Any]:
        ret_by_date = _build_date_indexed_series(dt_series, retail_series).reindex(trading_dates)
        valid_vals = ret_by_date.dropna().to_numpy(dtype=float)
        if len(valid_vals) < 2 or float(np.var(valid_vals)) < 1e-6:
            return _empty_result(
                "constant_series_rejected",
                uses_unshifted=False,
                training_series_is_genuine=False,
            )

        obs_mask_col = f"{matched_col}_is_observed" if matched_col else None
        if obs_mask_col and obs_mask_col in market_df.columns:
            mask_raw = pd.Series(market_df[obs_mask_col].values, index=dt_series)
            mask_by_date = mask_raw[~mask_raw.index.duplicated(keep="last")].reindex(trading_dates).fillna(False).astype(bool)
            tgt_vals = ret_by_date.where(mask_by_date, np.nan)
            obs_dts = pd.Series(trading_dates, index=trading_dates).where(mask_by_date, pd.NaT)
            causal_base = tgt_vals.ffill()
            causal_obs_dts = obs_dts.ffill()
            aligned_full = causal_base.reindex(dt_series).to_numpy(dtype=float)
            aligned_obs_full = causal_obs_dts.reindex(dt_series).to_numpy(dtype="datetime64[ns]")
            return {
                "causal_base_by_date": causal_base,
                "causal_base_aligned": pd.Series(aligned_full, index=market_dates.index, dtype=float),
                "causal_obs_date_by_date": causal_obs_dts,
                "causal_obs_date_aligned": pd.Series(aligned_obs_full, index=market_dates.index, dtype="datetime64[ns]"),
                "observed_target_by_date": tgt_vals,
                "observed_obs_date_by_date": obs_dts,
                "observed_pub_date_by_date": obs_dts,
                "as_of_cutoff_date": as_of_cutoff_dt,
                "uses_unshifted_eval_space": False,
                "has_genuine_observations": bool(tgt_vals.notna().any()),
                "training_series_is_genuine": True,
                "source": "explicit_masked_observed",
            }

        obs_dts = pd.Series(trading_dates, index=trading_dates).where(ret_by_date.notna(), pd.NaT)
        aligned_full = ret_by_date.reindex(dt_series).to_numpy(dtype=float)
        aligned_obs_full = obs_dts.reindex(dt_series).to_numpy(dtype="datetime64[ns]")
        return {
            "causal_base_by_date": ret_by_date,
            "causal_base_aligned": pd.Series(aligned_full, index=market_dates.index, dtype=float),
            "causal_obs_date_by_date": obs_dts,
            "causal_obs_date_aligned": pd.Series(aligned_obs_full, index=market_dates.index, dtype="datetime64[ns]"),
            "observed_target_by_date": ret_by_date,
            "observed_obs_date_by_date": obs_dts,
            "observed_pub_date_by_date": obs_dts,
            "as_of_cutoff_date": as_of_cutoff_dt,
            "uses_unshifted_eval_space": False,
            "has_genuine_observations": True,
            "training_series_is_genuine": True,
            "source": source_label,
        }

    prov = lookup_retail_history_provenance(
        region_key,
        market_dates,
        retail_series,
        market_df=market_df,
        col_name=matched_col,
    )
    if prov is not None:
        if prov.get("retail_source") == "explicit_test_observed":
            raw_test_obs = prov.get("raw_observed_prices")
            if isinstance(raw_test_obs, dict) and raw_test_obs:
                causal_base, tgt_vals, tgt_obs_dts, tgt_pub_dts = _build_observed_retail_maps(
                    raw_test_obs,
                    trading_dates,
                    max_bridge_days=int(prov.get("max_bridge_days", 0)),
                    pub_lag_days=int(prov.get("pub_lag_days", 0)),
                    pub_dates_by_obs_date=prov.get("raw_observed_pub_dates"),
                    as_of_cutoff=as_of_cutoff_iso,
                    origin_cutoffs_by_date=origin_cutoffs_by_date,
                )
                aligned_full = causal_base.reindex(dt_series).to_numpy(dtype=float)
                c_obs_by_date = causal_base.attrs.get(
                    "causal_obs_date_by_date",
                    pd.Series(pd.NaT, index=trading_dates, dtype="datetime64[ns]"),
                )
                return {
                    "causal_base_by_date": causal_base,
                    "causal_base_aligned": pd.Series(aligned_full, index=market_dates.index, dtype=float),
                    "causal_obs_date_by_date": c_obs_by_date,
                    "causal_obs_date_aligned": pd.Series(
                        c_obs_by_date.reindex(dt_series).to_numpy(dtype="datetime64[ns]"),
                        index=market_dates.index,
                        dtype="datetime64[ns]",
                    ),
                    "observed_target_by_date": tgt_vals,
                    "observed_obs_date_by_date": tgt_obs_dts,
                    "observed_pub_date_by_date": tgt_pub_dts,
                    "as_of_cutoff_date": as_of_cutoff_dt,
                    "uses_unshifted_eval_space": bool(prov.get("uses_unshifted_eval_space", False)),
                    "has_genuine_observations": bool(tgt_vals.notna().any()),
                    "training_series_is_genuine": True,
                    "source": "explicit_test_observed",
                }
            return _resolve_explicit_daily_series("explicit_test_observed")

        prov_is_genuine = (
            prov.get("retail_source") in GENUINE_RETAIL_HISTORY_SOURCES
            and prov.get("is_proxy_or_fallback") is False
            and prov.get("is_broader_geography_fallback") is False
            and prov.get("is_snapshot_fallback") is False
            and prov.get("is_unverified_legacy_cache") is False
        )
        if prov_is_genuine and prov.get("raw_observed_prices"):
            # Post-April 2025 U.S. EIA weekly retail gasoline surveys publish Tuesday morning
            # for regular Mondays and Wednesday following Monday U.S. federal holidays.
            causal_base, tgt_vals, tgt_obs_dts, tgt_pub_dts = _build_observed_retail_maps(
                prov["raw_observed_prices"],
                trading_dates,
                max_bridge_days=4,
                pub_dates_by_obs_date=prov.get("raw_observed_pub_dates"),
                pub_date_fn=compute_eia_weekly_publication_date,
                as_of_cutoff=as_of_cutoff_iso,
                origin_cutoffs_by_date=origin_cutoffs_by_date,
            )
            aligned_full = causal_base.reindex(dt_series).to_numpy(dtype=float)
            c_obs_by_date = causal_base.attrs.get(
                "causal_obs_date_by_date",
                pd.Series(pd.NaT, index=trading_dates, dtype="datetime64[ns]"),
            )
            aligned_obs_full = c_obs_by_date.reindex(dt_series).to_numpy(dtype="datetime64[ns]")
            if _has_intraday_origins(market_dates):
                # Per-row strict causal join for intraday market bars (Issue #904): date-keyed
                # alignment keeps only the last bar's cutoff per date and would leak a same-day
                # release into earlier pre-release bars. Daily frames keep the date-keyed path.
                from src.feature_engineering import (
                    RETAIL_CAUSAL_OBS_DATE_COL,
                    RETAIL_CAUSAL_VALUE_COL,
                    align_retail_observations_causally,
                    retail_provenance_causal_availability,
                )

                row_causal = align_retail_observations_causally(
                    market_dates,
                    prov["raw_observed_prices"],
                    retail_provenance_causal_availability(prov),
                )
                aligned_full = row_causal[RETAIL_CAUSAL_VALUE_COL].to_numpy(dtype=float)
                aligned_obs_full = row_causal[RETAIL_CAUSAL_OBS_DATE_COL].to_numpy(dtype="datetime64[ns]")
            return {
                "causal_base_by_date": causal_base,
                "causal_base_aligned": pd.Series(aligned_full, index=market_dates.index, dtype=float),
                "causal_obs_date_by_date": c_obs_by_date,
                "causal_obs_date_aligned": pd.Series(
                    aligned_obs_full,
                    index=market_dates.index,
                    dtype="datetime64[ns]",
                ),
                "observed_target_by_date": tgt_vals,
                "observed_obs_date_by_date": tgt_obs_dts,
                "observed_pub_date_by_date": tgt_pub_dts,
                "as_of_cutoff_date": as_of_cutoff_dt,
                "uses_unshifted_eval_space": True,
                "has_genuine_observations": bool(tgt_vals.notna().any()),
                "training_series_is_genuine": True,
                "source": prov.get("retail_source", "eia_weekly_observed"),
            }

        # Proxy/static/isolated-PADD/broader-FRED/snapshot fallback: never score or train production ECM
        # on the proxy `retail_series`; check strictly verified genuine local AAA/primary observations.
        obs_dict, obs_pub_dates, obs_src = get_observed_regional_retail_observations_with_metadata(
            region_key,
            market_dates,
            include_cached_aaa=True,
            history_df=history_df,
            as_of_cutoff=as_of_cutoff_iso,
        )
        if obs_dict:
            is_aaa = obs_src == "aaa_daily_observed"
            causal_base, tgt_vals, tgt_obs_dts, tgt_pub_dts = _build_observed_retail_maps(
                obs_dict,
                trading_dates,
                max_bridge_days=0 if is_aaa else 4,
                max_causal_age_days=7 if is_aaa else None,
                pub_lag_days=1,
                pub_dates_by_obs_date=obs_pub_dates,
                pub_date_fn=None if is_aaa else compute_eia_weekly_publication_date,
                as_of_cutoff=as_of_cutoff_iso,
                origin_cutoffs_by_date=origin_cutoffs_by_date,
            )
            aligned_full = causal_base.reindex(dt_series).to_numpy(dtype=float)
            c_obs_by_date = causal_base.attrs.get(
                "causal_obs_date_by_date",
                pd.Series(pd.NaT, index=trading_dates, dtype="datetime64[ns]"),
            )
            return {
                "causal_base_by_date": causal_base,
                "causal_base_aligned": pd.Series(aligned_full, index=market_dates.index, dtype=float),
                "causal_obs_date_by_date": c_obs_by_date,
                "causal_obs_date_aligned": pd.Series(
                    c_obs_by_date.reindex(dt_series).to_numpy(dtype="datetime64[ns]"),
                    index=market_dates.index,
                    dtype="datetime64[ns]",
                ),
                "observed_target_by_date": tgt_vals,
                "observed_obs_date_by_date": tgt_obs_dts,
                "observed_pub_date_by_date": tgt_pub_dts,
                "as_of_cutoff_date": as_of_cutoff_dt,
                "uses_unshifted_eval_space": True,
                "has_genuine_observations": bool(tgt_vals.notna().any()),
                "training_series_is_genuine": False,
                "source": obs_src,
            }

        return _empty_result(
            "unavailable_proxy_rejected",
            uses_unshifted=True,
            training_series_is_genuine=False,
        )

    # Fail closed when provenance is missing/unverified unless explicitly opted-in by isolated unit tests
    if not allow_explicit_observed_series:
        return _empty_result(
            "missing_provenance_rejected",
            uses_unshifted=True,
            training_series_is_genuine=False,
        )

    return _resolve_explicit_daily_series("explicit_observed_series")


def _resolve_production_ecm_fit_series(
    oos_info: Dict[str, Any],
    retail_series: pd.Series,
    live_anchor: Optional[float],
    market_dates: Optional[pd.Series] = None,
    region_key: Optional[str] = None,
    as_of_date: Optional[Any] = None,
) -> Optional[pd.Series]:
    """
    Resolves the strictly causal retail series used to fit production `AsymmetricECM` (Issue #900).

    - When `uses_unshifted_eval_space` is True:
      * Requires `has_genuine_observations` and non-empty `causal_base_aligned.dropna()`, which
        strictly excludes unpublished observations (`pub_date > as_of_cutoff_dt`) and has zero
        `.bfill()` prefix.
      * When `market_dates` and `region_key` are supplied, normalizes historical causal retail
        prices and `live_anchor` onto a consistent point-in-time constant-statutory-tax basis
        (`announced_on <= min(obs_date, as_of_date)`) so temporary statutory tax holidays do not
        corrupt long-run cointegration equilibrium margins or post-holiday level anchoring.
      * When `training_series_is_genuine` is True (genuine EIA weekly series) and a finite
        `live_anchor` is available, level-anchors strictly from the latest published causal
        observation (`offset = float(live_const_tax) - float(valid_causal.iloc[-1])`).
      * When `not training_series_is_genuine` (proxy series with recovered genuine AAA
        observations), fits directly on `causal_base_aligned` (caller requires cointegration).
    - When `not uses_unshifted_eval_space` and `training_series_is_genuine` (explicit unshifted
      test daily series), fits on `retail_series` (PIT-tax-normalized when `market_dates` and
      `region_key` are supplied).
    - Never fits production ECM on proxy/unverified series without genuine observations.
    """
    train_genuine = bool(oos_info.get("training_series_is_genuine", False))
    has_genuine_obs = bool(oos_info.get("has_genuine_observations", False))
    uses_unshifted = bool(oos_info.get("uses_unshifted_eval_space", False))

    eff_cutoff = as_of_date if as_of_date is not None else oos_info.get("as_of_cutoff_date")
    live_relief = 0.0
    if market_dates is not None and region_key and eff_cutoff is not None:
        live_relief = _compute_pit_tax_relief_at_origin(
            region_key,
            eff_cutoff,
            as_of_date=eff_cutoff,
        )

    if uses_unshifted:
        if not has_genuine_obs:
            return None
        causal_aligned = oos_info.get("causal_base_aligned")
        if causal_aligned is None:
            return None
        relief_aligned: Optional[pd.Series] = None
        if market_dates is not None and region_key:
            obs_dates_for_fit = _resolve_causal_obs_dates_for_series(causal_aligned, market_dates, oos_info)
            relief_aligned = _compute_pit_tax_relief_series(
                region_key,
                obs_dates_for_fit,
                max_as_of_date=eff_cutoff,
                as_of_dates_col=market_dates,
            )
        base_for_fit = (
            causal_aligned + relief_aligned.reindex(causal_aligned.index).fillna(0.0)
            if relief_aligned is not None
            else causal_aligned
        )
        valid_causal = base_for_fit.dropna()
        if valid_causal.empty:
            return None
        if train_genuine:
            if live_anchor is not None and pd.notna(live_anchor):
                try:
                    anchor_val = float(live_anchor)
                except (TypeError, ValueError):
                    anchor_val = float("nan")
                if np.isfinite(anchor_val):
                    offset = (anchor_val + live_relief) - float(valid_causal.iloc[-1])
                    return base_for_fit + offset
            return base_for_fit
        return base_for_fit

    if train_genuine:
        if market_dates is not None and region_key:
            obs_dates_for_fit = _resolve_causal_obs_dates_for_series(retail_series, market_dates, oos_info)
            relief_aligned = _compute_pit_tax_relief_series(
                region_key,
                obs_dates_for_fit,
                max_as_of_date=eff_cutoff,
                as_of_dates_col=market_dates,
            )
            return retail_series + relief_aligned.reindex(retail_series.index).fillna(0.0)
        return retail_series
    return None


def _evaluate_historical_ecm_and_oos_maes(
    region_key: str,
    horizon_days: int,
    h_test_dates: pd.Series,
    rbob_hist: pd.Series,
    whl_delta_hybrid_hist: np.ndarray,
    whl_delta_quant_hist: np.ndarray,
    hist_base: pd.Series,
    ca_mult: float,
    is_ca: bool,
    oos_retail_info: Dict[str, Any],
    eval_ecm_model: Optional[AsymmetricECM],
    full_ecm_model: Optional[AsymmetricECM] = None,
) -> Tuple[pd.Series, pd.Series, Dict[str, Optional[float]]]:
    """
    Runs strictly causal historical ECM & additive pass-through forecasts with IDENTICAL
    causally Stage-1-gated wholesale deltas, and computes PIT-safe OOS retail validation MAEs
    exclusively on genuine observed target prices (Issues #862, #900).

    - Never uses `full_ecm_model` for historical backfill trajectories (zero full-history leakage).
    - Always includes announced forward tax deltas (`hist_tax_vals`) on both ECM and no-ECM
      additive pass-through fallback paths.
    - Aligns each test origin's target date via the NYMEX trading calendar (`add_trading_days`)
      rather than positional `pos + horizon_days`.
    """
    del full_ecm_model  # Intentionally unused: historical backfills must never use full-history ECM fits.
    n_test = len(h_test_dates)
    rbob_arr = pd.to_numeric(rbob_hist, errors="coerce").to_numpy(dtype=float)
    base_arr = pd.to_numeric(hist_base, errors="coerce").to_numpy(dtype=float)

    hist_tax_vals = np.zeros(n_test, dtype=float)
    for idx in range(n_test):
        t_date = str(h_test_dates.iloc[idx] if hasattr(h_test_dates, "iloc") else h_test_dates[idx])
        hist_tax_vals[idx] = float(get_known_future_tax_deltas(region=region_key, as_of_date=t_date, horizon_days=horizon_days))

    prop_hist_pred = pd.Series(
        base_arr + (whl_delta_hybrid_hist * ca_mult) + hist_tax_vals,
        index=h_test_dates.index,
        dtype=float,
    )
    prop_hist_quant = pd.Series(
        base_arr + (whl_delta_quant_hist * ca_mult) + hist_tax_vals,
        index=h_test_dates.index,
        dtype=float,
    )

    oos_maes: Dict[str, Optional[float]] = {}
    uses_unshifted = bool(oos_retail_info.get("uses_unshifted_eval_space", False))
    has_genuine_obs = bool(oos_retail_info.get("has_genuine_observations", False))
    test_dts_norm = _to_naive_utc_dt_series(h_test_dates).dt.normalize()
    eval_base_vals: Optional[np.ndarray] = None

    # 1. Strictly PIT-safe OOS retail validation using train-split-only ECM & genuine observed targets
    oos_ecm_pred_s: Optional[pd.Series] = None
    oos_ecm_quant_s: Optional[pd.Series] = None
    if eval_ecm_model is not None and eval_ecm_model.is_fitted and has_genuine_obs:
        from src.market_calendar import get_trading_calendar

        eval_base_vals = oos_retail_info["causal_base_by_date"].reindex(test_dts_norm).to_numpy(dtype=float)
        obs_tgt_map = oos_retail_info["observed_target_by_date"]
        obs_dt_map = oos_retail_info["observed_obs_date_by_date"]
        obs_pub_map = oos_retail_info.get("observed_pub_date_by_date", obs_dt_map)
        as_of_cutoff_dt = oos_retail_info.get("as_of_cutoff_date", pd.NaT)

        cal = get_trading_calendar()
        target_dt_list = [
            pd.Timestamp(cal.add_trading_days(orig_dt, int(horizon_days))).normalize()
            if pd.notna(orig_dt)
            else pd.NaT
            for orig_dt in test_dts_norm
        ]
        target_dts_norm = pd.Series(target_dt_list, index=test_dts_norm.index, dtype="datetime64[ns]")

        eval_target_vals = np.full(n_test, np.nan, dtype=float)
        for idx in range(n_test):
            orig_dt = test_dts_norm.iloc[idx]
            tgt_dt = target_dts_norm.iloc[idx]
            if pd.isna(orig_dt) or pd.isna(tgt_dt):
                continue
            if tgt_dt in obs_tgt_map.index:
                t_val = obs_tgt_map.loc[tgt_dt]
                obs_dt = obs_dt_map.loc[tgt_dt]
                pub_dt = obs_pub_map.loc[tgt_dt] if tgt_dt in obs_pub_map.index else obs_dt
                # Require genuine independent observation strictly newer than origin date
                # and strictly published on or before the pipeline as-of cutoff.
                pub_ok = pd.isna(as_of_cutoff_dt) or (pd.notna(pub_dt) and pub_dt <= as_of_cutoff_dt)
                if pd.notna(t_val) and np.isfinite(float(t_val)) and pd.notna(obs_dt) and obs_dt > orig_dt and pub_ok:
                    eval_target_vals[idx] = float(t_val)

        oos_pred_vals = np.full(n_test, np.nan, dtype=float)
        oos_quant_vals = np.full(n_test, np.nan, dtype=float)
        use_pit_tax_norm = getattr(eval_ecm_model, "_pit_tax_normalized_region", None) == region_key
        if use_pit_tax_norm:
            obs_by_date_map = oos_retail_info.get("causal_obs_date_by_date")
            if isinstance(obs_by_date_map, pd.Series) and not obs_by_date_map.empty:
                test_obs_dts = pd.Series(
                    obs_by_date_map.reindex(test_dts_norm).to_numpy(dtype="datetime64[ns]"),
                    index=h_test_dates.index,
                    dtype="datetime64[ns]",
                )
            else:
                test_obs_dts = _resolve_causal_obs_dates_for_series(
                    pd.Series(eval_base_vals, index=h_test_dates.index, dtype=float),
                    h_test_dates,
                )
            base_relief_vals = _compute_pit_tax_relief_series(
                region_key,
                test_obs_dts,
                as_of_dates_col=h_test_dates,
            ).to_numpy(dtype=float)
            orig_relief_vals = _compute_pit_tax_relief_series(
                region_key,
                h_test_dates,
                as_of_dates_col=h_test_dates,
            ).to_numpy(dtype=float)
        else:
            base_relief_vals = np.zeros(n_test, dtype=float)
            orig_relief_vals = np.zeros(n_test, dtype=float)
        for idx in range(n_test):
            t_ret = eval_base_vals[idx]
            t_whl = rbob_arr[idx]
            if not (np.isfinite(t_ret) and np.isfinite(t_whl)):
                continue
            base_rel = float(base_relief_vals[idx])
            orig_rel = float(orig_relief_vals[idx])
            if use_pit_tax_norm and (base_rel != 0.0 or orig_rel != 0.0):
                const_pred = eval_ecm_model.forecast_horizon(
                    current_retail=float(t_ret) + base_rel,
                    current_wholesale=float(t_whl),
                    future_wholesale_deltas=[float(whl_delta_hybrid_hist[idx])],
                    horizon_days=horizon_days,
                    forward_tax_delta=0.0,
                    is_california=is_ca,
                )
                const_quant = eval_ecm_model.forecast_horizon(
                    current_retail=float(t_ret) + base_rel,
                    current_wholesale=float(t_whl),
                    future_wholesale_deltas=[float(whl_delta_quant_hist[idx])],
                    horizon_days=horizon_days,
                    forward_tax_delta=0.0,
                    is_california=is_ca,
                )
                oos_pred_vals[idx] = round(float(const_pred) - orig_rel + float(hist_tax_vals[idx]), 4)
                oos_quant_vals[idx] = round(float(const_quant) - orig_rel + float(hist_tax_vals[idx]), 4)
            else:
                oos_pred_vals[idx] = eval_ecm_model.forecast_horizon(
                    current_retail=float(t_ret),
                    current_wholesale=float(t_whl),
                    future_wholesale_deltas=[float(whl_delta_hybrid_hist[idx])],
                    horizon_days=horizon_days,
                    forward_tax_delta=float(hist_tax_vals[idx]),
                    is_california=is_ca,
                )
                oos_quant_vals[idx] = eval_ecm_model.forecast_horizon(
                    current_retail=float(t_ret),
                    current_wholesale=float(t_whl),
                    future_wholesale_deltas=[float(whl_delta_quant_hist[idx])],
                    horizon_days=horizon_days,
                    forward_tax_delta=float(hist_tax_vals[idx]),
                    is_california=is_ca,
                )

        oos_ecm_pred_s = pd.Series(oos_pred_vals, index=h_test_dates.index, dtype=float)
        oos_ecm_quant_s = pd.Series(oos_quant_vals, index=h_test_dates.index, dtype=float)
        oos_prop_with_tax = pd.Series(
            eval_base_vals + (whl_delta_hybrid_hist * ca_mult) + hist_tax_vals,
            index=h_test_dates.index,
            dtype=float,
        )
        oos_maes = _compute_oos_retail_validation_maes(
            base_s=pd.Series(eval_base_vals, index=h_test_dates.index, dtype=float),
            ecm_pred_s=oos_ecm_pred_s,
            prop_pred_s=oos_prop_with_tax,
            horizon_days=horizon_days,
            target_s=pd.Series(eval_target_vals, index=h_test_dates.index, dtype=float),
            target_dates=target_dts_norm,
            as_of_cutoff_date=as_of_cutoff_dt,
        )

    # 2. Strictly causal historical backfill trajectories (NEVER uses full_ecm_model; always includes hist_tax_vals).
    # When `uses_unshifted` is True, NEVER fall back to shifted/bfilled `prop_hist_pred` / `prop_hist_quant`:
    # rows without a finite causal base in `causal_base_by_date` (including pre-first-observation rows and
    # all rows when `has_genuine_observations` is False) MUST remain `np.nan` (zero future leakage).
    if uses_unshifted:
        if has_genuine_obs and "causal_base_by_date" in oos_retail_info:
            cb_vals = (
                eval_base_vals
                if eval_base_vals is not None
                else oos_retail_info["causal_base_by_date"].reindex(test_dts_norm).to_numpy(dtype=float)
            )
            causal_prop_pred = pd.Series(
                cb_vals + (whl_delta_hybrid_hist * ca_mult) + hist_tax_vals,
                index=h_test_dates.index,
                dtype=float,
            )
            causal_prop_quant = pd.Series(
                cb_vals + (whl_delta_quant_hist * ca_mult) + hist_tax_vals,
                index=h_test_dates.index,
                dtype=float,
            )
            if oos_ecm_pred_s is not None:
                hist_pred = oos_ecm_pred_s.fillna(causal_prop_pred)
                hist_quant = (
                    oos_ecm_quant_s.fillna(causal_prop_quant)
                    if oos_ecm_quant_s is not None
                    else causal_prop_quant
                )
            else:
                hist_pred = causal_prop_pred
                hist_quant = causal_prop_quant
        else:
            hist_pred = pd.Series(np.nan, index=h_test_dates.index, dtype=float)
            hist_quant = pd.Series(np.nan, index=h_test_dates.index, dtype=float)
    elif oos_ecm_pred_s is not None:
        hist_pred = oos_ecm_pred_s.fillna(prop_hist_pred)
        hist_quant = (
            oos_ecm_quant_s.fillna(prop_hist_quant)
            if oos_ecm_quant_s is not None
            else prop_hist_quant
        )
    else:
        hist_pred = prop_hist_pred
        hist_quant = prop_hist_quant

    return hist_pred, hist_quant, oos_maes


def run_regional_pipeline(
    region_id: str,
    live_pump_price: Optional[float] = None,
    use_llm_api: bool = False,
    model_type: str = "ridge",
    log_wandb: bool = False
) -> Dict[str, Any]:
    """
    Executes the standardized 6-step localized forecasting pipeline for any regional calibration hub (Issue #433).
    
    1. Ingest Market Data for Region & Calibrate Live Pump Price
    2. Extract Features from Regional News, Weather, Maritime & Social Feeds
    3. Multi-Horizon Feature Engineering (1D-5D) with Region-Specific Routing & RVP
    4. Model Training & Ablation Evaluation
    5. Real-Time Scenario Simulations
    6. MLOps Prediction Logging & Scoreboard Backfilling
    """
    reg_clean = region_id.lower().strip()
    meta = get_regional_metadata(reg_clean)
    display_name = meta.get("display_name", region_id.title())
    
    mod_info = REGION_MODULE_MAP.get(reg_clean)
    if mod_info:
        module_path, fetch_fn_name, events_fn_name, default_logger_key = mod_info
        logger_region_key = meta.get("logger_region_key", default_logger_key)
        reg_module = importlib.import_module(module_path)
        fetch_market_fn = getattr(reg_module, fetch_fn_name)
        get_events_fn = getattr(reg_module, events_fn_name)
    else:
        logger_region_key = meta.get("logger_region_key", display_name.replace(" ", "_"))
        from src.data_ingestion import fetch_market_data
        fetch_market_fn = lambda start_date="2022-01-01", live_current_price=None: fetch_market_data(start_date=start_date)
        get_events_fn = lambda: []

    from src.locations.specs import get_region_spec
    from src.metro_nowcast import nowcast_metro_price

    spec = get_region_spec(reg_clean)
    if spec:
        display_name = spec.display_name

    if live_pump_price is None:
        live_res = fetch_live_metro_retail_price(logger_region_key)
        raw_price = float(live_res["price"])
        nowcast_res = nowcast_metro_price(logger_region_key, live_price=raw_price)
        live_pump_price = float(nowcast_res["filtered_nowcast"])
    else:
        nowcast_res = nowcast_metro_price(logger_region_key, live_price=live_pump_price)

    logger.info(f"Executing Regional Pipeline for '{display_name}' ({logger_region_key}) | Nowcast Anchor: ${live_pump_price:.3f}/gal (SE: ${nowcast_res['nowcast_std_err']:.4f})")

    # Step 1: Ingest Market Data for Region
    import inspect
    sig = inspect.signature(fetch_market_fn)
    kwargs = {"start_date": "2022-01-01"}
    if logger_region_key == "BayArea_CA" and "live_bayarea_price" in sig.parameters:
        kwargs["live_bayarea_price"] = live_pump_price
    elif logger_region_key == "Cincinnati_KY" and "live_ky_price" in sig.parameters:
        kwargs["live_ky_price"] = live_pump_price
    elif "live_current_price" in sig.parameters:
        kwargs["live_current_price"] = live_pump_price
    elif "live_pump_price" in sig.parameters:
        kwargs["live_pump_price"] = live_pump_price
    elif "live_oakland_price" in sig.parameters:
        kwargs["live_oakland_price"] = live_pump_price
    elif "live_oh_price" in sig.parameters:
        kwargs["live_oh_price"] = live_pump_price

    market_df = fetch_market_fn(**kwargs)

    # Step 2: Extract Features from Localized News & Feeds
    events_raw = get_events_fn()
    has_events = False
    if events_raw is not None:
        if isinstance(events_raw, pd.DataFrame):
            has_events = not events_raw.empty
        elif hasattr(events_raw, '__len__'):
            has_events = len(events_raw) > 0
        else:
            has_events = bool(events_raw)

    events_df = process_event_dataset(events_raw, use_llm_api=use_llm_api) if has_events else None

    # Step 3 & 4: Multi-Horizon Feature Engineering & Model Training (1D-5D)
    multi_horizon_results = train_multi_horizon_models(
        market_df=market_df,
        events_df=events_df,
        horizons=[1, 2, 3, 4, 5],
        region=logger_region_key,
        model_type=model_type,
        log_wandb=log_wandb
    )
    results = multi_horizon_results[5]
    splits = results['splits']
    results['multi_horizon_results'] = multi_horizon_results
    results['nowcast'] = nowcast_res
    if spec:
        results['region_spec'] = spec

    reg_ca_check = f"{reg_clean}_{logger_region_key.lower()}"
    is_ca = bool(
        "_ca" in reg_ca_check
        or "oakland" in reg_ca_check
        or "bayarea" in reg_ca_check
        or "bay_area" in reg_ca_check
        or "los_angeles" in reg_ca_check
    )
    ca_pass_through_mult = 1.0325 if is_ca else 1.0

    # Step 5: Real-Time Scenario Simulations & Prediction Logging
    last_row_hybrid_5 = splits.get('X_live_hybrid', splits['X_test_hybrid'].iloc[-1:])
    raw_pred_5 = float(results.get('live_pred_price', results['model_hybrid'].predict(last_row_hybrid_5)[0]))
    last_hist_5 = float(splits.get('live_current_price', splits['test_df']['gasoline_rbob'].iloc[-1]))
    base_delta_5 = (raw_pred_5 - last_hist_5) if last_hist_5 > 0 else 0.0
    baseline_forecast = max(0.10, live_pump_price + (base_delta_5 * ca_pass_through_mult))

    default_scenarios = [
        {"name": "Scenario 1: Regional Supply Disruption", "headline": "Regional refinery flaring and rack outage halts distribution.", "shock_pct": 0.045},
        {"name": "Scenario 2: Key Pipeline Constraint", "headline": "Major pipeline batch throttling reduces wholesale terminal intake.", "shock_pct": 0.035},
        {"name": "Scenario 3: Severe Weather Shock", "headline": "Severe storm disruption impacts coastal fuel logistics and rack operations.", "shock_pct": 0.030},
        {"name": "Scenario 4: Maritime Chokepoint Detour", "headline": "International maritime bottleneck forces vessel rerouting and freight increases.", "shock_pct": 0.025},
        {"name": "Scenario 5: Executive Policy Action", "headline": "Executive social post announces trade and tariff policy revisions.", "shock_pct": -0.020},
    ]

    scenario_results = []
    for sc in default_scenarios:
        shock_pct = sc["shock_pct"]
        sim_price = baseline_forecast * (1.0 + shock_pct)
        dollar_change = sim_price - baseline_forecast
        pct_change = (dollar_change / baseline_forecast) * 100
        scenario_results.append({
            "Scenario": sc["name"],
            "Adjusted 5D Price": f"${sim_price:.3f}/gal",
            "Impact ($)": f"{dollar_change:+.3f}/gal",
            "Impact (%)": f"{pct_change:+.2f}%"
        })

    last_date = market_df['date'].iloc[-1]
    latest_rbob = market_df['gasoline_rbob'].iloc[-1]

    def _candidate_retail_columns(alias_key: str, region_key: str) -> List[str]:
        """Builds ordered candidate retail column names across regional aliases (Issue #785)."""
        cands: List[str] = []
        reg_low = region_key.lower()
        for prefix in (alias_key, reg_low):
            col = f"{prefix}_retail_gasoline"
            if col not in cands:
                cands.append(col)
            parts = prefix.rsplit("_", 1)
            if len(parts) == 2 and len(parts[1]) == 2 and parts[1].isalpha():
                city_col = f"{parts[0]}_retail_gasoline"
                if city_col not in cands:
                    cands.append(city_col)
        if region_key == "BayArea_CA" and "bayarea_avg_retail_gasoline" not in cands:
            cands.insert(0, "bayarea_avg_retail_gasoline")
        return cands

    test_start_dt: Optional[pd.Timestamp] = None
    try:
        from src.eia_retail_feed import _parse_utc_timestamp

        test_dates_ref = splits.get('test_df', pd.DataFrame()).get('date')
        if test_dates_ref is not None and len(test_dates_ref) > 0:
            test_start_dt = _parse_utc_timestamp(test_dates_ref.iloc[0], date_only_end_of_day=False)
    except Exception:
        test_start_dt = None

    # Closed-loop 14-day two-stage live skill guardrail check (read ledger once per region, Issues #214, #732, #778, #900)
    _hist_once = pd.DataFrame()
    primary_scoreboard: Optional[Dict[str, Any]] = None
    primary_horizon_scoreboards: Dict[int, Dict[str, Any]] = {}
    sec_scoreboards: Dict[str, Dict[str, Any]] = {}
    sec_horizon_scoreboards: Dict[str, Dict[int, Dict[str, Any]]] = {}
    try:
        from src.prediction_logger import read_prediction_history, compute_rolling_scoreboard_metrics
        _hist_once = read_prediction_history()
        if not _hist_once.empty:
            primary_scoreboard = compute_rolling_scoreboard_metrics(
                window_days=14,
                region=logger_region_key,
                include_retroactive=False,
                df=_hist_once
            )
            for _h_sb in (1, 2, 3, 4, 5):
                primary_horizon_scoreboards[_h_sb] = compute_rolling_scoreboard_metrics(
                    window_days=14,
                    region=logger_region_key,
                    horizon_days=_h_sb,
                    include_retroactive=False,
                    df=_hist_once
                )
            for sec_key in ("BayArea_CA", "Cincinnati_KY"):
                sec_scoreboards[sec_key] = compute_rolling_scoreboard_metrics(
                    window_days=14,
                    region=sec_key,
                    include_retroactive=False,
                    df=_hist_once
                )
                sec_horizon_scoreboards[sec_key] = {
                    _h_sb: compute_rolling_scoreboard_metrics(
                        window_days=14,
                        region=sec_key,
                        horizon_days=_h_sb,
                        include_retroactive=False,
                        df=_hist_once
                    )
                    for _h_sb in (1, 2, 3, 4, 5)
                }
    except Exception as e:
        logger.debug(f"Notice checking rolling degradation guardrail for {logger_region_key}: {e}")

    # Resolve primary regional retail series ONCE per run and fit Asymmetric Pass-Through ECM (Issues #443, #607, #608, #732, #785, #862, #900)
    candidate_reg_cols = _candidate_retail_columns(reg_clean, logger_region_key)
    wholesale_series = market_df['gasoline_rbob']
    retail_series = None
    matched_primary_col: Optional[str] = None
    for cand_col in candidate_reg_cols:
        if cand_col in market_df.columns:
            cand_series = market_df[cand_col]
            spread_var = float(np.var((cand_series - wholesale_series).dropna().values))
            if spread_var >= 1e-6:
                retail_series = cand_series
                matched_primary_col = cand_col
                break
    if retail_series is None:
        from src.eia_retail_feed import get_regional_retail_history
        retail_series = get_regional_retail_history(logger_region_key, market_df['date'], live_pump_price)
    primary_retail_by_date = _build_date_indexed_series(market_df['date'], retail_series)
    primary_oos_retail_info = _resolve_genuine_oos_retail_series(
        region_key=logger_region_key,
        market_dates=market_df['date'],
        retail_series=retail_series,
        matched_col=matched_primary_col,
        market_df=market_df,
        history_df=_hist_once,
    )

    # NEVER fit production `ecm_model` on a proxy, unverified, or unpublished tail of `retail_series` (Issue #900).
    # - Genuine EIA series (`uses_unshifted_eval_space=True`, `training_series_is_genuine=True`): fit
    #   strictly on `causal_base_aligned` (excluding observations with `pub_date > as_of_cutoff_dt`
    #   and zero `.bfill()` prefix), level-anchored strictly from the latest published causal observation.
    # - Proxy/fallback `retail_series` with recovered genuine AAA/primary observations: fit `ecm_model`
    #   strictly on `causal_base_aligned` and require Engle-Granger cointegration.
    # - Explicit unshifted test daily series (`uses_unshifted_eval_space=False`, `training_series_is_genuine=True`):
    #   fit on `retail_series`.
    # - Otherwise disable both `ecm_model` and `eval_ecm_model`.
    ecm_model = None
    primary_train_genuine = bool(primary_oos_retail_info.get("training_series_is_genuine", False))
    primary_has_genuine_obs = bool(primary_oos_retail_info.get("has_genuine_observations", False))
    primary_raw_causal_fit_series = _resolve_production_ecm_fit_series(
        primary_oos_retail_info,
        retail_series,
        live_pump_price,
    )
    primary_ecm_fit_series = _resolve_production_ecm_fit_series(
        primary_oos_retail_info,
        retail_series,
        live_pump_price,
        market_dates=market_df['date'],
        region_key=logger_region_key,
        as_of_date=last_date,
    )

    # Microstructure Edgeworth Cycle Modeling for cycling Midwestern hubs (Issues #447, #612, #900)
    # When `uses_unshifted_eval_space` is True, supply the strictly published causal retail series
    # (`primary_raw_causal_fit_series`, or level-anchored `causal_base_aligned`) so unpublished EIA survey
    # observations cannot perturb Edgeworth cycle diagnostics or hazard forecasts.
    if spec and spec.has_edgeworth_cycles:
        try:
            from src.locations.cincinnati.regional import compute_cincinnati_edgeworth_forecast

            edgeworth_market_df = market_df
            if primary_oos_retail_info.get("uses_unshifted_eval_space"):
                edgeworth_market_df = market_df.copy()
                causal_ew_series: Optional[pd.Series] = primary_raw_causal_fit_series
                if causal_ew_series is None:
                    causal_aligned = primary_oos_retail_info.get("causal_base_aligned")
                    if causal_aligned is not None:
                        valid_causal = causal_aligned.dropna()
                        if not valid_causal.empty:
                            if (
                                live_pump_price is not None
                                and pd.notna(live_pump_price)
                                and np.isfinite(float(live_pump_price))
                            ):
                                causal_ew_series = causal_aligned + (
                                    float(live_pump_price) - float(valid_causal.iloc[-1])
                                )
                            else:
                                causal_ew_series = causal_aligned
                        else:
                            causal_ew_series = pd.Series(np.nan, index=market_df.index, dtype=float)
                    else:
                        causal_ew_series = pd.Series(np.nan, index=market_df.index, dtype=float)
                ew_target_col = matched_primary_col or "cincinnati_oh_retail_gasoline"
                edgeworth_market_df[ew_target_col] = causal_ew_series.reindex(edgeworth_market_df.index)
                if (
                    "cincinnati_oh_retail_gasoline" in edgeworth_market_df.columns
                    and ew_target_col != "cincinnati_oh_retail_gasoline"
                ):
                    edgeworth_market_df["cincinnati_oh_retail_gasoline"] = causal_ew_series.reindex(
                        edgeworth_market_df.index
                    )
            edgeworth_forecast = compute_cincinnati_edgeworth_forecast(
                market_df=edgeworth_market_df,
                live_oh_price=live_pump_price,
                horizon_days=5,
            )
            results['edgeworth_cycle_forecast'] = edgeworth_forecast
            logger.info(f"Edgeworth Cycle Analysis for {display_name}: {edgeworth_forecast['cycle_diagnostics']}")
        except Exception as e:
            logger.warning(f"Could not compute Edgeworth cycle forecast for {display_name}: {e}")

    if primary_ecm_fit_series is not None:
        try:
            cand_ecm = AsymmetricECM(wholesale_lags=3, retail_lags=2)
            cand_ecm.fit(retail_data=primary_ecm_fit_series, wholesale_series=wholesale_series)
            cand_ecm._pit_tax_normalized_region = logger_region_key
            if primary_train_genuine or getattr(cand_ecm, "is_cointegrated", False):
                ecm_model = cand_ecm
        except Exception as e:
            logger.debug(f"AsymmetricECM fitting skipped for {logger_region_key}: {e}")
            ecm_model = None

    if primary_has_genuine_obs:
        eval_fit_series = (
            primary_oos_retail_info["causal_base_aligned"]
            if primary_oos_retail_info["uses_unshifted_eval_space"]
            else retail_series
        )
        eval_ecm_model = _fit_train_only_ecm(
            market_df['date'],
            eval_fit_series,
            wholesale_series,
            test_start_dt,
            region_key=logger_region_key,
            oos_info=primary_oos_retail_info,
        )
    else:
        eval_ecm_model = None

    primary_ecm_has_eval = bool(
        primary_oos_retail_info["has_genuine_observations"]
        and eval_ecm_model is not None
        and eval_ecm_model.is_fitted
    )
    primary_ecm_cointegrated = bool(
        primary_ecm_has_eval
        and getattr(ecm_model, "is_cointegrated", False)
        and getattr(eval_ecm_model, "is_cointegrated", False)
    )

    # Dynamic model version tag distinguishing active validated ECM pipeline from legacy models (Issue #607, #900)
    pipeline_tag = "ECM" if (ecm_model and ecm_model.is_fitted and primary_ecm_has_eval) else None
    model_tag = resolve_model_tag(region=logger_region_key, model_type=model_type, pipeline=pipeline_tag)

    # Pre-fetch secondary dual-anchor retail prices and fit dedicated secondary ECMs once per regional run (Issue #591, #781, #785, #900)
    dual_anchor_map = {
        "Oakland_CA": [("BayArea_CA", "bayarea_avg_retail_gasoline", 5.05)],
        "Cincinnati_OH": [("Cincinnati_KY", "cincinnati_ky_retail_gasoline", 3.19)]
    }
    sec_cached_prices: Dict[str, float] = {}
    sec_ecm_models: Dict[str, Optional[AsymmetricECM]] = {}
    sec_eval_ecm_models: Dict[str, Optional[AsymmetricECM]] = {}
    sec_retail_by_date: Dict[str, pd.Series] = {}
    sec_oos_retail_infos: Dict[str, Dict[str, Any]] = {}
    if logger_region_key in dual_anchor_map:
        wholesale_series_sec = market_df['gasoline_rbob']
        for sec_key, sec_col, sec_default in dual_anchor_map[logger_region_key]:
            try:
                sec_live = fetch_live_metro_retail_price(sec_key).get("price")
                sec_cached_prices[sec_key] = float(sec_live) if sec_live and pd.notna(sec_live) else sec_default
            except Exception:
                sec_cached_prices[sec_key] = sec_default

            # Resolve secondary retail series once and fit dedicated secondary AsymmetricECM
            # to avoid equilibrium rack-margin bias from reusing the primary metro's ECM (Issue #781).
            sec_retail_series = None
            matched_sec_col: Optional[str] = None
            if sec_col in market_df.columns:
                cand_sec = market_df[sec_col]
                sec_spread_var = float(np.var((cand_sec - wholesale_series_sec).dropna().values))
                if sec_spread_var >= 1e-6:
                    sec_retail_series = cand_sec
                    matched_sec_col = sec_col
            if sec_retail_series is None:
                from src.eia_retail_feed import get_regional_retail_history
                sec_retail_series = get_regional_retail_history(sec_key, market_df['date'], sec_cached_prices[sec_key])
            sec_retail_by_date[sec_key] = _build_date_indexed_series(market_df['date'], sec_retail_series)
            sec_oos_info = _resolve_genuine_oos_retail_series(
                region_key=sec_key,
                market_dates=market_df['date'],
                retail_series=sec_retail_series,
                matched_col=matched_sec_col,
                market_df=market_df,
                history_df=_hist_once,
            )
            sec_oos_retail_infos[sec_key] = sec_oos_info

            sec_ecm = None
            sec_train_genuine = bool(sec_oos_info.get("training_series_is_genuine", False))
            sec_has_genuine_obs = bool(sec_oos_info.get("has_genuine_observations", False))
            sec_ecm_fit_series = _resolve_production_ecm_fit_series(
                sec_oos_info,
                sec_retail_series,
                sec_cached_prices.get(sec_key),
                market_dates=market_df['date'],
                region_key=sec_key,
                as_of_date=last_date,
            )

            if sec_ecm_fit_series is not None:
                try:
                    cand_ecm = AsymmetricECM(wholesale_lags=3, retail_lags=2)
                    cand_ecm.fit(retail_data=sec_ecm_fit_series, wholesale_series=wholesale_series_sec)
                    cand_ecm._pit_tax_normalized_region = sec_key
                    if sec_train_genuine or getattr(cand_ecm, "is_cointegrated", False):
                        sec_ecm = cand_ecm
                except Exception as e:
                    logger.debug(f"Dedicated AsymmetricECM fitting skipped for secondary {sec_key}: {e}")
                    sec_ecm = None
            sec_ecm_models[sec_key] = sec_ecm
            if sec_has_genuine_obs:
                sec_eval_fit_series = (
                    sec_oos_info["causal_base_aligned"]
                    if sec_oos_info["uses_unshifted_eval_space"]
                    else sec_retail_series
                )
                sec_eval_ecm_models[sec_key] = _fit_train_only_ecm(
                    market_df['date'],
                    sec_eval_fit_series,
                    wholesale_series_sec,
                    test_start_dt,
                    region_key=sec_key,
                    oos_info=sec_oos_info,
                )
            else:
                sec_eval_ecm_models[sec_key] = None

    for h in [1, 2, 3, 4, 5]:
        h_res = multi_horizon_results.get(h)
        if not h_res:
            continue
        h_splits = h_res['splits']
        h_test_dates = h_splits['test_df']['date']
        h_preds_hybrid = h_res.get('predictions_hybrid', h_res.get('y_pred_hybrid'))
        h_preds_quant = h_res.get('predictions_quant', h_res.get('y_pred_quant'))

        # Reuse pre-resolved regional baseline series across horizons (single-pass efficiency, Issue #785)
        if matched_primary_col and matched_primary_col in h_splits['test_df'].columns:
            hist_base = h_splits['test_df'][matched_primary_col]
        else:
            aligned_primary = primary_retail_by_date.reindex(_to_naive_utc_dt_series(h_test_dates))
            if aligned_primary.notna().all():
                hist_base = pd.Series(aligned_primary.values, index=h_test_dates.index, dtype=float)
            else:
                from src.eia_retail_feed import get_regional_retail_history
                hist_base = get_regional_retail_history(logger_region_key, h_test_dates, live_pump_price)

        # Strictly causal Stage-1 wholesale gating across historical test origins (labels matured <= origin i).
        # Identical causally Stage-1-gated wholesale deltas are fed to BOTH ECM and additive pass-through
        # across primary and secondary dual-anchor paths so OOS retail validation has zero holdout leakage
        # and matches live inference symmetry (Issue #900).
        rbob_hist = h_splits['test_df']['gasoline_rbob']
        rbob_hist_arr = pd.to_numeric(rbob_hist, errors="coerce").to_numpy(dtype=float)
        y_whl_test = h_res.get("y_test")
        if y_whl_test is None:
            y_whl_test = h_splits.get("y_test_price")
        gated_whl_hyb_hist, gated_whl_quant_hist, _, _ = compute_causal_stage1_gated_wholesale_predictions(
            raw_hybrid_preds=h_preds_hybrid,
            raw_quant_preds=h_preds_quant,
            current_wholesale_prices=rbob_hist_arr,
            horizon_days=h,
            actual_wholesale_targets=y_whl_test,
        )
        whl_delta_hybrid_hist = gated_whl_hyb_hist - rbob_hist_arr
        whl_delta_quant_hist = gated_whl_quant_hist - rbob_hist_arr

        # Backtest full deployed pipeline & compute PIT-safe OOS ECM validation MAEs on genuine observed targets
        hist_pred, hist_quant, oos_ecm_maes = _evaluate_historical_ecm_and_oos_maes(
            region_key=logger_region_key,
            horizon_days=h,
            h_test_dates=h_test_dates,
            rbob_hist=rbob_hist,
            whl_delta_hybrid_hist=whl_delta_hybrid_hist,
            whl_delta_quant_hist=whl_delta_quant_hist,
            hist_base=hist_base,
            ca_mult=ca_pass_through_mult,
            is_ca=is_ca,
            oos_retail_info=primary_oos_retail_info,
            eval_ecm_model=eval_ecm_model,
            full_ecm_model=ecm_model,
        )

        x_test_hybrid = h_splits.get('X_test_hybrid')
        hist_llm_press = (
            x_test_hybrid['event_overall_price_pressure']
            if x_test_hybrid is not None and 'event_overall_price_pressure' in x_test_hybrid.columns
            else None
        )
        hist_llm_disr = (
            x_test_hybrid['event_supply_disruption']
            if x_test_hybrid is not None and 'event_supply_disruption' in x_test_hybrid.columns
            else None
        )

        if primary_oos_retail_info.get("uses_unshifted_eval_space"):
            if (
                primary_oos_retail_info.get("has_genuine_observations")
                and "causal_base_by_date" in primary_oos_retail_info
            ):
                _cb_primary = primary_oos_retail_info["causal_base_by_date"].reindex(
                    _to_naive_utc_dt_series(h_test_dates).dt.normalize()
                )
                backfill_base = pd.Series(_cb_primary.to_numpy(dtype=float), index=h_test_dates.index, dtype=float)
            else:
                backfill_base = pd.Series(np.nan, index=h_test_dates.index, dtype=float)
        else:
            backfill_base = hist_base

        try:
            backfill_new_region_history(
                test_dates=h_test_dates,
                base_prices=backfill_base,
                predicted_prices=hist_pred,
                region=logger_region_key,
                model_version=model_tag,
                forecast_horizon_days=h,
                quant_baseline_prices=hist_quant,
                llm_price_pressures=hist_llm_press,
                llm_supply_disruptions=hist_llm_disr,
            )
        except Exception as e:
            logger.debug(f"Regional backfill history update skipped: {e}")

        # Log active out-of-time h-day horizon forecast
        last_row_hybrid = h_splits.get('X_live_hybrid', h_splits['X_test_hybrid'].iloc[-1:])
        last_row_quant = h_splits.get('X_live_quant', h_splits['X_test_quant'].iloc[-1:])
        live_llm_press = (
            float(pd.to_numeric(last_row_hybrid['event_overall_price_pressure'].iloc[-1], errors='coerce'))
            if last_row_hybrid is not None and 'event_overall_price_pressure' in last_row_hybrid.columns and len(last_row_hybrid) > 0
            else 0.0
        )
        if not np.isfinite(live_llm_press):
            live_llm_press = 0.0
        live_llm_disr = (
            float(pd.to_numeric(last_row_hybrid['event_supply_disruption'].iloc[-1], errors='coerce'))
            if last_row_hybrid is not None and 'event_supply_disruption' in last_row_hybrid.columns and len(last_row_hybrid) > 0
            else 0.0
        )
        if not np.isfinite(live_llm_disr):
            live_llm_disr = 0.0
        raw_pred_h = float(h_res.get('live_pred_price', h_res['model_hybrid'].predict(last_row_hybrid)[0]))
        raw_quant_h = float(h_res.get('live_pred_quant_price', h_res['model_quant'].predict(last_row_quant)[0]))
        last_hist_price_h = float(h_splits.get('live_current_price', h_splits['test_df']['gasoline_rbob'].iloc[-1]))
        whl_delta_h = (raw_pred_h - last_hist_price_h) if last_hist_price_h > 0 else 0.0
        whl_quant_delta_h = (raw_quant_h - last_hist_price_h) if last_hist_price_h > 0 else 0.0
        h_forecast = live_pump_price + (whl_delta_h * ca_pass_through_mult)
        h_quant = live_pump_price + (whl_quant_delta_h * ca_pass_through_mult)

        # Forward regulatory/tax deltas (Issue #451)
        tax_delta_h = get_known_future_tax_deltas(region=logger_region_key, as_of_date=str(last_date), horizon_days=h)
        prop_forecast_h = round(h_forecast + tax_delta_h, 4)
        prop_quant_h = round(h_quant + tax_delta_h, 4)

        active_primary_sb = _select_active_scoreboard(
            primary_scoreboard, primary_horizon_scoreboards.get(h)
        )

        primary_has_oos_window = any(
            oos_ecm_maes.get(k) is not None
            for k in ("ecm_val_mae", "ecm_recent_val_mae", "ecm_short_recent_val_mae")
        )
        primary_ecm_val_available = bool(primary_ecm_has_eval and primary_has_oos_window)

        # Calibrate with Asymmetric ECM pass-through & PIT-safe OOS/live ECM validation gate (Issues #443, #862, #900)
        if ecm_model and ecm_model.is_fitted:
            live_pit_relief = (
                _compute_pit_tax_relief_at_origin(logger_region_key, last_date, as_of_date=last_date)
                if getattr(ecm_model, "_pit_tax_normalized_region", None) == logger_region_key
                else 0.0
            )
            if live_pit_relief != 0.0:
                raw_ecm_const_h = ecm_model.forecast_horizon(
                    current_retail=live_pump_price + live_pit_relief,
                    current_wholesale=latest_rbob,
                    future_wholesale_deltas=[raw_pred_h - latest_rbob],
                    horizon_days=h,
                    forward_tax_delta=0.0,
                    is_california=is_ca,
                )
                raw_ecm_quant_const_h = ecm_model.forecast_horizon(
                    current_retail=live_pump_price + live_pit_relief,
                    current_wholesale=latest_rbob,
                    future_wholesale_deltas=[raw_quant_h - latest_rbob],
                    horizon_days=h,
                    forward_tax_delta=0.0,
                    is_california=is_ca,
                )
                ecm_forecast_h = round(float(raw_ecm_const_h) - live_pit_relief + float(tax_delta_h), 4)
                ecm_quant_h = round(float(raw_ecm_quant_const_h) - live_pit_relief + float(tax_delta_h), 4)
            else:
                ecm_forecast_h = ecm_model.forecast_horizon(
                    current_retail=live_pump_price,
                    current_wholesale=latest_rbob,
                    future_wholesale_deltas=[raw_pred_h - latest_rbob],
                    horizon_days=h,
                    forward_tax_delta=tax_delta_h,
                    is_california=is_ca
                )
                ecm_quant_h = ecm_model.forecast_horizon(
                    current_retail=live_pump_price,
                    current_wholesale=latest_rbob,
                    future_wholesale_deltas=[raw_quant_h - latest_rbob],
                    horizon_days=h,
                    forward_tax_delta=tax_delta_h,
                    is_california=is_ca
                )
            from src.models import apply_regional_ecm_validation_gating
            h_forecast, h_quant, _ecm_gate = apply_regional_ecm_validation_gating(
                ecm_hybrid_price=ecm_forecast_h,
                ecm_quant_price=ecm_quant_h,
                prop_hybrid_price=prop_forecast_h,
                prop_quant_price=prop_quant_h,
                base_price=live_pump_price,
                ecm_val_mae=oos_ecm_maes.get("ecm_val_mae"),
                prop_val_mae=oos_ecm_maes.get("prop_val_mae"),
                persistence_val_mae=oos_ecm_maes.get("persistence_val_mae"),
                ecm_is_cointegrated=primary_ecm_cointegrated,
                ecm_recent_val_mae=oos_ecm_maes.get("ecm_recent_val_mae"),
                prop_recent_val_mae=oos_ecm_maes.get("prop_recent_val_mae"),
                persistence_recent_val_mae=oos_ecm_maes.get("persistence_recent_val_mae"),
                ecm_short_recent_val_mae=oos_ecm_maes.get("ecm_short_recent_val_mae"),
                prop_short_recent_val_mae=oos_ecm_maes.get("prop_short_recent_val_mae"),
                persistence_short_recent_val_mae=oos_ecm_maes.get("persistence_short_recent_val_mae"),
                live_scoreboard=active_primary_sb,
                ecm_validation_available=primary_ecm_val_available,
                forward_tax_delta=tax_delta_h,
            )
            if _ecm_gate["ecm_validation_gated"] and h == 5:
                logger.info(
                    f"Regional ECM validation gate active for {logger_region_key} "
                    f"(ecm_w={_ecm_gate['ecm_weight']:.2f}, "
                    f"retail_model_w={_ecm_gate['retail_model_weight']:.2f}, "
                    f"cointegrated={_ecm_gate['ecm_is_cointegrated']}, "
                    f"live_suppressed={_ecm_gate['live_ecm_suppressed']})"
                )
        else:
            h_forecast = prop_forecast_h
            h_quant = prop_quant_h

        if active_primary_sb:
            from src.models import apply_live_skill_guardrail
            h_forecast, _prim_guard = apply_live_skill_guardrail(
                raw_hybrid_price=h_forecast,
                raw_quant_price=h_quant,
                current_base_price=live_pump_price,
                live_scoreboard=active_primary_sb,
                adaptive_persistence_alpha=True,
                forward_tax_delta=tax_delta_h,
            )
            h_quant = _prim_guard.get("gated_quant_price", h_quant)
            if _prim_guard["live_guardrail_active"] and h == 5:
                logger.info(
                    f"Closed-loop live skill guardrail active for {logger_region_key} "
                    f"(event_w={_prim_guard['live_event_weight']:.2f}, "
                    f"persistence_blended={_prim_guard['persistence_blended']}, "
                    f"alpha={_prim_guard['effective_guardrail_alpha']:.2f}, "
                    f"eff_uplift={_prim_guard['effective_uplift_pct']:+.2f}%)"
                )

        today_df = pd.DataFrame([{
            'date': last_date,
            'current_price': live_pump_price,
            'predicted_5d_price': h_forecast,
            'quant_baseline_5d_price': h_quant,
            'llm_price_pressure': live_llm_press,
            'llm_supply_disruption': live_llm_disr,
            'forecast_horizon_days': h,
            'is_retroactive_backtest': False
        }])
        # Process primary region
        try:
            log_predictions(
                today_df,
                region=logger_region_key,
                model_version=model_tag,
                run_type="LIVE_PROSPECTIVE",
                forecast_horizon_days=h,
                is_retroactive_backtest=False
            )
        except Exception as e:
            logger.debug(f"Live prediction logging skipped for {logger_region_key}: {e}")

        # Process dual-anchor secondary sub-regions (Issue #464, #732, #781)
        if logger_region_key in dual_anchor_map:
            for sec_key, sec_col, sec_default in dual_anchor_map[logger_region_key]:
                sec_base_price = sec_cached_prices.get(sec_key, sec_default)
                sec_ecm = sec_ecm_models.get(sec_key)
                sec_eval_ecm = sec_eval_ecm_models.get(sec_key)
                sec_oos_info_cur = sec_oos_retail_infos.get(
                    sec_key,
                    {"has_genuine_observations": False, "uses_unshifted_eval_space": True},
                )
                sec_ecm_has_eval = bool(
                    sec_oos_info_cur.get("has_genuine_observations")
                    and sec_eval_ecm is not None
                    and sec_eval_ecm.is_fitted
                )
                sec_pipeline_tag = "ECM" if (sec_ecm and sec_ecm.is_fitted and sec_ecm_has_eval) else None
                sec_model_tag = resolve_model_tag(region=sec_key, model_type=model_type, pipeline=sec_pipeline_tag)
                sec_is_ca = bool("ca" in sec_key.lower() or "oakland" in sec_key.lower() or "bayarea" in sec_key.lower() or "los_angeles" in sec_key.lower())

                if sec_col in h_splits['test_df'].columns:
                    sec_hist_base = h_splits['test_df'][sec_col]
                else:
                    sec_by_date = sec_retail_by_date.get(sec_key)
                    aligned_sec = (
                        sec_by_date.reindex(_to_naive_utc_dt_series(h_test_dates))
                        if sec_by_date is not None
                        else pd.Series(dtype=float)
                    )
                    if not aligned_sec.empty and aligned_sec.notna().all():
                        sec_hist_base = pd.Series(aligned_sec.values, index=h_test_dates.index, dtype=float)
                    else:
                        from src.eia_retail_feed import get_regional_retail_history
                        sec_hist_base = get_regional_retail_history(sec_key, h_test_dates, sec_base_price)

                sec_ca_mult = 1.0325 if sec_is_ca else 1.0
                sec_ecm_cointegrated = bool(
                    sec_ecm_has_eval
                    and getattr(sec_ecm, "is_cointegrated", False)
                    and getattr(sec_eval_ecm, "is_cointegrated", False)
                )
                sec_hist_pred, sec_hist_quant, sec_oos_maes = _evaluate_historical_ecm_and_oos_maes(
                    region_key=sec_key,
                    horizon_days=h,
                    h_test_dates=h_test_dates,
                    rbob_hist=rbob_hist,
                    whl_delta_hybrid_hist=whl_delta_hybrid_hist,
                    whl_delta_quant_hist=whl_delta_quant_hist,
                    hist_base=sec_hist_base,
                    ca_mult=sec_ca_mult,
                    is_ca=sec_is_ca,
                    oos_retail_info=sec_oos_info_cur,
                    eval_ecm_model=sec_eval_ecm,
                    full_ecm_model=sec_ecm,
                )

                if sec_oos_info_cur.get("uses_unshifted_eval_space"):
                    if (
                        sec_oos_info_cur.get("has_genuine_observations")
                        and "causal_base_by_date" in sec_oos_info_cur
                    ):
                        _cb_sec = sec_oos_info_cur["causal_base_by_date"].reindex(
                            _to_naive_utc_dt_series(h_test_dates).dt.normalize()
                        )
                        sec_backfill_base = pd.Series(_cb_sec.to_numpy(dtype=float), index=h_test_dates.index, dtype=float)
                    else:
                        sec_backfill_base = pd.Series(np.nan, index=h_test_dates.index, dtype=float)
                else:
                    sec_backfill_base = sec_hist_base

                try:
                    backfill_new_region_history(
                        test_dates=h_test_dates,
                        base_prices=sec_backfill_base,
                        predicted_prices=sec_hist_pred,
                        region=sec_key,
                        model_version=sec_model_tag,
                        forecast_horizon_days=h,
                        quant_baseline_prices=sec_hist_quant,
                        llm_price_pressures=hist_llm_press,
                        llm_supply_disruptions=hist_llm_disr,
                    )
                except Exception as e:
                    logger.debug(f"Secondary regional backfill skipped for {sec_key}: {e}")

                sec_tax_delta_h = get_known_future_tax_deltas(region=sec_key, as_of_date=str(last_date), horizon_days=h)
                sec_prop_forecast = round(sec_base_price + (whl_delta_h * sec_ca_mult) + sec_tax_delta_h, 4)
                sec_prop_quant = round(sec_base_price + (whl_quant_delta_h * sec_ca_mult) + sec_tax_delta_h, 4)
                active_sec_sb = _select_active_scoreboard(
                    sec_scoreboards.get(sec_key),
                    sec_horizon_scoreboards.get(sec_key, {}).get(h),
                )
                sec_has_oos_window = any(
                    sec_oos_maes.get(k) is not None
                    for k in ("ecm_val_mae", "ecm_recent_val_mae", "ecm_short_recent_val_mae")
                )
                sec_ecm_val_available = bool(sec_ecm_has_eval and sec_has_oos_window)
                if sec_ecm and sec_ecm.is_fitted:
                    sec_live_relief = (
                        _compute_pit_tax_relief_at_origin(sec_key, last_date, as_of_date=last_date)
                        if getattr(sec_ecm, "_pit_tax_normalized_region", None) == sec_key
                        else 0.0
                    )
                    if sec_live_relief != 0.0:
                        raw_sec_const = sec_ecm.forecast_horizon(
                            current_retail=sec_base_price + sec_live_relief,
                            current_wholesale=latest_rbob,
                            future_wholesale_deltas=[raw_pred_h - latest_rbob],
                            horizon_days=h,
                            forward_tax_delta=0.0,
                            is_california=sec_is_ca,
                        )
                        raw_sec_quant_const = sec_ecm.forecast_horizon(
                            current_retail=sec_base_price + sec_live_relief,
                            current_wholesale=latest_rbob,
                            future_wholesale_deltas=[raw_quant_h - latest_rbob],
                            horizon_days=h,
                            forward_tax_delta=0.0,
                            is_california=sec_is_ca,
                        )
                        sec_ecm_forecast = round(float(raw_sec_const) - sec_live_relief + float(sec_tax_delta_h), 4)
                        sec_ecm_quant = round(float(raw_sec_quant_const) - sec_live_relief + float(sec_tax_delta_h), 4)
                    else:
                        sec_ecm_forecast = sec_ecm.forecast_horizon(
                            current_retail=sec_base_price,
                            current_wholesale=latest_rbob,
                            future_wholesale_deltas=[raw_pred_h - latest_rbob],
                            horizon_days=h,
                            forward_tax_delta=sec_tax_delta_h,
                            is_california=sec_is_ca
                        )
                        sec_ecm_quant = sec_ecm.forecast_horizon(
                            current_retail=sec_base_price,
                            current_wholesale=latest_rbob,
                            future_wholesale_deltas=[raw_quant_h - latest_rbob],
                            horizon_days=h,
                            forward_tax_delta=sec_tax_delta_h,
                            is_california=sec_is_ca
                        )
                    from src.models import apply_regional_ecm_validation_gating
                    sec_forecast, sec_quant, _ = apply_regional_ecm_validation_gating(
                        ecm_hybrid_price=sec_ecm_forecast,
                        ecm_quant_price=sec_ecm_quant,
                        prop_hybrid_price=sec_prop_forecast,
                        prop_quant_price=sec_prop_quant,
                        base_price=sec_base_price,
                        ecm_val_mae=sec_oos_maes.get("ecm_val_mae"),
                        prop_val_mae=sec_oos_maes.get("prop_val_mae"),
                        persistence_val_mae=sec_oos_maes.get("persistence_val_mae"),
                        ecm_is_cointegrated=sec_ecm_cointegrated,
                        ecm_recent_val_mae=sec_oos_maes.get("ecm_recent_val_mae"),
                        prop_recent_val_mae=sec_oos_maes.get("prop_recent_val_mae"),
                        persistence_recent_val_mae=sec_oos_maes.get("persistence_recent_val_mae"),
                        ecm_short_recent_val_mae=sec_oos_maes.get("ecm_short_recent_val_mae"),
                        prop_short_recent_val_mae=sec_oos_maes.get("prop_short_recent_val_mae"),
                        persistence_short_recent_val_mae=sec_oos_maes.get("persistence_short_recent_val_mae"),
                        live_scoreboard=active_sec_sb,
                        ecm_validation_available=sec_ecm_val_available,
                        forward_tax_delta=sec_tax_delta_h,
                    )
                else:
                    sec_forecast = sec_prop_forecast
                    sec_quant = sec_prop_quant

                if active_sec_sb:
                    from src.models import apply_live_skill_guardrail
                    sec_forecast, _sec_guard = apply_live_skill_guardrail(
                        raw_hybrid_price=sec_forecast,
                        raw_quant_price=sec_quant,
                        current_base_price=sec_base_price,
                        live_scoreboard=active_sec_sb,
                        adaptive_persistence_alpha=True,
                        forward_tax_delta=sec_tax_delta_h,
                    )
                    sec_quant = _sec_guard.get("gated_quant_price", sec_quant)

                sec_today_df = pd.DataFrame([{
                    'date': last_date,
                    'current_price': sec_base_price,
                    'predicted_5d_price': sec_forecast,
                    'quant_baseline_5d_price': sec_quant,
                    'llm_price_pressure': live_llm_press,
                    'llm_supply_disruption': live_llm_disr,
                    'forecast_horizon_days': h,
                    'is_retroactive_backtest': False
                }])
                try:
                    log_predictions(
                        sec_today_df,
                        region=sec_key,
                        model_version=sec_model_tag,
                        run_type="LIVE_PROSPECTIVE",
                        forecast_horizon_days=h,
                        is_retroactive_backtest=False
                    )
                except Exception as e:
                    logger.debug(f"Secondary live prediction logging skipped for {sec_key}: {e}")

    try:
        backfill_actual_prices_and_evaluate(target_region=logger_region_key)
        if logger_region_key in {"Oakland_CA", "Cincinnati_OH"}:
            sec_target = "BayArea_CA" if logger_region_key == "Oakland_CA" else "Cincinnati_KY"
            backfill_actual_prices_and_evaluate(target_region=sec_target)
    except Exception as e:
        logger.debug(f"Backfill actual prices skipped: {e}")

    results["results"] = results
    results["baseline_forecast"] = baseline_forecast
    results["scenarios"] = scenario_results
    results["region"] = logger_region_key
    results["display_name"] = display_name
    results["live_pump_price"] = live_pump_price
    return results
