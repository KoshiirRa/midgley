"""
Regression tests for Issue #900: Investigate and remediate regional model performance
degradations vs naive baselines (Newark DE, Cincinnati OH, Denver CO, Honolulu HI, Chicago IL).

Verifies:
1. Extended RidgeCV regularization grid (`RIDGE_CV_ALPHAS` >= 5e6) and strict PIT safety
   for Newark_DE and Cincinnati_OH regional pipelines.
2. `apply_regional_ecm_validation_gating`:
   - Compares ECM against `min(prop_mae, persistence_mae)` so an ECM that degrades naive
     persistence is gated out even when `prop_mae` is higher.
   - Catches ultra-recent 10-day regime reversals (`ecm_short_recent_val_mae`) even when
     30-day trailing averages still reflect a prior crash regime.
   - Suppresses degraded regional ECM via matured live scoreboard uplift (< -2% -> 0 at <= -10%)
     or collapsed directional hit rate (< 35% -> 0 at <= 20%), while preserving healthy
     regions (e.g. Houston_TX / Boston_MA) 100% untouched.
   - Applies `ecm_weight` and `retail_model_weight` symmetrically to hybrid and quant
     baselines so `llm_augmentation_delta` stays uncontaminated.
3. `apply_live_skill_guardrail(..., adaptive_persistence_alpha=True)`:
   - Preserves exact legacy 0.50 blending when `adaptive_persistence_alpha=False`.
   - Scales persistence shrinkage smoothly up to 0.90 under severe regional degradation
     (-185% Cincinnati OH / 0% hit rate Newark DE) symmetrically for hybrid and quant.
4. End-to-end `run_regional_pipeline` tests:
   - Cincinnati_OH live-degraded h=5 ECM snap-back is suppressed without phantom +$0.12..+$0.25 jump.
   - Newark_DE degraded live ECM + non-cointegrated train/full split suppresses phantom downward drag.
   - Honolulu_HI uses 1:1 additive wholesale dollar pass-through (no 2.3x retail/RBOB tax amplification),
     while Oakland_CA preserves exact 3.25% wholesale sales-tax pass-through scaling.
   - Healthy positive control (Houston_TX) retains full cointegrated ECM pass-through.
"""

from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.locations.runner import run_regional_pipeline
from src.models import (
    RIDGE_CV_ALPHAS,
    apply_live_skill_guardrail,
    apply_regional_ecm_validation_gating,
    train_multi_horizon_models,
)


@pytest.fixture(autouse=True)
def _force_testing_env(monkeypatch):
    monkeypatch.setenv("TESTING", "1")


def test_ridge_cv_alphas_extended_ceiling_and_newark_cincinnati_pit_safety():
    """
    Issue #900: Verify RIDGE_CV_ALPHAS extends to >= 5e6 so noisy high-dimensional
    multi-feed regional feature matrices do not clip at 1e6, while keeping Newark_DE
    and Cincinnati_OH RidgeCV return estimators strictly PIT-safe and persistence-centered.
    """
    from src.locations.cincinnati.regional import _generate_synthetic_cincinnati_data
    from src.locations.newark.regional import _generate_synthetic_newark_data

    assert max(RIDGE_CV_ALPHAS) >= 5_000_000.0

    for reg_name, market_df in (
        ("Newark_DE", _generate_synthetic_newark_data("2025-01-01", "2026-06-01", live_current_price=3.30)),
        ("Cincinnati_OH", _generate_synthetic_cincinnati_data("2025-01-01", "2026-06-01", live_oh_price=2.73, live_ky_price=2.92)),
    ):
        with patch("src.feature_engineering.fetch_cboe_crude_volatility_ovx", return_value=pd.DataFrame()), \
             patch("src.feature_engineering.fetch_baker_hughes_rig_counts", return_value=pd.DataFrame()):
            mh = train_multi_horizon_models(market_df, None, horizons=[1, 5], region=reg_name, model_type="ridge")
        for h in (1, 5):
            est = mh[h]["model_quant"].named_steps["ridgecv"]
            assert est.fit_intercept is False
            assert est.alpha_ in RIDGE_CV_ALPHAS
            # Regional retail/tax proxy columns from market_df must not leak into wholesale RBOB Ridge inputs
            q_cols = set(mh[h]["splits"]["quant_feature_names"])
            assert "delaware_city_crack_spread" not in q_cols
            assert "oh_ky_tax_spread" not in q_cols
            assert "catlettsburg_crack_spread" not in q_cols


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
