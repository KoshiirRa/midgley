"""
Regression tests for Issue #785:
- Offline PADD-fallback contamination detection for San_Juan_PR and single-region isolated-basis
  slices when lookup_cache TTLs expire (eia_feed=None), while preserving genuine local vintages.
- Scoreboard & evaluation window filtering (filter_evaluated_history_by_window,
  compute_rolling_scoreboard_metrics, compute_regional_scoreboard_breakdown) excluding
  PADD-contaminated isolated-basis actuals and implausible actual prices.
- Regional metadata alias resolution (bay_area -> bayarea_ca) and runner.py dual-anchor
  live_bayarea_price routing, state-suffixed column resolution, and single-pass retail history
  reuse across 1D-5D horizons.
"""

import os
import sys
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.eia_retail_feed import ISOLATED_BASIS_REGIONS, NON_EIA_WEEKLY_SURVEY_SERIES
from src.prediction_logger import (
    _detect_isolated_basis_padd_contamination_mask,
    cleanse_prediction_history,
    compute_regional_scoreboard_breakdown,
    compute_rolling_scoreboard_metrics,
    filter_evaluated_history_by_window,
)
from src.regional_metadata import get_regional_metadata
from src.locations.runner import REGION_MODULE_MAP, run_regional_pipeline


def test_offline_padd_contamination_detects_san_juan_and_single_isolated_region_when_cache_empty():
    """
    When lookup_cache has no eia_retail_series_* entries (expired 24h TTL) and eia_feed=None,
    legacy eia_retail_feed:<region> actuals on San_Juan_PR and single-region isolated-basis slices
    must still be flagged as PADD-contaminated.
    """
    assert {"DACO_RETAIL_PR", "GEO_RETAIL_GUAM", "GASREGWAZ", "GASREGWAK", "GASREGWHI"}.issubset(
        NON_EIA_WEEKLY_SURVEY_SERIES
    )

    single_pr = pd.DataFrame([
        {
            "forecast_id": "pr_padd3",
            "region": "San_Juan_PR",
            "forecast_target_date": "2026-11-24",
            "actual_5d_price": 3.125,
            "data_source_provenance": "eia_retail_feed:San_Juan_PR",
        }
    ])
    single_ak = pd.DataFrame([
        {
            "forecast_id": "ak_padd5",
            "region": "Anchorage_AK",
            "forecast_target_date": "2026-11-24",
            "actual_5d_price": 4.272,
            "data_source_provenance": "eia_retail_feed:Anchorage_AK",
        }
    ])

    with patch("src.lookup_cache.global_cache.get", return_value=None), \
         patch("src.eia_retail_feed.EIARetailFeed.load_eia_retail_vintages", return_value=[]):
        pr_mask = _detect_isolated_basis_padd_contamination_mask(single_pr, eia_feed=None)
        ak_mask = _detect_isolated_basis_padd_contamination_mask(single_ak, eia_feed=None)

    assert bool(pr_mask.iloc[0]) is True
    assert bool(ak_mask.iloc[0]) is True


def test_offline_padd_contamination_preserves_genuine_stored_vintage_and_local_provenance():
    """
    Verify offline detection preserves isolated-basis rows when either:
    1. A genuine local survey vintage exists in eia_retail_vintages.json, OR
    2. Provenance comes from a dedicated local survey feed (non-eia_retail_feed).
    """
    df = pd.DataFrame([
        {
            "forecast_id": "pr_vintage",
            "region": "San_Juan_PR",
            "forecast_target_date": "2026-11-24",
            "actual_5d_price": 3.550,
            "data_source_provenance": "eia_retail_feed:San_Juan_PR",
        },
        {
            "forecast_id": "pr_daco_direct",
            "region": "San_Juan_PR",
            "forecast_target_date": "2026-11-24",
            "actual_5d_price": 3.550,
            "data_source_provenance": "daco_pr_survey:San_Juan_PR",
        },
    ])

    fake_vintages = [
        {
            "series_id": "DACO_RETAIL_PR",
            "history": {"2026-11-24": 3.550},
        }
    ]
    with patch("src.lookup_cache.global_cache.get", return_value=None), \
         patch("src.eia_retail_feed.EIARetailFeed.load_eia_retail_vintages", return_value=fake_vintages):
        mask = _detect_isolated_basis_padd_contamination_mask(df, eia_feed=None)

    assert bool(mask.iloc[0]) is False
    assert bool(mask.iloc[1]) is False


