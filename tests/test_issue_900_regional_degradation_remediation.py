"""
Regression tests for Issue #900: Investigate and remediate regional model performance
degradations vs naive baselines (Newark DE, Cincinnati OH, Denver CO, Honolulu HI, Chicago IL).

Verifies:
1. RidgeCV regularization grid (`RIDGE_CV_ALPHAS` max `1e6`, validated on genuine data)
   and strict PIT truncation invariance & proxy-column exclusion for Newark_DE and Cincinnati_OH.
2. Causal Stage-1 wholesale gating (`compute_causal_stage1_gated_wholesale_predictions`)
   and symmetric ECM / pass-through inputs in `_evaluate_historical_ecm_and_oos_maes`
   (zero holdout leakage from late test-period wholesale shocks).
3. Genuine-observation-only OOS retail validation (`_compute_oos_retail_validation_maes`,
   `_resolve_genuine_oos_retail_series`): excludes static fallbacks, isolated-basis PADD
   proxies, backward-filled prefixes, and forward-filled flat plateaus; returns `None`
   when genuine observed targets are insufficient.
4. `apply_regional_ecm_validation_gating`:
   - Compares ECM against `min(prop_mae, persistence_mae)` including exact `0.0`
     zero-error persistence and pass-through benchmarks (while safely ignoring `None`,
     `NaN`, and negative values).
   - Catches ultra-recent 10-day regime reversals (`ecm_short_recent_val_mae`) even when
     30-day trailing averages still reflect a prior crash regime.
   - Suppresses degraded regional ECM via matured live scoreboard uplift (< -2% -> 0 at <= -10%)
     or collapsed directional hit rate (< 35% -> 0 at <= 20%), while preserving healthy
     regions (e.g. Houston_TX / Boston_MA) 100% untouched.
   - Applies `ecm_weight` and `retail_model_weight` symmetrically to hybrid and quant
     baselines so `llm_augmentation_delta` stays uncontaminated.
5. `_select_active_scoreboard`:
   - Prefers adequately sampled exact-horizon scoreboards (`n >= min_evals`), falling back
     to pooled scoreboards ONLY when exact-horizon coverage is missing or sparse.
6. `apply_live_skill_guardrail(..., adaptive_persistence_alpha=True)`:
   - Preserves exact legacy 0.50 blending when `adaptive_persistence_alpha=False`.
   - Scales persistence shrinkage smoothly up to 0.90 under severe regional degradation
     (-185% Cincinnati OH / 0% hit rate Newark DE) symmetrically for hybrid and quant.
7. End-to-end `run_regional_pipeline` tests:
   - Cincinnati_OH live-degraded h=5 ECM snap-back is suppressed without phantom +$0.12..+$0.25 jump.
   - Per-horizon scoreboard isolation preserves healthy adequately sampled 1D while gating degraded 5D.
   - Honolulu_HI uses 1:1 additive wholesale dollar pass-through (no 2.3x retail/RBOB tax amplification),
     while Los_Angeles_CA preserves exact 3.25% wholesale sales-tax pass-through scaling.
"""

from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.eia_retail_feed import get_regional_retail_history
from src.locations.runner import (
    _compute_oos_retail_validation_maes,
    _evaluate_historical_ecm_and_oos_maes,
    _fit_train_only_ecm,
    _resolve_genuine_oos_retail_series,
    _select_active_scoreboard,
    run_regional_pipeline,
)
from src.models import (
    RIDGE_CV_ALPHAS,
    apply_live_skill_guardrail,
    apply_regional_ecm_validation_gating,
    compute_causal_stage1_gated_wholesale_predictions,
    train_multi_horizon_models,
)


@pytest.fixture(autouse=True)
def _force_testing_env(monkeypatch):
    monkeypatch.setenv("TESTING", "1")


def test_ridge_cv_alphas_and_newark_cincinnati_pit_safety():
    """
    Issue #900: Verify RIDGE_CV_ALPHAS retains the validated [0.1, 1e6] grid (genuine-data
    audit confirmed 0/160 hub-horizon-model and 0/120 rolling-cutoff selections exceed 1e6),
    regional refinery/tax proxy columns never enter wholesale RidgeCV inputs, and Newark_DE /
    Cincinnati_OH feature matrices + Stage-1 forecasts obey strict PIT truncation invariance.
    """
    from src.feature_engineering import create_feature_matrix
    from src.locations.cincinnati.regional import _generate_synthetic_cincinnati_data
    from src.locations.newark.regional import _generate_synthetic_newark_data

    assert max(RIDGE_CV_ALPHAS) == 1_000_000.0

    for reg_name, market_df in (
        ("Newark_DE", _generate_synthetic_newark_data("2025-01-01", "2026-06-01", live_current_price=3.30)),
        ("Cincinnati_OH", _generate_synthetic_cincinnati_data("2025-01-01", "2026-06-01", live_oh_price=2.73, live_ky_price=2.92)),
    ):
        with patch("src.feature_engineering.fetch_cboe_crude_volatility_ovx", return_value=pd.DataFrame()), \
             patch("src.feature_engineering.fetch_baker_hughes_rig_counts", return_value=pd.DataFrame()):
            mh = train_multi_horizon_models(market_df, None, horizons=[1, 5], region=reg_name, model_type="ridge")
            cutoff_dt = market_df["date"].iloc[-30]
            f_full = create_feature_matrix(market_df, None, forecast_horizon=5, region=reg_name)
            f_trunc = create_feature_matrix(
                market_df[market_df["date"] <= cutoff_dt].copy(), None, forecast_horizon=5, region=reg_name
            )

        # Truncation invariance on common labelled dates
        common = f_trunc["date"].unique()
        sub_t = f_trunc[f_trunc["date"].isin(common)].sort_values("date").reset_index(drop=True)
        sub_f = f_full[f_full["date"].isin(common)].sort_values("date").reset_index(drop=True)
        for col in ("gas_return_5d", "crack_spread", "rbob_rsi_14", "rvp_max_allowable_psi"):
            if col in sub_t.columns and col in sub_f.columns:
                np.testing.assert_allclose(sub_t[col].values, sub_f[col].values, rtol=1e-6, atol=1e-6)

        for h in (1, 5):
            est = mh[h]["model_quant"].named_steps["ridgecv"]
            assert est.fit_intercept is False
            assert est.alpha_ in RIDGE_CV_ALPHAS
            # Regional retail/tax proxy columns from market_df must not leak into wholesale RBOB Ridge inputs
            q_cols = set(mh[h]["splits"]["quant_feature_names"])
            assert "delaware_city_crack_spread" not in q_cols
            assert "oh_ky_tax_spread" not in q_cols
            assert "catlettsburg_crack_spread" not in q_cols
            assert "newark_retail_gasoline" not in q_cols
            assert "cincinnati_oh_retail_gasoline" not in q_cols


