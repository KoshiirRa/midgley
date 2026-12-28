"""
Regression Tests for Issue #732: Critical Calibration Regression & Model Degradation Fixes.
Validates:
1. Bias-aware RMSE regional residual std & strict PIT as_of_date filtering (no future leakage).
2. Adaptive Conformal Inference (ACI) alpha adaptation & distribution-shift tail expansion.
3. Calibration residual cascade for sparse regions (3..9 live rows do not collapse to default_std).
4. Validation-gated hybrid-vs-quant skill shrinkage and persistence degradation guardrail.
5. Authentic EIA retail history & AsymmetricECM fitting for Newark_DE, Charlotte_NC, Port_St_Lucie_FL.
"""

import numpy as np
import pandas as pd
import pytest

from src.models import (
    AdaptiveConformalInference,
    RIDGE_CV_ALPHAS,
    StandardizedFeatureClipper,
    apply_live_skill_guardrail,
    apply_validation_performance_gating,
    compute_conformal_prediction_intervals,
    enforce_forecast_plausibility_gate,
    train_and_compare_models,
)
from src.model_evaluation import evaluate_interval_calibration
from src.prediction_logger import (
    compute_adaptive_conformal_alpha,
    compute_regional_residual_std,
    compute_rolling_scoreboard_metrics,
    filter_evaluated_history_by_window,
    get_regional_calibration_residuals,
    log_predictions,
)
from src.asymmetric_ecm import AsymmetricECM
from src.locations.newark.regional import _generate_synthetic_newark_data
from src.locations.charlotte.regional import _generate_synthetic_charlotte_data
from src.locations.port_st_lucie.regional import _generate_synthetic_port_st_lucie_data


@pytest.fixture(autouse=True)
def isolate_testing_env(monkeypatch):
    monkeypatch.setenv("TESTING", "1")


def test_compute_regional_residual_std_captures_systematic_bias():
    """
    When a region has a persistent basis bias (e.g., actual = pred + $0.30 +/- $0.02),
    centered std is ~$0.02 (collapsing 95% CI to +/- $0.04 -> 0% coverage).
    RMSE-based residual std must reflect total error (~$0.30).
    """
    rows = []
    for i in range(15):
        rows.append({
            "forecast_target_date": f"2026-10-{i + 1:02d}",
            "forecast_horizon_days": 5,
            "region": "Biased_Metro",
            "actual_5d_price": 4.00 + 0.01 * (i % 3),
            "predicted_5d_price": 3.70 + 0.01 * (i % 3),
            "is_retroactive_backtest": False,
        })
    df = pd.DataFrame(rows)

    res_std = compute_regional_residual_std(region="Biased_Metro", window_days=30, horizon_days=5, df=df)
    assert res_std >= 0.29, f"Expected bias-aware RMSE >= 0.29, got {res_std}"


def test_filter_evaluated_history_enforces_pit_as_of_date():
    """Verify as_of_date strictly excludes observations whose target_date lies in the future."""
    df = pd.DataFrame([
        {
            "forecast_target_date": "2026-10-05",
            "forecast_horizon_days": 5,
            "region": "National",
            "actual_5d_price": 2.50,
            "predicted_5d_price": 2.45,
            "is_retroactive_backtest": False,
        },
        {
            "forecast_target_date": "2026-10-20",
            "forecast_horizon_days": 5,
            "region": "National",
            "actual_5d_price": 3.50,
            "predicted_5d_price": 2.50,
            "is_retroactive_backtest": False,
        },
    ])

    pit_df = filter_evaluated_history_by_window(df, window_days=60, region="National", as_of_date="2026-10-10")
    assert len(pit_df) == 1
    assert pit_df.iloc[0]["forecast_target_date"] == "2026-10-05"


