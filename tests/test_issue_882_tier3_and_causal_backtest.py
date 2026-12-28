"""
Regression tests for Issue #882:
1. Tier 3 calibration residual filter excludes pre-cutoff (before 2026-12-26) backtests
   and backtests with missing/unparseable log_timestamp, includes post-cutoff backtests,
   and leaves live rows unaffected.
2. When no eligible Tier 3 rows exist, sparse regions fall back unchanged to live-only
   compute_regional_residual_std ($0.0612/gal default under 3 rows, scaled by sqrt(h/5)).
3. Tiers 1 and 2, compute_adaptive_conformal_alpha, and compute_regional_residual_std
   still exclude all backtest rows (even post-cutoff ones).
4. End-to-end run_regional_pipeline causal-fit regression for both primary (Cincinnati_OH)
   and dual-anchor secondary (Cincinnati_KY): perturbing late test-period retail
   observations changes zero earlier backtest predictions while preserving full-history
   live inference.
"""

from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from src.eia_retail_feed import (
    attach_retail_history_column,
    compute_eia_weekly_publication_date,
    get_regional_retail_history,
)
from src.locations.runner import run_regional_pipeline
from src.prediction_logger import (
    TIER3_BACKTEST_MIN_LOG_TIMESTAMP,
    compute_adaptive_conformal_alpha,
    compute_regional_residual_std,
    get_regional_calibration_residuals,
    log_predictions,
)


@pytest.fixture(autouse=True)
def isolate_testing_env(monkeypatch):
    monkeypatch.setenv("TESTING", "1")