def test_regional_ecm_gate_enforces_persistence_benchmark_and_10d_regime_window():
    """
    Issue #900:
    1. When ECM beats noisy `prop_val_mae` but degrades `persistence_val_mae` by >=5%
       (Honolulu_HI / Newark_DE pattern), `ecm_weight` MUST drop to 0.0.
    2. When full & 30d OOS still look healthy (prior crash regime) but the ultra-recent
       10d window degrades persistence (Cincinnati_OH Dec trough pattern), `ecm_weight`
       MUST drop to 0.0.
    """
    # Case 1: ECM (0.045) < prop (0.060), but ECM degrades persistence (0.030) by +50% -> ecm_weight == 0.0
    h1, q1, m1 = apply_regional_ecm_validation_gating(
        ecm_hybrid_price=5.4400,
        ecm_quant_price=5.4400,
        prop_hybrid_price=5.4900,
        prop_quant_price=5.4900,
        base_price=5.4930,
        ecm_val_mae=0.045,
        prop_val_mae=0.060,
        persistence_val_mae=0.030,
        ecm_is_cointegrated=True,
    )
    assert m1["ecm_validation_gated"] is True
    assert m1["ecm_weight"] == 0.0
    assert h1 == pytest.approx(q1, abs=1e-4)
    # Must stay tightly near base/prop (5.49), NOT jump -5.3c down to 5.44
    assert abs(h1 - 5.4930) <= 0.005

    # Case 2: Full & 30d OOS pass, but ultra-recent 10d window degrades persistence by +25%
    h2, q2, m2 = apply_regional_ecm_validation_gating(
        ecm_hybrid_price=2.9200,
        ecm_quant_price=2.9150,
        prop_hybrid_price=2.7320,
        prop_quant_price=2.7310,
        base_price=2.7340,
        ecm_val_mae=0.200,
        prop_val_mae=0.250,
        persistence_val_mae=0.250,
        ecm_is_cointegrated=True,
        ecm_recent_val_mae=0.210,
        prop_recent_val_mae=0.260,
        persistence_recent_val_mae=0.260,
        ecm_short_recent_val_mae=0.125,
        prop_short_recent_val_mae=0.055,
        persistence_short_recent_val_mae=0.050,
    )
    assert m2["ecm_validation_gated"] is True
    assert m2["ecm_weight"] == 0.0
    # Phantom +$0.186 ECM jump is completely eliminated
    assert h2 <= 2.7340
    assert abs(h2 - q2) <= 0.0015


def test_regional_ecm_gate_closed_loop_live_suppression_preserves_healthy_regions():
    """
    Issue #900: Closed-loop live scoreboard gating suppresses actively degraded ECMs
    (Cincinnati_OH -184%, Newark_DE -11% / 0% hit rate) while preserving healthy regions
    (Houston_TX +29% / 86% hit rate) 100% untouched.
    """
    # Degraded region (Cincinnati_OH live scoreboard): suppresses ECM completely
    h_bad, q_bad, m_bad = apply_regional_ecm_validation_gating(
        ecm_hybrid_price=2.9200,
        ecm_quant_price=2.9200,
        prop_hybrid_price=2.7320,
        prop_quant_price=2.7320,
        base_price=2.7340,
        ecm_val_mae=0.200,
        prop_val_mae=0.250,
        persistence_val_mae=0.250,
        ecm_is_cointegrated=True,
        live_scoreboard={
            "total_evaluations": 53,
            "mae_dollars": 0.1572,
            "naive_persistence_mae": 0.0552,
            "model_uplift_mae_pct": -184.78,
            "directional_hit_rate_pct": 5.66,
        },
    )
    assert m_bad["ecm_validation_gated"] is True
    assert m_bad["live_ecm_suppressed"] is True
    assert m_bad["ecm_weight"] == 0.0
    assert h_bad == pytest.approx(2.7320, abs=1e-4)
    assert q_bad == pytest.approx(2.7320, abs=1e-4)

    # Collapsed hit rate even with mild MAE degradation (Newark_DE pattern: 0.0% hit rate)
    h_hit, _, m_hit = apply_regional_ecm_validation_gating(
        ecm_hybrid_price=3.2500,
        ecm_quant_price=3.2500,
        prop_hybrid_price=3.2940,
        prop_quant_price=3.2940,
        base_price=3.2950,
        ecm_val_mae=0.050,
        prop_val_mae=0.060,
        persistence_val_mae=0.060,
        ecm_is_cointegrated=True,
        live_scoreboard={
            "total_evaluations": 53,
            "mae_dollars": 0.2956,
            "naive_persistence_mae": 0.2718,
            "model_uplift_mae_pct": -8.73,
            "directional_hit_rate_pct": 0.0,
        },
    )
    assert m_hit["live_ecm_suppressed"] is True
    assert m_hit["ecm_weight"] == 0.0
    assert h_hit == pytest.approx(3.2940, abs=1e-4)

    # Healthy region positive control (Houston_TX): full ECM preserved untouched
    h_ok, q_ok, m_ok = apply_regional_ecm_validation_gating(
        ecm_hybrid_price=2.8950,
        ecm_quant_price=2.8970,
        prop_hybrid_price=2.9300,
        prop_quant_price=2.9310,
        base_price=2.9330,
        ecm_val_mae=0.035,
        prop_val_mae=0.055,
        persistence_val_mae=0.060,
        ecm_is_cointegrated=True,
        live_scoreboard={
            "total_evaluations": 53,
            "mae_dollars": 0.0396,
            "naive_persistence_mae": 0.0561,
            "model_uplift_mae_pct": 29.44,
            "directional_hit_rate_pct": 85.85,
        },
    )
    assert m_ok["ecm_validation_gated"] is False
    assert m_ok["live_ecm_suppressed"] is False
    assert m_ok["ecm_weight"] == 1.0
    assert h_ok == pytest.approx(2.8950, abs=1e-4)
    assert q_ok == pytest.approx(2.8970, abs=1e-4)