def test_conformal_intervals_widen_under_shift_and_small_samples():
    """
    When ACI lowers alpha below target_alpha after misses (forcing k > n),
    compute_conformal_prediction_intervals must widen beyond the historical max residual
    rather than clipping flat at sorted_residuals[-1].
    """
    resids = np.array([0.05, 0.08, 0.10, 0.12, 0.14, 0.15, 0.16, 0.18, 0.19, 0.20])
    low_static, high_static = compute_conformal_prediction_intervals(3.50, resids, alpha=0.05, target_alpha=0.05)
    low_shifted, high_shifted = compute_conformal_prediction_intervals(3.50, resids, alpha=0.01, target_alpha=0.05)

    hw_static = float(high_static - low_static) / 2.0
    hw_shifted = float(high_shifted - low_shifted) / 2.0
    assert hw_shifted > hw_static
    assert hw_shifted > 0.20

    # Also validate AdaptiveConformalInference.compute_interval forwards target_alpha
    aci = AdaptiveConformalInference(target_alpha=0.05, gamma=0.02, initial_alpha=0.05)
    for _ in range(5):
        aci.update(y_true=4.50, lower_bound=3.30, upper_bound=3.70)
    assert aci.current_alpha < 0.05
    low_aci, high_aci = aci.compute_interval(3.50, resids)
    assert (float(high_aci - low_aci) / 2.0) > 0.20


def test_calibration_residuals_cascade_and_adaptive_alpha_pit():
    """
    Regions with 4 live rows (<10) should cascade cleanly rather than returning empty,
    and compute_adaptive_conformal_alpha should decrease alpha after a streak of misses.
    """
    rows = []
    # 15 post-cutoff retroactive rows + 6 recent live rows with misses
    for i in range(15):
        rows.append({
            "log_timestamp": "2026-12-26 04:00:00",
            "forecast_target_date": f"2026-08-{i + 1:02d}",
            "forecast_horizon_days": 5,
            "region": "Sparse_Metro",
            "actual_5d_price": 3.20,
            "predicted_5d_price": 3.00,
            "within_95ci_hit": 1.0,
            "is_retroactive_backtest": True,
        })
    for i in range(6):
        rows.append({
            "forecast_target_date": f"2026-10-{i + 1:02d}",
            "forecast_horizon_days": 5,
            "region": "Sparse_Metro",
            "actual_5d_price": 3.55,
            "predicted_5d_price": 3.10,
            "within_95ci_hit": 0.0,
            "is_retroactive_backtest": False,
        })
    df = pd.DataFrame(rows)

    resids = get_regional_calibration_residuals(
        region="Sparse_Metro",
        horizon_days=5,
        window_days=60,
        min_samples=10,
        as_of_date="2026-10-10",
        df=df,
    )
    assert len(resids) >= 6
    assert float(np.max(resids)) >= 0.44

    eff_alpha = compute_adaptive_conformal_alpha(
        region="Sparse_Metro",
        target_alpha=0.05,
        gamma=0.02,
        as_of_date="2026-10-10",
        df=df,
    )
    assert eff_alpha < 0.05


