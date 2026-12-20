"""
Regression Tests for Issue #866:
Address Pending Regional Evaluation Horizons and California MAE Discrepancies.

Verifies:
1. BayArea_CA multi-metro AAA aggregation across Bay Area metros (distinct from SF-only & Oakland).
2. PIT-safe 7-day AAA daily CSV lookback, live cache reuse, and 404-only negative caching
   so isolated-basis US-50 hubs (Phoenix_AZ, Anchorage_AK, Honolulu_HI) evaluate rolling 20-day
   trading batches instead of stalling in Pending status while keeping territories strictly isolated.
3. Regional price-scale plausibility enforcement on `current_base_price`, `predicted_5d_price`,
   and `actual_5d_price` across `prediction_logger`, `weekly_issue_reporter`, and `learning_tracker`,
   plus recomputation of drifted `error_dollars`.
4. Standardized 30-day rolling prospective evaluation window & hygiene in
   `scripts/evaluate_forecast_rigor.py` and single-source-of-truth window/branch defaults.
"""

from __future__ import annotations

import io
import urllib.error
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from scripts.evaluate_forecast_rigor import run_statistical_forecast_evaluation
from src.learning_tracker import (
    get_multi_window_performance_summary,
    load_prediction_dataset,
)
from src.live_fuel_feed import (
    _AAA_CSV_PARSED_ROWS_CACHE,
    _parse_aaa_regular_from_csv,
    fetch_aaa_csv_price_for_date,
    fetch_aaa_csv_prices,
)
from src.prediction_logger import (
    STANDARD_EVALUATION_WINDOW_DAYS as LOGGER_STANDARD_WINDOW_DAYS,
    backfill_actual_prices_and_evaluate,
    cleanse_prediction_history,
    compute_regional_scoreboard_breakdown,
    filter_evaluated_history_by_window,
    vectorized_record_scale_plausibility_mask,
)
from src.weekly_issue_reporter import (
    STANDARD_EVALUATION_WINDOW_DAYS as REPORTER_STANDARD_WINDOW_DAYS,
    _sanitize_prediction_records,
    get_current_git_branch,
)


BAYAREA_MULTI_METRO_CSV = (
    "State-Name,State-Abbreviation,Metro-Name,Regular,Mid-Grade,Premium,Diesel,Currency,Unit,Date\n"
    "California,CA,San Francisco,5.400,5.600,5.800,6.700,U.S Dollar,US Gallon,2026-12-13\n"
    "California,CA,Oakland,5.280,5.520,5.720,7.000,U.S Dollar,US Gallon,2026-12-13\n"
    "California,CA,San Jose,5.240,5.460,5.660,6.880,U.S Dollar,US Gallon,2026-12-13\n"
    "California,CA,San Rafael,5.320,5.540,5.740,6.420,U.S Dollar,US Gallon,2026-12-13\n"
    "California,CA,Santa Rosa,5.360,5.580,5.780,6.760,U.S Dollar,US Gallon,2026-12-13\n"
    "California,CA,Vallejo-Fairfield,5.140,5.400,5.600,6.840,U.S Dollar,US Gallon,2026-12-13\n"
    "California,CA,Napa,5.420,5.580,5.780,6.840,U.S Dollar,US Gallon,2026-12-13\n"
    "California,CA,Los Angeles-Long Beach,5.270,5.510,5.690,7.380,U.S Dollar,US Gallon,2026-12-13\n"
    "Arizona,AZ,Phoenix-Mesa,3.600,3.920,4.220,3.880,U.S Dollar,US Gallon,2026-12-13\n"
    "Alaska,AK,Anchorage,3.790,4.050,4.250,4.020,U.S Dollar,US Gallon,2026-12-13\n"
    "Hawaii,HI,Honolulu,5.480,5.700,5.920,5.580,U.S Dollar,US Gallon,2026-12-13\n"
)