def test_apply_live_skill_guardrail_adaptive_persistence_alpha():
    """
    Issue #900: When `adaptive_persistence_alpha=True`, severe live degradation
    (-185% Cincinnati OH or 0% hit rate Newark DE) scales persistence blending alpha
    smoothly up to 0.90 symmetrically for hybrid and quant, while preserving exact
    legacy 0.50 behavior when `adaptive_persistence_alpha=False`.
    """
    severe_sb = {
        "total_evaluations": 53,
        "mae_dollars": 0.1572,
        "quant_baseline_mae": 0.1572,
        "naive_persistence_mae": 0.0552,
        "model_uplift_mae_pct": -184.78,
        "directional_hit_rate_pct": 5.66,
    }

    # Legacy default (adaptive_persistence_alpha=False) keeps exact 0.50 blend
    p_leg, m_leg = apply_live_skill_guardrail(
        raw_hybrid_price=2.9340,
        raw_quant_price=2.9340,
        current_base_price=2.7340,
        live_scoreboard=severe_sb,
        adaptive_persistence_alpha=False,
    )
    assert m_leg["effective_guardrail_alpha"] == pytest.approx(0.50, abs=1e-4)
    assert p_leg == pytest.approx(2.8340, abs=1e-4)

    # Adaptive mode scales to 0.90 under severe degradation -> 90% shrinkage toward base
    p_adp, m_adp = apply_live_skill_guardrail(
        raw_hybrid_price=2.9340,
        raw_quant_price=2.9340,
        current_base_price=2.7340,
        live_scoreboard=severe_sb,
        adaptive_persistence_alpha=True,
    )
    assert m_adp["persistence_blended"] is True
    assert m_adp["effective_guardrail_alpha"] == pytest.approx(0.90, abs=1e-4)
    assert p_adp == pytest.approx(2.7540, abs=1e-4)
    assert m_adp["gated_quant_price"] == pytest.approx(2.7540, abs=1e-4)


def test_runner_honolulu_additive_pass_through_and_ca_sales_tax_scaling():
    """
    Issue #900: Verify Stage-2 fallback wholesale pass-through uses 1:1 additive dollar
    pass-through (`live_pump_price + delta_rbob`) rather than multiplicative scaling
    (`live_pump_price * (1 + delta_rbob / rbob)`), preventing 2.3x tax/margin amplification
    in high-price hubs like Honolulu_HI ($5.50 vs $2.36 RBOB) while retaining 3.25% sales
    tax scaling on wholesale deltas for California hubs.
    """
    dates = pd.bdate_range("2025-01-01", periods=100)
    rbob = np.full(100, 2.36)
    # Constant retail -> ECM fitting intentionally rejected so fallback pass-through path runs directly
    hi_ret = np.full(100, 5.50)
    market_hi = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": rbob,
        "honolulu_retail_gasoline": hi_ret,
    })
    test_df = market_hi.tail(20).reset_index(drop=True)
    dummy_model = MagicMock()
    dummy_model.predict.return_value = np.array([2.35])  # -$0.01/gal wholesale drop

    multi_h = {}
    for h in (1, 2, 3, 4, 5):
        multi_h[h] = {
            "splits": {
                "test_df": test_df,
                "X_test_hybrid": pd.DataFrame({"f1": np.ones(len(test_df))}),
                "X_test_quant": pd.DataFrame({"f1": np.ones(len(test_df))}),
                "X_live_hybrid": pd.DataFrame({"f1": [1.0]}),
                "X_live_quant": pd.DataFrame({"f1": [1.0]}),
                "live_current_price": 2.36,
            },
            "model_hybrid": dummy_model,
            "model_quant": dummy_model,
            "predictions_hybrid": pd.Series(np.full(len(test_df), 2.35)),
            "predictions_quant": pd.Series(np.full(len(test_df), 2.35)),
            "live_pred_price": 2.35,  # delta_rbob = -$0.0100/gal
            "live_pred_quant_price": 2.35,
            "validation_model_weight": 1.0,
        }

    logged_hi = []
    with patch("src.locations.honolulu.regional.fetch_honolulu_market_data", return_value=market_hi), \
         patch("src.locations.honolulu.regional.get_honolulu_regional_events", return_value=[]), \
         patch("src.locations.runner.train_multi_horizon_models", return_value=multi_h), \
         patch("src.locations.runner.backfill_new_region_history"), \
         patch("src.locations.runner.log_predictions", side_effect=lambda df_in, **kw: logged_hi.append(df_in.iloc[0].to_dict())), \
         patch("src.locations.runner.backfill_actual_prices_and_evaluate"), \
         patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0), \
         patch("src.prediction_logger.read_prediction_history", return_value=pd.DataFrame()):
        run_regional_pipeline("honolulu_hi", live_pump_price=5.50)

    assert len(logged_hi) == 5
    # Exact 1:1 additive dollar pass-through: $5.50 - $0.01 = $5.49 (NOT $5.50 * (2.35/2.36) = $5.4767!)
    assert float(logged_hi[-1]["predicted_5d_price"]) == pytest.approx(5.4900, abs=1e-4)

    # California check (Los_Angeles_CA): -$0.10 wholesale delta * 1.0325 sales tax = -$0.10325
    la_ret = np.full(100, 5.25)
    market_la = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": rbob,
        "los_angeles_retail_gasoline": la_ret,
    })
    test_la = market_la.tail(20).reset_index(drop=True)
    multi_h_la = {
        h: {
            **multi_h[h],
            "splits": {**multi_h[h]["splits"], "test_df": test_la},
            "live_pred_price": 2.26,  # -$0.10 wholesale drop
            "live_pred_quant_price": 2.26,
        }
        for h in (1, 2, 3, 4, 5)
    }
    logged_la = []
    with patch("src.locations.los_angeles.regional.fetch_los_angeles_market_data", return_value=market_la), \
         patch("src.locations.los_angeles.regional.get_los_angeles_regional_events", return_value=[]), \
         patch("src.locations.runner.train_multi_horizon_models", return_value=multi_h_la), \
         patch("src.locations.runner.backfill_new_region_history"), \
         patch("src.locations.runner.log_predictions", side_effect=lambda df_in, **kw: logged_la.append(df_in.iloc[0].to_dict())), \
         patch("src.locations.runner.backfill_actual_prices_and_evaluate"), \
         patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0), \
         patch("src.prediction_logger.read_prediction_history", return_value=pd.DataFrame()):
        run_regional_pipeline("los_angeles_ca", live_pump_price=5.25)

    assert len(logged_la) == 5
    # Exact CA additive + 3.25% sales tax pass-through: $5.25 - $0.10325 = $5.1468 (NOT $5.25 * 2.26/2.36 = $5.0275!)
    assert float(logged_la[-1]["predicted_5d_price"]) == pytest.approx(5.1468, abs=1e-4)


