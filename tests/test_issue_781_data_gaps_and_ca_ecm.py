"""
Regression tests for Issue #781:
- Investigate Severe Model Performance and Data Gaps (Weekly Self-Review Action wr_20261129_02_a4ch).
- Verifies EIA retail feed rejects non-FRED territorial queries and corrupted non-fuel cache/FRED values.
- Verifies get_regional_retail_history skips stale/flat primary histories so AsymmetricECM fits cleanly.
- Verifies dual-anchor regional market fetchers (Oakland/BayArea, Cincinnati OH/KY) do not cross-contaminate
  secondary live prices with primary live_current_price, and runner fits dedicated secondary ECMs.
- Verifies cleanse_prediction_history and weekly_issue_reporter reset legacy PADD-contaminated actuals on
  isolated-basis regions, backfill missing error_dollars, exclude retired regions from degradation alerts,
  and report honest prospective Pending Horizon counts.
"""

import os
import sys
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.asymmetric_ecm import AsymmetricECM
from src.eia_retail_feed import (
    EIARetailFeed,
    ISOLATED_BASIS_REGIONS,
    NON_FRED_SERIES_IDS,
    _is_plausible_fuel_price,
    get_regional_retail_history,
)
from src.prediction_logger import (
    cleanse_prediction_history,
    _detect_isolated_basis_padd_contamination_mask,
)
from src.weekly_issue_reporter import (
    _sanitize_prediction_records,
    generate_weekly_markdown_report,
)


def test_eia_retail_feed_rejects_corrupted_non_fuel_cache_and_skips_fred_for_territorial_ids():
    """
    Regression test for Issue #781:
    - Custom territorial IDs (DACO_RETAIL_PR, GEO_RETAIL_GUAM) must never query FRED fredgraph.csv.
    - Corrupted cached payloads (e.g., 1947-2001 Census retail sales $275,549) must be rejected.
    """
    corrupted_cache = {
        "1947-01-01": 9583.0,
        "2001-04-01": 275549.0,
    }
    assert "DACO_RETAIL_PR" in NON_FRED_SERIES_IDS
    assert "GEO_RETAIL_GUAM" in NON_FRED_SERIES_IDS
    assert _is_plausible_fuel_price(275549.0) is False
    assert _is_plausible_fuel_price(0.10) is False
    assert _is_plausible_fuel_price(5.264) is True

    for sid in ("DACO_RETAIL_PR", "GEO_RETAIL_GUAM"):
        feed = EIARetailFeed()
        with patch.dict(os.environ, {"TESTING": "1", "TEST_EIA_FORCE": "1", "EIA_API_KEY": ""}), \
             patch("src.lookup_cache.global_cache.get", return_value=corrupted_cache), \
             patch("src.lookup_cache.global_cache.set"), \
             patch("urllib.request.urlopen") as mock_urlopen, \
             patch.object(feed, "load_eia_retail_vintages", return_value=[]):
            hist = feed.fetch_series_history(sid)
            assert hist == {}, f"Expected empty history for {sid} when cache is corrupted, got {hist}"
            mock_urlopen.assert_not_called()


def test_eia_retail_feed_rejects_implausible_fred_csv_response():
    """Verify FRED CSV responses containing non-fuel values (e.g., > $15/gal) are rejected entirely."""
    bogus_csv = b"observation_date,BOGUS\n1947-01-01,9583.0\n1947-02-01,9852.0\n"
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.read.return_value = bogus_csv
    mock_resp.__enter__.return_value = mock_resp

    feed = EIARetailFeed()
    with patch.dict(os.environ, {"TESTING": "1", "TEST_EIA_FORCE": "1", "EIA_API_KEY": ""}), \
         patch("src.lookup_cache.global_cache.get", return_value=None), \
         patch("src.lookup_cache.global_cache.set"), \
         patch("urllib.request.urlopen", return_value=mock_resp), \
         patch.object(feed, "load_eia_retail_vintages", return_value=[]):
        hist = feed.fetch_series_history("GASREGWAK")
        assert hist == {}


def test_get_regional_retail_history_skips_stale_zero_variance_primary_series():
    """
    Verify get_regional_retail_history skips a stale/historical-only primary series that would
    forward-fill to a flat constant across target dates and uses the secondary regional series.
    """
    mock_feed = MagicMock()
    mock_feed.fetch_series_history.side_effect = lambda sid: (
        {"1999-01-01": 1.45, "2001-04-01": 1.60}
        if sid == "GEO_RETAIL_GUAM"
        else {
            "2026-10-05": 4.20,
            "2026-10-12": 4.35,
            "2026-10-19": 4.28,
            "2026-10-26": 4.41,
        }
    )
    dates = pd.date_range("2026-10-05", "2026-10-26", freq="B")
    series = get_regional_retail_history("Guam_GU", dates, live_price=4.89, feed=mock_feed)
    assert len(series) == len(dates)
    assert float(series.var(ddof=0)) > 1e-4
    assert float(series.iloc[-1]) == pytest.approx(4.89, abs=1e-4)


