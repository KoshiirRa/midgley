#!/usr/bin/env python3
"""
Automated Statistical Forecast Rigor & Hypothesis Evaluation Script (scripts/evaluate_forecast_rigor.py)
Executes:
1. Pesaran-Timmermann Directional Market Timing Tests
2. Multi-Horizon Newey-West HAC Standard Errors
3. Hansen's Model Confidence Set (MCS at alpha = 0.10)
4. Benjamini-Hochberg False Discovery Rate (FDR at q = 0.05)
(Issue #452)
"""

import os
import json
import logging
import numpy as np
import pandas as pd
from typing import Dict, Any, Optional
from src.model_evaluation import (
    pesaran_timmermann_test,
    compute_newey_west_hac_standard_error,
    model_confidence_set,
    benjamini_hochberg_fdr_control,
)
from src.prediction_logger import (
    HISTORY_CSV_PATH,
    STANDARD_EVALUATION_WINDOW_DAYS,
    _is_test_region_identifier,
    filter_evaluated_history_by_window,
    read_prediction_history,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

RETIRED_REGIONS = frozenset({"Greenville_NC"})


def run_statistical_forecast_evaluation(
    window_days: int | str = STANDARD_EVALUATION_WINDOW_DAYS,
    include_retroactive: bool = False,
    as_of_date: Optional[str] = None,
    csv_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Evaluates prospective prediction history with statistical hypothesis testing over the
    standardized rolling evaluation window (default: 30-day rolling prospective period,
    Issues #452, #783, #866). Enforces PIT maturity, regional price-scale plausibility,
    and isolated-basis PADD-contamination hygiene via `filter_evaluated_history_by_window`.
    """
    logger.info("Executing Automated Statistical Forecast Evaluation Harness...")
    effective_as_of = str(as_of_date)[:10] if as_of_date else pd.Timestamp.utcnow().strftime("%Y-%m-%d")
    report: Dict[str, Any] = {
        "timestamp": pd.Timestamp.now().isoformat(),
        "window_days": window_days,
        "as_of_date": effective_as_of,
        "include_retroactive": include_retroactive,
        "evaluated_regions": [],
        "regional_directional_tests": {},
        "newey_west_standard_errors": {},
        "model_confidence_set": {},
        "fdr_control": {}
    }

    target_csv = csv_path or HISTORY_CSV_PATH
    if not os.path.exists(target_csv):
        logger.warning(f"Prediction history log not found at {target_csv}")
        return report

    df = read_prediction_history(target_csv)
    if df.empty or "actual_5d_price" not in df.columns:
        return report

    # Filter evaluated rows through the standardized PIT-safe window & plausibility gate
    eval_df = filter_evaluated_history_by_window(
        df,
        window_days=window_days,
        include_retroactive=include_retroactive,
        as_of_date=effective_as_of,
    )
    if not eval_df.empty and "region" in eval_df.columns:
        eval_df = eval_df[
            ~eval_df["region"].apply(_is_test_region_identifier)
            & ~eval_df["region"].astype(str).isin(RETIRED_REGIONS)
        ].copy()

    if len(eval_df) < 5:
        logger.info(f"Insufficient evaluated prediction history ({len(eval_df)} rows) for statistical evaluation.")
        return report

    report["evaluated_regions"] = sorted(eval_df["region"].dropna().astype(str).unique().tolist())

    # 1. Regional Directional Tests (Pesaran-Timmermann)
    p_values_dict = {}
    for reg, grp in eval_df.groupby("region"):
        if len(grp) >= 5:
            pt_res = pesaran_timmermann_test(
                y_true=grp["actual_5d_price"].astype(float).values,
                y_pred=grp["predicted_5d_price"].astype(float).values,
                y_base=grp["current_base_price"].astype(float).values if "current_base_price" in grp else None
            )
            report["regional_directional_tests"][reg] = pt_res
            p_values_dict[reg] = pt_res["p_value"]

    # 2. Multi-Horizon Newey-West HAC Standard Errors
    for h in [1, 2, 3, 4, 5]:
        h_df = eval_df[eval_df["forecast_horizon_days"] == h]
        if len(h_df) >= 2:
            resids = (h_df["actual_5d_price"].astype(float) - h_df["predicted_5d_price"].astype(float)).values
            se = compute_newey_west_hac_standard_error(resids, horizon=h)
            report["newey_west_standard_errors"][f"horizon_{h}d"] = se

    # 3. Model Confidence Set Comparison (Quant Baseline vs Hybrid)
    if "quant_baseline_5d_price" in eval_df.columns and eval_df["quant_baseline_5d_price"].notna().sum() >= 5:
        sub = eval_df[eval_df["quant_baseline_5d_price"].notna()].copy()
        losses_quant = np.abs(sub["actual_5d_price"].astype(float) - sub["quant_baseline_5d_price"].astype(float)).values
        losses_hybrid = np.abs(sub["actual_5d_price"].astype(float) - sub["predicted_5d_price"].astype(float)).values
        loss_matrix = np.column_stack([losses_quant, losses_hybrid])
        mcs_res = model_confidence_set(loss_matrix, ["Quant_Technical_Baseline", "Hybrid_MultiAgent_Estimator"], alpha=0.10)
        report["model_confidence_set"] = mcs_res

    # 4. Benjamini-Hochberg FDR Control across regions
    if p_values_dict:
        fdr_res = benjamini_hochberg_fdr_control(p_values_dict, q_threshold=0.05)
        report["fdr_control"] = fdr_res

    logger.info("Statistical Forecast Rigor Evaluation completed successfully.")
    return report


if __name__ == "__main__":
    rep = run_statistical_forecast_evaluation()
    print(json.dumps(rep, indent=2))
