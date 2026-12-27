import asyncio
import json
import os
os.environ["TESTING"] = "1"
import pytest
from fastapi.testclient import TestClient

import src.diesel_regional as dr
from src.api_server import app
from src.diesel_regional import (
    DIESEL_BASE_ANCHORS,
    ILLUSTRATIVE_BASE_ULSD_PRICE,
    UltraLowSulfurDieselForecastingAgent,
    compute_321_refining_crack_spread,
    compute_distillate_crack_spread,
    compute_distillate_gasoline_ratio,
    get_live_or_anchor_diesel_prices,
    run_daily_diesel_forecast_pipeline,
    simulate_diesel_shock,
)
from src.mcp_server import call_tool

client = TestClient(app)


def _forbid_side_effects(monkeypatch):
    """Fails immediately if any live lookup or benchmark/vintage/production write is invoked."""
    def _boom(name):
        def _inner(*args, **kwargs):
            raise AssertionError(f"Unexpected side effect called: {name}")
        return _inner

    monkeypatch.setattr(dr, "get_live_or_anchor_diesel_prices", _boom("get_live_or_anchor_diesel_prices"))
    monkeypatch.setattr(dr, "save_diesel_vintage_record", _boom("save_diesel_vintage_record"))
    import src.live_fuel_feed as lff
    monkeypatch.setattr(lff, "fetch_aaa_fuel_prices_all_grades", _boom("fetch_aaa_fuel_prices_all_grades"))
    import src.benchmark_updater as bu
    monkeypatch.setattr(bu, "save_historical_benchmark", _boom("save_historical_benchmark"))
    import src.prediction_logger as pl
    monkeypatch.setattr(pl, "log_predictions", _boom("log_predictions"))


def test_distillate_crack_spread_math():
    """Tests Distillate Crack Spread math."""
    crack = compute_distillate_crack_spread(2.850, 75.00)
    assert round(crack, 3) == 1.064


def test_321_refining_crack_spread_math():
    """Tests 3-2-1 refining crack margin formula."""
    margin = compute_321_refining_crack_spread(2.450, 2.850, 75.00)
    assert margin > 0.0


def test_distillate_gasoline_ratio():
    """Tests distillate to gasoline price ratio."""
    ratio = compute_distillate_gasoline_ratio(2.850, 2.450)
    assert ratio > 1.0


def test_live_diesel_unavailable_consistent_rest_and_mcp(monkeypatch):
    """REST and MCP live diesel calls return explicit unavailable without prices, spreads, or observation timestamps."""
    _forbid_side_effects(monkeypatch)

    resp_live = client.get("/api/v1/diesel/live")
    assert resp_live.status_code == 200
    rest_data = resp_live.json()

    mcp_res = asyncio.run(call_tool("get_live_diesel_prices", {}))
    assert len(mcp_res) == 1
    mcp_data = json.loads(mcp_res[0].text)

    for payload in (rest_data, mcp_data):
        assert payload["status"] == "unavailable"
        assert payload["available"] is False
        assert payload["is_simulation"] is False
        assert payload["observation_timestamp"] is None
        assert isinstance(payload["response_generated_at"], str) and payload["response_generated_at"]
        assert "timestamp" not in payload
        assert "futures" not in payload
        assert "retail_diesel_prices" not in payload
        serialized = json.dumps(payload)
        assert "2.85" not in serialized
        assert "75.0" not in serialized
        assert "2.45" not in serialized
        assert "distillate_crack_spread" not in serialized
        assert "refining_321_crack_spread" not in serialized

    assert rest_data["status"] == mcp_data["status"]
    assert rest_data["available"] == mcp_data["available"]
    assert rest_data["reason"] == mcp_data["reason"]
    assert rest_data["observation_timestamp"] == mcp_data["observation_timestamp"]


def test_ulsd_forecasting_agent_disabled_default_and_supplied(monkeypatch):
    """Direct agent disables synthetic Ridge fitting and returns unavailable for default and caller-supplied inputs."""
    _forbid_side_effects(monkeypatch)

    agent = UltraLowSulfurDieselForecastingAgent(alpha=10.0)
    with pytest.raises(RuntimeError, match="disabled"):
        agent.fit_model()

    default_res = agent.forecast_ulsd()
    supplied_res = agent.forecast_ulsd(
        rbob_price=3.100,
        ulsd_price=3.850,
        wti_price=92.00,
        eia_distillate_draw_mbbl=-2.5,
        hdd_index=22.0,
        live_retail_prices={"tulsa": 4.100},
    )

    for res in (default_res, supplied_res):
        assert res["status"] == "unavailable"
        assert res["available"] is False
        assert res["is_simulation"] is False
        assert res["wholesale_forecast"] is None
        assert res["regional_retail_calibrations"] is None
        assert isinstance(res["response_generated_at"], str) and res["response_generated_at"]
        assert "timestamp" not in res
        serialized = json.dumps(res)
        assert "predicted_5d_wholesale" not in serialized
        assert "predicted_pct_change" not in serialized
        assert "predicted_retail" not in serialized


