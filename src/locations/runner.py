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
from typing import Dict, Any, Optional, List
import pandas as pd
import numpy as np

from src.regional_metadata import get_regional_metadata
from src.event_analyzer import process_event_dataset
from src.models import train_multi_horizon_models
from src.prediction_logger import (
    log_predictions,
    backfill_new_region_history,
    resolve_model_tag,
    backfill_actual_prices_and_evaluate
)
from src.live_fuel_feed import fetch_live_metro_retail_price
from src.asymmetric_ecm import AsymmetricECM
from src.rvp_regulations import get_known_future_tax_deltas

logger = logging.getLogger(__name__)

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

    # Microstructure Edgeworth Cycle Modeling for cycling Midwestern hubs (Issue #447, #612)
    if spec and spec.has_edgeworth_cycles:
        try:
            from src.locations.cincinnati.regional import compute_cincinnati_edgeworth_forecast
            edgeworth_forecast = compute_cincinnati_edgeworth_forecast(
                market_df=market_df,
                live_oh_price=live_pump_price,
                horizon_days=5
            )
            results['edgeworth_cycle_forecast'] = edgeworth_forecast
            logger.info(f"Edgeworth Cycle Analysis for {display_name}: {edgeworth_forecast['cycle_diagnostics']}")
        except Exception as e:
            logger.warning(f"Could not compute Edgeworth cycle forecast for {display_name}: {e}")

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

    def _build_date_indexed_series(dates_col: pd.Series, values: pd.Series) -> pd.Series:
        dt_idx = pd.to_datetime(dates_col, errors="coerce")
        s = pd.Series(pd.to_numeric(values, errors="coerce").values, index=dt_idx, dtype=float)
        s = s[s.index.notna()]
        return s[~s.index.duplicated(keep="last")]

    def _fit_train_only_ecm(
        dates_col: pd.Series,
        ret_s: pd.Series,
        whl_s: pd.Series,
        cutoff_dt: Optional[pd.Timestamp],
    ) -> Optional[AsymmetricECM]:
        """Fits a strictly chronological train-split-only ECM (date < cutoff_dt) for PIT-safe OOS validation (Issue #862)."""
        if cutoff_dt is None or pd.isna(cutoff_dt):
            return None
        try:
            dt_series = pd.to_datetime(dates_col, errors="coerce")
            train_mask = (dt_series < cutoff_dt).fillna(False).to_numpy(dtype=bool)
            if int(train_mask.sum()) < 30:
                return None
            r_tr = pd.Series(np.asarray(ret_s, dtype=float)[train_mask])
            w_tr = pd.Series(np.asarray(whl_s, dtype=float)[train_mask])
            tr_ecm = AsymmetricECM(wholesale_lags=3, retail_lags=2)
            tr_ecm.fit(retail_data=r_tr, wholesale_series=w_tr)
            return tr_ecm
        except Exception as exc:
            logger.debug(f"Train-split-only AsymmetricECM fitting skipped: {exc}")
            return None

    def _compute_oos_retail_validation_maes(
        base_s: pd.Series,
        ecm_pred_s: pd.Series,
        prop_pred_s: pd.Series,
        horizon_days: int,
    ) -> Dict[str, Optional[float]]:
        """Computes strictly matured chronological OOS retail MAEs (full + 30d + 10d tails) for ECM validation gating."""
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
            y_true = b_vals.shift(-int(horizon_days))
            valid = y_true.notna() & b_vals.notna() & e_vals.notna() & p_vals.notna()
            n_valid = int(valid.sum())
            if n_valid < 5:
                return out
            err_ecm = np.abs(e_vals[valid].to_numpy(dtype=float) - y_true[valid].to_numpy(dtype=float))
            err_prop = np.abs(p_vals[valid].to_numpy(dtype=float) - y_true[valid].to_numpy(dtype=float))
            err_pers = np.abs(b_vals[valid].to_numpy(dtype=float) - y_true[valid].to_numpy(dtype=float))
            out["ecm_val_mae"] = float(np.mean(err_ecm))
            out["prop_val_mae"] = float(np.mean(err_prop))
            out["persistence_val_mae"] = float(np.mean(err_pers))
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
        """Selects the stricter live scoreboard between horizon-specific (n>=min_evals) and pooled 14d windows."""
        if not horizon_sb or int(horizon_sb.get("total_evaluations", 0) or 0) < min_evals:
            return pooled_sb
        if not pooled_sb or int(pooled_sb.get("total_evaluations", 0) or 0) < min_evals:
            return horizon_sb
        p_up = float(pooled_sb.get("model_uplift_mae_pct", 0.0) or 0.0)
        h_up = float(horizon_sb.get("model_uplift_mae_pct", 0.0) or 0.0)
        return horizon_sb if h_up < p_up else pooled_sb

    test_start_dt: Optional[pd.Timestamp] = None
    try:
        test_dates_ref = splits.get('test_df', pd.DataFrame()).get('date')
        if test_dates_ref is not None and len(test_dates_ref) > 0:
            test_start_dt = pd.to_datetime(test_dates_ref.iloc[0], errors="coerce")
    except Exception:
        test_start_dt = None

    # Resolve primary regional retail series ONCE per run and fit Asymmetric Pass-Through ECM (Issues #443, #607, #608, #732, #785, #862)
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

    ecm_model = None
    try:
        ecm_model = AsymmetricECM(wholesale_lags=3, retail_lags=2)
        ecm_model.fit(retail_data=retail_series, wholesale_series=wholesale_series)
    except Exception as e:
        logger.debug(f"AsymmetricECM fitting skipped for {logger_region_key}: {e}")

    eval_ecm_model = _fit_train_only_ecm(market_df['date'], retail_series, wholesale_series, test_start_dt)

    # Dynamic model version tag distinguishing active ECM pipeline from legacy models (Issue #607, T-2)
    pipeline_tag = "ECM" if (ecm_model and ecm_model.is_fitted) else None
    model_tag = resolve_model_tag(region=logger_region_key, model_type=model_type, pipeline=pipeline_tag)

    # Closed-loop 14-day two-stage live skill guardrail check (read ledger once per region, Issues #214, #732, #778, #900)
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

    # Pre-fetch secondary dual-anchor retail prices and fit dedicated secondary ECMs once per regional run (Issue #591, #781, #785)
    dual_anchor_map = {
        "Oakland_CA": [("BayArea_CA", "bayarea_avg_retail_gasoline", 5.05)],
        "Cincinnati_OH": [("Cincinnati_KY", "cincinnati_ky_retail_gasoline", 3.19)]
    }
    sec_cached_prices: Dict[str, float] = {}
    sec_ecm_models: Dict[str, Optional[AsymmetricECM]] = {}
    sec_eval_ecm_models: Dict[str, Optional[AsymmetricECM]] = {}
    sec_retail_by_date: Dict[str, pd.Series] = {}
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
            if sec_col in market_df.columns:
                cand_sec = market_df[sec_col]
                sec_spread_var = float(np.var((cand_sec - wholesale_series_sec).dropna().values))
                if sec_spread_var >= 1e-6:
                    sec_retail_series = cand_sec
            if sec_retail_series is None:
                from src.eia_retail_feed import get_regional_retail_history
                sec_retail_series = get_regional_retail_history(sec_key, market_df['date'], sec_cached_prices[sec_key])
            sec_retail_by_date[sec_key] = _build_date_indexed_series(market_df['date'], sec_retail_series)

            sec_ecm = None
            try:
                cand_ecm = AsymmetricECM(wholesale_lags=3, retail_lags=2)
                cand_ecm.fit(retail_data=sec_retail_series, wholesale_series=wholesale_series_sec)
                sec_ecm = cand_ecm
            except Exception as e:
                logger.debug(f"Dedicated AsymmetricECM fitting skipped for secondary {sec_key}: {e}")
            sec_ecm_models[sec_key] = sec_ecm
            sec_eval_ecm_models[sec_key] = _fit_train_only_ecm(
                market_df['date'], sec_retail_series, wholesale_series_sec, test_start_dt
            )

    primary_ecm_cointegrated = bool(
        getattr(ecm_model, "is_cointegrated", True)
        and (getattr(eval_ecm_model, "is_cointegrated", True) if (eval_ecm_model and eval_ecm_model.is_fitted) else True)
    )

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
            aligned_primary = primary_retail_by_date.reindex(pd.to_datetime(h_test_dates, errors="coerce"))
            if aligned_primary.notna().all():
                hist_base = pd.Series(aligned_primary.values, index=h_test_dates.index, dtype=float)
            else:
                from src.eia_retail_feed import get_regional_retail_history
                hist_base = get_regional_retail_history(logger_region_key, h_test_dates, live_pump_price)

        # Additive 1-for-1 wholesale dollar pass-through (with CA 3.25% wholesale sales tax) aligned with
        # Stage-1 validation shrinkage so high-tax/high-margin hubs do not amplify wholesale noise (Issue #900).
        rbob_hist = h_splits['test_df']['gasoline_rbob']
        s1_model_w = float(h_res.get('validation_model_weight', 1.0))
        whl_delta_hybrid_hist = s1_model_w * (h_preds_hybrid - rbob_hist)
        whl_delta_quant_hist = s1_model_w * (h_preds_quant - rbob_hist)
        prop_hist_pred = hist_base + (whl_delta_hybrid_hist * ca_pass_through_mult)
        prop_hist_quant = hist_base + (whl_delta_quant_hist * ca_pass_through_mult)

        # Backtest full deployed pipeline using strictly train-split-only ECM when available
        # to eliminate test-period leakage and compute PIT-safe OOS ECM validation MAEs (Issues #607, #862)
        active_eval_ecm = (
            eval_ecm_model
            if (eval_ecm_model and eval_ecm_model.is_fitted)
            else (ecm_model if (ecm_model and ecm_model.is_fitted) else None)
        )
        oos_ecm_maes: Dict[str, Optional[float]] = {}
        if active_eval_ecm is not None:
            hist_pred_vals = []
            hist_quant_vals = []
            hist_tax_vals = []
            for idx in range(len(h_test_dates)):
                t_ret = float(hist_base.iloc[idx] if hasattr(hist_base, 'iloc') else hist_base[idx])
                t_whl = float(rbob_hist.iloc[idx] if hasattr(rbob_hist, 'iloc') else rbob_hist[idx])
                t_pred_whl = float(h_preds_hybrid.iloc[idx] if hasattr(h_preds_hybrid, 'iloc') else h_preds_hybrid[idx])
                t_quant_whl = float(h_preds_quant.iloc[idx] if hasattr(h_preds_quant, 'iloc') else h_preds_quant[idx])
                t_date = str(h_test_dates.iloc[idx] if hasattr(h_test_dates, 'iloc') else h_test_dates[idx])
                t_tax = get_known_future_tax_deltas(region=logger_region_key, as_of_date=t_date, horizon_days=h)
                hist_tax_vals.append(float(t_tax))
                
                hp = active_eval_ecm.forecast_horizon(
                    current_retail=t_ret,
                    current_wholesale=t_whl,
                    future_wholesale_deltas=[t_pred_whl - t_whl],
                    horizon_days=h,
                    forward_tax_delta=t_tax,
                    is_california=is_ca
                )
                hq = active_eval_ecm.forecast_horizon(
                    current_retail=t_ret,
                    current_wholesale=t_whl,
                    future_wholesale_deltas=[t_quant_whl - t_whl],
                    horizon_days=h,
                    forward_tax_delta=t_tax,
                    is_california=is_ca
                )
                hist_pred_vals.append(hp)
                hist_quant_vals.append(hq)
            hist_pred = pd.Series(hist_pred_vals, index=h_test_dates.index)
            hist_quant = pd.Series(hist_quant_vals, index=h_test_dates.index)
            if eval_ecm_model and eval_ecm_model.is_fitted:
                prop_hist_pred_with_tax = pd.Series(
                    np.asarray(prop_hist_pred, dtype=float) + np.asarray(hist_tax_vals, dtype=float),
                    index=h_test_dates.index,
                )
                oos_ecm_maes = _compute_oos_retail_validation_maes(
                    base_s=hist_base,
                    ecm_pred_s=hist_pred,
                    prop_pred_s=prop_hist_pred_with_tax,
                    horizon_days=h,
                )
        else:
            hist_pred = prop_hist_pred
            hist_quant = prop_hist_quant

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

        try:
            backfill_new_region_history(
                test_dates=h_test_dates,
                base_prices=hist_base,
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

        # Calibrate with Asymmetric ECM pass-through & PIT-safe OOS/live ECM validation gate (Issues #443, #862, #900)
        if ecm_model and ecm_model.is_fitted:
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
                sec_pipeline_tag = "ECM" if (sec_ecm and sec_ecm.is_fitted) else None
                sec_model_tag = resolve_model_tag(region=sec_key, model_type=model_type, pipeline=sec_pipeline_tag)
                sec_is_ca = bool("ca" in sec_key.lower() or "oakland" in sec_key.lower() or "bayarea" in sec_key.lower() or "los_angeles" in sec_key.lower())

                if sec_col in h_splits['test_df'].columns:
                    sec_hist_base = h_splits['test_df'][sec_col]
                else:
                    sec_by_date = sec_retail_by_date.get(sec_key)
                    aligned_sec = (
                        sec_by_date.reindex(pd.to_datetime(h_test_dates, errors="coerce"))
                        if sec_by_date is not None
                        else pd.Series(dtype=float)
                    )
                    if not aligned_sec.empty and aligned_sec.notna().all():
                        sec_hist_base = pd.Series(aligned_sec.values, index=h_test_dates.index, dtype=float)
                    else:
                        from src.eia_retail_feed import get_regional_retail_history
                        sec_hist_base = get_regional_retail_history(sec_key, h_test_dates, sec_base_price)

                sec_ca_mult = 1.0325 if sec_is_ca else 1.0
                sec_prop_hist_pred = sec_hist_base + (whl_delta_hybrid_hist * sec_ca_mult)
                sec_prop_hist_quant = sec_hist_base + (whl_delta_quant_hist * sec_ca_mult)
                sec_eval_ecm = sec_eval_ecm_models.get(sec_key)
                sec_ecm_cointegrated = bool(
                    getattr(sec_ecm, "is_cointegrated", True)
                    and (getattr(sec_eval_ecm, "is_cointegrated", True) if (sec_eval_ecm and sec_eval_ecm.is_fitted) else True)
                )
                active_sec_eval_ecm = (
                    sec_eval_ecm
                    if (sec_eval_ecm and sec_eval_ecm.is_fitted)
                    else (sec_ecm if (sec_ecm and sec_ecm.is_fitted) else None)
                )
                sec_oos_maes: Dict[str, Optional[float]] = {}
                if active_sec_eval_ecm is not None:
                    sec_hist_pred_vals = []
                    sec_hist_quant_vals = []
                    sec_hist_tax_vals = []
                    for idx in range(len(h_test_dates)):
                        t_ret = float(sec_hist_base.iloc[idx] if hasattr(sec_hist_base, 'iloc') else sec_hist_base[idx])
                        t_whl = float(rbob_hist.iloc[idx] if hasattr(rbob_hist, 'iloc') else rbob_hist[idx])
                        t_pred_whl = float(h_preds_hybrid.iloc[idx] if hasattr(h_preds_hybrid, 'iloc') else h_preds_hybrid[idx])
                        t_quant_whl = float(h_preds_quant.iloc[idx] if hasattr(h_preds_quant, 'iloc') else h_preds_quant[idx])
                        t_date = str(h_test_dates.iloc[idx] if hasattr(h_test_dates, 'iloc') else h_test_dates[idx])
                        t_tax = get_known_future_tax_deltas(region=sec_key, as_of_date=t_date, horizon_days=h)
                        sec_hist_tax_vals.append(float(t_tax))
                        sec_hist_pred_vals.append(active_sec_eval_ecm.forecast_horizon(
                            current_retail=t_ret,
                            current_wholesale=t_whl,
                            future_wholesale_deltas=[t_pred_whl - t_whl],
                            horizon_days=h,
                            forward_tax_delta=t_tax,
                            is_california=sec_is_ca
                        ))
                        sec_hist_quant_vals.append(active_sec_eval_ecm.forecast_horizon(
                            current_retail=t_ret,
                            current_wholesale=t_whl,
                            future_wholesale_deltas=[t_quant_whl - t_whl],
                            horizon_days=h,
                            forward_tax_delta=t_tax,
                            is_california=sec_is_ca
                        ))
                    sec_hist_pred = pd.Series(sec_hist_pred_vals, index=h_test_dates.index)
                    sec_hist_quant = pd.Series(sec_hist_quant_vals, index=h_test_dates.index)
                    if sec_eval_ecm and sec_eval_ecm.is_fitted:
                        sec_prop_hist_pred_with_tax = pd.Series(
                            np.asarray(sec_prop_hist_pred, dtype=float) + np.asarray(sec_hist_tax_vals, dtype=float),
                            index=h_test_dates.index,
                        )
                        sec_oos_maes = _compute_oos_retail_validation_maes(
                            base_s=sec_hist_base,
                            ecm_pred_s=sec_hist_pred,
                            prop_pred_s=sec_prop_hist_pred_with_tax,
                            horizon_days=h,
                        )
                else:
                    sec_hist_pred = sec_prop_hist_pred
                    sec_hist_quant = sec_prop_hist_quant

                try:
                    backfill_new_region_history(
                        test_dates=h_test_dates,
                        base_prices=sec_hist_base,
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
                if sec_ecm and sec_ecm.is_fitted:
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
