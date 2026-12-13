"""
Regression tests for Issue #862: San Juan PR and Regional Retail Model Hit-Rate Collapses.

Verifies:
1. AsymmetricECM stability safeguards:
   - Misestimated positive (explosive) alpha coefficients are clamped to <= 0 (both in predict_step_ahead and export_edge_coefficients).
   - Extreme structural margin-shift disequilibrium z is Winsorized at +/- 2*sigma_z.
2. PIT-safe Stage-2 regional ECM validation gating (`apply_regional_ecm_validation_gating`):
   - Preserves healthy cointegrated ECM pass-through when OOS MAE beats proportional pass-through & persistence.
   - Reverts non-cointegrated or margin-compression-degraded ECM (e.g. Cincinnati OH regime shift)
     symmetrically toward proportional wholesale pass-through / persistence without contaminating LLM deltas.
3. Unified regional runner (`src/locations/runner.py`) fits a strictly train-split-only ECM for OOS
   validation and suppresses Cincinnati-style phantom upward drift when retail margins compress.
4. Isolated-basis PADD-fallback contamination detection (`_detect_isolated_basis_padd_contamination_mask`):
   - Flags legacy `eia_retail_feed:San_Juan_PR` rows when `DACO_RETAIL_PR` has zero local observations
     EVEN WHEN `GASREGWGC` IS cached with revised/mismatched values (> $0.001 difference).
   - Preserves genuine local DACO vintages and direct non-EIA local provenance.
5. Weekly report status classification never labels a 0.00% hit-rate collapse as `Optimal`.
"""

import os
import sys
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.asymmetric_ecm import AsymmetricECM
from src.locations.runner import run_regional_pipeline
from src.models import apply_regional_ecm_validation_gating
from src.prediction_logger import _detect_isolated_basis_padd_contamination_mask


def test_asymmetric_ecm_clamps_explosive_alpha_and_winsorizes_extreme_disequilibrium():
    """
    Verify AsymmetricECM stability safeguards:
    1. Misestimated positive (explosive) alpha_pos / alpha_neg coefficients are clamped to <= 0.
    2. Extreme structural margin-shift disequilibrium z is Winsorized at +/- 2*sigma_z so
       anomalies beyond 2*sigma_z cannot amplify recursive error-correction snap-back.
    """
    ecm = AsymmetricECM(wholesale_lags=2, retail_lags=1)
    ecm.is_fitted = True
    ecm.is_cointegrated = True
    ecm.beta = 1.0
    ecm.equilibrium_margin_c = 1.00
    ecm.z_std = 0.15
    ecm.alpha_pos = +0.12
    ecm.alpha_neg = +0.15
    ecm.intercept_dynamic = 0.0
    ecm.gamma_pos_coefs = [0.40, 0.10, 0.05]
    ecm.gamma_neg_coefs = [0.25, 0.10, 0.05]
    ecm.delta_coefs = [0.0]
    ecm.last_d_wholesale_lags = [0.0, 0.0]
    ecm.last_d_retail_lags = [0.0]

    # Case 1: Explosive alpha_neg = +0.15 with negative disequilibrium z = -0.50 -> clamped to 0.0
    preds_clamped_neg = ecm.predict_step_ahead(
        current_retail=2.85,
        current_wholesale=2.35,  # eq = 3.35 -> z = -0.50
        steps_ahead=5,
        expected_wholesale_deltas=[0.0] * 5,
    )
    assert preds_clamped_neg[-1] == pytest.approx(2.85, abs=1e-4)

    # Case 2: Explosive alpha_pos = +0.12 with positive disequilibrium z = +0.50 -> clamped to 0.0
    preds_clamped_pos = ecm.predict_step_ahead(
        current_retail=3.85,
        current_wholesale=2.35,  # eq = 3.35 -> z = +0.50
        steps_ahead=5,
        expected_wholesale_deltas=[0.0] * 5,
    )
    assert preds_clamped_pos[-1] == pytest.approx(3.85, abs=1e-4)

    # Edge-exported coefficients must also clamp positive (explosive) alphas to <= 0
    exported = ecm.export_edge_coefficients(hub_key="cincinnati_oh")
    assert exported["alpha_pos"] == 0.0
    assert exported["alpha_neg"] == 0.0

    # Case 3: Stabilizing alpha_neg = -0.15 and extreme z = -0.90 vs -0.30 (2*z_std=0.30)
    # Winsorization caps extreme regime-shift z at -2*z_std so -0.90 cannot triple the snap-back
    ecm.alpha_neg = -0.15
    pred_at_cap = ecm.predict_step_ahead(
        current_retail=3.05,  # z = -0.30 (at -2*z_std)
        current_wholesale=2.35,
        steps_ahead=1,
        expected_wholesale_deltas=[0.0],
    )[0]
    pred_extreme = ecm.predict_step_ahead(
        current_retail=2.45,  # z = -0.90 (far beyond -2*z_std)
        current_wholesale=2.35,
        steps_ahead=1,
        expected_wholesale_deltas=[0.0],
    )[0]
    delta_at_cap = pred_at_cap - 3.05
    delta_extreme = pred_extreme - 2.45
    assert delta_extreme == pytest.approx(delta_at_cap, abs=1e-4)


