"""
Regression tests for Issue #884:
Preserve missing quant-only forecasts instead of imputing persistence, hybrid,
national base, or borrowed values from other rows.
"""

import csv
import json
import urllib.request

import numpy as np
import pandas as pd
import pytest

import src.prediction_logger as pred_logger
from src.learning_tracker import (
    calculate_longitudinal_learning_curves,
    generate_learning_journal_markdown,
    generate_learning_telemetry_html_snippet,
    get_multi_window_performance_summary,
)
from src.models import apply_live_skill_guardrail
from src.prediction_logger import (
    compute_horizon_scoreboard_breakdown,
    compute_mlops_observability_summary,
    compute_regional_scoreboard_breakdown,
    compute_rolling_scoreboard_metrics,
    log_predictions,
    sync_predictions_to_cloud,
)
from src.weekly_issue_reporter import (
    format_mlops_observability_markdown_section,
    load_prediction_records,
)


def test_log_predictions_preserves_missing_genuine_tie_and_active_delta_in_csv_and_pit_json(
    tmp_path, monkeypatch
):
    """
    - Missing quant -> blank quant_baseline_5d_price AND blank llm_augmentation_delta in CSV,
      and strict JSON null (never 0.0 or NaN) in DB point_in_time_features.
    - Genuine quant == base_price == predicted_5d_price -> preserved with 0.0 delta.
    - Active-delta quant -> preserved with computed delta.
    """
    csv_path = tmp_path / "prediction_history.csv"
    monkeypatch.setattr(pred_logger, "HISTORY_CSV_PATH", str(csv_path))

    captured_db_stmts = []

    class _FakeDB:
        def execute_batch(self, stmts):
            captured_db_stmts.extend(stmts)

    import src.db.client as db_client

    monkeypatch.setattr(db_client, "get_db", lambda: _FakeDB())

    pred_df = pd.DataFrame([
        {
            "date": "2026-11-10",
            "forecast_target_date": "2026-11-17",
            "current_price": 3.20,
            "predicted_5d_price": 3.35,
            # Missing quant (NaN) -> must NOT become base_price (3.20) or delta 0.0
            "quant_baseline_5d_price": np.nan,
            "forecast_horizon_days": 5,
            "is_retroactive_backtest": False,
        },
        {
            "date": "2026-11-11",
            "forecast_target_date": "2026-11-18",
            "current_price": 3.20,
            "predicted_5d_price": 3.20,
            # Genuine tie where quant == base == hybrid
            "quant_baseline_5d_price": 3.20,
            "forecast_horizon_days": 5,
            "is_retroactive_backtest": False,
        },
        {
            "date": "2026-11-12",
            "forecast_target_date": "2026-11-19",
            "current_price": 3.20,
            "predicted_5d_price": 3.42,
            # Active LLM delta (+0.12 over pure quant 3.30)
            "quant_baseline_5d_price": 3.30,
            "forecast_horizon_days": 5,
            "is_retroactive_backtest": False,
        },
    ])

    n_logged = log_predictions(
        pred_df,
        region="Tulsa_OK",
        model_version="v1.6-Ipatieff-TulsaOK-Ridge",
        run_type="LIVE_PROSPECTIVE",
        is_retroactive_backtest=False,
    )
    assert n_logged == 3

    # Verify raw CSV cells directly so blank vs "0.0" is unambiguous
    with open(csv_path, "r", encoding="utf-8", newline="") as f:
        csv_rows = list(csv.DictReader(f))
    assert len(csv_rows) == 3

    # Row 0: missing quant -> both CSV fields strictly blank
    assert csv_rows[0]["quant_baseline_5d_price"] == ""
    assert csv_rows[0]["llm_augmentation_delta"] == ""

    # Row 1: genuine unchanged tie -> quant == 3.2, delta == 0.0
    assert float(csv_rows[1]["quant_baseline_5d_price"]) == pytest.approx(3.20, abs=1e-4)
    assert float(csv_rows[1]["llm_augmentation_delta"]) == pytest.approx(0.0, abs=1e-4)

    # Row 2: active delta -> quant == 3.3, delta == +0.12
    assert float(csv_rows[2]["quant_baseline_5d_price"]) == pytest.approx(3.30, abs=1e-4)
    assert float(csv_rows[2]["llm_augmentation_delta"]) == pytest.approx(0.12, abs=1e-4)

    # Verify DB point_in_time_features JSON contains strict JSON null (never NaN or 0.0)
    assert len(captured_db_stmts) == 3
    pit_raw_0 = captured_db_stmts[0][1][11]
    assert "NaN" not in pit_raw_0
    pit_0 = json.loads(pit_raw_0)
    assert pit_0["quant_baseline_5d_price"] is None
    assert pit_0["llm_augmentation_delta"] is None

    pit_1 = json.loads(captured_db_stmts[1][1][11])
    assert pit_1["quant_baseline_5d_price"] == pytest.approx(3.20, abs=1e-4)
    assert pit_1["llm_augmentation_delta"] == pytest.approx(0.0, abs=1e-4)

    pit_2 = json.loads(captured_db_stmts[2][1][11])
    assert pit_2["quant_baseline_5d_price"] == pytest.approx(3.30, abs=1e-4)
    assert pit_2["llm_augmentation_delta"] == pytest.approx(0.12, abs=1e-4)


