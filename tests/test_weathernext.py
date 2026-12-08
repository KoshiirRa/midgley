"""
Isolated unit tests for Google WeatherNext 3 BigQuery connector (src/weathernext.py).
"""

import json
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from src.lookup_cache import global_cache
from src.weathernext import (
    DEFAULT_ZERO_FEATURES,
    WeatherNextConnector,
    build_unified_hub_registry,
    compute_derived_risk_features,
    kelvin_to_fahrenheit,
)


class _FakeQueryJob:
    def __init__(self, rows, total_bytes_processed=13_463_715):
        self._rows = rows
        self.total_bytes_processed = total_bytes_processed

    def result(self):
        return self._rows


class _FakeBQClient:
    def __init__(self, rows, total_bytes_processed=13_463_715):
        self._rows = rows
        self._bytes = total_bytes_processed
        self.calls = []

    def query(self, sql, job_config=None):
        self.calls.append((sql, job_config))
        return _FakeQueryJob(self._rows, total_bytes_processed=self._bytes)


def test_kelvin_to_fahrenheit():
    assert kelvin_to_fahrenheit(273.15) == pytest.approx(32.0)
    assert kelvin_to_fahrenheit(293.15) == pytest.approx(68.0)
    assert kelvin_to_fahrenheit(None) is None


def test_compute_derived_risk_features_bounds_and_freeze_tail():
    # Cold freeze scenario: mean 268.15K (23F), p10 258.15K (5F), p90 278.15K (41F)
    # Wind 30 m/s (> 15 m/s gale), precip 0.015 m/hr (15 mm/hr)
    feats = compute_derived_risk_features(
        mean_temp_k=268.15,
        min_p10_temp_k=258.15,
        mean_p10_temp_k=263.15,
        mean_p90_temp_k=278.15,
        max_wind_100m_p90_ms=30.0,
        max_precip_1hr_p90_m=0.015,
        hard_freeze_threshold_f=20.0,
    )
    assert feats["wn_data_available"] == 1.0
    assert feats["wn_forecast_hdd_5d_mean"] == pytest.approx(42.0, abs=0.01)
    assert feats["wn_forecast_cdd_5d_mean"] == 0.0
    assert 0.0 < feats["wn_freeze_tail_risk_5d"] <= 1.0
    assert feats["wn_temp_spread_5d"] == pytest.approx(27.0, abs=0.05)
    assert feats["wn_wind_tail_risk_5d"] == pytest.approx(0.6, abs=0.01)
    assert feats["wn_precip_tail_risk_5d"] == pytest.approx(0.6, abs=0.01)

    # Missing temperature returns clean zero defaults with missingness flag = 0.0
    empty = compute_derived_risk_features(None, None, None, None, None, None)
    assert empty == DEFAULT_ZERO_FEATURES


def test_testing_env_suppresses_network_calls(monkeypatch):
    monkeypatch.setenv("TESTING", "1")
    connector = WeatherNextConnector()
    res = connector.fetch_all_hubs()
    assert res["status"] == "TEST_SUPPRESSED"
    assert res["hubs"] == {}


def test_disabled_env_returns_zero_features(monkeypatch):
    monkeypatch.setenv("WEATHERNEXT_ENABLED", "0")
    fake_client = _FakeBQClient(rows=[])
    connector = WeatherNextConnector(bq_client=fake_client)
    res = connector.fetch_all_hubs()
    assert res["status"] == "DISABLED"
    assert len(fake_client.calls) == 0
    assert connector.fetch_hub_forecast_features("Tulsa_OK") == DEFAULT_ZERO_FEATURES


