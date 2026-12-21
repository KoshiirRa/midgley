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

from src.eia_retail_feed import (
    EIARetailFeed,
    attach_retail_history_column,
    compute_eia_weekly_publication_date,
    get_observed_regional_retail_observations_with_metadata,
    get_regional_retail_history,
)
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
    apply_validation_performance_gating,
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

    # MAE-winning ECM with low noisy directional hit rate (early-window step-function EIA pattern):
    # MUST NOT be suppressed because live MAE uplift is positive (>= -2.0%)
    h_noisy, q_noisy, m_noisy = apply_regional_ecm_validation_gating(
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
            "total_evaluations": 14,
            "mae_dollars": 0.045,
            "naive_persistence_mae": 0.060,
            "model_uplift_mae_pct": 25.0,
            "directional_hit_rate_pct": 21.4,
        },
    )
    assert m_noisy["ecm_validation_gated"] is False
    assert m_noisy["live_ecm_suppressed"] is False
    assert m_noisy["ecm_weight"] == 1.0
    assert h_noisy == pytest.approx(2.8950, abs=1e-4)
    assert q_noisy == pytest.approx(2.8970, abs=1e-4)

    # Mildly MAE-degraded ECM (-3.0%) with collapsed hit rate (15.0%):
    # hit-rate collapse MUST accelerate suppression to ecm_weight == 0.0 (MAE alone would be 0.875)
    h_acc, q_acc, m_acc = apply_regional_ecm_validation_gating(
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
            "total_evaluations": 20,
            "mae_dollars": 0.103,
            "naive_persistence_mae": 0.100,
            "model_uplift_mae_pct": -3.0,
            "directional_hit_rate_pct": 15.0,
        },
    )
    assert m_acc["ecm_validation_gated"] is True
    assert m_acc["live_ecm_suppressed"] is True
    assert m_acc["ecm_weight"] == 0.0
    assert h_acc == pytest.approx(2.9300, abs=1e-4)
    assert q_acc == pytest.approx(2.9310, abs=1e-4)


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
    market_df.attrs["retail_history_provenance"] = {
        "cincinnati_oh_retail_gasoline": {
            "region": "Cincinnati_OH",
            "retail_source": "explicit_test_observed",
            "is_proxy_or_fallback": False,
        },
        "cincinnati_ky_retail_gasoline": {
            "region": "Cincinnati_KY",
            "retail_source": "explicit_test_observed",
            "is_proxy_or_fallback": False,
        },
    }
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
        "Newark_DE",
        mkt["date"],
        mkt["newark_retail_gasoline"],
        "newark_retail_gasoline",
        mkt,
        allow_explicit_observed_series=True,
    )
    test_sub = mkt.iloc[100:].reset_index(drop=True)
    causal_deltas_h = gh_shock - rbob  # shrunk on late rows, unshrunk on early rows
    causal_deltas_q = gq_shock - rbob

    received_ecm_deltas = []
    orig_fh = eval_ecm.forecast_horizon

    def spy_fh(*args, **kwargs):
        received_ecm_deltas.append(float(kwargs["future_wholesale_deltas"][0]))
        return orig_fh(*args, **kwargs)

    with patch.object(eval_ecm, "forecast_horizon", side_effect=spy_fh), \
         patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0):
        hist_pred_out, _, oos_maes_out = _evaluate_historical_ecm_and_oos_maes(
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

    # Independently compute BOTH ECM and additive pass-through OOS MAEs using exact NYMEX trading-day targets
    from src.market_calendar import get_trading_calendar

    cal = get_trading_calendar()
    obs_map = oos_info["observed_target_by_date"]
    expected_ecm_errs = []
    expected_prop_errs = []
    expected_pers_errs = []
    for i_row in range(len(test_sub)):
        orig_dt = pd.Timestamp(test_sub["date"].iloc[i_row]).normalize()
        tgt_dt = pd.Timestamp(cal.add_trading_days(orig_dt, h)).normalize()
        if tgt_dt in obs_map.index and pd.notna(obs_map.loc[tgt_dt]):
            y_t = float(obs_map.loc[tgt_dt])
            b_t = float(test_sub["newark_retail_gasoline"].iloc[i_row])
            expected_ecm_errs.append(abs(float(hist_pred_out.iloc[i_row]) - y_t))
            expected_prop_errs.append(abs((b_t + float(causal_deltas_h[i_row])) - y_t))
            expected_pers_errs.append(abs(b_t - y_t))
    assert len(expected_ecm_errs) >= 5
    assert oos_maes_out["ecm_val_mae"] == pytest.approx(float(np.mean(expected_ecm_errs)), abs=1e-10)
    assert oos_maes_out["prop_val_mae"] == pytest.approx(float(np.mean(expected_prop_errs)), abs=1e-10)
    assert oos_maes_out["persistence_val_mae"] == pytest.approx(float(np.mean(expected_pers_errs)), abs=1e-10)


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
    })
    attach_retail_history_column(mkt_static, "newark_retail_gasoline", static_series)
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
    })
    attach_retail_history_column(mkt_hnl, "honolulu_hi_retail_gasoline", hnl_padd_series, alias_cols=["honolulu_retail_gasoline"])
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
    })
    attach_retail_history_column(mkt_cin, "cincinnati_oh_retail_gasoline", cin_series)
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
    # Post-April 2025 EIA weekly release schedule (regular Monday survey published Tuesday morning):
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


# ---------------------------------------------------------------------------
# Pass 2 Regression Tests (Codex Re-Review P1 #1-#4 & P2 #5-#8)
# ---------------------------------------------------------------------------


def test_p1_1_fail_closed_explicit_provenance_blocks_slices_eviction_synthetic_and_collisions():
    """
    P1 #1 (Fail-Closed Explicit Provenance):
    1. Intact Honolulu isolated-PADD fallback -> 0 targets accepted.
    2. Same fallback with first row dropped (`iloc[1:]`) -> 0 targets accepted.
    3. Same fallback after 64+ subsequent `get_regional_retail_history()` calls -> 0 targets accepted.
    4. Synthetic generators (`_generate_synthetic_honolulu_data`, `_generate_synthetic_newark_data`,
       `_generate_synthetic_cincinnati_data`) -> 0 targets accepted (`missing_provenance_rejected`).
    5. Changing an intermediate weekly observation ($3.44 -> $3.74) in DataFrame B NEVER collides
       with or corrupts DataFrame A's provenance or observed targets.
    """
    from src.locations.cincinnati.regional import _generate_synthetic_cincinnati_data
    from src.locations.honolulu.regional import _generate_synthetic_honolulu_data
    from src.locations.newark.regional import _generate_synthetic_newark_data

    dates = pd.bdate_range("2025-01-06", periods=369)
    padd_dict = {d.strftime("%Y-%m-%d"): round(3.90 + 0.04 * (i % 6), 3) for i, d in enumerate(dates[::5])}
    padd_feed = MagicMock()
    padd_feed.fetch_series_history.side_effect = lambda sid: {} if sid == "GASREGWHI" else padd_dict

    hnl_series = get_regional_retail_history("Honolulu_HI", dates, live_price=5.45, feed=padd_feed)
    mkt_hnl = pd.DataFrame({"date": dates, "gasoline_rbob": np.full(len(dates), 2.40)})
    attach_retail_history_column(mkt_hnl, "honolulu_hi_retail_gasoline", hnl_series)

    # 1. Intact isolated-PADD fallback -> 0 targets accepted
    with patch("src.lookup_cache.global_cache.get", return_value=None):
        oos_intact = _resolve_genuine_oos_retail_series(
            "Honolulu_HI", mkt_hnl["date"], mkt_hnl["honolulu_hi_retail_gasoline"], "honolulu_hi_retail_gasoline", mkt_hnl
        )
        assert oos_intact["has_genuine_observations"] is False
        assert int(oos_intact["observed_target_by_date"].notna().sum()) == 0
        assert oos_intact["source"] == "unavailable_proxy_rejected"

        # 2. Sliced fallback (`iloc[1:]`) -> 0 targets accepted
        mkt_sliced = mkt_hnl.iloc[1:].reset_index(drop=True)
        oos_sliced = _resolve_genuine_oos_retail_series(
            "Honolulu_HI", mkt_sliced["date"], mkt_sliced["honolulu_hi_retail_gasoline"], "honolulu_hi_retail_gasoline", mkt_sliced
        )
        assert oos_sliced["has_genuine_observations"] is False
        assert int(oos_sliced["observed_target_by_date"].notna().sum()) == 0

        # 3. After 70 subsequent `get_regional_retail_history()` calls (exceeding old 64-entry cache) -> 0 targets accepted
        for k in range(70):
            other_feed = MagicMock()
            other_feed.fetch_series_history.return_value = {
                d.strftime("%Y-%m-%d"): round(3.10 + 0.01 * ((i + k) % 7), 3)
                for i, d in enumerate(dates[::5])
            }
            _ = get_regional_retail_history("Tulsa_OK", dates, live_price=3.00 + 0.001 * k, feed=other_feed)

        oos_after_70 = _resolve_genuine_oos_retail_series(
            "Honolulu_HI", mkt_hnl["date"], mkt_hnl["honolulu_hi_retail_gasoline"], "honolulu_hi_retail_gasoline", mkt_hnl
        )
        assert oos_after_70["has_genuine_observations"] is False
        assert int(oos_after_70["observed_target_by_date"].notna().sum()) == 0

    # 4. Synthetic regional generators MUST fail closed with 0 genuine targets accepted
    for reg_key, synth_df, col_name in (
        ("Honolulu_HI", _generate_synthetic_honolulu_data("2025-01-01", "2026-06-01", live_pump_price=5.45), "honolulu_hi_retail_gasoline"),
        ("Newark_DE", _generate_synthetic_newark_data("2025-01-01", "2026-06-01", live_current_price=3.30), "newark_retail_gasoline"),
        ("Cincinnati_OH", _generate_synthetic_cincinnati_data("2025-01-01", "2026-06-01", live_oh_price=2.73, live_ky_price=2.92), "cincinnati_oh_retail_gasoline"),
    ):
        oos_syn = _resolve_genuine_oos_retail_series(
            reg_key, synth_df["date"], synth_df[col_name], col_name, synth_df
        )
        assert oos_syn["has_genuine_observations"] is False
        assert oos_syn["source"] == "missing_provenance_rejected"
        assert int(oos_syn["observed_target_by_date"].notna().sum()) == 0

    # 5. Intermediate-value non-collision: altering an intermediate weekly price ($3.44 -> $3.74) in df_b
    #    with identical first/mid/last points MUST NOT corrupt df_a's provenance or observed targets!
    mon_dts = [d for d in dates[:80] if d.weekday() == 0]
    hist_a = {d.strftime("%Y-%m-%d"): round(3.40 + 0.02 * (i % 4), 3) for i, d in enumerate(mon_dts)}
    hist_a[mon_dts[2].strftime("%Y-%m-%d")] = 3.44
    hist_b = dict(hist_a)
    hist_b[mon_dts[2].strftime("%Y-%m-%d")] = 3.74  # intermediate weekly value changed; first/mid/last identical

    feed_a = MagicMock()
    feed_a.fetch_series_history.side_effect = lambda sid: hist_a if sid == "GASREGWOH" else {}
    feed_b = MagicMock()
    feed_b.fetch_series_history.side_effect = lambda sid: hist_b if sid == "GASREGWOH" else {}

    df_a = pd.DataFrame({"date": dates[:80], "gasoline_rbob": np.full(80, 2.40)})
    attach_retail_history_column(df_a, "cincinnati_oh_retail_gasoline", get_regional_retail_history("Cincinnati_OH", dates[:80], live_price=3.60, feed=feed_a))

    df_b = pd.DataFrame({"date": dates[:80], "gasoline_rbob": np.full(80, 2.40)})
    attach_retail_history_column(df_b, "cincinnati_oh_retail_gasoline", get_regional_retail_history("Cincinnati_OH", dates[:80], live_price=3.60, feed=feed_b))

    oos_a = _resolve_genuine_oos_retail_series("Cincinnati_OH", df_a["date"], df_a["cincinnati_oh_retail_gasoline"], "cincinnati_oh_retail_gasoline", df_a)
    oos_b = _resolve_genuine_oos_retail_series("Cincinnati_OH", df_b["date"], df_b["cincinnati_oh_retail_gasoline"], "cincinnati_oh_retail_gasoline", df_b)
    assert oos_a["observed_target_by_date"].loc[mon_dts[2]] == pytest.approx(3.44, abs=1e-4)
    assert oos_b["observed_target_by_date"].loc[mon_dts[2]] == pytest.approx(3.74, abs=1e-4)


def test_p1_2_holiday_aware_eia_lag_strict_aaa_checks_and_honest_fred_snapshot_geography():
    """
    P1 #2:
    1. Holiday-aware EIA weekly publication date: Labor Day 2026-09-07 -> published 2026-09-09
       (hidden on 2026-09-08, visible on 2026-09-09); Tuesday July 4 holiday advances to Wednesday.
    2. AAA cached CSV internal Date mismatch rejection (Sept 8 cache key containing Sept 7 row).
    3. AAA missing collection timestamp -> conservative +1d lag (never 0d without verified timestamp),
       verified same-day timestamp <= cutoff -> 0d allowed, future timestamp -> rejected.
    4. AAA ledger provenance strict region/state token check (`aaa_state_csv:OH:...` rejected on
       `Honolulu_HI`) and strict `actual_generation_timestamp <= as_of_cutoff` enforcement.
    5. FRED broader-geography substitution (`GASREGW01B -> GASREGECW`) and `eia_retail_vintages.json`
       collection-date snapshot fallback rejected from certified exact-geography OOS targets.
    """
    # 1. Holiday-aware EIA weekly publication dates
    assert compute_eia_weekly_publication_date("2026-09-07") == pd.Timestamp("2026-09-09")  # Labor Day Mon -> Wed
    assert compute_eia_weekly_publication_date("2026-09-14") == pd.Timestamp("2026-09-15")  # Regular Mon -> Tue
    assert compute_eia_weekly_publication_date("2026-05-25") == pd.Timestamp("2026-05-27")  # Memorial Day Mon -> Wed
    assert compute_eia_weekly_publication_date("2023-07-03") == pd.Timestamp("2023-07-05")  # Tue July 4 holiday -> Wed

    sept_dates = pd.bdate_range("2026-08-31", "2026-09-18")
    holiday_hist = {"2026-08-31": 3.40, "2026-09-07": 3.50, "2026-09-14": 3.55}
    eia_mock = MagicMock()
    eia_mock.fetch_series_history.side_effect = lambda sid: holiday_hist if sid == "GASREGWOH" else {}
    mkt_hol = pd.DataFrame({"date": sept_dates, "gasoline_rbob": np.full(len(sept_dates), 2.40)})
    attach_retail_history_column(
        mkt_hol,
        "cincinnati_oh_retail_gasoline",
        get_regional_retail_history("Cincinnati_OH", sept_dates, live_price=3.60, feed=eia_mock),
    )
    oos_hol = _resolve_genuine_oos_retail_series(
        "Cincinnati_OH", mkt_hol["date"], mkt_hol["cincinnati_oh_retail_gasoline"], "cincinnati_oh_retail_gasoline", mkt_hol
    )
    # On Tuesday 2026-09-08 (day AFTER Labor Day, day BEFORE Wed Sept 9 release), $3.50 MUST NOT leak into causal_base!
    assert oos_hol["causal_base_by_date"].loc[pd.Timestamp("2026-09-08")] == pytest.approx(3.40, abs=1e-4)
    # On Wednesday 2026-09-09, $3.50 IS published and becomes visible!
    assert oos_hol["causal_base_by_date"].loc[pd.Timestamp("2026-09-09")] == pytest.approx(3.50, abs=1e-4)
    assert oos_hol["observed_pub_date_by_date"].loc[pd.Timestamp("2026-09-07")] == pd.Timestamp("2026-09-09")

    # 2 & 3. AAA cached CSV internal Date mismatch + conservative +1d lag without verified timestamp
    aaa_dates = pd.bdate_range("2026-09-07", "2026-09-11")
    csv_mismatched_date = (
        "State-Name,State-Abbreviation,Metro-Name,Regular,Mid-Grade,Premium,Diesel,Currency,Unit,Date\n"
        "Hawaii,HI,Honolulu,4.610,4.850,5.050,5.200,U.S Dollar,US Gallon,2026-09-07\n"
    )
    csv_matched_unverified = (
        "State-Name,State-Abbreviation,Metro-Name,Regular,Mid-Grade,Premium,Diesel,Currency,Unit,Date\n"
        "Hawaii,HI,Honolulu,4.620,4.860,5.060,5.210,U.S Dollar,US Gallon,2026-09-09\n"
    )
    csv_matched_verified = (
        "State-Name,State-Abbreviation,Metro-Name,Regular,Mid-Grade,Premium,Diesel,Currency,Unit,Date\n"
        "Hawaii,HI,Honolulu,4.630,4.870,5.070,5.220,U.S Dollar,US Gallon,2026-09-10\n"
    )
    csv_future_ts = (
        "State-Name,State-Abbreviation,Metro-Name,Regular,Mid-Grade,Premium,Diesel,Currency,Unit,Date\n"
        "Hawaii,HI,Honolulu,4.640,4.880,5.080,5.230,U.S Dollar,US Gallon,2026-09-11\n"
    )

    fake_cache = {
        "aaa_daily_csv_table_2026-09-08": {"date": "2026-09-08", "csv_text": csv_mismatched_date},
        "aaa_daily_csv_table_2026-09-09": {"date": "2026-09-09", "csv_text": csv_matched_unverified},
        "aaa_daily_csv_table_2026-09-10": {
            "date": "2026-09-10",
            "csv_text": csv_matched_verified,
            "fetched_at": "2026-09-10T14:00:00Z",
        },
        "aaa_daily_csv_table_2026-09-11": {
            "date": "2026-09-11",
            "csv_text": csv_future_ts,
            "fetched_at": "2026-09-15T14:00:00Z",  # > as_of_cutoff 2026-09-11!
        },
    }
    with patch("src.lookup_cache.global_cache.get", side_effect=lambda k, **kw: fake_cache.get(k)):
        obs_aaa, pub_aaa, src_aaa = get_observed_regional_retail_observations_with_metadata(
            "Honolulu_HI", aaa_dates, include_cached_aaa=True, as_of_cutoff="2026-09-11"
        )
    assert src_aaa == "aaa_daily_observed"
    assert "2026-09-08" not in obs_aaa  # Mismatched internal CSV row Date=2026-09-07 REJECTED
    assert "2026-09-11" not in obs_aaa  # Future fetched_at 2026-09-15 > cutoff 2026-09-11 REJECTED
    assert obs_aaa["2026-09-09"] == pytest.approx(4.620, abs=1e-4)
    assert pub_aaa["2026-09-09"] == "2026-09-10T00:00:00Z"  # Missing timestamp -> conservative +1d lag (NOT 0d!)
    assert obs_aaa["2026-09-10"] == pytest.approx(4.630, abs=1e-4)
    assert pub_aaa["2026-09-10"] == "2026-09-10T14:00:00Z"  # Verified collection timestamp <= cutoff -> intraday UTC preserved

    # 4. AAA ledger row strict region/state token + actual_generation_timestamp checks
    ledger_df = pd.DataFrame([
        {
            "region": "Honolulu_HI",
            "forecast_target_date": "2026-09-08",
            "actual_5d_price": 3.15,
            "data_source_provenance": "aaa_state_csv:OH:2026-09-08",  # WRONG STATE!
            "actual_generation_timestamp": "2026-09-08 18:00:00",
        },
        {
            "region": "Honolulu_HI",
            "forecast_target_date": "2026-09-09",
            "actual_5d_price": 4.70,
            "data_source_provenance": "aaa_state_csv:HI:2026-09-09",
            "actual_generation_timestamp": "2026-09-14 08:00:00",  # FUTURE > cutoff 2026-09-11!
        },
        {
            "region": "Honolulu_HI",
            "forecast_target_date": "2026-09-10",
            "actual_5d_price": 4.71,
            "data_source_provenance": "aaa_state_csv:HI:2026-09-10",
            "actual_generation_timestamp": "2026-09-10 18:00:00",  # VALID!
        },
        {
            "region": "Honolulu_HI",
            "forecast_target_date": "2026-09-11",
            "actual_5d_price": 4.72,
            "data_source_provenance": "aaa_daily_csv:Honolulu_HI:2026-09-11",
            "actual_generation_timestamp": None,  # Missing -> conservative +1d lag
        },
    ])
    with patch("src.lookup_cache.global_cache.get", return_value=None):
        obs_led, pub_led, src_led = get_observed_regional_retail_observations_with_metadata(
            "Honolulu_HI", aaa_dates, include_cached_aaa=True, history_df=ledger_df, as_of_cutoff="2026-09-11"
        )
    assert src_led == "aaa_daily_observed"
    assert "2026-09-08" not in obs_led  # OH state token rejected for Honolulu_HI
    assert "2026-09-09" not in obs_led  # Future actual_generation_timestamp rejected
    assert obs_led["2026-09-10"] == pytest.approx(4.71, abs=1e-4)
    assert pub_led["2026-09-10"] == "2026-09-10T18:00:00Z"
    assert obs_led["2026-09-11"] == pytest.approx(4.72, abs=1e-4)
    assert pub_led["2026-09-11"] == "2026-09-12T00:00:00Z"  # Conservative +1d lag when timestamp missing

    # 5a. FRED broader-geography substitution (`GASREGW01B -> GASREGECW`) rejected from exact OOS targets
    fred_csv_bytes = b"observation_date,GASREGECW\n2026-08-31,3.31\n2026-09-07,3.35\n2026-09-14,3.39\n"

    def _fake_urlopen(req, timeout=8):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if "fred.stlouisfed.org" in url and "GASREGECW" in url:
            resp = MagicMock()
            resp.status = 200
            resp.read.return_value = fred_csv_bytes
            resp.__enter__.return_value = resp
            return resp
        raise OSError("EIA DNAV unavailable")

    feed_fred = EIARetailFeed()
    with patch.dict(os.environ, {"TESTING": "1", "TEST_EIA_FORCE": "1", "EIA_API_KEY": ""}), \
         patch("src.lookup_cache.global_cache.get", return_value=None), \
         patch("src.lookup_cache.global_cache.set"), \
         patch("src.eia_api_client.get_eia_client", side_effect=RuntimeError("no v2")), \
         patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        hist_1b, meta_1b = feed_fred.fetch_series_history_with_metadata("GASREGW01B")
        assert hist_1b["2026-09-07"] == pytest.approx(3.35, abs=1e-4)
        assert meta_1b["actual_series_id"] == "GASREGECW"
        assert meta_1b["is_broader_geography_fallback"] is True

        s_1b = get_regional_retail_history("Newark_DE", sept_dates, live_price=3.20, feed=feed_fred)
        assert s_1b.attrs["retail_history_meta"]["is_proxy_or_fallback"] is True
        assert s_1b.attrs["retail_history_meta"]["retail_source"] == "fred_broader_geography_fallback"
        assert s_1b.attrs["retail_history_meta"]["raw_observed_prices"] == {}

        obs_1b, _, src_1b = get_observed_regional_retail_observations_with_metadata(
            "Newark_DE", sept_dates, feed=feed_fred, include_cached_aaa=False
        )
        assert obs_1b == {}
        assert src_1b == "none"

    # 5b. Collection-date snapshot fallback (`eia_retail_vintages.json`) rejected from exact OOS targets
    snapshot_vintages = [
        {"valid_date": "2026-09-02", "regional_retail_prices": {"Newark_DE": 3.18}},
        {"valid_date": "2026-09-09", "regional_retail_prices": {"Newark_DE": 3.24}},
    ]
    feed_snap = EIARetailFeed()
    with patch.dict(os.environ, {"TESTING": "1", "TEST_EIA_FORCE": "1", "EIA_API_KEY": ""}), \
         patch("src.lookup_cache.global_cache.get", return_value=None), \
         patch("src.lookup_cache.global_cache.set"), \
         patch("src.eia_api_client.get_eia_client", side_effect=RuntimeError("no v2")), \
         patch("urllib.request.urlopen", side_effect=OSError("offline")), \
         patch.object(feed_snap, "load_eia_retail_vintages", return_value=snapshot_vintages):
        hist_snap, meta_snap = feed_snap.fetch_series_history_with_metadata("GASREGW01B")
        assert meta_snap["is_snapshot_fallback"] is True
        assert hist_snap["2026-09-09"] == pytest.approx(3.24, abs=1e-4)

        s_snap = get_regional_retail_history("Newark_DE", sept_dates, live_price=3.20, feed=feed_snap)
        assert s_snap.attrs["retail_history_meta"]["is_proxy_or_fallback"] is True
        assert s_snap.attrs["retail_history_meta"]["retail_source"] == "eia_snapshot_fallback"
        assert s_snap.attrs["retail_history_meta"]["raw_observed_prices"] == {}

        obs_snap, _, src_snap = get_observed_regional_retail_observations_with_metadata(
            "Newark_DE", sept_dates, feed=feed_snap, include_cached_aaa=False
        )
        assert obs_snap == {}
        assert src_snap == "none"


def test_p1_3_causal_backfill_invariance_and_no_ecm_fallback_tax_parity():
    """
    P1 #3:
    1. On the normal EIA path (`uses_unshifted_eval_space=True`), perturbing a late test-period
       weekly retail observation by +$0.50 MUST change ZERO earlier historical backfill predictions
       (`atol=0.0, rtol=0.0`), even when `full_ecm_model` is fitted on the perturbed full history.
    2. On the no-ECM historical backfill fallback path (`eval_ecm_model=None`), BOTH `hist_pred`
       and `hist_quant` MUST include `hist_tax_vals` (exact tax parity).
    """
    from src.asymmetric_ecm import AsymmetricECM

    rng = np.random.default_rng(901)
    n = 160
    dates = pd.bdate_range("2025-01-06", periods=n)
    rbob = 2.40 + np.cumsum(rng.normal(0, 0.02, n))
    mon_dts = [d for d in dates if d.weekday() == 0]
    base_eia = {
        d.strftime("%Y-%m-%d"): round(float(rbob[dates.get_loc(d)] + 0.90 + 0.03 * np.sin(i)), 4)
        for i, d in enumerate(mon_dts)
    }
    perturbed_eia = dict(base_eia)
    late_mon = mon_dts[-2]  # late test-period weekly retail observation
    perturbed_eia[late_mon.strftime("%Y-%m-%d")] = round(perturbed_eia[late_mon.strftime("%Y-%m-%d")] + 0.50, 4)

    cutoff_dt = dates[110]
    test_dates = pd.Series(dates[110:])
    rbob_test = pd.Series(rbob[110:])
    whl_dh = np.full(len(test_dates), 0.02, dtype=float)
    whl_dq = np.full(len(test_dates), 0.015, dtype=float)

    def _run_for_eia(eia_dict, live_p):
        mock_f = MagicMock()
        mock_f.fetch_series_history.side_effect = lambda sid: eia_dict if sid == "GASREGWOH" else {}
        mkt = pd.DataFrame({"date": dates, "gasoline_rbob": rbob})
        ret_s = get_regional_retail_history("Cincinnati_OH", mkt["date"], live_price=live_p, feed=mock_f)
        attach_retail_history_column(mkt, "cincinnati_oh_retail_gasoline", ret_s)
        oos_info = _resolve_genuine_oos_retail_series(
            "Cincinnati_OH", mkt["date"], mkt["cincinnati_oh_retail_gasoline"], "cincinnati_oh_retail_gasoline", mkt
        )
        assert oos_info["uses_unshifted_eval_space"] is True
        eval_ecm = _fit_train_only_ecm(mkt["date"], oos_info["causal_base_aligned"], mkt["gasoline_rbob"], cutoff_dt)
        full_ecm = AsymmetricECM(wholesale_lags=3, retail_lags=2)
        full_ecm.fit(retail_data=mkt["cincinnati_oh_retail_gasoline"], wholesale_series=mkt["gasoline_rbob"])
        with patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0):
            hp, hq, _ = _evaluate_historical_ecm_and_oos_maes(
                region_key="Cincinnati_OH",
                horizon_days=5,
                h_test_dates=test_dates,
                rbob_hist=rbob_test,
                whl_delta_hybrid_hist=whl_dh,
                whl_delta_quant_hist=whl_dq,
                hist_base=mkt["cincinnati_oh_retail_gasoline"].iloc[110:].reset_index(drop=True),
                ca_mult=1.0,
                is_ca=False,
                oos_retail_info=oos_info,
                eval_ecm_model=eval_ecm,
                full_ecm_model=full_ecm,
            )
        return hp, hq

    hp_clean, hq_clean = _run_for_eia(base_eia, live_p=3.35)
    hp_pert, hq_pert = _run_for_eia(perturbed_eia, live_p=3.85)  # Also shifts live_price!

    late_pub = compute_eia_weekly_publication_date(late_mon)
    prior_mask = (pd.to_datetime(test_dates).dt.normalize() < late_pub).to_numpy(dtype=bool)
    assert int(prior_mask.sum()) >= 35
    np.testing.assert_allclose(hp_clean.to_numpy()[prior_mask], hp_pert.to_numpy()[prior_mask], rtol=0.0, atol=0.0)
    np.testing.assert_allclose(hq_clean.to_numpy()[prior_mask], hq_pert.to_numpy()[prior_mask], rtol=0.0, atol=0.0)

    # 2. No-ECM fallback path MUST include announced forward tax deltas on BOTH hist_pred and hist_quant
    #    when valid causal bases exist, and MUST stay NaN when `uses_unshifted_eval_space=True` has no genuine obs.
    base_s = pd.Series(np.full(5, 3.20))
    d_test = pd.Series(pd.bdate_range("2026-10-01", periods=5))
    rbob_s = pd.Series(np.full(5, 2.30))
    dh = np.full(5, 0.04)
    dq = np.full(5, 0.02)
    causal_base_valid = pd.Series(np.full(5, 3.20), index=pd.DatetimeIndex(d_test).normalize(), dtype=float)
    with patch("src.locations.runner.get_known_future_tax_deltas", return_value=-0.385):
        p_no_ecm, q_no_ecm, _ = _evaluate_historical_ecm_and_oos_maes(
            region_key="Cincinnati_OH",
            horizon_days=5,
            h_test_dates=d_test,
            rbob_hist=rbob_s,
            whl_delta_hybrid_hist=dh,
            whl_delta_quant_hist=dq,
            hist_base=base_s,
            ca_mult=1.0,
            is_ca=False,
            oos_retail_info={
                "has_genuine_observations": True,
                "uses_unshifted_eval_space": True,
                "causal_base_by_date": causal_base_valid,
            },
            eval_ecm_model=None,
            full_ecm_model=None,
        )
        p_no_obs, q_no_obs, _ = _evaluate_historical_ecm_and_oos_maes(
            region_key="Cincinnati_OH",
            horizon_days=5,
            h_test_dates=d_test,
            rbob_hist=rbob_s,
            whl_delta_hybrid_hist=dh,
            whl_delta_quant_hist=dq,
            hist_base=base_s,
            ca_mult=1.0,
            is_ca=False,
            oos_retail_info={"has_genuine_observations": False, "uses_unshifted_eval_space": True},
            eval_ecm_model=None,
            full_ecm_model=None,
        )
    np.testing.assert_allclose(p_no_ecm.to_numpy(), 3.20 + 0.04 - 0.385, rtol=0.0, atol=1e-12)
    np.testing.assert_allclose(q_no_ecm.to_numpy(), 3.20 + 0.02 - 0.385, rtol=0.0, atol=1e-12)
    assert p_no_obs.isna().all()
    assert q_no_obs.isna().all()