def test_apply_regional_ecm_validation_gating_scenarios():
    """
    Verify PIT-safe regional ECM validation gating:
    1. Healthy cointegrated ECM beating proportional & persistence -> full ECM preserved.
    2. Non-cointegrated ECM -> cleanly reverts to proportional wholesale pass-through.
    3. Recent 30d margin-compression degradation (Cincinnati OH pattern) -> suppresses ECM snap-back
       and shrinks symmetrically toward proportional/persistence while keeping LLM delta uncontaminated.
    """
    # 1. Healthy cointegrated ECM
    h1, q1, m1 = apply_regional_ecm_validation_gating(
        ecm_hybrid_price=3.12,
        ecm_quant_price=3.10,
        prop_hybrid_price=3.05,
        prop_quant_price=3.04,
        base_price=3.00,
        ecm_val_mae=0.055,
        prop_val_mae=0.070,
        persistence_val_mae=0.080,
        ecm_is_cointegrated=True,
    )
    assert m1["ecm_validation_gated"] is False
    assert m1["ecm_weight"] == 1.0
    assert m1["retail_model_weight"] == 1.0
    assert h1 == pytest.approx(3.12, abs=1e-4)
    assert q1 == pytest.approx(3.10, abs=1e-4)

    # 2. Non-cointegrated ECM -> reverts to proportional pass-through
    h2, q2, m2 = apply_regional_ecm_validation_gating(
        ecm_hybrid_price=3.20,
        ecm_quant_price=3.20,
        prop_hybrid_price=2.825,
        prop_quant_price=2.827,
        base_price=2.831,
        ecm_val_mae=0.060,
        prop_val_mae=0.070,
        persistence_val_mae=0.080,
        ecm_is_cointegrated=False,
    )
    assert m2["ecm_validation_gated"] is True
    assert m2["ecm_weight"] == 0.0
    assert h2 == pytest.approx(2.825, abs=1e-4)
    assert q2 == pytest.approx(2.827, abs=1e-4)

    # 3. Cincinnati-style recent margin compression: full OOS ok, but recent 30d ECM explodes
    h3, q3, m3 = apply_regional_ecm_validation_gating(
        ecm_hybrid_price=3.08,
        ecm_quant_price=3.08,
        prop_hybrid_price=2.827,
        prop_quant_price=2.827,
        base_price=2.831,
        ecm_val_mae=0.075,
        prop_val_mae=0.080,
        persistence_val_mae=0.085,
        ecm_is_cointegrated=True,
        ecm_recent_val_mae=0.165,
        prop_recent_val_mae=0.095,
        persistence_recent_val_mae=0.090,
    )
    assert m3["ecm_validation_gated"] is True
    assert m3["ecm_weight"] == 0.0
    # Prediction follows the slightly negative RBOB pass-through instead of +$0.25 phantom jump
    assert h3 <= 2.831
    assert h3 == pytest.approx(q3, abs=1e-4)


