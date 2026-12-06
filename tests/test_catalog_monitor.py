"""
Unit tests for Developer Catalog Monitor & Cross-Repository Deduplication Engine (src/catalog_monitor.py).
Verifies that duplicate candidate issues are detected and suppressed across both midgley
and companion repositories (e.g., KoshiirRa/agentic-trading-robinhood).
"""

import os
import sys
import json
import pytest
from unittest.mock import patch, MagicMock

# Add project root to sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.catalog_monitor import (
    CATALOG_SOURCES,
    check_existing_issue,
    get_existing_issues_cache,
    clear_existing_issues_cache,
    extract_items_from_content,
    infer_issue_domain_labels,
    open_github_issue_for_item,
    evaluate_item_heuristic,
    evaluate_item_with_llm,
    run_catalog_monitors,
)


@pytest.fixture(autouse=True)
def reset_issues_cache():
    clear_existing_issues_cache()
    yield
    clear_existing_issues_cache()


def test_infer_issue_domain_labels():
    eval_res = {
        "category": "NOAA & Weather Intelligence",
        "target_component": "src/noaa_weather.py"
    }
    item = {
        "title": "AlphaFinch",
        "description": "Weather and hurricane radar feed",
        "url": "https://alphafinch.org"
    }
    labels = infer_issue_domain_labels(eval_res, item)
    assert "enhancement" in labels
    assert "data-ingestion" in labels


def test_check_existing_issue_exact_title():
    mock_issues = [
        {
            "number": 101,
            "title": "[Feature Request] Ingest FooTool (LLM & RAG Event Extraction)",
            "body": "Discovered candidate tool FooTool at https://footool.dev",
            "state": "OPEN",
            "repo": "KoshiirRa/midgley"
        }
    ]
    with patch("src.catalog_monitor.get_existing_issues_cache", return_value=mock_issues):
        # Exact title match
        assert check_existing_issue("[Feature Request] Ingest FooTool (LLM & RAG Event Extraction)", "https://other.dev") is True
        # Different title, non-matching
        assert check_existing_issue("[Feature Request] Ingest BarTool (General Infrastructure)", "https://bartool.dev") is False


def test_check_existing_issue_companion_repo_and_tool_name():
    mock_issues = [
        {
            "number": 54,
            "title": "[Feature Request] Ingest iPulse AI (LLM & RAG Event Extraction)",
            "body": "Discovered candidate tool iPulse AI at https://ipulseai.com",
            "state": "OPEN",
            "repo": "KoshiirRa/agentic-trading-robinhood"
        }
    ]
    with patch("src.catalog_monitor.get_existing_issues_cache", return_value=mock_issues):
        # Tool name match even if category differs
        assert check_existing_issue("[Feature Request] Ingest iPulse AI (Infrastructure)", "https://different-url.com", "iPulse AI") is True
        # Ingest tool name match extracted from title
        assert check_existing_issue("[Feature Request] Ingest iPulse AI (Quantitative Modeling)", "https://different-url.com") is True


def test_check_existing_issue_url_in_body():
    mock_issues = [
        {
            "number": 680,
            "title": "[Feature Request] Ingest gamma-seed (Security)",
            "body": "Candidate tool: **[gamma-seed](https://github.com/Timonkru/gamma-seed)**",
            "state": "CLOSED",
            "repo": "KoshiirRa/midgley"
        }
    ]
    with patch("src.catalog_monitor.get_existing_issues_cache", return_value=mock_issues):
        # URL in body match
        assert check_existing_issue("[Feature Request] Ingest DifferentName (Security)", "https://github.com/Timonkru/gamma-seed/") is True


def test_open_github_issue_skips_when_duplicate_exists():
    mock_issues = [
        {
            "number": 67,
            "title": "[Feature Request] Ingest MarginPad (Quantitative Time-Series Modeling)",
            "body": "Discovered MarginPad at https://marginpad.io/free-crypto-api/",
            "state": "OPEN",
            "repo": "KoshiirRa/agentic-trading-robinhood"
        }
    ]
    item = {
        "title": "MarginPad",
        "url": "https://marginpad.io/free-crypto-api/",
        "description": "Crypto futures and order books",
        "catalog_key": "public-apis"
    }
    eval_res = {
        "impact_score": 7.4,
        "category": "Quantitative Time-Series Modeling",
        "target_component": "src/models.py",
        "is_worthwhile": True,
        "reasoning": "High impact time series tool"
    }
    with patch("src.catalog_monitor.get_existing_issues_cache", return_value=mock_issues):
        url = open_github_issue_for_item(item, eval_res, dry_run=False)
        assert url == ""