def test_log_predictions_uses_adaptive_conformal_for_biased_region(tmp_path, monkeypatch):
    """Verify log_predictions computes widened PIT-safe adaptive conformal bounds for a biased region."""
    import src.prediction_logger as pl

    csv_path = str(tmp_path / "prediction_history.csv")
    monkeypatch.setattr(pl, "HISTORY_CSV_PATH", csv_path)

    # Seed matured live history with systematic $0.35 error and prior misses
    seed_rows = []
    for i in range(12):
        seed_rows.append({
            "forecast_id": f"seed_{i}",
            "issued_at_utc": f"2026-10-{i + 1:02d}T04:00:00Z",
            "log_timestamp": f"2026-10-{i + 1:02d} 04:00:00",
            "forecast_target_date": f"2026-10-{i + 2:02d}",
            "forecast_horizon_days": 1,
            "region": "Newark_DE",
            "model_version": "v1.6-Ipatieff-ECM-NewarkDE-Ridge",
            "run_type": "LIVE_PROSPECTIVE",
            "headline_trigger": "",
            "current_base_price": 3.70,
            "predicted_5d_price": 3.70,
            "predicted_direction": "UP",
            "actual_5d_price": 4.05,
            "actual_direction": "UP",
            "error_dollars": 0.35,
            "directional_hit": 1.0,
            "llm_price_pressure": 0.0,
            "llm_supply_disruption": 0.0,
            "quant_baseline_5d_price": 3.70,
            "llm_augmentation_delta": 0.0,
            "prediction_lower_95ci": 3.60,
            "prediction_upper_95ci": 3.80,
            "within_95ci_hit": 0.0,
            "data_source_provenance": "eia_retail_feed:Newark_DE",
            "is_retroactive_backtest": False,
        })
    pd.DataFrame(seed_rows).to_csv(csv_path, index=False)

    new_pred = pd.DataFrame([{
        "date": "2026-10-15",
        "current_price": 3.70,
        "predicted_5d_price": 3.72,
        "quant_baseline_5d_price": 3.71,
        "forecast_horizon_days": 1,
        "is_retroactive_backtest": False,
    }])
    n_logged = log_predictions(
        new_pred,
        region="Newark_DE",
        model_version="v1.6-Ipatieff-ECM-NewarkDE-Ridge",
        run_type="LIVE_PROSPECTIVE",
        forecast_horizon_days=1,
        is_retroactive_backtest=False,
    )
    assert n_logged == 1
    out_df = pd.read_csv(csv_path)
    last_row = out_df.iloc[-1]
    hw = (float(last_row["prediction_upper_95ci"]) - float(last_row["prediction_lower_95ci"])) / 2.0
    # Must cover the $0.35 error regime (not collapse to $0.0537 default_std!)
    assert hw >= 0.35, f"Expected adaptive conformal half-width >= 0.35, got {hw}"


def test_validation_performance_gating_prevents_degraded_hybrid_blowup():
    """
    When hybrid validation MAE degrades relative to quant validation MAE (>=5% worse),
    apply_validation_performance_gating shrinks the event delta to 0 (pure quant).
    When effective model also underperforms persistence, shrinks toward base_price.
    """
    # Case 1: Hybrid 10% worse than quant, quant beats persistence -> falls back to pure quant
    pred, meta = apply_validation_performance_gating(
        raw_hybrid_price=2.76,
        raw_quant_price=2.63,
        base_price=2.60,
        hybrid_val_mae=0.140,
        quant_val_mae=0.120,
        persistence_val_mae=0.125,
    )
    assert meta["validation_gated"] is True
    assert meta["validation_event_weight"] == 0.0
    assert meta["validation_model_weight"] == 1.0
    assert pred == pytest.approx(2.63, abs=1e-4)

    # Case 2: Both hybrid and quant beat persistence, hybrid beats quant -> full hybrid preserved
    pred2, meta2 = apply_validation_performance_gating(
        raw_hybrid_price=2.76,
        raw_quant_price=2.63,
        base_price=2.60,
        hybrid_val_mae=0.100,
        quant_val_mae=0.115,
        persistence_val_mae=0.125,
    )
    assert meta2["validation_gated"] is False
    assert meta2["validation_event_weight"] == 1.0
    assert meta2["validation_model_weight"] == 1.0
    assert pred2 == pytest.approx(2.76, abs=1e-4)

    # Case 3: Effective model worse than persistence -> blended toward base_price
    pred3, meta3 = apply_validation_performance_gating(
        raw_hybrid_price=2.80,
        raw_quant_price=2.80,
        base_price=2.60,
        hybrid_val_mae=0.150,
        quant_val_mae=0.150,
        persistence_val_mae=0.120,
    )
    assert meta3["validation_gated"] is True
    assert meta3["validation_model_weight"] < 1.0
    assert 2.60 < pred3 < 2.80