def test_tier3_backtest_cutoff_filter_and_live_preservation():
    """
    Tier 3 must:
      - Exclude backtests logged before 2026-12-26 (both is_retroactive_backtest=True and
        run_type containing BACKTEST).
      - Exclude backtests with missing or unparseable log_timestamp (or absent column).
      - Include post-cutoff backtests logged on/after 2026-12-26.
      - Leave live prospective rows unaffected regardless of log_timestamp.
    """
    assert TIER3_BACKTEST_MIN_LOG_TIMESTAMP == pd.Timestamp("2026-12-26", tz="UTC")

    rows = [
        # Pre-cutoff backtest via boolean flag (error = 0.71) -> EXCLUDED
        {
            "log_timestamp": "2026-12-25 23:59:59",
            "forecast_target_date": "2026-09-10",
            "forecast_horizon_days": 5,
            "region": "Sparse_Hub",
            "run_type": "LIVE_PROSPECTIVE",
            "actual_5d_price": 3.71,
            "predicted_5d_price": 3.00,
            "is_retroactive_backtest": True,
        },
        # Pre-cutoff backtest via run_type containing BACKTEST (error = 0.72) -> EXCLUDED
        {
            "log_timestamp": "2026-10-01 04:00:00",
            "forecast_target_date": "2026-09-11",
            "forecast_horizon_days": 5,
            "region": "Sparse_Hub",
            "run_type": "RETROACTIVE_BACKTEST",
            "actual_5d_price": 3.72,
            "predicted_5d_price": 3.00,
            "is_retroactive_backtest": False,
        },
        # Missing log_timestamp backtest (error = 0.73) -> EXCLUDED
        {
            "log_timestamp": None,
            "forecast_target_date": "2026-09-12",
            "forecast_horizon_days": 5,
            "region": "Sparse_Hub",
            "run_type": "RETROACTIVE_BACKTEST",
            "actual_5d_price": 3.73,
            "predicted_5d_price": 3.00,
            "is_retroactive_backtest": True,
        },
        # Unparseable log_timestamp backtest (error = 0.74) -> EXCLUDED
        {
            "log_timestamp": "not-a-timestamp",
            "forecast_target_date": "2026-09-13",
            "forecast_horizon_days": 5,
            "region": "Sparse_Hub",
            "run_type": "BACKTEST_V1",
            "actual_5d_price": 3.74,
            "predicted_5d_price": 3.00,
            "is_retroactive_backtest": False,
        },
        # Post-cutoff backtest at exact boundary (error = 0.11) -> INCLUDED
        {
            "log_timestamp": "2026-12-26 00:00:00",
            "forecast_target_date": "2026-10-01",
            "forecast_horizon_days": 5,
            "region": "Sparse_Hub",
            "run_type": "RETROACTIVE_BACKTEST",
            "actual_5d_price": 3.11,
            "predicted_5d_price": 3.00,
            "is_retroactive_backtest": True,
        },
        # Post-cutoff backtest with ISO UTC timestamp and run_type BACKTEST (error = 0.12) -> INCLUDED
        {
            "log_timestamp": "2026-12-27T05:30:00Z",
            "forecast_target_date": "2026-10-02",
            "forecast_horizon_days": 5,
            "region": "Sparse_Hub",
            "run_type": "CAUSAL_BACKTEST",
            "actual_5d_price": 3.12,
            "predicted_5d_price": 3.00,
            "is_retroactive_backtest": False,
        },
        # Older live row logged pre-cutoff (outside 60d window, error = 0.19) -> INCLUDED
        {
            "log_timestamp": "2026-08-15 04:00:00",
            "forecast_target_date": "2026-08-20",
            "forecast_horizon_days": 5,
            "region": "Sparse_Hub",
            "run_type": "LIVE_PROSPECTIVE",
            "actual_5d_price": 3.19,
            "predicted_5d_price": 3.00,
            "is_retroactive_backtest": False,
        },
        # Recent live row with missing log_timestamp (error = 0.23) -> INCLUDED
        {
            "log_timestamp": None,
            "forecast_target_date": "2026-12-20",
            "forecast_horizon_days": 5,
            "region": "Sparse_Hub",
            "run_type": "LIVE_PROSPECTIVE",
            "actual_5d_price": 3.23,
            "predicted_5d_price": 3.00,
            "is_retroactive_backtest": False,
        },
    ]
    df = pd.DataFrame(rows)

    resids = get_regional_calibration_residuals(
        region="Sparse_Hub",
        horizon_days=5,
        window_days=60,
        min_samples=10,
        as_of_date="2026-12-27",
        df=df,
    )
    rounded = sorted(round(float(x), 4) for x in resids)
    # None of the pre-cutoff / missing-ts / unparseable-ts backtest errors (0.71..0.74) may appear
    for bad in (0.71, 0.72, 0.73, 0.74):
        assert bad not in rounded, f"Pre-cutoff/invalid backtest residual {bad} leaked into Tier 3: {rounded}"
    # Post-cutoff backtests (0.11, 0.12) and both live rows (0.19, 0.23) must be present
    for expected in (0.11, 0.12, 0.19, 0.23):
        assert expected in rounded, f"Expected residual {expected} missing from Tier 3: {rounded}"

    # When log_timestamp column is completely absent, all backtest rows are treated as pre-cutoff
    # while live rows remain eligible.
    df_no_ts = df.drop(columns=["log_timestamp"])
    resids_no_ts = get_regional_calibration_residuals(
        region="Sparse_Hub",
        horizon_days=5,
        window_days=60,
        min_samples=10,
        as_of_date="2026-12-27",
        df=df_no_ts,
    )
    rounded_no_ts = sorted(round(float(x), 4) for x in resids_no_ts)
    for bt_val in (0.11, 0.12, 0.71, 0.72, 0.73, 0.74):
        assert bt_val not in rounded_no_ts
    assert 0.19 in rounded_no_ts
    assert 0.23 in rounded_no_ts


