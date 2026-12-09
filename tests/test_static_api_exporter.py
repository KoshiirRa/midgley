"""
Unit Tests for Static API Exporter (tests/test_static_api_exporter.py)
Validates that docs/api/v1/ static endpoints are correctly exported and consistent with model forecasts.
"""

import os
import json
import tempfile
import pytest
from src.static_api_exporter import export_all_static_api_endpoints, SUPPORTED_LOCALES


def test_export_all_static_api_endpoints_structure():
    with tempfile.TemporaryDirectory() as tmp_dir:
        res = export_all_static_api_endpoints(docs_dir=tmp_dir)
        assert res["status"] == "success"
        assert res["exported_locales_count"] == len(SUPPORTED_LOCALES)

        api_dir = os.path.join(tmp_dir, "api", "v1")
        assert os.path.exists(api_dir)

        # Check combined.json master index
        master_file = os.path.join(api_dir, "combined.json")
        assert os.path.exists(master_file)
        with open(master_file, "r", encoding="utf-8") as f:
            master_data = json.load(f)
            assert master_data["status"] == "success"
            assert "locales" in master_data
            assert "tulsa" in master_data["locales"]
            assert "national" in master_data["locales"]

        # Check individual locale endpoints
        for loc in SUPPORTED_LOCALES:
            flat_file = os.path.join(api_dir, f"{loc}.json")
            combined_flat = os.path.join(api_dir, f"combined_{loc}.json")
            nested_file = os.path.join(api_dir, "combined", f"{loc}.json")

            assert os.path.exists(flat_file), f"Missing {flat_file}"
            assert os.path.exists(combined_flat), f"Missing {combined_flat}"
            assert os.path.exists(nested_file), f"Missing {nested_file}"

            with open(flat_file, "r", encoding="utf-8") as f:
                payload = json.load(f)
                assert payload["status"] == "success"
                assert "live_lookup" in payload
                assert "forecast" in payload
                assert payload["live_lookup"]["current_price_per_gal"] > 0
                assert payload["forecast"]["predicted_price_per_gal"] > 0
                assert "day_1_price" in payload["forecast"]
                assert "day_5_price" in payload["forecast"]


def test_tulsa_endpoint_data_alignment():
    with tempfile.TemporaryDirectory() as tmp_dir:
        export_all_static_api_endpoints(docs_dir=tmp_dir)
        tulsa_path = os.path.join(tmp_dir, "api", "v1", "tulsa.json")
        with open(tulsa_path, "r", encoding="utf-8") as f:
            data = json.load(f)
            assert data["locale"]["code"] == "tulsa"
            assert data["locale"]["region_id"] == "Tulsa_OK"
            assert 1.00 <= data["live_lookup"]["current_price_per_gal"] <= 10.00
            assert 1.00 <= data["forecast"]["current_base_price"] <= 10.00
            assert "day_3_price" in data["forecast"]