def test_plausibility_gate_horizon_scaled_floor():
    """Verify 1-day plausibility divergence bound is tighter than 5-day bound."""
    p_1d, gated_1d, _ = enforce_forecast_plausibility_gate(
        hybrid_pred_price=2.75,
        quant_pred_price=2.60,
        base_price=2.60,
        horizon_days=1,
        residual_std=0.05,
    )
    assert gated_1d is True
    assert p_1d < 2.75

    p_5d, gated_5d, _ = enforce_forecast_plausibility_gate(
        hybrid_pred_price=2.75,
        quant_pred_price=2.60,
        base_price=2.60,
        horizon_days=5,
        residual_std=0.05,
    )
    assert gated_5d is False
    assert p_5d == pytest.approx(2.75, abs=1e-4)


@pytest.mark.parametrize(
    "gen_fn,col_name,live_price",
    [
        (_generate_synthetic_newark_data, "newark_retail_gasoline", 3.75),
        (_generate_synthetic_charlotte_data, "charlotte_retail_gasoline", 3.15),
        (_generate_synthetic_port_st_lucie_data, "port_st_lucie_retail_gasoline", 3.45),
    ],
)
def test_regional_series_support_asymmetric_ecm_fitting(gen_fn, col_name, live_price):
    """
    Verify Newark_DE, Charlotte_NC, and Port_St_Lucie_FL retail series preserve non-zero spread
    variance so AsymmetricECM fits cleanly instead of failing with synthetic constant-margin rejection.
    """
    df = gen_fn("2025-01-01", "2025-06-30", live_current_price=live_price)
    assert pytest.approx(df[col_name].iloc[-1], rel=1e-3) == live_price
    spread_var = float(np.var(df[col_name].values - df["gasoline_rbob"].values))
    assert spread_var >= 1e-6

    ecm = AsymmetricECM(wholesale_lags=3, retail_lags=2)
    ecm.fit(retail_data=df[col_name], wholesale_series=df["gasoline_rbob"])
    assert ecm.is_fitted is True


def test_standardized_feature_clipper_and_extended_ridge_alphas():
    """
    Issue #778: StandardizedFeatureClipper bounds extreme standardized live z-scores
    (+/-5sigma+ sparse event/vintage features) and RidgeCV explores alphas above 2500.0.
    """
    from sklearn.base import clone
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    clipper = StandardizedFeatureClipper(clip_value=3.5)
    cloned = clone(clipper)
    assert cloned.clip_value == 3.5

    arr = np.array([[-12.0, -3.5, 0.0, 3.5, 18.0, np.nan, np.inf]])
    out = cloned.fit_transform(arr)
    assert np.all(np.isfinite(out))
    assert float(np.min(out)) == -3.5
    assert float(np.max(out)) == 3.5
    assert out[0, 5] == 0.0

    # Verify extended regularization grid exceeds legacy 2500.0 ceiling
    assert max(RIDGE_CV_ALPHAS) >= 50000.0

    # Verify pipeline fitted on noisy high-dimensional returns includes StandardizedFeatureClipper
    rng = np.random.default_rng(778)
    n_train, n_test, n_feats = 90, 25, 40
    X_tr = pd.DataFrame(rng.normal(0.0, 1.0, (n_train, n_feats)), columns=[f"f{i}" for i in range(n_feats)])
    X_te = pd.DataFrame(rng.normal(0.0, 1.0, (n_test, n_feats)), columns=[f"f{i}" for i in range(n_feats)])
    # Inject extreme sparse event outlier on live inference row
    X_live = X_te.iloc[-1:].copy()
    X_live["f0"] = 25.0
    y_tr = pd.Series(rng.normal(0.0, 0.02, n_train))
    y_te = pd.Series(rng.normal(0.0, 0.02, n_test))
    dates = pd.bdate_range("2026-01-01", periods=n_test)
    prices = np.full(n_test, 2.50)

    splits = {
        "X_train_quant": X_tr,
        "X_train_hybrid": X_tr,
        "y_train": y_tr,
        "X_test_quant": X_te,
        "X_test_hybrid": X_te,
        "y_test": y_te,
        "y_test_price": pd.Series(prices * (1.0 + y_te.values)),
        "y_test_return": y_te,
        "test_df": pd.DataFrame({"date": dates, "gasoline_rbob": prices}),
        "quant_feature_names": list(X_tr.columns),
        "hybrid_feature_names": list(X_tr.columns),
        "forecast_horizon": 5,
        "predict_returns": True,
        "X_live_quant": X_live,
        "X_live_hybrid": X_live,
        "live_current_price": 2.50,
    }
    res = train_and_compare_models(splits, model_type="ridge")
    pipe = res["model_hybrid"]
    assert "standardizedfeatureclipper" in pipe.named_steps
    assert isinstance(pipe.named_steps["standardizedfeatureclipper"], StandardizedFeatureClipper)
    assert pipe.named_steps["ridgecv"].alpha_ in RIDGE_CV_ALPHAS
    # Clipped live prediction must remain well-behaved despite +25sigma feature shock
    assert 2.00 <= res["live_pred_price"] <= 3.00

    # Verify StandardScaler + Clipper pipeline directly bounds transformed z-score
    p_check = make_pipeline(StandardScaler(), StandardizedFeatureClipper(clip_value=3.5))
    p_check.fit(X_tr)
    z_live = p_check.transform(X_live)
    assert float(np.max(np.abs(z_live))) <= 3.5