def test_tier3_empty_falls_back_to_regional_residual_std_default(tmp_path, monkeypatch):
    """
    With only pre-cutoff backtests and no eligible live rows, Tier 3 returns empty and
    log_predictions falls back unchanged to compute_regional_residual_std ($0.0612 default
    scaled by sqrt(h/5) under 3 live rows).
    """
    import src.prediction_logger as pl

    csv_path = str(tmp_path / "prediction_history.csv")
    monkeypatch.setattr(pl, "HISTORY_CSV_PATH", csv_path)

    seed_rows = []
    for i in range(15):
        seed_rows.append({
            "forecast_id": f"pre_bt_{i}",
            "issued_at_utc": f"2026-10-01T04:00:{i:02d}Z",
            "log_timestamp": f"2026-10-01 04:00:{i:02d}",
            "forecast_target_date": f"2026-09-{i + 1:02d}",
            "forecast_horizon_days": 5,
            "region": "Greenville_NC",
            "model_version": "v1.6-Ipatieff-GreenvilleNC-Ridge",
            "run_type": "RETROACTIVE_BACKTEST",
            "headline_trigger": "",
            "current_base_price": 3.00,
            "predicted_5d_price": 3.00,
            "predicted_direction": "FLAT",
            "actual_5d_price": 3.18,
            "actual_direction": "UP",
            "error_dollars": 0.18,
            "directional_hit": 0.0,
            "llm_price_pressure": 0.0,
            "llm_supply_disruption": 0.0,
            "quant_baseline_5d_price": 3.00,
            "llm_augmentation_delta": 0.0,
            "prediction_lower_95ci": 2.88,
            "prediction_upper_95ci": 3.12,
            "within_95ci_hit": 0.0,
            "data_source_provenance": "eia_retail_feed:Greenville_NC",
            "is_retroactive_backtest": True,
        })
    seed_df = pd.DataFrame(seed_rows)
    seed_df.to_csv(csv_path, index=False)

    resids = get_regional_calibration_residuals(
        region="Greenville_NC",
        horizon_days=5,
        window_days=60,
        min_samples=10,
        as_of_date="2026-12-27",
        df=seed_df,
    )
    assert len(resids) == 0

    # Fallback residual std is unchanged ($0.0612 for 5D, scaled by sqrt(1/5) for 1D)
    assert compute_regional_residual_std(region="Greenville_NC", window_days=30, horizon_days=5, df=seed_df) == pytest.approx(0.0612, abs=1e-4)
    expected_1d_std = round(0.0612 * np.sqrt(1.0 / 5.0), 4)
    assert compute_regional_residual_std(region="Greenville_NC", window_days=30, horizon_days=1, df=seed_df) == pytest.approx(expected_1d_std, abs=1e-4)

    # End-to-end log_predictions uses 1.96 * 0.0612 fallback band for 5D
    new_pred = pd.DataFrame([{
        "date": "2026-12-27",
        "current_price": 3.10,
        "predicted_5d_price": 3.12,
        "quant_baseline_5d_price": 3.11,
        "forecast_horizon_days": 5,
        "is_retroactive_backtest": False,
    }])
    n_logged = log_predictions(
        new_pred,
        region="Greenville_NC",
        model_version="v1.6-Ipatieff-GreenvilleNC-Ridge",
        run_type="LIVE_PROSPECTIVE",
        forecast_horizon_days=5,
        is_retroactive_backtest=False,
    )
    assert n_logged == 1
    out_df = pd.read_csv(csv_path)
    last_row = out_df.iloc[-1]
    assert float(last_row["prediction_lower_95ci"]) == pytest.approx(round(3.12 - 1.96 * 0.0612, 4), abs=1e-4)
    assert float(last_row["prediction_upper_95ci"]) == pytest.approx(round(3.12 + 1.96 * 0.0612, 4), abs=1e-4)