def test_runner_cincinnati_margin_compression_suppresses_ecm_snapback():
    """
    End-to-end runner test simulating Cincinnati_OH entering a late-sample retail margin
    compression regime (retail falls -$0.50 relative to RBOB while RBOB forecast is flat/down).
    The train-split-only OOS ECM validation gate must suppress phantom upward snap-back.
    """
    rng = np.random.default_rng(862)
    n = 260
    dates = pd.date_range("2025-11-03", periods=n, freq="B")
    rbob = 2.40 + np.cumsum(rng.normal(0, 0.02, n))
    rbob = np.clip(rbob, 2.0, 3.0)

    # First 215 days: cointegrated Ohio retail around rbob + 1.00; last 45 days: -$0.50 margin compression
    oh_ret = np.zeros(n)
    oh_ret[0] = rbob[0] + 1.00
    for t in range(1, n):
        z = oh_ret[t - 1] - (rbob[t - 1] + 1.00)
        oh_ret[t] = oh_ret[t - 1] + (-0.06 * max(0.0, z)) + (-0.18 * min(0.0, z)) + 0.35 * (rbob[t] - rbob[t - 1]) + rng.normal(0, 0.01)
    oh_ret[-45:] -= np.linspace(0.0, 0.50, 45)
    ky_ret = oh_ret + 0.12

    market_df = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": rbob,
        "cincinnati_oh_retail_gasoline": oh_ret,
        "cincinnati_ky_retail_gasoline": ky_ret,
    })
    test_df = market_df.tail(52).reset_index(drop=True)
    dummy_model = MagicMock()
    dummy_model.predict.return_value = np.array([float(rbob[-1]) - 0.005])

    multi_h = {}
    for h in [1, 2, 3, 4, 5]:
        multi_h[h] = {
            "splits": {
                "test_df": test_df,
                "X_test_hybrid": pd.DataFrame({"f1": np.ones(len(test_df))}),
                "X_test_quant": pd.DataFrame({"f1": np.ones(len(test_df))}),
                "X_live_hybrid": pd.DataFrame({"f1": [1.0]}),
                "X_live_quant": pd.DataFrame({"f1": [1.0]}),
                "live_current_price": float(rbob[-1]),
            },
            "model_hybrid": dummy_model,
            "model_quant": dummy_model,
            "predictions_hybrid": pd.Series(test_df["gasoline_rbob"].values - 0.002 * h),
            "predictions_quant": pd.Series(test_df["gasoline_rbob"].values - 0.002 * h),
            "live_pred_price": float(rbob[-1]) - 0.002 * h,
            "live_pred_quant_price": float(rbob[-1]) - 0.002 * h,
        }

    logged_rows = []

    def capture_log(df_in, region, **kwargs):
        if region == "Cincinnati_OH":
            logged_rows.append(df_in.iloc[0].to_dict())

    live_oh = float(oh_ret[-1])
    with patch("src.locations.cincinnati.regional.fetch_cincinnati_market_data", return_value=market_df), \
         patch("src.locations.cincinnati.regional.get_cincinnati_regional_events", return_value=[]), \
         patch("src.locations.runner.train_multi_horizon_models", return_value=multi_h), \
         patch("src.locations.runner.backfill_new_region_history"), \
         patch("src.locations.runner.log_predictions", side_effect=capture_log), \
         patch("src.locations.runner.backfill_actual_prices_and_evaluate"), \
         patch("src.prediction_logger.read_prediction_history", return_value=pd.DataFrame()), \
         patch("src.locations.runner.fetch_live_metro_retail_price", return_value={"price": float(ky_ret[-1])}):
        run_regional_pipeline("cincinnati_oh", live_pump_price=live_oh)

    assert len(logged_rows) == 5
    pred_5d = float(logged_rows[-1]["predicted_5d_price"])
    base_5d = float(logged_rows[-1]["current_price"])
    # Under negative RBOB forecast and margin compression, 5D forecast must NOT jump +$0.10..+$0.30 upward
    assert pred_5d <= base_5d + 0.01, f"Expected suppressed ECM snap-back near/below base {base_5d:.3f}, got {pred_5d:.3f}"