def test_daily_diesel_pipeline_skips_production_writes(monkeypatch):
    """Daily diesel pipeline returns unavailable and writes zero production prediction records."""
    _forbid_side_effects(monkeypatch)

    res = run_daily_diesel_forecast_pipeline(rbob_price=2.450, ulsd_price=2.850, wti_price=75.00)
    assert res["status"] == "unavailable"
    assert res["available"] is False
    assert res["total_logged"] == 0
    assert res["logged_records"] == {}
    assert res["skipped_production_writes"] is True
    assert res["forecast"]["status"] == "unavailable"
    assert res["forecast"]["wholesale_forecast"] is None
    assert res["forecast"]["regional_retail_calibrations"] is None


def test_diesel_forecast_unavailable_rest_and_mcp(monkeypatch):
    """REST and MCP 5-day forecast endpoints return unavailable for default and caller-supplied prices."""
    _forbid_side_effects(monkeypatch)

    rest_default = client.get("/api/v1/diesel/forecast")
    assert rest_default.status_code == 200
    rest_supplied = client.get("/api/v1/diesel/forecast?rbob=2.450&ulsd=2.850&wti=75.00")
    assert rest_supplied.status_code == 200

    mcp_default = json.loads(asyncio.run(call_tool("get_diesel_forecast", {}))[0].text)
    mcp_supplied = json.loads(
        asyncio.run(call_tool("get_diesel_forecast", {"rbob": 3.05, "ulsd": 3.60, "wti": 88.0}))[0].text
    )

    for payload in (rest_default.json(), rest_supplied.json(), mcp_default, mcp_supplied):
        assert payload["status"] == "unavailable"
        assert payload["available"] is False
        assert payload["wholesale_forecast"] is None
        assert payload["regional_retail_calibrations"] is None
        serialized = json.dumps(payload)
        assert "predicted_5d_wholesale" not in serialized
        assert "predicted_pct_change" not in serialized


def test_simulate_diesel_shock_illustrative_and_supplied_provenance_no_side_effects(monkeypatch):
    """Counterfactual shock simulation labels EXPERIMENTAL_SIMULATION, tracks provenance, and avoids all side effects."""
    _forbid_side_effects(monkeypatch)

    # 1. Default illustrative baselines
    res_default = simulate_diesel_shock(scenario_key="colonial_line2_outage")
    assert res_default["status"] == "EXPERIMENTAL_SIMULATION"
    assert res_default["is_simulation"] is True
    assert res_default["is_counterfactual"] is True
    assert res_default["base_wholesale"] == ILLUSTRATIVE_BASE_ULSD_PRICE
    assert res_default["shocked_wholesale"] == 3.135
    assert res_default["shock_delta_gal"] == 0.285
    assert res_default["pct_impact"] == 10.0
    assert res_default["provenance"]["wholesale_baseline"] == "ILLUSTRATIVE_ANCHOR"
    assert res_default["provenance"]["retail_baseline"] == "ILLUSTRATIVE_ANCHOR"
    assert res_default["provenance"]["uses_live_retail_lookup"] is False
    assert res_default["provenance"]["writes_production_records"] is False
    assert res_default["shocked_regional_calibrations"]["tulsa"]["base_retail"] == DIESEL_BASE_ANCHORS["tulsa"]
    assert res_default["shocked_regional_calibrations"]["tulsa"]["baseline_provenance"] == "ILLUSTRATIVE_ANCHOR"

    # 2. Caller-supplied wholesale & retail baselines
    res_supplied = simulate_diesel_shock(
        scenario_key="northeast_polar_vortex",
        base_ulsd_price=3.400,
        retail_anchors={"tulsa": 3.900, "newark": 4.250},
    )
    assert res_supplied["status"] == "EXPERIMENTAL_SIMULATION"
    assert res_supplied["is_simulation"] is True
    assert res_supplied["base_wholesale"] == 3.400
    assert res_supplied["shocked_wholesale"] == 3.740
    assert res_supplied["shock_delta_gal"] == 0.340
    assert res_supplied["pct_impact"] == 10.0
    assert res_supplied["provenance"]["wholesale_baseline"] == "CALLER_SUPPLIED"
    assert res_supplied["provenance"]["retail_baseline"] == "CALLER_SUPPLIED"
    assert set(res_supplied["shocked_regional_calibrations"].keys()) == {"tulsa", "newark"}
    assert res_supplied["shocked_regional_calibrations"]["tulsa"]["shocked_retail"] == 4.240
    assert res_supplied["shocked_regional_calibrations"]["tulsa"]["baseline_provenance"] == "CALLER_SUPPLIED"


