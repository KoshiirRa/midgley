"""
Regression tests for Issue #789:
Reconcile LLM Augmentation Win Rate Divergence (39.9% active vs 69.5% persistence-fallback).
"""

import json
import numpy as np
import pandas as pd
import pytest

from src.learning_tracker import (
    calculate_longitudinal_learning_curves,
    get_multi_window_performance_summary,
    load_prediction_dataset,
)
from src.models import (
    apply_live_skill_guardrail,
    apply_validation_performance_gating,
    train_and_compare_models,
)
from src.prediction_logger import (
    compute_mlops_observability_summary,
    compute_rolling_scoreboard_metrics,
)
from src.weekly_issue_reporter import (
    format_mlops_observability_markdown_section,
    load_prediction_records,
)


def test_load_prediction_records_recovers_quant_baseline_from_db_pit_json_and_csv(tmp_path, monkeypatch):
    """
    DB records recover quant_baseline_5d_price from their own point_in_time_features JSON,
    enrich missing current_base_price from CSV when forecast_ids differ, and NEVER borrow
    quant_baseline_5d_price across mismatched forecast_ids/issuances (Issues #789, #884).
    """
    csv_path = tmp_path / "prediction_history.csv"
    csv_df = pd.DataFrame([
        {
            "forecast_id": "csv_id_2",
            "region": "National",
            "model_version": "v1.6-Ipatieff-National-Ridge",
            "log_timestamp": "2026-11-10 04:00:00",
            "forecast_target_date": "2026-11-17",
            "forecast_horizon_days": 5,
            "current_base_price": 2.40,
            "predicted_5d_price": 2.55,
            "quant_baseline_5d_price": 2.46,
            "actual_5d_price": 2.45,
            "error_dollars": 0.10,
            "directional_hit": 1,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        }
    ])
    csv_df.to_csv(csv_path, index=False)

    db_rows = [
        # Row 1: quant_baseline_5d_price stored in point_in_time_features JSON only
        {
            "forecast_id": "db_only_1",
            "region": "National",
            "model_version": "v1.6-Ipatieff-National-Ridge",
            "log_timestamp": "2026-11-11",
            "forecast_target_date": "2026-11-18",
            "forecast_horizon_days": 5,
            "predicted_5d_price": 2.58,
            "prediction_lower_95ci": 2.30,
            "prediction_upper_95ci": 2.85,
            "llm_price_pressure": 0.35,
            "llm_supply_disruption": 0.25,
            "point_in_time_features": json.dumps({
                "current_base_price": 2.35,
                "quant_baseline_5d_price": 2.49,
                "data_source_provenance": "yfinance:RB=F",
            }),
            "run_type": "LIVE_PROSPECTIVE",
            "actual_5d_price": 2.48,
            "error_dollars": 0.10,
            "directional_hit": 1,
            "within_95ci_hit": 1,
        },
        # Row 2: mismatched forecast_id, missing current_base_price and quant_baseline in JSON ->
        # current_base_price is enriched from CSV, but quant_baseline_5d_price MUST remain NaN (Issue #884)
        {
            "forecast_id": "db_mismatched_2",
            "region": "National",
            "model_version": "v1.6-Ipatieff-National-Ridge",
            "log_timestamp": "2026-11-10",
            "forecast_target_date": "2026-11-17",
            "forecast_horizon_days": 5,
            "predicted_5d_price": 2.55,
            "prediction_lower_95ci": 2.30,
            "prediction_upper_95ci": 2.80,
            "llm_price_pressure": 0.20,
            "llm_supply_disruption": 0.10,
            "point_in_time_features": json.dumps({}),
            "run_type": "LIVE_PROSPECTIVE",
            "actual_5d_price": 2.45,
            "error_dollars": 0.10,
            "directional_hit": 1,
            "within_95ci_hit": 1,
        },
    ]

    class _FakeDB:
        def execute(self, _sql):
            return db_rows

    import src.db.client as db_client

    monkeypatch.setattr(db_client, "get_db", lambda: _FakeDB())

    loaded = load_prediction_records(str(csv_path), as_of_date="2026-11-29")
    assert "quant_baseline_5d_price" in loaded.columns

    r1 = loaded[loaded["forecast_id"] == "db_only_1"].iloc[0]
    assert float(r1["quant_baseline_5d_price"]) == pytest.approx(2.49, abs=1e-4)
    assert r1["data_source_provenance"] == "yfinance:RB=F"

    r2 = loaded[loaded["forecast_id"] == "db_mismatched_2"].iloc[0]
    assert float(r2["current_base_price"]) == pytest.approx(2.40, abs=1e-4)
    assert pd.isna(r2["quant_baseline_5d_price"])

    # Only Row 1 has a genuine paired quant baseline (hybrid err 0.10 > quant err 0.01);
    # Row 2 is excluded from paired quant attribution rather than borrowing another row's quant.
    db_only_slice = loaded[loaded["forecast_id"].isin(["db_only_1", "db_mismatched_2"])]
    obs = compute_mlops_observability_summary(window_days=30, include_retroactive=False, df=db_only_slice, as_of_date="2026-11-29")
    assert obs["total_evaluations"] == 2
    assert obs["quant_compared_evaluations"] == 1
    assert obs["llm_augmentation_win_rate_pct"] == 0.0
    assert obs["llm_active_win_rate_pct"] == 0.0
    assert obs["llm_mae_uplift_pct"] < 0.0


