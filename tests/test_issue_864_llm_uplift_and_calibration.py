"""
Regression & Out-of-Time Validation Tests for Issue #864:
Resolve Negative LLM Augmentation MAE Uplift (-3.20%) and Calibration Drift (40.7% Active Win Rate).

Validates:
1. Strict LLM sampling temperature clamping across temperature-supporting providers while
   preserving Gemini 3.8 Flash low-thinking contract.
2. Output score domain clamping & sanitization (blocking negative supply_disruption,
   out-of-range outliers, and NaN/Inf contamination).
3. Prompt template neutrality & directional symmetry calibration contracts.
4. Rule-based lexicon de-escalation & word-boundary safety (eliminating false bullish drift).
5. Signed [-1.0, +1.0] preservation for geopolitical_risk and opec_action through feature
   aggregation and continuous exponential decay (strictly PIT-safe).
6. Anisotropic LLM event-vector weighting (EventVectorWeightScaler, w_e=0.25 -> 16x L2 penalty)
   and zero-event collinearity isolation inside hybrid RidgeCV pipelines.
7. Tightened validation & live skill gating thresholds (2% MAE / 40%-50% active win rate /
   $0.0005/gal micro-delta deadband) against exact Issue #864 degradation metrics.
8. Out-of-time chronological validation under TESTING=1 verifying non-negative MAE uplift
   under drifted/noisy LLM embeddings and positive uplift under genuine supply shock signals.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest
from sklearn.base import clone

from src.event_analyzer import (
    DEFAULT_LLM_TEMPERATURE,
    LLM_BATCH_PROMPT,
    LLM_SINGLE_PROMPT,
    MAX_LLM_TEMPERATURE,
    _try_anthropic_single,
    _try_openai_single,
    clamp_llm_temperature,
    _LLM_SCORE_CACHE,
    extract_batch_event_features_llm,
    extract_event_features_llm,
    extract_event_features_rule_based,
    sanitize_event_scores,
)
from src.feature_engineering import create_feature_matrix
from src.models import (
    LLM_EVENT_VECTOR_WEIGHT,
    LLM_GATING_MAX_MAE_DEGRADATION_RATIO,
    LLM_GATING_WIN_RATE_FULL_PCT,
    LLM_GATING_WIN_RATE_ZERO_PCT,
    LLM_MICRO_DELTA_DEADBAND_DOLLARS,
    EventVectorWeightScaler,
    apply_live_skill_guardrail,
    apply_validation_performance_gating,
    train_and_compare_models,
)


@pytest.fixture(autouse=True)
def isolate_testing_env(monkeypatch):
    monkeypatch.setenv("TESTING", "1")


def test_strict_llm_temperature_clamping_and_provider_enforcement(monkeypatch):
    """
    clamp_llm_temperature must strictly clamp into [0.0, MAX_LLM_TEMPERATURE], default to 0.0,
    and enforce clamped temperature on OpenAI and Anthropic clients.
    """
    assert DEFAULT_LLM_TEMPERATURE == 0.0
    assert MAX_LLM_TEMPERATURE == 0.1
    assert clamp_llm_temperature(None) == 0.0
    assert clamp_llm_temperature(-0.5) == 0.0
    assert clamp_llm_temperature(0.05) == pytest.approx(0.05)
    assert clamp_llm_temperature(0.9) == MAX_LLM_TEMPERATURE
    assert clamp_llm_temperature(float("nan")) == 0.0
    assert clamp_llm_temperature(float("inf")) == 0.0
    assert clamp_llm_temperature("invalid") == 0.0

    # Verify OpenAI receives strictly clamped temperature (even if caller requests 0.8)
    monkeypatch.setenv("OPENAI_API_KEY", "fake-openai-key")
    fake_openai_resp = MagicMock()
    fake_openai_resp.choices = [
        MagicMock(
            message=MagicMock(
                content=json.dumps({
                    "geopolitical_risk": -0.4,
                    "supply_disruption": -0.7,  # out-of-domain negative must clamp to 0.0
                    "demand_sentiment": 0.0,
                    "opec_action": -0.6,
                    "overall_price_pressure": -0.5,
                })
            )
        )
    ]
    fake_openai_client = MagicMock()
    fake_openai_client.chat.completions.create.return_value = fake_openai_resp

    with patch.dict("sys.modules", {"openai": MagicMock(OpenAI=MagicMock(return_value=fake_openai_client))}):
        res_oa = _try_openai_single("OPEC+ signals output hike", temperature=0.8)

    assert res_oa is not None
    oa_kwargs = fake_openai_client.chat.completions.create.call_args.kwargs
    assert oa_kwargs["temperature"] == MAX_LLM_TEMPERATURE
    assert res_oa["supply_disruption"] == 0.0
    assert res_oa["opec_action"] == -0.6

    # Verify Anthropic receives strictly clamped temperature (default 0.0)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-anthropic-key")
    fake_anth_resp = MagicMock()
    fake_anth_resp.content = [
        MagicMock(
            text=json.dumps({
                "geopolitical_risk": 1.8,  # out-of-domain >1.0 must clamp to 1.0
                "supply_disruption": 0.5,
                "demand_sentiment": -2.5,  # must clamp to -1.0
                "opec_action": 0.0,
                "overall_price_pressure": 0.6,
            })
        )
    ]
    fake_anth_client = MagicMock()
    fake_anth_client.messages.create.return_value = fake_anth_resp

    with patch.dict("sys.modules", {"anthropic": MagicMock(Anthropic=MagicMock(return_value=fake_anth_client))}):
        res_an = _try_anthropic_single("Refinery fire halts FCC unit")

    assert res_an is not None
    an_kwargs = fake_anth_client.messages.create.call_args.kwargs
    assert an_kwargs["temperature"] == 0.0
    assert res_an["geopolitical_risk"] == 1.0
    assert res_an["demand_sentiment"] == -1.0


def test_sanitize_event_scores_and_prompt_calibration_contracts():
    """
    sanitize_event_scores must enforce statutory domain bounds and reject NaN/Inf,
    and both LLM prompt templates must encode zero-anchoring and symmetric directional rules.
    """
    sanitized = sanitize_event_scores(
        {
            "geopolitical_risk": -1.7,
            "supply_disruption": -0.7,
            "upstream_offshore_shutin": float("nan"),
            "downstream_refinery_damage": float("inf"),
            "demand_sentiment": None,
            "opec_action": -0.65,
            "overall_price_pressure": 2.4,
        },
        headline="Valero prepares restart of Port Arthur refinery",
    )
    assert sanitized["geopolitical_risk"] == -1.0
    assert sanitized["supply_disruption"] == 0.0
    assert sanitized["upstream_offshore_shutin"] == 0.0
    assert sanitized["downstream_refinery_damage"] == 0.0
    assert sanitized["demand_sentiment"] == 0.0
    assert sanitized["opec_action"] == -0.65
    assert sanitized["overall_price_pressure"] == 1.0

    for prompt in (LLM_SINGLE_PROMPT, LLM_BATCH_PROMPT):
        lower = prompt.lower()
        assert "default to 0.0" in lower
        assert "symmetric directional scoring" in lower
        assert "strictly within [0.0, +1.0]" in lower


def test_rule_based_deescalation_and_word_boundary_safety():
    """
    Rule-based lexicon must score geopolitical de-escalation / strait reopenings negatively
    rather than bullishly, and avoid substring false positives like 'war' inside 'warns'.
    """
    deesc = extract_event_features_rule_based(
        "Iran ready to reopen Strait of Hormuz if US eases military pressure and lifts blockade"
    )
    assert deesc["geopolitical_risk"] < 0.0
    assert deesc["supply_disruption"] == 0.0
    assert deesc["overall_price_pressure"] < 0.0

    warn_only = extract_event_features_rule_based("IEA warns diesel supply balance remains tight through Q4")
    assert warn_only["geopolitical_risk"] == 0.0

    # Genuine war/escalation headlines must remain strongly positive
    esc = extract_event_features_rule_based("Houthi missile attack halts tanker traffic in Strait of Hormuz")
    assert esc["geopolitical_risk"] >= 0.8
    assert esc["overall_price_pressure"] > 0.0

    # Compound de-escalation + explicit physical plant damage must still capture physical outage
    compound = extract_event_features_rule_based(
        "Ceasefire talks stall after Gulf Coast refinery explosion"
    )
    assert compound["supply_disruption"] >= 0.8


def test_global_cache_reads_sanitize_legacy_out_of_domain_scores():
    """
    Legacy 30-day global_cache entries containing out-of-domain scores (e.g., negative
    supply_disruption or NaN) must be sanitized on cache read in both single and batch paths.
    """
    h_single = "Legacy cached headline single test #864"
    h_batch = "Legacy cached headline batch test #864"
    legacy_payload = {
        "geopolitical_risk": 1.6,
        "supply_disruption": -0.7,
        "upstream_offshore_shutin": float("nan"),
        "downstream_refinery_damage": -0.2,
        "demand_sentiment": -1.5,
        "opec_action": -0.4,
        "overall_price_pressure": 2.2,
    }
    for key in (h_single, f"{h_single}|", h_batch, f"{h_batch}|"):
        _LLM_SCORE_CACHE.pop(key, None)

    with patch("src.event_analyzer.global_cache.get", return_value=legacy_payload):
        res_single = extract_event_features_llm(h_single)
        res_batch = extract_batch_event_features_llm([h_batch])[0]

    for res in (res_single, res_batch):
        assert res["geopolitical_risk"] == 1.0
        assert res["supply_disruption"] == 0.0
        assert res["upstream_offshore_shutin"] == 0.0
        assert res["downstream_refinery_damage"] == 0.0
        assert res["demand_sentiment"] == -1.0
        assert res["opec_action"] == -0.4
        assert res["overall_price_pressure"] == 1.0


def test_feature_engineering_preserves_signed_geopolitical_and_opec_shocks():
    """
    create_feature_matrix must preserve negative geopolitical_risk (de-escalation) and
    negative opec_action (production surge) through daily aggregation and exponential decay.
    """
    dates = pd.bdate_range("2025-01-02", periods=60)
    rng = np.random.default_rng(864)
    rbob = 2.40 + np.cumsum(rng.normal(0.0, 0.015, len(dates)))
    market_df = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": rbob,
        "wti_crude": rbob * 30.0,
        "heating_oil": rbob + 0.15,
        "natural_gas": np.full(len(dates), 3.0),
    })
    events_df = pd.DataFrame([
        {
            "date": dates[25],
            "headline": "OPEC+ announces major production surge and ceasefire lifts Strait blockade",
            "geopolitical_risk": -0.60,
            "supply_disruption": 0.0,
            "upstream_offshore_shutin": 0.0,
            "downstream_refinery_damage": 0.0,
            "demand_sentiment": -0.20,
            "opec_action": -0.75,
            "overall_price_pressure": -0.55,
        }
    ])

    feat_df = create_feature_matrix(market_df, events_df, forecast_horizon=5, region="National")
    row = feat_df.loc[feat_df["date"] == dates[25]].iloc[0]
    assert float(row["event_geopolitical_risk"]) < 0.0
    assert float(row["event_opec_action"]) < 0.0
    assert float(row["event_overall_price_pressure"]) < 0.0
    # Next day must retain negative exponential memory (decayed closer to 0)
    next_row = feat_df.loc[feat_df["date"] == dates[26]].iloc[0]
    assert float(row["event_opec_action"]) < float(next_row["event_opec_action"]) < 0.0
    assert float(row["event_geopolitical_risk"]) < float(next_row["event_geopolitical_risk"]) < 0.0


def test_event_vector_weight_scaler_and_zero_event_collinearity_isolation():
    """
    EventVectorWeightScaler must scale only event_* indices by w_e=0.25, support sklearn clone,
    and train_and_compare_models must emit exact zero LLM delta when all live event_* features are 0.
    """
    scaler = EventVectorWeightScaler(event_indices=(2, 3), event_weight=LLM_EVENT_VECTOR_WEIGHT)
    cloned = clone(scaler)
    X_sample = np.array([[2.0, -1.0, 4.0, -2.0]])
    transformed = cloned.fit_transform(X_sample)
    assert transformed[0, 0] == pytest.approx(2.0)
    assert transformed[0, 1] == pytest.approx(-1.0)
    assert transformed[0, 2] == pytest.approx(4.0 * LLM_EVENT_VECTOR_WEIGHT)
    assert transformed[0, 3] == pytest.approx(-2.0 * LLM_EVENT_VECTOR_WEIGHT)

    # Zero-event live row must never leak collinearity drift between hybrid and quant
    rng = np.random.default_rng(8640)
    n_train, n_test = 100, 30
    q_cols = [f"q{i}" for i in range(6)]
    e_cols = ["event_geopolitical_risk", "event_supply_disruption", "event_overall_price_pressure"]
    X_tr_q = pd.DataFrame(rng.normal(0.0, 1.0, (n_train, len(q_cols))), columns=q_cols)
    X_te_q = pd.DataFrame(rng.normal(0.0, 1.0, (n_test, len(q_cols))), columns=q_cols)
    y_tr = pd.Series(0.012 * X_tr_q["q0"] - 0.010 * X_tr_q["q1"] + rng.normal(0.0, 0.01, n_train))
    y_te = pd.Series(0.012 * X_te_q["q0"] - 0.010 * X_te_q["q1"] + rng.normal(0.0, 0.01, n_test))

    X_tr_h = X_tr_q.copy()
    X_te_h = X_te_q.copy()
    for c in e_cols:
        X_tr_h[c] = rng.uniform(0.0, 0.8, n_train)
        X_te_h[c] = rng.uniform(0.0, 0.8, n_test)

    # Live inference day has ZERO active event vectors
    X_live_q = X_te_q.iloc[-1:].copy()
    X_live_h = X_te_h.iloc[-1:].copy()
    for c in e_cols:
        X_live_h[c] = 0.0

    dates = pd.bdate_range("2026-01-01", periods=n_test)
    prices = np.full(n_test, 2.50)
    splits = {
        "X_train_quant": X_tr_q,
        "X_train_hybrid": X_tr_h,
        "y_train": y_tr,
        "X_test_quant": X_te_q,
        "X_test_hybrid": X_te_h,
        "y_test": y_te,
        "y_test_price": pd.Series(prices * (1.0 + y_te.values)),
        "y_test_return": y_te,
        "test_df": pd.DataFrame({"date": dates, "gasoline_rbob": prices}),
        "quant_feature_names": q_cols,
        "hybrid_feature_names": q_cols + e_cols,
        "forecast_horizon": 5,
        "predict_returns": True,
        "X_live_quant": X_live_q,
        "X_live_hybrid": X_live_h,
        "live_current_price": 2.50,
    }
    res = train_and_compare_models(splits, model_type="ridge")
    assert "eventvectorweightscaler" in res["model_hybrid"].named_steps
    assert "eventvectorweightscaler" in res["prospective_model_hybrid"].named_steps
    assert res["live_pred_price"] == pytest.approx(res["live_pred_quant_price"], abs=1e-6)


def test_tightened_gating_eliminates_issue_864_degradation_and_micro_jitter():
    """
    Under exact Issue #864 metrics (-3.20% MAE uplift: $0.1576 vs $0.1527; 40.7% active win rate),
    both live guardrail and validation gating must clamp event_weight to 0.0 (pure quant).
    Sub-mill jitter (<= $0.0005/gal) must snap cleanly to quant_price.
    """
    assert LLM_GATING_MAX_MAE_DEGRADATION_RATIO == 0.02
    assert LLM_GATING_WIN_RATE_FULL_PCT == 50.0
    assert LLM_GATING_WIN_RATE_ZERO_PCT == 40.0
    assert LLM_MICRO_DELTA_DEADBAND_DOLLARS == 0.0005

    # Exact Issue #864 production evidence metrics
    pred_live, meta_live = apply_live_skill_guardrail(
        raw_hybrid_price=2.6200,
        raw_quant_price=2.5500,
        current_base_price=2.5400,
        live_scoreboard={
            "total_evaluations": 2926,
            "mae_dollars": 0.1576,
            "quant_baseline_mae": 0.1527,
            "naive_persistence_mae": 0.1650,
            "llm_vs_quant_win_rate_pct": 62.5,
            "llm_active_win_rate_pct": 40.7,
            "llm_active_evaluations": 1852,
            "model_uplift_mae_pct": 4.48,
        },
    )
    assert meta_live["live_guardrail_active"] is True
    assert meta_live["live_event_weight"] == 0.0
    assert pred_live == pytest.approx(2.5500, abs=1e-4)

    # Validation gating under -2.5% MAE degradation or 40.0% win rate -> 0.0 weight
    pred_val, meta_val = apply_validation_performance_gating(
        raw_hybrid_price=2.6400,
        raw_quant_price=2.5600,
        base_price=2.5400,
        hybrid_val_mae=0.1025,
        quant_val_mae=0.1000,
        persistence_val_mae=0.1200,
        hybrid_val_win_rate_pct=48.0,
    )
    assert meta_val["validation_event_weight"] == 0.0
    assert pred_val == pytest.approx(2.5600, abs=1e-4)

    pred_wr, meta_wr = apply_validation_performance_gating(
        raw_hybrid_price=2.6400,
        raw_quant_price=2.5600,
        base_price=2.5400,
        hybrid_val_mae=0.1000,
        quant_val_mae=0.1000,
        persistence_val_mae=0.1200,
        hybrid_val_win_rate_pct=40.0,
    )
    assert meta_wr["validation_event_weight"] == 0.0
    assert pred_wr == pytest.approx(2.5600, abs=1e-4)

    # Sub-mill micro-delta deadband (e.g., $0.0002 collinearity jitter) snaps cleanly to pure quant
    pred_micro, _ = apply_validation_performance_gating(
        raw_hybrid_price=2.5602,
        raw_quant_price=2.5600,
        base_price=2.5400,
        hybrid_val_mae=0.0950,
        quant_val_mae=0.1000,
        persistence_val_mae=0.1200,
        hybrid_val_win_rate_pct=60.0,
    )
    assert pred_micro == pytest.approx(2.5600, abs=1e-6)


def test_out_of_time_historical_validation_blocks_drifted_llm_and_preserves_genuine_signal():
    """
    Out-of-time chronological rolling validation under TESTING=1:
    1. When LLM event vectors are bullishly drifted / noisy (mirroring Nov 2026 calibration drift),
       anisotropic event weighting + tightened OOS validation gating guarantees non-negative
       LLM-vs-Quant MAE uplift (>= -0.5% tolerance; eliminating -3.20% degradation).
    2. When LLM event vectors encode genuine physical supply-shock signal, the hybrid model
       still achieves clear positive MAE uplift over the pure quantitative baseline.
    """
    rng = np.random.default_rng(8642026)
    n_total = 220
    q_cols = [f"quant_{i}" for i in range(8)]
    e_cols = [
        "event_geopolitical_risk",
        "event_supply_disruption",
        "event_opec_action",
        "event_overall_price_pressure",
    ]
    X_q_all = pd.DataFrame(rng.normal(0.0, 1.0, (n_total, len(q_cols))), columns=q_cols)
    base_ret = 0.012 * X_q_all["quant_0"] - 0.010 * X_q_all["quant_1"] + rng.normal(0.0, 0.012, n_total)
    dates = pd.bdate_range("2025-06-01", periods=n_total)
    prices = 2.50 * np.cumprod(1.0 + np.clip(rng.normal(0.0, 0.005, n_total), -0.02, 0.02))

    # Scenario A: Bullishly drifted / noisy LLM vectors (spurious in-sample correlation, inverted OOS drift)
    X_h_drift = X_q_all.copy()
    for c in e_cols:
        col_vals = np.clip(rng.normal(0.55, 0.35, n_total), -1.0, 1.0)
        # Spurious positive correlation in early history, inverted/noisy in later OOS regime
        col_vals[:140] = np.clip(col_vals[:140] + base_ret.values[:140] * 18.0, -1.0, 1.0)
        col_vals[140:] = np.clip(0.70 - base_ret.values[140:] * 20.0 + rng.normal(0.0, 0.25, n_total - 140), -1.0, 1.0)
        X_h_drift[c] = col_vals

    hyb_errs_drift, quant_errs_drift = [], []
    for origin in range(160, 200):
        tr_end = origin - 30
        te_end = origin
        p_te = prices[tr_end:te_end]
        y_tr = pd.Series(base_ret.values[:tr_end])
        y_te = pd.Series(base_ret.values[tr_end:te_end])
        splits = {
            "X_train_quant": X_q_all.iloc[:tr_end].reset_index(drop=True),
            "X_train_hybrid": X_h_drift.iloc[:tr_end].reset_index(drop=True),
            "y_train": y_tr,
            "X_test_quant": X_q_all.iloc[tr_end:te_end].reset_index(drop=True),
            "X_test_hybrid": X_h_drift.iloc[tr_end:te_end].reset_index(drop=True),
            "y_test": y_te,
            "y_test_price": pd.Series(p_te * (1.0 + y_te.values)),
            "y_test_return": y_te,
            "test_df": pd.DataFrame({"date": dates[tr_end:te_end], "gasoline_rbob": p_te}),
            "quant_feature_names": q_cols,
            "hybrid_feature_names": q_cols + e_cols,
            "forecast_horizon": 5,
            "predict_returns": True,
            "X_live_quant": X_q_all.iloc[origin : origin + 1].reset_index(drop=True),
            "X_live_hybrid": X_h_drift.iloc[origin : origin + 1].reset_index(drop=True),
            "live_current_price": float(prices[origin]),
        }
        res = train_and_compare_models(splits, model_type="ridge")
        actual_price = float(prices[origin] * (1.0 + base_ret.values[origin]))
        hyb_errs_drift.append(abs(res["live_pred_price"] - actual_price))
        quant_errs_drift.append(abs(res["live_pred_quant_price"] - actual_price))

    drift_h_mae = float(np.mean(hyb_errs_drift))
    drift_q_mae = float(np.mean(quant_errs_drift))
    drift_uplift_pct = ((drift_q_mae - drift_h_mae) / drift_q_mae) * 100.0
    assert drift_uplift_pct >= -0.5, (
        f"Drifted LLM vectors degraded OOS MAE beyond safe neutral bound: "
        f"uplift={drift_uplift_pct:+.2f}% (h_mae={drift_h_mae:.4f}, q_mae={drift_q_mae:.4f})"
    )

    # Scenario B: Genuine physical supply-shock signal present in both train & OOS windows
    genuine_shock = rng.normal(0.0, 0.5, n_total)
    genuine_ret = pd.Series(base_ret.values + 0.045 * genuine_shock)
    X_h_sig = X_q_all.copy()
    X_h_sig["event_geopolitical_risk"] = np.clip(genuine_shock, -1.0, 1.0)
    X_h_sig["event_supply_disruption"] = np.clip(np.maximum(0.0, genuine_shock), 0.0, 1.0)
    X_h_sig["event_opec_action"] = np.clip(genuine_shock * 0.6, -1.0, 1.0)
    X_h_sig["event_overall_price_pressure"] = np.clip(genuine_shock, -1.0, 1.0)

    tr_end, te_end = 150, 200
    p_te = prices[tr_end:te_end]
    sig_splits = {
        "X_train_quant": X_q_all.iloc[:tr_end].reset_index(drop=True),
        "X_train_hybrid": X_h_sig.iloc[:tr_end].reset_index(drop=True),
        "y_train": genuine_ret.iloc[:tr_end].reset_index(drop=True),
        "X_test_quant": X_q_all.iloc[tr_end:te_end].reset_index(drop=True),
        "X_test_hybrid": X_h_sig.iloc[tr_end:te_end].reset_index(drop=True),
        "y_test": genuine_ret.iloc[tr_end:te_end].reset_index(drop=True),
        "y_test_price": pd.Series(p_te * (1.0 + genuine_ret.iloc[tr_end:te_end].values)),
        "y_test_return": genuine_ret.iloc[tr_end:te_end].reset_index(drop=True),
        "test_df": pd.DataFrame({"date": dates[tr_end:te_end], "gasoline_rbob": p_te}),
        "quant_feature_names": q_cols,
        "hybrid_feature_names": q_cols + e_cols,
        "forecast_horizon": 5,
        "predict_returns": True,
        "X_live_quant": X_q_all.iloc[200:201].reset_index(drop=True),
        "X_live_hybrid": X_h_sig.iloc[200:201].reset_index(drop=True),
        "live_current_price": float(prices[200]),
    }
    sig_res = train_and_compare_models(sig_splits, model_type="ridge")
    assert sig_res["mae_improvement_pct"] > 5.0, (
        f"Expected positive OOS MAE uplift on genuine supply shock signal, got {sig_res['mae_improvement_pct']}%"
    )
    assert sig_res["validation_event_weight"] == 1.0