def test_runner_cincinnati_horizon5_live_degradation_suppresses_ecm_cliff():
    """
    Issue #900: End-to-end reproduction of Cincinnati_OH Dec 14-18 failure mode where
    weekly step-function alignment allowed h=5 ECM to bypass 30d gating and emit a +$0.1266
    cliff jump while the live 14d scoreboard showed severe negative uplift (-185%).
    With closed-loop live ECM suppression + adaptive guardrail, h=5 must stay tightly
    anchored to wholesale pass-through / persistence.
    """
    rng = np.random.default_rng(900)
    n = 260
    dates = pd.bdate_range("2025-11-03", periods=n)
    rbob = np.clip(2.50 + np.cumsum(rng.normal(0, 0.02, n)), 2.10, 3.10)

    # Cointegrated Ohio series that drops sharply into a trough at the end (z_last << 0)
    oh_ret = np.zeros(n)
    oh_ret[0] = rbob[0] + 1.00
    for t in range(1, n):
        z = oh_ret[t - 1] - (rbob[t - 1] + 1.00)
        oh_ret[t] = (
            oh_ret[t - 1]
            - 0.08 * max(0.0, z)
            - 0.22 * min(0.0, z)
            + 0.35 * (rbob[t] - rbob[t - 1])
            + rng.normal(0, 0.01)
        )
    # Sharp recent trough below equilibrium (z_last ~ -0.55)
    oh_ret[-12:] -= np.linspace(0.0, 0.55, 12)
    ky_ret = oh_ret + 0.12

    market_df = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": rbob,
        "cincinnati_oh_retail_gasoline": oh_ret,
        "cincinnati_ky_retail_gasoline": ky_ret,
    })
    test_df = market_df.tail(52).reset_index(drop=True)
    dummy_model = MagicMock()
    dummy_model.predict.return_value = np.array([float(rbob[-1])])

    multi_h = {
        h: {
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
            "predictions_hybrid": pd.Series(test_df["gasoline_rbob"].values),
            "predictions_quant": pd.Series(test_df["gasoline_rbob"].values),
            "live_pred_price": float(rbob[-1]),
            "live_pred_quant_price": float(rbob[-1]),
            "validation_model_weight": 1.0,
        }
        for h in (1, 2, 3, 4, 5)
    }

    degraded_sb = {
        "total_evaluations": 53,
        "mae_dollars": 0.1572,
        "quant_baseline_mae": 0.1572,
        "naive_persistence_mae": 0.0552,
        "model_uplift_mae_pct": -184.78,
        "directional_hit_rate_pct": 5.66,
    }
    healthy_ky_sb = {
        "total_evaluations": 53,
        "mae_dollars": 0.0735,
        "quant_baseline_mae": 0.0741,
        "naive_persistence_mae": 0.0996,
        "model_uplift_mae_pct": 26.15,
        "directional_hit_rate_pct": 88.68,
    }

    def fake_scoreboard(**kwargs):
        return degraded_sb if kwargs.get("region") == "Cincinnati_OH" else healthy_ky_sb

    logged_oh = []
    with patch("src.locations.cincinnati.regional.fetch_cincinnati_market_data", return_value=market_df), \
         patch("src.locations.cincinnati.regional.get_cincinnati_regional_events", return_value=[]), \
         patch("src.locations.runner.train_multi_horizon_models", return_value=multi_h), \
         patch("src.locations.runner.backfill_new_region_history"), \
         patch("src.locations.runner.log_predictions", side_effect=lambda df_in, region, **kw: logged_oh.append(df_in.iloc[0].to_dict()) if region == "Cincinnati_OH" else None), \
         patch("src.locations.runner.backfill_actual_prices_and_evaluate"), \
         patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0), \
         patch("src.prediction_logger.read_prediction_history", return_value=pd.DataFrame({"dummy": [1]})), \
         patch("src.prediction_logger.compute_rolling_scoreboard_metrics", side_effect=fake_scoreboard), \
         patch("src.locations.runner.fetch_live_metro_retail_price", return_value={"price": float(ky_ret[-1])}):
        run_regional_pipeline("cincinnati_oh", live_pump_price=float(oh_ret[-1]))

    assert len(logged_oh) == 5
    base_oh = float(oh_ret[-1])
    for row in logged_oh:
        delta = float(row["predicted_5d_price"]) - base_oh
        assert abs(delta) <= 0.005, f"Expected suppressed h={row['forecast_horizon_days']} ECM jump, got delta={delta:+.4f}"


def test_regional_ecm_gate_handles_zero_error_persistence_and_passthrough_benchmarks():
    """
    Finding #4 (P2): Zero-error persistence (`0.0`) or pass-through (`0.0`) benchmarks
    must NOT be discarded by `val > 0` filters, while `None`, `NaN`, and negative values
    remain safely ignored.
    """
    # 1. persistence_val_mae == 0.0 with positive ECM & pass-through error -> ecm_weight=0.0, retail_model_weight=0.15
    h1, q1, m1 = apply_regional_ecm_validation_gating(
        ecm_hybrid_price=3.30,
        ecm_quant_price=3.29,
        prop_hybrid_price=3.25,
        prop_quant_price=3.24,
        base_price=3.20,
        ecm_val_mae=0.03,
        prop_val_mae=0.02,
        persistence_val_mae=0.0,
        ecm_is_cointegrated=True,
    )
    assert m1["ecm_validation_gated"] is True
    assert m1["ecm_weight"] == 0.0
    assert m1["retail_model_weight"] == pytest.approx(0.15, abs=1e-4)
    assert h1 == pytest.approx(3.20 + 0.15 * (3.25 - 3.20), abs=1e-4)
    assert q1 == pytest.approx(3.20 + 0.15 * (3.24 - 3.20), abs=1e-4)

    # 2. persistence_val_mae == 0.0 AND ecm_val_mae == 0.0 AND prop_val_mae == 0.0 -> zero penalty
    h2, q2, m2 = apply_regional_ecm_validation_gating(
        ecm_hybrid_price=3.20,
        ecm_quant_price=3.20,
        prop_hybrid_price=3.20,
        prop_quant_price=3.20,
        base_price=3.20,
        ecm_val_mae=0.0,
        prop_val_mae=0.0,
        persistence_val_mae=0.0,
        ecm_is_cointegrated=True,
    )
    assert m2["ecm_validation_gated"] is False
    assert m2["ecm_weight"] == 1.0
    assert m2["retail_model_weight"] == 1.0
    assert h2 == pytest.approx(3.20, abs=1e-4)
    assert q2 == pytest.approx(3.20, abs=1e-4)

    # 3. prop_val_mae == 0.0 while persistence_val_mae == 0.05 and ecm_val_mae == 0.02 -> picks prop (ecm_w=0, model_w=1)
    h3, q3, m3 = apply_regional_ecm_validation_gating(
        ecm_hybrid_price=3.30,
        ecm_quant_price=3.28,
        prop_hybrid_price=3.25,
        prop_quant_price=3.24,
        base_price=3.20,
        ecm_val_mae=0.02,
        prop_val_mae=0.0,
        persistence_val_mae=0.05,
        ecm_is_cointegrated=True,
    )
    assert m3["ecm_validation_gated"] is True
    assert m3["ecm_weight"] == 0.0
    assert m3["retail_model_weight"] == 1.0
    assert h3 == pytest.approx(3.25, abs=1e-4)
    assert q3 == pytest.approx(3.24, abs=1e-4)

    # 4. NaN / negative / None values safely ignored
    h4, q4, m4 = apply_regional_ecm_validation_gating(
        ecm_hybrid_price=3.30,
        ecm_quant_price=3.28,
        prop_hybrid_price=3.25,
        prop_quant_price=3.24,
        base_price=3.20,
        ecm_val_mae=float("nan"),
        prop_val_mae=-0.01,
        persistence_val_mae=None,
        ecm_is_cointegrated=True,
    )
    assert m4["ecm_validation_gated"] is False
    assert m4["ecm_weight"] == 1.0
    assert m4["retail_model_weight"] == 1.0
    assert h4 == pytest.approx(3.30, abs=1e-4)
    assert q4 == pytest.approx(3.28, abs=1e-4)