def test_scoreboard_and_observability_exclude_missing_quant_and_expose_active_win_rate():
    """
    Rows missing quant_baseline_5d_price must be excluded from pure-quant win-rate denominators
    (never substituted with naive persistence), and tie-free active-delta metrics must be exposed
    identically across rolling scoreboard and MLOps observability summaries.
    """
    rows = []
    # 2 active LLM wins (h_err=0.01 < q_err=0.04)
    for i in range(2):
        rows.append({
            "forecast_id": f"win_{i}",
            "region": "National",
            "forecast_target_date": f"2026-11-{10 + i:02d}",
            "forecast_horizon_days": 5,
            "current_base_price": 2.30,
            "predicted_5d_price": 2.51,
            "quant_baseline_5d_price": 2.46,
            "actual_5d_price": 2.50,
            "error_dollars": 0.01,
            "directional_hit": 1,
            "within_95ci_hit": 1,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        })
    # 3 active LLM losses (h_err=0.08 > q_err=0.02)
    for i in range(3):
        rows.append({
            "forecast_id": f"loss_{i}",
            "region": "National",
            "forecast_target_date": f"2026-11-{12 + i:02d}",
            "forecast_horizon_days": 5,
            "current_base_price": 2.30,
            "predicted_5d_price": 2.58,
            "quant_baseline_5d_price": 2.52,
            "actual_5d_price": 2.50,
            "error_dollars": 0.08,
            "directional_hit": 1,
            "within_95ci_hit": 1,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        })
    # 5 exact zero-delta ties (pred == quant)
    for i in range(5):
        rows.append({
            "forecast_id": f"tie_{i}",
            "region": "National",
            "forecast_target_date": f"2026-11-{15 + i:02d}",
            "forecast_horizon_days": 5,
            "current_base_price": 2.30,
            "predicted_5d_price": 2.48,
            "quant_baseline_5d_price": 2.48,
            "actual_5d_price": 2.50,
            "error_dollars": 0.02,
            "directional_hit": 1,
            "within_95ci_hit": 1,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        })
    # 4 rows with missing quant_baseline_5d_price where hybrid beats naive persistence
    for i in range(4):
        rows.append({
            "forecast_id": f"missing_q_{i}",
            "region": "National",
            "forecast_target_date": f"2026-11-{20 + i:02d}",
            "forecast_horizon_days": 5,
            "current_base_price": 2.20,
            "predicted_5d_price": 2.49,
            "quant_baseline_5d_price": np.nan,
            "actual_5d_price": 2.50,
            "error_dollars": 0.01,
            "directional_hit": 1,
            "within_95ci_hit": 1,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        })

    df = pd.DataFrame(rows)
    sb = compute_rolling_scoreboard_metrics(window_days=30, include_retroactive=False, df=df, as_of_date="2026-11-29")
    obs = compute_mlops_observability_summary(window_days=30, include_retroactive=False, df=df, as_of_date="2026-11-29")

    assert sb["total_evaluations"] == 14
    assert sb["quant_compared_evaluations"] == 10
    assert sb["llm_active_evaluations"] == 5
    assert sb["llm_tie_evaluations"] == 5
    assert sb["llm_vs_quant_win_rate_pct"] == pytest.approx(70.0, abs=1e-2)
    assert sb["llm_active_win_rate_pct"] == pytest.approx(40.0, abs=1e-2)
    assert sb["llm_mae_uplift_pct"] < 0.0  # hybrid degraded quant on the 10 compared rows

    # MLOps observability must match rolling scoreboard identically
    assert obs["quant_compared_evaluations"] == sb["quant_compared_evaluations"]
    assert obs["llm_active_evaluations"] == sb["llm_active_evaluations"]
    assert obs["llm_tie_evaluations"] == sb["llm_tie_evaluations"]
    assert obs["llm_augmentation_win_rate_pct"] == sb["llm_vs_quant_win_rate_pct"]
    assert obs["llm_active_win_rate_pct"] == sb["llm_active_win_rate_pct"]
    assert obs["llm_mae_uplift_pct"] == sb["llm_mae_uplift_pct"]
    assert obs["model_vs_persistence_win_rate_pct"] == sb["model_vs_persistence_win_rate_pct"]