def test_p2_5_proxy_trained_and_unvalidated_ecm_disabled_without_live_scoreboard():
    """
    P2 #5:
    1. `apply_regional_ecm_validation_gating(..., ecm_validation_available=False)` forces
       `ecm_weight == 0.0` (clean reversion to 1:1 additive wholesale pass-through) even when
       `live_scoreboard` is None.
    2. End-to-end `run_regional_pipeline("honolulu_hi")` with an isolated-PADD fallback series
       (`unavailable_proxy_rejected`) and NO live scoreboard MUST NOT fit or deploy a proxy-trained
       ECM; logged predictions equal exact 1:1 additive wholesale pass-through.
    """
    # 1. Direct gate check
    h_out, q_out, meta = apply_regional_ecm_validation_gating(
        ecm_hybrid_price=5.1000,
        ecm_quant_price=5.1000,
        prop_hybrid_price=5.4900,
        prop_quant_price=5.4900,
        base_price=5.5000,
        ecm_is_cointegrated=True,
        live_scoreboard=None,
        ecm_validation_available=False,
    )
    assert meta["ecm_validation_available"] is False
    assert meta["ecm_validation_gated"] is True
    assert meta["ecm_weight"] == 0.0
    assert h_out == pytest.approx(5.4900, abs=1e-4)
    assert q_out == pytest.approx(5.4900, abs=1e-4)

    # 2. End-to-end runner test with Honolulu isolated-PADD fallback and empty live scoreboard
    rng = np.random.default_rng(505)
    dates = pd.bdate_range("2025-01-06", periods=140)
    rbob = 2.40 + np.cumsum(rng.normal(0, 0.02, len(dates)))
    padd_dict = {d.strftime("%Y-%m-%d"): round(float(rbob[dates.get_loc(d)] + 1.50), 3) for d in dates[::5]}
    padd_feed = MagicMock()
    padd_feed.fetch_series_history.side_effect = lambda sid: {} if sid == "GASREGWHI" else padd_dict

    mkt_hnl = pd.DataFrame({"date": dates, "gasoline_rbob": rbob})
    attach_retail_history_column(
        mkt_hnl,
        "honolulu_hi_retail_gasoline",
        get_regional_retail_history("Honolulu_HI", mkt_hnl["date"], live_price=5.50, feed=padd_feed),
        alias_cols=["honolulu_retail_gasoline"],
    )
    test_df = mkt_hnl.tail(30).reset_index(drop=True)
    last_rbob = float(rbob[-1])
    dummy_model = MagicMock(predict=MagicMock(return_value=np.array([last_rbob - 0.02])))
    multi_h = {
        h: {
            "splits": {
                "test_df": test_df,
                "X_test_hybrid": pd.DataFrame({"f1": np.ones(len(test_df))}),
                "X_test_quant": pd.DataFrame({"f1": np.ones(len(test_df))}),
                "X_live_hybrid": pd.DataFrame({"f1": [1.0]}),
                "X_live_quant": pd.DataFrame({"f1": [1.0]}),
                "live_current_price": last_rbob,
            },
            "model_hybrid": dummy_model,
            "model_quant": dummy_model,
            "predictions_hybrid": pd.Series(test_df["gasoline_rbob"].to_numpy() - 0.02),
            "predictions_quant": pd.Series(test_df["gasoline_rbob"].to_numpy() - 0.02),
            "live_pred_price": last_rbob - 0.02,
            "live_pred_quant_price": last_rbob - 0.02,
        }
        for h in (1, 2, 3, 4, 5)
    }

    logged_rows = []
    with patch("src.locations.honolulu.regional.fetch_honolulu_market_data", return_value=mkt_hnl), \
         patch("src.locations.honolulu.regional.get_honolulu_regional_events", return_value=[]), \
         patch("src.locations.runner.train_multi_horizon_models", return_value=multi_h), \
         patch("src.locations.runner.backfill_new_region_history"), \
         patch("src.locations.runner.log_predictions", side_effect=lambda df_in, **kw: logged_rows.append((df_in.iloc[0].to_dict(), kw))), \
         patch("src.locations.runner.backfill_actual_prices_and_evaluate"), \
         patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0), \
         patch("src.lookup_cache.global_cache.get", return_value=None), \
         patch("src.prediction_logger.read_prediction_history", return_value=pd.DataFrame()), \
         patch("src.asymmetric_ecm.AsymmetricECM.fit") as spy_ecm_fit:
        run_regional_pipeline("honolulu_hi", live_pump_price=5.50)

    # Proxy-trained ECM MUST NOT be fitted at all on `unavailable_proxy_rejected`
    spy_ecm_fit.assert_not_called()
    assert len(logged_rows) == 5
    for row, kw in logged_rows:
        assert "-ECM-" not in str(kw.get("model_version", ""))
        assert float(row["predicted_5d_price"]) == pytest.approx(5.4800, abs=1e-4)

    # 3. Genuine EIA series whose train-only `eval_ecm_model` is None (too short to validate)
    #    MUST fail conservative (`ecm_validation_available=False`, `ecm_is_cointegrated=False`, `ecm_weight=0.0`)
    short_dates = pd.bdate_range("2026-06-01", periods=35)
    short_rbob = 2.40 + np.linspace(0.0, 0.20, len(short_dates))
    short_eia = {
        d.strftime("%Y-%m-%d"): round(float(short_rbob[short_dates.get_loc(d)] + 0.90 + 0.03 * (i % 3)), 3)
        for i, d in enumerate(short_dates)
        if d.weekday() == 0
    }
    cin_feed = MagicMock()
    cin_feed.fetch_series_history.side_effect = lambda sid: short_eia if sid == "GASREGWOH" else {}
    mkt_short = pd.DataFrame({"date": short_dates, "gasoline_rbob": short_rbob})
    attach_retail_history_column(
        mkt_short,
        "cincinnati_oh_retail_gasoline",
        get_regional_retail_history("Cincinnati_OH", mkt_short["date"], live_price=3.35, feed=cin_feed),
    )
    # Secondary KY gets static fallback (`unavailable_proxy_rejected`) -> secondary ECM also disabled
    empty_ky_feed = MagicMock()
    empty_ky_feed.fetch_series_history.return_value = {}
    attach_retail_history_column(
        mkt_short,
        "cincinnati_ky_retail_gasoline",
        get_regional_retail_history("Cincinnati_KY", mkt_short["date"], live_price=3.20, feed=empty_ky_feed),
    )
    # test_start_dt = short_dates[10] -> only 10 train rows (< 30) -> eval_ecm_model is None!
    short_test = mkt_short.iloc[10:].reset_index(drop=True)
    last_sr = float(short_rbob[-1])
    short_dummy = MagicMock(predict=MagicMock(return_value=np.array([last_sr + 0.03])))
    short_mh = {
        h: {
            "splits": {
                "test_df": short_test,
                "X_test_hybrid": pd.DataFrame({"f1": np.ones(len(short_test))}),
                "X_test_quant": pd.DataFrame({"f1": np.ones(len(short_test))}),
                "X_live_hybrid": pd.DataFrame({"f1": [1.0]}),
                "X_live_quant": pd.DataFrame({"f1": [1.0]}),
                "live_current_price": last_sr,
            },
            "model_hybrid": short_dummy,
            "model_quant": short_dummy,
            "predictions_hybrid": pd.Series(short_test["gasoline_rbob"].to_numpy() + 0.03),
            "predictions_quant": pd.Series(short_test["gasoline_rbob"].to_numpy() + 0.03),
            "live_pred_price": last_sr + 0.03,
            "live_pred_quant_price": last_sr + 0.03,
        }
        for h in (1, 2, 3, 4, 5)
    }
    logged_short = {"Cincinnati_OH": [], "Cincinnati_KY": []}
    with patch("src.locations.cincinnati.regional.fetch_cincinnati_market_data", return_value=mkt_short), \
         patch("src.locations.cincinnati.regional.get_cincinnati_regional_events", return_value=[]), \
         patch("src.locations.runner.train_multi_horizon_models", return_value=short_mh), \
         patch("src.locations.runner.backfill_new_region_history"), \
         patch("src.locations.runner.log_predictions", side_effect=lambda df_in, region, **kw: logged_short[region].append((df_in.iloc[0].to_dict(), kw))), \
         patch("src.locations.runner.backfill_actual_prices_and_evaluate"), \
         patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0), \
         patch("src.locations.runner.fetch_live_metro_retail_price", return_value={"price": 3.20}), \
         patch("src.prediction_logger.read_prediction_history", return_value=pd.DataFrame()):
        run_regional_pipeline("cincinnati_oh", live_pump_price=3.35)

    assert len(logged_short["Cincinnati_OH"]) == 5
    assert len(logged_short["Cincinnati_KY"]) == 5
    for row, kw in logged_short["Cincinnati_OH"]:
        assert "-ECM-" not in str(kw.get("model_version", ""))
        assert float(row["predicted_5d_price"]) == pytest.approx(3.3800, abs=1e-4)
    for row, kw in logged_short["Cincinnati_KY"]:
        assert "-ECM-" not in str(kw.get("model_version", ""))
        assert float(row["predicted_5d_price"]) == pytest.approx(3.2300, abs=1e-4)


def test_p2_6_zero_error_persistence_across_stage1_wholesale_and_live_scoreboard_gates():
    """
    P2 #6:
    1. Stage-1 `apply_validation_performance_gating`: `persistence_val_mae == 0.0` with positive
       effective error applies the 0.25 wholesale floor; `quant_val_mae == 0.0` with positive
       hybrid error sets `event_weight == 0.0`; `None` MAEs are treated as unavailable (not 0.0).
    2. `compute_causal_stage1_gated_wholesale_predictions` with wholesale held at $2.50 and
       predictions at $2.60 shrinks `model_weight` to 0.25 once matured.
    3. `compute_rolling_scoreboard_metrics` with 10 rows of $0.10 model MAE and $0.00 persistence
       MAE returns `model_uplift_mae_pct == -100.0`.
    4. `apply_regional_ecm_validation_gating` & `apply_live_skill_guardrail` with `naive_persistence_mae == 0.0`
       and `mae_dollars == 0.10` trigger full live ECM suppression (`ecm_weight == 0.0`) AND full
       adaptive live persistence blending (`alpha == 0.90`, `effective_uplift_pct == -100.0`).
    5. `apply_live_skill_guardrail` with `quant_baseline_mae == 0.0` and `mae_dollars == 0.05`
       sets `live_event_weight == 0.0`, while missing `quant_baseline_mae` (`None`) is NOT coerced to 0.0.
    """
    from src.prediction_logger import compute_rolling_scoreboard_metrics

    # 1. Stage-1 apply_validation_performance_gating
    p1, m1 = apply_validation_performance_gating(
        raw_hybrid_price=2.60,
        raw_quant_price=2.60,
        base_price=2.50,
        hybrid_val_mae=0.10,
        quant_val_mae=0.10,
        persistence_val_mae=0.0,
    )
    assert m1["validation_gated"] is True
    assert m1["validation_model_weight"] == pytest.approx(0.25, abs=1e-4)
    assert p1 == pytest.approx(2.5250, abs=1e-4)

    p2, m2 = apply_validation_performance_gating(
        raw_hybrid_price=2.62,
        raw_quant_price=2.55,
        base_price=2.50,
        hybrid_val_mae=0.05,
        quant_val_mae=0.0,
        persistence_val_mae=0.10,
    )
    assert m2["validation_event_weight"] == 0.0
    assert m2["validation_model_weight"] == 1.0
    assert p2 == pytest.approx(2.5500, abs=1e-4)

    p3, m3 = apply_validation_performance_gating(
        raw_hybrid_price=2.62,
        raw_quant_price=2.55,
        base_price=2.50,
        hybrid_val_mae=None,
        quant_val_mae=None,
        persistence_val_mae=None,
    )
    assert m3["validation_gated"] is False
    assert m3["validation_event_weight"] == 1.0
    assert m3["validation_model_weight"] == 1.0
    assert p3 == pytest.approx(2.6200, abs=1e-4)

    # 2. Causal Stage-1 wholesale gating with flat $2.50 wholesale and $2.60 predictions
    n = 20
    whl = np.full(n, 2.50)
    preds = np.full(n, 2.60)
    gh, gq, _, mw = compute_causal_stage1_gated_wholesale_predictions(
        preds, preds, whl, horizon_days=2, actual_wholesale_targets=whl
    )
    assert mw[-1] == pytest.approx(0.25, abs=1e-4)
    assert gh[-1] == pytest.approx(2.5250, abs=1e-4)
    assert gq[-1] == pytest.approx(2.5250, abs=1e-4)

    # 3. compute_rolling_scoreboard_metrics with zero-error persistence
    sb_rows = pd.DataFrame([
        {
            "forecast_id": f"zpers_{i}",
            "log_timestamp": f"2026-11-{i + 1:02d} 04:00:00",
            "forecast_target_date": f"2026-11-{i + 6:02d}",
            "forecast_horizon_days": 5,
            "region": "Cincinnati_OH",
            "model_version": "v1.6-Ipatieff-ECM-CincinnatiOH-Ridge",
            "run_type": "LIVE_PROSPECTIVE",
            "current_base_price": 3.00,
            "predicted_5d_price": 3.10,
            "quant_baseline_5d_price": 3.10,
            "actual_5d_price": 3.00,
            "error_dollars": 0.10,
            "directional_hit": 0.0,
            "within_95ci_hit": 1.0,
            "data_source_provenance": "eia_retail_feed:Cincinnati_OH",
            "is_retroactive_backtest": False,
        }
        for i in range(10)
    ])
    sb = compute_rolling_scoreboard_metrics(
        window_days=30, region="Cincinnati_OH", include_retroactive=False, df=sb_rows, as_of_date="2026-11-30"
    )
    assert sb["total_evaluations"] == 10
    assert sb["naive_persistence_mae"] == 0.0
    assert sb["mae_dollars"] == pytest.approx(0.10, abs=1e-4)
    assert sb["model_uplift_mae_pct"] == pytest.approx(-100.0, abs=1e-4)

    # 4. Live ECM gating + live skill guardrail with naive_persistence_mae == 0.0 (even if uplift key is 0.0/omitted)
    zero_pers_sb = {
        "total_evaluations": 10,
        "mae_dollars": 0.10,
        "quant_baseline_mae": 0.10,
        "naive_persistence_mae": 0.0,
        "model_uplift_mae_pct": 0.0,  # Stale/omitted uplift must NOT mask naive_mae==0.0!
    }
    _, _, ecm_meta = apply_regional_ecm_validation_gating(
        ecm_hybrid_price=3.10,
        ecm_quant_price=3.10,
        prop_hybrid_price=3.02,
        prop_quant_price=3.02,
        base_price=3.00,
        ecm_is_cointegrated=True,
        live_scoreboard=zero_pers_sb,
    )
    assert ecm_meta["live_ecm_suppressed"] is True
    assert ecm_meta["ecm_weight"] == 0.0

    g_p, g_meta = apply_live_skill_guardrail(
        raw_hybrid_price=3.10,
        raw_quant_price=3.10,
        current_base_price=3.00,
        live_scoreboard=zero_pers_sb,
        adaptive_persistence_alpha=True,
    )
    assert g_meta["persistence_blended"] is True
    assert g_meta["effective_uplift_pct"] == pytest.approx(-100.0, abs=1e-2)
    assert g_meta["effective_guardrail_alpha"] == pytest.approx(0.90, abs=1e-4)
    assert g_p == pytest.approx(3.0100, abs=1e-4)

    # 5. Live quant_baseline_mae == 0.0 shrinks event delta; missing quant_baseline_mae is NOT coerced to 0.0
    q0_sb = {"total_evaluations": 10, "mae_dollars": 0.05, "quant_baseline_mae": 0.0, "naive_persistence_mae": 0.10}
    p_q0, m_q0 = apply_live_skill_guardrail(3.15, 3.05, 3.00, live_scoreboard=q0_sb)
    assert m_q0["live_event_weight"] == 0.0
    assert p_q0 == pytest.approx(3.0500, abs=1e-4)

    missing_q_sb = {"total_evaluations": 10, "mae_dollars": 0.05, "naive_persistence_mae": 0.10}
    p_mq, m_mq = apply_live_skill_guardrail(3.15, 3.05, 3.00, live_scoreboard=missing_q_sb)
    assert m_mq["live_event_weight"] == 1.0
    assert p_mq == pytest.approx(3.1500, abs=1e-4)


def test_p2_7_cutoff_anchored_recent_windows_and_independent_thresholds():
    """
    P2 #7:
    1. When all observed targets are months before `as_of_cutoff_date`, trailing 30d and 10d
       windows MUST remain `None` (never anchored to stale `valid_dts.max()`).
    2. When exactly 4 valid targets fall within `[as_of_cutoff - 30d, as_of_cutoff]`,
       `ecm_recent_val_mae` (`min_recent_30d_samples=4`) MUST populate independently even
       though `n_valid=4 < min_full_samples=5` keeps `ecm_val_mae` as `None`.
    """
    # 1. Stale targets in Jan-Mar 2026 with as_of_cutoff_date = 2026-09-01
    stale_dts = pd.date_range("2026-01-05", periods=10, freq="W-MON")
    b_s = pd.Series(np.full(10, 3.20))
    e_s = pd.Series(np.full(10, 3.25))
    p_s = pd.Series(np.full(10, 3.22))
    y_s = pd.Series(np.full(10, 3.21))
    maes_stale = _compute_oos_retail_validation_maes(
        b_s, e_s, p_s, horizon_days=5, target_s=y_s, target_dates=stale_dts,
        as_of_cutoff_date=pd.Timestamp("2026-09-01"),
    )
    assert maes_stale["ecm_val_mae"] == pytest.approx(0.04, abs=1e-6)
    assert maes_stale["ecm_recent_val_mae"] is None
    assert maes_stale["prop_recent_val_mae"] is None
    assert maes_stale["ecm_short_recent_val_mae"] is None

    # 2. Exactly 4 targets inside trailing 30 days (< min_full_samples=5, == min_recent_30d_samples=4)
    recent4_dts = pd.to_datetime(["2026-08-10", "2026-08-17", "2026-08-24", "2026-08-31"])
    maes_4 = _compute_oos_retail_validation_maes(
        pd.Series([3.20] * 4),
        pd.Series([3.26] * 4),
        pd.Series([3.22] * 4),
        horizon_days=5,
        target_s=pd.Series([3.21] * 4),
        target_dates=recent4_dts,
        as_of_cutoff_date=pd.Timestamp("2026-09-01"),
    )
    assert maes_4["ecm_val_mae"] is None
    assert maes_4["ecm_recent_val_mae"] == pytest.approx(0.05, abs=1e-6)
    assert maes_4["prop_recent_val_mae"] == pytest.approx(0.01, abs=1e-6)
    assert maes_4["persistence_recent_val_mae"] == pytest.approx(0.01, abs=1e-6)
    assert maes_4["ecm_short_recent_val_mae"] is None


def test_p2_8_trading_calendar_target_alignment_with_missing_row_and_tax_pit_safety():
    """
    P2 #8:
    1. When an intermediate trading session row (Wed 2026-08-05) is missing from `market_df`,
       `_evaluate_historical_ecm_and_oos_maes` with `h=5` uses `get_trading_calendar().add_trading_days`
       so Mon 2026-08-03 maps to Mon 2026-08-10 (not shifted to Tue 2026-08-11!).
    2. `get_known_future_tax_deltas` enforces `announced_on <= as_of_dt` (Charlotte Oct 5/7 -> 0.0,
       Oct 8 -> -0.410) and NYMEX trading-calendar horizon (`Cincinnati_OH` 2026-12-31, h=1 -> +0.385).
    """
    from src.asymmetric_ecm import AsymmetricECM
    from src.rvp_regulations import get_known_future_tax_deltas

    # 1. Missing trading session row in market_df
    all_days = pd.bdate_range("2026-07-06", "2026-08-28")
    # Drop Wed 2026-08-05 (breaks positional pos+5 alignment between Mon Aug 3 and Mon Aug 10!)
    gapped_days = all_days[all_days != pd.Timestamp("2026-08-05")]
    mon_obs = {
        "2026-07-06": 3.10,
        "2026-07-13": 3.12,
        "2026-07-20": 3.15,
        "2026-07-27": 3.18,
        "2026-08-03": 3.20,
        "2026-08-10": 3.30,  # Exact h=5 trading-day target for origin 2026-08-03
        "2026-08-17": 3.25,
        "2026-08-24": 3.28,
    }
    mock_f = MagicMock()
    mock_f.fetch_series_history.side_effect = lambda sid: mon_obs if sid == "GASREGWOH" else {}
    mkt = pd.DataFrame({"date": gapped_days, "gasoline_rbob": np.full(len(gapped_days), 2.40)})
    attach_retail_history_column(
        mkt,
        "cincinnati_oh_retail_gasoline",
        get_regional_retail_history("Cincinnati_OH", mkt["date"], live_price=3.28, feed=mock_f),
    )
    oos_info = _resolve_genuine_oos_retail_series(
        "Cincinnati_OH", mkt["date"], mkt["cincinnati_oh_retail_gasoline"], "cincinnati_oh_retail_gasoline", mkt
    )

    # Stub fitted ECM that returns exact base + 0.01 so errors are analytically verifiable
    stub_ecm = AsymmetricECM(wholesale_lags=2, retail_lags=1)
    stub_ecm.is_fitted = True
    stub_ecm.is_cointegrated = True
    stub_ecm.forecast_horizon = MagicMock(side_effect=lambda current_retail, **kw: float(current_retail) + 0.01)

    test_dates = pd.Series(pd.to_datetime(["2026-07-13", "2026-07-20", "2026-07-27", "2026-08-03", "2026-08-10", "2026-08-17"]))
    with patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0):
        _, _, maes = _evaluate_historical_ecm_and_oos_maes(
            region_key="Cincinnati_OH",
            horizon_days=5,
            h_test_dates=test_dates,
            rbob_hist=pd.Series(np.full(len(test_dates), 2.40)),
            whl_delta_hybrid_hist=np.zeros(len(test_dates)),
            whl_delta_quant_hist=np.zeros(len(test_dates)),
            hist_base=pd.Series(np.full(len(test_dates), 3.20)),
            ca_mult=1.0,
            is_ca=False,
            oos_retail_info=oos_info,
            eval_ecm_model=stub_ecm,
            full_ecm_model=None,
        )
    # All 6 Monday origins (including 2026-08-03 -> 2026-08-10 across the missing Wed row!) must match!
    # Causal bases on Mon are prior Monday's published EIA price (since current Mon publishes Tue):
    # 07-13 (base 3.10 -> tgt 07-20=3.15), 07-20 (3.12 -> 3.18), 07-27 (3.15 -> 3.20),
    # 08-03 (3.18 -> 3.30), 08-10 (3.20 -> 3.25), 08-17 (3.30 -> 3.28)
    expected_pers = np.mean([abs(3.10 - 3.15), abs(3.12 - 3.18), abs(3.15 - 3.20), abs(3.18 - 3.30), abs(3.20 - 3.25), abs(3.30 - 3.28)])
    assert maes["persistence_val_mae"] == pytest.approx(expected_pers, abs=1e-6)

    # 2. announced_on + NYMEX trading-calendar tax delta verification
    assert get_known_future_tax_deltas("Charlotte_NC", "2026-10-05", horizon_days=5) == 0.0
    assert get_known_future_tax_deltas("Charlotte_NC", "2026-10-07", horizon_days=5) == 0.0
    assert get_known_future_tax_deltas("Charlotte_NC", "2026-10-08", horizon_days=5) == pytest.approx(-0.410, abs=1e-6)
    assert get_known_future_tax_deltas("Cincinnati_OH", "2026-12-31", horizon_days=1) == pytest.approx(+0.385, abs=1e-6)


# ---------------------------------------------------------------------------
# Pass 3 Regression Tests (Codex Re-Review P1-1..P1-4, P2-5..P2-7, P3-8)
# ---------------------------------------------------------------------------