def test_evaluate_item_heuristic_barred():
    apify_item = {
        "title": "Some Scraper",
        "url": "https://apify.com/actors/some-scraper",
        "description": "Scrapes stuff",
        "catalog_key": "awesome"
    }
    res = evaluate_item_heuristic(apify_item)
    assert res["is_worthwhile"] is False
    assert res["impact_score"] == 0.0


def test_extract_items_from_signal_lab_json():
    assert "signal-lab" in CATALOG_SOURCES
    assert CATALOG_SOURCES["signal-lab"].get("format") == "json"

    sample_payload = json.dumps({
        "schemaVersion": "1.0",
        "count": 3,
        "resources": [
            {
                "name": "EIA Open Data",
                "slug": "eia-open-data",
                "domain": "Energy",
                "category": "Commodities",
                "badge": "Free",
                "auth": "free API key",
                "providerUrl": "https://www.eia.gov/opendata/",
                "coverage": "US petroleum, gasoline, and refinery utilization series."
            },
            {
                "name": "EIA Duplicate",
                "providerUrl": "https://www.eia.gov/opendata",
                "coverage": "Duplicate URL without trailing slash should be deduped."
            },
            {
                "name": "Missing URL Entry",
                "coverage": "No URL provided"
            }
        ]
    })

    items = extract_items_from_content(sample_payload, "signal-lab")
    assert len(items) == 1
    assert items[0]["title"] == "EIA Open Data"
    assert items[0]["url"] == "https://www.eia.gov/opendata/"
    assert items[0]["catalog_key"] == "signal-lab"
    assert "Energy | Commodities | Free | auth: free API key" in items[0]["description"]
    assert "gasoline" in items[0]["description"]


def test_extract_items_from_signal_lab_invalid_json():
    items = extract_items_from_content("{not valid json", "signal-lab")
    assert items == []


@pytest.mark.parametrize(
    "item",
    [
        {
            "title": "Blockchain.com Charts and Stats API: Bitcoin network and market time series",
            "url": "https://www.blockchain.com/explorer/api/charts_api",
            "description": "[Financial | Crypto | Free | auth: none] Bitcoin hash-rate, mempool-size, market-price.",
            "catalog_key": "signal-lab",
        },
        {
            "title": "Port of Taichung anchorage-shift forecast (TIPC, XML)",
            "url": "https://port.taichung.gov.tw/xml",
            "description": "[Transport & Shipping | Free | auth: none] Forecast moves of vessels between anchorages and berths.",
            "catalog_key": "signal-lab",
        },
        {
            "title": "Ontario average weekly hog prices and hog margins from 1999",
            "url": "https://data.ontario.ca/hog",
            "description": "[Agriculture & Food | Free | auth: none] Weekly Ontario hog prices and market-hog margins.",
            "catalog_key": "signal-lab",
        },
        {
            "title": "Ontario agri-food value chain by commodity, 2012 to 2025",
            "url": "https://data.ontario.ca/agrifood",
            "description": "[Agriculture & Food | Free | auth: none] Annual GDP from grains and oilseeds to dairy.",
            "catalog_key": "signal-lab",
        },
        {
            "title": "Personal Property Securities Register (PPSR) statistics",
            "url": "https://afsa.gov.au/ppsr",
            "description": "[Money Flows | Free | auth: none] Monthly PPSR registrations by sector and channel.",
            "catalog_key": "signal-lab",
        },
        {
            "title": "HadSST.4 global sea-surface temperature anomaly, monthly from 1850",
            "url": "https://metoffice.gov.uk/hadsst4",
            "description": "[Weather | Free | auth: none] Monthly global sea-surface temperature anomalies from 1850.",
            "catalog_key": "signal-lab",
        },
        {
            "title": "New Mangalore Port Authority monthly traffic statistics",
            "url": "https://newmangaloreport.gov.in/statistics",
            "description": "[Transport & Shipping | Free | auth: none] Monthly PDF statements of commodity-wise cargo traffic.",
            "catalog_key": "signal-lab",
        },
        {
            "title": "Waitlyze",
            "url": "https://waitlyze.com",
            "description": "Open-source waitlist platform: launch pages, referral fraud checks, analytics | OAuth | HTTP",
            "catalog_key": "public-apis",
        },
        {
            "title": "Carbon Monitor China: monthly provincial CO2 emissions",
            "url": "https://carbonmonitor.org.cn",
            "description": "[Energy | Free | auth: none] Monthly estimates of CO2 emissions from fossil fuels and cement.",
            "catalog_key": "signal-lab",
        },
    ],
)
def test_evaluate_item_heuristic_rejects_out_of_scope_noise(item):
    res = evaluate_item_heuristic(item)
    assert res["is_worthwhile"] is False
    assert res["impact_score"] < 7.0