def test_learning_tracker_excludes_backtests_and_nan_quant_losses(tmp_path):
    """
    learning_tracker must exclude retroactive backtests and Test_* regions by default,
    and exclude NaN quant_baseline_5d_price rows rather than scoring them as 0.0 losses.
    """
    csv_path = tmp_path / "prediction_history.csv"
    dates = pd.date_range("2026-10-01", periods=15, freq="D")
    rows = []
    for idx, dt in enumerate(dates):
        rows.append({
            "forecast_id": f"live_{idx}",
            "region": "National",
            "forecast_target_date": dt.strftime("%Y-%m-%d"),
            "current_base_price": 2.40,
            "predicted_5d_price": 2.49,
            "quant_baseline_5d_price": 2.45 if idx < 10 else np.nan,
            "actual_5d_price": 2.50,
            "directional_hit": 1,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        })
    # Retroactive backtest and test fixture rows that must be excluded
    rows.append({
        "forecast_id": "retro_1",
        "region": "National",
        "forecast_target_date": "2026-10-05",
        "current_base_price": 2.40,
        "predicted_5d_price": 2.90,
        "quant_baseline_5d_price": 2.49,
        "actual_5d_price": 2.50,
        "directional_hit": 0,
        "run_type": "RETROSPECTIVE_BACKTEST",
        "is_retroactive_backtest": True,
    })
    rows.append({
        "forecast_id": "test_1",
        "region": "Test_Region",
        "forecast_target_date": "2026-10-05",
        "current_base_price": 2.40,
        "predicted_5d_price": 2.90,
        "quant_baseline_5d_price": 2.49,
        "actual_5d_price": 2.50,
        "directional_hit": 0,
        "run_type": "LIVE_PROSPECTIVE",
        "is_retroactive_backtest": False,
    })
    pd.DataFrame(rows).to_csv(csv_path, index=False)

    loaded = load_prediction_dataset(str(csv_path))
    assert len(loaded) == 15
    assert "Test_Region" not in set(loaded["region"])

    summary = get_multi_window_performance_summary(df=loaded)
    all_time = [w for w in summary if w["window_name"] == "All-Time Window"][0]
    # All 10 rows with valid quant_baseline_5d_price are LLM wins; 5 NaN rows must NOT drag it to 66.7%
    assert all_time["llm_win_rate_pct"] == 100.0

    curves = calculate_longitudinal_learning_curves(df=loaded, window_days=14, step_days=5)
    assert len(curves["llm_win_rate_pct"]) > 0
    assert all(wr == 100.0 for wr in curves["llm_win_rate_pct"])


def test_validation_gating_isolates_persistence_shrinkage_and_active_win_rate():
    """
    Stage-2 persistence shrinkage in apply_validation_performance_gating must apply symmetrically
    to gated_quant_price so event_weight=0 yields zero artificial LLM delta, and low OOS active
    win rate (<35%) must shrink event_weight to 0 even when MAE appears close.
    """
    # Case 1: event_weight=0 AND persistence shrinkage active (model_weight < 1)
    pred1, meta1 = apply_validation_performance_gating(
        raw_hybrid_price=2.80,
        raw_quant_price=2.66,
        base_price=2.50,
        hybrid_val_mae=0.180,
        quant_val_mae=0.160,  # +12.5% degradation -> event_weight = 0.0
        persistence_val_mae=0.120,  # quant worse than persistence -> model_weight < 1.0
    )
    assert meta1["validation_event_weight"] == 0.0
    assert meta1["validation_model_weight"] < 1.0
    assert pred1 == pytest.approx(meta1["gated_quant_price"], abs=1e-4)
    assert 2.50 < pred1 < 2.66

    # Case 2: MAE roughly tied, but OOS active win rate is 30% (<35%) -> shrink event_weight to 0
    pred2, meta2 = apply_validation_performance_gating(
        raw_hybrid_price=2.74,
        raw_quant_price=2.62,
        base_price=2.55,
        hybrid_val_mae=0.100,
        quant_val_mae=0.100,
        persistence_val_mae=0.120,
        hybrid_val_win_rate_pct=30.0,
    )
    assert meta2["validation_gated"] is True
    assert meta2["validation_event_weight"] == 0.0
    assert pred2 == pytest.approx(2.62, abs=1e-4)
    assert meta2["gated_quant_price"] == pytest.approx(2.62, abs=1e-4)