def test_pass3_p1_1_proxy_retail_never_trains_production_ecm_even_with_aaa_obs():
    """
    Pass 3 P1-1:
    Reproduces Codex's 250-session Honolulu fixture: isolated-PADD `retail_series`
    (wholesale slope ~1.0) paired with genuine AAA ledger observations (wholesale slope ~0.02).
    1. `_resolve_genuine_oos_retail_series()` MUST mark `training_series_is_genuine=False`
       even when `source == "aaa_daily_observed"` and `has_genuine_observations=True`.
    2. `run_regional_pipeline("honolulu_hi")` MUST NEVER fit production `ecm_model` on the
       PADD-derived `retail_series`: every fitted ECM must reflect genuine AAA dynamics
       (`|beta| < 0.25`) or be disabled cleanly to 1:1 additive wholesale pass-through.
    3. Unmarked DataFrames (`missing_provenance_rejected`) MUST disable BOTH `ecm_model` and
       `eval_ecm_model` on both primary and secondary anchors (`AsymmetricECM.fit` never called).
    """
    from src.asymmetric_ecm import AsymmetricECM

    rng = np.random.default_rng(311)
    n = 250
    dates = pd.bdate_range("2025-06-02", periods=n)
    rbob = np.clip(2.40 + np.cumsum(rng.normal(0.0, 0.025, n)), 1.90, 3.20)

    # Isolated-PADD fallback tracks RBOB ~1:1 (slope ~1.0)
    padd_dict = {
        d.strftime("%Y-%m-%d"): round(float(1.0 * rbob[i] + 1.50 + rng.normal(0.0, 0.005)), 4)
        for i, d in enumerate(dates)
        if i % 5 == 0
    }
    padd_feed = MagicMock()
    padd_feed.fetch_series_history.side_effect = lambda sid: {} if sid == "GASREGWHI" else padd_dict

    mkt_hnl = pd.DataFrame({"date": dates, "gasoline_rbob": rbob})
    attach_retail_history_column(
        mkt_hnl,
        "honolulu_hi_retail_gasoline",
        get_regional_retail_history("Honolulu_HI", mkt_hnl["date"], live_price=5.45, feed=padd_feed),
        alias_cols=["honolulu_retail_gasoline"],
    )

    # Genuine AAA ledger observations with weak ~0.02 wholesale pass-through slope (stationary around 5.45)
    aaa_prices = np.zeros(n, dtype=float)
    aaa_prices[0] = 5.45
    for t in range(1, n):
        eq = 5.40 + 0.02 * rbob[t - 1]
        aaa_prices[t] = aaa_prices[t - 1] - 0.15 * (aaa_prices[t - 1] - eq) + 0.02 * (rbob[t] - rbob[t - 1]) + rng.normal(0.0, 0.003)

    aaa_ledger = pd.DataFrame([
        {
            "region": "Honolulu_HI",
            "forecast_target_date": d.strftime("%Y-%m-%d"),
            "actual_5d_price": round(float(aaa_prices[i]), 4),
            "data_source_provenance": f"aaa_daily_csv:Honolulu_HI:{d.strftime('%Y-%m-%d')}",
            "actual_generation_timestamp": f"{d.strftime('%Y-%m-%d')}T14:00:00Z",
        }
        for i, d in enumerate(dates)
    ])

    with patch("src.lookup_cache.global_cache.get", return_value=None):
        oos_hnl = _resolve_genuine_oos_retail_series(
            "Honolulu_HI",
            mkt_hnl["date"],
            mkt_hnl["honolulu_hi_retail_gasoline"],
            "honolulu_hi_retail_gasoline",
            mkt_hnl,
            history_df=aaa_ledger,
        )
    assert oos_hnl["source"] == "aaa_daily_observed"
    assert oos_hnl["has_genuine_observations"] is True
    assert oos_hnl["training_series_is_genuine"] is False

    test_df = mkt_hnl.tail(50).reset_index(drop=True)
    last_rbob = float(rbob[-1])
    dummy_model = MagicMock(predict=MagicMock(return_value=np.array([last_rbob + 0.25])))
    multi_h = {
        h: {
            "splits": {
                "test_df": test_df,
                "X_test_hybrid": pd.DataFrame({"f1": np.ones(len(test_df))}),
                "X_test_quant": pd.DataFrame({"f1": np.ones(len(test_df))}),
                "X_live_hybrid": pd.DataFrame({"f1": [1.0]}),
                "X_live_quant": pd.DataFrame({"f1": [1.0]}),
                "live_current_price": last_rbob,
            },
            "model_hybrid": dummy_model,
            "model_quant": dummy_model,
            "predictions_hybrid": pd.Series(test_df["gasoline_rbob"].to_numpy() + 0.02),
            "predictions_quant": pd.Series(test_df["gasoline_rbob"].to_numpy() + 0.02),
            "live_pred_price": last_rbob + 0.25,
            "live_pred_quant_price": last_rbob + 0.25,
        }
        for h in (1, 2, 3, 4, 5)
    }

    fitted_betas = []
    orig_fit = AsymmetricECM.fit

    def spy_fit(self, retail_data, wholesale_series=None, **kw):
        res = orig_fit(self, retail_data, wholesale_series=wholesale_series, **kw)
        fitted_betas.append(float(self.beta))
        return res

    logged_hnl = []
    with patch("src.locations.honolulu.regional.fetch_honolulu_market_data", return_value=mkt_hnl), \
         patch("src.locations.honolulu.regional.get_honolulu_regional_events", return_value=[]), \
         patch("src.locations.runner.train_multi_horizon_models", return_value=multi_h), \
         patch("src.locations.runner.backfill_new_region_history"), \
         patch("src.locations.runner.log_predictions", side_effect=lambda df_in, **kw: logged_hnl.append((df_in.iloc[0].to_dict(), kw))), \
         patch("src.locations.runner.backfill_actual_prices_and_evaluate"), \
         patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0), \
         patch("src.lookup_cache.global_cache.get", return_value=None), \
         patch("src.prediction_logger.read_prediction_history", return_value=aaa_ledger), \
         patch("src.prediction_logger.compute_rolling_scoreboard_metrics", return_value={"total_evaluations": 0}), \
         patch.object(AsymmetricECM, "fit", spy_fit):
        run_regional_pipeline("honolulu_hi", live_pump_price=5.45)

    # Every fitted ECM MUST reflect genuine AAA dynamics (~0.02 slope), NEVER the ~1.0 PADD proxy!
    assert len(fitted_betas) >= 1
    assert all(abs(b) < 0.25 for b in fitted_betas), f"Proxy-trained PADD slope leaked into ECM fit: {fitted_betas}"
    assert len(logged_hnl) == 5

    # Non-cointegrated AAA observations (pure independent trend decoupled from RBOB):
    # production `ecm_model` MUST be disabled (no -ECM- tag, exact 1:1 additive pass-through +$0.25 -> $5.70)
    non_coint_prices = np.linspace(5.20, 5.70, n)
    non_coint_ledger = pd.DataFrame([
        {
            "region": "Honolulu_HI",
            "forecast_target_date": d.strftime("%Y-%m-%d"),
            "actual_5d_price": round(float(non_coint_prices[i]), 4),
            "data_source_provenance": f"aaa_daily_csv:Honolulu_HI:{d.strftime('%Y-%m-%d')}",
            "actual_generation_timestamp": f"{d.strftime('%Y-%m-%d')}T14:00:00Z",
        }
        for i, d in enumerate(dates)
    ])
    logged_noncoint = []
    with patch("src.locations.honolulu.regional.fetch_honolulu_market_data", return_value=mkt_hnl), \
         patch("src.locations.honolulu.regional.get_honolulu_regional_events", return_value=[]), \
         patch("src.locations.runner.train_multi_horizon_models", return_value=multi_h), \
         patch("src.locations.runner.backfill_new_region_history"), \
         patch("src.locations.runner.log_predictions", side_effect=lambda df_in, **kw: logged_noncoint.append((df_in.iloc[0].to_dict(), kw))), \
         patch("src.locations.runner.backfill_actual_prices_and_evaluate"), \
         patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0), \
         patch("src.lookup_cache.global_cache.get", return_value=None), \
         patch("src.prediction_logger.read_prediction_history", return_value=non_coint_ledger), \
         patch("src.prediction_logger.compute_rolling_scoreboard_metrics", return_value={"total_evaluations": 0}):
        run_regional_pipeline("honolulu_hi", live_pump_price=5.45)
    assert len(logged_noncoint) == 5
    for row_nc, kw_nc in logged_noncoint:
        assert "-ECM-" not in str(kw_nc.get("model_version", ""))
        assert float(row_nc["predicted_5d_price"]) == pytest.approx(5.7000, abs=1e-4)

    # Unmarked DataFrame (missing provenance) on primary + secondary anchors -> AsymmetricECM.fit NEVER called!
    mkt_unmarked = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": rbob,
        "cincinnati_oh_retail_gasoline": rbob + 0.90 + 0.05 * np.sin(np.linspace(0, 8 * np.pi, n)),
        "cincinnati_ky_retail_gasoline": rbob + 0.80 + 0.05 * np.cos(np.linspace(0, 8 * np.pi, n)),
    })
    test_unm = mkt_unmarked.tail(40).reset_index(drop=True)
    mh_unm = {
        h: {
            **multi_h[h],
            "splits": {
                **multi_h[h]["splits"],
                "test_df": test_unm,
                "X_test_hybrid": pd.DataFrame({"f1": np.ones(len(test_unm))}),
                "X_test_quant": pd.DataFrame({"f1": np.ones(len(test_unm))}),
            },
            "predictions_hybrid": pd.Series(test_unm["gasoline_rbob"].to_numpy() + 0.01),
            "predictions_quant": pd.Series(test_unm["gasoline_rbob"].to_numpy() + 0.01),
        }
        for h in (1, 2, 3, 4, 5)
    }
    with patch("src.locations.cincinnati.regional.fetch_cincinnati_market_data", return_value=mkt_unmarked), \
         patch("src.locations.cincinnati.regional.get_cincinnati_regional_events", return_value=[]), \
         patch("src.locations.runner.train_multi_horizon_models", return_value=mh_unm), \
         patch("src.locations.runner.backfill_new_region_history"), \
         patch("src.locations.runner.log_predictions"), \
         patch("src.locations.runner.backfill_actual_prices_and_evaluate"), \
         patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0), \
         patch("src.locations.runner.fetch_live_metro_retail_price", return_value={"price": 3.20}), \
         patch("src.prediction_logger.read_prediction_history", return_value=pd.DataFrame()), \
         patch.object(AsymmetricECM, "fit") as spy_unmarked_fit:
        run_regional_pipeline("cincinnati_oh", live_pump_price=3.30)
    spy_unmarked_fit.assert_not_called()


def test_pass3_p1_2_historical_backfill_zero_future_leak_all_four_probes(tmp_path):
    """
    Pass 3 P1-2:
    Perturbing only the final weekly retail observation by +$0.50 (and live_price by +$0.50)
    MUST produce `max_delta == 0.0` across all earlier historical backfill rows for:
    (a) normal genuine EIA with causal bases,
    (b) Honolulu rejected PADD fallback (all historical preds & bases NaN; 0 rows logged),
    (c) genuine EIA with test rows BEFORE the first published observation (pre-first rows NaN,
        dropped before `log_predictions`, 0 leak),
    (d) secondary dual-anchor (`Cincinnati_KY`) in `run_regional_pipeline`.
    """
    from src.prediction_logger import backfill_new_region_history

    rng = np.random.default_rng(312)
    dates = pd.bdate_range("2026-06-01", periods=60)
    rbob = 2.40 + np.cumsum(rng.normal(0.0, 0.015, len(dates)))
    mon_dts = [d for d in dates if d.weekday() == 0]

    # (a) Normal genuine EIA with causal bases
    eia_a = {d.strftime("%Y-%m-%d"): round(float(rbob[dates.get_loc(d)] + 0.90), 4) for d in mon_dts}
    eia_a_pert = dict(eia_a)
    last_mon_a = mon_dts[-1]
    eia_a_pert[last_mon_a.strftime("%Y-%m-%d")] = round(eia_a_pert[last_mon_a.strftime("%Y-%m-%d")] + 0.50, 4)

    test_dates_a = pd.Series(dates[-15:])
    rbob_t = pd.Series(rbob[-15:])
    dh = np.full(15, 0.02)
    dq = np.full(15, 0.01)

    def _run_probe_a(dmap, lp):
        mf = MagicMock()
        mf.fetch_series_history.side_effect = lambda sid: dmap if sid == "GASREGWOH" else {}
        mkt = pd.DataFrame({"date": dates, "gasoline_rbob": rbob})
        attach_retail_history_column(mkt, "cincinnati_oh_retail_gasoline", get_regional_retail_history("Cincinnati_OH", dates, live_price=lp, feed=mf))
        oos = _resolve_genuine_oos_retail_series("Cincinnati_OH", mkt["date"], mkt["cincinnati_oh_retail_gasoline"], "cincinnati_oh_retail_gasoline", mkt)
        with patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0):
            return _evaluate_historical_ecm_and_oos_maes(
                "Cincinnati_OH", 5, test_dates_a, rbob_t, dh, dq,
                mkt["cincinnati_oh_retail_gasoline"].iloc[-15:].reset_index(drop=True),
                1.0, False, oos, None, None,
            )

    hp_a0, hq_a0, _ = _run_probe_a(eia_a, 3.30)
    hp_a1, hq_a1, _ = _run_probe_a(eia_a_pert, 3.80)
    last_pub_a = compute_eia_weekly_publication_date(last_mon_a)
    earlier_a = (pd.to_datetime(test_dates_a).dt.normalize() < last_pub_a).to_numpy(dtype=bool)
    assert int(earlier_a.sum()) >= 10
    assert float(np.max(np.abs(hp_a0.to_numpy()[earlier_a] - hp_a1.to_numpy()[earlier_a]))) == 0.0
    assert float(np.max(np.abs(hq_a0.to_numpy()[earlier_a] - hq_a1.to_numpy()[earlier_a]))) == 0.0

    # (b) Honolulu rejected PADD fallback -> ALL 15 rows strictly NaN, 0 rows logged by backfill_new_region_history
    padd_b = {d.strftime("%Y-%m-%d"): round(float(3.90 + 0.02 * i), 4) for i, d in enumerate(mon_dts)}
    padd_b_pert = dict(padd_b)
    padd_b_pert[mon_dts[-1].strftime("%Y-%m-%d")] = round(padd_b_pert[mon_dts[-1].strftime("%Y-%m-%d")] + 0.50, 4)

    def _run_probe_b(dmap, lp):
        mf = MagicMock()
        mf.fetch_series_history.side_effect = lambda sid: {} if sid == "GASREGWHI" else dmap
        mkt = pd.DataFrame({"date": dates, "gasoline_rbob": rbob})
        attach_retail_history_column(mkt, "honolulu_hi_retail_gasoline", get_regional_retail_history("Honolulu_HI", dates, live_price=lp, feed=mf))
        with patch("src.lookup_cache.global_cache.get", return_value=None):
            oos = _resolve_genuine_oos_retail_series("Honolulu_HI", mkt["date"], mkt["honolulu_hi_retail_gasoline"], "honolulu_hi_retail_gasoline", mkt)
        with patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0):
            return _evaluate_historical_ecm_and_oos_maes(
                "Honolulu_HI", 5, test_dates_a, rbob_t, dh, dq,
                mkt["honolulu_hi_retail_gasoline"].iloc[-15:].reset_index(drop=True),
                1.0, False, oos, None, None,
            )

    hp_b0, hq_b0, _ = _run_probe_b(padd_b, 5.45)
    hp_b1, hq_b1, _ = _run_probe_b(padd_b_pert, 5.95)
    assert hp_b0.isna().all() and hp_b1.isna().all()
    assert hq_b0.isna().all() and hq_b1.isna().all()

    with patch("src.prediction_logger.HISTORY_CSV_PATH", str(tmp_path / "hist.csv")), \
         patch("src.prediction_logger.log_predictions") as spy_log_b, \
         patch("src.prediction_logger.backfill_actual_prices_and_evaluate") as spy_eval_b:
        n_b = backfill_new_region_history(
            test_dates=test_dates_a,
            base_prices=pd.Series(np.nan, index=test_dates_a.index),
            predicted_prices=hp_b0,
            region="Honolulu_HI",
            model_version="v1.6-Ipatieff-HonoluluHI-Ridge",
            forecast_horizon_days=5,
            quant_baseline_prices=hq_b0,
        )
    assert n_b == 0
    spy_log_b.assert_not_called()
    spy_eval_b.assert_not_called()

    # (c) Genuine EIA before first published observation -> pre-first row NaN (zero bfill/live_price leak)
    # Only include the last 3 Mondays so the first rows of the 15-day test window precede the first published EIA obs!
    late_mons_c = mon_dts[-3:]
    first_pub_c = compute_eia_weekly_publication_date(late_mons_c[0])
    last_pub_c = compute_eia_weekly_publication_date(late_mons_c[-1])
    eia_c = {d.strftime("%Y-%m-%d"): round(float(3.20 + 0.05 * i), 4) for i, d in enumerate(late_mons_c)}
    eia_c_pert = dict(eia_c)
    eia_c_pert[late_mons_c[-1].strftime("%Y-%m-%d")] = round(eia_c_pert[late_mons_c[-1].strftime("%Y-%m-%d")] + 0.50, 4)

    test_dates_c = pd.Series(dates[-18:-3])  # starts BEFORE first_pub_c!
    pre_first_mask = (pd.to_datetime(test_dates_c).dt.normalize() < first_pub_c).to_numpy(dtype=bool)
    between_mask = (
        (pd.to_datetime(test_dates_c).dt.normalize() >= first_pub_c)
        & (pd.to_datetime(test_dates_c).dt.normalize() < last_pub_c)
    ).to_numpy(dtype=bool)
    assert int(pre_first_mask.sum()) >= 1
    assert int(between_mask.sum()) >= 1

    def _run_probe_c(dmap, lp):
        mf = MagicMock()
        mf.fetch_series_history.side_effect = lambda sid: dmap if sid == "GASREGWOH" else {}
        mkt = pd.DataFrame({"date": dates, "gasoline_rbob": rbob})
        attach_retail_history_column(mkt, "cincinnati_oh_retail_gasoline", get_regional_retail_history("Cincinnati_OH", dates, live_price=lp, feed=mf))
        oos = _resolve_genuine_oos_retail_series("Cincinnati_OH", mkt["date"], mkt["cincinnati_oh_retail_gasoline"], "cincinnati_oh_retail_gasoline", mkt)
        with patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0):
            hp, hq, _ = _evaluate_historical_ecm_and_oos_maes(
                "Cincinnati_OH", 5, test_dates_c, pd.Series(rbob[-18:-3]), dh, dq,
                mkt["cincinnati_oh_retail_gasoline"].iloc[-18:-3].reset_index(drop=True),
                1.0, False, oos, None, None,
            )
        cb = oos["causal_base_by_date"].reindex(pd.to_datetime(test_dates_c).dt.normalize())
        return hp, hq, pd.Series(cb.to_numpy(dtype=float), index=test_dates_c.index)

    hp_c0, hq_c0, cb_c0 = _run_probe_c(eia_c, 3.30)
    hp_c1, hq_c1, cb_c1 = _run_probe_c(eia_c_pert, 3.80)
    assert hp_c0.to_numpy()[pre_first_mask].size >= 1 and np.isnan(hp_c0.to_numpy()[pre_first_mask]).all()
    assert np.isnan(hp_c1.to_numpy()[pre_first_mask]).all()
    assert np.isnan(cb_c0.to_numpy()[pre_first_mask]).all()
    assert float(np.max(np.abs(hp_c0.to_numpy()[between_mask] - hp_c1.to_numpy()[between_mask]))) == 0.0
    assert float(np.max(np.abs(hq_c0.to_numpy()[between_mask] - hq_c1.to_numpy()[between_mask]))) == 0.0

    # Verify backfill_new_region_history drops the pre-first NaN rows and logs ONLY finite rows
    logged_dfs_c = []
    with patch("src.prediction_logger.HISTORY_CSV_PATH", str(tmp_path / "hist_c.csv")), \
         patch("src.prediction_logger.log_predictions", side_effect=lambda df_in, **kw: (logged_dfs_c.append(df_in.copy()), len(df_in))[1]), \
         patch("src.prediction_logger.backfill_actual_prices_and_evaluate"):
        n_c = backfill_new_region_history(
            test_dates=test_dates_c,
            base_prices=cb_c0,
            predicted_prices=hp_c0,
            region="Cincinnati_OH",
            model_version="v1.6-Ipatieff-CincinnatiOH-Ridge",
            forecast_horizon_days=5,
            quant_baseline_prices=hq_c0,
        )
    assert n_c == int((~pre_first_mask).sum())
    assert len(logged_dfs_c) == 1
    assert logged_dfs_c[0]["current_price"].notna().all()
    assert logged_dfs_c[0]["predicted_5d_price"].notna().all()

    # (d) Secondary anchor (`Cincinnati_KY` in `run_regional_pipeline`) with pre-first-observation EIA rows
    captured_sec = {}

    def _run_probe_d(ky_map, ky_lp, label):
        mf_oh = MagicMock()
        mf_oh.fetch_series_history.side_effect = lambda sid: eia_a if sid == "GASREGWOH" else {}
        mf_ky = MagicMock()
        mf_ky.fetch_series_history.side_effect = lambda sid: ky_map if sid == "GASREGWMW" else {}
        mkt = pd.DataFrame({"date": dates, "gasoline_rbob": rbob})
        attach_retail_history_column(mkt, "cincinnati_oh_retail_gasoline", get_regional_retail_history("Cincinnati_OH", dates, live_price=3.30, feed=mf_oh))
        attach_retail_history_column(mkt, "cincinnati_ky_retail_gasoline", get_regional_retail_history("Cincinnati_KY", dates, live_price=ky_lp, feed=mf_ky))
        test_sub = mkt.iloc[-18:-3].reset_index(drop=True)
        dummy_m = MagicMock(predict=MagicMock(return_value=np.array([float(rbob[-1]) + 0.01])))
        mh = {
            5: {
                "splits": {
                    "test_df": test_sub,
                    "X_test_hybrid": pd.DataFrame({"f1": np.ones(len(test_sub))}),
                    "X_test_quant": pd.DataFrame({"f1": np.ones(len(test_sub))}),
                    "X_live_hybrid": pd.DataFrame({"f1": [1.0]}),
                    "X_live_quant": pd.DataFrame({"f1": [1.0]}),
                    "live_current_price": float(rbob[-1]),
                },
                "model_hybrid": dummy_m,
                "model_quant": dummy_m,
                "predictions_hybrid": pd.Series(test_sub["gasoline_rbob"].to_numpy() + 0.02),
                "predictions_quant": pd.Series(test_sub["gasoline_rbob"].to_numpy() + 0.01),
                "live_pred_price": float(rbob[-1]) + 0.02,
                "live_pred_quant_price": float(rbob[-1]) + 0.01,
            }
        }

        def spy_bf(**kw):
            if kw.get("region") == "Cincinnati_KY":
                captured_sec[label] = (
                    pd.Series(kw["base_prices"]).to_numpy(dtype=float),
                    pd.Series(kw["predicted_prices"]).to_numpy(dtype=float),
                )
            return 0

        with patch("src.locations.cincinnati.regional.fetch_cincinnati_market_data", return_value=mkt), \
             patch("src.locations.cincinnati.regional.get_cincinnati_regional_events", return_value=[]), \
             patch("src.locations.runner.train_multi_horizon_models", return_value=mh), \
             patch("src.locations.runner.backfill_new_region_history", side_effect=spy_bf), \
             patch("src.locations.runner.log_predictions"), \
             patch("src.locations.runner.backfill_actual_prices_and_evaluate"), \
             patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0), \
             patch("src.locations.runner.fetch_live_metro_retail_price", return_value={"price": ky_lp}), \
             patch("src.prediction_logger.read_prediction_history", return_value=pd.DataFrame()):
            run_regional_pipeline("cincinnati_oh", live_pump_price=3.30)

    _run_probe_d(eia_c, 3.20, "clean")
    _run_probe_d(eia_c_pert, 3.70, "pert")
    sec_b0, sec_p0 = captured_sec["clean"]
    sec_b1, sec_p1 = captured_sec["pert"]
    assert np.isnan(sec_b0[pre_first_mask]).all() and np.isnan(sec_b1[pre_first_mask]).all()
    assert np.isnan(sec_p0[pre_first_mask]).all() and np.isnan(sec_p1[pre_first_mask]).all()
    assert float(np.max(np.abs(sec_b0[between_mask] - sec_b1[between_mask]))) == 0.0
    assert float(np.max(np.abs(sec_p0[between_mask] - sec_p1[between_mask]))) == 0.0


def test_pass3_p1_3_legacy_cache_broader_fred_snapshot_and_incomplete_provenance_rejected(tmp_path):
    """
    Pass 3 P1-3:
    1. Legacy `lookup_cache` entries without verified companion `eia_retail_series_meta_*`
       (reproducing the checkout's 4 cached EIA keys in an isolated temp cache) are tagged
       `is_unverified_legacy_cache=True` and rejected by OOS collector, `get_regional_retail_history()`,
       and `get_retail_price_for_date()`.
    2. All 6 `BROADER_GEOGRAPHY_FRED_FALLBACKS` and `eia_retail_vintages.json` snapshot fallbacks
       return `None` from `get_retail_price_for_date()` and are never logged as actuals by
       `backfill_actual_prices_and_evaluate()`.
    3. `lookup_retail_history_provenance()` rejects incomplete provenance dicts (including
       `{"raw_observed_prices": ...}` without `retail_source`, `region`, and bool `is_proxy_or_fallback`)
       and yields 0 accepted OOS targets.
    """
    from src.eia_retail_feed import (
        BROADER_GEOGRAPHY_FRED_FALLBACKS,
        lookup_retail_history_provenance,
    )
    from src.prediction_logger import backfill_actual_prices_and_evaluate

    # 1. Legacy lookup_cache entries (reproducing the checkout's 4 Sept 22 cached keys in isolated dict)
    legacy_cache = {
        "eia_retail_series_GASREGW01C": {"2026-09-22": 3.11},
        "eia_retail_series_GASREGWFL": {"2026-09-22": 3.20},
        "eia_retail_series_GASREGWMW": {"2026-09-22": 3.07},
        "eia_retail_series_GASREGWSF": {"2026-09-22": 4.77},
    }
    sept_dates = pd.bdate_range("2026-09-14", "2026-09-28")
    with patch.dict(os.environ, {"TESTING": "1", "TEST_EIA_FORCE": "1", "EIA_API_KEY": ""}), \
         patch("src.lookup_cache.global_cache.get", side_effect=lambda k, **kw: legacy_cache.get(k)), \
         patch("src.lookup_cache.global_cache.set"), \
         patch("src.eia_api_client.get_eia_client", side_effect=RuntimeError("offline")), \
         patch("urllib.request.urlopen", side_effect=OSError("offline")):
        feed_leg = EIARetailFeed()
        for reg, sid in (
            ("Charlotte_NC", "GASREGW01C"),
            ("Port_St_Lucie_FL", "GASREGWFL"),
            ("Tulsa_OK", "GASREGWMW"),
            ("Oakland_CA", "GASREGWSF"),
        ):
            _, meta = feed_leg.fetch_series_history_with_metadata(sid)
            assert meta["is_unverified_legacy_cache"] is True
            assert meta["actual_source"] == "legacy_lookup_cache_unverified"
            assert feed_leg.get_retail_price_for_date(reg, "2026-09-22") is None
            obs, _, src = get_observed_regional_retail_observations_with_metadata(
                reg, sept_dates, feed=feed_leg, include_cached_aaa=False
            )
            assert obs == {}
            assert src == "none"
            hist_s = get_regional_retail_history(reg, sept_dates, live_price=3.20, feed=feed_leg)
            assert hist_s.attrs["retail_history_meta"]["is_proxy_or_fallback"] is True
            assert hist_s.attrs["retail_history_meta"]["is_unverified_legacy_cache"] is True
            assert hist_s.attrs["retail_history_meta"]["raw_observed_prices"] == {}

    # Positive control: verified companion metadata IS accepted
    verified_cache = {
        "eia_retail_series_GASREGWMW": {"2026-09-21": 3.07},
        "eia_retail_series_meta_GASREGWMW": {
            "actual_source": "eia_api_v2",
            "actual_series_id": "EMM_EPMR_PTE_R20_DPG",
            "is_broader_geography_fallback": False,
            "is_snapshot_fallback": False,
        },
    }
    with patch.dict(os.environ, {"TESTING": "1", "TEST_EIA_FORCE": "1", "EIA_API_KEY": ""}), \
         patch("src.lookup_cache.global_cache.get", side_effect=lambda k, **kw: verified_cache.get(k)), \
         patch("src.lookup_cache.global_cache.set"):
        feed_ok = EIARetailFeed()
        _, meta_ok = feed_ok.fetch_series_history_with_metadata("GASREGWMW")
        assert meta_ok["is_unverified_legacy_cache"] is False
        assert feed_ok.get_retail_price_for_date("Tulsa_OK", "2026-09-21") == pytest.approx(3.07, abs=1e-4)

    # 2. All 6 BROADER_GEOGRAPHY_FRED_FALLBACKS + snapshot fallback rejected by get_retail_price_for_date
    #    and NOT logged as actuals by backfill_actual_prices_and_evaluate()
    assert len(BROADER_GEOGRAPHY_FRED_FALLBACKS) == 6
    broader_region_cases = [
        ("Boston_MA", "GASREGW01A", "GASREGECW"),
        ("Newark_DE", "GASREGW01B", "GASREGECW"),
        ("Charlotte_NC", "GASREGW01C", "GASREGECW"),
        ("Boston_ULSD", "GASDESW01A", "GASDESECW"),
        ("Newark_ULSD", "GASDESW01B", "GASDESECW"),
        ("Charlotte_ULSD", "GASDESW01C", "GASDESECW"),
    ]
    for reg, req_sid, fred_sid in broader_region_cases:
        assert (req_sid, fred_sid) in BROADER_GEOGRAPHY_FRED_FALLBACKS
        fred_csv = f"observation_date,{fred_sid}\n2026-09-07,3.35\n2026-09-14,3.39\n".encode("utf-8")

        def _make_fred_urlopen(expected_sid, payload):
            def _u(req, timeout=8):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if "fred.stlouisfed.org" in url and f"id={expected_sid}" in url:
                    r = MagicMock()
                    r.status = 200
                    r.read.return_value = payload
                    r.__enter__.return_value = r
                    return r
                raise OSError("EIA unavailable")
            return _u

        feed_bg = EIARetailFeed()
        with patch.dict(os.environ, {"TESTING": "1", "TEST_EIA_FORCE": "1", "EIA_API_KEY": ""}), \
             patch("src.lookup_cache.global_cache.get", return_value=None), \
             patch("src.lookup_cache.global_cache.set"), \
             patch("src.eia_api_client.get_eia_client", side_effect=RuntimeError("no v2")), \
             patch("urllib.request.urlopen", side_effect=_make_fred_urlopen(fred_sid, fred_csv)), \
             patch.object(feed_bg, "load_eia_retail_vintages", return_value=[]):
            assert feed_bg.get_retail_price_for_date(reg, "2026-09-14") is None

    # End-to-end backfill_actual_prices_and_evaluate() must leave actual_5d_price as NaN for
    # broader-geography FRED fallback, snapshot fallback, and unverified legacy cache
    csv_file = tmp_path / "p1_3_history.csv"
    pd.DataFrame([
        {
            "forecast_id": "newark_bg",
            "log_timestamp": "2026-09-08 06:00:00",
            "forecast_target_date": "2026-09-14",
            "forecast_horizon_days": 5,
            "region": "Newark_DE",
            "model_version": "v1.6-Ipatieff",
            "run_type": "LIVE_PROSPECTIVE",
            "current_base_price": 3.30,
            "predicted_5d_price": 3.32,
            "predicted_direction": "UP",
            "actual_5d_price": np.nan,
            "actual_direction": "",
            "error_dollars": np.nan,
            "directional_hit": np.nan,
            "within_95ci_hit": np.nan,
            "prediction_lower_95ci": 3.10,
            "prediction_upper_95ci": 3.55,
            "data_source_provenance": "",
            "is_retroactive_backtest": False,
        },
        {
            "forecast_id": "tulsa_legacy",
            "log_timestamp": "2026-09-16 06:00:00",
            "forecast_target_date": "2026-09-22",
            "forecast_horizon_days": 5,
            "region": "Tulsa_OK",
            "model_version": "v1.6-Ipatieff",
            "run_type": "LIVE_PROSPECTIVE",
            "current_base_price": 3.05,
            "predicted_5d_price": 3.08,
            "predicted_direction": "UP",
            "actual_5d_price": np.nan,
            "actual_direction": "",
            "error_dollars": np.nan,
            "directional_hit": np.nan,
            "within_95ci_hit": np.nan,
            "prediction_lower_95ci": 2.85,
            "prediction_upper_95ci": 3.30,
            "data_source_provenance": "",
            "is_retroactive_backtest": False,
        },
    ]).to_csv(csv_file, index=False)

    snap_vintages = [{"valid_date": "2026-09-14", "regional_retail_prices": {"Newark_DE": 3.36}}]
    feed_eval = EIARetailFeed()
    with patch.dict(os.environ, {"TESTING": "1", "TEST_EIA_FORCE": "1", "EIA_API_KEY": ""}), \
         patch("src.lookup_cache.global_cache.get", side_effect=lambda k, **kw: legacy_cache.get(k)), \
         patch("src.lookup_cache.global_cache.set"), \
         patch("src.eia_api_client.get_eia_client", side_effect=RuntimeError("offline")), \
         patch("urllib.request.urlopen", side_effect=OSError("offline")), \
         patch.object(feed_eval, "load_eia_retail_vintages", return_value=snap_vintages):
        assert feed_eval.get_retail_price_for_date("Newark_DE", "2026-09-14") is None
        updated = backfill_actual_prices_and_evaluate(
            eia_feed_override=feed_eval, csv_path=str(csv_file), force_eval=True
        )
    assert updated["actual_5d_price"].isna().all()

    # 3. Incomplete provenance dicts rejected by lookup_retail_history_provenance() -> 0 OOS targets
    bad_metas = [
        {"raw_observed_prices": {"2026-09-07": 3.50, "2026-09-14": 3.55}},
        {"retail_source": "", "region": "Cincinnati_OH", "is_proxy_or_fallback": False},
        {"retail_source": "eia_weekly_filled", "region": "Cincinnati_OH"},
        {"retail_source": "eia_weekly_filled", "is_proxy_or_fallback": False},
        {"retail_source": "eia_weekly_filled", "region": "Cincinnati_OH", "is_proxy_or_fallback": "False"},
        {"retail_source": "explicit_test_observed", "region": "Newark_DE"},
    ]
    for bm in bad_metas:
        s_bad = pd.Series([3.40, 3.45, 3.50], index=range(3))
        s_bad.attrs["retail_history_meta"] = bm
        assert lookup_retail_history_provenance("Cincinnati_OH", series=s_bad) is None

    mkt_bad_prov = pd.DataFrame({
        "date": pd.bdate_range("2026-09-07", periods=10),
        "gasoline_rbob": np.full(10, 2.40),
        "cincinnati_oh_retail_gasoline": np.linspace(3.40, 3.55, 10),
    })
    mkt_bad_prov.attrs["retail_history_provenance"] = {
        "cincinnati_oh_retail_gasoline": {"raw_observed_prices": {"2026-09-07": 3.40, "2026-09-14": 3.50}}
    }
    oos_bad = _resolve_genuine_oos_retail_series(
        "Cincinnati_OH",
        mkt_bad_prov["date"],
        mkt_bad_prov["cincinnati_oh_retail_gasoline"],
        "cincinnati_oh_retail_gasoline",
        mkt_bad_prov,
    )
    assert oos_bad["has_genuine_observations"] is False
    assert oos_bad["training_series_is_genuine"] is False
    assert oos_bad["source"] == "missing_provenance_rejected"
    assert int(oos_bad["observed_target_by_date"].notna().sum()) == 0