def test_log_predictions_without_quant_column_keeps_quant_and_delta_blank(tmp_path, monkeypatch):
    """When quant_baseline_5d_price column is omitted entirely, both quant and delta stay blank."""
    csv_path = tmp_path / "prediction_history.csv"
    monkeypatch.setattr(pred_logger, "HISTORY_CSV_PATH", str(csv_path))

    pred_df = pd.DataFrame([{
        "date": "2026-11-10",
        "forecast_target_date": "2026-11-17",
        "current_price": 3.10,
        "predicted_5d_price": 3.22,
        "forecast_horizon_days": 5,
    }])
    assert log_predictions(pred_df, region="Tulsa_OK", is_retroactive_backtest=False) == 1

    with open(csv_path, "r", encoding="utf-8", newline="") as f:
        row = list(csv.DictReader(f))[0]
    assert row["quant_baseline_5d_price"] == ""
    assert row["llm_augmentation_delta"] == ""


def test_cloud_sync_and_backfill_turso_emit_sql_and_json_null_for_missing_quant(
    tmp_path, monkeypatch
):
    """
    Turso Hrana sync, Cloudflare D1 JSON sync, and scripts/backfill_turso_ledger.py
    must emit SQL/JSON null for missing quant_baseline_5d_price and llm_augmentation_delta,
    never 0.0 or NaN.
    """
    df_sync = pd.DataFrame([
        {
            "forecast_id": "id_missing",
            "issued_at_utc": "2026-11-10T12:00:00+00:00",
            "log_timestamp": "2026-11-10 12:00:00",
            "forecast_target_date": "2026-11-17",
            "forecast_horizon_days": 5,
            "region": "National",
            "model_version": "v1.6-Ipatieff-National-Ridge",
            "run_type": "LIVE_PROSPECTIVE",
            "headline_trigger": "",
            "current_base_price": 2.40,
            "predicted_5d_price": 2.50,
            "predicted_direction": "UP",
            "actual_5d_price": np.nan,
            "actual_direction": "",
            "error_dollars": np.nan,
            "directional_hit": np.nan,
            "llm_price_pressure": 0.1,
            "llm_supply_disruption": 0.0,
            "quant_baseline_5d_price": np.nan,
            "llm_augmentation_delta": np.nan,
            "prediction_lower_95ci": 2.30,
            "prediction_upper_95ci": 2.70,
            "within_95ci_hit": np.nan,
            "data_source_provenance": "yfinance",
            "is_retroactive_backtest": False,
        },
        {
            "forecast_id": "id_present",
            "issued_at_utc": "2026-11-11T12:00:00+00:00",
            "log_timestamp": "2026-11-11 12:00:00",
            "forecast_target_date": "2026-11-18",
            "forecast_horizon_days": 5,
            "region": "National",
            "model_version": "v1.6-Ipatieff-National-Ridge",
            "run_type": "LIVE_PROSPECTIVE",
            "headline_trigger": "",
            "current_base_price": 2.40,
            "predicted_5d_price": 2.40,
            "predicted_direction": "FLAT",
            "actual_5d_price": np.nan,
            "actual_direction": "",
            "error_dollars": np.nan,
            "directional_hit": np.nan,
            "llm_price_pressure": 0.0,
            "llm_supply_disruption": 0.0,
            "quant_baseline_5d_price": 2.40,
            "llm_augmentation_delta": 0.0,
            "prediction_lower_95ci": 2.20,
            "prediction_upper_95ci": 2.60,
            "within_95ci_hit": np.nan,
            "data_source_provenance": "yfinance",
            "is_retroactive_backtest": False,
        },
    ])

    class _DummyResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b'{"results": []}'

    # 1. Turso sync in src/prediction_logger.py
    turso_payloads = []

    def _fake_turso_urlopen(req, timeout=15.0):
        turso_payloads.append(json.loads(req.data.decode("utf-8")))
        return _DummyResponse()

    monkeypatch.setenv("TURSO_DATABASE_URL", "https://example.turso.io")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "test-token")
    monkeypatch.delenv("CLOUDFLARE_CACHE_URL", raising=False)
    monkeypatch.setattr(urllib.request, "urlopen", _fake_turso_urlopen)

    res_turso = sync_predictions_to_cloud(df=df_sync)
    assert res_turso["status"] == "synced"
    # Second request is the INSERT batch (first is CREATE TABLE)
    exec_reqs = [r for r in turso_payloads[1]["requests"] if r["type"] == "execute"]
    assert len(exec_reqs) == 2
    args_missing = exec_reqs[0]["stmt"]["args"]
    args_present = exec_reqs[1]["stmt"]["args"]
    # Column indices 18 and 19 are quant_baseline_5d_price and llm_augmentation_delta
    assert args_missing[18] == {"type": "null"}
    assert args_missing[19] == {"type": "null"}
    assert args_present[18] == {"type": "float", "value": 2.4}
    assert args_present[19] == {"type": "float", "value": 0.0}

    # 2. Cloudflare D1 sync in src/prediction_logger.py
    cf_raw_bodies = []

    def _fake_cf_urlopen(req, timeout=15.0):
        cf_raw_bodies.append(req.data.decode("utf-8"))
        return _DummyResponse()

    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("CLOUDFLARE_CACHE_URL", "https://cache.example.workers.dev")
    monkeypatch.setattr(urllib.request, "urlopen", _fake_cf_urlopen)

    res_cf = sync_predictions_to_cloud(df=df_sync)
    assert res_cf["status"] == "synced"
    assert len(cf_raw_bodies) == 1
    assert "NaN" not in cf_raw_bodies[0]
    cf_payload = json.loads(cf_raw_bodies[0])
    assert cf_payload["predictions"][0]["quant_baseline_5d_price"] is None
    assert cf_payload["predictions"][0]["llm_augmentation_delta"] is None
    assert cf_payload["predictions"][1]["quant_baseline_5d_price"] == pytest.approx(2.40)
    assert cf_payload["predictions"][1]["llm_augmentation_delta"] == pytest.approx(0.0)

    # 3. scripts/backfill_turso_ledger.py
    import scripts.backfill_turso_ledger as backfill_mod

    csv_path = tmp_path / "backfill_ledger.csv"
    df_sync.to_csv(csv_path, index=False)

    bf_payloads = []

    def _fake_bf_urlopen(req, timeout=30.0):
        bf_payloads.append(json.loads(req.data.decode("utf-8")))
        return _DummyResponse()

    monkeypatch.setenv("TURSO_DATABASE_URL", "https://example.turso.io")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "test-token")
    monkeypatch.setattr(urllib.request, "urlopen", _fake_bf_urlopen)

    backfill_mod.backfill_to_turso(csv_path=str(csv_path), batch_size=10)
    # Last request is the multi-row batch insert (first request is schema init)
    pred_stmt_args = bf_payloads[-1]["requests"][0]["stmt"]["args"]
    # 25 columns per row: row 0 at offset 0 (indices 18, 19), row 1 at offset 25 (indices 43, 44)
    assert pred_stmt_args[18] == {"type": "null"}
    assert pred_stmt_args[19] == {"type": "null"}
    assert pred_stmt_args[25 + 18] == {"type": "float", "value": 2.4}
    assert pred_stmt_args[25 + 19] == {"type": "float", "value": 0.0}