def test_dual_anchor_fetchers_preserve_distinct_secondary_live_prices():
    """
    Verify fetch_oakland_market_data and fetch_cincinnati_market_data do not overwrite
    BayArea_CA / Cincinnati_KY live prices with the primary metro's live_current_price.
    """
    from src.locations.oakland.regional import fetch_oakland_market_data
    from src.locations.cincinnati.regional import fetch_cincinnati_market_data

    dates = pd.date_range("2026-06-01", "2026-10-01", freq="B")
    rng = np.random.default_rng(7)
    base_df = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": 2.40 + np.cumsum(rng.normal(0, 0.02, len(dates))),
        "wti_crude": 75.0 + np.cumsum(rng.normal(0, 0.5, len(dates))),
        "brent_crude": 79.0 + np.cumsum(rng.normal(0, 0.5, len(dates))),
    })

    price_map = {
        "Oakland_CA": {"price": 5.42},
        "BayArea_CA": {"price": 5.64},
        "Cincinnati_OH": {"price": 3.05},
        "Cincinnati_KY": {"price": 3.38},
    }

    with patch("src.data_ingestion.fetch_market_data", return_value=base_df), \
         patch("src.locations.oakland.regional.fetch_live_metro_retail_price", side_effect=lambda k: price_map[k]):
        oak_df = fetch_oakland_market_data(start_date="2026-06-01", live_current_price=5.42)
        assert float(oak_df["oakland_retail_gasoline"].iloc[-1]) == pytest.approx(5.42, abs=1e-3)
        assert float(oak_df["bayarea_avg_retail_gasoline"].iloc[-1]) == pytest.approx(5.64, abs=1e-3)

    with patch("src.data_ingestion.fetch_market_data", return_value=base_df), \
         patch("src.locations.cincinnati.regional.fetch_live_metro_retail_price", side_effect=lambda k: price_map[k]):
        cin_df = fetch_cincinnati_market_data(start_date="2026-06-01", live_current_price=3.05)
        assert float(cin_df["cincinnati_oh_retail_gasoline"].iloc[-1]) == pytest.approx(3.05, abs=1e-3)
        assert float(cin_df["cincinnati_ky_retail_gasoline"].iloc[-1]) == pytest.approx(3.38, abs=1e-3)


def test_dedicated_secondary_ecm_eliminates_cross_metro_margin_drift():
    """
    Verify fitting a dedicated AsymmetricECM on the secondary metro's own retail series
    avoids the systematic equilibrium-margin bias introduced when reusing the primary ECM.
    """
    rng = np.random.default_rng(42)
    n = 150
    whl = 2.40 + np.cumsum(rng.normal(0, 0.03, n))
    noise = 0.08 * np.sin(np.linspace(0, 6 * np.pi, n)) + rng.normal(0, 0.015, n)
    oh_ret = 0.90 * whl + 0.90 + noise
    ky_ret = 0.90 * whl + 1.25 + noise  # +$0.35/gal distinct margin

    ecm_oh = AsymmetricECM(wholesale_lags=3, retail_lags=2).fit(pd.Series(oh_ret), pd.Series(whl))
    ecm_ky = AsymmetricECM(wholesale_lags=3, retail_lags=2).fit(pd.Series(ky_ret), pd.Series(whl))

    # Dedicated KY ECM should stay near current KY retail under zero wholesale delta,
    # whereas reusing OH's ECM pulls KY down toward OH's -$0.35/gal margin.
    cur_ky = float(ky_ret[-1])
    cur_whl = float(whl[-1])
    pred_dedicated = ecm_ky.forecast_horizon(cur_ky, cur_whl, [0.0], horizon_days=5)
    pred_wrong_ecm = ecm_oh.forecast_horizon(cur_ky, cur_whl, [0.0], horizon_days=5)

    assert abs(pred_dedicated - cur_ky) < abs(pred_wrong_ecm - cur_ky)
    assert abs(ecm_ky.equilibrium_margin_c - ecm_oh.equilibrium_margin_c) == pytest.approx(0.35, abs=0.05)