def test_pass3_p1_4_audit_replay_backward_only_matching_and_closed_loop_feedback():
    """
    Pass 3 P1-4:
    1. `_match_national_backward_only()` strictly matches each regional row to the latest
       National issuance with `nat.log_timestamp <= reg.log_timestamp` (never a later intraday
       revision) and honestly reports unmatched regional rows.
    2. `_replay_causal_remediation(..., closed_loop_feedback=True)` feeds remediated predictions,
       quant baselines, and recomputed directional hits back into the rolling scoreboard so later
       origins evaluate against remediated prior predictions rather than un-remediated history.
    """
    from scripts.audit_issue_900_regional_remediation import (
        _match_national_backward_only,
        _replay_causal_remediation,
    )

    # 1. Intraday backward-only timestamp matching (Nov 14 reproduction)
    nat_df = pd.DataFrame([
        {
            "log_timestamp": "2026-11-14 02:36:06",
            "forecast_target_date": "2026-11-18",
            "forecast_horizon_days": 3,
            "current_base_price": 2.40,
            "predicted_5d_price": 2.45,  # +$0.05 (early issuance)
        },
        {
            "log_timestamp": "2026-11-14 18:50:50",
            "forecast_target_date": "2026-11-18",
            "forecast_horizon_days": 3,
            "current_base_price": 2.40,
            "predicted_5d_price": 2.20,  # -$0.20 (later intraday revision — MUST NOT leak!)
        },
    ])
    reg_df = pd.DataFrame([
        {
            "forecast_id": "reg_too_early",
            "log_timestamp": "2026-11-14 01:00:00",  # before any National issuance -> unmatched!
            "forecast_target_date": "2026-11-18",
            "forecast_horizon_days": 3,
            "current_base_price": 3.10,
            "predicted_5d_price": 3.12,
            "actual_5d_price": 3.15,
        },
        {
            "forecast_id": "reg_morning",
            "log_timestamp": "2026-11-14 02:43:59",  # MUST match 02:36:06 (+0.05), NOT 18:50:50!
            "forecast_target_date": "2026-11-18",
            "forecast_horizon_days": 3,
            "current_base_price": 3.10,
            "predicted_5d_price": 3.12,
            "actual_5d_price": 3.15,
        },
        {
            "forecast_id": "reg_evening",
            "log_timestamp": "2026-11-14 18:56:23",  # matches 18:50:50 (-0.20)
            "forecast_target_date": "2026-11-18",
            "forecast_horizon_days": 3,
            "current_base_price": 3.10,
            "predicted_5d_price": 3.00,
            "actual_5d_price": 3.15,
        },
    ])
    matched, unmatched = _match_national_backward_only(reg_df, nat_df)
    assert unmatched == 1
    assert len(matched) == 2
    assert list(matched["forecast_id"]) == ["reg_morning", "reg_evening"]
    assert float(matched.loc[0, "whl_delta"]) == pytest.approx(+0.05, abs=1e-6)
    assert float(matched.loc[1, "whl_delta"]) == pytest.approx(-0.20, abs=1e-6)
    assert (matched["nat_log_ts"] <= matched["reg_log_ts"]).all()

    # 2. Closed-loop feedback replay diverges from static-history replay once remediated rows mature:
    # Build 12 early severely degraded prod rows (Honolulu_HI, where remediation replaces degraded ECM
    # with accurate additive pass-through) followed by a later row whose prior 14d scoreboard is now
    # healthy under closed-loop feedback vs still degraded under static-history replay!
    rows = []
    for i in range(12):
        orig_d = pd.Timestamp("2026-11-01") + pd.Timedelta(days=i)
        tgt_d = orig_d + pd.Timedelta(days=1)
        rows.append({
            "forecast_id": f"fb_{i}",
            "log_timestamp": f"{orig_d.strftime('%Y-%m-%d')} 04:00:00",
            "forecast_target_date": tgt_d.strftime("%Y-%m-%d"),
            "forecast_horizon_days": 1,
            "region": "Honolulu_HI",
            "model_version": "v1.6-Ipatieff",
            "run_type": "LIVE_PROSPECTIVE",
            "current_base_price": 5.40,
            "predicted_5d_price": 5.60,       # Severe prod error ($0.20 vs naive $0.05)
            "quant_baseline_5d_price": 5.60,
            "actual_5d_price": 5.45,          # Actual moved +$0.05
            "error_dollars": 0.15,
            "directional_hit": 1.0,
            "within_95ci_hit": 1.0,
            "data_source_provenance": f"aaa_daily_csv:Honolulu_HI:{tgt_d.strftime('%Y-%m-%d')}",
            "is_retroactive_backtest": False,
        })
    # Day 15 origin (after all 12 rows matured <= 2026-11-14)
    rows.append({
        "forecast_id": "fb_late",
        "log_timestamp": "2026-11-15 04:00:00",
        "forecast_target_date": "2026-11-16",
        "forecast_horizon_days": 1,
        "region": "Honolulu_HI",
        "model_version": "v1.6-Ipatieff",
        "run_type": "LIVE_PROSPECTIVE",
        "current_base_price": 5.40,
        "predicted_5d_price": 5.60,
        "quant_baseline_5d_price": 5.60,
        "actual_5d_price": 5.45,
        "error_dollars": 0.15,
        "directional_hit": 1.0,
        "within_95ci_hit": 1.0,
        "data_source_provenance": "aaa_daily_csv:Honolulu_HI:2026-11-16",
        "is_retroactive_backtest": False,
    })
    full_fb_df = pd.DataFrame(rows)
    matched_fb = full_fb_df.copy()
    matched_fb["ledger_idx"] = matched_fb.index
    matched_fb["origin_date"] = pd.to_datetime(matched_fb["log_timestamp"]).dt.strftime("%Y-%m-%d")
    matched_fb["reg_log_ts"] = pd.to_datetime(matched_fb["log_timestamp"])
    matched_fb["add_pred"] = 5.45  # Exact additive pass-through matches actual ($0.00 error!)

    static_preds, _ = _replay_causal_remediation(matched_fb, full_fb_df, "Honolulu_HI", closed_loop_feedback=False)
    fb_preds, _ = _replay_causal_remediation(matched_fb, full_fb_df, "Honolulu_HI", closed_loop_feedback=True)

    # Under static-history replay, Day 15 still sees the 12 un-remediated degraded rows -> shrinks 5.45 toward 5.40!
    # Under closed-loop feedback replay, Day 15 sees the 12 remediated $0.00-error rows -> keeps full 5.45!
    assert static_preds[-1] < 5.44
    assert fb_preds[-1] == pytest.approx(5.45, abs=1e-4)


def test_pass3_p2_5_aaa_intraday_utc_timestamp_precision():
    """
    Pass 3 P2-5:
    AAA timestamp comparisons MUST preserve intraday UTC precision (no `.normalize()` before
    `<= as_of_cutoff`):
    - An AAA ledger row or cached CSV with timestamp `2026-09-08T22:00:00Z` is REJECTED under
      `as_of_cutoff="2026-09-08T08:00:00Z"` and ACCEPTED under `"2026-09-08T23:00:00Z"`.
    - Date-only cutoffs (`"2026-09-08"` or normalized `pd.Timestamp("2026-09-08")`) treat the
      cutoff as end-of-day UTC (`23:59:59.999999`) for daily caller compatibility.
    """
    from datetime import datetime

    aaa_dates = pd.bdate_range("2026-09-07", "2026-09-10")
    csv_sep8 = (
        "State-Name,State-Abbreviation,Metro-Name,Regular,Mid-Grade,Premium,Diesel,Currency,Unit,Date\n"
        "Hawaii,HI,Honolulu,4.650,4.890,5.090,5.240,U.S Dollar,US Gallon,2026-09-08\n"
    )
    fake_cache = {
        "aaa_daily_csv_table_2026-09-08": {
            "date": "2026-09-08",
            "csv_text": csv_sep8,
            "fetched_at": "2026-09-08T22:00:00Z",
        },
        "aaa_daily_csv_table_2026-09-09": {
            "date": "2026-09-09",
            "csv_text": csv_sep8.replace("2026-09-08", "2026-09-09"),
            "fetched_at": "2026-09-09T18:00:00-05:00",  # == 2026-09-09T23:00:00Z
        },
    }
    with patch("src.lookup_cache.global_cache.get", side_effect=lambda k, **kw: fake_cache.get(k)):
        obs_early, _, _ = get_observed_regional_retail_observations_with_metadata(
            "Honolulu_HI", aaa_dates, include_cached_aaa=True, as_of_cutoff="2026-09-08T08:00:00Z"
        )
        obs_early_dt, _, _ = get_observed_regional_retail_observations_with_metadata(
            "Honolulu_HI", aaa_dates, include_cached_aaa=True, as_of_cutoff=datetime(2026, 9, 8, 8, 0, 0)
        )
        obs_late, _, _ = get_observed_regional_retail_observations_with_metadata(
            "Honolulu_HI", aaa_dates, include_cached_aaa=True, as_of_cutoff="2026-09-08T23:00:00Z"
        )
        obs_date_only, _, _ = get_observed_regional_retail_observations_with_metadata(
            "Honolulu_HI", aaa_dates, include_cached_aaa=True, as_of_cutoff="2026-09-08"
        )
        obs_ts_norm, _, _ = get_observed_regional_retail_observations_with_metadata(
            "Honolulu_HI", aaa_dates, include_cached_aaa=True, as_of_cutoff=pd.Timestamp("2026-09-08")
        )
        obs_tz_reject, _, _ = get_observed_regional_retail_observations_with_metadata(
            "Honolulu_HI", aaa_dates, include_cached_aaa=True, as_of_cutoff="2026-09-09T20:00:00Z"
        )
    assert "2026-09-08" not in obs_early
    assert "2026-09-08" not in obs_early_dt
    assert obs_late["2026-09-08"] == pytest.approx(4.650, abs=1e-4)
    assert obs_date_only["2026-09-08"] == pytest.approx(4.650, abs=1e-4)
    assert obs_ts_norm["2026-09-08"] == pytest.approx(4.650, abs=1e-4)
    assert "2026-09-09" not in obs_tz_reject  # 18:00-05:00 == 23:00Z > 20:00Z

    # Ledger row with actual_generation_timestamp="2026-09-08T22:00:00Z"
    ledger_df = pd.DataFrame([
        {
            "region": "Honolulu_HI",
            "forecast_target_date": "2026-09-08",
            "actual_5d_price": 4.710,
            "data_source_provenance": "aaa_daily_csv:Honolulu_HI:2026-09-08",
            "actual_generation_timestamp": "2026-09-08T22:00:00Z",
        }
    ])
    with patch("src.lookup_cache.global_cache.get", return_value=None):
        led_early, _, _ = get_observed_regional_retail_observations_with_metadata(
            "Honolulu_HI", aaa_dates, include_cached_aaa=True, history_df=ledger_df, as_of_cutoff="2026-09-08T08:00:00Z"
        )
        led_late, _, _ = get_observed_regional_retail_observations_with_metadata(
            "Honolulu_HI", aaa_dates, include_cached_aaa=True, history_df=ledger_df, as_of_cutoff="2026-09-08T23:00:00Z"
        )
        led_daily, _, _ = get_observed_regional_retail_observations_with_metadata(
            "Honolulu_HI", aaa_dates, include_cached_aaa=True, history_df=ledger_df, as_of_cutoff="2026-09-08"
        )
    assert "2026-09-08" not in led_early
    assert led_late["2026-09-08"] == pytest.approx(4.710, abs=1e-4)
    assert led_daily["2026-09-08"] == pytest.approx(4.710, abs=1e-4)


def test_pass3_p2_6_missing_quant_history_zero_error_persistence_guardrail():
    """
    Pass 3 P2-6:
    End-to-end `compute_rolling_scoreboard_metrics()` -> `apply_live_skill_guardrail(..., adaptive_persistence_alpha=True)`
    with 12 evaluated rows, `naive_persistence_mae=0.0`, `mae_dollars=0.08`, and all
    `quant_baseline_5d_price=NaN` (`quant_compared_evaluations=0`) MUST NOT treat fallback
    `quant_baseline_mae=0.0` as genuine quant history; MUST trigger 90% persistence blending
    (`effective_uplift_pct == -100.0`, `effective_guardrail_alpha == 0.90`).
    """
    from src.prediction_logger import compute_rolling_scoreboard_metrics

    rows = pd.DataFrame([
        {
            "forecast_id": f"noq_{i}",
            "log_timestamp": f"2026-11-{i + 1:02d} 04:00:00",
            "forecast_target_date": f"2026-11-{i + 6:02d}",
            "forecast_horizon_days": 5,
            "region": "Cincinnati_OH",
            "model_version": "v1.6-Ipatieff",
            "run_type": "LIVE_PROSPECTIVE",
            "current_base_price": 3.00,
            "predicted_5d_price": 3.08,
            "quant_baseline_5d_price": np.nan,
            "actual_5d_price": 3.00,
            "error_dollars": 0.08,
            "directional_hit": 0.0,
            "within_95ci_hit": 1.0,
            "data_source_provenance": "eia_retail_feed:Cincinnati_OH",
            "is_retroactive_backtest": False,
        }
        for i in range(12)
    ])
    sb = compute_rolling_scoreboard_metrics(
        window_days=30, region="Cincinnati_OH", include_retroactive=False, df=rows, as_of_date="2026-11-30"
    )
    assert sb["total_evaluations"] == 12
    assert sb["quant_compared_evaluations"] == 0
    assert sb["naive_persistence_mae"] == 0.0
    assert sb["mae_dollars"] == pytest.approx(0.08, abs=1e-4)

    gated_p, meta = apply_live_skill_guardrail(
        raw_hybrid_price=3.10,
        raw_quant_price=3.08,
        current_base_price=3.00,
        live_scoreboard=sb,
        adaptive_persistence_alpha=True,
    )
    assert meta["persistence_blended"] is True
    assert meta["effective_uplift_pct"] == pytest.approx(-100.0, abs=1e-2)
    assert meta["effective_guardrail_alpha"] == pytest.approx(0.90, abs=1e-4)
    assert gated_p == pytest.approx(3.0100, abs=1e-4)


def test_pass3_p2_7_ieee754_exact_minus_2pct_uplift_boundary():
    """
    Pass 3 P2-7:
    Exact -2.0% degradation (`naive=0.0200, mae=0.0204`, whose raw float ratio is
    `-2.0000000000000053`) MUST NOT cross `< -2.0` due to IEEE-754 rounding, while
    `mae=0.02041` (`-2.05%`) triggers both live ECM suppression and persistence blending cleanly.
    """
    sb_exact = {
        "total_evaluations": 20,
        "quant_compared_evaluations": 20,
        "mae_dollars": 0.0204,
        "quant_baseline_mae": 0.0204,
        "naive_persistence_mae": 0.0200,
        "model_uplift_mae_pct": -2.0,
        "directional_hit_rate_pct": 15.0,
    }
    _, _, ecm_meta_eq = apply_regional_ecm_validation_gating(
        ecm_hybrid_price=3.10,
        ecm_quant_price=3.10,
        prop_hybrid_price=3.02,
        prop_quant_price=3.02,
        base_price=3.00,
        ecm_is_cointegrated=True,
        live_scoreboard=sb_exact,
    )
    assert ecm_meta_eq["ecm_weight"] == 1.0
    assert ecm_meta_eq["live_ecm_suppressed"] is False

    _, guard_meta_eq = apply_live_skill_guardrail(
        raw_hybrid_price=3.10,
        raw_quant_price=3.10,
        current_base_price=3.00,
        live_scoreboard=sb_exact,
        adaptive_persistence_alpha=True,
    )
    assert guard_meta_eq["persistence_blended"] is False

    sb_worse = {**sb_exact, "mae_dollars": 0.02041, "quant_baseline_mae": 0.02041, "model_uplift_mae_pct": -2.05}
    _, _, ecm_meta_bad = apply_regional_ecm_validation_gating(
        ecm_hybrid_price=3.10,
        ecm_quant_price=3.10,
        prop_hybrid_price=3.02,
        prop_quant_price=3.02,
        base_price=3.00,
        ecm_is_cointegrated=True,
        live_scoreboard=sb_worse,
    )
    assert ecm_meta_bad["live_ecm_suppressed"] is True
    assert ecm_meta_bad["ecm_weight"] == 0.0

    _, guard_meta_bad = apply_live_skill_guardrail(
        raw_hybrid_price=3.10,
        raw_quant_price=3.10,
        current_base_price=3.00,
        live_scoreboard=sb_worse,
        adaptive_persistence_alpha=True,
    )
    assert guard_meta_bad["persistence_blended"] is True


def test_pass3_p3_8_fail_closed_missing_announced_on_tax_gate(tmp_path):
    """
    Pass 3 P3-8:
    `get_known_future_tax_deltas()` and `resolve_point_in_time_tax_rate()` MUST fail closed
    whenever `announced_on` is missing, empty, or unparseable (never leaking +$0.385 or tax relief).
    """
    import json
    from src.rvp_regulations import get_known_future_tax_deltas, resolve_point_in_time_tax_rate

    events_file = tmp_path / "unannounced_events.json"
    events_file.write_text(
        json.dumps([
            {
                "effective_date": "2026-10-04",
                "expiration_date": "2026-10-20",
                "region": "Cincinnati_OH",
                "event_type": "EXCISE_TAX_HOLIDAY",
                "delta_tax_dollars": 0.385,
                "description": "Injected Ohio event omitting announced_on",
            },
            {
                "effective_date": "2026-10-04",
                "expiration_date": "2026-10-20",
                "announced_on": "",
                "region": "Cincinnati_OH",
                "event_type": "EXCISE_TAX_HOLIDAY",
                "delta_tax_dollars": 0.385,
                "description": "Injected Ohio event with empty announced_on",
            },
            {
                "effective_date": "2026-10-04",
                "expiration_date": "2026-10-20",
                "announced_on": "not-a-valid-date",
                "region": "Cincinnati_OH",
                "event_type": "EXCISE_TAX_HOLIDAY",
                "delta_tax_dollars": 0.385,
                "description": "Injected Ohio event with unparseable announced_on",
            },
        ]),
        encoding="utf-8",
    )

    assert get_known_future_tax_deltas("Cincinnati_OH", "2026-10-01", horizon_days=5, events_path=str(events_file)) == 0.0
    assert resolve_point_in_time_tax_rate(
        "Cincinnati_OH",
        baseline_tax_rate=0.385,
        target_date="2026-10-10",
        as_of_date="2026-10-05",
        events_path=str(events_file),
    ) == pytest.approx(0.385, abs=1e-6)

    # Positive control: same event WITH valid announced_on <= as_of_date applies cleanly
    valid_file = tmp_path / "announced_events.json"
    valid_file.write_text(
        json.dumps([
            {
                "effective_date": "2026-10-04",
                "expiration_date": "2026-10-20",
                "announced_on": "2026-09-18",
                "region": "Cincinnati_OH",
                "event_type": "EXCISE_TAX_HOLIDAY",
                "delta_tax_dollars": -0.385,
                "description": "Announced Ohio holiday",
            }
        ]),
        encoding="utf-8",
    )
    assert get_known_future_tax_deltas("Cincinnati_OH", "2026-10-01", horizon_days=5, events_path=str(valid_file)) == pytest.approx(-0.385, abs=1e-6)
    assert resolve_point_in_time_tax_rate(
        "Cincinnati_OH",
        baseline_tax_rate=0.385,
        target_date="2026-10-10",
        as_of_date="2026-10-05",
        events_path=str(valid_file),
    ) == pytest.approx(0.0, abs=1e-6)


# ---------------------------------------------------------------------------
# Pass 4 Regression Tests (Codex Pass 3 Re-Review Findings: 4 P1, 4 P2, 1 P3)
# ---------------------------------------------------------------------------


def test_pass4_p1_1_unpublished_eia_observation_zero_impact_on_primary_and_secondary_live_ecm():
    """
    Pass 4 P1-1:
    Perturbing an unpublished May 11 EIA observation (`obs_availability_dates={"2026-05-11": "2026-05-20"}`)
    by +$0.05 on a May 15 forecast origin cutoff MUST produce bit-for-bit identical (0.0 delta):
    - causal bases (`causal_base_by_date` / `causal_base_aligned`),
    - production `AsymmetricECM` coefficients, and
    - 1D-5D live forecasts
    for BOTH primary (`Cincinnati_OH`) and dual-anchor secondary (`Cincinnati_KY`).
    """
    from src.asymmetric_ecm import AsymmetricECM
    from src.locations.runner import _resolve_production_ecm_fit_series, run_regional_pipeline

    rng = np.random.default_rng(4101)
    dates = pd.bdate_range("2025-09-01", "2026-05-15")
    n = len(dates)
    rbob = np.clip(2.35 + np.cumsum(rng.normal(0.0, 0.02, n)), 1.95, 2.95)
    mon_dts = [d for d in dates if d.weekday() == 0]
    assert pd.Timestamp("2026-05-11") in mon_dts

    # Construct strongly cointegrated weekly EIA histories for both OH and KY
    oh_vals = np.zeros(n, dtype=float)
    ky_vals = np.zeros(n, dtype=float)
    oh_vals[0] = rbob[0] + 0.95
    ky_vals[0] = rbob[0] + 0.82
    for t in range(1, n):
        z_oh = oh_vals[t - 1] - (rbob[t - 1] + 0.95)
        z_ky = ky_vals[t - 1] - (rbob[t - 1] + 0.82)
        oh_vals[t] = oh_vals[t - 1] - 0.14 * z_oh + 0.35 * (rbob[t] - rbob[t - 1]) + rng.normal(0.0, 0.008)
        ky_vals[t] = ky_vals[t - 1] - 0.14 * z_ky + 0.35 * (rbob[t] - rbob[t - 1]) + rng.normal(0.0, 0.008)

    base_oh_hist = {d.strftime("%Y-%m-%d"): round(float(oh_vals[dates.get_loc(d)]), 4) for d in mon_dts}
    base_ky_hist = {d.strftime("%Y-%m-%d"): round(float(ky_vals[dates.get_loc(d)]), 4) for d in mon_dts}
    pert_oh_hist = dict(base_oh_hist)
    pert_ky_hist = dict(base_ky_hist)
    pert_oh_hist["2026-05-11"] = round(pert_oh_hist["2026-05-11"] + 0.05, 4)
    pert_ky_hist["2026-05-11"] = round(pert_ky_hist["2026-05-11"] + 0.05, 4)

    class _VerifiedVintageFeed(EIARetailFeed):
        def __init__(self, data_by_sid):
            super().__init__()
            self._data_by_sid = data_by_sid

        def fetch_series_history(self, series_id: str):
            hist = dict(self._data_by_sid.get(series_id, {}))
            if hist:
                self._series_cache[series_id] = hist
                self._series_meta_cache[series_id] = self._default_series_meta(
                    series_id,
                    actual_source="vintage_store",
                    actual_series_id=series_id,
                    obs_availability_dates={"2026-05-11": "2026-05-20"},
                )
            return hist

    live_oh = 3.38
    live_ky = 3.24
    last_rbob = float(rbob[-1])

    def _run_case(oh_hist, ky_hist):
        feed_v = _VerifiedVintageFeed({"GASREGWOH": oh_hist, "GASREGWMW": ky_hist})
        mkt = pd.DataFrame({"date": dates, "gasoline_rbob": rbob})
        attach_retail_history_column(
            mkt,
            "cincinnati_oh_retail_gasoline",
            get_regional_retail_history("Cincinnati_OH", mkt["date"], live_price=live_oh, feed=feed_v),
        )
        attach_retail_history_column(
            mkt,
            "cincinnati_ky_retail_gasoline",
            get_regional_retail_history("Cincinnati_KY", mkt["date"], live_price=live_ky, feed=feed_v),
        )
        oos_oh = _resolve_genuine_oos_retail_series(
            "Cincinnati_OH", mkt["date"], mkt["cincinnati_oh_retail_gasoline"], "cincinnati_oh_retail_gasoline", mkt
        )
        oos_ky = _resolve_genuine_oos_retail_series(
            "Cincinnati_KY", mkt["date"], mkt["cincinnati_ky_retail_gasoline"], "cincinnati_ky_retail_gasoline", mkt
        )

        test_df = mkt.tail(45).reset_index(drop=True)
        dummy_m = MagicMock(predict=MagicMock(return_value=np.array([last_rbob + 0.03])))
        multi_h = {
            h: {
                "splits": {
                    "test_df": test_df,
                    "X_test_hybrid": pd.DataFrame({"f1": np.ones(len(test_df))}),
                    "X_test_quant": pd.DataFrame({"f1": np.ones(len(test_df))}),
                    "X_live_hybrid": pd.DataFrame({"f1": [1.0]}),
                    "X_live_quant": pd.DataFrame({"f1": [1.0]}),
                    "live_current_price": last_rbob,
                },
                "model_hybrid": dummy_m,
                "model_quant": dummy_m,
                "predictions_hybrid": pd.Series(test_df["gasoline_rbob"].to_numpy() + 0.01 * h),
                "predictions_quant": pd.Series(test_df["gasoline_rbob"].to_numpy() + 0.01 * h),
                "live_pred_price": last_rbob + 0.01 * h,
                "live_pred_quant_price": last_rbob + 0.01 * h,
            }
            for h in (1, 2, 3, 4, 5)
        }

        fitted_ecms = []
        orig_fit = AsymmetricECM.fit

        def spy_fit(self_ecm, retail_data, wholesale_series=None, **kw):
            out = orig_fit(self_ecm, retail_data, wholesale_series=wholesale_series, **kw)
            fitted_ecms.append({
                "beta": float(self_ecm.beta),
                "c": float(self_ecm.equilibrium_margin_c),
                "alpha_pos": float(self_ecm.alpha_pos),
                "alpha_neg": float(self_ecm.alpha_neg),
                "gamma_pos": [float(x) for x in self_ecm.gamma_pos_coefs],
                "gamma_neg": [float(x) for x in self_ecm.gamma_neg_coefs],
                "delta": [float(x) for x in self_ecm.delta_coefs],
                "is_cointegrated": bool(self_ecm.is_cointegrated),
            })
            return out

        logged = {"Cincinnati_OH": {}, "Cincinnati_KY": {}}

        def capture_log(df_in, region, **kw):
            row = df_in.iloc[0].to_dict()
            logged[region][int(row["forecast_horizon_days"])] = {
                "pred": float(row["predicted_5d_price"]),
                "quant": float(row["quant_baseline_5d_price"]),
                "model_version": str(kw.get("model_version", "")),
            }

        with patch("src.locations.cincinnati.regional.fetch_cincinnati_market_data", return_value=mkt), \
             patch("src.locations.cincinnati.regional.get_cincinnati_regional_events", return_value=[]), \
             patch("src.locations.runner.train_multi_horizon_models", return_value=multi_h), \
             patch("src.locations.runner.backfill_new_region_history"), \
             patch("src.locations.runner.log_predictions", side_effect=capture_log), \
             patch("src.locations.runner.backfill_actual_prices_and_evaluate"), \
             patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0), \
             patch("src.locations.runner.fetch_live_metro_retail_price", return_value={"price": live_ky}), \
             patch("src.prediction_logger.read_prediction_history", return_value=pd.DataFrame()), \
             patch.object(AsymmetricECM, "fit", spy_fit):
            run_regional_pipeline("cincinnati_oh", live_pump_price=live_oh)

        return oos_oh, oos_ky, fitted_ecms, logged

    oos_oh_0, oos_ky_0, ecms_0, logged_0 = _run_case(base_oh_hist, base_ky_hist)
    oos_oh_1, oos_ky_1, ecms_1, logged_1 = _run_case(pert_oh_hist, pert_ky_hist)

    # Confirm both primary and secondary fitted production & eval ECMs (4 total fits)
    assert len(ecms_0) == 4 and len(ecms_1) == 4
    for coef_0, coef_1 in zip(ecms_0, ecms_1):
        assert coef_0 == coef_1

    # Confirm causal bases are bit-for-bit identical (May 11 unavailable until May 20 excluded!)
    np.testing.assert_allclose(
        oos_oh_0["causal_base_aligned"].to_numpy(),
        oos_oh_1["causal_base_aligned"].to_numpy(),
        rtol=0.0,
        atol=0.0,
        equal_nan=True,
    )
    np.testing.assert_allclose(
        oos_ky_0["causal_base_aligned"].to_numpy(),
        oos_ky_1["causal_base_aligned"].to_numpy(),
        rtol=0.0,
        atol=0.0,
        equal_nan=True,
    )
    # Latest published causal observation on May 15 MUST be May 4 (NOT May 11!)
    assert float(oos_oh_0["causal_base_aligned"].dropna().iloc[-1]) == pytest.approx(base_oh_hist["2026-05-04"], abs=1e-6)
    assert float(oos_ky_0["causal_base_aligned"].dropna().iloc[-1]) == pytest.approx(base_ky_hist["2026-05-04"], abs=1e-6)

    # Confirm ALL 1D-5D live forecasts for BOTH anchors are bit-for-bit identical (0.0 delta)
    for reg in ("Cincinnati_OH", "Cincinnati_KY"):
        assert set(logged_0[reg].keys()) == {1, 2, 3, 4, 5}
        for h in (1, 2, 3, 4, 5):
            assert logged_0[reg][h]["pred"] == logged_1[reg][h]["pred"]
            assert logged_0[reg][h]["quant"] == logged_1[reg][h]["quant"]
            assert logged_0[reg][h]["model_version"] == logged_1[reg][h]["model_version"]

    # Edge check: empty valid_causal leaves production ECM fit series as None
    empty_oos = {
        "uses_unshifted_eval_space": True,
        "has_genuine_observations": True,
        "training_series_is_genuine": True,
        "causal_base_aligned": pd.Series(np.nan, index=dates, dtype=float),
    }
    assert _resolve_production_ecm_fit_series(empty_oos, pd.Series(3.30, index=dates), live_oh) is None