def test_apply_live_skill_guardrail_two_stage_remediation():
    """
    Issue #778: When live LLM augmentation degrades pure quant (e.g. National 25% win rate)
    while quant beats naive persistence, Stage 1 cleanly restores the pure quant forecast
    instead of blending a bogus LLM spike toward persistence in the wrong direction.
    """
    # Case 1: LLM degrades quant (25% win rate), quant beats naive -> pure quant restored
    pred1, meta1 = apply_live_skill_guardrail(
        raw_hybrid_price=2.4500,
        raw_quant_price=2.3800,
        current_base_price=2.4050,
        live_scoreboard={
            "total_evaluations": 80,
            "mae_dollars": 0.1323,
            "quant_baseline_mae": 0.0853,
            "naive_persistence_mae": 0.0861,
            "llm_vs_quant_win_rate_pct": 25.0,
            "model_uplift_mae_pct": -53.70,
        },
    )
    assert meta1["live_guardrail_active"] is True
    assert meta1["live_event_weight"] == 0.0
    assert meta1["persistence_blended"] is False
    assert pred1 == pytest.approx(2.3800, abs=1e-4)

    # Case 2: Both LLM and pure quant degrade persistence (>2% worse) -> Stage 1 + Stage 2
    pred2, meta2 = apply_live_skill_guardrail(
        raw_hybrid_price=2.5000,
        raw_quant_price=2.3600,
        current_base_price=2.4000,
        live_scoreboard={
            "total_evaluations": 40,
            "mae_dollars": 0.1500,
            "quant_baseline_mae": 0.1200,
            "naive_persistence_mae": 0.1000,
            "llm_vs_quant_win_rate_pct": 20.0,
            "model_uplift_mae_pct": -50.0,
        },
    )
    assert meta2["live_guardrail_active"] is True
    assert meta2["live_event_weight"] == 0.0
    assert meta2["persistence_blended"] is True
    # Blended 50% between quant (2.36) and base (2.40) -> 2.38 (still DOWN, not corrupted UP!)
    assert pred2 == pytest.approx(2.3800, abs=1e-4)

    # Case 3: Healthy live skill -> full hybrid preserved
    pred3, meta3 = apply_live_skill_guardrail(
        raw_hybrid_price=2.4500,
        raw_quant_price=2.4200,
        current_base_price=2.4000,
        live_scoreboard={
            "total_evaluations": 40,
            "mae_dollars": 0.0700,
            "quant_baseline_mae": 0.0800,
            "naive_persistence_mae": 0.0900,
            "llm_vs_quant_win_rate_pct": 65.0,
            "model_uplift_mae_pct": 22.22,
        },
    )
    assert meta3["live_guardrail_active"] is False
    assert meta3["live_event_weight"] == 1.0
    assert pred3 == pytest.approx(2.4500, abs=1e-4)