def test_batched_fetch_cache_hit_and_atomic_vintages(tmp_path, monkeypatch):
    monkeypatch.setenv("WEATHERNEXT_ENABLED", "1")
    vintages_file = tmp_path / "weathernext_vintages.json"
    # Use a mature (> 121h old) CC BY 4.0 init_time so it persists to disk
    init_dt = datetime(2026, 11, 20, 6, 0, 0, tzinfo=timezone.utc)

    fake_rows = [
        {
            "init_time": init_dt,
            "hub_id": "baytown_houston",
            "mean_temp_k": 283.15,
            "min_p10_temp_k": 278.15,
            "mean_p10_temp_k": 280.15,
            "mean_p90_temp_k": 286.15,
            "max_wind_100m_p90_ms": 20.0,
            "max_precip_1hr_p90_m": 0.005,
        },
        {
            "init_time": init_dt,
            "hub_id": "Tulsa_OK",
            "mean_temp_k": 270.15,
            "min_p10_temp_k": 260.15,
            "mean_p10_temp_k": 265.15,
            "mean_p90_temp_k": 275.15,
            "max_wind_100m_p90_ms": 18.0,
            "max_precip_1hr_p90_m": 0.002,
        },
    ]
    fake_client = _FakeBQClient(rows=fake_rows, total_bytes_processed=14_000_000)
    connector = WeatherNextConnector(
        vintages_path=str(vintages_file),
        max_bytes_billed=50_000_000,
        bq_client=fake_client,
    )

    with patch.object(global_cache, "get", return_value=None) as mock_get, patch.object(
        global_cache, "set"
    ) as mock_set:
        res = connector.fetch_all_hubs(target_init_time="2026-11-20 06:00:00 UTC")
        assert res["status"] == "LIVE"
        assert res["bytes_processed"] == 14_000_000
        assert "baytown_houston" in res["hubs"]
        assert "Tulsa_OK" in res["hubs"]
        assert res["hubs"]["Tulsa_OK"]["wn_data_available"] == 1.0
        assert len(fake_client.calls) == 1
        sql, job_cfg = fake_client.calls[0]
        assert "temperature_2m_mean" in sql
        assert "wind_speed_100m_p90" in sql
        assert "total_precipitation_1hr_p90" in sql
        if isinstance(job_cfg, dict):
            assert job_cfg["maximum_bytes_billed"] == 50_000_000
        else:
            assert job_cfg.maximum_bytes_billed == 50_000_000
        mock_get.assert_any_call("weathernext:v3:synoptic:2026-11-20 06:00:00 UTC")
        assert any(
            call_args.args and call_args.args[0] == "weathernext:v3:synoptic:2026-11-20 06:00:00 UTC"
            for call_args in mock_set.call_args_list
        )

    # Verify atomic vintage persistence and PIT cutoff enforcement
    assert vintages_file.exists()
    persisted = json.loads(vintages_file.read_text(encoding="utf-8"))
    assert len(persisted) == 1
    assert persisted[0]["date"] == "2026-11-20"

    # Cutoff before init_time must return empty (strict PIT safety)
    with patch.object(global_cache, "get", return_value=None):
        before = connector.get_vintages_as_of(
            region="Tulsa_OK",
            as_of_cutoff="2026-11-20T00:00:00+00:00",
        )
        assert before == []

        # Cutoff at/after init_time returns the Tulsa_OK derived features
        at_cutoff = connector.get_vintages_as_of(
            region="Tulsa_OK",
            as_of_cutoff="2026-11-20T06:00:00+00:00",
        )
        assert len(at_cutoff) == 1
        assert at_cutoff[0]["wn_data_available"] == 1.0
        assert at_cutoff[0]["wn_forecast_hdd_5d_mean"] > 0.0

    # Cache hit skips BigQuery entirely
    with patch.object(global_cache, "get", return_value=res):
        cached_res = connector.fetch_all_hubs(target_init_time="2026-11-20 06:00:00 UTC")
        assert cached_res["hubs"]["Tulsa_OK"]["wn_data_available"] == 1.0
        assert len(fake_client.calls) == 1


def test_immature_live_vintage_stays_in_d1_cache_not_disk(tmp_path):
    vintages_file = tmp_path / "live_only.json"
    connector = WeatherNextConnector(vintages_path=str(vintages_file))
    now_utc = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
    live_init = datetime(2026, 12, 8, 6, 0, 0, tzinfo=timezone.utc).isoformat()

    payload = {
        "init_time": live_init,
        "hubs": {
            "baytown_houston": {
                "wn_forecast_hdd_5d_mean": 12.0,
                "wn_forecast_cdd_5d_mean": 0.0,
                "wn_freeze_tail_risk_5d": 0.0,
                "wn_temp_spread_5d": 8.0,
                "wn_wind_tail_risk_5d": 0.1,
                "wn_precip_tail_risk_5d": 0.05,
                "wn_data_available": 1.0,
            }
        },
    }

    with patch.object(global_cache, "get", return_value=[]), patch.object(
        global_cache, "set"
    ) as mock_set:
        written_to_disk = connector.save_vintage_record(payload, now_utc=now_utc)
        assert written_to_disk is False
        assert not vintages_file.exists()
        assert any(
            call_args.args and call_args.args[0] == "weathernext:v3:live_vintages"
            for call_args in mock_set.call_args_list
        )


def test_backfill_vintages_writes_multiple_days_idempotently(tmp_path, monkeypatch):
    monkeypatch.setenv("WEATHERNEXT_ENABLED", "1")
    vintages_file = tmp_path / "backfill_vintages.json"

    fake_rows = [
        {
            "init_time": datetime(2026, 11, 1, 0, 0, 0, tzinfo=timezone.utc),
            "hub_id": "baytown_houston",
            "mean_temp_k": 285.15,
            "min_p10_temp_k": 280.15,
            "mean_p10_temp_k": 282.15,
            "mean_p90_temp_k": 288.15,
            "max_wind_100m_p90_ms": 12.0,
            "max_precip_1hr_p90_m": 0.001,
        },
        {
            "init_time": datetime(2026, 11, 2, 0, 0, 0, tzinfo=timezone.utc),
            "hub_id": "baytown_houston",
            "mean_temp_k": 282.15,
            "min_p10_temp_k": 277.15,
            "mean_p10_temp_k": 279.15,
            "mean_p90_temp_k": 285.15,
            "max_wind_100m_p90_ms": 17.5,
            "max_precip_1hr_p90_m": 0.004,
        },
    ]
    fake_client = _FakeBQClient(rows=fake_rows, total_bytes_processed=22_000_000)
    connector = WeatherNextConnector(vintages_path=str(vintages_file), bq_client=fake_client)

    summary = connector.backfill_vintages("2026-11-01", "2026-11-02", chunk_days=7)
    assert summary["status"] == "SUCCESS"
    assert summary["days_written"] == 2
    assert summary["total_bytes_processed"] == 22_000_000

    # Re-running backfill must deduplicate cleanly
    connector.backfill_vintages("2026-11-01", "2026-11-02", chunk_days=7)
    records = json.loads(vintages_file.read_text(encoding="utf-8"))
    assert len(records) == 2


def test_unified_hub_registry_includes_corridors_and_metros():
    hubs = build_unified_hub_registry()
    assert "baytown_houston" in hubs
    assert "permian_midland" in hubs
    assert "Tulsa_OK" in hubs
    assert "Newark_DE" in hubs