def test_pass4_p1_2_value_independent_series_selection_no_future_flip():
    """
    Pass 4 P1-2:
    Adding +$0.50 to the final observation of a flat primary `GASREGWOH` series MUST NOT flip
    `get_regional_retail_history()` selection from `GASREGWMW` to `GASREGWOH`, and 0/225 earlier
    base prices, hybrid predictions, and quant predictions may change (max_delta == 0.0).
    """
    rng = np.random.default_rng(4102)
    dates = pd.bdate_range("2025-07-07", periods=230)
    rbob = 2.35 + np.cumsum(rng.normal(0.0, 0.015, len(dates)))
    mon_dts = [d for d in dates if d.weekday() == 0]
    last_mon = mon_dts[-1]
    last_pub = compute_eia_weekly_publication_date(last_mon)

    flat_oh = {d.strftime("%Y-%m-%d"): 3.300 for d in mon_dts}
    pert_oh = dict(flat_oh)
    pert_oh[last_mon.strftime("%Y-%m-%d")] = 3.800  # +$0.50 on final observation only!
    varying_mw = {d.strftime("%Y-%m-%d"): round(3.05 + 0.03 * (i % 7), 4) for i, d in enumerate(mon_dts)}

    earlier_dates = pd.Series(dates[dates < last_pub])
    assert len(earlier_dates) >= 225
    test_slice = earlier_dates.iloc[-45:].reset_index(drop=True)  # 45 dates x 5 horizons = 225 rows
    rbob_slice = pd.Series(rbob[: len(earlier_dates)][-45:], index=test_slice.index)

    def _run_cincy(oh_map, live_p):
        mf = MagicMock()
        mf.fetch_series_history.side_effect = lambda sid: oh_map if sid == "GASREGWOH" else (varying_mw if sid == "GASREGWMW" else {})
        mkt = pd.DataFrame({"date": dates, "gasoline_rbob": rbob})
        ret_s = get_regional_retail_history("Cincinnati_OH", dates, live_price=live_p, feed=mf)
        attach_retail_history_column(mkt, "cincinnati_oh_retail_gasoline", ret_s)
        oos = _resolve_genuine_oos_retail_series(
            "Cincinnati_OH", mkt["date"], mkt["cincinnati_oh_retail_gasoline"], "cincinnati_oh_retail_gasoline", mkt
        )
        bases_all, hybs_all, quants_all = [], [], []
        cb_slice = oos["causal_base_by_date"].reindex(pd.to_datetime(test_slice).dt.normalize()).to_numpy(dtype=float)
        with patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0):
            for h in (1, 2, 3, 4, 5):
                hp, hq, _ = _evaluate_historical_ecm_and_oos_maes(
                    region_key="Cincinnati_OH",
                    horizon_days=h,
                    h_test_dates=test_slice,
                    rbob_hist=rbob_slice,
                    whl_delta_hybrid_hist=np.full(len(test_slice), 0.01 * h, dtype=float),
                    whl_delta_quant_hist=np.full(len(test_slice), 0.008 * h, dtype=float),
                    hist_base=mkt["cincinnati_oh_retail_gasoline"].iloc[: len(earlier_dates)].iloc[-45:].reset_index(drop=True),
                    ca_mult=1.0,
                    is_ca=False,
                    oos_retail_info=oos,
                    eval_ecm_model=None,
                    full_ecm_model=None,
                )
                bases_all.append(cb_slice)
                hybs_all.append(hp.to_numpy(dtype=float))
                quants_all.append(hq.to_numpy(dtype=float))
        return (
            ret_s.attrs["retail_history_meta"]["selected_series_id"],
            np.concatenate(bases_all),
            np.concatenate(hybs_all),
            np.concatenate(quants_all),
        )

    sid_0, base_0, hyb_0, q_0 = _run_cincy(flat_oh, 3.30)
    sid_1, base_1, hyb_1, q_1 = _run_cincy(pert_oh, 3.80)

    # Selection MUST stay GASREGWOH in both runs (never flips on final-day price perturbation!)
    assert sid_0 == "GASREGWOH"
    assert sid_1 == "GASREGWOH"
    assert len(base_0) == 225
    assert int(np.sum(base_0 != base_1)) == 0
    assert float(np.max(np.abs(base_0 - base_1))) == 0.0
    assert float(np.max(np.abs(hyb_0 - hyb_1))) == 0.0
    assert float(np.max(np.abs(q_0 - q_1))) == 0.0


def test_pass4_p1_3_aaa_backfill_rejects_mismatched_date_and_persists_generation_timestamp(tmp_path):
    """
    Pass 4 P1-3:
    Reproduces BOTH Honolulu Sept 8 cached CSV cases:
    (a) Internal `Date=2026-09-11` + `fetched_at=2026-09-11` cached under Sept 8 -> rejected at
        backfill (never logged into prediction_history.csv).
    (b) Internal `Date=2026-09-08` + `fetched_at=2026-09-11T12:00:00Z` -> backfilled WITH persisted
        `actual_generation_timestamp == "2026-09-11T12:00:00Z"`, so reading the ledger back into
        `_resolve_genuine_oos_retail_series()` yields `[NaN, NaN, NaN]` on Sept 8-10 and becomes
        available ONLY on Sept 11+.
    """
    from src.live_fuel_feed import _AAA_CSV_PARSED_ROWS_CACHE, fetch_aaa_csv_price_with_metadata_for_date
    from src.prediction_logger import backfill_actual_prices_and_evaluate, read_prediction_history

    _AAA_CSV_PARSED_ROWS_CACHE.clear()

    class _NullEIAFeed:
        def get_retail_price_for_date(self, reg, date_str):
            return None

    def _make_hnl_row(fid: str):
        return {
            "forecast_id": fid,
            "log_timestamp": "2026-09-03 06:00:00",
            "forecast_target_date": "2026-09-08",
            "forecast_horizon_days": 5,
            "region": "Honolulu_HI",
            "model_version": "v1.6-Ipatieff",
            "run_type": "LIVE_PROSPECTIVE",
            "current_base_price": 5.45,
            "predicted_5d_price": 5.47,
            "predicted_direction": "UP",
            "actual_5d_price": np.nan,
            "actual_direction": "",
            "error_dollars": np.nan,
            "directional_hit": np.nan,
            "within_95ci_hit": np.nan,
            "prediction_lower_95ci": 5.20,
            "prediction_upper_95ci": 5.75,
            "data_source_provenance": "",
            "is_retroactive_backtest": False,
        }

    # Case (a): Internal Date=2026-09-11 + fetched_at=2026-09-11 cached under 2026-09-08 -> REJECTED!
    csv_mismatched = (
        "State-Name,State-Abbreviation,Metro-Name,Regular,Mid-Grade,Premium,Diesel,Currency,Unit,Date\n"
        "Hawaii,HI,Honolulu,5.510,5.710,5.910,5.610,U.S Dollar,US Gallon,2026-09-11\n"
    )
    cache_a = {
        "aaa_daily_csv_table_2026-09-08": {
            "date": "2026-09-08",
            "csv_text": csv_mismatched,
            "fetched_at": "2026-09-11",
        }
    }
    csv_a = tmp_path / "hist_case_a.csv"
    pd.DataFrame([_make_hnl_row("hnl_case_a")]).to_csv(csv_a, index=False)
    with patch("src.live_fuel_feed.global_cache.get", side_effect=lambda k, **kw: cache_a.get(k)):
        assert fetch_aaa_csv_price_with_metadata_for_date("Honolulu_HI", "2026-09-08") is None
        out_a = backfill_actual_prices_and_evaluate(
            eia_feed_override=_NullEIAFeed(), csv_path=str(csv_a), force_eval=True
        )
    assert out_a["actual_5d_price"].isna().all()
    disk_a = read_prediction_history(str(csv_a))
    assert disk_a["actual_5d_price"].isna().all()

    # Case (b): Internal Date=2026-09-08 + late fetched_at=2026-09-11T12:00:00Z -> logged WITH timestamp,
    #           so Sept 8-10 causal base MUST be [NaN, NaN, NaN] and Sept 11+ carries 5.520!
    _AAA_CSV_PARSED_ROWS_CACHE.clear()
    csv_late_fetch = (
        "State-Name,State-Abbreviation,Metro-Name,Regular,Mid-Grade,Premium,Diesel,Currency,Unit,Date\n"
        "Hawaii,HI,Honolulu,5.520,5.720,5.920,5.620,U.S Dollar,US Gallon,2026-09-08\n"
    )
    cache_b = {
        "aaa_daily_csv_table_2026-09-08": {
            "date": "2026-09-08",
            "csv_text": csv_late_fetch,
            "fetched_at": "2026-09-11T12:00:00Z",
        }
    }
    csv_b = tmp_path / "hist_case_b.csv"
    pd.DataFrame([_make_hnl_row("hnl_case_b")]).to_csv(csv_b, index=False)
    with patch("src.live_fuel_feed.global_cache.get", side_effect=lambda k, **kw: cache_b.get(k)):
        meta_res = fetch_aaa_csv_price_with_metadata_for_date("Honolulu_HI", "2026-09-08")
        assert meta_res == (5.520, "aaa_daily_csv:Honolulu_HI:2026-09-08", "2026-09-11T12:00:00Z")
        backfill_actual_prices_and_evaluate(
            eia_feed_override=_NullEIAFeed(), csv_path=str(csv_b), force_eval=True
        )

    persisted_b = read_prediction_history(str(csv_b))
    assert float(persisted_b.loc[0, "actual_5d_price"]) == pytest.approx(5.520, abs=1e-4)
    assert persisted_b.loc[0, "data_source_provenance"] == "aaa_daily_csv:Honolulu_HI:2026-09-08"
    assert persisted_b.loc[0, "actual_generation_timestamp"] == "2026-09-11T12:00:00Z"

    # Now resolve OOS causal base from persisted ledger ONLY (empty cache) over Sept 8..14
    sep_dates = pd.bdate_range("2026-09-08", "2026-09-14")
    padd_feed = MagicMock()
    padd_feed.fetch_series_history.side_effect = lambda sid: (
        {} if sid == "GASREGWHI" else {"2026-09-07": 4.20, "2026-09-14": 4.25}
    )
    mkt_hnl = pd.DataFrame({"date": sep_dates, "gasoline_rbob": np.full(len(sep_dates), 2.40)})
    attach_retail_history_column(
        mkt_hnl,
        "honolulu_hi_retail_gasoline",
        get_regional_retail_history("Honolulu_HI", sep_dates, live_price=5.52, feed=padd_feed),
    )
    with patch("src.lookup_cache.global_cache.get", return_value=None):
        oos_b = _resolve_genuine_oos_retail_series(
            "Honolulu_HI",
            mkt_hnl["date"],
            mkt_hnl["honolulu_hi_retail_gasoline"],
            "honolulu_hi_retail_gasoline",
            mkt_hnl,
            history_df=persisted_b,
        )
    cb = oos_b["causal_base_by_date"]
    assert pd.isna(cb.loc[pd.Timestamp("2026-09-08")])
    assert pd.isna(cb.loc[pd.Timestamp("2026-09-09")])
    assert pd.isna(cb.loc[pd.Timestamp("2026-09-10")])
    assert float(cb.loc[pd.Timestamp("2026-09-11")]) == pytest.approx(5.520, abs=1e-4)
    assert float(cb.loc[pd.Timestamp("2026-09-14")]) == pytest.approx(5.520, abs=1e-4)


def test_pass4_p1_4_all_seven_positive_provenance_bypasses_rejected():
    """
    Pass 4 P1-4:
    Reproduces all 7 rows of Codex's provenance bypass table and asserts OOS validation,
    production ECM training, and actual ground-truth logging all reject every invalid/contradictory case:
    1. Broader FRED fallback (`GASREGW01B -> GASREGECW`, flag True)
    2. Unverified legacy cache (`is_unverified_legacy_cache=True`)
    3. Cached `GASREGECW` with falsely cleared `is_broader_geography_fallback=False`
    4. National `GASREGW` / `GASDESW` in `actual_series_id` for non-national regions
    5. Missing / blank `actual_series_id` in companion cache metadata
    6. `EIARetailFeed` subclass returning history without recording verified metadata
    7. Attached provenance dicts declaring `retail_source="synthetic"` (`is_proxy_or_fallback=False`)
       or contradicting `is_unverified_legacy_cache=True` / `is_broader_geography_fallback=True`
    """
    from src.eia_retail_feed import lookup_retail_history_provenance
    from src.locations.runner import _resolve_production_ecm_fit_series

    dates = pd.bdate_range("2026-08-31", "2026-09-25")
    sample_hist = {
        "2026-08-31": 3.31,
        "2026-09-07": 3.35,
        "2026-09-14": 3.39,
        "2026-09-21": 3.42,
    }

    def _assert_feed_rejected(region: str, feed_obj: EIARetailFeed, expected_date: str = "2026-09-14"):
        # 1. Actual ground-truth lookup rejected
        assert feed_obj.get_retail_price_for_date(region, expected_date) is None
        # 2. Direct observed OOS collector rejected
        obs, _, src = get_observed_regional_retail_observations_with_metadata(
            region, dates, feed=feed_obj, include_cached_aaa=False
        )
        assert obs == {}
        assert src == "none"
        # 3. get_regional_retail_history -> OOS validation & production ECM training rejected
        s_hist = get_regional_retail_history(region, dates, live_price=3.40, feed=feed_obj)
        meta = s_hist.attrs["retail_history_meta"]
        assert meta["is_proxy_or_fallback"] is True
        assert meta["raw_observed_prices"] == {}
        mkt = pd.DataFrame({"date": dates, "gasoline_rbob": np.full(len(dates), 2.40)})
        attach_retail_history_column(mkt, "test_retail_gasoline", s_hist)
        with patch("src.lookup_cache.global_cache.get", return_value=None):
            oos = _resolve_genuine_oos_retail_series(
                region, mkt["date"], mkt["test_retail_gasoline"], "test_retail_gasoline", mkt
            )
        assert oos["has_genuine_observations"] is False
        assert oos["training_series_is_genuine"] is False
        assert _resolve_production_ecm_fit_series(oos, s_hist, 3.40) is None

    # Rows 1-5 via lookup_cache payloads
    cache_cases = [
        # Row 1: Broader FRED fallback (flag True)
        (
            "Newark_DE",
            "GASREGW01B",
            {
                "eia_retail_series_GASREGW01B": sample_hist,
                "eia_retail_series_meta_GASREGW01B": {
                    "actual_source": "fred_csv",
                    "actual_series_id": "GASREGECW",
                    "is_broader_geography_fallback": True,
                    "is_snapshot_fallback": False,
                },
            },
        ),
        # Row 2: Unverified legacy cache (no companion meta)
        (
            "Cincinnati_OH",
            "GASREGWOH",
            {
                "eia_retail_series_GASREGWOH": sample_hist,
            },
        ),
        # Row 3: Cached GASREGECW with falsely cleared is_broader_geography_fallback=False!
        (
            "Newark_DE",
            "GASREGW01B",
            {
                "eia_retail_series_GASREGW01B": sample_hist,
                "eia_retail_series_meta_GASREGW01B": {
                    "actual_source": "fred_csv",
                    "actual_series_id": "GASREGECW",
                    "is_broader_geography_fallback": False,
                    "is_snapshot_fallback": False,
                },
            },
        ),
        # Row 4a: National GASREGW in actual_series_id for non-national region
        (
            "Cincinnati_OH",
            "GASREGWOH",
            {
                "eia_retail_series_GASREGWOH": sample_hist,
                "eia_retail_series_meta_GASREGWOH": {
                    "actual_source": "fred_csv",
                    "actual_series_id": "GASREGW",
                    "is_broader_geography_fallback": False,
                    "is_snapshot_fallback": False,
                },
            },
        ),
        # Row 4b: National GASDESW in actual_series_id for non-national diesel region
        (
            "Cincinnati_ULSD",
            "GASDESWMW",
            {
                "eia_retail_series_GASDESWMW": sample_hist,
                "eia_retail_series_meta_GASDESWMW": {
                    "actual_source": "fred_csv",
                    "actual_series_id": "GASDESW",
                    "is_broader_geography_fallback": False,
                    "is_snapshot_fallback": False,
                },
            },
        ),
        # Row 5: Missing / blank actual_series_id in companion metadata
        (
            "Cincinnati_OH",
            "GASREGWOH",
            {
                "eia_retail_series_GASREGWOH": sample_hist,
                "eia_retail_series_meta_GASREGWOH": {
                    "actual_source": "eia_api_v2",
                    "actual_series_id": "",
                    "is_broader_geography_fallback": False,
                    "is_snapshot_fallback": False,
                },
            },
        ),
        (
            "Cincinnati_OH",
            "GASREGWOH",
            {
                "eia_retail_series_GASREGWOH": sample_hist,
                "eia_retail_series_meta_GASREGWOH": {
                    "actual_source": "eia_api_v2",
                    "is_broader_geography_fallback": False,
                    "is_snapshot_fallback": False,
                },
            },
        ),
    ]

    for reg, _sid, c_map in cache_cases:
        feed_i = EIARetailFeed()
        with patch.dict(os.environ, {"TESTING": "1", "TEST_EIA_FORCE": "1", "EIA_API_KEY": ""}), \
             patch("src.lookup_cache.global_cache.get", side_effect=lambda k, _m=c_map, **kw: _m.get(k)), \
             patch("src.lookup_cache.global_cache.set"), \
             patch("src.eia_api_client.get_eia_client", side_effect=RuntimeError("offline")), \
             patch("urllib.request.urlopen", side_effect=OSError("offline")), \
             patch.object(feed_i, "load_eia_retail_vintages", return_value=[]):
            _assert_feed_rejected(reg, feed_i)

    # Row 6: EIARetailFeed subclass returning history without recording verified metadata
    class _UnverifiedSubclassFeed(EIARetailFeed):
        def fetch_series_history(self, series_id: str):
            return dict(sample_hist) if series_id == "GASREGWOH" else {}

    sub_feed = _UnverifiedSubclassFeed()
    _assert_feed_rejected("Cincinnati_OH", sub_feed)

    # Row 7: Attached provenance dicts with retail_source="synthetic" or contradictory flags
    contradictory_metas = [
        {
            "region": "Cincinnati_OH",
            "retail_source": "synthetic",
            "is_proxy_or_fallback": False,
            "raw_observed_prices": sample_hist,
        },
        {
            "region": "Cincinnati_OH",
            "retail_source": "eia_weekly_filled",
            "is_proxy_or_fallback": False,
            "is_unverified_legacy_cache": True,
            "raw_observed_prices": sample_hist,
        },
        {
            "region": "Newark_DE",
            "retail_source": "eia_weekly_filled",
            "selected_series_id": "GASREGW01B",
            "actual_series_id": "GASREGECW",
            "is_broader_geography_fallback": False,
            "is_proxy_or_fallback": False,
            "raw_observed_prices": sample_hist,
        },
        {
            "region": "Cincinnati_OH",
            "retail_source": "eia_weekly_filled",
            "selected_series_id": "GASREGWOH",
            "actual_series_id": "GASREGW",
            "is_proxy_or_fallback": False,
            "raw_observed_prices": sample_hist,
        },
        {
            "region": "Cincinnati_OH",
            "retail_source": "eia_weekly_filled",
            "is_proxy_or_fallback": False,
            "is_snapshot_fallback": True,
            "raw_observed_prices": sample_hist,
        },
        {
            "region": "Cincinnati_OH",
            "retail_source": "eia_weekly_filled",
            "is_proxy_or_fallback": False,
            "is_broader_geography_fallback": True,
            "raw_observed_prices": sample_hist,
        },
    ]
    for bad_meta in contradictory_metas:
        reg_m = bad_meta["region"]
        s_fake = pd.Series(np.linspace(3.30, 3.45, len(dates)), index=range(len(dates)), dtype=float)
        s_fake.attrs["retail_history_meta"] = dict(bad_meta)
        assert lookup_retail_history_provenance(reg_m, series=s_fake) is None
        mkt_m = pd.DataFrame({"date": dates, "gasoline_rbob": np.full(len(dates), 2.40)})
        attach_retail_history_column(mkt_m, "fake_retail_gasoline", s_fake)
        oos_m = _resolve_genuine_oos_retail_series(
            reg_m, mkt_m["date"], mkt_m["fake_retail_gasoline"], "fake_retail_gasoline", mkt_m
        )
        assert oos_m["has_genuine_observations"] is False
        assert oos_m["training_series_is_genuine"] is False
        assert oos_m["source"] == "missing_provenance_rejected"
        assert _resolve_production_ecm_fit_series(oos_m, s_fake, 3.40) is None


def test_pass4_p2_5_real_lookup_cache_sqlite_and_memory_hits_preserved(tmp_path):
    """
    Pass 4 P2-5:
    Verifies a REAL isolated SQLite + in-memory `LookupCache` (which injects `_cache_hit`,
    `_cache_tier`, `_cache_age_seconds` into returned dicts):
    1. Verified companion metadata hits BOTH in-memory and cold SQLite with ZERO API/URL calls
       and returns clean `{date: price}` (zero `_cache_*` keys).
    2. Legacy SQLite entry without companion metadata hits SQLite (ZERO network calls) and is
       rejected specifically via `is_unverified_legacy_cache=True` (not dropped pre-verification).
    """
    from src.lookup_cache import LookupCache

    cache_db = tmp_path / "isolated_lookup_cache.sqlite"
    real_cache = LookupCache(db_path=str(cache_db))
    assert real_cache._use_sqlite is True
    with patch.dict(
        os.environ,
        {
            "TURSO_DATABASE_URL": "",
            "TURSO_AUTH_TOKEN": "",
            "CLOUDFLARE_CACHE_URL": "",
            "CLOUDFLARE_AUTH_TOKEN": "",
        },
    ):
        real_cache.set(
            "eia_retail_series_GASREGWMW",
            {"2026-09-14": 3.05, "2026-09-21": 3.09},
            ttl_seconds=86400,
        )
        real_cache.set(
            "eia_retail_series_meta_GASREGWMW",
            {
                "actual_source": "eia_api_v2",
                "actual_series_id": "EMM_EPMR_PTE_R20_DPG",
                "is_broader_geography_fallback": False,
                "is_snapshot_fallback": False,
            },
            ttl_seconds=86400,
        )
        # Legacy entry with NO companion metadata (single-series region Charlotte_NC -> GASREGW01C)
        real_cache.set(
            "eia_retail_series_GASREGW01C",
            {"2026-09-21": 3.11},
            ttl_seconds=86400,
        )

        with patch.dict(os.environ, {"TESTING": "1", "TEST_EIA_FORCE": "1", "EIA_API_KEY": ""}), \
             patch("src.lookup_cache.global_cache", real_cache), \
             patch("src.eia_api_client.get_eia_client") as mock_eia_client, \
             patch("urllib.request.urlopen") as mock_urlopen:
            # 1a. In-memory tier hit
            feed_mem = EIARetailFeed()
            hist_mem, meta_mem = feed_mem.fetch_series_history_with_metadata("GASREGWMW")
            assert hist_mem == {"2026-09-14": 3.05, "2026-09-21": 3.09}
            assert all(not k.startswith("_") for k in hist_mem.keys())
            assert meta_mem["is_unverified_legacy_cache"] is False
            assert meta_mem["actual_source"] == "eia_api_v2"
            assert feed_mem.get_retail_price_for_date("Tulsa_OK", "2026-09-21") == pytest.approx(3.09, abs=1e-4)
            assert real_cache.stats["hits_in_memory"] >= 1

            # 1b. Cold SQLite tier hit (clear in-memory cache so LookupCache reads SQLite and injects `_cache_*`)
            real_cache._memory_cache.clear()
            feed_sql = EIARetailFeed()
            hist_sql, meta_sql = feed_sql.fetch_series_history_with_metadata("GASREGWMW")
            assert hist_sql == {"2026-09-14": 3.05, "2026-09-21": 3.09}
            assert all(not k.startswith("_") for k in hist_sql.keys())
            assert meta_sql["is_unverified_legacy_cache"] is False
            assert feed_sql.get_retail_price_for_date("Tulsa_OK", "2026-09-21") == pytest.approx(3.09, abs=1e-4)

            # 2. Legacy SQLite hit without companion metadata -> hits cache (no network!), tagged unverified
            real_cache._memory_cache.clear()
            feed_leg = EIARetailFeed()
            hist_leg, meta_leg = feed_leg.fetch_series_history_with_metadata("GASREGW01C")
            assert hist_leg == {"2026-09-21": 3.11}
            assert all(not k.startswith("_") for k in hist_leg.keys())
            assert meta_leg["is_unverified_legacy_cache"] is True
            assert meta_leg["actual_source"] == "legacy_lookup_cache_unverified"
            assert feed_leg.get_retail_price_for_date("Charlotte_NC", "2026-09-21") is None
            assert real_cache.stats["hits_local_sqlite"] >= 2

            mock_eia_client.assert_not_called()
            mock_urlopen.assert_not_called()