def test_tiers_1_2_adaptive_alpha_and_residual_std_exclude_all_backtests():
    """
    Tiers 1 and 2, compute_adaptive_conformal_alpha, and compute_regional_residual_std must
    still exclude all backtests—even post-cutoff ones logged after 2026-12-26.
    """
    post_bt_rows = [
        {
            "log_timestamp": "2026-12-27 04:00:00",
            "forecast_target_date": f"2026-12-{i + 1:02d}",
            "forecast_horizon_days": 5,
            "region": "Guard_Metro",
            "run_type": "RETROACTIVE_BACKTEST" if i % 2 == 0 else "LIVE_PROSPECTIVE",
            "actual_5d_price": 3.80,
            "predicted_5d_price": 3.00,
            "within_95ci_hit": 0.0,
            "is_retroactive_backtest": (i % 2 == 1),
        }
        for i in range(15)
    ]

    # 1. With 0 live rows + 15 post-cutoff backtests:
    #    - adaptive alpha ignores backtest misses -> stays at target_alpha (0.05)
    #    - compute_regional_residual_std ignores backtests -> stays at $0.0612 default
    df_bt_only = pd.DataFrame(post_bt_rows)
    assert compute_adaptive_conformal_alpha(
        region="Guard_Metro", target_alpha=0.05, gamma=0.02, as_of_date="2026-12-27", df=df_bt_only
    ) == pytest.approx(0.05, abs=1e-9)
    assert compute_regional_residual_std(
        region="Guard_Metro", window_days=30, horizon_days=5, as_of_date="2026-12-27", df=df_bt_only
    ) == pytest.approx(0.0612, abs=1e-4)

    # 2. Tier 2: 6 live rows across horizons (error = 0.05) + 15 post-cutoff backtests (error = 0.80)
    live_tier2 = [
        {
            "log_timestamp": "2026-12-20 04:00:00",
            "forecast_target_date": f"2026-12-{i + 10:02d}",
            "forecast_horizon_days": (i % 3) + 1,
            "region": "Guard_Metro",
            "run_type": "LIVE_PROSPECTIVE",
            "actual_5d_price": 3.05,
            "predicted_5d_price": 3.00,
            "within_95ci_hit": 1.0,
            "is_retroactive_backtest": False,
        }
        for i in range(6)
    ]
    df_tier2 = pd.DataFrame(post_bt_rows + live_tier2)
    res_t2 = get_regional_calibration_residuals(
        region="Guard_Metro", horizon_days=5, window_days=60, min_samples=10, as_of_date="2026-12-27", df=df_tier2
    )
    assert len(res_t2) == 6
    assert float(np.max(res_t2)) == pytest.approx(0.05, abs=1e-6)
    # Live-only residual std also excludes the 0.80 post-cutoff backtests
    assert compute_regional_residual_std(
        region="Guard_Metro", window_days=30, horizon_days=5, as_of_date="2026-12-27", df=df_tier2
    ) == pytest.approx(0.05, abs=1e-4)
    # Adaptive alpha sees only live hits (1.0), never backtest misses (0.0) -> alpha increases above 0.05
    assert compute_adaptive_conformal_alpha(
        region="Guard_Metro", target_alpha=0.05, gamma=0.02, as_of_date="2026-12-27", df=df_tier2
    ) > 0.05

    # 3. Tier 1: 10 live rows at h=5 (error = 0.04) + 15 post-cutoff backtests (error = 0.80)
    live_tier1 = [
        {
            "log_timestamp": "2026-12-20 04:00:00",
            "forecast_target_date": f"2026-12-{i + 10:02d}",
            "forecast_horizon_days": 5,
            "region": "Guard_Metro",
            "run_type": "LIVE_PROSPECTIVE",
            "actual_5d_price": 3.04,
            "predicted_5d_price": 3.00,
            "within_95ci_hit": 1.0,
            "is_retroactive_backtest": False,
        }
        for i in range(10)
    ]
    df_tier1 = pd.DataFrame(post_bt_rows + live_tier1)
    res_t1 = get_regional_calibration_residuals(
        region="Guard_Metro", horizon_days=5, window_days=60, min_samples=10, as_of_date="2026-12-27", df=df_tier1
    )
    assert len(res_t1) == 10
    assert float(np.max(res_t1)) == pytest.approx(0.04, abs=1e-6)


