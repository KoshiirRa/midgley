import pytest
import os
import json
from src.nhc_hurricane import (
    NHCHurricaneConnector,
    save_nhc_vintage_record,
    get_nhc_vintages_as_of
)


def test_nhc_hurricane_connector_schema():
    connector = NHCHurricaneConnector()
    data = connector.fetch_active_hurricane_threats()
    assert isinstance(data, dict)
    assert "active_storms_count" in data
    assert "gulf_hurricane_active" in data
    assert "nhc_hurricane_threat_index" in data
    assert "nhc_gulf_refinery_exposure_score" in data
    assert "nhc_colonial_pipeline_risk_score" in data


def test_nhc_vintage_persistence(tmp_path):
    temp_file = str(tmp_path / "nhc_vintages.json")
    record = {
        "active_storms_count": 2,
        "gulf_hurricane_active": True,
        "nhc_hurricane_threat_index": 0.70,
        "nhc_gulf_refinery_exposure_score": 1.05
    }
    save_nhc_vintage_record(record, filepath=temp_file)
    assert os.path.exists(temp_file)

    loaded = get_nhc_vintages_as_of("2099-12-31", filepath=temp_file)
    assert loaded is not None
    assert loaded["nhc_hurricane_threat_index"] == 0.70
    assert loaded["gulf_hurricane_active"] is True


def test_nhc_central_atlantic_storm_deduplication(monkeypatch):
    """Regression test for Issue #774: multiple RSS advisories for a single
    distant Central Atlantic storm (e.g., Tropical Storm Fay AL062026) must
    count as 1 active storm, score 0.20 (not 1.0), and produce 0.0 Gulf
    refinery and Colonial Pipeline exposure."""
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Summary for Tropical Storm Fay (AT1/AL062026)</title>
        <description>Center of Fay located near 29.8, -41.2 over the Central Atlantic.</description>
      </item>
      <item>
        <title>Tropical Storm Fay Public Advisory Number 18</title>
        <description>Issued for AL062026 moving west over the Central Atlantic.</description>
      </item>
      <item>
        <title>Tropical Storm Fay Forecast Advisory Number 18</title>
        <description>AL062026 forecast track remains in the Central Atlantic.</description>
      </item>
      <item>
        <title>Tropical Storm Fay Discussion Number 18</title>
        <description>AL062026 discussion over open Atlantic waters.</description>
      </item>
    </channel></rss>"""

    class _FakeResp:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return rss_xml

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=5: _FakeResp())
    monkeypatch.setattr("src.nhc_hurricane.save_nhc_vintage_record", lambda *a, **kw: None)
    monkeypatch.setattr("src.nhc_hurricane.global_cache.get", lambda *a, **kw: None)
    monkeypatch.setattr("src.nhc_hurricane.global_cache.set", lambda *a, **kw: None)

    connector = NHCHurricaneConnector()
    res = connector.fetch_active_hurricane_threats()
    assert res["active_storms_count"] == 1
    assert res["gulf_hurricane_active"] is False
    assert res["nhc_hurricane_threat_index"] == 0.2
    assert res["nhc_gulf_refinery_exposure_score"] == 0.0
    assert res["nhc_colonial_pipeline_risk_score"] == 0.0
    assert len(res["active_advisories"]) == 4


def test_run_all_refresh_gulf_storm_vintages(monkeypatch):
    """Regression test for Issue #774: run_all.refresh_gulf_storm_vintages()
    invokes both NHCHurricaneConnector and BSEEShutInConnector once per run."""
    import run_all

    called = {"nhc": 0, "bsee": 0}

    def _fake_nhc(self, *a, **kw):
        called["nhc"] += 1
        return {"status": "SUCCESS", "active_storms_count": 0}

    def _fake_bsee(self, *a, **kw):
        called["bsee"] += 1
        return {"status": "SUCCESS", "bsee_gulf_oil_shutin_pct": 0.0}

    monkeypatch.setattr("src.nhc_hurricane.NHCHurricaneConnector.fetch_active_hurricane_threats", _fake_nhc)
    monkeypatch.setattr("src.bsee_shutins.BSEEShutInConnector.fetch_gulf_shutin_data", _fake_bsee)

    summary = run_all.refresh_gulf_storm_vintages()
    assert called["nhc"] == 1
    assert called["bsee"] == 1
    assert summary["nhc"]["status"] == "SUCCESS"
    assert summary["bsee"]["status"] == "SUCCESS"