def test_pass4_p2_6_unrounded_scoreboard_mae_gates_minus_205pct_and_preserves_exact_200pct():
    """
    Pass 4 P2-6:
    End-to-end `compute_rolling_scoreboard_metrics()` -> both `apply_regional_ecm_validation_gating()`
    and `apply_live_skill_guardrail()`:
    (a) 12 rows of 0.02041 vs 0.0200 (-2.05%) -> BOTH activate even though rounded `mae_dollars == 0.0204`.
    (b) 11 rows of 0.0204 + 1 row of 0.0205 vs 0.0200 (-2.0417%, 4-decimal prices) -> BOTH activate.
    (c) 12 rows exact 0.0204 vs 0.0200 (-2.00%) -> BOTH remain inactive.
    """
    from src.prediction_logger import compute_rolling_scoreboard_metrics

    def _build_df(pred_errors):
        rows = []
        for i, err in enumerate(pred_errors):
            rows.append({
                "forecast_id": f"sb_exact_{i}",
                "log_timestamp": f"2026-11-{i + 1:02d} 04:00:00",
                "forecast_target_date": f"2026-11-{i + 6:02d}",
                "forecast_horizon_days": 5,
                "region": "Cincinnati_OH",
                "model_version": "v1.6-Ipatieff-ECM-CincinnatiOH-Ridge",
                "run_type": "LIVE_PROSPECTIVE",
                "current_base_price": 3.0000,
                "predicted_5d_price": 3.0200 + err,
                "quant_baseline_5d_price": 3.0200 + err,
                "actual_5d_price": 3.0200,  # persistence error == exactly 0.0200
                "error_dollars": err,
                "directional_hit": 0.0,
                "within_95ci_hit": 1.0,
                "data_source_provenance": "eia_retail_feed:Cincinnati_OH",
                "is_retroactive_backtest": False,
            })
        return pd.DataFrame(rows)

    for label, errs, expect_active in (
        ("a_minus_205pct", [0.02041] * 12, True),
        ("b_4dec_minus_20417pct", [0.0204] * 11 + [0.0205], True),
        ("c_exact_minus_200pct", [0.0204] * 12, False),
    ):
        sb = compute_rolling_scoreboard_metrics(
            window_days=30,
            region="Cincinnati_OH",
            include_retroactive=False,
            df=_build_df(errs),
            as_of_date="2026-11-30",
        )
        # All three round display `mae_dollars` to 0.0204!
        assert sb["mae_dollars"] == pytest.approx(0.0204, abs=1e-9), label
        assert sb["naive_persistence_mae"] == pytest.approx(0.0200, abs=1e-9), label
        assert "mae_dollars_exact" in sb and "naive_persistence_mae_exact" in sb and "quant_baseline_mae_exact" in sb

        _, _, ecm_meta = apply_regional_ecm_validation_gating(
            ecm_hybrid_price=3.10,
            ecm_quant_price=3.10,
            prop_hybrid_price=3.02,
            prop_quant_price=3.02,
            base_price=3.00,
            ecm_is_cointegrated=True,
            live_scoreboard=sb,
        )
        _, guard_meta = apply_live_skill_guardrail(
            raw_hybrid_price=3.10,
            raw_quant_price=3.10,
            current_base_price=3.00,
            live_scoreboard=sb,
            adaptive_persistence_alpha=True,
        )
        assert ecm_meta["live_ecm_suppressed"] is expect_active, label
        assert guard_meta["persistence_blended"] is expect_active, label


def test_pass4_p2_7_invalid_cutoff_csv_as_of_numeric_announced_on_and_nc_expiration_boundary(tmp_path):
    """
    Pass 4 P2-7:
    1. Invalid explicit `as_of_cutoff` fails closed (`invalid_cutoff_rejected`), never falling back to EOD.
    2. CSV row-level `as_of` / `as-of` timestamp (`22:00Z`) rejected at `08:00Z` cutoff, accepted at `23:00Z`.
    3. Numeric `announced_on=20261011` and `"20261011"` rejected (never coerced to 1970 epoch nanoseconds).
    4. North Carolina `expiration_date="2026-10-23"` (inclusive through Oct 23) delta-vs-rate consistency:
       Oct 22 -> Oct 23 gives delta `0.0` (matching rate `0.0`), Oct 23 -> Oct 26 gives `+0.410` (matching `0.410`).
    """
    import json
    from src.live_fuel_feed import _AAA_CSV_PARSED_ROWS_CACHE
    from src.rvp_regulations import get_known_future_tax_deltas, resolve_point_in_time_tax_rate

    _AAA_CSV_PARSED_ROWS_CACHE.clear()
    aaa_dates = pd.bdate_range("2026-09-07", "2026-09-10")

    # 1. Invalid explicit as_of_cutoff fails closed (never accepts 22:00Z observation)
    csv_plain = (
        "State-Name,State-Abbreviation,Metro-Name,Regular,Mid-Grade,Premium,Diesel,Currency,Unit,Date\n"
        "Hawaii,HI,Honolulu,4.650,4.890,5.090,5.240,U.S Dollar,US Gallon,2026-09-08\n"
    )
    cache_plain = {
        "aaa_daily_csv_table_2026-09-08": {
            "date": "2026-09-08",
            "csv_text": csv_plain,
            "fetched_at": "2026-09-08T22:00:00Z",
        }
    }
    with patch("src.lookup_cache.global_cache.get", side_effect=lambda k, **kw: cache_plain.get(k)):
        for bad_cutoff in ("not-a-timestamp", "", 20260908, float("nan")):
            obs_bad, pub_bad, src_bad = get_observed_regional_retail_observations_with_metadata(
                "Honolulu_HI", aaa_dates, include_cached_aaa=True, as_of_cutoff=bad_cutoff
            )
            assert obs_bad == {}
            assert pub_bad == {}
            assert src_bad == "invalid_cutoff_rejected"

    # 2. CSV row-level `as_of` and `as-of` timestamp columns enforced against intraday cutoff
    for col_hdr in ("as_of", "as-of"):
        _AAA_CSV_PARSED_ROWS_CACHE.clear()
        csv_row_as_of = (
            f"State-Name,State-Abbreviation,Metro-Name,Regular,Mid-Grade,Premium,Diesel,Currency,Unit,Date,{col_hdr}\n"
            "Hawaii,HI,Honolulu,4.660,4.890,5.090,5.240,U.S Dollar,US Gallon,2026-09-08,2026-09-08T22:00:00Z\n"
        )
        cache_row = {
            "aaa_daily_csv_table_2026-09-08": {
                "date": "2026-09-08",
                "csv_text": csv_row_as_of,
            }
        }
        with patch("src.lookup_cache.global_cache.get", side_effect=lambda k, **kw: cache_row.get(k)):
            obs_08, _, _ = get_observed_regional_retail_observations_with_metadata(
                "Honolulu_HI", aaa_dates, include_cached_aaa=True, as_of_cutoff="2026-09-08T08:00:00Z"
            )
            obs_23, _, _ = get_observed_regional_retail_observations_with_metadata(
                "Honolulu_HI", aaa_dates, include_cached_aaa=True, as_of_cutoff="2026-09-08T23:00:00Z"
            )
        assert "2026-09-08" not in obs_08
        assert obs_23["2026-09-08"] == pytest.approx(4.660, abs=1e-4)

    # 3. Numeric `announced_on` (int / float / bool / non-ISO numeric string) rejected cleanly
    num_events_file = tmp_path / "numeric_announced_events.json"
    num_events_file.write_text(
        json.dumps([
            {
                "effective_date": "2026-10-12",
                "expiration_date": "2026-10-20",
                "announced_on": 20261011,
                "region": "Cincinnati_OH",
                "event_type": "EXCISE_TAX_HOLIDAY",
                "delta_tax_dollars": -0.385,
            },
            {
                "effective_date": "2026-10-12",
                "expiration_date": "2026-10-20",
                "announced_on": "20261011",
                "region": "Cincinnati_OH",
                "event_type": "EXCISE_TAX_HOLIDAY",
                "delta_tax_dollars": -0.385,
            },
            {
                "effective_date": "2026-10-12",
                "expiration_date": "2026-10-20",
                "announced_on": True,
                "region": "Cincinnati_OH",
                "event_type": "EXCISE_TAX_HOLIDAY",
                "delta_tax_dollars": -0.385,
            },
        ]),
        encoding="utf-8",
    )
    assert get_known_future_tax_deltas("Cincinnati_OH", "2026-10-09", horizon_days=5, events_path=str(num_events_file)) == 0.0
    assert resolve_point_in_time_tax_rate(
        "Cincinnati_OH",
        baseline_tax_rate=0.385,
        target_date="2026-10-14",
        as_of_date="2026-10-09",
        events_path=str(num_events_file),
    ) == pytest.approx(0.385, abs=1e-6)

    # Paired holiday/restoration: unannounced/invalid restoration intentionally preserves announced holiday rate
    paired_file = tmp_path / "paired_unannounced_restore.json"
    paired_file.write_text(
        json.dumps([
            {
                "effective_date": "2026-10-04",
                "announced_on": "2026-09-18",
                "region": "Cincinnati_OH",
                "event_type": "EXCISE_TAX_HOLIDAY",
                "delta_tax_dollars": -0.385,
            },
            {
                "effective_date": "2027-01-03",
                "announced_on": 20261220,  # invalid numeric announced_on -> rejected fail-closed
                "region": "Cincinnati_OH",
                "event_type": "EXCISE_TAX_RESTORATION",
                "delta_tax_dollars": 0.385,
            },
        ]),
        encoding="utf-8",
    )
    assert resolve_point_in_time_tax_rate(
        "Cincinnati_OH",
        baseline_tax_rate=0.385,
        target_date="2027-01-05",
        as_of_date="2026-12-30",
        events_path=str(paired_file),
    ) == pytest.approx(0.0, abs=1e-6)

    # 4. North Carolina inclusive `expiration_date="2026-10-23"` delta-vs-rate consistency
    for nc_hub in ("Charlotte_NC", "Greenville_NC"):
        rate_oct22 = resolve_point_in_time_tax_rate(nc_hub, 0.410, target_date="2026-10-22", as_of_date="2026-10-22")
        rate_oct23 = resolve_point_in_time_tax_rate(nc_hub, 0.410, target_date="2026-10-23", as_of_date="2026-10-22")
        rate_oct24 = resolve_point_in_time_tax_rate(nc_hub, 0.410, target_date="2026-10-24", as_of_date="2026-10-23")
        rate_oct26 = resolve_point_in_time_tax_rate(nc_hub, 0.410, target_date="2026-10-26", as_of_date="2026-10-23")
        assert rate_oct22 == pytest.approx(0.0, abs=1e-6)
        assert rate_oct23 == pytest.approx(0.0, abs=1e-6)
        assert rate_oct24 == pytest.approx(0.410, abs=1e-6)
        assert rate_oct26 == pytest.approx(0.410, abs=1e-6)

        # Thu Oct 22 -> Fri Oct 23 (h=1): still inside inclusive holiday -> delta MUST be 0.0
        delta_22_23 = get_known_future_tax_deltas(nc_hub, "2026-10-22", horizon_days=1)
        assert delta_22_23 == pytest.approx(rate_oct23 - rate_oct22, abs=1e-6)
        assert delta_22_23 == 0.0

        # Fri Oct 23 -> Mon Oct 26 (h=1): crosses Oct 24 restoration -> delta MUST be +0.410
        delta_23_26 = get_known_future_tax_deltas(nc_hub, "2026-10-23", horizon_days=1)
        assert delta_23_26 == pytest.approx(rate_oct26 - rate_oct23, abs=1e-6)
        assert delta_23_26 == pytest.approx(+0.410, abs=1e-6)


def test_pass4_p2_8_audit_unmatched_hub_accounting_and_all_unmatched_no_crash(tmp_path):
    """
    Pass 4 P2-8:
    Verifies `audit_matched_prospective_comparison()`:
    1. Partial-unmatched (one matched hub + one completely unmatched hub) accumulates
       `total_unmatched` and `total_regional_rows` BEFORE `if matched.empty: continue` and
       records the completely unmatched hub cleanly.
    2. All-unmatched input (0 matched rows across all hubs) completes cleanly without raising
       `ValueError: min() arg is an empty sequence`.
    3. `_query_local_lookup_cache_inventory_ro()` reads SQLite strictly read-only and reports
       accurate dynamic EIA/AAA counts.
    """
    import sqlite3
    from scripts.audit_issue_900_regional_remediation import (
        _query_local_lookup_cache_inventory_ro,
        audit_matched_prospective_comparison,
    )

    def _mk_row(fid, region, log_ts, tgt_date, base_p, pred_p, act_p, h=1):
        return {
            "forecast_id": fid,
            "log_timestamp": log_ts,
            "forecast_target_date": tgt_date,
            "forecast_horizon_days": h,
            "region": region,
            "model_version": "v1.6-Ipatieff",
            "run_type": "LIVE_PROSPECTIVE",
            "current_base_price": base_p,
            "predicted_5d_price": pred_p,
            "quant_baseline_5d_price": pred_p,
            "actual_5d_price": act_p,
            "error_dollars": abs(act_p - pred_p),
            "directional_hit": 1.0,
            "within_95ci_hit": 1.0,
            "data_source_provenance": f"eia_retail_feed:{region}",
            "is_retroactive_backtest": False,
        }

    # 1. Partial-unmatched: Cincinnati_OH has 2 matched rows; Newark_DE has 3 completely unmatched rows
    df_partial = pd.DataFrame([
        _mk_row("nat_1", "National", "2026-12-01 04:00:00", "2026-12-02", 2.40, 2.42, 2.41),
        _mk_row("nat_2", "National", "2026-12-02 04:00:00", "2026-12-03", 2.41, 2.43, 2.42),
        _mk_row("cin_1", "Cincinnati_OH", "2026-12-01 05:00:00", "2026-12-02", 3.10, 3.12, 3.11),
        _mk_row("cin_2", "Cincinnati_OH", "2026-12-02 05:00:00", "2026-12-03", 3.11, 3.13, 3.12),
        # Newark rows occur BEFORE National issuance or on dates with no National row -> 3/3 unmatched!
        _mk_row("nwk_1", "Newark_DE", "2026-12-01 01:00:00", "2026-12-02", 3.30, 3.31, 3.32),
        _mk_row("nwk_2", "Newark_DE", "2026-12-03 05:00:00", "2026-12-04", 3.31, 3.32, 3.33),
        _mk_row("nwk_3", "Newark_DE", "2026-12-04 05:00:00", "2026-12-05", 3.32, 3.33, 3.34),
    ])
    res_partial = audit_matched_prospective_comparison(df_partial)
    assert res_partial["total_regional_rows"] == 5
    assert res_partial["total_matched"] == 2
    assert res_partial["total_unmatched"] == 3
    assert len(res_partial["hub_results"]) == 1
    assert res_partial["hub_results"][0]["region"] == "Cincinnati_OH"
    assert len(res_partial["unmatched_only_hubs"]) == 1
    assert res_partial["unmatched_only_hubs"][0] == {
        "region": "Newark_DE",
        "total_rows": 3,
        "matched": 0,
        "unmatched": 3,
    }

    # 2. All-unmatched: zero National rows -> MUST NOT raise ValueError on min()/max()
    df_all_unmatched = pd.DataFrame([
        _mk_row("cin_u1", "Cincinnati_OH", "2026-12-01 05:00:00", "2026-12-02", 3.10, 3.12, 3.11),
        _mk_row("cin_u2", "Cincinnati_OH", "2026-12-02 05:00:00", "2026-12-03", 3.11, 3.13, 3.12),
        _mk_row("nwk_u1", "Newark_DE", "2026-12-01 05:00:00", "2026-12-02", 3.30, 3.31, 3.32),
        _mk_row("nwk_u2", "Newark_DE", "2026-12-02 05:00:00", "2026-12-03", 3.31, 3.32, 3.33),
    ])
    res_all_unm = audit_matched_prospective_comparison(df_all_unmatched)
    assert res_all_unm["hub_results"] == []
    assert res_all_unm["total_regional_rows"] == 4
    assert res_all_unm["total_matched"] == 0
    assert res_all_unm["total_unmatched"] == 4
    assert len(res_all_unm["unmatched_only_hubs"]) == 2

    # 3. Dynamic read-only SQLite lookup_cache inventory (with real metadata verification, Pass 5 P2-8)
    db_file = tmp_path / "ro_inventory.sqlite"
    con = sqlite3.connect(str(db_file))
    try:
        con.execute("CREATE TABLE lookup_cache (key TEXT PRIMARY KEY, value TEXT)")
        con.execute(
            "INSERT INTO lookup_cache VALUES (?, ?)",
            ("eia_retail_series_GASREGWOH", '{"2026-09-21": 3.10}'),
        )
        con.execute(
            "INSERT INTO lookup_cache VALUES (?, ?)",
            ("eia_retail_series_GASREGW01B", '{"2026-09-14": 3.31, "2026-09-21": 3.34}'),
        )
        # Partial companion meta lacking actual_series_id and bool flags MUST be counted as UNVERIFIED!
        con.execute(
            "INSERT INTO lookup_cache VALUES (?, ?)",
            ("eia_retail_series_meta_GASREGW01B", '{"actual_source": "eia_api_v2"}'),
        )
        con.execute(
            "INSERT INTO lookup_cache VALUES (?, ?)",
            ("eia_retail_series_GASREGW01C", '{"2026-09-14": 3.10, "2026-09-21": 3.12}'),
        )
        # Disallowed actual_series_id (wrong product/region) MUST also be counted as UNVERIFIED!
        con.execute(
            "INSERT INTO lookup_cache VALUES (?, ?)",
            (
                "eia_retail_series_meta_GASREGW01C",
                '{"actual_source": "eia_api_v2", "actual_series_id": "GASDESMWW", '
                '"is_broader_geography_fallback": false, "is_snapshot_fallback": false}',
            ),
        )
        con.execute(
            "INSERT INTO lookup_cache VALUES (?, ?)",
            ("eia_retail_series_GASREGWMW", '{"2026-09-14": 3.05, "2026-09-21": 3.09}'),
        )
        # Complete, canonical companion metadata IS counted as VERIFIED!
        con.execute(
            "INSERT INTO lookup_cache VALUES (?, ?)",
            (
                "eia_retail_series_meta_GASREGWMW",
                '{"actual_source": "eia_api_v2", "actual_series_id": "EMM_EPMR_PTE_R20_DPG", '
                '"is_broader_geography_fallback": false, "is_snapshot_fallback": false}',
            ),
        )
        con.execute(
            "INSERT INTO lookup_cache VALUES (?, ?)",
            ("aaa_daily_csv_table_2026-12-04", '{"date": "2026-12-04", "csv_text": "Date,Regular\\n2026-12-04,3.50\\n"}'),
        )
        con.execute(
            "INSERT INTO lookup_cache VALUES (?, ?)",
            ("aaa_daily_csv_table_2026-12-05", '{"missing": true}'),
        )
        con.commit()
    finally:
        con.close()

    inv = _query_local_lookup_cache_inventory_ro(db_file)
    assert inv["exists"] is True
    assert inv["eia_series_total"] == 4
    assert inv["eia_series_verified"] == 1
    assert inv["eia_series_unverified"] == 3
    assert inv["eia_single_date_unverified"] == 1
    by_sid = {item["series_id"]: item for item in inv["eia_details"]}
    assert by_sid["GASREGWMW"]["has_meta"] is True
    assert by_sid["GASREGW01B"]["has_meta"] is False  # partial {"actual_source": "eia_api_v2"} rejected!
    assert by_sid["GASREGW01C"]["has_meta"] is False  # wrong-product GASDESMWW rejected!
    assert by_sid["GASREGWOH"]["has_meta"] is False   # missing companion meta rejected!
    assert inv["aaa_metro_populated"] == ["2026-12-04"]
    assert inv["aaa_metro_missing"] == 1
    assert inv["aaa_unique_populated_dates"] == ["2026-12-04"]


def test_pass5_p1_1_canonical_series_allowlist_and_provenance_hardening(tmp_path):
    """
    Pass 5 P1-1:
    Verifies canonical per-series product & geography allowlist (`_allowed_actual_series_ids`)
    and strict provenance verification across `EIARetailFeed`, cold SQLite `LookupCache`,
    ordinary feed wrappers, `get_retail_price_for_date()`,
    `get_observed_regional_retail_observations_with_metadata()`, `get_regional_retail_history()`,
    `lookup_retail_history_provenance()`, and `_resolve_genuine_oos_retail_series()`.

    Covers every Codex Pass 4 case for `Newark_DE` (`GASREGW01B`):
    - `GASDESMWW` (Midwest diesel, including via cold SQLite cache),
    - `GASREGWCA` (California gasoline),
    - `not_a_series`,
    - lowercase `gasregw`,
    - ordinary feed wrappers with contradictory metadata,
    - attached `eia_weekly_filled` without `actual_series_id`,
    - attached genuine metadata with `actual_source="synthetic"`,
    - `explicit_test_observed` with national ID / numeric `0` / outside test env.
    """
    from src.eia_retail_feed import (
        _allowed_actual_series_ids,
        _is_broader_geography_series,
        _is_national_series_id,
        lookup_retail_history_provenance,
    )
    from src.locations.runner import _resolve_production_ecm_fit_series
    from src.lookup_cache import LookupCache

    # 1. Canonical allowlist & case-insensitive helpers
    assert _allowed_actual_series_ids("GASREGW01B", region="Newark_DE") == frozenset(
        {"GASREGW01B", "EMM_EPMR_PTE_R1Y_DPG"}
    )
    assert "GASREGMWW" in _allowed_actual_series_ids("GASREGWMW", region="Tulsa_OK")
    assert "EMM_EPMR_PTE_YORD_DPG" in _allowed_actual_series_ids("GASREGWCHI", region="Chicago_IL")
    assert _allowed_actual_series_ids("GASREGW5XCA", region="Honolulu_HI") == frozenset()
    assert _allowed_actual_series_ids("GASREGW", region="Newark_DE") == frozenset()
    assert _allowed_actual_series_ids("GASDESW", region="National") == frozenset()
    assert _allowed_actual_series_ids("GASREGW", region="National") == frozenset(
        {"GASREGW", "EMM_EPMR_PTE_NUS_DPG"}
    )
    assert _is_national_series_id("gasregw") is True
    assert _is_national_series_id("  emm_epmr_pte_nus_dpg ") is True
    assert _is_broader_geography_series("gasregw01b", "gasregecw") is True
    assert _is_broader_geography_series("GASREGW01B", "gasregecw") is True

    dates = pd.bdate_range("2026-08-31", "2026-09-25")
    sample_hist = {
        "2026-08-31": 3.31,
        "2026-09-07": 3.35,
        "2026-09-14": 3.39,
        "2026-09-21": 3.42,
    }

    def _assert_newark_rejected(feed_obj):
        assert feed_obj.get_retail_price_for_date("Newark_DE", "2026-09-14") is None
        obs, _, src = get_observed_regional_retail_observations_with_metadata(
            "Newark_DE", dates, feed=feed_obj, include_cached_aaa=False
        )
        assert obs == {}
        assert src == "none"
        s_hist = get_regional_retail_history("Newark_DE", dates, live_price=3.40, feed=feed_obj)
        meta = s_hist.attrs["retail_history_meta"]
        assert meta["is_proxy_or_fallback"] is True
        assert meta["raw_observed_prices"] == {}
        mkt = pd.DataFrame({"date": dates, "gasoline_rbob": np.full(len(dates), 2.40)})
        attach_retail_history_column(mkt, "newark_retail_gasoline", s_hist)
        with patch("src.lookup_cache.global_cache.get", return_value=None):
            oos = _resolve_genuine_oos_retail_series(
                "Newark_DE", mkt["date"], mkt["newark_retail_gasoline"], "newark_retail_gasoline", mkt
            )
        assert oos["has_genuine_observations"] is False
        assert oos["training_series_is_genuine"] is False
        assert _resolve_production_ecm_fit_series(oos, s_hist, 3.40) is None

    # 2. Cold SQLite LookupCache tests for Newark_DE (GASREGW01B)
    for bad_actual_sid in ("GASDESMWW", "GASREGWCA", "not_a_series", "gasregw"):
        db_p = tmp_path / f"cold_{bad_actual_sid}.sqlite"
        real_cache = LookupCache(db_path=str(db_p))
        with patch.dict(
            os.environ,
            {
                "TURSO_DATABASE_URL": "",
                "TURSO_AUTH_TOKEN": "",
                "CLOUDFLARE_CACHE_URL": "",
                "CLOUDFLARE_AUTH_TOKEN": "",
                "TESTING": "1",
                "TEST_EIA_FORCE": "1",
                "EIA_API_KEY": "",
            },
        ):
            real_cache.set("eia_retail_series_GASREGW01B", dict(sample_hist), ttl_seconds=86400)
            real_cache.set(
                "eia_retail_series_meta_GASREGW01B",
                {
                    "actual_source": "eia_api_v2",
                    "actual_series_id": bad_actual_sid,
                    "is_broader_geography_fallback": False,
                    "is_snapshot_fallback": False,
                },
                ttl_seconds=86400,
            )
            # Clear in-memory tier to force genuine cold SQLite hit
            real_cache._memory_cache.clear()
            feed_cold = EIARetailFeed()
            with patch("src.lookup_cache.global_cache", real_cache), \
                 patch("src.eia_api_client.get_eia_client", side_effect=RuntimeError("offline")), \
                 patch("urllib.request.urlopen", side_effect=OSError("offline")):
                _, meta_cold = feed_cold.fetch_series_history_with_metadata("GASREGW01B")
                assert meta_cold["is_unverified_legacy_cache"] is True, bad_actual_sid
                _assert_newark_rejected(feed_cold)

    # Positive control: genuine Newark_DE EIA v2 code in cold SQLite cache IS accepted
    db_ok = tmp_path / "cold_ok_newark.sqlite"
    ok_cache = LookupCache(db_path=str(db_ok))
    with patch.dict(
        os.environ,
        {
            "TURSO_DATABASE_URL": "",
            "TURSO_AUTH_TOKEN": "",
            "CLOUDFLARE_CACHE_URL": "",
            "CLOUDFLARE_AUTH_TOKEN": "",
            "TESTING": "1",
            "TEST_EIA_FORCE": "1",
            "EIA_API_KEY": "",
        },
    ):
        ok_cache.set("eia_retail_series_GASREGW01B", dict(sample_hist), ttl_seconds=86400)
        ok_cache.set(
            "eia_retail_series_meta_GASREGW01B",
            {
                "actual_source": "eia_api_v2",
                "actual_series_id": "EMM_EPMR_PTE_R1Y_DPG",
                "is_broader_geography_fallback": False,
                "is_snapshot_fallback": False,
            },
            ttl_seconds=86400,
        )
        ok_cache._memory_cache.clear()
        feed_ok = EIARetailFeed()
        with patch("src.lookup_cache.global_cache", ok_cache):
            _, meta_ok = feed_ok.fetch_series_history_with_metadata("GASREGW01B")
            assert meta_ok["is_unverified_legacy_cache"] is False
            assert feed_ok.get_retail_price_for_date("Newark_DE", "2026-09-14") == pytest.approx(3.39, abs=1e-4)

    # 3. Ordinary feed wrappers (non-EIARetailFeed, non-Mock) with contradictory metadata
    contradictory_wrapper_metas = [
        {
            "requested_series_id": "GASREGWCA",
            "actual_source": "eia_api_v2",
            "actual_series_id": "GASREGW01B",
            "is_broader_geography_fallback": False,
            "is_snapshot_fallback": False,
        },
        {
            "actual_source": "eia_api_v2",
            "actual_series_id": "GASREGW01B",
            "is_broader_geography_fallback": False,
            "is_snapshot_fallback": False,
            "is_proxy_or_fallback": True,
        },
        {
            "actual_source": "eia_api_v2",
            "actual_series_id": "GASREGW01B",
            "is_broader_geography_fallback": False,
            "is_snapshot_fallback": False,
            "retail_source": "static_fallback",
        },
        {
            "actual_source": "eia_api_v2",
            "actual_series_id": "GASREGW01B",
            "is_broader_geography_fallback": False,
            "is_snapshot_fallback": False,
            "is_unverified_legacy_cache": 0,
        },
        {
            "actual_source": "eia_api_v2",
            "actual_series_id": "GASDESMWW",
            "is_broader_geography_fallback": False,
            "is_snapshot_fallback": False,
        },
        {
            "region": "Oakland_CA",
            "actual_source": "eia_api_v2",
            "actual_series_id": "GASREGW01B",
            "is_broader_geography_fallback": False,
            "is_snapshot_fallback": False,
        },
    ]
    for w_meta in contradictory_wrapper_metas:
        class _OrdinaryWrapper:
            def __init__(self, payload_meta):
                self._payload_meta = payload_meta

            def fetch_series_history(self, sid: str):
                return dict(sample_hist) if sid == "GASREGW01B" else {}

            def get_series_metadata(self, sid: str):
                return dict(self._payload_meta)

        wrap = _OrdinaryWrapper(w_meta)
        obs_w, _, src_w = get_observed_regional_retail_observations_with_metadata(
            "Newark_DE", dates, feed=wrap, include_cached_aaa=False
        )
        assert obs_w == {}, w_meta
        assert src_w == "none", w_meta
        s_w = get_regional_retail_history("Newark_DE", dates, live_price=3.40, feed=wrap)
        assert s_w.attrs["retail_history_meta"]["is_proxy_or_fallback"] is True, w_meta
        assert s_w.attrs["retail_history_meta"]["raw_observed_prices"] == {}, w_meta

    # 4. Attached retail provenance checks in lookup_retail_history_provenance()
    bad_attached_metas = [
        # eia_weekly_filled missing actual_series_id
        {
            "region": "Newark_DE",
            "retail_source": "eia_weekly_filled",
            "selected_series_id": "GASREGW01B",
            "actual_source": "eia_api_v2",
            "is_proxy_or_fallback": False,
            "is_broader_geography_fallback": False,
            "is_snapshot_fallback": False,
            "is_unverified_legacy_cache": False,
            "raw_observed_prices": sample_hist,
        },
        # genuine metadata with actual_source="synthetic"
        {
            "region": "Newark_DE",
            "retail_source": "eia_weekly_filled",
            "selected_series_id": "GASREGW01B",
            "actual_series_id": "GASREGW01B",
            "actual_source": "synthetic",
            "is_proxy_or_fallback": False,
            "is_broader_geography_fallback": False,
            "is_snapshot_fallback": False,
            "is_unverified_legacy_cache": False,
            "raw_observed_prices": sample_hist,
        },
        # genuine metadata with wrong product/region actual_series_id
        {
            "region": "Newark_DE",
            "retail_source": "eia_weekly_filled",
            "selected_series_id": "GASREGW01B",
            "actual_series_id": "GASDESMWW",
            "actual_source": "eia_api_v2",
            "is_proxy_or_fallback": False,
            "is_broader_geography_fallback": False,
            "is_snapshot_fallback": False,
            "is_unverified_legacy_cache": False,
            "raw_observed_prices": sample_hist,
        },
        {
            "region": "Newark_DE",
            "retail_source": "eia_weekly_filled",
            "selected_series_id": "GASREGW01B",
            "actual_series_id": "GASREGWCA",
            "actual_source": "eia_api_v2",
            "is_proxy_or_fallback": False,
            "is_broader_geography_fallback": False,
            "is_snapshot_fallback": False,
            "is_unverified_legacy_cache": False,
            "raw_observed_prices": sample_hist,
        },
        {
            "region": "Newark_DE",
            "retail_source": "eia_weekly_filled",
            "selected_series_id": "GASREGW01B",
            "actual_series_id": "gasregw",
            "actual_source": "eia_api_v2",
            "is_proxy_or_fallback": False,
            "is_broader_geography_fallback": False,
            "is_snapshot_fallback": False,
            "is_unverified_legacy_cache": False,
            "raw_observed_prices": sample_hist,
        },
        # explicit_test_observed with national actual_series_id on non-national region
        {
            "region": "Newark_DE",
            "retail_source": "explicit_test_observed",
            "actual_series_id": "GASREGW",
            "is_proxy_or_fallback": False,
        },
        {
            "region": "Newark_DE",
            "retail_source": "explicit_test_observed",
            "actual_series_id": "gasregw",
            "is_proxy_or_fallback": False,
        },
        # explicit_test_observed with numeric 0 instead of strict bool False
        {
            "region": "Newark_DE",
            "retail_source": "explicit_test_observed",
            "is_proxy_or_fallback": 0,
        },
        {
            "region": "Newark_DE",
            "retail_source": "explicit_test_observed",
            "is_proxy_or_fallback": False,
            "is_snapshot_fallback": 0,
        },
    ]
    for bm in bad_attached_metas:
        s_bad = pd.Series(np.linspace(3.30, 3.45, len(dates)), index=range(len(dates)), dtype=float)
        s_bad.attrs["retail_history_meta"] = dict(bm)
        assert lookup_retail_history_provenance("Newark_DE", series=s_bad) is None, bm

    # 5. explicit_test_observed MUST be rejected outside test environments
    s_test_only = pd.Series(np.linspace(3.30, 3.45, len(dates)), index=range(len(dates)), dtype=float)
    s_test_only.attrs["retail_history_meta"] = {
        "region": "Newark_DE",
        "retail_source": "explicit_test_observed",
        "is_proxy_or_fallback": False,
    }
    assert lookup_retail_history_provenance("Newark_DE", series=s_test_only) is not None
    prod_env = {
        k: v for k, v in os.environ.items() if k not in ("TESTING", "PYTEST_CURRENT_TEST")
    }
    with patch.dict(os.environ, prod_env, clear=True):
        assert lookup_retail_history_provenance("Newark_DE", series=s_test_only) is None
    with patch.dict(os.environ, {**prod_env, "TESTING": "0"}, clear=True):
        assert lookup_retail_history_provenance("Newark_DE", series=s_test_only) is None