def test_select_active_scoreboard_prefers_adequately_sampled_exact_horizon():
    """
    Finding #5 (P2): `_select_active_scoreboard` must prefer the exact-horizon scoreboard
    whenever `total_evaluations >= min_evals`, falling back to pooled ONLY when exact-horizon
    coverage is missing or sparse.
    """
    healthy_1d = {"total_evaluations": 18, "model_uplift_mae_pct": +12.5, "directional_hit_rate_pct": 72.0}
    degraded_5d = {"total_evaluations": 18, "model_uplift_mae_pct": -65.0, "directional_hit_rate_pct": 22.0}
    degraded_pooled = {"total_evaluations": 90, "model_uplift_mae_pct": -35.0, "directional_hit_rate_pct": 30.0}
    healthy_pooled = {"total_evaluations": 90, "model_uplift_mae_pct": +18.0, "directional_hit_rate_pct": 75.0}
    sparse_1d = {"total_evaluations": 6, "model_uplift_mae_pct": +20.0, "directional_hit_rate_pct": 80.0}

    # 1. Healthy adequately-sampled 1D + degraded pooled -> selects 1D (no pooled override!)
    assert _select_active_scoreboard(degraded_pooled, healthy_1d, min_evals=10) is healthy_1d

    # 2. Degraded adequately-sampled 5D + healthy pooled -> selects 5D (applies gating!)
    assert _select_active_scoreboard(healthy_pooled, degraded_5d, min_evals=10) is degraded_5d

    # 3. Sparse exact-horizon (< min_evals) or None + degraded pooled -> falls back to pooled
    assert _select_active_scoreboard(degraded_pooled, sparse_1d, min_evals=10) is degraded_pooled
    assert _select_active_scoreboard(degraded_pooled, None, min_evals=10) is degraded_pooled


def test_runner_distinct_per_horizon_scoreboards_preserve_healthy_1d_and_gate_degraded_5d():
    """
    Finding #5 (P2) end-to-end: With a healthy adequately-sampled 1D scoreboard (+25%),
    a severely degraded 5D scoreboard (-150%), and a degraded pooled scoreboard (-45%),
    `run_regional_pipeline` must preserve the healthy 1D wholesale pass-through forecast
    without pooled shrinkage while suppressing the degraded 5D forecast.
    """
    dates = pd.bdate_range("2025-06-01", periods=100)
    rbob = np.full(100, 2.40)
    # Constant retail -> ECM rejected so pass-through delta is cleanly observable
    ret = np.full(100, 3.30)
    market_df = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": rbob,
        "newark_retail_gasoline": ret,
    })
    test_df = market_df.tail(20).reset_index(drop=True)
    dummy_model = MagicMock()
    dummy_model.predict.return_value = np.array([2.50])  # +$0.10/gal wholesale delta

    multi_h = {
        h: {
            "splits": {
                "test_df": test_df,
                "X_test_hybrid": pd.DataFrame({"f1": np.ones(len(test_df))}),
                "X_test_quant": pd.DataFrame({"f1": np.ones(len(test_df))}),
                "X_live_hybrid": pd.DataFrame({"f1": [1.0]}),
                "X_live_quant": pd.DataFrame({"f1": [1.0]}),
                "live_current_price": 2.40,
            },
            "model_hybrid": dummy_model,
            "model_quant": dummy_model,
            "predictions_hybrid": pd.Series(np.full(len(test_df), 2.50)),
            "predictions_quant": pd.Series(np.full(len(test_df), 2.50)),
            "live_pred_price": 2.50,
            "live_pred_quant_price": 2.50,
            "validation_model_weight": 1.0,
        }
        for h in (1, 2, 3, 4, 5)
    }

    healthy_1d_sb = {
        "total_evaluations": 20,
        "mae_dollars": 0.030,
        "quant_baseline_mae": 0.030,
        "naive_persistence_mae": 0.040,
        "model_uplift_mae_pct": 25.0,
        "directional_hit_rate_pct": 80.0,
    }
    degraded_5d_sb = {
        "total_evaluations": 20,
        "mae_dollars": 0.250,
        "quant_baseline_mae": 0.250,
        "naive_persistence_mae": 0.100,
        "model_uplift_mae_pct": -150.0,
        "directional_hit_rate_pct": 5.0,
    }
    degraded_pooled_sb = {
        "total_evaluations": 100,
        "mae_dollars": 0.145,
        "quant_baseline_mae": 0.145,
        "naive_persistence_mae": 0.100,
        "model_uplift_mae_pct": -45.0,
        "directional_hit_rate_pct": 20.0,
    }

    def fake_sb(**kwargs):
        h_arg = kwargs.get("horizon_days")
        if h_arg == 1:
            return healthy_1d_sb
        if h_arg == 5:
            return degraded_5d_sb
        if h_arg is None:
            return degraded_pooled_sb
        return {"total_evaluations": 2, "model_uplift_mae_pct": 0.0}

    logged = {}
    with patch("src.locations.newark.regional.fetch_newark_market_data", return_value=market_df), \
         patch("src.locations.newark.regional.get_newark_regional_events", return_value=[]), \
         patch("src.locations.runner.train_multi_horizon_models", return_value=multi_h), \
         patch("src.locations.runner.backfill_new_region_history"), \
         patch("src.locations.runner.log_predictions", side_effect=lambda df_in, **kw: logged.__setitem__(int(df_in.iloc[0]["forecast_horizon_days"]), float(df_in.iloc[0]["predicted_5d_price"]))), \
         patch("src.locations.runner.backfill_actual_prices_and_evaluate"), \
         patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0), \
         patch("src.prediction_logger.read_prediction_history", return_value=pd.DataFrame({"dummy": [1]})), \
         patch("src.prediction_logger.compute_rolling_scoreboard_metrics", side_effect=fake_sb):
        run_regional_pipeline("newark_de", live_pump_price=3.30)

    # Healthy 1D preserves full +$0.10 wholesale pass-through ($3.40) without pooled shrinkage
    assert logged[1] == pytest.approx(3.4000, abs=1e-4)
    # Degraded 5D is heavily shrunk (90% persistence shrinkage -> $3.30 + 0.10 * 0.10 = $3.31)
    assert logged[5] == pytest.approx(3.3100, abs=1e-4)