@pytest.mark.parametrize(
    "item,expected_category",
    [
        (
            {
                "title": "U.S. EIA Company Level Imports (EIA-814)",
                "url": "https://www.eia.gov/petroleum/imports/companylevel/",
                "description": "[Energy | Free | auth: none] Monthly US crude and petroleum product imports by port and receiving refinery.",
                "catalog_key": "signal-lab",
            },
            "Energy & Petroleum Data Feed",
        ),
        (
            {
                "title": "Port of Corpus Christi Executive Cargo Reports",
                "url": "https://portofcc.com/cargo-reports",
                "description": "[Transport & Shipping | Free | auth: none] Largest US crude-oil export port: tonnage by crude oil and refined products.",
                "catalog_key": "signal-lab",
            },
            "Energy & Petroleum Data Feed",
        ),
        (
            {
                "title": "NWS Climate Prediction Center weekly population-weighted heating degree days (NOAA)",
                "url": "https://www.cpc.ncep.noaa.gov/products/analysis_monitoring/cdus/degree_days/",
                "description": "[Weather | Free | auth: none] Weekly heating degree day totals for each US state and region.",
                "catalog_key": "signal-lab",
            },
            "NOAA & Weather Intelligence",
        ),
        (
            {
                "title": "Ontario wholesale gasoline and diesel prices against New York Harbor and Edmonton benchmarks",
                "url": "https://data.ontario.ca/wholesale-gas",
                "description": "[Energy | Free | auth: none] Daily wholesale gasoline and diesel prices vs New York Harbor spot prices.",
                "catalog_key": "signal-lab",
            },
            "Energy & Petroleum Data Feed",
        ),
        (
            {
                "title": "PetrolCast",
                "url": "https://petrolcast.example.com",
                "description": "Official fuel prices by country, with history, forecasts and their accuracy record | `apiKey` | Yes",
                "catalog_key": "public-apis",
            },
            "Energy & Petroleum Data Feed",
        ),
    ],
)
def test_evaluate_item_heuristic_accepts_core_domain_candidates(item, expected_category):
    res = evaluate_item_heuristic(item)
    assert res["is_worthwhile"] is True
    assert res["impact_score"] >= 7.0
    assert res["category"] == expected_category


def test_infer_issue_domain_labels_ignores_auth_none_metadata():
    item = {
        "title": "Port of Corpus Christi Executive Cargo Reports",
        "description": "[Transport & Shipping | Free | auth: none] Monthly crude oil and refined products exports.",
        "url": "https://portofcc.com/cargo-reports",
    }
    eval_res = evaluate_item_heuristic(item)
    labels = infer_issue_domain_labels(eval_res, item)
    assert "enhancement" in labels
    assert "data-ingestion" in labels
    assert "security" not in labels


def test_evaluate_item_with_llm_pre_filters_noise_without_calling_api(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-key")
    crypto_item = {
        "title": "CoinStats",
        "url": "https://coinstats.app",
        "description": "Crypto prices, market data, wallet balances and news",
        "catalog_key": "public-apis",
    }
    with patch("src.llm_gateway.create_gemini_client") as mock_client:
        res = evaluate_item_with_llm(crypto_item)
        assert res["is_worthwhile"] is False
        assert res["category"] == "Out of Scope"
        mock_client.assert_not_called()


def test_run_catalog_monitors_enforces_max_issues_per_run(monkeypatch, tmp_path):
    sample_catalog = json.dumps({
        "resources": [
            {
                "name": f"EIA Refinery Feed {idx}",
                "domain": "Energy",
                "badge": "Free",
                "auth": "none",
                "providerUrl": f"https://www.eia.gov/feed-{idx}",
                "coverage": "Daily US gasoline, diesel, crude oil, and refinery utilization prices.",
            }
            for idx in range(5)
        ]
    })
    fake_sources = {
        "signal-lab": {
            "url": "https://signal-lab.qdt.ai/catalog.json",
            "name": "Signal Lab",
            "format": "json",
        }
    }
    monkeypatch.setattr("src.catalog_monitor.CATALOG_SOURCES", fake_sources)
    monkeypatch.setattr(
        "src.catalog_monitor.load_catalog_state",
        lambda: {"version": "1.0", "last_scan": None, "known_urls": {"signal-lab": ["https://www.eia.gov/existing"]}},
    )
    monkeypatch.setattr("src.catalog_monitor.fetch_catalog_content", lambda url: sample_catalog)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    summary = run_catalog_monitors(dry_run=True, max_issues_per_run=2)
    assert summary["new_items_discovered"] == 5
    assert summary["worthwhile_items"] == 2
    assert summary["deferred_by_cap"] == 3
    assert len(summary["issues_created"]) == 2