def test_national_pipeline_missing_quant_preserves_forecast_without_fabricating_quant(
    monkeypatch,
):
    """
    src/locations/national/main.py must not copy live_pred into quant_baseline_5d_price
    when live_pred_quant_price is missing, while keeping published live_pred identical
    (including live skill guardrail persistence blending).
    """
    import src.locations.national.main as nat_main

    dates = pd.bdate_range("2026-10-01", periods=10)
    market_df = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": np.full(10, 2.50),
    })
    test_df = market_df.iloc[-3:].copy()
    x_test = pd.DataFrame({
        "f0": [1.0, 1.0, 1.0],
        "event_overall_price_pressure": [0.1, 0.2, 0.3],
        "event_supply_disruption": [0.0, 0.1, 0.2],
    })

    class _StubModel:
        def __init__(self, val: float):
            self._val = val

        def predict(self, _x):
            return np.array([self._val])

    def _run_with_quant(include_quant: bool):
        h_res = {
            "model_hybrid": _StubModel(2.70),
            "splits": {
                "test_df": test_df,
                "X_test_hybrid": x_test,
                "X_live_hybrid": x_test.iloc[-1:],
                "live_current_price": 2.50,
            },
            "predictions_hybrid": np.array([2.60, 2.61, 2.62]),
            "predictions_quant": np.array([2.55, 2.56, 2.57]),
            "live_pred_price": 2.70,
            "metrics_quant": {"MAE": 0.05, "RMSE": 0.06, "MAPE (%)": 2.0, "Directional Accuracy (%)": 60.0},
            "metrics_hybrid": {"MAE": 0.06, "RMSE": 0.07, "MAPE (%)": 2.4, "Directional Accuracy (%)": 55.0},
            "mae_improvement_pct": -20.0,
            "rmse_improvement_pct": -16.7,
        }
        if include_quant:
            h_res["live_pred_quant_price"] = 2.70

        logged_dfs = []
        sample_events = pd.DataFrame([{
            "date": pd.Timestamp("2026-10-05"),
            "headline": "Routine market update",
            "geopolitical_risk": 0.0,
            "supply_disruption": 0.0,
            "opec_action": 0.0,
            "overall_price_pressure": 0.0,
        }])

        monkeypatch.setattr(nat_main, "fetch_market_data", lambda **_k: market_df)
        monkeypatch.setattr(nat_main, "get_historical_event_dataset", lambda: sample_events)
        monkeypatch.setattr(nat_main, "process_event_dataset", lambda df, **_k: df)
        monkeypatch.setattr(nat_main, "train_multi_horizon_models", lambda *_a, **_k: {5: h_res})
        monkeypatch.setattr(
            nat_main,
            "extract_event_features_llm",
            lambda *_a, **_k: {
                "supply_disruption": 0.0,
                "overall_price_pressure": 0.0,
                "geopolitical_risk": 0.0,
                "opec_action": 0.0,
            },
        )
        monkeypatch.setattr(nat_main, "log_predictions", lambda df_in, **_k: (logged_dfs.append(df_in.copy()), len(df_in))[1])
        monkeypatch.setattr(nat_main, "backfill_actual_prices_and_evaluate", lambda **_k: pd.DataFrame())
        monkeypatch.setattr(nat_main, "generate_performance_report", lambda: pd.DataFrame())
        monkeypatch.setattr("os.path.exists", lambda p: True if "prediction_history.csv" in str(p) else False)
        monkeypatch.setattr(
            "src.prediction_logger.read_prediction_history",
            lambda *_a, **_k: pd.DataFrame({
                "region": ["National"] * 35,
                "model_version": [nat_main.resolve_model_tag("National", model_type="Ridge")] * 35,
                "forecast_horizon_days": [5] * 35,
            }),
        )
        # Degraded scoreboard triggers Stage 2 persistence blending (alpha=0.5 -> 2.60)
        monkeypatch.setattr(
            "src.prediction_logger.compute_rolling_scoreboard_metrics",
            lambda **_k: {
                "total_evaluations": 20,
                "quant_compared_evaluations": 0,
                "mae_dollars": 0.15,
                "naive_persistence_mae": 0.10,
                "quant_baseline_mae": None,
                "quant_baseline_mae_exact": None,
                "llm_vs_quant_win_rate_pct": None,
                "llm_active_win_rate_pct": None,
                "llm_mae_uplift_pct": None,
                "model_uplift_mae_pct": -50.0,
            },
        )

        nat_main.run_national_pipeline(use_llm_api=False, model_type="ridge")
        return h_res, logged_dfs[0]

    h_missing, df_missing = _run_with_quant(include_quant=False)
    h_tie, df_tie = _run_with_quant(include_quant=True)

    # Published live forecast is identical (guardrail blended 2.70 -> 2.60 toward base 2.50)
    assert float(df_missing.iloc[0]["predicted_5d_price"]) == pytest.approx(
        float(df_tie.iloc[0]["predicted_5d_price"]), abs=1e-6
    )
    assert float(df_missing.iloc[0]["predicted_5d_price"]) == pytest.approx(2.60, abs=1e-4)

    # Missing quant stays NaN and is NOT written into h_res; genuine tie quant IS preserved
    assert pd.isna(df_missing.iloc[0]["quant_baseline_5d_price"])
    assert "live_pred_quant_price" not in h_missing
    assert float(df_tie.iloc[0]["quant_baseline_5d_price"]) == pytest.approx(2.60, abs=1e-4)


