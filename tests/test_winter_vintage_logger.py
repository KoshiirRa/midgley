"""
Isolated unit tests for the winter weather & holiday travel bitemporal vintage logger.
"""

from src.winter_vintage_logger import (
    classify_winter_noaa_alerts,
    fetch_tsa_daily_throughput,
    get_vintages_as_of,
    log_daily_winter_vintages,
    parse_tsa_throughput_html,
    save_bitemporal_vintage_record,
)


def test_classify_winter_noaa_alerts_separates_supply_freeze_and_storm_demand():
    alerts = [
        {"area": "TX", "event": "Hard Freeze Warning", "headline": "Hard Freeze Warning for Upper Texas Coast"},
        {"area": "LA", "event": "Freeze Warning", "headline": "Freeze Warning for Baton Rouge"},
        {"area": "MN", "event": "Blizzard Warning", "headline": "Blizzard Warning for Twin Cities"},
        {"area": "IL", "event": "Winter Storm Warning", "headline": "Winter Storm Warning for Chicagoland"},
    ]
    res = classify_winter_noaa_alerts(alerts)
    assert res["supply_hub_freeze_alert_count"] == 2
    assert res["supply_hub_freeze_areas"] == ["LA", "TX"]
    assert res["local_winter_storm_alert_count"] == 2
    assert res["local_winter_storm_areas"] == ["IL", "MN"]


def test_parse_tsa_throughput_html():
    sample_html = """
    <table>
      <tr><td>11/25/2026</td><td>2,850,000</td><td>2,750,000</td></tr>
      <tr><td>11/24/2026</td><td>2,600,000</td><td>2,500,000</td></tr>
    </table>
    """
    rows = parse_tsa_throughput_html(sample_html)
    assert len(rows) == 2
    assert rows[0]["observation_date"] == "2026-11-25"
    assert rows[0]["traveler_throughput"] == 2850000
    assert rows[0]["prior_year_throughput"] == 2750000
    assert rows[0]["yoy_pct_change"] == 3.636


def test_bitemporal_vintage_save_dedupe_and_pit_query(tmp_path):
    vfile = str(tmp_path / "winter_vintages.json")
    rec_1 = {
        "observation_date": "2026-11-25",
        "as_of": "2026-11-26T12:00:00Z",
        "is_genuine_observation": True,
        "traveler_throughput": 2850000,
    }
    rec_2_future = {
        "observation_date": "2026-11-26",
        "as_of": "2026-11-27T12:00:00Z",
        "is_genuine_observation": True,
        "traveler_throughput": 1900000,
    }
    save_bitemporal_vintage_record(rec_1, vfile)
    save_bitemporal_vintage_record(rec_1, vfile)  # idempotent replay
    save_bitemporal_vintage_record(rec_2_future, vfile)

    pit = get_vintages_as_of("2026-11-26T23:59:59Z", vfile)
    assert len(pit) == 1
    assert pit[0]["observation_date"] == "2026-11-25"


def test_testing_mode_suppresses_network_calls(tmp_path, monkeypatch):
    monkeypatch.setenv("TESTING", "1")
    tsa = fetch_tsa_daily_throughput()
    assert tsa["status"] == "suppressed_testing"
    assert tsa["is_genuine_observation"] is False

    summary = log_daily_winter_vintages(
        weather_filepath=str(tmp_path / "w.json"),
        tsa_filepath=str(tmp_path / "t.json"),
    )
    assert summary["status"] == "suppressed_testing"
    assert summary["weather_logged"] is False
    assert summary["tsa_records_logged"] == 0