def test_horizon_specific_conformal_avoids_5d_bloating_1d(tmp_path, monkeypatch):
    """
    Issue #778: 1-day conformal intervals must use 1-day matured live residuals rather
    than being bloated to identical 5-day widths by an all-horizon 14-day residual floor.
    """
    import src.prediction_logger as pl

    csv_path = str(tmp_path / "prediction_history.csv")
    monkeypatch.setattr(pl, "HISTORY_CSV_PATH", csv_path)

    seed_rows = []
    for i in range(12):
        tgt = f"2026-10-{i + 2:02d}"
        # 1D residuals are tight ($0.03), 5D residuals are wide ($0.32)
        seed_rows.append({
            "forecast_id": f"nat_h1_{i}",
            "issued_at_utc": f"2026-10-{i + 1:02d}T04:00:00Z",
            "log_timestamp": f"2026-10-{i + 1:02d} 04:00:00",
            "forecast_target_date": tgt,
            "forecast_horizon_days": 1,
            "region": "National",
            "model_version": "v1.6-Ipatieff-National-Ridge",
            "run_type": "LIVE_PROSPECTIVE",
            "headline_trigger": "",
            "current_base_price": 2.45,
            "predicted_5d_price": 2.45,
            "predicted_direction": "FLAT",
            "actual_5d_price": 2.48,
            "actual_direction": "UP",
            "error_dollars": 0.03,
            "directional_hit": 0.0,
            "llm_price_pressure": 0.0,
            "llm_supply_disruption": 0.0,
            "quant_baseline_5d_price": 2.46,
            "llm_augmentation_delta": -0.01,
            "prediction_lower_95ci": 2.35,
            "prediction_upper_95ci": 2.55,
            "within_95ci_hit": 1.0,
            "data_source_provenance": "yfinance:RB=F",
            "is_retroactive_backtest": False,
        })
        seed_rows.append({
            "forecast_id": f"nat_h5_{i}",
            "issued_at_utc": f"2026-10-{i + 1:02d}T04:00:00Z",
            "log_timestamp": f"2026-10-{i + 1:02d} 04:00:00",
            "forecast_target_date": tgt,
            "forecast_horizon_days": 5,
            "region": "National",
            "model_version": "v1.6-Ipatieff-National-Ridge",
            "run_type": "LIVE_PROSPECTIVE",
            "headline_trigger": "",
            "current_base_price": 2.45,
            "predicted_5d_price": 2.45,
            "predicted_direction": "FLAT",
            "actual_5d_price": 2.77,
            "actual_direction": "UP",
            "error_dollars": 0.32,
            "directional_hit": 0.0,
            "llm_price_pressure": 0.0,
            "llm_supply_disruption": 0.0,
            "quant_baseline_5d_price": 2.46,
            "llm_augmentation_delta": -0.01,
            "prediction_lower_95ci": 2.35,
            "prediction_upper_95ci": 2.55,
            "within_95ci_hit": 0.0,
            "data_source_provenance": "yfinance:RB=F",
            "is_retroactive_backtest": False,
        })
    pd.DataFrame(seed_rows).to_csv(csv_path, index=False)

    # Verify scoreboard exposes quant_baseline_mae
    sb = compute_rolling_scoreboard_metrics(window_days=30, region="National", include_retroactive=False, df=pd.read_csv(csv_path))
    assert "quant_baseline_mae" in sb
    assert sb["quant_baseline_mae"] > 0.0

    # Verify horizon-specific ACI alpha differentiates 1D (all hits) vs 5D (all misses)
    alpha_1d = compute_adaptive_conformal_alpha(
        region="National", horizon_days=1, as_of_date="2026-10-15", df=pd.read_csv(csv_path)
    )
    alpha_5d = compute_adaptive_conformal_alpha(
        region="National", horizon_days=5, as_of_date="2026-10-15", df=pd.read_csv(csv_path)
    )
    assert alpha_5d < alpha_1d

    # Log new 1D and 5D forecasts and verify 1D half-width is strictly tighter than 5D
    log_predictions(
        pd.DataFrame([{"date": "2026-10-15", "current_price": 2.45, "predicted_5d_price": 2.45, "forecast_horizon_days": 1, "is_retroactive_backtest": False}]),
        region="National",
        model_version="v1.6-Ipatieff-National-Ridge",
        run_type="LIVE_PROSPECTIVE",
        forecast_horizon_days=1,
        is_retroactive_backtest=False,
    )
    log_predictions(
        pd.DataFrame([{"date": "2026-10-15", "current_price": 2.45, "predicted_5d_price": 2.45, "forecast_horizon_days": 5, "is_retroactive_backtest": False}]),
        region="National",
        model_version="v1.6-Ipatieff-National-Ridge",
        run_type="LIVE_PROSPECTIVE",
        forecast_horizon_days=5,
        is_retroactive_backtest=False,
    )
    out = pd.read_csv(csv_path)
    row_1d = out.iloc[-2]
    row_5d = out.iloc[-1]
    hw_1d = (float(row_1d["prediction_upper_95ci"]) - float(row_1d["prediction_lower_95ci"])) / 2.0
    hw_5d = (float(row_5d["prediction_upper_95ci"]) - float(row_5d["prediction_lower_95ci"])) / 2.0
    assert hw_1d < hw_5d * 0.5, f"Expected 1D half-width ({hw_1d}) << 5D half-width ({hw_5d})"


