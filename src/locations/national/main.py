"""
National Wholesale RBOB Futures Forecast Model Pipeline (src/locations/national/main.py)
Demonstrates the full pipeline: Data Ingestion -> LLM Event Extraction -> Feature Fusion -> Model Comparison -> Scenario Simulation -> Prediction Logging.
"""

import os
import sys
import pandas as pd
import numpy as np
import logging

from src.data_ingestion import fetch_market_data, get_historical_event_dataset
from src.event_analyzer import process_event_dataset, extract_event_features_llm
from src.feature_engineering import create_feature_matrix, prepare_chronological_splits
from src.models import train_and_compare_models, train_multi_horizon_models
from src.prediction_logger import log_predictions, generate_performance_report, resolve_model_tag, backfill_actual_prices_and_evaluate

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

def run_national_pipeline(use_llm_api: bool = False, model_type: str = "ridge"):
    print("=" * 80)
    print("  LLM-AUGMENTED UNLEADED GAS PRICE PREDICTION PIPELINE (NATIONAL)")
    print("=" * 80)
    
    # Step 1: Data Ingestion
    print("\n[Step 1/6] Ingesting Commodity Market Data & Unstructured Event Logs...")
    market_df = fetch_market_data(start_date="2022-01-01")
    raw_events_df = get_historical_event_dataset()
    print(f"  -> Market trading days fetched: {len(market_df)}")
    print(f"  -> Historical news events loaded: {len(raw_events_df)}")
    
    # Step 2: LLM Event Analysis
    print("\n[Step 2/6] Extracting LLM Factor Metrics from Unstructured Event Headlines...")
    events_df = process_event_dataset(raw_events_df, use_llm_api=use_llm_api)
    print("  Sample Scored Events:")
    for idx, row in events_df.head(3).iterrows():
        print(f"    - [{row['date'].strftime('%Y-%m-%d')}] '{row['headline'][:65]}...'")
        print(f"       -> GeoRisk: {row['geopolitical_risk']}, SupplyDisruption: {row['supply_disruption']}, OPEC: {row['opec_action']}, NetPressure: {row['overall_price_pressure']}")
        
    # Step 3 & 4: Multi-Horizon Feature Engineering & Model Training (1D-5D)
    print("\n[Step 3/6] Engineering Technical Features & Fusing Decayed Event Memory (Multi-Horizon 1D-5D)...")
    multi_horizon_results = train_multi_horizon_models(
        market_df, 
        events_df, 
        horizons=[1, 2, 3, 4, 5], 
        region="National",
        model_type=model_type
    )
    
    # 5-Day horizon remains primary evaluation baseline
    results = multi_horizon_results[5]
    splits = results['splits']
    results['multi_horizon_results'] = multi_horizon_results

    # Wholesale Volatility Term Structure & Predictive Density Cones (Issue #448, #611)
    from src.volatility_engine import WholesaleVolatilityEngine
    vol_engine = WholesaleVolatilityEngine()
    current_market_price = float(market_df['gasoline_rbob'].iloc[-1])
    vol_engine.calibrate(market_df['gasoline_rbob'])
    vol_forecasts = vol_engine.forecast_volatility_term_structure(current_market_price, max_horizon=5)
    results['volatility_forecasts'] = vol_forecasts
    print(f"  -> Calibrated Wholesale Volatility Engine: GARCH uncond var: {vol_engine.garch.unconditional_variance:.6f}, Student-t df: {vol_engine.dist.df:.1f}")
    
    print("\n[Step 4/6] Model Evaluation & Metrics Summary (5-Day Horizon Primary Baseline)...")
    print("\n" + "=" * 65)
    print("             MODEL EVALUATION & METRICS SUMMARY (5-DAY)")
    print("=" * 65)
    print(f" Algorithm: {model_type.upper()}")
    print("-" * 65)
    print(" Metric                      Baseline (Quant)   Hybrid (LLM-Augmented)")
    print("-" * 65)
    for metric in ["MAE", "RMSE", "MAPE (%)", "Directional Accuracy (%)"]:
        m_q = results['metrics_quant'][metric]
        m_h = results['metrics_hybrid'][metric]
        print(f" {metric:<27} {m_q:<18} {m_h:<18}")
    print("-" * 65)
    print(f" MAE Improvement with LLM Event Features:  +{results['mae_improvement_pct']}% reduction in error")
    print(f" RMSE Improvement with LLM Event Features: +{results['rmse_improvement_pct']}% reduction in error")
    print("=" * 65)
    
    # Step 5: Enhanced Real-Time Counterfactual Scenario Simulator
    print("\n[Step 5/6] Real-Time National Shock Scenario Simulations...")
    
    scenarios = [
        {
            "name": "Scenario 1: Gulf Coast Hurricane Refinery Outage",
            "headline": "Category 5 Hurricane slams into Texas Gulf Coast refining complex, halting 25% of US gasoline output."
        },
        {
            "name": "Scenario 2: Emergency OPEC Output Cut",
            "headline": "OPEC+ emergency meeting votes to immediately cut oil production by 2.0 million barrels per day."
        }
    ]
    
    base_row = splits.get('X_live_hybrid', splits['X_test_hybrid'].iloc[-1:]).copy()
    raw_pred_price = results.get('live_pred_price', results['model_hybrid'].predict(base_row)[0])
    current_market_price = float(splits.get('live_current_price', splits['test_df']['gasoline_rbob'].iloc[-1]))
    
    print(f"\n  LATEST WHOLESALE MARKET PRICE:   ${current_market_price:.3f}/gal")
    print(f"  BASELINE 5-DAY NATIONAL FORECAST: ${raw_pred_price:.3f}/gal")
    print("-" * 80)
    
    for sc in scenarios:
        headline = sc['headline']
        scores = extract_event_features_llm(headline, api_key=os.environ.get("GEMINI_API_KEY") if use_llm_api else None)
        
        supply_impact = scores['supply_disruption'] * 0.045
        pressure_impact = scores['overall_price_pressure'] * 0.035
        geo_impact = scores['geopolitical_risk'] * 0.020
        opec_impact = scores['opec_action'] * 0.030
        net_shock_pct = supply_impact + pressure_impact + geo_impact + opec_impact
        
        shocked_forecast = raw_pred_price * (1.0 + net_shock_pct)
        delta_dollars = shocked_forecast - raw_pred_price
        
        print(f"\n  [{sc['name']}]")
        print(f"  Headline: \"{headline}\"")
        print(f"  LLM Extraction -> Supply Disruption: {scores['supply_disruption']:+.2f}, Net Pressure: {scores['overall_price_pressure']:+.2f}")
        print(f"  -> Shocked 5-Day Forecast:  ${shocked_forecast:.3f}/gal")
        print(f"  -> Estimated Price Shock:   +${delta_dollars:.3f}/gal ({net_shock_pct*100:+.2f}%)")
        
    # Step 6: Log Predictions & Report Tracker across discrete horizons 1D-5D (Issue #314)
    print("\n[Step 6/6] Logging Forecasts & Backtesting Historical Prediction Accuracy (Multi-Horizon 1D-5D)...")
    national_version = resolve_model_tag("National", model_type=model_type.capitalize() if model_type else "Ridge")
    last_date = market_df['date'].iloc[-1]
    current_live_price = float(market_df['gasoline_rbob'].iloc[-1])

    # Read ledger once for backfill skip check and closed-loop 14-day two-stage live skill guardrail (Issues #732, #778)
    ph = pd.DataFrame()
    sb_nat = None
    if os.path.exists("data/prediction_history.csv"):
        try:
            from src.prediction_logger import read_prediction_history, compute_rolling_scoreboard_metrics
            ph = read_prediction_history("data/prediction_history.csv")
            if not ph.empty:
                sb_nat = compute_rolling_scoreboard_metrics(
                    window_days=14,
                    region="National",
                    include_retroactive=False,
                    df=ph
                )
        except Exception as e:
            logger.debug(f"Notice inspecting prediction history for National: {e}")

    from src.models import apply_live_skill_guardrail

    for h in [1, 2, 3, 4, 5]:
        h_res = multi_horizon_results.get(h)
        if not h_res:
            continue
        h_splits = h_res['splits']
        h_test_dates = h_splits['test_df']['date']
        h_test_current_prices = h_splits['test_df']['gasoline_rbob']
        h_preds_hybrid = h_res['predictions_hybrid']
        h_preds_quant = h_res['predictions_quant']
        
        x_test_hyb = h_splits.get('X_test_hybrid')
        x_live_hyb = h_splits.get('X_live_hybrid', x_test_hyb.iloc[-1:] if x_test_hyb is not None and len(x_test_hyb) > 0 else None)
        hist_press_vals = (
            x_test_hyb['event_overall_price_pressure'].values
            if x_test_hyb is not None and 'event_overall_price_pressure' in x_test_hyb.columns
            else 0.0
        )
        hist_disr_vals = (
            x_test_hyb['event_supply_disruption'].values
            if x_test_hyb is not None and 'event_supply_disruption' in x_test_hyb.columns
            else 0.0
        )
        live_llm_press = (
            float(pd.to_numeric(x_live_hyb['event_overall_price_pressure'].iloc[-1], errors='coerce'))
            if x_live_hyb is not None and 'event_overall_price_pressure' in x_live_hyb.columns and len(x_live_hyb) > 0
            else 0.0
        )
        if not np.isfinite(live_llm_press):
            live_llm_press = 0.0
        live_llm_disr = (
            float(pd.to_numeric(x_live_hyb['event_supply_disruption'].iloc[-1], errors='coerce'))
            if x_live_hyb is not None and 'event_supply_disruption' in x_live_hyb.columns and len(x_live_hyb) > 0
            else 0.0
        )
        if not np.isfinite(live_llm_disr):
            live_llm_disr = 0.0

        # Backfill historical test split
        h_log_df = pd.DataFrame({
            'date': h_test_dates.values,
            'current_price': h_test_current_prices.values,
            'predicted_5d_price': h_preds_hybrid,
            'quant_baseline_5d_price': h_preds_quant,
            'llm_price_pressure': hist_press_vals,
            'llm_supply_disruption': hist_disr_vals,
            'forecast_horizon_days': h
        })
        
        # Check if historical backtest is already recorded in history
        need_backfill = True
        if not ph.empty and 'region' in ph.columns and 'model_version' in ph.columns:
            m = (ph['region'] == "National") & (ph['model_version'] == national_version)
            if 'forecast_horizon_days' in ph.columns:
                m = m & (ph['forecast_horizon_days'].fillna(5).astype(int) == h)
            if m.sum() >= 30:
                need_backfill = False

        # Construct today's live prediction row
        live_pred = float(h_res['live_pred_price'])
        raw_live_quant = h_res.get('live_pred_quant_price')
        has_live_quant = False
        live_quant_for_guardrail = live_pred
        if raw_live_quant is not None and pd.notna(raw_live_quant):
            try:
                _q_float = float(raw_live_quant)
                if np.isfinite(_q_float):
                    has_live_quant = True
                    live_quant_for_guardrail = _q_float
            except (TypeError, ValueError):
                pass
        live_pred, live_guard_meta = apply_live_skill_guardrail(
            raw_hybrid_price=live_pred,
            raw_quant_price=live_quant_for_guardrail,
            current_base_price=current_live_price,
            live_scoreboard=sb_nat
        )
        live_quant_pred = (
            float(live_guard_meta.get("gated_quant_price", live_quant_for_guardrail))
            if has_live_quant
            else np.nan
        )
        if live_guard_meta["live_guardrail_active"]:
            h_res['live_pred_price'] = live_pred
            if has_live_quant:
                h_res['live_pred_quant_price'] = live_quant_pred
            h_res['live_guardrail_meta'] = live_guard_meta
            logger.info(
                f"Closed-loop live skill guardrail active for National h={h} "
                f"(event_w={live_guard_meta['live_event_weight']:.2f}, "
                f"persistence_blended={live_guard_meta['persistence_blended']}, "
                f"eff_uplift={live_guard_meta['effective_uplift_pct']:+.2f}%)"
            )
        h_today_df = pd.DataFrame([{
            'date': last_date,
            'current_price': current_live_price,
            'predicted_5d_price': live_pred,
            'quant_baseline_5d_price': live_quant_pred,
            'llm_price_pressure': live_llm_press,
            'llm_supply_disruption': live_llm_disr,
            'forecast_horizon_days': h,
            'is_retroactive_backtest': False
        }])

        if need_backfill:
            h_full_df = pd.concat([h_log_df, h_today_df], ignore_index=True)
            log_predictions(h_full_df, region="National", model_version=national_version, forecast_horizon_days=h)
        else:
            log_predictions(
                h_today_df,
                region="National",
                model_version=national_version,
                forecast_horizon_days=h,
                run_type="LIVE_PROSPECTIVE",
                is_retroactive_backtest=False
            )

    backfill_actual_prices_and_evaluate(target_region="National")
    print(f"  -> Logged & backfilled discrete 1D-5D predictions to store (data/prediction_history.csv)")
    
    perf_report = generate_performance_report()
    if not perf_report.empty:
        print("\n" + "=" * 65)
        print("         HISTORICAL PREDICTION TRACKER & MODEL ITERATION SUMMARY")
        print("=" * 65)
        print(perf_report.to_string(index=False))
        print("=" * 65)
        
    print("\nNational Pipeline Execution Complete!\n")
    
    return results

# Alias for backward compatibility
run_pipeline = run_national_pipeline

if __name__ == "__main__":
    use_api = "--use-llm-api" in sys.argv
    run_national_pipeline(use_llm_api=use_api, model_type="ridge")