def test_pass5_p1_2_real_vintage_store_schema_and_vintages_json_as_of(tmp_path):
    """
    Pass 5 P1-2:
    1. Creates a real isolated `DatabaseClient` + `VintageStore.record_observation()` and
       confirms `EIARetailFeed.fetch_series_history()` reads `$3.21` (matching `schema.sql`
       `published_at`/`fetched_at` columns) and preserves `max(published_at, fetched_at)`
       in `obs_availability_dates`.
    2. Verifies step 5 (`vintages_json_history`) preserves record-level `as_of` metadata so a
       May 11 observation with May 20 `as_of` is excluded from a May 15 causal base, and
       skips malformed availability timestamps cleanly.
    """
    from src.db.client import DatabaseClient
    from src.vintage_store import VintageStore

    # 1. Real isolated DatabaseClient + VintageStore
    db_path = tmp_path / "isolated_vintage.db"
    db = DatabaseClient(sqlite_path=str(db_path))
    vs = VintageStore(db=db)
    vs.record_observation(
        feed="eia_retail",
        entity="GASREGWOH",
        obs_date="2026-05-04",
        values={"price": 3.21},
        published_at="2026-05-05T14:00:00Z",
        fetched_at="2026-05-05T16:30:00Z",
        quality="LIVE",
    )
    vs.record_observation(
        feed="eia_retail",
        entity="GASREGWOH",
        obs_date="2026-05-11",
        values={"price": 3.49},
        published_at="2026-05-20T12:00:00Z",
        fetched_at="2026-05-20T15:00:00Z",
        quality="LIVE",
    )

    feed_vs = EIARetailFeed()
    with patch.dict(os.environ, {"TESTING": "1", "TEST_EIA_FORCE": "1", "EIA_API_KEY": ""}), \
         patch("src.lookup_cache.global_cache.get", return_value=None), \
         patch("src.lookup_cache.global_cache.set"), \
         patch("src.eia_api_client.get_eia_client", side_effect=RuntimeError("offline")), \
         patch("urllib.request.urlopen", side_effect=OSError("offline")), \
         patch("src.db.client.get_db", return_value=db), \
         patch.object(feed_vs, "load_eia_retail_vintages", return_value=[]):
        hist_vs, meta_vs = feed_vs.fetch_series_history_with_metadata("GASREGWOH")

    assert hist_vs["2026-05-04"] == pytest.approx(3.21, abs=1e-4)
    assert hist_vs["2026-05-11"] == pytest.approx(3.49, abs=1e-4)
    assert meta_vs["actual_source"] == "vintage_store"
    assert meta_vs["actual_series_id"] == "GASREGWOH"
    assert meta_vs["is_unverified_legacy_cache"] is False
    assert meta_vs["obs_availability_dates"]["2026-05-04"] == "2026-05-05T16:30:00Z"
    assert meta_vs["obs_availability_dates"]["2026-05-11"] == "2026-05-20T15:00:00Z"

    # 2. Step 5 (`vintages_json_history`) preserves record-level `as_of` and excludes May 11
    #    (as_of May 20) from a May 15 causal base; malformed `as_of` record skipped cleanly.
    json_vintages = [
        {
            "series_id": "GASREGWOH",
            "as_of": "2026-05-05T14:00:00Z",
            "history": {"2026-04-27": 3.18, "2026-05-04": 3.21},
        },
        {
            "series_id": "GASREGWOH",
            "as_of": "2026-05-20T10:00:00Z",
            "history": {"2026-05-11": 3.88},
        },
        {
            "series_id": "GASREGWOH",
            "as_of": "not-a-timestamp",
            "history": {"2026-04-20": 3.01},
        },
    ]
    feed_json = EIARetailFeed()
    with patch.dict(os.environ, {"TESTING": "1", "TEST_EIA_FORCE": "1", "EIA_API_KEY": ""}), \
         patch("src.lookup_cache.global_cache.get", return_value=None), \
         patch("src.lookup_cache.global_cache.set"), \
         patch("src.eia_api_client.get_eia_client", side_effect=RuntimeError("offline")), \
         patch("urllib.request.urlopen", side_effect=OSError("offline")), \
         patch("src.db.client.get_db", side_effect=RuntimeError("no db")), \
         patch.object(feed_json, "load_eia_retail_vintages", return_value=json_vintages):
        hist_j, meta_j = feed_json.fetch_series_history_with_metadata("GASREGWOH")

    assert "2026-04-20" not in hist_j  # Malformed record skipped cleanly
    assert hist_j["2026-05-04"] == pytest.approx(3.21, abs=1e-4)
    assert hist_j["2026-05-11"] == pytest.approx(3.88, abs=1e-4)
    assert meta_j["actual_source"] == "vintages_json_history"
    assert meta_j["obs_availability_dates"]["2026-05-11"] == "2026-05-20T10:00:00Z"

    may15_dates = pd.bdate_range("2026-04-27", "2026-05-15")
    s_j = get_regional_retail_history("Cincinnati_OH", may15_dates, live_price=3.30, feed=feed_json)
    mkt_j = pd.DataFrame({"date": may15_dates, "gasoline_rbob": np.full(len(may15_dates), 2.40)})
    attach_retail_history_column(mkt_j, "cincinnati_oh_retail_gasoline", s_j)
    oos_j = _resolve_genuine_oos_retail_series(
        "Cincinnati_OH", mkt_j["date"], mkt_j["cincinnati_oh_retail_gasoline"], "cincinnati_oh_retail_gasoline", mkt_j
    )
    assert oos_j["has_genuine_observations"] is True
    # Causal base on 2026-05-15 MUST stay at May 4 ($3.21), NEVER $3.88 (May 11, available May 20)!
    assert float(oos_j["causal_base_by_date"].loc[pd.Timestamp("2026-05-15")]) == pytest.approx(3.21, abs=1e-4)
    assert pd.isna(oos_j["observed_target_by_date"].loc[pd.Timestamp("2026-05-11")])


def test_pass5_p1_3_publication_aware_series_selection_no_unpublished_ohio_flip():
    """
    Pass 5 P1-3:
    Reproduces Codex's exact Ohio fixture (225 business days ending 2026-05-15):
    - Varying `GASREGWMW` history across all Mondays in span.
    - Baseline `GASREGWOH` has 1 published observation (`2025-07-07`: `$3.30`).
    - Perturbed `GASREGWOH` adds a 2nd observation (`2026-05-11`: `$3.30`) with availability
      `2026-05-20T00:00:00Z` (unpublished under the `2026-05-15` cutoff).
    Asserts `selected_series_id` stays `GASREGWMW` and `0/225` earlier causal bases, hybrid
    predictions, and quant predictions change (`max_delta == 0.0`).
    """
    dates = pd.bdate_range(end="2026-05-15", periods=225)
    rng = np.random.default_rng(513)
    rbob = 2.35 + np.cumsum(rng.normal(0.0, 0.015, len(dates)))
    mon_dts = [d for d in dates if d.weekday() == 0]
    mw_hist = {
        d.strftime("%Y-%m-%d"): round(3.15 + 0.12 * np.sin(i * 0.35), 3)
        for i, d in enumerate(mon_dts)
    }

    def _run_case(oh_hist, oh_avail):
        class _PubAwareFeed(EIARetailFeed):
            def fetch_series_history(self, sid: str):
                if sid == "GASREGWOH":
                    self._series_meta_cache[sid] = self._default_series_meta(
                        sid,
                        actual_source="eia_api_v2",
                        actual_series_id="EMM_EPMR_PTE_SOH_DPG",
                        obs_availability_dates=oh_avail,
                    )
                    return dict(oh_hist)
                if sid == "GASREGWMW":
                    self._series_meta_cache[sid] = self._default_series_meta(
                        sid,
                        actual_source="eia_api_v2",
                        actual_series_id="EMM_EPMR_PTE_R20_DPG",
                    )
                    return dict(mw_hist)
                return {}

        feed_c = _PubAwareFeed()
        ret_s = get_regional_retail_history("Cincinnati_OH", dates, live_price=3.25, feed=feed_c)
        mkt = pd.DataFrame({"date": dates, "gasoline_rbob": rbob})
        attach_retail_history_column(mkt, "cincinnati_oh_retail_gasoline", ret_s)
        oos = _resolve_genuine_oos_retail_series(
            "Cincinnati_OH", mkt["date"], mkt["cincinnati_oh_retail_gasoline"], "cincinnati_oh_retail_gasoline", mkt
        )
        whl_h = np.full(len(dates), 0.02, dtype=float)
        whl_q = np.full(len(dates), 0.01, dtype=float)
        hp, hq, _ = _evaluate_historical_ecm_and_oos_maes(
            region_key="Cincinnati_OH",
            horizon_days=5,
            h_test_dates=mkt["date"],
            rbob_hist=mkt["gasoline_rbob"],
            whl_delta_hybrid_hist=whl_h,
            whl_delta_quant_hist=whl_q,
            hist_base=mkt["cincinnati_oh_retail_gasoline"],
            ca_mult=1.0,
            is_ca=False,
            oos_retail_info=oos,
            eval_ecm_model=None,
        )
        return (
            ret_s.attrs["retail_history_meta"]["selected_series_id"],
            oos["causal_base_aligned"].to_numpy(dtype=float),
            hp.to_numpy(dtype=float),
            hq.to_numpy(dtype=float),
        )

    sid0, cb0, hp0, hq0 = _run_case({"2025-07-07": 3.30}, {})
    sid1, cb1, hp1, hq1 = _run_case(
        {"2025-07-07": 3.30, "2026-05-11": 3.30},
        {"2026-05-11": "2026-05-20T00:00:00Z"},
    )
    sid2, cb2, hp2, hq2 = _run_case(
        {"2025-07-07": 3.30, "2026-05-11": 3.30},
        {"2026-05-11": "malformed-availability"},
    )
    assert sid0 == "GASREGWMW"
    assert sid1 == "GASREGWMW"
    assert sid2 == "GASREGWMW"
    for arr0, arr1 in ((cb0, cb1), (hp0, hp1), (hq0, hq1), (cb0, cb2), (hp0, hp2), (hq0, hq2)):
        assert np.array_equal(np.isnan(arr0), np.isnan(arr1))
        finite_m = np.isfinite(arr0)
        assert float(np.max(np.abs(arr0[finite_m] - arr1[finite_m]))) == 0.0


def test_pass5_p1_4_intraday_utc_availability_and_eia_minimum_floor():
    """
    Pass 5 P1-4:
    1. `2026-05-15T08:00:00Z` origin vs `2026-05-15T22:00:00Z` publication (+$0.05 perturbation)
       for BOTH EIA (primary + secondary ECM coefficients & causal bases) and AAA (Honolulu_HI
       causal bases & ECM coefficients) -> exact `0.0` delta.
    2. Malformed `obs_availability_dates` entry is dropped fail-closed (never reverted to
       scheduled EIA publication date).
    3. Attached availability metadata cannot move an EIA Tuesday/Wednesday release earlier to
       Monday/Tuesday (enforces `max(compute_eia_weekly_publication_date(obs_ts), avail_ts)`).
    """
    from src.asymmetric_ecm import AsymmetricECM
    from src.live_fuel_feed import _AAA_CSV_PARSED_ROWS_CACHE
    from src.locations.runner import _build_observed_retail_maps, _resolve_production_ecm_fit_series

    # Build 90 business days ending 2026-05-15 with intraday 08:00:00Z timestamps
    base_bdays = pd.bdate_range(end="2026-05-15", periods=90)
    intraday_dates = pd.Series(
        [pd.Timestamp(f"{d.strftime('%Y-%m-%d')}T08:00:00Z") for d in base_bdays]
    )
    rng = np.random.default_rng(514)
    rbob = 2.35 + np.cumsum(rng.normal(0.0, 0.018, len(base_bdays)))
    mon_dts = [d for d in base_bdays if d.weekday() == 0]
    eia_base = {
        d.strftime("%Y-%m-%d"): round(float(rbob[base_bdays.get_loc(d)] + 0.92 + 0.05 * np.sin(i)), 3)
        for i, d in enumerate(mon_dts)
    }

    # 1a. EIA intraday 08:00Z origin vs 22:00Z publication (+$0.05 perturbation on 2026-05-11)
    def _run_eia_intraday(may11_price: float):
        hist_mod = dict(eia_base)
        hist_mod["2026-05-11"] = may11_price
        avail_map = {"2026-05-11": "2026-05-15T22:00:00Z"}

        class _IntradayEIAFeed(EIARetailFeed):
            def fetch_series_history(self, sid: str):
                if sid in ("GASREGWOH", "GASREGWMW"):
                    v2 = "EMM_EPMR_PTE_SOH_DPG" if sid == "GASREGWOH" else "EMM_EPMR_PTE_R20_DPG"
                    self._series_meta_cache[sid] = self._default_series_meta(
                        sid,
                        actual_source="eia_api_v2",
                        actual_series_id=v2,
                        obs_availability_dates=avail_map,
                    )
                    return dict(hist_mod)
                return {}

        f_in = _IntradayEIAFeed()
        s_oh = get_regional_retail_history("Cincinnati_OH", intraday_dates, live_price=3.32, feed=f_in)
        s_ky = get_regional_retail_history("Cincinnati_KY", intraday_dates, live_price=3.20, feed=f_in)
        mkt = pd.DataFrame({"date": intraday_dates, "gasoline_rbob": rbob})
        attach_retail_history_column(mkt, "cincinnati_oh_retail_gasoline", s_oh)
        attach_retail_history_column(mkt, "cincinnati_ky_retail_gasoline", s_ky)

        oos_oh = _resolve_genuine_oos_retail_series(
            "Cincinnati_OH", mkt["date"], mkt["cincinnati_oh_retail_gasoline"], "cincinnati_oh_retail_gasoline", mkt
        )
        oos_ky = _resolve_genuine_oos_retail_series(
            "Cincinnati_KY", mkt["date"], mkt["cincinnati_ky_retail_gasoline"], "cincinnati_ky_retail_gasoline", mkt
        )
        fit_oh = _resolve_production_ecm_fit_series(oos_oh, s_oh, 3.32)
        fit_ky = _resolve_production_ecm_fit_series(oos_ky, s_ky, 3.20)
        assert fit_oh is not None and fit_ky is not None
        ecm_oh = AsymmetricECM(wholesale_lags=3, retail_lags=2).fit(fit_oh, mkt["gasoline_rbob"])
        ecm_ky = AsymmetricECM(wholesale_lags=3, retail_lags=2).fit(fit_ky, mkt["gasoline_rbob"])
        return (
            oos_oh["causal_base_aligned"].to_numpy(dtype=float),
            oos_ky["causal_base_aligned"].to_numpy(dtype=float),
            (
                ecm_oh.alpha_pos,
                ecm_oh.alpha_neg,
                ecm_oh.beta,
                ecm_oh.equilibrium_margin_c,
                ecm_oh.intercept_dynamic,
                tuple(ecm_oh.gamma_pos_coefs),
                tuple(ecm_oh.gamma_neg_coefs),
                tuple(ecm_oh.delta_coefs),
            ),
            (
                ecm_ky.alpha_pos,
                ecm_ky.alpha_neg,
                ecm_ky.beta,
                ecm_ky.equilibrium_margin_c,
                ecm_ky.intercept_dynamic,
                tuple(ecm_ky.gamma_pos_coefs),
                tuple(ecm_ky.gamma_neg_coefs),
                tuple(ecm_ky.delta_coefs),
            ),
        )

    oh_cb0, ky_cb0, oh_c0, ky_c0 = _run_eia_intraday(eia_base["2026-05-11"])
    oh_cb1, ky_cb1, oh_c1, ky_c1 = _run_eia_intraday(eia_base["2026-05-11"] + 0.05)
    assert np.allclose(oh_cb0, oh_cb1, atol=0.0, rtol=0.0, equal_nan=True)
    assert np.allclose(ky_cb0, ky_cb1, atol=0.0, rtol=0.0, equal_nan=True)
    assert oh_c0 == oh_c1
    assert ky_c0 == ky_c1

    # 1b. AAA intraday 08:00Z origin vs 22:00Z publication (+$0.05 perturbation on 2026-05-15)
    _AAA_CSV_PARSED_ROWS_CACHE.clear()
    aaa_cache_base = {}
    for i, d in enumerate(base_bdays):
        ds = d.strftime("%Y-%m-%d")
        p_val = round(float(rbob[i] + 2.25 + 0.03 * np.cos(i * 0.2)), 3)
        csv_txt = (
            "State-Name,State-Abbreviation,Metro-Name,Regular,Mid-Grade,Premium,Diesel,Currency,Unit,Date\n"
            f"Hawaii,HI,Honolulu,{p_val:.3f},4.900,5.100,5.250,U.S Dollar,US Gallon,{ds}\n"
        )
        aaa_cache_base[f"aaa_daily_csv_table_{ds}"] = {
            "date": ds,
            "csv_text": csv_txt,
            "fetched_at": f"{ds}T06:00:00Z" if ds != "2026-05-15" else "2026-05-15T22:00:00Z",
        }

    def _run_aaa_intraday(delta_may15: float):
        _AAA_CSV_PARSED_ROWS_CACHE.clear()
        c_mod = {k: dict(v) for k, v in aaa_cache_base.items()}
        if delta_may15 != 0.0:
            p_old = round(float(rbob[-1] + 2.25 + 0.03 * np.cos((len(base_bdays) - 1) * 0.2)), 3)
            p_new = p_old + delta_may15
            c_mod["aaa_daily_csv_table_2026-05-15"]["csv_text"] = (
                "State-Name,State-Abbreviation,Metro-Name,Regular,Mid-Grade,Premium,Diesel,Currency,Unit,Date\n"
                f"Hawaii,HI,Honolulu,{p_new:.3f},4.900,5.100,5.250,U.S Dollar,US Gallon,2026-05-15\n"
            )
        mkt_hi = pd.DataFrame({"date": intraday_dates, "gasoline_rbob": rbob})
        proxy_s = pd.Series(np.full(len(base_bdays), 4.65), index=mkt_hi.index, dtype=float)
        proxy_s.attrs["retail_history_meta"] = {
            "region": "Honolulu_HI",
            "retail_source": "isolated_padd_fallback",
            "is_proxy_or_fallback": True,
        }
        attach_retail_history_column(mkt_hi, "honolulu_retail_gasoline", proxy_s)
        with patch("src.lookup_cache.global_cache.get", side_effect=lambda k, **kw: c_mod.get(k)):
            oos_hi = _resolve_genuine_oos_retail_series(
                "Honolulu_HI", mkt_hi["date"], mkt_hi["honolulu_retail_gasoline"], "honolulu_retail_gasoline", mkt_hi
            )
        fit_hi = _resolve_production_ecm_fit_series(oos_hi, proxy_s, 4.65)
        assert fit_hi is not None
        ecm_hi = AsymmetricECM(wholesale_lags=3, retail_lags=2).fit(fit_hi, mkt_hi["gasoline_rbob"])
        return (
            oos_hi["causal_base_aligned"].to_numpy(dtype=float),
            (
                ecm_hi.alpha_pos,
                ecm_hi.alpha_neg,
                ecm_hi.beta,
                ecm_hi.equilibrium_margin_c,
                ecm_hi.intercept_dynamic,
                tuple(ecm_hi.gamma_pos_coefs),
                tuple(ecm_hi.gamma_neg_coefs),
                tuple(ecm_hi.delta_coefs),
            ),
        )

    hi_cb0, hi_c0 = _run_aaa_intraday(0.0)
    hi_cb1, hi_c1 = _run_aaa_intraday(0.05)
    assert np.allclose(hi_cb0, hi_cb1, atol=0.0, rtol=0.0, equal_nan=True)
    assert hi_c0 == hi_c1

    # Also verify a multi-day frame ending 2026-05-18T08:00:00Z exposes 2026-05-15T22:00:00Z on May 18
    # while STILL hiding it at the 2026-05-15T08:00:00Z origin!
    two_day_dates = pd.Series(
        [pd.Timestamp("2026-05-14T08:00:00Z"), pd.Timestamp("2026-05-15T08:00:00Z"), pd.Timestamp("2026-05-18T08:00:00Z")]
    )
    _AAA_CSV_PARSED_ROWS_CACHE.clear()
    with patch("src.lookup_cache.global_cache.get", side_effect=lambda k, **kw: aaa_cache_base.get(k)):
        mkt_2d = pd.DataFrame({"date": two_day_dates, "gasoline_rbob": [2.40, 2.41, 2.42]})
        ps_2d = pd.Series([4.65, 4.65, 4.65], dtype=float)
        ps_2d.attrs["retail_history_meta"] = {
            "region": "Honolulu_HI",
            "retail_source": "isolated_padd_fallback",
            "is_proxy_or_fallback": True,
        }
        attach_retail_history_column(mkt_2d, "honolulu_retail_gasoline", ps_2d)
        oos_2d = _resolve_genuine_oos_retail_series(
            "Honolulu_HI", mkt_2d["date"], mkt_2d["honolulu_retail_gasoline"], "honolulu_retail_gasoline", mkt_2d
        )
    # 2026-05-15T08:00Z MUST still carry May 14's price (NOT May 15's 22:00Z price!)
    p_may14 = round(float(rbob[-2] + 2.25 + 0.03 * np.cos((len(base_bdays) - 2) * 0.2)), 3)
    p_may15 = round(float(rbob[-1] + 2.25 + 0.03 * np.cos((len(base_bdays) - 1) * 0.2)), 3)
    assert float(oos_2d["causal_base_by_date"].loc[pd.Timestamp("2026-05-15")]) == pytest.approx(p_may14, abs=1e-4)
    assert float(oos_2d["causal_base_by_date"].loc[pd.Timestamp("2026-05-18")]) == pytest.approx(p_may15, abs=1e-4)

    # 2 & 3. Malformed obs_availability_dates rejection + Monday override rejection (EIA release floor)
    class _MalformedAndEarlyFeed(EIARetailFeed):
        def fetch_series_history(self, sid: str):
            if sid == "GASREGWOH":
                self._series_meta_cache[sid] = self._default_series_meta(
                    sid,
                    actual_source="eia_api_v2",
                    actual_series_id="EMM_EPMR_PTE_SOH_DPG",
                    obs_availability_dates={
                        "2026-05-04": "not-a-timestamp",         # Malformed -> MUST be dropped!
                        "2026-05-11": "2026-05-11T08:00:00Z",    # Monday override -> clamped to Tue 2026-05-12!
                        "2026-09-07": "2026-09-08T10:00:00Z",    # Labor Day Mon -> clamped to Wed 2026-09-09!
                    },
                )
                return {"2026-05-04": 3.21, "2026-05-11": 3.30, "2026-09-07": 3.45}
            return {}

    f_bad = _MalformedAndEarlyFeed()
    check_dates = pd.bdate_range("2026-05-04", "2026-09-11")
    obs_f, pub_f, _ = get_observed_regional_retail_observations_with_metadata(
        "Cincinnati_OH", check_dates, feed=f_bad, include_cached_aaa=False
    )
    assert "2026-05-04" not in obs_f
    assert pub_f["2026-05-11"] == "2026-05-12T00:00:00Z"
    assert pub_f["2026-09-07"] == "2026-09-09T00:00:00Z"

    s_f = get_regional_retail_history("Cincinnati_OH", check_dates, live_price=3.45, feed=f_bad)
    raw_p = s_f.attrs["retail_history_meta"]["raw_observed_prices"]
    raw_pub = s_f.attrs["retail_history_meta"]["raw_observed_pub_dates"]
    assert "2026-05-04" not in raw_p
    assert raw_pub["2026-05-11"] == "2026-05-12T00:00:00Z"
    assert raw_pub["2026-09-07"] == "2026-09-09T00:00:00Z"

    # Direct `_build_observed_retail_maps` check: malformed dropped, Monday override clamped to Tuesday
    cb_m, tgt_m, _, pub_m = _build_observed_retail_maps(
        {"2026-05-04": 3.21, "2026-05-11": 3.30},
        pd.bdate_range("2026-05-04", "2026-05-15"),
        pub_dates_by_obs_date={"2026-05-04": "bad-ts", "2026-05-11": "2026-05-11T08:00:00Z"},
        pub_date_fn=compute_eia_weekly_publication_date,
    )
    assert pd.isna(tgt_m.loc[pd.Timestamp("2026-05-04")])
    assert pd.isna(cb_m.loc[pd.Timestamp("2026-05-11")])  # Monday CANNOT see Tuesday release!
    assert float(cb_m.loc[pd.Timestamp("2026-05-12")]) == pytest.approx(3.30, abs=1e-4)
    assert pub_m.loc[pd.Timestamp("2026-05-11")] == pd.Timestamp("2026-05-12 00:00:00")


