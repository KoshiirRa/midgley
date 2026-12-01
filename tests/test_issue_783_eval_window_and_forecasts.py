"""
Regression Tests for Issue #783:
Resolve Inconsistent Evaluation Periods and Outdated Forecasts.

Verifies:
1. Standardized rolling evaluation window anchored to PIT `as_of_date` across regions/branches.
2. Honest separation of distinct calendar `evaluated_days` vs multi-horizon `total_evaluations`.
3. PIT maturity guard stripping premature future actuals (`forecast_target_date > as_of_date`).
4. Strict exclusion of retroactive backtests (even when zero prospective rows exist) and no silent
   all-time fallback when a region has no evaluations inside the standardized 30-day window.
5. Exclusion of retired/test/stale/PIT-inverted forecasts (`Greenville_NC`, `Test_Region`, etc.)
   and elimination of hardcoded fallback MAE literals in weekly review diagnostics.
"""

from __future__ import annotations

from unittest.mock import patch
import numpy as np
import pandas as pd
import pytest

from src.prediction_logger import (
    STANDARD_EVALUATION_WINDOW_DAYS,
    compute_regional_scoreboard_breakdown,
    compute_rolling_scoreboard_metrics,
    filter_evaluated_history_by_window,
)
from src.weekly_issue_reporter import (
    _sanitize_prediction_records,
    _select_active_latest_forecasts,
    generate_weekly_markdown_report,
)