def test_padd_contamination_detects_san_juan_even_when_padd3_cache_differs():
    """
    Issue #862: Legacy `eia_retail_feed:San_Juan_PR` Monday rows (`2026-11-09`, `2026-11-16`, `2026-11-23`)
    must still be flagged as PADD-3 contamination when `DACO_RETAIL_PR` has zero observations,
    EVEN IF `GASREGWGC` IS cached with revised/different values (> $0.001 mismatch).
    """
    df = pd.DataFrame([
        {
            "forecast_id": "sj_nov16",
            "region": "San_Juan_PR",
            "forecast_target_date": "2026-11-16",
            "actual_5d_price": 3.481,
            "data_source_provenance": "eia_retail_feed:San_Juan_PR",
        },
        {
            "forecast_id": "sj_nov23",
            "region": "San_Juan_PR",
            "forecast_target_date": "2026-11-23",
            "actual_5d_price": 3.293,
            "data_source_provenance": "eia_retail_feed:San_Juan_PR",
        },
    ])

    # Simulate live CI cache where GASREGWGC IS populated but revised by $0.008 (breaking <=1e-3 match)
    # while DACO_RETAIL_PR has zero local observations.
    def fake_cache_get(key, **kwargs):
        if key == "eia_retail_series_GASREGWGC":
            return {"2026-11-16": 3.489, "2026-11-23": 3.301}
        return None

    with patch("src.lookup_cache.global_cache.get", side_effect=fake_cache_get), \
         patch("src.eia_retail_feed.EIARetailFeed.load_eia_retail_vintages", return_value=[]):
        mask = _detect_isolated_basis_padd_contamination_mask(df, eia_feed=None)

    assert mask.all(), "All legacy eia_retail_feed:San_Juan_PR rows with zero DACO history must be flagged"


def test_weekly_report_never_marks_collapsed_hit_rate_as_optimal(tmp_path):
    """
    Issue #862: A region with 0.00% directional hit rate (n_obs >= 10) must NOT be labeled 'Optimal'
    even when its MAE equals naive persistence (0.0% uplift) and is below $0.70/gal.
    """
    from src.weekly_issue_reporter import generate_weekly_markdown_report

    rows = []
    for i in range(12):
        tgt = f"2026-12-{i + 1:02d}"
        rows.append({
            "forecast_id": f"flat_{i}",
            "log_timestamp": f"2026-11-{i + 15:02d} 04:00:00",
            "forecast_target_date": tgt,
            "forecast_horizon_days": 5,
            "region": "Tulsa_OK",
            "model_version": "v1.6-Ipatieff-ECM-TulsaOK-Ridge",
            "run_type": "LIVE_PROSPECTIVE",
            "current_base_price": 3.20,
            "predicted_5d_price": 3.20,
            "quant_baseline_5d_price": 3.20,
            "predicted_direction": "UP",
            "actual_5d_price": 2.95,
            "actual_direction": "DOWN",
            "error_dollars": 0.25,
            "directional_hit": 0.0,
            "within_95ci_hit": 1.0,
            "data_source_provenance": "eia_retail_feed:Tulsa_OK",
            "is_retroactive_backtest": False,
        })
    csv_path = tmp_path / "prediction_history.csv"
    pd.DataFrame(rows).to_csv(csv_path, index=False)

    with patch("src.weekly_issue_reporter.HISTORY_CSV", str(csv_path)), \
         patch("src.weekly_issue_reporter.load_prediction_records", return_value=pd.DataFrame(rows)), \
         patch("src.weekly_issue_reporter.fetch_open_github_issues", return_value=[]):
        report_md = generate_weekly_markdown_report(as_of_date="2026-12-13", window_days=30)

    tulsa_lines = [ln for ln in report_md.splitlines() if "Tulsa, OK" in ln and "$0.2500/gal" in ln]
    assert tulsa_lines, "Expected Tulsa summary row in weekly report"
    assert "Optimal" not in tulsa_lines[0]
    assert "Low Hit Rate" in tulsa_lines[0]


