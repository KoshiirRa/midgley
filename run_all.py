"""
Master Execution Script (run_all.py)
Sequentially runs all registered location forecasting models using the src.locations registry.
Updates live README.md forecast tables and regenerates the public docs/ index.html web dashboard.
"""

import os
import sys
import logging
import threading
from src.locations import LOCATIONS, run_all_locations
from src.readme_updater import update_readme_forecasts
from src.dashboard_generator import generate_public_dashboard
from src.hindsight_client import HindsightClient

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)


def refresh_gulf_storm_vintages() -> dict:
    """Refresh NHC hurricane and BSEE Gulf shut-in vintages once per pipeline run (Issue #774)."""
    summary = {"nhc": None, "bsee": None}
    try:
        from src.nhc_hurricane import NHCHurricaneConnector
        summary["nhc"] = NHCHurricaneConnector().fetch_active_hurricane_threats()
    except Exception as e:
        logger.warning(f"NHC hurricane vintage refresh failed: {e}")
    try:
        from src.bsee_shutins import BSEEShutInConnector
        summary["bsee"] = BSEEShutInConnector().fetch_gulf_shutin_data()
    except Exception as e:
        logger.warning(f"BSEE Gulf shut-in vintage refresh failed: {e}")
    return summary

if __name__ == "__main__":
    dashboard_only = "--dashboard-only" in sys.argv
    use_api = "--use-llm-api" in sys.argv
    if "--skip-backfills" in sys.argv:
        os.environ["MIDGLEY_SKIP_BACKFILL"] = "1"
    model_choice = "ridge"
    for arg in sys.argv:
        if arg.startswith("--model="):
            model_choice = arg.split("=")[1].lower()
            
    print("=" * 80)
    print("      MIDGLEY MASTER FORECASTING ENGINE - ALL LOCATIONS PIPELINE")
    print("=" * 80)

    from src.healthcheck_monitor import ping_healthcheck_start, ping_healthcheck_success, ping_healthcheck_failure
    ping_healthcheck_start(log_message=f"Starting master forecasting pipeline execution (model={model_choice})")

    step_num = 1
    total_steps = len(LOCATIONS) + 1
    
    failed_locations = []
    if not dashboard_only:
        refresh_gulf_storm_vintages()
        for loc_id, loc_info in LOCATIONS.items():
            print(f"\n" + "=" * 80)
            print(f"  STEP {step_num}/{total_steps}: RUNNING {loc_info['name'].upper()} MODEL")
            print("=" * 80)
            try:
                loc_info["run_pipeline"](use_llm_api=use_api, model_type=model_choice)
            except Exception as e:
                logger.error(f"Error executing pipeline for location {loc_id}: {e}", exc_info=True)
                failed_locations.append((loc_id, str(e)))
            step_num += 1
    else:
        print("\n  [INFO] Running in --dashboard-only mode: skipping individual location training pipelines.")

    exporter_failures = []

    # Issue #483, #606: Evaluate regional failure gate and ensure healthy forecasts are preserved
    if failed_locations:
        # Sync healthy regional forecasts logged so far to cloud prior to halting
        try:
            from src.prediction_logger import sync_predictions_to_cloud
            sync_predictions_to_cloud()
        except Exception as e:
            logger.debug(f"Cloud sync notice on partial failure: {e}")

        ping_healthcheck_failure(log_message=f"Pipeline regional failures: {failed_locations}")
        allow_partial = "--allow-partial" in sys.argv
        print("\n" + "!" * 80)
        print(f"  ERROR: {len(failed_locations)} location pipeline(s) failed during execution:")
        for loc_id, err in failed_locations:
            print(f"    - {loc_id}: {err}")
        print("!" * 80)
        if not allow_partial:
            print("  [STRICT GATING] Halting with non-zero exit code prior to artifact generation due to failed location pipeline(s).")
            print("  Use --allow-partial to force artifact generation with available regional models.")
            sys.exit(1)
        else:
            print("  [WARNING] Proceeding with artifact generation in --allow-partial mode.")

    print("\n" + "=" * 80)
    print(f"  STEP {total_steps}/{total_steps}: UPDATING LIVE README TABLE & PUBLIC WEB DASHBOARD (docs/)...")
    print("=" * 80)
    if os.environ.get("TESTING") != "1":
        try:
            from src.prediction_logger import cleanse_prediction_history
            cleansed_rows = cleanse_prediction_history()
            if cleansed_rows > 0:
                logger.info(f"Pre-export ledger hygiene cleansed {cleansed_rows} corrupted/contaminated record(s).")
        except Exception as e:
            logger.warning(f"Pre-export prediction ledger cleanse notice: {e}")
    try:
        update_readme_forecasts()
    except Exception as e:
        logger.error(f"Error updating README forecasts: {e}", exc_info=True)
        exporter_failures.append(("update_readme_forecasts", str(e)))
    try:
        generate_public_dashboard()
    except Exception as e:
        logger.error(f"Error generating public dashboard: {e}", exc_info=True)
        exporter_failures.append(("generate_public_dashboard", str(e)))

    # Final Pipeline Cloud Database Sync (Turso / Cloudflare D1 - Issues #498, #606)
    try:
        from src.prediction_logger import sync_predictions_to_cloud
        print("\n  [CLOUD SYNC] Synchronizing finalized prediction ledger to Cloud DB...")
        sync_res = sync_predictions_to_cloud()
        print(f"  -> Cloud Sync Result: {sync_res}")
        if sync_res.get("status") == "error":
            err_msg = sync_res.get("reason", "Unknown cloud sync failure")
            logger.error(f"Cloud sync failed: {err_msg}")
            exporter_failures.append(("sync_predictions_to_cloud", err_msg))
    except Exception as e:
        logger.error(f"Error during final cloud database sync: {e}", exc_info=True)
        exporter_failures.append(("sync_predictions_to_cloud", str(e)))

    # Optional Headline Arena Independent CRPS/Brier Benchmark Submission (Issue #182)
    submit_ha = "--submit-headline-arena" in sys.argv
    live_dev = "--live-dev" in sys.argv or os.environ.get("HEADLINE_ARENA_DEV_SUBMIT") == "1"
    try:
        from src.headline_arena_connector import HeadlineArenaConnector, submit_midgley_energy_forecasts
        from src.data_ingestion import fetch_market_data
        connector = HeadlineArenaConnector()
        if submit_ha or (connector.is_prod and connector.is_configured):
            print("\n" + "=" * 80)
            print("  HEADLINE ARENA BENCHMARK SUBMISSION (RB & CL)")
            print("=" * 80)
            m_df = fetch_market_data(start_date="2024-01-01")
            if not m_df.empty:
                cl_col = 'wti_crude' if 'wti_crude' in m_df.columns else ('crude_wti' if 'crude_wti' in m_df.columns else None)
                rb_open = float(m_df['gasoline_rbob'].iloc[-1])
                cl_open = float(m_df[cl_col].iloc[-1]) if cl_col else 75.0
                rb_p50 = rb_open
                rb_p10 = None
                rb_p90 = None
                rb_res_std = None
                cl_p50 = cl_open
                cl_p10 = None
                cl_p90 = None
                cl_res_std = None
                qualitative_catalysts = {}
                tech_indicators = {"rbob_price": rb_open, "wti_price": cl_open, "crack_spread": (rb_open * 42.0) - cl_open}
                phys_feeds = {}

                # 1. Read latest national prediction records
                try:
                    import pandas as pd
                    if os.path.exists("data/prediction_history.csv"):
                        ph_df = pd.read_csv("data/prediction_history.csv")
                        nat_rows = ph_df[ph_df['region'] == 'National']
                        if not nat_rows.empty:
                            latest_nat = nat_rows.iloc[-1]
                            rb_p50 = float(latest_nat['predicted_5d_price'])
                            low_95 = float(latest_nat['prediction_lower_95ci']) if pd.notna(latest_nat.get('prediction_lower_95ci')) else None
                            high_95 = float(latest_nat['prediction_upper_95ci']) if pd.notna(latest_nat.get('prediction_upper_95ci')) else None
                            if low_95 is not None and high_95 is not None and high_95 > low_95:
                                rb_res_std = (high_95 - low_95) / 3.92
                                rb_p10 = round(rb_p50 - (1.28155 * rb_res_std), 4)
                                rb_p90 = round(rb_p50 + (1.28155 * rb_res_std), 4)
                            qualitative_catalysts["overall_price_pressure"] = float(latest_nat.get('llm_price_pressure', 0.0))
                            qualitative_catalysts["supply_disruption"] = float(latest_nat.get('llm_supply_disruption', 0.0))
                except Exception as e:
                    logger.debug(f"Notice reading prediction history for Headline Arena: {e}")

                # 2. Derive multi-factor Crude Oil WTI forecast from market momentum & crack spreads
                try:
                    if cl_col and len(m_df) >= 6:
                        wti_series = m_df[cl_col].dropna()
                        if len(wti_series) >= 6:
                            cl_return_5d = (wti_series.iloc[-1] - wti_series.iloc[-6]) / wti_series.iloc[-6]
                            rb_expected_return = (rb_p50 - rb_open) / rb_open if rb_open > 0 else 0.0
                            # Weighted consensus: 40% WTI momentum + 60% downstream RBOB pull
                            wti_expected_return = (0.40 * cl_return_5d) + (0.60 * rb_expected_return)
                            cl_p50 = round(cl_open * (1.0 + wti_expected_return), 2)
                            cl_res_std = round(0.02 * cl_open, 2)
                            cl_p10 = round(cl_p50 - (1.28155 * cl_res_std), 2)
                            cl_p90 = round(cl_p50 + (1.28155 * cl_res_std), 2)
                except Exception as e:
                    logger.debug(f"Notice deriving WTI Crude forecast for Headline Arena: {e}")

                # 3. Ingest latest run metadata from docs/runs/latest.json
                try:
                    import json
                    if os.path.exists("docs/runs/latest.json"):
                        with open("docs/runs/latest.json", "r", encoding="utf-8") as f:
                            run_meta = json.load(f)
                            if "geopolitical_risk" in run_meta:
                                qualitative_catalysts["geopolitical_risk"] = float(run_meta["geopolitical_risk"])
                            if "opec_action" in run_meta:
                                qualitative_catalysts["opec_action"] = float(run_meta["opec_action"])
                            if "ovx_volatility" in run_meta:
                                phys_feeds["ovx_volatility"] = float(run_meta["ovx_volatility"])
                            if "rig_count" in run_meta:
                                phys_feeds["rig_count"] = int(run_meta["rig_count"])
                except Exception as e:
                    logger.debug(f"Notice reading latest run metadata for Headline Arena: {e}")

                # Estimate EIA US Regular Retail Gasoline (wholesale + ~$1.05-1.15 national tax/distribution/marketing spread)
                eia_retail_p50 = round(rb_p50 + 1.10, 3) if rb_p50 > 0 else None
                eia_retail_p10 = round(rb_p10 + 1.10, 3) if rb_p10 is not None else None
                eia_retail_p90 = round(rb_p90 + 1.10, 3) if rb_p90 is not None else None

                ha_res = submit_midgley_energy_forecasts(
                    rb_open_price=rb_open,
                    rb_p50=rb_p50,
                    rb_p10=rb_p10,
                    rb_p90=rb_p90,
                    rb_residual_std=rb_res_std,
                    cl_open_price=cl_open,
                    cl_p50=cl_p50,
                    cl_p10=cl_p10,
                    cl_p90=cl_p90,
                    cl_residual_std=cl_res_std,
                    eia_retail_p50=eia_retail_p50,
                    eia_retail_p10=eia_retail_p10,
                    eia_retail_p90=eia_retail_p90,
                    qualitative_catalysts=qualitative_catalysts,
                    technical_indicators=tech_indicators,
                    physical_feeds=phys_feeds,
                    live_in_dev=live_dev
                )
                print(f"  -> Headline Arena Submission: {ha_res}")
    except Exception as e:
        logger.debug(f"Notice during Headline Arena execution: {e}")
    
    if exporter_failures:
        print("\n" + "!" * 80)
        print(f"  ERROR: {len(exporter_failures)} exporter/artifact task(s) failed during execution:")
        for task_name, err in exporter_failures:
            print(f"    - {task_name}: {err}")
        print("!" * 80)
        ping_healthcheck_failure(log_message=f"Pipeline exporter failures: {exporter_failures}")
        print("  [EXPORTER GATING] Halting with non-zero exit code due to exporter failure(s).")
        sys.exit(1)

    if not failed_locations:
        ping_healthcheck_success(log_message=f"All locations pipeline completed successfully ({len(LOCATIONS)} locations)")

    print("\n" + "=" * 80)
    print("                      ALL LOCATIONS EXECUTION COMPLETE")
    print("=" * 80)