def test_asymmetric_conformal_and_interval_calibration_gate():
    """
    Issue #778: Asymmetric signed-residual conformal intervals tighten width under persistent
    directional bias, and evaluate_interval_calibration detects under-coverage regressions.
    """
    rng = np.random.default_rng(778)
    signed_resids = 0.30 + rng.normal(0.0, 0.03, size=40)

    sym_low, sym_high = compute_conformal_prediction_intervals(3.50, signed_resids, alpha=0.05, asymmetric=False)
    asym_low, asym_high = compute_conformal_prediction_intervals(3.50, signed_resids, alpha=0.05, asymmetric=True)

    sym_width = float(sym_high - sym_low)
    asym_width = float(asym_high - asym_low)
    assert asym_width < sym_width
    # Asymmetric interval should shift upward to cover the +0.30 bias cleanly
    assert float(asym_low) > 3.50
    assert float(asym_high) >= 3.80

    # Calibration evaluation gate: well-calibrated vs regressed (62.5%) vs insufficient
    actuals = np.full(40, 3.80)
    good_res = evaluate_interval_calibration(actuals, np.full(40, 3.60), np.full(40, 4.00), nominal_confidence=0.95)
    assert good_res["calibration_gate_passed"] is True
    assert good_res["calibration_status"] == "WELL_CALIBRATED"
    assert good_res["empirical_coverage_pct"] == 100.0

    # 25/40 = 62.5% coverage -> must fail calibration gate with elevated Winkler score
    bad_low = np.where(np.arange(40) < 25, 3.60, 3.90)
    bad_high = np.where(np.arange(40) < 25, 4.00, 4.10)
    bad_res = evaluate_interval_calibration(actuals, bad_low, bad_high, nominal_confidence=0.95)
    assert bad_res["calibration_gate_passed"] is False
    assert bad_res["calibration_status"] == "UNDER_COVERED"
    assert bad_res["empirical_coverage_pct"] == 62.5
    assert bad_res["winkler_score"] > good_res["winkler_score"]

    # Empty input must report INSUFFICIENT_DATA honestly
    empty_res = evaluate_interval_calibration([], [], [], nominal_confidence=0.95)
    assert empty_res["calibration_gate_passed"] is False
    assert empty_res["calibration_status"] == "INSUFFICIENT_DATA"