@pytest.mark.parametrize("region_name", ["San_Juan_PR", "Cincinnati_OH"])
def test_san_juan_and_cincinnati_pit_truncation_and_ridge_target_shifting(region_name):
    """
    Audits San Juan PR and Cincinnati OH feature engineering pipelines under TESTING=1:
    1. Enforces strict PIT truncation invariance across all engineered features.
    2. Verifies exact forward target shifting (`target_price_hd == gasoline_rbob.shift(-h)`)
       and contemporary unlabeled inference row preservation (`live_feature_origin_date == max_date`).
    3. Confirms zero-intercept MAE-aligned RidgeCV selects valid hyperparameters from RIDGE_CV_ALPHAS.
    """
    from src.feature_engineering import create_feature_matrix
    from src.locations.cincinnati.regional import _generate_synthetic_cincinnati_data
    from src.locations.san_juan.regional import _generate_synthetic_san_juan_data
    from src.models import RIDGE_CV_ALPHAS, train_multi_horizon_models

    if region_name == "San_Juan_PR":
        market_full = _generate_synthetic_san_juan_data("2025-06-01", "2026-06-01", live_pump_price=3.49)
    else:
        market_full = _generate_synthetic_cincinnati_data("2025-06-01", "2026-06-01", live_oh_price=2.85, live_ky_price=2.96)

    cutoff_date = market_full["date"].iloc[180]
    market_trunc = market_full[market_full["date"] <= cutoff_date].copy()

    with patch("src.feature_engineering.fetch_cboe_crude_volatility_ovx", return_value=pd.DataFrame()), \
         patch("src.feature_engineering.fetch_baker_hughes_rig_counts", return_value=pd.DataFrame()):
        feat_trunc = create_feature_matrix(market_trunc, None, forecast_horizon=5, region=region_name)
        feat_full = create_feature_matrix(market_full, None, forecast_horizon=5, region=region_name)
        mh = train_multi_horizon_models(market_full, None, horizons=[1, 5], region=region_name, model_type="ridge")

    common_dates = feat_trunc["date"].unique()
    ft_sub = feat_trunc[feat_trunc["date"].isin(common_dates)].sort_values("date").reset_index(drop=True)
    ff_sub = feat_full[feat_full["date"].isin(common_dates)].sort_values("date").reset_index(drop=True)
    target_cols = {c for c in ft_sub.columns if c.startswith("target_")}
    for col in [c for c in ft_sub.columns if c not in target_cols and c != "date"]:
        if col in ff_sub.columns and np.issubdtype(ft_sub[col].dtype, np.number):
            np.testing.assert_allclose(
                ft_sub[col].values,
                ff_sub[col].values,
                rtol=1e-5,
                atol=1e-5,
                err_msg=f"PIT leakage detected in {region_name} feature '{col}'",
            )

    # Verify exact target shifting and contemporary t=0 inference date preservation
    full_matrix = feat_full.attrs["full_feature_matrix"]
    expected_t5 = full_matrix["gasoline_rbob"].shift(-5).dropna().values
    np.testing.assert_allclose(feat_full["target_price_5d"].values, expected_t5, rtol=1e-6, atol=1e-6)

    expected_latest = str(market_full["date"].iloc[-1])
    for h in (1, 5):
        res_h = mh[h]
        assert res_h["live_feature_origin_date"] == expected_latest
        ridge_step = res_h["model_hybrid"].named_steps["ridgecv"]
        assert ridge_step.fit_intercept is False
        assert ridge_step.alpha_ in RIDGE_CV_ALPHAS