def test_live_skill_guardrail_uses_active_win_rate_and_symmetric_persistence_baseline():
    """
    Stage 1 must prefer tie-free llm_active_win_rate_pct when llm_active_evaluations >= min_evaluations
    so zero-delta ties cannot mask severe active LLM degradation (e.g., 20% active vs 52% inclusive),
    and Stage 2 must return a symmetrically blended gated_quant_price.
    """
    # Case 1: Inclusive win rate looks healthy (52%) due to ties, but active win rate is 20% (n=40)
    pred1, meta1 = apply_live_skill_guardrail(
        raw_hybrid_price=4.9500,
        raw_quant_price=4.8800,
        current_base_price=4.9000,
        live_scoreboard={
            "total_evaluations": 100,
            "mae_dollars": 0.2400,
            "quant_baseline_mae": 0.2400,
            "naive_persistence_mae": 0.2600,
            "llm_vs_quant_win_rate_pct": 52.0,
            "llm_active_win_rate_pct": 20.0,
            "llm_active_evaluations": 40,
            "model_uplift_mae_pct": 7.69,
        },
    )
    assert meta1["live_guardrail_active"] is True
    assert meta1["live_event_weight"] == 0.0
    assert meta1["persistence_blended"] is False
    assert pred1 == pytest.approx(4.8800, abs=1e-4)
    assert meta1["gated_quant_price"] == pytest.approx(4.8800, abs=1e-4)

    # Case 2: Stage 1 disables LLM (event_weight=0) AND Stage 2 blends toward persistence ->
    # final_price and gated_quant_price must match identically (zero artificial LLM delta).
    pred2, meta2 = apply_live_skill_guardrail(
        raw_hybrid_price=2.5500,
        raw_quant_price=2.3600,
        current_base_price=2.4000,
        live_scoreboard={
            "total_evaluations": 60,
            "mae_dollars": 0.1400,
            "quant_baseline_mae": 0.1200,
            "naive_persistence_mae": 0.1000,
            "llm_vs_quant_win_rate_pct": 50.0,
            "llm_active_win_rate_pct": 25.0,
            "llm_active_evaluations": 30,
            "model_uplift_mae_pct": -40.0,
        },
    )
    assert meta2["live_event_weight"] == 0.0
    assert meta2["persistence_blended"] is True
    assert pred2 == pytest.approx(2.3800, abs=1e-4)
    assert meta2["gated_quant_price"] == pytest.approx(pred2, abs=1e-4)


def test_train_and_compare_models_aligns_quant_baseline_under_persistence_shrinkage():
    """
    When validation gating shrinks event_weight to 0 and applies Stage-2 persistence shrinkage,
    train_and_compare_models must emit live_pred_price == live_pred_quant_price.
    """
    rng = np.random.default_rng(789)
    n_train, n_test = 80, 25
    q_cols = ["f0", "f1", "f2"]
    e_cols = ["event_overall_price_pressure", "event_supply_disruption"]
    X_tr_q = pd.DataFrame(rng.normal(0.0, 1.0, (n_train, len(q_cols))), columns=q_cols)
    X_te_q = pd.DataFrame(rng.normal(0.0, 1.0, (n_test, len(q_cols))), columns=q_cols)
    # Pure noise target so persistence beats Ridge on validation, and noisy events degrade hybrid
    y_tr = pd.Series(rng.normal(0.0, 0.005, n_train))
    y_te = pd.Series(rng.normal(0.0, 0.005, n_test))
    X_tr_h = X_tr_q.copy()
    X_tr_h["event_overall_price_pressure"] = y_tr * 50.0  # spurious in-sample fit
    X_tr_h["event_supply_disruption"] = rng.uniform(0.0, 1.0, n_train)
    X_te_h = X_te_q.copy()
    X_te_h["event_overall_price_pressure"] = -y_te * 80.0 + rng.normal(0.0, 1.5, n_test)
    X_te_h["event_supply_disruption"] = rng.uniform(0.0, 1.0, n_test)

    X_live_q = X_te_q.iloc[-1:].copy()
    X_live_h = X_te_h.iloc[-1:].copy()
    X_live_h["event_overall_price_pressure"] = 0.85
    X_live_h["event_supply_disruption"] = 0.60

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
    assert res["validation_event_weight"] == 0.0
    assert res["live_pred_price"] == pytest.approx(res["live_pred_quant_price"], abs=1e-4)
    assert res["validation_hybrid_active_win_rate_pct"] is not None