def test_bayarea_ca_aggregates_multi_metro_average_distinct_from_sf_and_oakland():
    """BayArea_CA must average across all Bay Area metros rather than returning San Francisco alone."""
    _AAA_CSV_PARSED_ROWS_CACHE.clear()
    fake_store = {
        "aaa_csv_metro_table": {"date": "2026-12-13", "csv_text": BAYAREA_MULTI_METRO_CSV},
    }
    expected_bayarea_avg = round((5.400 + 5.280 + 5.240 + 5.320 + 5.360 + 5.140 + 5.420) / 7.0, 3)

    with patch("src.live_fuel_feed.global_cache.get", side_effect=lambda k: fake_store.get(k)):
        res_bay = fetch_aaa_csv_prices("BayArea_CA")
        res_oak = fetch_aaa_csv_prices("Oakland_CA")
        res_sf = fetch_aaa_csv_prices("SanFrancisco_CA")

    assert res_bay is not None and res_oak is not None and res_sf is not None
    assert res_oak["average_price"] == pytest.approx(5.280, abs=1e-3)
    assert res_sf["average_price"] == pytest.approx(5.400, abs=1e-3)
    assert res_bay["average_price"] == pytest.approx(expected_bayarea_avg, abs=1e-3)
    assert res_bay["average_price"] < res_sf["average_price"]
    assert res_bay["average_price"] != res_oak["average_price"]
    assert "7 metros" in res_bay["source"]

    parsed_hist = _parse_aaa_regular_from_csv(BAYAREA_MULTI_METRO_CSV, "BayArea_CA")
    assert parsed_hist == pytest.approx(expected_bayarea_avg, abs=1e-3)


def test_aaa_historical_ground_truth_lookback_bridges_weekend_and_publishing_gaps(monkeypatch):
    """
    fetch_aaa_csv_price_for_date must bridge 3-to-7 day weekend/publishing gaps strictly
    point-in-time (cand_date <= target_date), reuse live cache tables, and never look forward.
    """
    monkeypatch.setenv("TESTING", "1")
    _AAA_CSV_PARSED_ROWS_CACHE.clear()
    fake_store = {
        "aaa_daily_csv_table_2026-12-04": {
            "date": "2026-12-04",
            "csv_text": BAYAREA_MULTI_METRO_CSV.replace("2026-12-13", "2026-12-04"),
        },
        "aaa_csv_metro_table": {"date": "2026-12-13", "csv_text": BAYAREA_MULTI_METRO_CSV},
    }

    with patch("src.live_fuel_feed.global_cache.get", side_effect=lambda k: fake_store.get(k)), \
         patch("urllib.request.urlopen", side_effect=AssertionError("No network under TESTING=1")):
        # Monday Dec 7 (3 days after Friday Dec 4) resolves Dec 4 snapshot
        mon_res = fetch_aaa_csv_price_for_date("Phoenix_AZ", "2026-12-07")
        assert mon_res == (3.600, "aaa_daily_csv:Phoenix_AZ:2026-12-04")

        # Friday Dec 11 (7 days after Dec 4) resolves Dec 4 snapshot and NEVER looks ahead to Dec 13
        fri_res = fetch_aaa_csv_price_for_date("Phoenix_AZ", "2026-12-11")
        assert fri_res == (3.600, "aaa_daily_csv:Phoenix_AZ:2026-12-04")

        # Dec 13 reuses already-cached live aaa_csv_metro_table without needing separate hist key
        sun_res = fetch_aaa_csv_price_for_date("Anchorage_AK", "2026-12-13")
        assert sun_res == (3.790, "aaa_daily_csv:Anchorage_AK:2026-12-13")

        # Dec 3 (before Dec 4) must NOT look forward to Dec 4
        prior_res = fetch_aaa_csv_price_for_date("Phoenix_AZ", "2026-12-03")
        assert prior_res is None


def test_aaa_historical_fetch_only_caches_missing_on_http_404_not_transient_errors(monkeypatch):
    """Transient network errors must not poison 24h negative cache; HTTP 404 may cache missing."""
    monkeypatch.setenv("TESTING", "0")
    written_cache: dict = {}

    def _fake_set(key, val, ttl_seconds=None):
        written_cache[key] = val

    # 1. Transient URLError (timeout/connection blip) -> must NOT write {"missing": True}
    with patch("src.live_fuel_feed.global_cache.get", return_value=None), \
         patch("src.live_fuel_feed.global_cache.set", side_effect=_fake_set), \
         patch("urllib.request.urlopen", side_effect=urllib.error.URLError("timed out")):
        res = fetch_aaa_csv_price_for_date("Phoenix_AZ", "2026-12-10", max_lookback_days=0)
        assert res is None
        assert written_cache == {}

    # 2. HTTP 404 Not Found -> caches {"missing": True} to prevent repeated 404 requests
    err_404 = urllib.error.HTTPError(
        url="https://example.invalid/2026-12-10.csv",
        code=404,
        msg="Not Found",
        hdrs=None,
        fp=io.BytesIO(b""),
    )
    with patch("src.live_fuel_feed.global_cache.get", return_value=None), \
         patch("src.live_fuel_feed.global_cache.set", side_effect=_fake_set), \
         patch("urllib.request.urlopen", side_effect=err_404):
        res_404 = fetch_aaa_csv_price_for_date("Phoenix_AZ", "2026-12-10", max_lookback_days=0)
        assert res_404 is None
        assert written_cache.get("aaa_daily_csv_table_2026-12-10") == {"missing": True}