def test_cleanse_prediction_history_resets_padd_contaminated_isolated_basis_and_implausible_actuals(tmp_path):
    """
    Verify cleanse_prediction_history:
    1. Resets PADD-5 cross-contaminated identical actuals across isolated-basis regions.
    2. Resets PADD-3 (GASREGWGC) contaminated actuals on San_Juan_PR when DACO_RETAIL_PR is absent.
    3. Resets implausible non-fuel actuals (e.g. $275,549) across any region.
    4. Preserves valid local/regional evaluations (Oakland_CA, Tulsa_OK).
    """
    csv_file = tmp_path / "prediction_history.csv"
    rows = [
        # Valid Oakland_CA and Tulsa_OK evaluations
        {
            "forecast_id": "ok_oak", "region": "Oakland_CA", "forecast_target_date": "2026-11-24",
            "current_base_price": 5.50, "predicted_5d_price": 5.45, "actual_5d_price": 5.264,
            "error_dollars": 0.186, "directional_hit": 1.0, "within_95ci_hit": 1.0,
            "data_source_provenance": "eia_retail_feed:Oakland_CA", "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        {
            "forecast_id": "ok_tul", "region": "Tulsa_OK", "forecast_target_date": "2026-11-24",
            "current_base_price": 3.10, "predicted_5d_price": 3.12, "actual_5d_price": 3.380,
            "error_dollars": 0.260, "directional_hit": 1.0, "within_95ci_hit": 1.0,
            "data_source_provenance": "eia_retail_feed:Tulsa_OK", "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        # PADD-5 contaminated isolated-basis rows (identical 4.272 across HI, GU, AZ, AK)
        {
            "forecast_id": "bad_hi", "region": "Honolulu_HI", "forecast_target_date": "2026-11-24",
            "current_base_price": 5.54, "predicted_5d_price": 5.52, "actual_5d_price": 4.272,
            "error_dollars": 1.248, "directional_hit": 0.0, "within_95ci_hit": 0.0,
            "data_source_provenance": "eia_retail_feed:Honolulu_HI", "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        {
            "forecast_id": "bad_gu", "region": "Guam_GU", "forecast_target_date": "2026-11-24",
            "current_base_price": 3.63, "predicted_5d_price": 3.62, "actual_5d_price": 4.272,
            "error_dollars": 0.652, "directional_hit": 1.0, "within_95ci_hit": 0.0,
            "data_source_provenance": "eia_retail_feed:Guam_GU", "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        # PADD-3 (GASREGWGC) contaminated San_Juan_PR
        {
            "forecast_id": "bad_pr", "region": "San_Juan_PR", "forecast_target_date": "2026-11-24",
            "current_base_price": 3.63, "predicted_5d_price": 3.62, "actual_5d_price": 3.125,
            "error_dollars": 0.495, "directional_hit": 0.0, "within_95ci_hit": 0.0,
            "data_source_provenance": "eia_retail_feed:San_Juan_PR", "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        # Implausible non-fuel actual ($275,549)
        {
            "forecast_id": "bad_nonfuel", "region": "Denver_CO", "forecast_target_date": "2026-11-24",
            "current_base_price": 3.22, "predicted_5d_price": 3.20, "actual_5d_price": 275549.0,
            "error_dollars": 275545.8, "directional_hit": 0.0, "within_95ci_hit": 0.0,
            "data_source_provenance": "eia_retail_feed:Denver_CO", "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
    ]
    pd.DataFrame(rows).to_csv(csv_file, index=False)

    mock_feed = MagicMock()
    mock_feed.fetch_series_history.side_effect = lambda sid: (
        {"2026-11-23": 3.125} if sid == "GASREGWGC" else (
            {"2026-11-23": 4.272} if sid == "GASREGW5XCA" else {}
        )
    )

    corrected = cleanse_prediction_history(str(csv_file), eia_feed=mock_feed)
    assert corrected == 4

    out = pd.read_csv(csv_file).set_index("forecast_id")
    assert float(out.loc["ok_oak", "actual_5d_price"]) == pytest.approx(5.264, abs=1e-4)
    assert float(out.loc["ok_tul", "actual_5d_price"]) == pytest.approx(3.380, abs=1e-4)
    for bad_id in ("bad_hi", "bad_gu", "bad_pr", "bad_nonfuel"):
        assert pd.isna(out.loc[bad_id, "actual_5d_price"]), f"{bad_id} should have been reset to NaN"
        assert pd.isna(out.loc[bad_id, "error_dollars"]), f"{bad_id} error should have been reset to NaN"


def test_isolated_basis_mask_preserves_genuine_primary_local_observation():
    """Verify isolated-basis rows are NOT cleared when their primary local series has a genuine observation."""
    df = pd.DataFrame([{
        "forecast_id": "genuine_pr",
        "region": "San_Juan_PR",
        "forecast_target_date": "2026-11-24",
        "actual_5d_price": 3.490,
        "data_source_provenance": "eia_retail_feed:San_Juan_PR",
    }])
    mock_feed = MagicMock()
    mock_feed.fetch_series_history.side_effect = lambda sid: (
        {"2026-11-24": 3.490} if sid == "DACO_RETAIL_PR" else {"2026-11-23": 3.125}
    )
    mask = _detect_isolated_basis_padd_contamination_mask(df, eia_feed=mock_feed)
    assert bool(mask.iloc[0]) is False


def test_weekly_reporter_sanitizes_missing_error_and_reports_honest_pending_status(tmp_path):
    """
    Verify weekly_issue_reporter:
    1. Recomputes missing error_dollars when actual_5d_price & predicted_5d_price are valid.
    2. Excludes retired Greenville_NC from active summary & degradation alerts.
    3. Counts only prospective rows (not backtests) for Pending Horizon and marks isolated-basis
       markets as 'Pending Local Ground Truth'.
    """
    raw_df = pd.DataFrame([
        {
            "forecast_id": "tul_live", "region": "Tulsa_OK", "log_timestamp": "2026-11-20",
            "forecast_target_date": "2026-11-25", "forecast_horizon_days": 5,
            "current_base_price": 3.10, "predicted_5d_price": 3.15, "actual_5d_price": 3.25,
            "error_dollars": np.nan, "directional_hit": 1.0, "within_95ci_hit": 1.0,
            "run_type": "LIVE_PROSPECTIVE", "is_retroactive_backtest": False,
            "data_source_provenance": "eia_retail_feed:Tulsa_OK",
        },
        {
            "forecast_id": "gvl_retired", "region": "Greenville_NC", "log_timestamp": "2026-10-15",
            "forecast_target_date": "2026-10-20", "forecast_horizon_days": 5,
            "current_base_price": 3.20, "predicted_5d_price": 3.60, "actual_5d_price": 3.22,
            "error_dollars": 0.38, "directional_hit": 0.0, "within_95ci_hit": 0.0,
            "run_type": "LIVE_PROSPECTIVE", "is_retroactive_backtest": False,
            "data_source_provenance": "eia_retail_feed:Greenville_NC",
        },
        # Isolated-basis region with 2 prospective rows + 50 backtest rows, no local ground truth yet
        {
            "forecast_id": "hi_live_1", "region": "Honolulu_HI", "log_timestamp": "2026-11-25",
            "forecast_target_date": "2026-11-30", "forecast_horizon_days": 5,
            "current_base_price": 5.54, "predicted_5d_price": 5.52, "actual_5d_price": np.nan,
            "error_dollars": np.nan, "directional_hit": np.nan, "within_95ci_hit": np.nan,
            "run_type": "LIVE_PROSPECTIVE", "is_retroactive_backtest": False,
            "data_source_provenance": "yfinance",
        },
        {
            "forecast_id": "hi_live_2", "region": "Honolulu_HI", "log_timestamp": "2026-11-26",
            "forecast_target_date": "2026-12-01", "forecast_horizon_days": 5,
            "current_base_price": 5.54, "predicted_5d_price": 5.51, "actual_5d_price": np.nan,
            "error_dollars": np.nan, "directional_hit": np.nan, "within_95ci_hit": np.nan,
            "run_type": "LIVE_PROSPECTIVE", "is_retroactive_backtest": False,
            "data_source_provenance": "yfinance",
        },
    ] + [
        {
            "forecast_id": f"hi_bt_{i}", "region": "Honolulu_HI", "log_timestamp": "2026-10-01",
            "forecast_target_date": f"2026-01-{(i % 28) + 1:02d}", "forecast_horizon_days": 5,
            "current_base_price": 5.50, "predicted_5d_price": 5.50, "actual_5d_price": np.nan,
            "error_dollars": np.nan, "directional_hit": np.nan, "within_95ci_hit": np.nan,
            "run_type": "RETROSPECTIVE_BACKTEST", "is_retroactive_backtest": True,
            "data_source_provenance": "yfinance",
        }
        for i in range(50)
    ])

    sanitized = _sanitize_prediction_records(raw_df)
    tul_row = sanitized[sanitized["forecast_id"] == "tul_live"].iloc[0]
    assert float(tul_row["error_dollars"]) == pytest.approx(0.10, abs=1e-4)

    assert "Honolulu_HI" in ISOLATED_BASIS_REGIONS
    with patch("src.weekly_issue_reporter.load_prediction_records", return_value=sanitized), \
         patch("src.weekly_issue_reporter.fetch_open_github_issues", return_value=[]):
        report = generate_weekly_markdown_report()

    assert "Tulsa, OK Metro Retail" in report
    assert "0 / 2 (Pending)" in report
    assert "0 / 52 (Pending)" not in report
    assert "Pending Local Ground Truth" in report
    assert "Greenville_NC" not in report