def test_return_target_ridge_cv_zero_drift_prevents_regime_reversal_degradation():
    """
    Issue #848: Return-target RidgeCV must use persistence-centered zero-intercept shrinkage
    (fit_intercept=False), MAE-aligned purged CV scoring, and extended alpha ceiling (>=1e6)
    so stale training-window drift cannot degrade out-of-time MAE during regime reversals,
    while preserving positive uplift when genuine predictive signal exists and keeping
    fit_intercept=True for level-target forecasts.
    """
    assert max(RIDGE_CV_ALPHAS) >= 1_000_000.0

    rng = np.random.default_rng(848)
    n_train, n_test, n_feats = 180, 60, 60
    cols = [f"f{i}" for i in range(n_feats)]

    # 1. Regime reversal with strong training drift (+1.5%/5d) -> negative test drift (-1.5%/5d)
    X_tr = pd.DataFrame(rng.normal(0.0, 1.0, (n_train, n_feats)), columns=cols)
    X_te = pd.DataFrame(rng.normal(0.0, 1.0, (n_test, n_feats)), columns=cols)
    y_tr = pd.Series(rng.normal(0.015, 0.015, n_train))
    y_te = pd.Series(rng.normal(-0.015, 0.015, n_test))
    te_prices = np.full(n_test, 2.50)
    dates = pd.bdate_range("2026-01-01", periods=n_test)

    drift_splits = {
        "X_train_quant": X_tr,
        "X_train_hybrid": X_tr,
        "y_train": y_tr,
        "X_test_quant": X_te,
        "X_test_hybrid": X_te,
        "y_test": y_te,
        "y_test_price": pd.Series(te_prices * (1.0 + y_te.values)),
        "y_test_return": y_te,
        "test_df": pd.DataFrame({"date": dates, "gasoline_rbob": te_prices}),
        "quant_feature_names": cols,
        "hybrid_feature_names": cols,
        "forecast_horizon": 5,
        "predict_returns": True,
        "X_live_quant": X_te.iloc[-1:],
        "X_live_hybrid": X_te.iloc[-1:],
        "live_current_price": 2.50,
    }
    drift_res = train_and_compare_models(drift_splits, model_type="ridge")
    ridge_step = drift_res["model_hybrid"].named_steps["ridgecv"]
    prosp_step = drift_res["prospective_model_hybrid"].named_steps["ridgecv"]

    assert ridge_step.fit_intercept is False
    assert ridge_step.scoring == "neg_mean_absolute_error"
    assert prosp_step.fit_intercept is False
    assert prosp_step.scoring == "neg_mean_absolute_error"
    # Zero-drift shrinkage avoids severe negative uplift against naive persistence
    assert drift_res["model_uplift_over_persistence_pct"] >= -2.5

    # 2. Genuine predictive signal must still achieve clear positive uplift over persistence
    y_sig_tr = pd.Series(0.018 * X_tr["f0"] - 0.015 * X_tr["f1"] + rng.normal(0.0, 0.010, n_train))
    y_sig_te = pd.Series(0.018 * X_te["f0"] - 0.015 * X_te["f1"] + rng.normal(0.0, 0.010, n_test))
    sig_splits = {
        **drift_splits,
        "y_train": y_sig_tr,
        "y_test": y_sig_te,
        "y_test_price": pd.Series(te_prices * (1.0 + y_sig_te.values)),
        "y_test_return": y_sig_te,
    }
    sig_res = train_and_compare_models(sig_splits, model_type="ridge")
    assert sig_res["model_uplift_over_persistence_pct"] > 10.0

    # 3. Level-target formulation (predict_returns=False) must retain fit_intercept=True
    level_splits = {
        **drift_splits,
        "y_train": pd.Series(2.50 + y_tr.values),
        "y_test": pd.Series(2.50 + y_te.values),
        "predict_returns": False,
    }
    level_res = train_and_compare_models(level_splits, model_type="ridge")
    assert level_res["model_hybrid"].named_steps["ridgecv"].fit_intercept is True