def test_scoreboard_and_filter_exclude_padd_contaminated_and_implausible_actuals(tmp_path):
    """
    Verify filter_evaluated_history_by_window, compute_rolling_scoreboard_metrics, and
    compute_regional_scoreboard_breakdown exclude PADD-contaminated isolated-basis actuals
    (including San_Juan_PR) and implausible non-fuel actuals while preserving valid regions.
    """
    df = pd.DataFrame([
        {
            "forecast_id": "valid_oak",
            "region": "Oakland_CA",
            "log_timestamp": "2026-11-20 05:00:00",
            "forecast_target_date": "2026-11-25",
            "forecast_horizon_days": 5,
            "current_base_price": 5.50,
            "predicted_5d_price": 5.42,
            "quant_baseline_5d_price": 5.44,
            "actual_5d_price": 5.264,
            "error_dollars": 0.156,
            "directional_hit": 1.0,
            "within_95ci_hit": 1.0,
            "data_source_provenance": "eia_retail_feed:Oakland_CA",
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        {
            "forecast_id": "bad_pr_padd3",
            "region": "San_Juan_PR",
            "log_timestamp": "2026-11-20 05:00:00",
            "forecast_target_date": "2026-11-25",
            "forecast_horizon_days": 5,
            "current_base_price": 3.62,
            "predicted_5d_price": 3.60,
            "quant_baseline_5d_price": 3.60,
            "actual_5d_price": 3.125,
            "error_dollars": 0.475,
            "directional_hit": 0.0,
            "within_95ci_hit": 0.0,
            "data_source_provenance": "eia_retail_feed:San_Juan_PR",
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        {
            "forecast_id": "bad_ca_low",
            "region": "BayArea_CA",
            "log_timestamp": "2026-11-20 05:00:00",
            "forecast_target_date": "2026-11-25",
            "forecast_horizon_days": 5,
            "current_base_price": 5.60,
            "predicted_5d_price": 5.55,
            "quant_baseline_5d_price": 5.55,
            "actual_5d_price": 2.40,
            "error_dollars": 3.15,
            "directional_hit": 0.0,
            "within_95ci_hit": 0.0,
            "data_source_provenance": "eia_retail_feed:BayArea_CA",
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        {
            "forecast_id": "bad_nonfuel",
            "region": "Tulsa_OK",
            "log_timestamp": "2026-11-20 05:00:00",
            "forecast_target_date": "2026-11-25",
            "forecast_horizon_days": 5,
            "current_base_price": 3.05,
            "predicted_5d_price": 3.02,
            "quant_baseline_5d_price": 3.02,
            "actual_5d_price": 275549.0,
            "error_dollars": 275545.98,
            "directional_hit": 0.0,
            "within_95ci_hit": 0.0,
            "data_source_provenance": "eia_retail_feed:Tulsa_OK",
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
    ])

    with patch("src.lookup_cache.global_cache.get", return_value=None), \
         patch("src.eia_retail_feed.EIARetailFeed.load_eia_retail_vintages", return_value=[]):
        filtered = filter_evaluated_history_by_window(df, window_days=30, as_of_date="2026-12-01")
        overall = compute_rolling_scoreboard_metrics(window_days=30, df=df, as_of_date="2026-12-01")
        pr_metrics = compute_rolling_scoreboard_metrics(
            window_days=30, region="San_Juan_PR", df=df, as_of_date="2026-12-01"
        )
        breakdown = compute_regional_scoreboard_breakdown(window_days=30, df=df, as_of_date="2026-12-01")

        csv_path = tmp_path / "prediction_history.csv"
        df.to_csv(csv_path, index=False)
        cleansed = cleanse_prediction_history(str(csv_path))

    assert list(filtered["forecast_id"]) == ["valid_oak"]
    assert overall["total_evaluations"] == 1
    assert overall["mae_dollars"] == pytest.approx(0.156, abs=1e-4)
    assert pr_metrics["total_evaluations"] == 0
    assert [r["region"] for r in breakdown] == ["Oakland_CA"]
    assert set(r["region"] for r in breakdown).isdisjoint(ISOLATED_BASIS_REGIONS)
    assert cleansed == 3


def test_bay_area_metadata_alias_and_runner_default_keys():
    """Verify bay_area metadata alias resolves without fallback and oakland defaults to Oakland_CA."""
    meta = get_regional_metadata("bay_area")
    assert meta.get("logger_region_key") == "BayArea_CA"
    assert REGION_MODULE_MAP["oakland"][3] == "Oakland_CA"
    assert REGION_MODULE_MAP["oakland_ca"][3] == "Oakland_CA"


def _make_fake_market_and_multi_horizon(dates, rbob, extra_cols):
    market_df = pd.DataFrame({"date": dates, "gasoline_rbob": rbob, **extra_cols})
    test_df = market_df.tail(10).reset_index(drop=True)
    dummy_model = MagicMock()
    dummy_model.predict.return_value = np.array([float(rbob[-1]) + 0.02])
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
            "predictions_hybrid": pd.Series(test_df["gasoline_rbob"].values + 0.01 * h),
            "predictions_quant": pd.Series(test_df["gasoline_rbob"].values + 0.008 * h),
            "live_pred_price": float(rbob[-1]) + 0.01 * h,
            "live_pred_quant_price": float(rbob[-1]) + 0.008 * h,
        }
    return market_df, multi_h


def test_runner_bay_area_routes_live_bayarea_price_and_reuses_retail_history():
    """
    Verify run_regional_pipeline('bay_area'):
    1. Passes live_bayarea_price (not live_current_price) to fetch_oakland_market_data.
    2. Resolves bayarea_avg_retail_gasoline directly for ECM and all 5 horizons without
       calling get_regional_retail_history() repeatedly inside the horizon loop.
    3. Passes is_california=True to ECM forecast_horizon().
    """
    rng = np.random.default_rng(11)
    dates = pd.date_range("2026-01-05", periods=80, freq="B")
    rbob = 2.40 + np.cumsum(rng.normal(0, 0.02, len(dates)))
    bay_ret = 0.90 * rbob + 3.10 + 0.08 * np.sin(np.linspace(0, 6 * np.pi, len(dates)))
    oak_ret = 0.90 * rbob + 2.95 + 0.08 * np.sin(np.linspace(0, 6 * np.pi, len(dates)))
    market_df, multi_h = _make_fake_market_and_multi_horizon(
        dates,
        rbob,
        {"oakland_retail_gasoline": oak_ret, "bayarea_avg_retail_gasoline": bay_ret},
    )
    market_df.attrs["retail_history_provenance"] = {
        "bayarea_avg_retail_gasoline": {
            "region": "BayArea_CA",
            "retail_source": "explicit_test_observed",
            "is_proxy_or_fallback": False,
        }
    }

    captured_fetch_kwargs = {}

    def fake_fetch_oakland(
        start_date="2022-01-01",
        end_date=None,
        live_oakland_price=None,
        live_bayarea_price=None,
        live_current_price=None,
    ):
        captured_fetch_kwargs.update(
            {
                "live_oakland_price": live_oakland_price,
                "live_bayarea_price": live_bayarea_price,
                "live_current_price": live_current_price,
            }
        )
        return market_df

    captured_is_ca = []
    orig_forecast_horizon = None

    from src.asymmetric_ecm import AsymmetricECM

    orig_forecast_horizon = AsymmetricECM.forecast_horizon

    def spy_forecast_horizon(self, *args, **kwargs):
        captured_is_ca.append(kwargs.get("is_california"))
        return orig_forecast_horizon(self, *args, **kwargs)

    with patch("src.locations.oakland.regional.fetch_oakland_market_data", new=fake_fetch_oakland), \
         patch("src.locations.oakland.regional.get_oakland_regional_events", return_value=[]), \
         patch("src.locations.runner.train_multi_horizon_models", return_value=multi_h), \
         patch("src.locations.runner.backfill_new_region_history"), \
         patch("src.locations.runner.log_predictions"), \
         patch("src.locations.runner.backfill_actual_prices_and_evaluate"), \
         patch("src.prediction_logger.read_prediction_history", return_value=pd.DataFrame()), \
         patch("src.eia_retail_feed.get_regional_retail_history") as mock_get_hist, \
         patch.object(AsymmetricECM, "forecast_horizon", spy_forecast_horizon):
        res = run_regional_pipeline("bay_area", live_pump_price=5.65)

    assert res["region"] == "BayArea_CA"
    assert captured_fetch_kwargs["live_bayarea_price"] == pytest.approx(5.65)
    assert captured_fetch_kwargs["live_current_price"] is None
    assert mock_get_hist.call_count == 0
    assert captured_is_ca and all(flag is True for flag in captured_is_ca)


def test_runner_state_suffixed_alias_reuses_retail_column_without_horizon_loop_refetch():
    """
    Verify run_regional_pipeline('tulsa_ok') matches 'tulsa_retail_gasoline' from market_df
    once before the horizon loop and never re-fetches EIA retail history per horizon.
    """
    rng = np.random.default_rng(19)
    dates = pd.date_range("2026-01-05", periods=80, freq="B")
    rbob = 2.20 + np.cumsum(rng.normal(0, 0.02, len(dates)))
    tulsa_ret = 0.85 * rbob + 1.05 + 0.06 * np.sin(np.linspace(0, 6 * np.pi, len(dates)))
    market_df, multi_h = _make_fake_market_and_multi_horizon(
        dates,
        rbob,
        {"tulsa_retail_gasoline": tulsa_ret},
    )

    def fake_fetch_tulsa(start_date="2022-01-01", live_current_price=None):
        return market_df

    with patch("src.locations.tulsa.regional.fetch_tulsa_market_data", new=fake_fetch_tulsa), \
         patch("src.locations.tulsa.regional.get_tulsa_regional_events", return_value=[]), \
         patch("src.locations.runner.train_multi_horizon_models", return_value=multi_h), \
         patch("src.locations.runner.backfill_new_region_history"), \
         patch("src.locations.runner.log_predictions"), \
         patch("src.locations.runner.backfill_actual_prices_and_evaluate"), \
         patch("src.prediction_logger.read_prediction_history", return_value=pd.DataFrame()), \
         patch("src.eia_retail_feed.get_regional_retail_history") as mock_get_hist:
        res = run_regional_pipeline("tulsa_ok", live_pump_price=2.95)

    assert res["region"] == "Tulsa_OK"
    assert mock_get_hist.call_count == 0