def test_dynamic_region_runner_does_not_invent_quant_from_national_base(monkeypatch):
    """
    src/dynamic_region.py must leave quant_baseline_5d_price and llm_augmentation_delta
    as NaN when nat_res omits quant_baseline_price, instead of substituting national base.
    """
    import src.dynamic_region as dyn_mod

    captured_log_dfs = []

    monkeypatch.setattr(
        dyn_mod,
        "run_national_pipeline",
        lambda **_k: {
            "predicted_5d_price": 2.60,
            "live_base_price": 2.50,
            "llm_price_pressure": 0.25,
            "llm_supply_disruption": 0.10,
            # No quant_baseline_price key
        },
    )
    monkeypatch.setattr(
        dyn_mod,
        "compute_rolling_scoreboard_metrics",
        lambda **_k: {"total_evaluations": 0, "model_uplift_mae_pct": 0.0},
    )
    monkeypatch.setattr(dyn_mod, "compute_regional_residual_std", lambda *_a, **_k: 0.05)
    monkeypatch.setattr(
        dyn_mod,
        "log_predictions",
        lambda df_in, **_k: (captured_log_dfs.append(df_in.copy()), len(df_in))[1],
    )

    runner = dyn_mod.DynamicRegionRunner({
        "region_id": "test_custom",
        "display_name": "Test Custom",
        "logger_region_key": "Test_Custom",
        "base_price_anchor": 3.50,
    })
    res = runner.run_pipeline(live_pump_price=3.50, use_llm_api=False)
    assert res["predicted_5d_price"] > 0
    assert len(captured_log_dfs) == 1
    row = captured_log_dfs[0].iloc[0]
    assert pd.isna(row["quant_baseline_5d_price"])
    assert pd.isna(row["llm_augmentation_delta"])