def test_api_and_mcp_diesel_simulate_endpoints(monkeypatch):
    """REST and MCP counterfactual diesel shock endpoints preserve shock math, provenance, and side-effect isolation."""
    _forbid_side_effects(monkeypatch)

    # REST default (illustrative)
    resp_default = client.get("/api/v1/diesel/simulate?scenario=colonial_line2_outage")
    assert resp_default.status_code == 200
    data_default = resp_default.json()
    assert data_default["status"] == "EXPERIMENTAL_SIMULATION"
    assert data_default["is_simulation"] is True
    assert data_default["shocked_wholesale"] == 3.135
    assert data_default["provenance"]["wholesale_baseline"] == "ILLUSTRATIVE_ANCHOR"
    assert data_default["provenance"]["retail_baseline"] == "ILLUSTRATIVE_ANCHOR"

    # REST caller-supplied wholesale + retail anchors
    anchors_json = json.dumps({"tulsa": 3.800, "oakland": 5.500})
    resp_supplied = client.get(
        "/api/v1/diesel/simulate",
        params={"scenario": "colonial_line2_outage", "base_ulsd": 3.000, "retail_anchors": anchors_json},
    )
    assert resp_supplied.status_code == 200
    data_supplied = resp_supplied.json()
    assert data_supplied["status"] == "EXPERIMENTAL_SIMULATION"
    assert data_supplied["is_simulation"] is True
    assert data_supplied["base_wholesale"] == 3.000
    assert data_supplied["shocked_wholesale"] == 3.285
    assert data_supplied["provenance"]["wholesale_baseline"] == "CALLER_SUPPLIED"
    assert data_supplied["provenance"]["retail_baseline"] == "CALLER_SUPPLIED"
    assert data_supplied["shocked_regional_calibrations"]["tulsa"]["shocked_retail"] == 4.085

    # REST invalid retail_anchors JSON -> HTTP 400
    resp_bad = client.get("/api/v1/diesel/simulate", params={"retail_anchors": "{bad-json"})
    assert resp_bad.status_code == 400

    # MCP default & caller-supplied
    mcp_default = json.loads(
        asyncio.run(call_tool("simulate_diesel_market_shock", {"scenario": "colonial_line2_outage"}))[0].text
    )
    assert mcp_default["status"] == "EXPERIMENTAL_SIMULATION"
    assert mcp_default["is_simulation"] is True
    assert mcp_default["provenance"]["wholesale_baseline"] == "ILLUSTRATIVE_ANCHOR"
    assert mcp_default["provenance"]["retail_baseline"] == "ILLUSTRATIVE_ANCHOR"

    mcp_supplied = json.loads(
        asyncio.run(
            call_tool(
                "simulate_diesel_market_shock",
                {
                    "scenario": "midwest_harvest_surge",
                    "base_ulsd": 3.250,
                    "retail_anchors": {"tulsa": 3.950},
                },
            )
        )[0].text
    )
    assert mcp_supplied["status"] == "EXPERIMENTAL_SIMULATION"
    assert mcp_supplied["is_simulation"] is True
    assert mcp_supplied["shocked_wholesale"] == 3.445
    assert mcp_supplied["provenance"]["wholesale_baseline"] == "CALLER_SUPPLIED"
    assert mcp_supplied["provenance"]["retail_baseline"] == "CALLER_SUPPLIED"
    assert mcp_supplied["shocked_regional_calibrations"]["tulsa"]["shocked_retail"] == 4.145


def test_diesel_dashboard_page_reflects_containment(tmp_path, monkeypatch):
    """Generated diesel dashboard page marks live feeds & 5-day forecast unavailable and labels simulation anchors."""
    import src.dashboard_generator as dg

    docs_dir = tmp_path / "docs"
    diesel_sub = docs_dir / "diesel"
    diesel_path = docs_dir / "diesel.html"
    diesel_sub_path = diesel_sub / "index.html"

    monkeypatch.setattr(dg, "DOCS_DIR", str(docs_dir))
    monkeypatch.setattr(dg, "DIESEL_SUB_DIR", str(diesel_sub))
    monkeypatch.setattr(dg, "DIESEL_PATH", str(diesel_path))
    monkeypatch.setattr(dg, "DIESEL_SUB_PATH", str(diesel_sub_path))

    dg.generate_diesel_page()

    html = diesel_path.read_text(encoding="utf-8")
    assert "Unavailable" in html
    assert "EXPERIMENTAL_SIMULATION" in html
    assert "is_simulation: true" in html
    assert "Illustrative" in html
    assert "$2.865" not in html
    assert "+0.53% Expected Uplift" not in html


def test_get_live_or_anchor_diesel_prices():
    """Tests dynamic retail diesel prices resolution."""
    prices = get_live_or_anchor_diesel_prices(use_live_feed=False)
    assert len(prices) == len(DIESEL_BASE_ANCHORS)
    for locale in DIESEL_BASE_ANCHORS:
        assert locale in prices
        assert prices[locale] > 0.0
