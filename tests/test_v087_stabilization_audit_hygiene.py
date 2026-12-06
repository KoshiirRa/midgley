import os
import pandas as pd
import numpy as np
from unittest.mock import patch

from src.live_fuel_feed import (
    AAA_DAILY_GROUND_TRUTH_REGIONS,
    _parse_aaa_regular_from_csv,
    fetch_aaa_csv_price_for_date,
)
from src.prediction_logger import (
    _detect_isolated_basis_padd_contamination_mask,
    backfill_actual_prices_and_evaluate,
)
from src.feature_auditor import PointInTimeLeakageAuditor
from src.weekly_issue_reporter import format_refinery_outage_attribution_markdown


SAMPLE_METRO_CSV = (
    "Date,State-Abbreviation,Metro-Name,Regular,Mid-Grade,Premium,Diesel\n"
    "2026-12-04,AZ,Phoenix-Mesa,3.729,4.059,4.359,3.999\n"
    "2026-12-04,AK,Anchorage,3.879,4.119,4.319,4.099\n"
    "2026-12-04,HI,Honolulu,5.499,5.719,5.949,5.599\n"
)


def test_aaa_daily_ground_truth_regions_exclude_territories():
    assert {"Phoenix_AZ", "Anchorage_AK", "Honolulu_HI"} == AAA_DAILY_GROUND_TRUTH_REGIONS
    assert "Guam_GU" not in AAA_DAILY_GROUND_TRUTH_REGIONS
    assert "San_Juan_PR" not in AAA_DAILY_GROUND_TRUTH_REGIONS


def test_parse_aaa_regular_from_csv_isolated_metros():
    assert _parse_aaa_regular_from_csv(SAMPLE_METRO_CSV, "Phoenix_AZ") == 3.729
    assert _parse_aaa_regular_from_csv(SAMPLE_METRO_CSV, "Anchorage_AK") == 3.879
    assert _parse_aaa_regular_from_csv(SAMPLE_METRO_CSV, "Honolulu_HI") == 5.499


def test_fetch_aaa_csv_price_for_date_uses_cache_and_suppresses_network_under_testing(monkeypatch):
    monkeypatch.setenv("TESTING", "1")
    fake_store = {"aaa_daily_csv_table_2026-12-04": {"date": "2026-12-04", "csv_text": SAMPLE_METRO_CSV}}

    with patch("src.live_fuel_feed.global_cache.get", side_effect=lambda k: fake_store.get(k)), \
         patch("urllib.request.urlopen", side_effect=AssertionError("Must not call network under TESTING=1")):
        res = fetch_aaa_csv_price_for_date("Phoenix_AZ", "2026-12-04")
        assert res == (3.729, "aaa_daily_csv:Phoenix_AZ:2026-12-04")

        # Uncached date returns None cleanly without network call
        assert fetch_aaa_csv_price_for_date("Phoenix_AZ", "2026-11-01") is None


def test_backfill_wires_aaa_csv_for_isolated_us50_and_preserves_provenance(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTING", "1")
    csv_file = tmp_path / "prediction_history.csv"
    df = pd.DataFrame([
        {
            "forecast_id": "f_phx_1",
            "log_timestamp": "2026-12-01T12:00:00Z",
            "forecast_target_date": "2026-12-04",
            "region": "Phoenix_AZ",
            "model_version": "v1.6 Ipatieff",
            "run_type": "DAILY_AUTOMATED",
            "current_base_price": 3.70,
            "predicted_5d_price": 3.74,
            "predicted_direction": "UP",
            "actual_5d_price": np.nan,
            "actual_direction": "",
            "error_dollars": np.nan,
            "directional_hit": np.nan,
            "within_95ci_hit": np.nan,
            "prediction_lower_95ci": 3.55,
            "prediction_upper_95ci": 3.95,
            "data_source_provenance": "",
            "forecast_horizon_days": 3,
            "is_retroactive_backtest": False,
        },
        {
            "forecast_id": "f_gum_1",
            "log_timestamp": "2026-12-01T12:00:00Z",
            "forecast_target_date": "2026-12-04",
            "region": "Guam_GU",
            "model_version": "v1.6 Ipatieff",
            "run_type": "DAILY_AUTOMATED",
            "current_base_price": 4.85,
            "predicted_5d_price": 4.88,
            "predicted_direction": "UP",
            "actual_5d_price": np.nan,
            "actual_direction": "",
            "error_dollars": np.nan,
            "directional_hit": np.nan,
            "within_95ci_hit": np.nan,
            "prediction_lower_95ci": 4.65,
            "prediction_upper_95ci": 5.10,
            "data_source_provenance": "",
            "forecast_horizon_days": 3,
            "is_retroactive_backtest": False,
        },
    ])
    df.to_csv(csv_file, index=False)

    class _NullEIAFeed:
        def get_retail_price_for_date(self, reg, date_str):
            return None

    fake_store = {"aaa_daily_csv_table_2026-12-04": {"date": "2026-12-04", "csv_text": SAMPLE_METRO_CSV}}
    with patch("src.live_fuel_feed.global_cache.get", side_effect=lambda k: fake_store.get(k)):
        updated = backfill_actual_prices_and_evaluate(
            eia_feed_override=_NullEIAFeed(),
            csv_path=str(csv_file),
            force_eval=True,
        )

    phx_row = updated[updated["region"] == "Phoenix_AZ"].iloc[0]
    gum_row = updated[updated["region"] == "Guam_GU"].iloc[0]

    assert round(float(phx_row["actual_5d_price"]), 3) == 3.729
    assert phx_row["data_source_provenance"] == "aaa_daily_csv:Phoenix_AZ:2026-12-04"
    # Guam_GU stays Pending (strictly GEO/DACO territorial survey only)
    assert pd.isna(gum_row["actual_5d_price"])

    # Verify offline PADD-contamination guard preserves genuine aaa_daily_csv rows
    contam_mask = _detect_isolated_basis_padd_contamination_mask(updated, eia_feed=None)
    assert not bool(contam_mask.any())


def test_refinery_outage_markdown_honest_empty_window_no_hardcoded_mae():
    stale_df = pd.DataFrame([
        {
            "incident_id": "TCEQ-STEERS-401298",
            "source_agency": "TCEQ",
            "facility_name": "Marathon Galveston Bay Refinery",
            "state": "TX",
            "event_date": pd.Timestamp("2023-05-15"),
            "duration_hours": 14.0,
            "affected_unit": "Alkylation Unit",
            "disruption_severity": "Medium",
            "unplanned_shutdown": True,
        }
    ])
    with patch("src.tceq_emissions.get_unified_gulf_coast_outages", return_value=stale_df):
        md = format_refinery_outage_attribution_markdown(window_days=30, as_of_date="2026-12-05")

    assert "No operator-disclosed Gulf Coast refinery upsets" in md
    assert "2023-05-15" not in md
    assert "0.0412" not in md
    assert "0.0589" not in md


def test_feature_auditor_recognizes_momentum_suffix():
    rng = np.random.default_rng(7)
    daily_ret = pd.Series(rng.normal(0.0, 0.02, 120))
    trailing_mom = daily_ret.rolling(5).sum().fillna(0.0)
    res = PointInTimeLeakageAuditor.audit_feature_lead_lag(
        feature_series=trailing_mom,
        price_returns=daily_ret,
        feature_name="cospot_dwt_approx_momentum",
    )
    assert res["status"] == "PASS"
    assert res["leakage_detected"] is False