def test_audit_issue_900_replay_preserves_missing_quant_and_keeps_remediated_forecast():
    """
    scripts/audit_issue_900_regional_remediation._replay_causal_remediation must keep
    missing quant_baseline_5d_price as NaN instead of copying prod_p into remediated_q
    or closed-loop working_df, while leaving remediated_h unchanged.
    """
    from scripts.audit_issue_900_regional_remediation import _replay_causal_remediation

    full_reg = pd.DataFrame([
        {
            "forecast_id": "r0",
            "log_timestamp": "2026-11-18 04:00:00",
            "forecast_target_date": "2026-11-23",
            "forecast_horizon_days": 5,
            "region": "Tulsa_OK",
            "current_base_price": 3.00,
            "predicted_5d_price": 3.15,
            "quant_baseline_5d_price": np.nan,
            "actual_5d_price": 3.02,
            "error_dollars": 0.13,
            "directional_hit": 1.0,
            "is_retroactive_backtest": False,
        },
        {
            "forecast_id": "r1",
            "log_timestamp": "2026-11-25 04:00:00",
            "forecast_target_date": "2026-11-30",
            "forecast_horizon_days": 5,
            "region": "Tulsa_OK",
            "current_base_price": 3.02,
            "predicted_5d_price": 3.18,
            "quant_baseline_5d_price": 3.12,
            "actual_5d_price": 3.05,
            "error_dollars": 0.13,
            "directional_hit": 1.0,
            "is_retroactive_backtest": False,
        },
    ])
    matched = full_reg.copy()
    matched["origin_date"] = ["2026-11-18", "2026-11-25"]
    matched["add_pred"] = [3.05, 3.07]
    matched["ledger_idx"] = matched.index.to_numpy()

    rem_h, rem_q = _replay_causal_remediation(
        matched, full_reg, "Tulsa_OK", closed_loop_feedback=True
    )
    assert np.isfinite(rem_h[0]) and np.isfinite(rem_h[1])
    assert pd.isna(rem_q[0])
    assert np.isfinite(rem_q[1])
    assert rem_q[1] == pytest.approx(3.12, abs=1e-4)