def test_pass5_p1_5_scoreboard_actual_generation_timestamp_and_reject_future_backfill(tmp_path):
    """
    Pass 5 P1-5:
    1. Sept 8 row with Sept 11 `actual_generation_timestamp` excluded from Sept 9 scoreboard.
    2. 12 Nov rows with Dec 5 `actual_generation_timestamp` excluded from Nov 30 scoreboard.
    3. `2099` AAA collection timestamp and `2099` EIA `obs_availability_dates` rejected from
       ground-truth lookup and `backfill_actual_prices_and_evaluate()`.
    """
    from src.live_fuel_feed import (
        _AAA_CSV_PARSED_ROWS_CACHE,
        fetch_aaa_csv_price_with_metadata_for_date,
    )
    from src.prediction_logger import (
        backfill_actual_prices_and_evaluate,
        compute_rolling_scoreboard_metrics,
        filter_evaluated_history_by_window,
    )

    def _mk_eval_row(fid, region, log_ts, tgt_date, gen_ts, base_p=3.20, pred_p=3.22, act_p=3.25):
        return {
            "forecast_id": fid,
            "log_timestamp": log_ts,
            "forecast_target_date": tgt_date,
            "forecast_horizon_days": 1,
            "region": region,
            "model_version": "v1.6-Ipatieff",
            "run_type": "LIVE_PROSPECTIVE",
            "current_base_price": base_p,
            "predicted_5d_price": pred_p,
            "quant_baseline_5d_price": pred_p,
            "actual_5d_price": act_p,
            "error_dollars": abs(act_p - pred_p),
            "directional_hit": 1.0,
            "within_95ci_hit": 1.0,
            "data_source_provenance": f"aaa_daily_csv:{region}:{tgt_date}",
            "actual_generation_timestamp": gen_ts,
            "is_retroactive_backtest": False,
        }

    # 1. Sept 8 row fetched Sept 11 excluded from Sept 9 scoreboard; legacy blank row preserved
    df_sep = pd.DataFrame([
        _mk_eval_row("sep8_late", "Honolulu_HI", "2026-09-07 04:00:00", "2026-09-08", "2026-09-11T12:00:00Z", 4.60, 4.62, 4.65),
        _mk_eval_row("sep7_legacy", "Honolulu_HI", "2026-09-06 04:00:00", "2026-09-07", "", 4.60, 4.61, 4.62),
        _mk_eval_row("sep7_bad", "Honolulu_HI", "2026-09-06 04:00:00", "2026-09-07", "not-a-timestamp", 4.60, 4.61, 4.62),
    ])
    filt_sep9 = filter_evaluated_history_by_window(df_sep, window_days=30, region="Honolulu_HI", as_of_date="2026-09-09")
    assert list(filt_sep9["forecast_id"]) == ["sep7_legacy"]
    sb_sep9 = compute_rolling_scoreboard_metrics(window_days=30, region="Honolulu_HI", df=df_sep, as_of_date="2026-09-09")
    assert sb_sep9["total_evaluations"] == 1
    sb_sep11 = compute_rolling_scoreboard_metrics(window_days=30, region="Honolulu_HI", df=df_sep, as_of_date="2026-09-11")
    assert sb_sep11["total_evaluations"] == 2

    # 2. 12 Nov rows with Dec 5 actual_generation_timestamp excluded from Nov 30 scoreboard
    nov_rows = [
        _mk_eval_row(
            f"nov_{i}",
            "Honolulu_HI",
            f"2026-11-{17 + i:02d} 04:00:00",
            f"2026-11-{18 + i:02d}",
            "2026-12-05T14:00:00Z",
            4.60,
            4.70,
            4.61,
        )
        for i in range(12)
    ]
    df_nov = pd.DataFrame(nov_rows)
    sb_nov30 = compute_rolling_scoreboard_metrics(window_days=30, region="Honolulu_HI", df=df_nov, as_of_date="2026-11-30")
    assert sb_nov30["total_evaluations"] == 0
    sb_dec05 = compute_rolling_scoreboard_metrics(window_days=30, region="Honolulu_HI", df=df_nov, as_of_date="2026-12-05")
    assert sb_dec05["total_evaluations"] == 12

    # 3. 2099 AAA collection timestamp and 2099 EIA obs_availability_dates rejected from backfill
    _AAA_CSV_PARSED_ROWS_CACHE.clear()
    csv_hi = (
        "State-Name,State-Abbreviation,Metro-Name,Regular,Mid-Grade,Premium,Diesel,Currency,Unit,Date\n"
        "Hawaii,HI,Honolulu,4.660,4.890,5.090,5.240,U.S Dollar,US Gallon,2026-09-08\n"
    )
    future_aaa_cache = {
        "aaa_daily_csv_table_2026-09-08": {
            "date": "2026-09-08",
            "csv_text": csv_hi,
            "fetched_at": "2099-01-01T00:00:00Z",
        }
    }
    with patch("src.lookup_cache.global_cache.get", side_effect=lambda k, **kw: future_aaa_cache.get(k)):
        assert fetch_aaa_csv_price_with_metadata_for_date("Honolulu_HI", "2026-09-08", max_lookback_days=0) is None

    class _FutureEIAFeed(EIARetailFeed):
        def fetch_series_history(self, sid: str):
            if sid == "GASREGWOH":
                self._series_meta_cache[sid] = self._default_series_meta(
                    sid,
                    actual_source="eia_api_v2",
                    actual_series_id="EMM_EPMR_PTE_SOH_DPG",
                    obs_availability_dates={"2026-09-14": "2099-01-01T00:00:00Z"},
                )
                return {"2026-09-14": 3.35}
            return {}

    f_fut = _FutureEIAFeed()
    assert f_fut.get_retail_price_for_date("Cincinnati_OH", "2026-09-14") is None

    csv_bf = tmp_path / "future_backfill.csv"
    pd.DataFrame([
        {
            "forecast_id": "fut_aaa",
            "log_timestamp": "2026-09-07 04:00:00",
            "forecast_target_date": "2026-09-08",
            "forecast_horizon_days": 1,
            "region": "Honolulu_HI",
            "model_version": "v1.6-Ipatieff",
            "run_type": "LIVE_PROSPECTIVE",
            "current_base_price": 4.60,
            "predicted_5d_price": 4.62,
            "predicted_direction": "UP",
            "actual_5d_price": np.nan,
            "actual_direction": "",
            "error_dollars": np.nan,
            "directional_hit": np.nan,
            "within_95ci_hit": np.nan,
            "prediction_lower_95ci": 4.40,
            "prediction_upper_95ci": 4.85,
            "data_source_provenance": "",
            "is_retroactive_backtest": False,
        },
        {
            "forecast_id": "fut_eia",
            "log_timestamp": "2026-09-09 04:00:00",
            "forecast_target_date": "2026-09-14",
            "forecast_horizon_days": 5,
            "region": "Cincinnati_OH",
            "model_version": "v1.6-Ipatieff",
            "run_type": "LIVE_PROSPECTIVE",
            "current_base_price": 3.30,
            "predicted_5d_price": 3.33,
            "predicted_direction": "UP",
            "actual_5d_price": np.nan,
            "actual_direction": "",
            "error_dollars": np.nan,
            "directional_hit": np.nan,
            "within_95ci_hit": np.nan,
            "prediction_lower_95ci": 3.10,
            "prediction_upper_95ci": 3.55,
            "data_source_provenance": "",
            "is_retroactive_backtest": False,
        },
    ]).to_csv(csv_bf, index=False)

    with patch("src.lookup_cache.global_cache.get", side_effect=lambda k, **kw: future_aaa_cache.get(k)):
        res_bf = backfill_actual_prices_and_evaluate(
            eia_feed_override=f_fut, csv_path=str(csv_bf), force_eval=True
        )
    assert res_bf["actual_5d_price"].isna().all()


def test_pass5_p2_6_edgeworth_cycle_forecast_uses_causal_published_retail_series():
    """
    Pass 5 P2-6:
    Verifies that perturbing an unpublished May 11 EIA survey observation by `+$0.05`
    produces `0.0` change in `results["edgeworth_cycle_forecast"]["hazard_model_forecast"]["predicted_5d_retail"]`
    and `expected_5d_delta` during `run_regional_pipeline("cincinnati_oh", ...)`.
    """
    from src.locations.runner import run_regional_pipeline

    dates = pd.bdate_range(end="2026-05-11", periods=110)  # Ends on Monday 2026-05-11 (pub Tue May 12!)
    rng = np.random.default_rng(526)
    rbob = 2.30 + np.cumsum(rng.normal(0.0, 0.02, len(dates)))
    mon_dts = [d for d in dates if d.weekday() == 0]
    # Construct cycling-like weekly retail history with jumps >= $0.08
    oh_hist_base = {}
    ky_hist_base = {}
    for i, d in enumerate(mon_dts):
        ds = d.strftime("%Y-%m-%d")
        cycle_wave = 0.22 if (i % 3 == 0) else (-0.08 * (i % 3))
        base_r = float(rbob[dates.get_loc(d)] + 0.95 + cycle_wave)
        oh_hist_base[ds] = round(base_r, 3)
        ky_hist_base[ds] = round(base_r - 0.12, 3)

    def _run_cincy(may11_delta: float):
        oh_h = dict(oh_hist_base)
        oh_h["2026-05-11"] = round(oh_h["2026-05-11"] + may11_delta, 3)

        class _CincyFeed(EIARetailFeed):
            def fetch_series_history(self, sid: str):
                if sid == "GASREGWOH":
                    self._series_meta_cache[sid] = self._default_series_meta(
                        sid, actual_source="eia_api_v2", actual_series_id="EMM_EPMR_PTE_SOH_DPG"
                    )
                    return dict(oh_h)
                if sid == "GASREGWMW":
                    self._series_meta_cache[sid] = self._default_series_meta(
                        sid, actual_source="eia_api_v2", actual_series_id="EMM_EPMR_PTE_R20_DPG"
                    )
                    return dict(ky_hist_base)
                return {}

        f_c = _CincyFeed()
        mkt = pd.DataFrame({"date": dates, "gasoline_rbob": rbob})
        attach_retail_history_column(
            mkt, "cincinnati_oh_retail_gasoline", get_regional_retail_history("Cincinnati_OH", dates, live_price=3.38, feed=f_c)
        )
        attach_retail_history_column(
            mkt, "cincinnati_ky_retail_gasoline", get_regional_retail_history("Cincinnati_KY", dates, live_price=3.26, feed=f_c)
        )
        test_sub = mkt.tail(20).reset_index(drop=True)
        dummy_m = MagicMock(predict=MagicMock(return_value=np.array([float(rbob[-1]) + 0.01])))
        mh = {
            h: {
                "splits": {
                    "test_df": test_sub,
                    "X_test_hybrid": pd.DataFrame({"f1": np.ones(len(test_sub))}),
                    "X_test_quant": pd.DataFrame({"f1": np.ones(len(test_sub))}),
                    "X_live_hybrid": pd.DataFrame({"f1": [1.0]}),
                    "X_live_quant": pd.DataFrame({"f1": [1.0]}),
                    "live_current_price": float(rbob[-1]),
                },
                "model_hybrid": dummy_m,
                "model_quant": dummy_m,
                "predictions_hybrid": pd.Series(test_sub["gasoline_rbob"].to_numpy() + 0.01),
                "predictions_quant": pd.Series(test_sub["gasoline_rbob"].to_numpy() + 0.01),
                "live_pred_price": float(rbob[-1]) + 0.01,
                "live_pred_quant_price": float(rbob[-1]) + 0.01,
            }
            for h in (1, 2, 3, 4, 5)
        }
        with patch("src.locations.cincinnati.regional.fetch_cincinnati_market_data", return_value=mkt), \
             patch("src.locations.cincinnati.regional.get_cincinnati_regional_events", return_value=[]), \
             patch("src.locations.runner.train_multi_horizon_models", return_value=mh), \
             patch("src.locations.runner.backfill_new_region_history"), \
             patch("src.locations.runner.log_predictions"), \
             patch("src.locations.runner.backfill_actual_prices_and_evaluate"), \
             patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0), \
             patch("src.locations.runner.fetch_live_metro_retail_price", return_value={"price": 3.26}), \
             patch("src.prediction_logger.read_prediction_history", return_value=pd.DataFrame()):
            return run_regional_pipeline("cincinnati_oh", live_pump_price=3.38)

    res0 = _run_cincy(0.0)
    res1 = _run_cincy(0.05)
    ew0 = res0["edgeworth_cycle_forecast"]["hazard_model_forecast"]
    ew1 = res1["edgeworth_cycle_forecast"]["hazard_model_forecast"]
    assert ew0["predicted_5d_retail"] == ew1["predicted_5d_retail"]
    assert ew0["expected_5d_delta"] == ew1["expected_5d_delta"]
    assert res0["edgeworth_cycle_forecast"]["cycle_diagnostics"] == res1["edgeworth_cycle_forecast"]["cycle_diagnostics"]


def test_pass5_p2_7_tax_malformed_expiration_and_chronological_paired_restoration(tmp_path):
    """
    Pass 5 P2-7:
    1. Malformed explicit `expiration_date` (`20261011`, `"20261011"`, float, bool, invalid string,
       inverted `< effective_date`) fails closed BEFORE applying `effective_date` delta, returning
       `0.0` matching `resolve_point_in_time_tax_rate()` baseline `$0.410`.
    2. An earlier unrelated `RESTORATION` (`rest_eff_dt < eff_dt`) does NOT terminate a later
       unbounded tax holiday in `resolve_point_in_time_tax_rate()`.
    """
    import json
    from src.rvp_regulations import get_known_future_tax_deltas, resolve_point_in_time_tax_rate

    for idx, bad_exp in enumerate((20261011, "20261011", 20261011.5, True, False, "not-a-date", "2026-02-30", "2026-10-01")):
        ev_file = tmp_path / f"bad_exp_{idx}.json"
        ev_file.write_text(
            json.dumps([
                {
                    "effective_date": "2026-10-12",
                    "expiration_date": bad_exp,
                    "announced_on": "2026-10-01",
                    "region": "Charlotte_NC",
                    "event_type": "EXCISE_TAX_HOLIDAY",
                    "delta_tax_dollars": -0.410,
                }
            ]),
            encoding="utf-8",
        )
        delta_val = get_known_future_tax_deltas(
            "Charlotte_NC", "2026-10-09", horizon_days=5, events_path=str(ev_file)
        )
        rate_val = resolve_point_in_time_tax_rate(
            "Charlotte_NC",
            baseline_tax_rate=0.410,
            target_date="2026-10-14",
            as_of_date="2026-10-09",
            events_path=str(ev_file),
        )
        assert delta_val == 0.0, f"Malformed expiration_date={bad_exp!r} leaked delta={delta_val}"
        assert rate_val == pytest.approx(0.410, abs=1e-6), f"Malformed expiration_date={bad_exp!r} altered rate={rate_val}"

    # 2. Chronological paired restoration: earlier 2024 restoration MUST NOT cancel later 2026 unbounded holiday
    paired_chrono = tmp_path / "paired_chrono.json"
    paired_chrono.write_text(
        json.dumps([
            {
                "effective_date": "2024-09-01",
                "announced_on": "2024-08-01",
                "region": "Cincinnati_OH",
                "event_type": "EXCISE_TAX_RESTORATION",
                "delta_tax_dollars": 0.385,
            },
            {
                "effective_date": "2026-10-04",
                "announced_on": "2026-09-18",
                "region": "Cincinnati_OH",
                "event_type": "EXCISE_TAX_HOLIDAY",
                "delta_tax_dollars": -0.385,
            },
        ]),
        encoding="utf-8",
    )
    assert resolve_point_in_time_tax_rate(
        "Cincinnati_OH",
        baseline_tax_rate=0.385,
        target_date="2026-10-15",
        as_of_date="2026-10-01",
        events_path=str(paired_chrono),
    ) == pytest.approx(0.0, abs=1e-6)

    # Adding a subsequent restoration (`rest_eff_dt >= eff_dt`) DOES terminate the 2026 holiday on/after Nov 1
    paired_chrono_with_later = tmp_path / "paired_chrono_later.json"
    paired_chrono_with_later.write_text(
        json.dumps([
            {
                "effective_date": "2024-09-01",
                "announced_on": "2024-08-01",
                "region": "Cincinnati_OH",
                "event_type": "EXCISE_TAX_RESTORATION",
                "delta_tax_dollars": 0.385,
            },
            {
                "effective_date": "2026-10-04",
                "announced_on": "2026-09-18",
                "region": "Cincinnati_OH",
                "event_type": "EXCISE_TAX_HOLIDAY",
                "delta_tax_dollars": -0.385,
            },
            {
                "effective_date": "2026-11-01",
                "announced_on": "2026-10-10",
                "region": "Cincinnati_OH",
                "event_type": "EXCISE_TAX_RESTORATION",
                "delta_tax_dollars": 0.385,
            },
        ]),
        encoding="utf-8",
    )
    assert resolve_point_in_time_tax_rate(
        "Cincinnati_OH",
        baseline_tax_rate=0.385,
        target_date="2026-10-15",
        as_of_date="2026-10-12",
        events_path=str(paired_chrono_with_later),
    ) == pytest.approx(0.0, abs=1e-6)
    assert resolve_point_in_time_tax_rate(
        "Cincinnati_OH",
        baseline_tax_rate=0.385,
        target_date="2026-11-05",
        as_of_date="2026-10-20",
        events_path=str(paired_chrono_with_later),
    ) == pytest.approx(0.385, abs=1e-6)


def test_pass6_partial_quant_cohort_alignment_and_sample_floor():
    """
    Pass 6 regression (P2):
    - Under-sampled partial quant coverage (`2/12` rows, `< min_evaluations=10`) MUST NOT trigger
      Stage-1 LLM shrinkage even if full-cohort `mae_dollars` exceeds `quant_baseline_mae`.
    - When `quant_compared_evaluations >= min_evaluations` (`10/12` rows), Stage 1 MUST compare
      the aligned paired-cohort `quant_compared_hybrid_mae_exact` against `quant_baseline_mae_exact`
      rather than comparing full-cohort `mae_dollars` against the quant subset.
    """
    from src.models import apply_live_skill_guardrail
    from src.prediction_logger import compute_rolling_scoreboard_metrics

    # 1. 12 total rows, only 2 with quant_baseline_5d_price where hybrid beats quant ($0.01 vs $0.02)
    dates = pd.date_range("2026-11-01", periods=12, freq="D")
    rows = []
    for i, d in enumerate(dates):
        if i < 2:
            rows.append({
                "region": "Cincinnati_OH",
                "forecast_target_date": d.strftime("%Y-%m-%d"),
                "forecast_horizon_days": 5,
                "is_retroactive_backtest": False,
                "current_base_price": 3.00,
                "predicted_5d_price": 3.01,
                "quant_baseline_5d_price": 3.02,
                "actual_5d_price": 3.00,
                "directional_hit": 1.0,
            })
        else:
            rows.append({
                "region": "Cincinnati_OH",
                "forecast_target_date": d.strftime("%Y-%m-%d"),
                "forecast_horizon_days": 5,
                "is_retroactive_backtest": False,
                "current_base_price": 3.00,
                "predicted_5d_price": 3.05,
                "quant_baseline_5d_price": np.nan,
                "actual_5d_price": 3.00,
                "directional_hit": 0.0,
            })
    df_partial = pd.DataFrame(rows)
    sb_partial = compute_rolling_scoreboard_metrics(
        window_days=30,
        region="Cincinnati_OH",
        include_retroactive=False,
        df=df_partial,
        as_of_date="2026-11-30",
    )
    assert sb_partial["total_evaluations"] == 12
    assert sb_partial["quant_compared_evaluations"] == 2
    assert sb_partial["quant_compared_hybrid_mae"] == pytest.approx(0.01, abs=1e-6)
    assert sb_partial["quant_baseline_mae"] == pytest.approx(0.02, abs=1e-6)
    assert sb_partial["llm_vs_quant_win_rate_pct"] == pytest.approx(100.0, abs=1e-6)

    _, meta_partial = apply_live_skill_guardrail(
        raw_hybrid_price=3.05,
        raw_quant_price=3.02,
        current_base_price=3.00,
        live_scoreboard=sb_partial,
        min_evaluations=10,
    )
    assert meta_partial["live_event_weight"] == pytest.approx(1.0, abs=1e-6)

    # 2. 12 total rows, 10 paired rows where hybrid beats quant ($0.01 vs $0.02) while the 2
    #    unpaired rows have large errors pulling full-cohort `mae_dollars` up above $0.02.
    rows_aligned = []
    for i, d in enumerate(dates):
        if i < 10:
            rows_aligned.append({
                "region": "Cincinnati_OH",
                "forecast_target_date": d.strftime("%Y-%m-%d"),
                "forecast_horizon_days": 5,
                "is_retroactive_backtest": False,
                "current_base_price": 3.00,
                "predicted_5d_price": 3.01,
                "quant_baseline_5d_price": 3.02,
                "actual_5d_price": 3.00,
                "directional_hit": 1.0,
            })
        else:
            rows_aligned.append({
                "region": "Cincinnati_OH",
                "forecast_target_date": d.strftime("%Y-%m-%d"),
                "forecast_horizon_days": 5,
                "is_retroactive_backtest": False,
                "current_base_price": 3.00,
                "predicted_5d_price": 3.50,
                "quant_baseline_5d_price": np.nan,
                "actual_5d_price": 3.00,
                "directional_hit": 0.0,
            })
    df_aligned = pd.DataFrame(rows_aligned)
    sb_aligned = compute_rolling_scoreboard_metrics(
        window_days=30,
        region="Cincinnati_OH",
        include_retroactive=False,
        df=df_aligned,
        as_of_date="2026-11-30",
    )
    assert sb_aligned["quant_compared_evaluations"] == 10
    assert sb_aligned["mae_dollars"] > sb_aligned["quant_baseline_mae"]
    assert sb_aligned["quant_compared_hybrid_mae_exact"] == pytest.approx(0.01, abs=1e-9)

    _, meta_aligned = apply_live_skill_guardrail(
        raw_hybrid_price=3.05,
        raw_quant_price=3.02,
        current_base_price=3.00,
        live_scoreboard=sb_aligned,
        min_evaluations=10,
    )
    assert meta_aligned["live_event_weight"] == pytest.approx(1.0, abs=1e-6)


def test_pass6_eia_backfill_persists_generation_timestamp_and_blocks_stale_fallback(
    tmp_path, monkeypatch
):
    """
    Pass 6 regression (P1):
    1. Real isolated CSV backfill for an EIA May 11 observation published May 20 persists
       `actual_generation_timestamp='2026-05-20T00:00:00Z'`, keeping it excluded from May 11
       and May 15 scoreboards while included on May 20+.
    2. When an exact May 11 survey observation exists but is unpublished (`2099-01-01T00:00:00Z`),
       `get_retail_price_with_metadata_for_date()` returns `None` instead of falling back to
       May 4's older `$3.18` survey price.
    """
    import src.prediction_logger as pl

    csv_path = tmp_path / "pred_history.csv"
    monkeypatch.setattr(pl, "HISTORY_CSV_PATH", str(csv_path))

    hist_df = pd.DataFrame([
        {
            "forecast_id": "eia-may11-1",
            "issued_at_utc": "2026-05-06T12:00:00Z",
            "log_timestamp": "2026-05-06 12:00:00",
            "forecast_target_date": "2026-05-11",
            "region": "Newark_DE",
            "model_version": "v1.6-test",
            "run_type": "LIVE_PROSPECTIVE",
            "current_base_price": 3.20,
            "predicted_5d_price": 3.40,
            "predicted_direction": "UP",
            "actual_5d_price": np.nan,
            "actual_direction": np.nan,
            "error_dollars": np.nan,
            "directional_hit": np.nan,
            "within_95ci_hit": np.nan,
            "prediction_lower_95ci": 3.00,
            "prediction_upper_95ci": 3.80,
            "data_source_provenance": np.nan,
            "forecast_horizon_days": 5,
            "is_retroactive_backtest": False,
        }
    ])
    hist_df.to_csv(csv_path, index=False)

    feed_may20 = EIARetailFeed()
    feed_may20._series_cache["GASREGW01B"] = {"2026-05-04": 3.18, "2026-05-11": 3.45}
    feed_may20._series_meta_cache["GASREGW01B"] = EIARetailFeed._default_series_meta(
        "GASREGW01B",
        actual_source="eia_api_v2",
        actual_series_id="GASREGW01B",
        obs_availability_dates={"2026-05-11": "2026-05-20T00:00:00Z"},
    )

    out_df = pl.backfill_actual_prices_and_evaluate(
        target_region="Newark_DE",
        eia_feed_override=feed_may20,
    )
    assert out_df.loc[0, "actual_5d_price"] == pytest.approx(3.45, abs=1e-4)
    assert out_df.loc[0, "actual_generation_timestamp"] == "2026-05-20T00:00:00Z"

    assert pl.filter_evaluated_history_by_window(
        out_df, window_days=30, region="Newark_DE", as_of_date="2026-05-11"
    ).empty
    assert pl.filter_evaluated_history_by_window(
        out_df, window_days=30, region="Newark_DE", as_of_date="2026-05-15"
    ).empty
    assert len(pl.filter_evaluated_history_by_window(
        out_df, window_days=30, region="Newark_DE", as_of_date="2026-05-20"
    )) == 1

    # Exact May 11 observation unpublished until 2099 must NOT settle using May 4's $3.18
    feed_2099 = EIARetailFeed()
    feed_2099._series_cache["GASREGW01B"] = {"2026-05-04": 3.18, "2026-05-11": 3.45}
    feed_2099._series_meta_cache["GASREGW01B"] = EIARetailFeed._default_series_meta(
        "GASREGW01B",
        actual_source="eia_api_v2",
        actual_series_id="GASREGW01B",
        obs_availability_dates={"2026-05-11": "2099-01-01T00:00:00Z"},
    )
    assert feed_2099.get_retail_price_with_metadata_for_date("Newark_DE", "2026-05-11") is None
    assert feed_2099.get_retail_price_for_date("Newark_DE", "2026-05-11") is None


def test_pass6_contradictory_region_cache_json_and_nondict_availability(tmp_path, monkeypatch):
    """
    Pass 6 regression (P1):
    1. Cold SQLite cache metadata for `GASREGW01B` claiming `region="Oakland_CA"` is rejected by
       both `EIARetailFeed` and `_query_local_lookup_cache_inventory_ro()`.
    2. `vintages_json_history` records with contradictory `actual_source="synthetic"`,
       `actual_series_id="GASDESMWW"`, or `region="Oakland_CA"` are rejected cleanly.
    3. Non-dict `obs_availability_dates` container fails closed across normalization and lookup.
    """
    import importlib.util
    from src.lookup_cache import LookupCache

    cache_db = tmp_path / "lookup_cache_pass6.sqlite"
    cache = LookupCache(db_path=str(cache_db))
    cache.set(
        "eia_retail_series_GASREGW01B",
        {"2026-05-04": 3.25, "2026-05-11": 3.32},
        ttl_seconds=86400,
    )
    cache.set(
        "eia_retail_series_meta_GASREGW01B",
        {
            "actual_source": "eia_api_v2",
            "actual_series_id": "GASREGW01B",
            "region": "Oakland_CA",
            "is_broader_geography_fallback": False,
            "is_snapshot_fallback": False,
        },
        ttl_seconds=86400,
    )

    import src.lookup_cache as lc_mod
    monkeypatch.setattr(lc_mod, "global_cache", cache)

    with patch.dict(os.environ, {"TESTING": "1", "TEST_EIA_FORCE": "1"}):
        cold_feed = EIARetailFeed()
        _ = cold_feed.fetch_series_history("GASREGW01B")
        meta = cold_feed.get_series_metadata("GASREGW01B")
        assert meta["is_unverified_legacy_cache"] is True
        assert cold_feed.get_retail_price_for_date("Newark_DE", "2026-05-11") is None

    audit_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "scripts",
        "audit_issue_900_regional_remediation.py",
    )
    spec = importlib.util.spec_from_file_location("audit_mod_pass6", audit_path)
    audit_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit_mod)
    inv = audit_mod._query_local_lookup_cache_inventory_ro(cache_db)
    assert inv["eia_series_total"] == 1
    assert inv["eia_series_verified"] == 0
    assert inv["eia_series_unverified"] == 1

    # 2. Contradictory vintages_json_history record rejected
    empty_cache = LookupCache(db_path=str(tmp_path / "empty_cache_pass6.sqlite"))
    monkeypatch.setattr(lc_mod, "global_cache", empty_cache)
    bad_vintages = [
        {
            "series_id": "GASREGW01B",
            "actual_source": "synthetic",
            "actual_series_id": "GASDESMWW",
            "region": "Oakland_CA",
            "history": {"2026-05-04": 3.49, "2026-05-11": 3.55},
        }
    ]
    with patch.dict(os.environ, {"TESTING": "1", "TEST_EIA_FORCE": "1"}), \
         patch.object(EIARetailFeed, "load_eia_retail_vintages", return_value=bad_vintages), \
         patch("src.eia_api_client.get_eia_client", side_effect=RuntimeError("offline")), \
         patch("urllib.request.urlopen", side_effect=RuntimeError("offline")):
        jfeed = EIARetailFeed()
        assert jfeed.fetch_series_history("GASREGW01B") == {}
        assert jfeed.get_retail_price_for_date("Newark_DE", "2026-05-11") is None

    # 3. Non-dict obs_availability_dates fails closed
    nondict_feed = EIARetailFeed()
    nondict_feed._series_cache["GASREGW01B"] = {"2026-05-04": 3.25, "2026-05-11": 3.32}
    nondict_feed._series_meta_cache["GASREGW01B"] = {
        "requested_series_id": "GASREGW01B",
        "actual_source": "eia_api_v2",
        "actual_series_id": "GASREGW01B",
        "is_broader_geography_fallback": False,
        "is_snapshot_fallback": False,
        "obs_availability_dates": ["2026-05-12"],
    }
    assert nondict_feed.get_series_metadata("GASREGW01B")["is_unverified_legacy_cache"] is True
    assert nondict_feed.get_retail_price_for_date("Newark_DE", "2026-05-11") is None