def test_backfill_populates_rolling_20_trading_day_batch_for_isolated_us50_regions(tmp_path, monkeypatch):
    """
    With weekly AAA CSV snapshots available, isolated-basis US-50 hubs (Phoenix_AZ, Anchorage_AK,
    Honolulu_HI) must evaluate all 20 trading days in a rolling 30-day window while Guam_GU stays pending.
    """
    monkeypatch.setenv("TESTING", "1")
    _AAA_CSV_PARSED_ROWS_CACHE.clear()
    csv_file = tmp_path / "prediction_history.csv"

    bdays = pd.bdate_range("2026-11-16", "2026-12-11")  # 20 trading days
    assert len(bdays) == 20

    rows = []
    region_bases = {
        "Phoenix_AZ": 3.62,
        "Anchorage_AK": 3.81,
        "Honolulu_HI": 5.50,
        "Guam_GU": 4.89,
    }
    for reg, base_p in region_bases.items():
        for i, dt in enumerate(bdays):
            dt_str = dt.strftime("%Y-%m-%d")
            rows.append({
                "forecast_id": f"{reg}_{dt_str}_h5",
                "log_timestamp": (dt - pd.Timedelta(days=5)).strftime("%Y-%m-%d 06:00:00"),
                "forecast_target_date": dt_str,
                "forecast_horizon_days": 5,
                "region": reg,
                "model_version": "v1.6-Ipatieff",
                "run_type": "LIVE_PROSPECTIVE",
                "current_base_price": base_p,
                "predicted_5d_price": round(base_p - 0.01, 4),
                "predicted_direction": "DOWN",
                "actual_5d_price": np.nan,
                "actual_direction": "",
                "error_dollars": np.nan,
                "directional_hit": np.nan,
                "within_95ci_hit": np.nan,
                "prediction_lower_95ci": round(base_p - 0.25, 4),
                "prediction_upper_95ci": round(base_p + 0.25, 4),
                "data_source_provenance": "",
                "is_retroactive_backtest": False,
            })
    pd.DataFrame(rows).to_csv(csv_file, index=False)

    # Weekly Monday/Friday AAA CSV snapshots spanning the 30-day window
    weekly_dates = ["2026-11-13", "2026-11-20", "2026-11-27", "2026-12-04", "2026-12-11"]
    fake_store = {
        f"aaa_daily_csv_table_{d}": {
            "date": d,
            "csv_text": BAYAREA_MULTI_METRO_CSV.replace("2026-12-13", d),
        }
        for d in weekly_dates
    }

    class _NullEIAFeed:
        def get_retail_price_for_date(self, reg, date_str):
            return None

    with patch("src.live_fuel_feed.global_cache.get", side_effect=lambda k: fake_store.get(k)):
        updated = backfill_actual_prices_and_evaluate(
            eia_feed_override=_NullEIAFeed(),
            csv_path=str(csv_file),
            force_eval=True,
        )

    breakdown = compute_regional_scoreboard_breakdown(
        window_days=30,
        include_retroactive=False,
        df=updated,
        as_of_date="2026-12-13",
    )
    by_reg = {item["region"]: item for item in breakdown}
    for reg in ("Phoenix_AZ", "Anchorage_AK", "Honolulu_HI"):
        assert reg in by_reg
        assert by_reg[reg]["evaluated_days"] == 20
        assert by_reg[reg]["evaluations"] == 20
    assert "Guam_GU" not in by_reg