def test_rbob_endpoint_exported_with_wholesale_schema_and_horizons(tmp_path, monkeypatch):
    """
    Verifies docs/api/v1/rbob.json exports the National Wholesale NYMEX RBOB Futures
    forecast with UTC timestamps, NATIONAL_WHOLESALE provenance, discrete h=1..5 prices,
    and optional fresh crack spread without mixing AAA retail prices.
    """
    from datetime import datetime, timezone
    import pandas as pd
    import src.prediction_logger as pred_logger
    from src.lookup_cache import global_cache

    hist_csv = tmp_path / "prediction_history.csv"
    rows = [
        {
            "log_timestamp": "2026-12-09 17:40:01",
            "forecast_target_date": "2026-12-10",
            "region": "National",
            "forecast_horizon_days": 1,
            "current_base_price": 2.488,
            "predicted_5d_price": 2.487,
            "actual_5d_price": None,
            "data_source_provenance": "yfinance:RB=F",
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        {
            "log_timestamp": "2026-12-09 17:40:02",
            "forecast_target_date": "2026-12-11",
            "region": "National",
            "forecast_horizon_days": 2,
            "current_base_price": 2.488,
            "predicted_5d_price": 2.486,
            "actual_5d_price": None,
            "data_source_provenance": "yfinance:RB=F",
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        {
            "log_timestamp": "2026-12-09 17:40:03",
            "forecast_target_date": "2026-12-14",
            "region": "National",
            "forecast_horizon_days": 3,
            "current_base_price": 2.488,
            "predicted_5d_price": 2.485,
            "actual_5d_price": None,
            "data_source_provenance": "yfinance:RB=F",
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        {
            "log_timestamp": "2026-12-09 17:40:04",
            "forecast_target_date": "2026-12-15",
            "region": "National",
            "forecast_horizon_days": 4,
            "current_base_price": 2.488,
            "predicted_5d_price": 2.484,
            "actual_5d_price": None,
            "data_source_provenance": "yfinance:RB=F",
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
        {
            "log_timestamp": "2026-12-09 17:40:05",
            "forecast_target_date": "2026-12-16",
            "region": "National",
            "forecast_horizon_days": 5,
            "current_base_price": 2.488,
            "predicted_5d_price": 2.483,
            "actual_5d_price": None,
            "data_source_provenance": "yfinance:RB=F",
            "run_type": "LIVE_PROSPECTIVE",
            "is_retroactive_backtest": False,
        },
    ]
    pd.DataFrame(rows).to_csv(hist_csv, index=False)
    monkeypatch.setattr(pred_logger, "HISTORY_CSV_PATH", str(hist_csv))

    fresh_as_of = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    global_cache.set(
        "nymex_forward_curve_spreads",
        {
            "source": "NYMEX Forward Curve & Calendar Spread Feed (Zero-Cost)",
            "as_of": fresh_as_of,
            "forward_features": {
                "rbob_m1_price": 2.488,
                "wti_m1_price": 71.40,
                "ho_m1_price": 2.610,
                "crack_spread_11": 0.788,
                "crack_spread_321": 0.8287,
            },
        },
        ttl_seconds=3600,
    )

    docs_out = tmp_path / "docs"
    res = export_all_static_api_endpoints(docs_dir=str(docs_out))
    assert res["status"] == "success"
    assert res["rbob_exported"] is True

    rbob_path = docs_out / "api" / "v1" / "rbob.json"
    assert rbob_path.exists()

    with open(rbob_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    assert data["status"] == "success"
    assert data["timestamp"].endswith("Z")
    assert data["locale"]["code"] == "national"
    assert data["locale"]["region_id"] == "National"
    assert data["locale"]["name"] == "National Wholesale RBOB Futures"

    live = data["live_lookup"]
    assert live["current_price_per_gal"] == 2.488
    assert live["source"] == "NYMEX RBOB Front-Month Futures"
    assert live["provenance"]["source"] == "NYMEX RBOB Front-Month Futures"
    assert live["provenance"]["granularity"] == "NATIONAL_WHOLESALE"
    assert live["provenance"]["is_fallback_granularity"] is False
    assert live["provenance"]["timestamp"].endswith("Z")

    fc = data["forecast"]
    assert fc["forecast_horizon_days"] == 5
    assert fc["target_date"] == "2026-12-16"
    assert fc["current_base_price"] == 2.488
    assert fc["predicted_price_per_gal"] == 2.483
    assert fc["expected_change_dollars"] == -0.005
    assert fc["expected_change_percent"] == -0.20
    assert fc["projected_direction"] == "DOWN"
    assert fc["day_1_price"] == 2.487
    assert fc["day_2_price"] == 2.486
    assert fc["day_3_price"] == 2.485
    assert fc["day_4_price"] == 2.484
    assert fc["day_5_price"] == 2.483
    assert "futures_commodity" in fc["feature_attributions"]
    assert "refining_crack_margin" in fc["feature_attributions"]
    assert "crack_spread" in fc
    assert fc["crack_spread"]["crack_spread_321_per_gal"] == 0.8287
    assert fc["crack_spread"]["wti_m1_per_bbl"] == 71.4


def test_national_retail_provenance_no_padd2_metro_fallback(tmp_path):
    """
    Verifies National retail lookup provenance reports NATIONAL granularity and US National
    rather than falling back to PADD 2 / METRO.
    """
    from src.live_fuel_feed import fetch_live_metro_retail_price

    live = fetch_live_metro_retail_price("National", use_cache=False)
    prov = live.get("provenance", {})
    assert prov.get("padd") == "US National"
    assert prov.get("requested_granularity") == "NATIONAL"
    assert prov.get("served_granularity") == "NATIONAL"
    assert prov.get("is_fallback_granularity") is False