def test_causal_stage1_gating_no_future_leakage_and_symmetric_ecm_passthrough_inputs():
    """
    Finding #1 (P1):
    1. Late test-period wholesale shocks CANNOT retroactively alter earlier origins' causal
       Stage-1 gated wholesale predictions or weights.
    2. `_evaluate_historical_ecm_and_oos_maes` feeds the EXACT SAME causally Stage-1-gated
       wholesale deltas to BOTH `eval_ecm_model` and direct pass-through.
    """
    n = 50
    h = 5
    rbob = np.full(n, 2.50, dtype=float)
    raw_h = np.full(n, 2.60, dtype=float)  # +$0.10/gal forecast
    raw_q = np.full(n, 2.60, dtype=float)

    # Clean actuals: all origins match predictions accurately (model err=0.01 vs persistence err=0.09).
    # Shocked actuals: starting at origin 15, wholesale stays completely flat at 2.50 (persistence err=0.00,
    # model err=0.10), so once shocked origins mature (i >= 15 + h = 20) causal model_weight MUST shrink (< 1.0).
    y_clean = np.full(n, 2.59, dtype=float)
    y_shocked = y_clean.copy()
    y_shocked[15:] = 2.50

    gh_clean, gq_clean, ew_clean, mw_clean = compute_causal_stage1_gated_wholesale_predictions(
        raw_h, raw_q, rbob, horizon_days=h, actual_wholesale_targets=y_clean
    )
    gh_shock, gq_shock, ew_shock, mw_shock = compute_causal_stage1_gated_wholesale_predictions(
        raw_h, raw_q, rbob, horizon_days=h, actual_wholesale_targets=y_shocked
    )

    # Strict causality: every origin i < 15 + h (before shocked origin 15 matures at 15+h=20)
    # MUST be bit-for-bit identical between clean and late-shocked runs!
    np.testing.assert_allclose(gh_clean[:20], gh_shock[:20], rtol=0.0, atol=0.0)
    np.testing.assert_allclose(gq_clean[:20], gq_shock[:20], rtol=0.0, atol=0.0)
    np.testing.assert_allclose(mw_clean[:20], mw_shock[:20], rtol=0.0, atol=0.0)
    # After late shocked origins mature, causal model_weight MUST shrink (< 1.0)
    assert mw_shock[-1] < 1.0
    assert gh_shock[-1] < gh_clean[-1]

    # Verify _evaluate_historical_ecm_and_oos_maes feeds IDENTICAL causal Stage-1-gated deltas to ECM & pass-through
    rng = np.random.default_rng(123)
    dates = pd.bdate_range("2025-01-01", periods=150)
    whl_full = 2.40 + np.cumsum(rng.normal(0, 0.02, 150))
    ret_full = whl_full + 0.90 + 0.05 * np.sin(np.linspace(0, 6 * np.pi, 150))
    mkt = pd.DataFrame({"date": dates, "gasoline_rbob": whl_full, "newark_retail_gasoline": ret_full})
    cutoff = dates[100]
    eval_ecm = _fit_train_only_ecm(mkt["date"], mkt["newark_retail_gasoline"], mkt["gasoline_rbob"], cutoff)
    assert eval_ecm is not None and eval_ecm.is_fitted

    oos_info = _resolve_genuine_oos_retail_series(
        "Newark_DE", mkt["date"], mkt["newark_retail_gasoline"], "newark_retail_gasoline", mkt
    )
    test_sub = mkt.iloc[100:].reset_index(drop=True)
    causal_deltas_h = gh_shock - rbob  # shrunk on late rows, unshrunk on early rows
    causal_deltas_q = gq_shock - rbob

    received_ecm_deltas = []
    orig_fh = eval_ecm.forecast_horizon

    def spy_fh(*args, **kwargs):
        received_ecm_deltas.append(float(kwargs["future_wholesale_deltas"][0]))
        return orig_fh(*args, **kwargs)

    with patch.object(eval_ecm, "forecast_horizon", side_effect=spy_fh):
        _evaluate_historical_ecm_and_oos_maes(
            region_key="Newark_DE",
            horizon_days=h,
            h_test_dates=test_sub["date"],
            rbob_hist=test_sub["gasoline_rbob"],
            whl_delta_hybrid_hist=causal_deltas_h,
            whl_delta_quant_hist=causal_deltas_q,
            hist_base=test_sub["newark_retail_gasoline"],
            ca_mult=1.0,
            is_ca=False,
            oos_retail_info=oos_info,
            eval_ecm_model=eval_ecm,
            full_ecm_model=eval_ecm,
        )

    # forecast_horizon is called twice per row (hybrid, quant) with exact causal Stage-1-gated deltas
    assert len(received_ecm_deltas) == 2 * len(test_sub)
    hybrid_deltas_passed = np.array(received_ecm_deltas[0::2])
    quant_deltas_passed = np.array(received_ecm_deltas[1::2])
    np.testing.assert_allclose(hybrid_deltas_passed, causal_deltas_h, rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(quant_deltas_passed, causal_deltas_q, rtol=1e-12, atol=1e-12)


def test_oos_retail_validation_masks_proxy_static_and_non_observed_targets():
    """
    Finding #2 (P1):
    1. `_compute_oos_retail_validation_maes` masks out `NaN` / non-observed targets and leaves
       windows with insufficient genuine observations as `None`.
    2. Weekly genuine EIA observations spanning 60+ calendar days populate full & 30d calendar
       windows (>=4 obs in 30d), while honestly leaving the 10d calendar window as `None`
       (instead of slicing 10 weekly rows across 70 days).
    3. Static fallback (`FALLBACK_RETAIL_PRICES`) and isolated-basis PADD fallback
       (`Honolulu_HI -> GASREGW5XCA`) via `get_regional_retail_history` are rejected so OOS
       retail validation never scores proxy/filled plateaus as realized outcomes.
    """
    # 1. Missing genuine targets -> all windows None
    dates_daily = pd.bdate_range("2026-06-01", periods=60)
    base_s = pd.Series(np.full(60, 3.40))
    ecm_s = pd.Series(np.full(60, 3.45))
    prop_s = pd.Series(np.full(60, 3.42))
    sparse_targets = pd.Series([np.nan] * 57 + [3.41, 3.42, 3.43])  # only 3 observed (<5)
    maes_sparse = _compute_oos_retail_validation_maes(
        base_s, ecm_s, prop_s, horizon_days=5, target_s=sparse_targets, target_dates=dates_daily
    )
    assert all(v is None for v in maes_sparse.values())

    # 2. Genuine weekly Monday observations only (every 5th business day -> 12 Mondays over ~84 calendar days)
    weekly_targets = pd.Series(np.nan, index=range(60), dtype=float)
    for i in range(0, 60, 5):
        weekly_targets.iloc[i] = 3.40 + 0.02 * ((i // 5) % 3)
    maes_weekly = _compute_oos_retail_validation_maes(
        base_s, ecm_s, prop_s, horizon_days=5, target_s=weekly_targets, target_dates=dates_daily
    )
    assert maes_weekly["ecm_val_mae"] is not None
    assert maes_weekly["ecm_recent_val_mae"] is not None  # >=4 Mondays in trailing 30 calendar days
    # 10 calendar days has only 1-2 Mondays (<5) -> MUST remain None (never stretches 10 rows across 70d!)
    assert maes_weekly["ecm_short_recent_val_mae"] is None
    assert maes_weekly["persistence_short_recent_val_mae"] is None

    # 3. Static fallback via get_regional_retail_history -> rejected (has_genuine_observations=False)
    empty_feed = MagicMock()
    empty_feed.fetch_series_history.return_value = {}
    static_series = get_regional_retail_history("Newark_DE", dates_daily, live_price=3.30, feed=empty_feed)
    mkt_static = pd.DataFrame({
        "date": dates_daily,
        "gasoline_rbob": np.full(len(dates_daily), 2.40),
        "newark_retail_gasoline": static_series.values,
    })
    oos_static = _resolve_genuine_oos_retail_series(
        "Newark_DE", mkt_static["date"], mkt_static["newark_retail_gasoline"], "newark_retail_gasoline", mkt_static
    )
    assert oos_static["has_genuine_observations"] is False
    assert oos_static["observed_target_by_date"].isna().all()

    # 4. Isolated-basis PADD fallback (Honolulu_HI primary GASREGWHI empty -> falls back to GASREGW5XCA) -> rejected!
    padd_feed = MagicMock()
    padd_feed.fetch_series_history.side_effect = lambda sid: (
        {} if sid == "GASREGWHI" else {d.strftime("%Y-%m-%d"): round(3.90 + 0.03 * (i % 4), 3) for i, d in enumerate(dates_daily[::5])}
    )
    hnl_padd_series = get_regional_retail_history("Honolulu_HI", dates_daily, live_price=5.45, feed=padd_feed)
    mkt_hnl = pd.DataFrame({
        "date": dates_daily,
        "gasoline_rbob": np.full(len(dates_daily), 2.40),
        "honolulu_hi_retail_gasoline": hnl_padd_series.values,
    })
    with patch("src.lookup_cache.global_cache.get", return_value=None):
        oos_hnl = _resolve_genuine_oos_retail_series(
            "Honolulu_HI", mkt_hnl["date"], mkt_hnl["honolulu_hi_retail_gasoline"], "honolulu_hi_retail_gasoline", mkt_hnl
        )
    assert oos_hnl["has_genuine_observations"] is False
    assert oos_hnl["observed_target_by_date"].isna().all()

    # 5. Genuine weekly EIA series (Cincinnati_OH) with pre-history prefix & live_price offset:
    #    - Pre-history prefix is NaN (zero bfill leakage!)
    #    - Tue-Fri forward-filled plateaus are NaN in observed_target_by_date (zero flat-plateau scoring!)
    #    - Unshifted genuine EIA values preserved (zero future live_price offset leakage!)
    mon_dates = [d for d in dates_daily[10:] if d.weekday() == 0]  # starts AFTER first 10 business days
    genuine_eia_dict = {d.strftime("%Y-%m-%d"): round(2.90 + 0.04 * (i % 5), 3) for i, d in enumerate(mon_dates)}
    cin_feed = MagicMock()
    cin_feed.fetch_series_history.side_effect = lambda sid: genuine_eia_dict if sid == "GASREGWOH" else {}
    cin_series = get_regional_retail_history("Cincinnati_OH", dates_daily, live_price=3.80, feed=cin_feed)
    mkt_cin = pd.DataFrame({
        "date": dates_daily,
        "gasoline_rbob": np.full(len(dates_daily), 2.40),
        "cincinnati_oh_retail_gasoline": cin_series.values,
    })
    oos_cin = _resolve_genuine_oos_retail_series(
        "Cincinnati_OH", mkt_cin["date"], mkt_cin["cincinnati_oh_retail_gasoline"], "cincinnati_oh_retail_gasoline", mkt_cin
    )
    assert oos_cin["has_genuine_observations"] is True
    assert oos_cin["uses_unshifted_eval_space"] is True
    # Pre-history dates (before first Monday observation) MUST be NaN (no bfill!)
    assert oos_cin["causal_base_by_date"].iloc[:10].isna().all()
    # Non-Monday business days MUST be NaN in observed_target_by_date (no ffill plateau scoring!)
    non_mon_targets = oos_cin["observed_target_by_date"][oos_cin["observed_target_by_date"].index.weekday != 0]
    assert non_mon_targets.isna().all()
    # Observed targets MUST equal unshifted genuine EIA prices (NOT shifted by live_price=3.80!)
    first_mon = mon_dates[0]
    assert oos_cin["observed_target_by_date"].loc[first_mon] == pytest.approx(genuine_eia_dict[first_mon.strftime("%Y-%m-%d")], abs=1e-4)
    # Real EIA weekly release lag (Monday 5 PM ET publication -> available starting Tuesday):
    # first_mon MUST still be NaN in causal_base_by_date; first_mon + 1 day MUST carry its value!
    assert pd.isna(oos_cin["causal_base_by_date"].loc[first_mon])
    first_tue = first_mon + pd.Timedelta(days=1)
    assert oos_cin["causal_base_by_date"].loc[first_tue] == pytest.approx(genuine_eia_dict[first_mon.strftime("%Y-%m-%d")], abs=1e-4)


def test_runner_secondary_dual_anchor_uses_causal_stage1_gating_and_symmetric_ecm_inputs():
    """
    Finding #1 (P1) secondary dual-anchor verification:
    In `run_regional_pipeline("cincinnati")`, BOTH primary (`Cincinnati_OH`) and secondary
    (`Cincinnati_KY`) historical ECM evaluations must receive identical causally Stage-1-gated
    wholesale deltas (never leaked scalar `validation_model_weight`, never asymmetric unshrunk ECM deltas).
    """
    from src.locations.runner import run_regional_pipeline

    rng = np.random.default_rng(77)
    n_days = 150
    dates = pd.bdate_range("2025-01-01", periods=n_days)
    rbob = 2.40 + np.cumsum(rng.normal(0, 0.02, n_days))
    oh_ret = rbob + 0.85 + 0.04 * np.sin(np.linspace(0, 8 * np.pi, n_days))
    ky_ret = rbob + 0.72 + 0.04 * np.cos(np.linspace(0, 8 * np.pi, n_days))
    mkt = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": rbob,
        "cincinnati_oh_retail_gasoline": oh_ret,
        "cincinnati_ky_retail_gasoline": ky_ret,
    })
    test_df = mkt.iloc[100:].reset_index(drop=True)
    n_test = len(test_df)

    # Construct raw wholesale forecasts that match first 15 rows then fail badly on flat later actuals
    rbob_t = test_df["gasoline_rbob"].to_numpy(dtype=float)
    raw_preds = rbob_t + 0.12
    y_whl_targets = rbob_t + 0.11
    y_whl_targets[15:] = rbob_t[15:]  # Flat later actuals -> causal Stage-1 shrinks after i >= 15 + h

    expected_gh, expected_gq, _, expected_mw = compute_causal_stage1_gated_wholesale_predictions(
        raw_preds, raw_preds, rbob_t, horizon_days=5, actual_wholesale_targets=y_whl_targets
    )
    assert expected_mw[0] == pytest.approx(1.0)
    assert expected_mw[-1] < 1.0  # Proves causal shrinkage actually varies over time!

    def _make_h_res(h):
        return {
            "splits": {
                "test_df": test_df,
                "X_test_hybrid": pd.DataFrame({"event_overall_price_pressure": np.zeros(n_test), "event_supply_disruption": np.zeros(n_test)}),
                "X_test_quant": pd.DataFrame({"f": np.zeros(n_test)}),
                "X_live_hybrid": pd.DataFrame({"event_overall_price_pressure": [0.0], "event_supply_disruption": [0.0]}),
                "X_live_quant": pd.DataFrame({"f": [0.0]}),
                "live_current_price": float(rbob[-1]),
            },
            "predictions_hybrid": raw_preds.copy(),
            "predictions_quant": raw_preds.copy(),
            "y_test": y_whl_targets.copy(),
            "live_pred_price": float(rbob[-1] + 0.02),
            "live_pred_quant_price": float(rbob[-1] + 0.02),
            "validation_model_weight": 0.15,  # Deliberately extreme leaked scalar that MUST NOT be applied uniformly!
            "model_hybrid": MagicMock(predict=MagicMock(return_value=np.array([float(rbob[-1] + 0.02)]))),
            "model_quant": MagicMock(predict=MagicMock(return_value=np.array([float(rbob[-1] + 0.02)]))),
        }

    captured_calls = []
    from src.locations import runner as runner_mod
    orig_eval = runner_mod._evaluate_historical_ecm_and_oos_maes

    def spy_eval(*args, **kwargs):
        captured_calls.append({
            "region_key": kwargs["region_key"],
            "horizon_days": kwargs["horizon_days"],
            "whl_delta_hybrid_hist": np.array(kwargs["whl_delta_hybrid_hist"], dtype=float),
            "whl_delta_quant_hist": np.array(kwargs["whl_delta_quant_hist"], dtype=float),
        })
        return orig_eval(*args, **kwargs)

    with patch("src.locations.cincinnati.regional.fetch_cincinnati_market_data", return_value=mkt), \
         patch("src.locations.cincinnati.regional.get_cincinnati_regional_events", return_value=[]), \
         patch("src.locations.runner.fetch_live_metro_retail_price", return_value={"price": 3.25}), \
         patch("src.metro_nowcast.nowcast_metro_price", return_value={"filtered_nowcast": 3.25, "nowcast_std_err": 0.01}), \
         patch("src.locations.runner.train_multi_horizon_models", return_value={h: _make_h_res(h) for h in [1, 2, 3, 4, 5]}), \
         patch("src.locations.runner._evaluate_historical_ecm_and_oos_maes", side_effect=spy_eval), \
         patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0), \
         patch("src.prediction_logger.read_prediction_history", return_value=pd.DataFrame()), \
         patch("src.locations.runner.backfill_new_region_history"), \
         patch("src.locations.runner.log_predictions"), \
         patch("src.locations.runner.backfill_actual_prices_and_evaluate"):
        run_regional_pipeline("cincinnati", live_pump_price=3.25, use_llm_api=False)

    h5_oh = [c for c in captured_calls if c["region_key"] == "Cincinnati_OH" and c["horizon_days"] == 5]
    h5_ky = [c for c in captured_calls if c["region_key"] == "Cincinnati_KY" and c["horizon_days"] == 5]
    assert len(h5_oh) == 1 and len(h5_ky) == 1
    expected_delta = expected_gh - rbob_t
    # Both primary (Cincinnati_OH) and secondary (Cincinnati_KY) receive exact causal Stage-1 deltas
    np.testing.assert_allclose(h5_oh[0]["whl_delta_hybrid_hist"], expected_delta, rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(h5_ky[0]["whl_delta_hybrid_hist"], expected_delta, rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(h5_ky[0]["whl_delta_quant_hist"], expected_gq - rbob_t, rtol=1e-12, atol=1e-12)
    # Early origin delta is NOT retroactively shrunk by leaked scalar validation_model_weight=0.15!
    assert h5_ky[0]["whl_delta_hybrid_hist"][0] == pytest.approx(0.12, abs=1e-6)
    assert h5_ky[0]["whl_delta_hybrid_hist"][-1] < 0.12