def test_weekly_observability_markdown_reports_active_win_rate_uplift_and_persistence():
    """
    Weekly report MLOps observability table must explicitly report Active-Delta LLM Win Rate,
    LLM vs Pure Quant MAE Uplift, and Model vs Naive Persistence Win Rate alongside the
    inclusive win rate so tie-masking or persistence confusion cannot occur.
    """
    rows = [
        # 2 active wins, 3 active losses, 5 ties -> 70% inclusive, 40% active, degrading quant MAE
        *[
            {
                "forecast_id": f"w_{i}",
                "region": "National",
                "forecast_target_date": f"2026-11-{10 + i:02d}",
                "forecast_horizon_days": 5,
                "current_base_price": 2.30,
                "predicted_5d_price": 2.51,
                "quant_baseline_5d_price": 2.47,
                "actual_5d_price": 2.50,
                "error_dollars": 0.01,
                "directional_hit": 1,
                "within_95ci_hit": 1,
                "llm_price_pressure": 0.25,
                "llm_supply_disruption": 0.15,
                "data_source_provenance": "yfinance:RB=F",
                "run_type": "LIVE_PROSPECTIVE",
                "is_retroactive_backtest": False,
            }
            for i in range(2)
        ],
        *[
            {
                "forecast_id": f"l_{i}",
                "region": "National",
                "forecast_target_date": f"2026-11-{12 + i:02d}",
                "forecast_horizon_days": 5,
                "current_base_price": 2.30,
                "predicted_5d_price": 2.60,
                "quant_baseline_5d_price": 2.52,
                "actual_5d_price": 2.50,
                "error_dollars": 0.10,
                "directional_hit": 1,
                "within_95ci_hit": 1,
                "llm_price_pressure": 0.40,
                "llm_supply_disruption": 0.30,
                "data_source_provenance": "yfinance:RB=F",
                "run_type": "LIVE_PROSPECTIVE",
                "is_retroactive_backtest": False,
            }
            for i in range(3)
        ],
        *[
            {
                "forecast_id": f"t_{i}",
                "region": "National",
                "forecast_target_date": f"2026-11-{15 + i:02d}",
                "forecast_horizon_days": 5,
                "current_base_price": 2.30,
                "predicted_5d_price": 2.48,
                "quant_baseline_5d_price": 2.48,
                "actual_5d_price": 2.50,
                "error_dollars": 0.02,
                "directional_hit": 1,
                "within_95ci_hit": 1,
                "llm_price_pressure": 0.0,
                "llm_supply_disruption": 0.0,
                "data_source_provenance": "yfinance:RB=F",
                "run_type": "LIVE_PROSPECTIVE",
                "is_retroactive_backtest": False,
            }
            for i in range(5)
        ],
    ]
    md = format_mlops_observability_markdown_section(
        df=pd.DataFrame(rows), window_days=30, as_of_date="2026-11-29"
    )
    assert "LLM Augmentation Win Rate (vs Pure Quant)" in md
    assert "Active-Delta LLM Win Rate (Excl. Ties)" in md
    assert "40.0%" in md
    assert "5 active / 5 ties" in md
    assert "LLM vs Pure Quant MAE Uplift" in md
    assert "⚠️ Degrading Quant" in md
    assert "Model vs Naive Persistence Win Rate" in md
    assert "+0.1700" in md
    assert "+0.1200" in md