def test_california_unscaled_base_and_predicted_prices_rejected_across_logger_and_reporter(tmp_path):
    """
    Unscaled wholesale/national base or predicted prices (< $4.00/gal) leaked into California rows
    must be rejected by plausibility masks, cleanse, scoreboard filters, and weekly sanitization,
    and drifted stored error_dollars must be recomputed accurately.
    """
    df = pd.DataFrame([
        # Valid Oakland_CA row with drifted stored error_dollars ($2.1297 instead of $0.05)
        {
            "forecast_id": "ca_valid_drifted_err",
            "region": "Oakland_CA",
            "forecast_target_date": "2026-12-10",
            "forecast_horizon_days": 5,
            "current_base_price": 5.35,
            "predicted_5d_price": 5.30,
            "actual_5d_price": 5.25,
            "error_dollars": 2.1297,
            "directional_hit": 1.0,
            "within_95ci_hit": 1.0,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        # Unscaled wholesale base price ($2.50) in Oakland_CA
        {
            "forecast_id": "ca_unscaled_base",
            "region": "Oakland_CA",
            "forecast_target_date": "2026-12-10",
            "forecast_horizon_days": 5,
            "current_base_price": 2.50,
            "predicted_5d_price": 5.30,
            "actual_5d_price": 5.25,
            "error_dollars": 0.05,
            "directional_hit": 1.0,
            "within_95ci_hit": 1.0,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        # Unscaled national predicted price ($3.12) in BayArea_CA yielding $2.13 MAE
        {
            "forecast_id": "ca_unscaled_pred",
            "region": "BayArea_CA",
            "forecast_target_date": "2026-12-10",
            "forecast_horizon_days": 5,
            "current_base_price": 5.40,
            "predicted_5d_price": 3.12,
            "actual_5d_price": 5.25,
            "error_dollars": 2.13,
            "directional_hit": 0.0,
            "within_95ci_hit": 0.0,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
    ])

    mask = vectorized_record_scale_plausibility_mask(df)
    assert list(mask) == [True, False, False]

    # 1. filter_evaluated_history_by_window retains only the valid CA row
    filtered = filter_evaluated_history_by_window(df, window_days=30, as_of_date="2026-12-13")
    assert list(filtered["forecast_id"]) == ["ca_valid_drifted_err"]

    # 2. _sanitize_prediction_records clears unscaled rows AND fixes drifted error_dollars
    sanitized = _sanitize_prediction_records(df, as_of_date="2026-12-13").set_index("forecast_id")
    assert float(sanitized.loc["ca_valid_drifted_err", "error_dollars"]) == pytest.approx(0.05, abs=1e-4)
    assert pd.isna(sanitized.loc["ca_unscaled_base", "actual_5d_price"])
    assert pd.isna(sanitized.loc["ca_unscaled_pred", "actual_5d_price"])

    # 3. cleanse_prediction_history resets unscaled rows non-destructively
    csv_path = tmp_path / "prediction_history.csv"
    df.to_csv(csv_path, index=False)
    purged = cleanse_prediction_history(str(csv_path))
    assert purged == 2
    cleansed = pd.read_csv(csv_path).set_index("forecast_id")
    assert float(cleansed.loc["ca_valid_drifted_err", "actual_5d_price"]) == pytest.approx(5.25, abs=1e-4)
    assert pd.isna(cleansed.loc["ca_unscaled_base", "actual_5d_price"])
    assert pd.isna(cleansed.loc["ca_unscaled_pred", "actual_5d_price"])


def test_evaluate_forecast_rigor_enforces_standardized_window_and_hygiene(tmp_path):
    """
    scripts/evaluate_forecast_rigor.py must enforce the standardized 30-day rolling prospective
    window and exclude backtests, stale rows, retired Greenville_NC, Test_Region, and unscaled CA rows.
    """
    rows = []
    # 10 valid prospective rows inside [2026-11-13, 2026-12-13] for Oakland_CA
    for i in range(10):
        dt_str = (pd.Timestamp("2026-12-01") + pd.Timedelta(days=i)).strftime("%Y-%m-%d")
        delta = 0.02 if i % 2 == 0 else -0.02
        rows.append({
            "forecast_id": f"oak_ok_{i}",
            "region": "Oakland_CA",
            "forecast_target_date": dt_str,
            "forecast_horizon_days": 5,
            "current_base_price": 5.30,
            "predicted_5d_price": round(5.30 + delta, 4),
            "actual_5d_price": round(5.30 + delta * 1.1, 4),
            "quant_baseline_5d_price": round(5.30 + delta * 0.8, 4),
            "error_dollars": round(abs(delta * 0.1), 4),
            "directional_hit": 1.0,
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        })
    # Stale (>30d), retroactive backtest, retired Greenville_NC, Test_Region, and unscaled BayArea_CA
    for bad_reg, bad_dt, retro, bad_act in (
        ("Tulsa_OK", "2026-09-15", False, 3.10),
        ("Houston_TX", "2026-12-05", True, 3.05),
        ("Greenville_NC", "2026-12-05", False, 3.40),
        ("Test_Region", "2026-12-05", False, 3.20),
        ("BayArea_CA", "2026-12-05", False, 3.06),
    ):
        for j in range(6):
            rows.append({
                "forecast_id": f"bad_{bad_reg}_{j}",
                "region": bad_reg,
                "forecast_target_date": bad_dt,
                "forecast_horizon_days": 5,
                "current_base_price": 5.40 if "CA" in bad_reg else 3.10,
                "predicted_5d_price": 5.35 if "CA" in bad_reg else 3.12,
                "actual_5d_price": bad_act,
                "quant_baseline_5d_price": 5.35 if "CA" in bad_reg else 3.12,
                "error_dollars": 0.10,
                "directional_hit": 0.0,
                "run_type": "RETROSPECTIVE_BACKTEST" if retro else "LIVE_PROSPECTIVE",
                "is_retroactive_backtest": retro,
            })

    csv_path = tmp_path / "rigor_history.csv"
    pd.DataFrame(rows).to_csv(csv_path, index=False)

    report = run_statistical_forecast_evaluation(as_of_date="2026-12-13", csv_path=str(csv_path))
    assert report["window_days"] == LOGGER_STANDARD_WINDOW_DAYS == 30
    assert report["as_of_date"] == "2026-12-13"
    assert report["evaluated_regions"] == ["Oakland_CA"]
    assert list(report["regional_directional_tests"].keys()) == ["Oakland_CA"]


def test_learning_tracker_filters_unscaled_ca_and_padd_contaminated_rows_with_pit_cutoff(tmp_path):
    """learning_tracker must reject unscaled CA rows, PADD-contaminated PR rows, and premature future actuals."""
    rows = [
        {
            "forecast_id": "ok_oak",
            "region": "Oakland_CA",
            "forecast_target_date": "2026-12-10",
            "current_base_price": 5.35,
            "predicted_5d_price": 5.32,
            "actual_5d_price": 5.20,
            "quant_baseline_5d_price": 5.33,
            "directional_hit": 1.0,
            "data_source_provenance": "eia_retail_feed:Oakland_CA",
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        # Unscaled CA actual (< $4.00)
        {
            "forecast_id": "bad_ca_scale",
            "region": "BayArea_CA",
            "forecast_target_date": "2026-12-10",
            "current_base_price": 5.45,
            "predicted_5d_price": 5.42,
            "actual_5d_price": 3.06,
            "quant_baseline_5d_price": 5.43,
            "directional_hit": 0.0,
            "data_source_provenance": "eia_retail_feed:BayArea_CA",
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        # Premature future actual beyond as_of_date
        {
            "forecast_id": "future_leak",
            "region": "Oakland_CA",
            "forecast_target_date": "2026-12-20",
            "current_base_price": 5.35,
            "predicted_5d_price": 5.32,
            "actual_5d_price": 5.25,
            "quant_baseline_5d_price": 5.33,
            "directional_hit": 1.0,
            "data_source_provenance": "eia_retail_feed:Oakland_CA",
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
    ]
    csv_path = tmp_path / "learning_history.csv"
    pd.DataFrame(rows).to_csv(csv_path, index=False)

    loaded = load_prediction_dataset(csv_path=str(csv_path), as_of_date="2026-12-13")
    assert list(loaded["forecast_id"]) == ["ok_oak"]

    summary = get_multi_window_performance_summary(df=loaded, as_of_date="2026-12-13")
    assert len(summary) > 0
    assert summary[0]["model_mae"] == pytest.approx(0.12, abs=1e-4)


def test_weekly_reporter_shares_standard_window_and_defaults_branch_to_main(monkeypatch):
    """Reporter and logger must share STANDARD_EVALUATION_WINDOW_DAYS=30 and default fallback branch to 'main'."""
    assert REPORTER_STANDARD_WINDOW_DAYS == LOGGER_STANDARD_WINDOW_DAYS == 30
    monkeypatch.delenv("GITHUB_REF_NAME", raising=False)
    monkeypatch.delenv("GIT_BRANCH", raising=False)
    with patch("subprocess.run", side_effect=RuntimeError("git unavailable")):
        assert get_current_git_branch() == "main"