def test_run_regional_pipeline_causal_backtest_invariance_primary_and_secondary():
    """
    End-to-end regression through run_regional_pipeline("cincinnati", ...) covering both
    primary (Cincinnati_OH) and dual-anchor secondary (Cincinnati_KY):
      - Perturbing late test-period weekly EIA retail observations by +$0.55 (and shifting
        live pump prices) MUST NOT change any earlier backtest prediction for either region
        across horizons 1D-5D.
      - Both regions fit train-only ECMs for historical backfills (model_version contains ECM).
      - Full-history live inference still reflects the updated late retail/live state.
    """
    rng = np.random.default_rng(882)
    n_days = 160
    dates = pd.bdate_range("2025-01-06", periods=n_days)
    rbob = 2.35 + np.cumsum(rng.normal(0.0, 0.02, n_days))
    mon_dts = [d for d in dates if d.weekday() == 0]

    base_oh_eia = {
        d.strftime("%Y-%m-%d"): round(float(rbob[dates.get_loc(d)] + 0.92 + 0.03 * np.sin(i)), 4)
        for i, d in enumerate(mon_dts)
    }
    base_ky_eia = {
        d.strftime("%Y-%m-%d"): round(float(rbob[dates.get_loc(d)] + 0.78 + 0.03 * np.cos(i)), 4)
        for i, d in enumerate(mon_dts)
    }

    late_mon = mon_dts[-2]
    late_mon_key = late_mon.strftime("%Y-%m-%d")
    pert_oh_eia = dict(base_oh_eia)
    pert_ky_eia = dict(base_ky_eia)
    pert_oh_eia[late_mon_key] = round(pert_oh_eia[late_mon_key] + 0.55, 4)
    pert_ky_eia[late_mon_key] = round(pert_ky_eia[late_mon_key] + 0.55, 4)

    split_idx = 110
    n_test = n_days - split_idx

    def _run_pipeline_capture(oh_dict, ky_dict, live_oh, live_ky):
        mock_feed = MagicMock()

        def _fetch_series(sid):
            if sid == "GASREGWOH":
                return oh_dict
            if sid == "GASREGWMW":
                return ky_dict
            return {}

        mock_feed.fetch_series_history.side_effect = _fetch_series

        mkt = pd.DataFrame({"date": dates, "gasoline_rbob": rbob})
        oh_s = get_regional_retail_history("Cincinnati_OH", mkt["date"], live_price=live_oh, feed=mock_feed)
        ky_s = get_regional_retail_history("Cincinnati_KY", mkt["date"], live_price=live_ky, feed=mock_feed)
        attach_retail_history_column(mkt, "cincinnati_oh_retail_gasoline", oh_s)
        attach_retail_history_column(mkt, "cincinnati_ky_retail_gasoline", ky_s)

        test_df = mkt.iloc[split_idx:].reset_index(drop=True)
        rbob_t = test_df["gasoline_rbob"].to_numpy(dtype=float)

        def _make_h_res(h):
            raw_h = rbob_t + 0.015 * h
            raw_q = rbob_t + 0.010 * h
            return {
                "splits": {
                    "test_df": test_df,
                    "X_test_hybrid": pd.DataFrame({
                        "event_overall_price_pressure": np.zeros(n_test),
                        "event_supply_disruption": np.zeros(n_test),
                    }),
                    "X_test_quant": pd.DataFrame({"f": np.zeros(n_test)}),
                    "X_live_hybrid": pd.DataFrame({
                        "event_overall_price_pressure": [0.0],
                        "event_supply_disruption": [0.0],
                    }),
                    "X_live_quant": pd.DataFrame({"f": [0.0]}),
                    "live_current_price": float(rbob[-1]),
                },
                "predictions_hybrid": raw_h,
                "predictions_quant": raw_q,
                "y_test": rbob_t + 0.012 * h,
                "live_pred_price": float(rbob[-1] + 0.015 * h),
                "live_pred_quant_price": float(rbob[-1] + 0.010 * h),
                "model_hybrid": MagicMock(predict=MagicMock(return_value=np.array([float(rbob[-1] + 0.015 * h)]))),
                "model_quant": MagicMock(predict=MagicMock(return_value=np.array([float(rbob[-1] + 0.010 * h)]))),
            }

        backfills = {}
        live_logs = {}

        def _capture_backfill(**kwargs):
            key = (kwargs["region"], int(kwargs["forecast_horizon_days"]))
            backfills[key] = {
                "test_dates": pd.Series(kwargs["test_dates"]).reset_index(drop=True),
                "base_prices": pd.Series(kwargs["base_prices"]).to_numpy(dtype=float),
                "predicted_prices": pd.Series(kwargs["predicted_prices"]).to_numpy(dtype=float),
                "quant_baseline_prices": pd.Series(kwargs["quant_baseline_prices"]).to_numpy(dtype=float),
                "model_version": kwargs["model_version"],
            }

        def _capture_live(df_pred, **kwargs):
            key = (kwargs["region"], int(kwargs["forecast_horizon_days"]))
            live_logs[key] = float(df_pred["predicted_5d_price"].iloc[0])

        def _mock_live_price(region_key):
            if region_key == "Cincinnati_KY":
                return {"price": live_ky}
            return {"price": live_oh}

        with patch("src.locations.cincinnati.regional.fetch_cincinnati_market_data", return_value=mkt), \
             patch("src.locations.cincinnati.regional.get_cincinnati_regional_events", return_value=[]), \
             patch("src.locations.runner.fetch_live_metro_retail_price", side_effect=_mock_live_price), \
             patch("src.metro_nowcast.nowcast_metro_price", return_value={"filtered_nowcast": live_oh, "nowcast_std_err": 0.01}), \
             patch("src.locations.runner.train_multi_horizon_models", return_value={h: _make_h_res(h) for h in [1, 2, 3, 4, 5]}), \
             patch("src.locations.runner.get_known_future_tax_deltas", return_value=0.0), \
             patch("src.prediction_logger.read_prediction_history", return_value=pd.DataFrame()), \
             patch("src.locations.runner.backfill_new_region_history", side_effect=_capture_backfill), \
             patch("src.locations.runner.log_predictions", side_effect=_capture_live), \
             patch("src.locations.runner.backfill_actual_prices_and_evaluate"):
            run_regional_pipeline("cincinnati", live_pump_price=live_oh, use_llm_api=False)

        return backfills, live_logs

    bf_clean, live_clean = _run_pipeline_capture(base_oh_eia, base_ky_eia, live_oh=3.35, live_ky=3.20)
    bf_pert, live_pert = _run_pipeline_capture(pert_oh_eia, pert_ky_eia, live_oh=3.90, live_ky=3.75)

    late_pub = compute_eia_weekly_publication_date(late_mon)

    for region_key in ("Cincinnati_OH", "Cincinnati_KY"):
        for h in (1, 2, 3, 4, 5):
            clean = bf_clean[(region_key, h)]
            pert = bf_pert[(region_key, h)]

            # Verify ECM was actually fitted and active for both primary and secondary regions
            assert "ECM" in clean["model_version"], f"Expected ECM pipeline tag for {region_key} h={h}, got {clean['model_version']}"
            assert clean["model_version"] == pert["model_version"]

            prior_mask = (pd.to_datetime(clean["test_dates"]).dt.normalize() < late_pub).to_numpy(dtype=bool)
            assert int(prior_mask.sum()) >= 35
            assert np.isfinite(clean["predicted_prices"][prior_mask]).all()

            # Changing later test observations MUST NOT change earlier backtest predictions
            np.testing.assert_allclose(
                clean["predicted_prices"][prior_mask],
                pert["predicted_prices"][prior_mask],
                rtol=0.0,
                atol=0.0,
            )
            np.testing.assert_allclose(
                clean["quant_baseline_prices"][prior_mask],
                pert["quant_baseline_prices"][prior_mask],
                rtol=0.0,
                atol=0.0,
            )
            np.testing.assert_allclose(
                clean["base_prices"][prior_mask],
                pert["base_prices"][prior_mask],
                rtol=0.0,
                atol=0.0,
            )

            # Full-history live inference still reflects the updated late/live state
            assert live_pert[(region_key, h)] > live_clean[(region_key, h)] + 0.30