def test_runner_logs_live_llm_attribution_and_symmetric_guardrail_quant(monkeypatch):
    """
    Regional runner must pass point-in-time live LLM pressure/disruption vectors into
    log_predictions() and propagate symmetrically persistence-blended gated_quant_price
    from apply_live_skill_guardrail() so llm_augmentation_delta stays isolated.
    """
    from src.locations import runner as regional_runner

    dates = pd.bdate_range("2026-09-01", periods=30)
    rbob = 2.40 + np.linspace(0.0, 0.10, len(dates))
    retail = 3.20 + np.linspace(0.0, 0.12, len(dates)) + np.sin(np.arange(len(dates)) / 3.0) * 0.03
    market_df = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": rbob,
        "tulsa_retail_gasoline": retail,
    })

    x_test = pd.DataFrame({
        "f0": np.ones(5),
        "event_overall_price_pressure": [0.1, 0.2, 0.3, 0.4, 0.5],
        "event_supply_disruption": [0.05, 0.1, 0.15, 0.2, 0.25],
    })
    x_live = pd.DataFrame({
        "f0": [1.0],
        "event_overall_price_pressure": [0.42],
        "event_supply_disruption": [0.31],
    })
    test_df = market_df.iloc[-5:].copy()

    class _StubModel:
        def __init__(self, val):
            self._val = val

        def predict(self, _x):
            return np.array([self._val])

    fake_res = {
        "model_hybrid": _StubModel(float(rbob[-1] + 0.12)),
        "model_quant": _StubModel(float(rbob[-1] - 0.04)),
        "splits": {
            "test_df": test_df,
            "X_test_hybrid": x_test,
            "X_test_quant": x_test[["f0"]],
            "X_live_hybrid": x_live,
            "X_live_quant": x_live[["f0"]],
            "live_current_price": float(rbob[-1]),
        },
        "predictions_hybrid": rbob[-5:] + 0.03,
        "predictions_quant": rbob[-5:] + 0.01,
        "live_pred_price": float(rbob[-1] + 0.12),
        "live_pred_quant_price": float(rbob[-1] - 0.04),
        "metrics_quant": {"MAE": 0.05},
        "metrics_hybrid": {"MAE": 0.06},
        "mae_improvement_pct": -20.0,
    }

    logged_live_rows = []

    def _fake_log_predictions(df_in, **kwargs):
        logged_live_rows.append((df_in.copy(), kwargs))
        return len(df_in)

    import src.locations.tulsa.regional as tulsa_mod

    monkeypatch.setattr(tulsa_mod, "fetch_tulsa_market_data", lambda **_k: market_df)
    monkeypatch.setattr(tulsa_mod, "get_tulsa_regional_events", lambda: pd.DataFrame())
    monkeypatch.setattr(regional_runner, "fetch_live_metro_retail_price", lambda _reg: {"price": float(retail[-1])})
    monkeypatch.setattr(regional_runner, "train_multi_horizon_models", lambda *_a, **_k: {5: fake_res})
    monkeypatch.setattr(regional_runner, "backfill_new_region_history", lambda *_a, **_k: 0)
    monkeypatch.setattr(regional_runner, "backfill_actual_prices_and_evaluate", lambda *_a, **_k: pd.DataFrame())
    monkeypatch.setattr(regional_runner, "log_predictions", _fake_log_predictions)
    monkeypatch.setattr(regional_runner, "get_known_future_tax_deltas", lambda **_k: 0.0)
    monkeypatch.setattr(
        "src.prediction_logger.read_prediction_history",
        lambda *_a, **_k: pd.DataFrame({"dummy": [1]}),
    )
    monkeypatch.setattr(
        "src.prediction_logger.compute_rolling_scoreboard_metrics",
        lambda **_k: {
            "total_evaluations": 40,
            "mae_dollars": 0.15,
            "quant_baseline_mae": 0.12,
            "naive_persistence_mae": 0.10,
            "llm_vs_quant_win_rate_pct": 52.0,
            "llm_active_win_rate_pct": 20.0,
            "llm_active_evaluations": 30,
            "model_uplift_mae_pct": -50.0,
        },
    )

    regional_runner.run_regional_pipeline(
        region_id="tulsa",
        live_pump_price=float(retail[-1]),
        use_llm_api=False,
        model_type="ridge",
    )

    assert len(logged_live_rows) == 1
    df_logged, _kwargs = logged_live_rows[0]
    row = df_logged.iloc[0]
    assert float(row["llm_price_pressure"]) == pytest.approx(0.42, abs=1e-4)
    assert float(row["llm_supply_disruption"]) == pytest.approx(0.31, abs=1e-4)
    # Stage 1 shrank event_weight=0 AND Stage 2 persistence-blended both symmetrically
    assert float(row["predicted_5d_price"]) == pytest.approx(float(row["quant_baseline_5d_price"]), abs=1e-4)