def test_filter_evaluated_history_anchors_window_to_as_of_date_consistently():
    """
    When `as_of_date` is provided, the rolling window cutoff must anchor to `as_of_date`
    (not each region's own max target date) and exclude premature future actuals.
    """
    df = pd.DataFrame([
        # Region A: one stale row (>30d before as_of) and one fresh row inside [2026-11-01, 2026-12-01]
        {
            "region": "National",
            "forecast_target_date": "2026-10-15",
            "forecast_horizon_days": 5,
            "current_base_price": 2.40,
            "predicted_5d_price": 2.42,
            "actual_5d_price": 2.45,
            "error_dollars": 0.03,
            "directional_hit": 1.0,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        {
            "region": "National",
            "forecast_target_date": "2026-11-20",
            "forecast_horizon_days": 5,
            "current_base_price": 2.45,
            "predicted_5d_price": 2.47,
            "actual_5d_price": 2.46,
            "error_dollars": 0.01,
            "directional_hit": 1.0,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        # Region A premature future actual (PIT leak beyond as_of_date)
        {
            "region": "National",
            "forecast_target_date": "2026-12-05",
            "forecast_horizon_days": 5,
            "current_base_price": 2.45,
            "predicted_5d_price": 2.44,
            "actual_5d_price": 2.99,
            "error_dollars": 0.55,
            "directional_hit": 0.0,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        # Stale region whose latest evaluation stopped >30d ago
        {
            "region": "Tulsa_OK",
            "forecast_target_date": "2026-10-20",
            "forecast_horizon_days": 5,
            "current_base_price": 3.00,
            "predicted_5d_price": 3.05,
            "actual_5d_price": 3.02,
            "error_dollars": 0.03,
            "directional_hit": 1.0,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
    ])

    nat_win = filter_evaluated_history_by_window(
        df, window_days=STANDARD_EVALUATION_WINDOW_DAYS, region="National", as_of_date="2026-12-01"
    )
    assert len(nat_win) == 1
    assert nat_win.iloc[0]["forecast_target_date"] == "2026-11-20"

    tulsa_win = filter_evaluated_history_by_window(
        df, window_days=STANDARD_EVALUATION_WINDOW_DAYS, region="Tulsa_OK", as_of_date="2026-12-01"
    )
    assert tulsa_win.empty, "Stale region must not slide its 30-day evaluation window back into October"


def test_scoreboard_metrics_distinguishes_evaluated_days_from_multi_horizon_observations():
    """
    Multiple horizons (1D-5D) and intraday revisions targeting the same date must be counted
    as 1 distinct calendar `evaluated_days` while preserving `total_evaluations` for observations.
    """
    rows = []
    for target_day in ("2026-11-18", "2026-11-19", "2026-11-20"):
        for h in (1, 2, 3, 4, 5):
            rows.append({
                "region": "National",
                "forecast_target_date": target_day,
                "forecast_horizon_days": h,
                "current_base_price": 2.40,
                "predicted_5d_price": 2.44,
                "actual_5d_price": 2.46,
                "error_dollars": 0.02,
                "directional_hit": 1.0,
                "within_95ci_hit": 1.0,
                "run_type": "LIVE_PROSPECTIVE",
                "is_retroactive_backtest": False,
            })
        # Intraday revision on the same calendar target_day
        rows.append({
            "region": "National",
            "forecast_target_date": target_day,
            "forecast_horizon_days": 5,
            "current_base_price": 2.40,
            "predicted_5d_price": 2.45,
            "actual_5d_price": 2.46,
            "error_dollars": 0.01,
            "directional_hit": 1.0,
            "within_95ci_hit": 1.0,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        })

    # Include a Test_Region fixture to ensure regional breakdown excludes test artifacts
    rows.append({
        "region": "Test_Region",
        "forecast_target_date": "2026-11-20",
        "forecast_horizon_days": 5,
        "current_base_price": 3.00,
        "predicted_5d_price": 3.10,
        "actual_5d_price": 3.05,
        "error_dollars": 0.05,
        "directional_hit": 1.0,
        "within_95ci_hit": 1.0,
        "run_type": "LIVE_PROSPECTIVE",
        "is_retroactive_backtest": False,
    })

    df = pd.DataFrame(rows)
    metrics = compute_rolling_scoreboard_metrics(
        window_days=30, region="National", include_retroactive=False, df=df, as_of_date="2026-12-01"
    )
    assert metrics["evaluated_days"] == 3
    assert metrics["total_evaluations"] == 18
    assert metrics["window_start_date"] == "2026-11-01"
    assert metrics["window_end_date"] == "2026-12-01"

    breakdown = compute_regional_scoreboard_breakdown(
        window_days=30, include_retroactive=False, df=df, as_of_date="2026-12-01"
    )
    assert [item["region"] for item in breakdown] == ["National"]
    assert breakdown[0]["evaluated_days"] == 3
    assert breakdown[0]["evaluations"] == 18


def test_sanitize_prediction_records_strips_premature_future_actuals():
    """Verify `_sanitize_prediction_records` enforces PIT maturity when `as_of_date` is supplied."""
    df = pd.DataFrame([
        {
            "forecast_id": "matured_ok",
            "region": "National",
            "forecast_target_date": "2026-11-25",
            "predicted_5d_price": 2.45,
            "actual_5d_price": 2.48,
            "error_dollars": 0.03,
            "directional_hit": 1.0,
            "within_95ci_hit": 1.0,
        },
        {
            "forecast_id": "future_leak",
            "region": "National",
            "forecast_target_date": "2026-12-05",
            "predicted_5d_price": 2.45,
            "actual_5d_price": 2.75,
            "error_dollars": 0.30,
            "directional_hit": 0.0,
            "within_95ci_hit": 0.0,
        },
    ])

    cleaned = _sanitize_prediction_records(df, as_of_date="2026-12-01").set_index("forecast_id")
    assert float(cleaned.loc["matured_ok", "actual_5d_price"]) == pytest.approx(2.48, abs=1e-6)
    assert float(cleaned.loc["matured_ok", "error_dollars"]) == pytest.approx(0.03, abs=1e-6)
    assert pd.isna(cleaned.loc["future_leak", "actual_5d_price"])
    assert pd.isna(cleaned.loc["future_leak", "error_dollars"])
    assert pd.isna(cleaned.loc["future_leak", "directional_hit"])
    assert pd.isna(cleaned.loc["future_leak", "within_95ci_hit"])


def test_select_active_latest_forecasts_strictly_excludes_backtests_and_inverted_pit_dates():
    """
    Active forecast selection must:
    1. Return empty when ONLY retroactive backtests exist (no fallback to backtests).
    2. Reject rows whose target_date precedes log_timestamp or whose log_timestamp is in the future.
    3. Reject retired Greenville_NC, Test_Region, and stale targets.
    """
    backtests_only = pd.DataFrame([
        {
            "region": "National",
            "log_timestamp": "2026-11-29 05:00:00",
            "forecast_target_date": "2026-12-07",
            "forecast_horizon_days": 5,
            "current_base_price": 2.45,
            "predicted_5d_price": 2.50,
            "run_type": "RETROSPECTIVE_BACKTEST",
            "is_retroactive_backtest": True,
        }
    ])
    assert _select_active_latest_forecasts(backtests_only, today_str="2026-12-01").empty

    mixed = pd.DataFrame([
        # Inverted/corrupted PIT date: issued AFTER target_date
        {
            "region": "Chicago_IL",
            "log_timestamp": "2026-12-09 05:00:00",
            "forecast_target_date": "2026-12-07",
            "forecast_horizon_days": 5,
            "current_base_price": 3.70,
            "predicted_5d_price": 3.65,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        # Future-issued PIT anomaly: issued after today_str
        {
            "region": "Seattle_WA",
            "log_timestamp": "2026-12-03 05:00:00",
            "forecast_target_date": "2026-12-10",
            "forecast_horizon_days": 5,
            "current_base_price": 4.70,
            "predicted_5d_price": 4.72,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        # Retired Greenville_NC and Test_Region artifacts
        {
            "region": "Greenville_NC",
            "log_timestamp": "2026-10-16 00:31:00",
            "forecast_target_date": "2026-10-21",
            "forecast_horizon_days": 5,
            "current_base_price": 3.69,
            "predicted_5d_price": 3.64,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        {
            "region": "Test_Region",
            "log_timestamp": "2026-01-10 00:00:00",
            "forecast_target_date": "2026-01-15",
            "forecast_horizon_days": 5,
            "current_base_price": 2.50,
            "predicted_5d_price": 2.55,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        # Valid contemporary 5-day forecast
        {
            "region": "National",
            "log_timestamp": "2026-12-01 11:00:00",
            "forecast_target_date": "2026-12-07",
            "forecast_horizon_days": 5,
            "current_base_price": 2.434,
            "predicted_5d_price": 2.419,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
    ])
    active = _select_active_latest_forecasts(mixed, today_str="2026-12-01")
    assert list(active["region"]) == ["National"]
    assert active.iloc[0]["forecast_target_date"] == "2026-12-07"


def test_weekly_report_standardizes_window_eliminates_all_time_and_backtest_fallbacks():
    """
    End-to-end verification for Issue #783:
    - Report states exact standardized 30-day window (`2026-11-01` to `2026-12-01`).
    - National displays distinct calendar days + obs (`2d (10 obs)`), ignoring 200 backtests,
      older (>30d) prospective rows, and premature future actuals.
    - Region with only stale (>30d) evaluations does NOT fall back to all-time MAE.
    - Retired Greenville_NC (`2026-10-21`) and Test_Region (`2026-01-15`) are completely excluded.
    """
    rows = []
    # National: 2 valid days inside 30-day window x 5 horizons = 10 obs
    for d in ("2026-11-25", "2026-11-26"):
        for h in (1, 2, 3, 4, 5):
            rows.append({
                "forecast_id": f"nat_live_{d}_h{h}",
                "region": "National",
                "log_timestamp": "2026-11-20 04:00:00",
                "forecast_target_date": d,
                "forecast_horizon_days": h,
                "current_base_price": 2.40,
                "predicted_5d_price": 2.45,
                "actual_5d_price": 2.47,
                "error_dollars": 0.02,
                "directional_hit": 1.0,
                "within_95ci_hit": 1.0,
                "run_type": "LIVE_PROSPECTIVE",
                "is_retroactive_backtest": False,
            })
    # National: active prospective forecast
    rows.append({
        "forecast_id": "nat_active_5d",
        "region": "National",
        "log_timestamp": "2026-12-01 04:00:00",
        "forecast_target_date": "2026-12-07",
        "forecast_horizon_days": 5,
        "current_base_price": 2.434,
        "predicted_5d_price": 2.419,
        "actual_5d_price": np.nan,
        "error_dollars": np.nan,
        "directional_hit": np.nan,
        "within_95ci_hit": np.nan,
        "run_type": "LIVE_PROSPECTIVE",
        "is_retroactive_backtest": False,
    })
    # National: premature future actual (should be stripped by PIT guard)
    rows.append({
        "forecast_id": "nat_future_leak",
        "region": "National",
        "log_timestamp": "2026-12-01 04:00:00",
        "forecast_target_date": "2026-12-06",
        "forecast_horizon_days": 4,
        "current_base_price": 2.434,
        "predicted_5d_price": 2.420,
        "actual_5d_price": 3.900,
        "error_dollars": 1.480,
        "directional_hit": 0.0,
        "within_95ci_hit": 0.0,
        "run_type": "LIVE_PROSPECTIVE",
        "is_retroactive_backtest": False,
    })
    # National: 40 stale prospective rows from August (>30d before 2026-12-01)
    for i in range(40):
        rows.append({
            "forecast_id": f"nat_old_{i}",
            "region": "National",
            "log_timestamp": "2026-08-01 04:00:00",
            "forecast_target_date": f"2026-08-{(i % 28) + 1:02d}",
            "forecast_horizon_days": 5,
            "current_base_price": 2.50,
            "predicted_5d_price": 2.90,
            "actual_5d_price": 2.50,
            "error_dollars": 0.40,
            "directional_hit": 0.0,
            "within_95ci_hit": 0.0,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        })
    # National: 200 retroactive backtest rows
    for i in range(200):
        rows.append({
            "forecast_id": f"nat_bt_{i}",
            "region": "National",
            "log_timestamp": "2026-10-01 04:00:00",
            "forecast_target_date": f"2026-11-{(i % 20) + 1:02d}",
            "forecast_horizon_days": 5,
            "current_base_price": 2.50,
            "predicted_5d_price": 2.51,
            "actual_5d_price": 2.52,
            "error_dollars": 0.01,
            "directional_hit": 1.0,
            "within_95ci_hit": 1.0,
            "run_type": "RETROSPECTIVE_BACKTEST",
            "is_retroactive_backtest": True,
        })
    # Tulsa_OK: only stale evaluations from September (must NOT fall back to all-time MAE)
    rows.append({
        "forecast_id": "tulsa_stale",
        "region": "Tulsa_OK",
        "log_timestamp": "2026-09-10 04:00:00",
        "forecast_target_date": "2026-09-15",
        "forecast_horizon_days": 5,
        "current_base_price": 3.00,
        "predicted_5d_price": 3.45,
        "actual_5d_price": 3.00,
        "error_dollars": 0.45,
        "directional_hit": 0.0,
        "within_95ci_hit": 0.0,
        "run_type": "LIVE_PROSPECTIVE",
        "is_retroactive_backtest": False,
    })
    # Retired Greenville_NC & Test_Region
    rows.extend([
        {
            "forecast_id": "gnc_old",
            "region": "Greenville_NC",
            "log_timestamp": "2026-10-16 00:31:00",
            "forecast_target_date": "2026-10-21",
            "forecast_horizon_days": 5,
            "current_base_price": 3.691,
            "predicted_5d_price": 3.642,
            "actual_5d_price": 3.860,
            "error_dollars": 0.218,
            "directional_hit": 1.0,
            "within_95ci_hit": 1.0,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        {
            "forecast_id": "test_old",
            "region": "Test_Region",
            "log_timestamp": "2026-01-10 00:00:00",
            "forecast_target_date": "2026-01-15",
            "forecast_horizon_days": 5,
            "current_base_price": 2.50,
            "predicted_5d_price": 2.55,
            "actual_5d_price": 2.51,
            "error_dollars": 0.04,
            "directional_hit": 1.0,
            "within_95ci_hit": 1.0,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
    ])

    raw_df = pd.DataFrame(rows)

    with patch("src.weekly_issue_reporter.load_prediction_records", return_value=raw_df), \
         patch("src.weekly_issue_reporter.fetch_open_github_issues", return_value=[]), \
         patch("src.catalog_monitor.run_catalog_monitors", return_value={"catalogs_scanned": 6, "new_items_discovered": 0, "issues_created": []}), \
         patch("src.benchmark_updater.refresh_all_historical_benchmarks", return_value={"benchmarks_refreshed": 10}):
        report = generate_weekly_markdown_report(as_of_date="2026-12-01")

    assert "2026-11-01" in report and "2026-12-01" in report
    assert "2d (10 obs)" in report
    assert "`$0.0200/gal`" in report
    # Stale Tulsa_OK must NOT report September's $0.4500 MAE via all-time fallback
    assert "$0.4500/gal" not in report
    assert "Stale (No Evals in 30d Window)" in report
    # Retired and test regions must never appear anywhere in the report
    assert "Greenville_NC" not in report
    assert "2026-10-21" not in report
    assert "Test_Region" not in report
    assert "2026-01-15" not in report
    # Active forecast table has current National 2026-12-07 target
    active_section = report.split("## 🔮 Active 5-Day Out-of-Time Forecasts")[1].split("\n---\n")[0]
    assert "2026-12-07" in active_section


def test_weekly_report_backtest_only_ledger_never_leaks_backtests_or_hardcoded_mae():
    """
    When a ledger contains ONLY retroactive backtests, the weekly report must not silently
    promote them into the live scoreboard, active forecasts, or fabricate hardcoded MAE literals.
    """
    bt_only_df = pd.DataFrame([
        {
            "forecast_id": f"bt_{i}",
            "region": "National",
            "log_timestamp": "2026-11-20 04:00:00",
            "forecast_target_date": f"2026-11-{20 + (i % 5):02d}",
            "forecast_horizon_days": 5,
            "current_base_price": 2.40,
            "predicted_5d_price": 2.41,
            "actual_5d_price": 2.42,
            "error_dollars": 0.01,
            "directional_hit": 1.0,
            "within_95ci_hit": 1.0,
            "run_type": "RETROSPECTIVE_BACKTEST",
            "is_retroactive_backtest": True,
        }
        for i in range(15)
    ])

    sample_issues = [
        {
            "number": 900,
            "title": "Improve refinery outage decay modeling",
            "body": "Tune half-life parameters for regional outages.",
            "labels": ["modeling"],
            "created_at": "2026-11-25T00:00:00Z",
            "html_url": "https://github.com/KoshiirRa/midgley/issues/900",
        }
    ]

    with patch("src.weekly_issue_reporter.load_prediction_records", return_value=bt_only_df), \
         patch("src.weekly_issue_reporter.fetch_open_github_issues", return_value=sample_issues), \
         patch("src.catalog_monitor.run_catalog_monitors", return_value={"catalogs_scanned": 6, "new_items_discovered": 0, "issues_created": []}), \
         patch("src.benchmark_updater.refresh_all_historical_benchmarks", return_value={"benchmarks_refreshed": 10}):
        report = generate_weekly_markdown_report(as_of_date="2026-12-01")

    assert "0 / 0 (Pending)" in report
    assert "No active out-of-time forecasts available" in report
    assert "Pending mature 30-day prospective NYMEX RBOB" in report
    assert "0.1069" not in report
    assert "0.5611" not in report