def test_zero_paired_quant_rows_aggregates_api_weekly_report_and_learning_tracker(
    tmp_path, monkeypatch
):
    """
    With zero paired quant rows (all quant_baseline_5d_price missing):
    - Scoreboard, regional/horizon breakdowns, and MLOps summary return None for quant
      comparison fields and quant_compared_evaluations == 0, while overall forecast and
      naive persistence metrics stay computed and unchanged.
    - GET /api/v1/forecast/scoreboard returns JSON null and 0 paired counts cleanly.
    - Weekly report renders N/A with (0 paired).
    - Learning tracker returns None (not 50.0%) and renders N/A with (0 paired) in MD/HTML.
    - apply_live_skill_guardrail works with None fields without errors.
    """
    dates = pd.date_range("2026-11-01", periods=15, freq="D")
    rows = []
    for i, d in enumerate(dates):
        rows.append({
            "forecast_id": f"zq_{i}",
            "log_timestamp": f"{(d - pd.Timedelta(days=5)).strftime('%Y-%m-%d')} 04:00:00",
            "forecast_target_date": d.strftime("%Y-%m-%d"),
            "forecast_horizon_days": 5,
            "region": "Tulsa_OK",
            "model_version": "v1.6-Ipatieff-TulsaOK-Ridge",
            "run_type": "LIVE_PROSPECTIVE",
            "current_base_price": 3.00,
            "predicted_5d_price": 3.06,
            "quant_baseline_5d_price": np.nan,
            "llm_augmentation_delta": np.nan,
            "actual_5d_price": 3.10,
            "error_dollars": 0.04,
            "directional_hit": 1.0,
            "within_95ci_hit": 1.0,
            "llm_price_pressure": 0.2,
            "llm_supply_disruption": 0.1,
            "data_source_provenance": "eia_retail_feed:Tulsa_OK",
            "is_retroactive_backtest": False,
        })
    df = pd.DataFrame(rows)

    # 1. Rolling scoreboard
    sb = compute_rolling_scoreboard_metrics(
        window_days=30, region="Tulsa_OK", include_retroactive=False, df=df, as_of_date="2026-11-20"
    )
    assert sb["total_evaluations"] == 15
    assert sb["quant_compared_evaluations"] == 0
    assert sb["llm_active_evaluations"] == 0
    assert sb["llm_tie_evaluations"] == 0
    assert sb["mae_dollars"] == pytest.approx(0.04, abs=1e-4)
    assert sb["naive_persistence_mae"] == pytest.approx(0.10, abs=1e-4)
    assert sb["model_uplift_mae_pct"] == pytest.approx(60.0, abs=1e-2)
    assert sb["model_vs_persistence_win_rate_pct"] == pytest.approx(100.0, abs=1e-2)
    assert sb["quant_baseline_mae"] is None
    assert sb["quant_baseline_mae_exact"] is None
    assert sb["quant_compared_hybrid_mae"] is None
    assert sb["quant_compared_hybrid_mae_exact"] is None
    assert sb["llm_mae_uplift_pct"] is None
    assert sb["llm_vs_quant_win_rate_pct"] is None
    assert sb["llm_active_win_rate_pct"] is None

    # 2. Regional & horizon breakdowns
    reg_bd = compute_regional_scoreboard_breakdown(
        window_days=30, include_retroactive=False, df=df, as_of_date="2026-11-20"
    )
    assert len(reg_bd) == 1
    assert reg_bd[0]["quant_compared_evaluations"] == 0
    assert reg_bd[0]["quant_baseline_mae"] is None
    assert reg_bd[0]["llm_mae_uplift_pct"] is None
    assert reg_bd[0]["llm_vs_quant_win_rate_pct"] is None
    assert reg_bd[0]["llm_active_win_rate_pct"] is None

    h_bd = compute_horizon_scoreboard_breakdown(
        window_days=30, region="Tulsa_OK", include_retroactive=False, df=df, as_of_date="2026-11-20"
    )
    assert len(h_bd) == 5
    for item in h_bd:
        assert item["quant_compared_evaluations"] == 0
        assert item["quant_baseline_mae"] is None
        assert item["llm_mae_uplift_pct"] is None
        assert item["llm_vs_quant_win_rate_pct"] is None
        assert item["llm_active_win_rate_pct"] is None

    # 3. MLOps observability summary (non-empty and empty)
    obs = compute_mlops_observability_summary(
        window_days=30, include_retroactive=False, df=df, as_of_date="2026-11-20"
    )
    assert obs["total_evaluations"] == 15
    assert obs["quant_compared_evaluations"] == 0
    assert obs["quant_baseline_mae"] is None
    assert obs["llm_augmentation_win_rate_pct"] is None
    assert obs["llm_active_win_rate_pct"] is None
    assert obs["llm_mae_uplift_pct"] is None
    assert obs["model_vs_persistence_win_rate_pct"] == pytest.approx(100.0, abs=1e-2)

    obs_empty = compute_mlops_observability_summary(
        window_days=30, include_retroactive=False, df=df.iloc[0:0], as_of_date="2026-11-20"
    )
    assert obs_empty["quant_compared_evaluations"] == 0
    assert obs_empty["quant_baseline_mae"] is None
    assert obs_empty["llm_augmentation_win_rate_pct"] is None
    assert obs_empty["llm_active_win_rate_pct"] is None
    assert obs_empty["llm_mae_uplift_pct"] is None

    # 4. Guardrail works cleanly with null quant fields
    gated_p, meta = apply_live_skill_guardrail(
        raw_hybrid_price=3.15,
        raw_quant_price=3.10,
        current_base_price=3.00,
        live_scoreboard=sb,
    )
    assert meta["live_event_weight"] == 1.0
    assert meta["persistence_blended"] is False
    assert gated_p == pytest.approx(3.15, abs=1e-4)

    # 5. Weekly report Markdown shows N/A and 0 paired without errors
    md = format_mlops_observability_markdown_section(
        df=df, window_days=30, as_of_date="2026-11-20"
    )
    assert "**`N/A`** (0 paired)" in md
    assert "**`N/A`** (0 active / 0 ties, 0 paired)" in md
    assert "ℹ️ No Paired Quant" in md
    assert "Model vs Naive Persistence Win Rate" in md
    assert "100.0%" in md

    # 6. Learning tracker returns None (not 50.0%) and renders N/A + (0 paired)
    curves = calculate_longitudinal_learning_curves(df=df, window_days=14, step_days=5)
    assert len(curves["dates"]) > 0
    assert all(v is None for v in curves["llm_win_rate_pct"])
    assert all(c == 0 for c in curves["quant_compared_evaluations"])

    windows = get_multi_window_performance_summary(df=df, as_of_date="2026-11-20")
    assert len(windows) > 0
    for w in windows:
        assert w["quant_compared_evaluations"] == 0
        assert w["llm_win_rate_pct"] is None

    journal_md = generate_learning_journal_markdown(output_path=str(tmp_path / "ML.md"), df=df)
    assert "`N/A` (0 paired)" in journal_md
    assert "`50.0%`" not in journal_md

    html_snip = generate_learning_telemetry_html_snippet(df=df)
    assert "N/A" in html_snip
    assert "(0 paired)" in html_snip
    assert "50.0%" not in html_snip

    # 7. FastAPI /api/v1/forecast/scoreboard returns JSON null and 0 paired counts
    from fastapi.testclient import TestClient
    import src.api_server as api_srv

    monkeypatch.setattr(pred_logger, "backfill_actual_prices_and_evaluate", lambda *_a, **_k: df.copy())
    monkeypatch.setenv("MIDGLEY_API_KEY", "test-key-884")
    client = TestClient(api_srv.app)
    resp = client.get(
        "/api/v1/forecast/scoreboard?locale=tulsa&window=30&horizon=5",
        headers={"X-API-Key": "test-key-884"},
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["summary"]["total_evaluations"] == 15
    assert payload["summary"]["quant_compared_evaluations"] == 0
    assert payload["summary"]["quant_baseline_mae"] is None
    assert payload["summary"]["llm_vs_quant_win_rate_pct"] is None
    assert payload["summary"]["llm_active_win_rate_pct"] is None
    assert payload["summary"]["llm_mae_uplift_pct"] is None
    assert payload["regional_breakdown"][0]["quant_baseline_mae"] is None
    assert payload["regional_breakdown"][0]["quant_compared_evaluations"] == 0
    assert payload["horizon_breakdown"][4]["quant_baseline_mae"] is None
    assert payload["horizon_breakdown"][4]["quant_compared_evaluations"] == 0


def test_partial_pair_genuine_tie_and_active_delta_accounting():
    """
    With mixed rows (missing quant, genuine quant == base == hybrid tie, active-delta win/loss):
    - Missing-quant rows count in total/persistence evaluation, excluded from paired quant attribution.
    - Genuine unchanged tie IS counted as a pair and tie.
    - Active-delta rows drive active win rate.
    - Paired counts appear in weekly report and learning tracker output.
    """
    rows = [
        # 2 missing-quant rows (hybrid err=0.01, base err=0.10)
        *[
            {
                "forecast_id": f"miss_{i}",
                "forecast_target_date": f"2026-11-{10 + i:02d}",
                "forecast_horizon_days": 5,
                "region": "National",
                "current_base_price": 2.40,
                "predicted_5d_price": 2.49,
                "quant_baseline_5d_price": np.nan,
                "actual_5d_price": 2.50,
                "error_dollars": 0.01,
                "directional_hit": 1.0,
                "within_95ci_hit": 1.0,
                "run_type": "LIVE_PROSPECTIVE",
                "is_retroactive_backtest": False,
            }
            for i in range(2)
        ],
        # 2 genuine ties where quant == base == hybrid (err=0.10 each)
        *[
            {
                "forecast_id": f"tie_{i}",
                "forecast_target_date": f"2026-11-{12 + i:02d}",
                "forecast_horizon_days": 5,
                "region": "National",
                "current_base_price": 2.40,
                "predicted_5d_price": 2.40,
                "quant_baseline_5d_price": 2.40,
                "actual_5d_price": 2.50,
                "error_dollars": 0.10,
                "directional_hit": 0.0,
                "within_95ci_hit": 1.0,
                "run_type": "LIVE_PROSPECTIVE",
                "is_retroactive_backtest": False,
            }
            for i in range(2)
        ],
        # 1 active win (hybrid err=0.02 < quant err=0.06)
        {
            "forecast_id": "act_win",
            "forecast_target_date": "2026-11-14",
            "forecast_horizon_days": 5,
            "region": "National",
            "current_base_price": 2.40,
            "predicted_5d_price": 2.48,
            "quant_baseline_5d_price": 2.44,
            "actual_5d_price": 2.50,
            "error_dollars": 0.02,
            "directional_hit": 1.0,
            "within_95ci_hit": 1.0,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        # 1 active loss (hybrid err=0.06 > quant err=0.02)
        {
            "forecast_id": "act_loss",
            "forecast_target_date": "2026-11-15",
            "forecast_horizon_days": 5,
            "region": "National",
            "current_base_price": 2.40,
            "predicted_5d_price": 2.56,
            "quant_baseline_5d_price": 2.48,
            "actual_5d_price": 2.50,
            "error_dollars": 0.06,
            "directional_hit": 1.0,
            "within_95ci_hit": 1.0,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
    ]
    df = pd.DataFrame(rows)
    sb = compute_rolling_scoreboard_metrics(
        window_days=30, include_retroactive=False, df=df, as_of_date="2026-11-20"
    )
    assert sb["total_evaluations"] == 6
    assert sb["quant_compared_evaluations"] == 4  # 2 ties + 2 active; 2 missing excluded
    assert sb["llm_tie_evaluations"] == 2
    assert sb["llm_active_evaluations"] == 2
    assert sb["naive_persistence_mae"] == pytest.approx(0.10, abs=1e-4)
    # Overall hybrid MAE across all 6 rows: (0.01+0.01+0.10+0.10+0.02+0.06)/6 = 0.05
    assert sb["mae_dollars"] == pytest.approx(0.05, abs=1e-4)
    # Paired quant MAE across 4 paired rows: (0.10+0.10+0.06+0.02)/4 = 0.07
    assert sb["quant_baseline_mae"] == pytest.approx(0.07, abs=1e-4)
    # Paired hybrid MAE across 4 paired rows: (0.10+0.10+0.02+0.06)/4 = 0.07
    assert sb["quant_compared_hybrid_mae"] == pytest.approx(0.07, abs=1e-4)
    assert sb["llm_mae_uplift_pct"] == pytest.approx(0.0, abs=1e-2)
    # Inclusive wins: 2 ties + 1 active win = 3/4 = 75%
    assert sb["llm_vs_quant_win_rate_pct"] == pytest.approx(75.0, abs=1e-2)
    # Active-only wins: 1/2 = 50%
    assert sb["llm_active_win_rate_pct"] == pytest.approx(50.0, abs=1e-2)

    md = format_mlops_observability_markdown_section(
        df=df, window_days=30, as_of_date="2026-11-20"
    )
    assert "(4 paired)" in md
    assert "2 active / 2 ties, 4 paired" in md

    windows = get_multi_window_performance_summary(df=df, as_of_date="2026-11-20")
    all_time = [w for w in windows if w["window_name"] == "All-Time Window"][0]
    assert all_time["evaluations"] == 6
    assert all_time["quant_compared_evaluations"] == 4
    assert all_time["llm_win_rate_pct"] == pytest.approx(75.0, abs=1e-2)


def test_weekly_report_does_not_borrow_quant_across_rows_but_keeps_base_price_enrichment(
    tmp_path, monkeypatch
):
    """
    load_prediction_records must stop borrowing quant_baseline_5d_price from another CSV row
    with the same (region, target_date, horizon) when forecast_ids differ, while still
    enriching current_base_price and preserving same-forecast_id merges.
    """
    csv_path = tmp_path / "prediction_history.csv"
    pd.DataFrame([
        {
            "forecast_id": "same_id_1",
            "region": "Tulsa_OK",
            "model_version": "v1.6-Ipatieff-TulsaOK-Ridge",
            "log_timestamp": "2026-11-10 04:00:00",
            "forecast_target_date": "2026-11-17",
            "forecast_horizon_days": 5,
            "current_base_price": 3.10,
            "predicted_5d_price": 3.20,
            "quant_baseline_5d_price": 3.14,
            "actual_5d_price": 3.15,
            "error_dollars": 0.05,
            "directional_hit": 1.0,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        {
            "forecast_id": "other_csv_issuance",
            "region": "Tulsa_OK",
            "model_version": "v1.5-Older-TulsaOK-Ridge",
            "log_timestamp": "2026-11-11 04:00:00",
            "forecast_target_date": "2026-11-18",
            "forecast_horizon_days": 5,
            "current_base_price": 3.12,
            "predicted_5d_price": 3.25,
            "quant_baseline_5d_price": 3.19,
            "actual_5d_price": 3.16,
            "error_dollars": 0.09,
            "directional_hit": 1.0,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
    ]).to_csv(csv_path, index=False)

    db_rows = [
        # Same forecast_id as CSV -> its own row's quant_baseline_5d_price (3.14) merges cleanly
        {
            "forecast_id": "same_id_1",
            "region": "Tulsa_OK",
            "model_version": "v1.6-Ipatieff-TulsaOK-Ridge",
            "log_timestamp": "2026-11-10",
            "forecast_target_date": "2026-11-17",
            "forecast_horizon_days": 5,
            "predicted_5d_price": 3.20,
            "prediction_lower_95ci": 3.00,
            "prediction_upper_95ci": 3.40,
            "llm_price_pressure": 0.1,
            "llm_supply_disruption": 0.0,
            "point_in_time_features": json.dumps({}),
            "run_type": "LIVE_PROSPECTIVE",
            "actual_5d_price": 3.15,
            "error_dollars": 0.05,
            "directional_hit": 1.0,
            "within_95ci_hit": 1.0,
        },
        # Different forecast_id on same (region, target_date, horizon) ->
        # current_base_price (3.12) IS enriched, quant_baseline_5d_price MUST NOT be borrowed
        {
            "forecast_id": "db_distinct_issuance",
            "region": "Tulsa_OK",
            "model_version": "v1.6-Ipatieff-TulsaOK-Ridge",
            "log_timestamp": "2026-11-11",
            "forecast_target_date": "2026-11-18",
            "forecast_horizon_days": 5,
            "predicted_5d_price": 3.22,
            "prediction_lower_95ci": 3.02,
            "prediction_upper_95ci": 3.42,
            "llm_price_pressure": 0.2,
            "llm_supply_disruption": 0.0,
            "point_in_time_features": json.dumps({}),
            "run_type": "LIVE_PROSPECTIVE",
            "actual_5d_price": 3.16,
            "error_dollars": 0.06,
            "directional_hit": 1.0,
            "within_95ci_hit": 1.0,
        },
    ]

    class _FakeDB:
        def execute(self, _sql):
            return db_rows

    import src.db.client as db_client

    monkeypatch.setattr(db_client, "get_db", lambda: _FakeDB())

    loaded = load_prediction_records(str(csv_path), as_of_date="2026-11-29")
    same_row = loaded[loaded["forecast_id"] == "same_id_1"].iloc[0]
    diff_row = loaded[loaded["forecast_id"] == "db_distinct_issuance"].iloc[0]

    assert float(same_row["current_base_price"]) == pytest.approx(3.10, abs=1e-4)
    assert float(same_row["quant_baseline_5d_price"]) == pytest.approx(3.14, abs=1e-4)

    assert float(diff_row["current_base_price"]) == pytest.approx(3.12, abs=1e-4)
    assert pd.isna(diff_row["quant_baseline_5d_price"])
