import os
import sys

# Ensure testing environment is active for isolation and speed
os.environ["TESTING"] = "1"

import pytest

# Add project root to sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.dashboard_generator import (
    generate_public_dashboard,
    INDEX_PATH,
    NATIONAL_PATH,
    TULSA_PATH,
    NEWARK_PATH,
    CINCINNATI_PATH,
    GREENVILLE_PATH,
    CHARLOTTE_PATH,
    PORT_ST_LUCIE_PATH,
    CHICAGO_PATH,
    CHICAGO_SUB_PATH,
    HOUSTON_PATH,
    HOUSTON_SUB_PATH,
    LOS_ANGELES_PATH,
    LOS_ANGELES_SUB_PATH,
    DENVER_PATH,
    DENVER_SUB_PATH,
    NEW_YORK_PATH,
    NEW_YORK_SUB_PATH,
    OAKLAND_PATH,
    BAYAREA_PATH,
    MATH_PATH,
    SOURCES_PATH,
    SOURCES_SUB_PATH,
    TELEMETRY_PATH,
    get_analytics_script,
    get_carto_basemap_url,
)


@pytest.fixture(autouse=True)
def _sync_isolated_dashboard_paths(monkeypatch):
    """Keep module-level path imports synchronized with conftest's tmp_path docs dir."""
    import src.dashboard_generator as dg

    for name in list(globals()):
        if (name.endswith("_PATH") or name.endswith("_DIR")) and hasattr(dg, name):
            monkeypatch.setitem(globals(), name, getattr(dg, name))


def test_dashboard_generation_and_math_katex():
    """Verify that generate_public_dashboard generates clean HTML files
    and that docs/math.html contains valid KaTeX markup without Python
    string escape character corruption.
    """
    # Execute public dashboard generation
    generate_public_dashboard()

    # Verify existence of all expected dashboard HTML files
    for path in [INDEX_PATH, NATIONAL_PATH, TULSA_PATH, NEWARK_PATH, CINCINNATI_PATH, GREENVILLE_PATH, CHARLOTTE_PATH, PORT_ST_LUCIE_PATH, CHICAGO_PATH, CHICAGO_SUB_PATH, HOUSTON_PATH, HOUSTON_SUB_PATH, LOS_ANGELES_PATH, LOS_ANGELES_SUB_PATH, DENVER_PATH, DENVER_SUB_PATH, NEW_YORK_PATH, NEW_YORK_SUB_PATH, OAKLAND_PATH, BAYAREA_PATH, MATH_PATH]:
        assert os.path.exists(path), f"Expected file does not exist: {path}"
        assert os.path.getsize(path) > 0, f"Generated file is empty: {path}"

    # Read generated docs/math.html content
    with open(MATH_PATH, "r", encoding="utf-8") as f:
        math_content = f.read()

    # Check for unwanted ASCII control characters in docs/math.html
    ctrl_chars = [
        ("\t", "Tab"),
        ("\f", "Formfeed"),
        ("\r", "Carriage Return"),
        ("\a", "Bell"),
        ("\b", "Backspace"),
    ]
    for char, name in ctrl_chars:
        count = math_content.count(char)
        assert count == 0, f"Found {count} unescaped '{name}' control character(s) in docs/math.html"

    # Verify presence of expected LaTeX macros in Sections 7, 8, 9, and 10
    expected_macros = [
        r"\text",
        r"\frac",
        r"\right",
        r"\alpha",
        r"\beta",
        r"\boldsymbol",
        r"\times",
    ]
    for macro in expected_macros:
        assert macro in math_content, f"Expected LaTeX macro '{macro}' not found in docs/math.html"

    # Verify specific equations in Sections 07, 08, 09, and 10
    assert r"\mathbf{V}_{\text{Finlight}, t}" in math_content
    assert r"\mathbf{M}_t = \mathbf{M}_{t-1} \cdot \exp\left(-\frac{\ln 2}{t_{1/2}}\right) + \mathbf{V}_t" in math_content
    assert r"\min_{\boldsymbol{\beta}}" in math_content
    assert r"T_{\text{CARB}}" in math_content


def test_oakland_and_bayarea_consistency():
    """Verify that Oakland and Bay Area base prices and labels are consistent
    across index.html, oakland.html, and bayarea.html without legacy hardcoded mismatches.
    """
    generate_public_dashboard()

    with open(INDEX_PATH, "r", encoding="utf-8") as f:
        index_html = f.read()
    with open(OAKLAND_PATH, "r", encoding="utf-8") as f:
        oakland_html = f.read()
    with open(BAYAREA_PATH, "r", encoding="utf-8") as f:
        bayarea_html = f.read()

    # Ensure no legacy hardcoded $4.95, $5.05, or $5.12 mismatch strings exist in generated pages
    assert "($4.950/gal base)" not in oakland_html
    assert "Oakland, CA Retail ($4.95 base)" not in oakland_html
    assert "Oakland / East Bay ($4.95 base)" not in bayarea_html
    assert "SF Bay Area 9-County Avg ($5.05 base)" not in bayarea_html
    assert "San Francisco ($5.12 base)" not in bayarea_html

    # Check that sub-locale 5-day model targets and breakdown matrix table exist in bayarea.html
    assert "San Francisco Metro" in bayarea_html
    assert "San Jose / Silicon Valley" in bayarea_html
    assert "North Bay / Solano" in bayarea_html
    assert "5-Day Target:" in bayarea_html
    assert "NorCal Sub-Locale Quantitative Model Forecasts" in bayarea_html
    assert "Primary Logistics & Tax Overhead Driver" in bayarea_html


def test_katex_mobile_responsive_css():
    """Verify that responsive KaTeX mobile CSS rules and overflow-x container protection
    are injected across all generated HTML dashboard pages.
    """
    generate_public_dashboard()

    page_paths = [
        INDEX_PATH,
        NATIONAL_PATH,
        TULSA_PATH,
        NEWARK_PATH,
        CINCINNATI_PATH,
        BAYAREA_PATH,
        MATH_PATH,
    ]

    for path in page_paths:
        assert os.path.exists(path), f"Page missing: {path}"
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()

        assert ".katex-display" in content, f"Missing .katex-display CSS in {path}"
        assert "overflow-x: auto" in content, f"Missing overflow-x: auto in {path}"
        assert "@media (max-width: 640px)" in content, f"Missing mobile breakpoint in {path}"

    # Verify regional rack margin cards contain overflow-x protection
    with open(NEWARK_PATH, "r", encoding="utf-8") as f:
        newark_html = f.read()
        assert "overflow-x-auto" in newark_html

    with open(TULSA_PATH, "r", encoding="utf-8") as f:
        tulsa_html = f.read()
        assert "overflow-x-auto" in tulsa_html

    with open(CINCINNATI_PATH, "r", encoding="utf-8") as f:
        cin_html = f.read()
        assert "overflow-x-auto" in cin_html


def test_last_run_intelligence_audit_card_daily_batch(tmp_path):
    """Verifies that the audit card renders properly for a scheduled daily batch run state."""
    import json
    import pandas as pd
    from src.dashboard_generator import (
        parse_last_run_intelligence,
        build_last_run_audit_card_html
    )

    hist_file = tmp_path / "prediction_history.csv"
    df = pd.DataFrame([{
        "log_timestamp": "2026-08-26 02:00:00",
        "forecast_target_date": "2026-08-31",
        "region": "National",
        "model_version": "v1.4-Finlight-Ridge",
        "run_type": "DAILY_BATCH",
        "headline_trigger": "",
        "current_base_price": 3.184,
        "predicted_5d_price": 3.077,
        "predicted_direction": "DOWN",
        "actual_5d_price": None,
        "actual_direction": "",
        "error_dollars": None,
        "directional_hit": None
    }])
    df.to_csv(hist_file, index=False)

    intraday_file = tmp_path / "intraday_events.json"
    with open(intraday_file, "w", encoding="utf-8") as f:
        json.dump([], f)

    audit_data = parse_last_run_intelligence(history_path=str(hist_file), intraday_path=str(intraday_file))
    assert audit_data["run_type"] == "DAILY_BATCH"
    assert audit_data["headline_trigger"] == ""

    card_html = build_last_run_audit_card_html(audit_data)
    assert "Last Run Intelligence & Impact Audit" in card_html
    assert "Daily Forecast Batch Execution" in card_html
    assert "DAILY_BATCH" in card_html
    assert "Supply Disruption Score" in card_html
    assert "Prediction Revisions Delta" in card_html
    assert "Technical Analysis" in card_html
    assert "Simple Summary" in card_html
    assert "Headline Impact Feeds" in card_html
    assert "href=" in card_html


def test_last_run_intelligence_audit_card_intraday_anomaly(tmp_path):
    """Verifies that the audit card renders properly for an intraday anomaly shock revision state."""
    import json
    import pandas as pd
    from src.dashboard_generator import (
        parse_last_run_intelligence,
        build_last_run_audit_card_html
    )

    hist_file = tmp_path / "prediction_history.csv"
    df = pd.DataFrame([{
        "log_timestamp": "2026-08-26 12:30:00",
        "forecast_target_date": "2026-08-31",
        "region": "National",
        "model_version": "v1.4-Finlight-Intraday",
        "run_type": "INTRADAY_REVISION",
        "headline_trigger": "Canada Announces Retaliatory Tariffs as Trade War Escalates",
        "current_base_price": 3.184,
        "predicted_5d_price": 3.250,
        "predicted_direction": "UP",
        "actual_5d_price": None,
        "actual_direction": "",
        "error_dollars": None,
        "directional_hit": None
    }])
    df.to_csv(hist_file, index=False)

    intraday_file = tmp_path / "intraday_events.json"
    events = [{
        "timestamp": "2026-08-26T12:30:00",
        "headline": "Canada Announces Retaliatory Tariffs as Trade War Escalates",
        "source": "Webhook",
        "url": "https://news.google.com/articles/tariffs_123",
        "is_anomaly": True,
        "scores": {
            "geopolitical_risk": 0.85,
            "supply_disruption": 0.75,
            "demand_sentiment": 0.0,
            "opec_action": 0.0,
            "overall_price_pressure": 0.52
        }
    }]
    with open(intraday_file, "w", encoding="utf-8") as f:
        json.dump(events, f)

    audit_data = parse_last_run_intelligence(history_path=str(hist_file), intraday_path=str(intraday_file))
    assert audit_data["run_type"] == "INTRADAY_REVISION"
    assert "Retaliatory Tariffs" in audit_data["headline_trigger"]
    assert audit_data["scores"]["supply_disruption"] == 0.75

    card_html = build_last_run_audit_card_html(audit_data)
    assert "Last Run Intelligence & Impact Audit" in card_html
    assert "Intraday Anomaly Shock" in card_html
    assert "INTRADAY_REVISION" in card_html
    assert "Canada Announces Retaliatory Tariffs" in card_html
    assert "0.75" in card_html  # Supply disruption score
    assert "0.52" in card_html  # Price pressure score
    assert "Technical Analysis" in card_html
    assert "Simple Summary" in card_html
    assert "Exogenous supply disruption (0.75)" in card_html
    assert "Breaking news shows gas supply problems" in card_html
    assert "https://news.google.com/search?q=" in card_html

    # Verify all modeled regions and trend arrow indicators exist in Column 3
    modeled_names = ["National Wholesale", "Tulsa, OK Retail", "Newark, DE Retail", "Cincinnati, OH/KY", "Greenville, NC Retail", "Charlotte, NC Retail", "Oakland, CA Retail", "SF Bay Area Region"]
    for reg_name in modeled_names:
        assert reg_name in card_html, f"Region name '{reg_name}' missing from audit card HTML"

    assert "fa-arrow-" in card_html, "Trend arrow icon missing from audit card HTML"


def test_last_run_intelligence_audit_card_fallback_on_missing_files(tmp_path):
    """Verifies that parse_last_run_intelligence and build_last_run_audit_card_html execute cleanly
    with fallback defaults when history or intraday event files do not exist.
    """
    from src.dashboard_generator import (
        parse_last_run_intelligence,
        build_last_run_audit_card_html
    )

    non_existent_history = str(tmp_path / "non_existent_history.csv")
    non_existent_intraday = str(tmp_path / "non_existent_intraday.json")

    audit_data = parse_last_run_intelligence(history_path=non_existent_history, intraday_path=non_existent_intraday)
    assert audit_data["run_type"] == "DAILY_BATCH"
    assert audit_data["headline_trigger"] == ""
    assert "supply_disruption" in audit_data["scores"]

    card_html = build_last_run_audit_card_html(audit_data)
    assert "Last Run Intelligence & Impact Audit" in card_html
    assert "Daily Forecast Batch Execution" in card_html
    assert '<a href="technical_breakdown.html"' in card_html


def test_generate_technical_breakdown_file(tmp_path):
    """Verifies that generate_technical_breakdown_file creates HTML and MD breakdown reports
    with exact substituted numerical values for all variables.
    """
    import json
    from src.dashboard_generator import (
        parse_last_run_intelligence,
        build_last_run_audit_card_html,
        generate_technical_breakdown_file
    )

    audit_data = {
        "run_type": "INTRADAY_REVISION",
        "headline_trigger": "OPEC Emergency Production Cut Announced",
        "log_timestamp": "2026-08-28 14:00:00",
        "scores": {
            "supply_disruption": 0.80,
            "overall_price_pressure": 0.52,
            "geopolitical_risk": 0.80,
            "demand_sentiment": 0.00,
            "opec_action": 0.50
        },
        "decay_half_life": 5.0,
        "headline_items": [{"headline": "OPEC Emergency Production Cut Announced", "url": "https://news.google.com", "source": "Reuters"}],
        "region_deltas": [
            {"key": "National", "name": "National Wholesale", "base_price": 3.184, "predicted_price": 3.250, "delta": 0.066, "pct_change": 2.07},
            {"key": "Tulsa_OK", "name": "Tulsa, OK Retail", "base_price": 3.890, "predicted_price": 3.780, "delta": -0.110, "pct_change": -2.83}
        ]
    }

    docs_dir = str(tmp_path / "docs")
    generate_technical_breakdown_file(audit_data, docs_dir=docs_dir)

    html_file = tmp_path / "docs" / "technical_breakdown.html"
    md_file = tmp_path / "docs" / "technical_breakdown.md"

    assert html_file.exists()
    assert md_file.exists()

    html_text = html_file.read_text(encoding="utf-8")
    md_text = md_file.read_text(encoding="utf-8")

    assert "Full Technical Analysis & Specific-Run Math Audit" in html_text
    assert "0.80" in html_text
    assert "0.52" in html_text
    assert "0.4000" in html_text
    assert "$3.250/gal" in html_text
    assert "OPEC Emergency Production Cut Announced" in html_text

    assert "Midgley LLM Energy Price Forecasting Engine" in md_text
    assert "- **Supply Disruption Score ($S$):** `0.80`" in md_text
    assert "$M_5 = 0.8000 \\times 0.50000 = 0.4000$" in md_text

    # Verify JSON payload exports in docs/runs/
    latest_json = tmp_path / "docs" / "runs" / "latest.json"
    index_json = tmp_path / "docs" / "runs" / "index.json"

    assert latest_json.exists()
    assert index_json.exists()

    payload_data = json.loads(latest_json.read_text(encoding="utf-8"))
    assert payload_data["factor_scores"]["supply_disruption"] == 0.80
    assert payload_data["decay_math"]["m5"] == 0.4000
    assert payload_data["primary_trigger"] == "OPEC Emergency Production Cut Announced"

    card_html = build_last_run_audit_card_html(audit_data)
    assert '<a href="technical_breakdown.html"' in card_html
    assert "Technical Analysis" in card_html


def test_cloudflare_analytics_injection():
    """Verify Option A environment isolation for Cloudflare Web Analytics:
    - Returns empty string when CLOUDFLARE_ANALYTICS_TOKEN is not in os.environ.
    - Emits beacon script tag when CLOUDFLARE_ANALYTICS_TOKEN is provided.
    - Verified that generated HTML files omit analytics when token is unset.
    """
    # 1. When token is missing from environment
    old_env = os.environ.pop("CLOUDFLARE_ANALYTICS_TOKEN", None)
    try:
        script_out = get_analytics_script()
        assert script_out == "", "Expected empty string when CLOUDFLARE_ANALYTICS_TOKEN is unset"

        # Generate dashboard without token and verify HTML files have no analytics script
        generate_public_dashboard()
        with open(INDEX_PATH, "r", encoding="utf-8") as f:
            index_content = f.read()
        assert "beacon.min.js" not in index_content

        # 2. When token is present in environment
        test_token = "test_cf_token_xyz987"
        os.environ["CLOUDFLARE_ANALYTICS_TOKEN"] = test_token
        script_out = get_analytics_script()
        assert "beacon.min.js" in script_out
        assert f'"token": "{test_token}"' in script_out

        # Generate dashboard with token and verify HTML index contains analytics script
        generate_public_dashboard()
        with open(INDEX_PATH, "r", encoding="utf-8") as f:
            index_with_analytics = f.read()
        assert "beacon.min.js" in index_with_analytics
        assert f'"token": "{test_token}"' in index_with_analytics

    finally:
        # Restore environment
        if old_env is not None:
            os.environ["CLOUDFLARE_ANALYTICS_TOKEN"] = old_env
        else:
            os.environ.pop("CLOUDFLARE_ANALYTICS_TOKEN", None)


def test_carto_basemap_url_resolution_and_sanitization(monkeypatch):
    """Verify CARTO basemap tile URL resolution, credential sanitization, and custom override:
    - Default keyless URL when neither CARTO_API_KEY nor CARTO_CLIENT_ID is set.
    - Appends ?key=<safe_param> when CARTO_API_KEY is configured.
    - Sanitizes special/malicious characters to prevent header or query injection.
    - Prioritizes MIDGLEY_BASEMAP_TILE_URL override when present.
    - Confirms generated docs/index.html and docs/telemetry.html embed the configured URL.
    """
    # 1. Unset environment variables -> default CARTO dark_all
    monkeypatch.delenv("CARTO_API_KEY", raising=False)
    monkeypatch.delenv("CARTO_CLIENT_ID", raising=False)
    monkeypatch.delenv("MIDGLEY_BASEMAP_TILE_URL", raising=False)
    url = get_carto_basemap_url()
    assert url == "https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png"

    # 2. CARTO_API_KEY provided -> appends ?key=
    test_param = "carto_test_client_key_99"
    monkeypatch.setenv("CARTO_API_KEY", test_param)
    url_with_key = get_carto_basemap_url()
    assert url_with_key == f"https://{{s}}.basemaps.cartocdn.com/dark_all/{{z}}/{{x}}/{{y}}{{r}}.png?key={test_param}"

    # 3. Special characters stripped (preserving alphanumeric, dash, underscore)
    monkeypatch.setenv("CARTO_API_KEY", "carto_safe-123!@#$%^&*()_+=<>?/")
    url_sanitized = get_carto_basemap_url()
    assert url_sanitized == "https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png?key=carto_safe-123_"

    # 4. CARTO_CLIENT_ID alternative variable
    monkeypatch.delenv("CARTO_API_KEY", raising=False)
    monkeypatch.setenv("CARTO_CLIENT_ID", "carto_client_alt_456")
    url_alt = get_carto_basemap_url()
    assert url_alt == "https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png?key=carto_client_alt_456"

    # 5. MIDGLEY_BASEMAP_TILE_URL custom override takes precedence
    custom_tile = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
    monkeypatch.setenv("MIDGLEY_BASEMAP_TILE_URL", custom_tile)
    url_custom = get_carto_basemap_url()
    assert url_custom == custom_tile

    # 6. Integration: generate_public_dashboard() with CARTO_API_KEY embeds key in docs/index.html and docs/telemetry.html
    monkeypatch.delenv("MIDGLEY_BASEMAP_TILE_URL", raising=False)
    monkeypatch.delenv("CARTO_CLIENT_ID", raising=False)
    monkeypatch.setenv("CARTO_API_KEY", test_param)
    generate_public_dashboard()

    with open(INDEX_PATH, "r", encoding="utf-8") as f:
        index_html = f.read()
    assert f"?key={test_param}" in index_html

    with open(TELEMETRY_PATH, "r", encoding="utf-8") as f:
        telemetry_html = f.read()
    assert f"?key={test_param}" in telemetry_html


def test_all_regional_dashboard_pages_have_dedicated_driver_cards():
    """Verify Issue #35: Ensure that ALL localized regional public web dashboard pages
    (Tulsa, Newark, Cincinnati, Greenville, Charlotte, Oakland, and Bay Area)
    display dedicated visual cards detailing their unique regional econometric drivers,
    refining logistics, tax structures, and physical delivery hub dynamics.
    """
    generate_public_dashboard()

    regional_paths = [
        TULSA_PATH,
        NEWARK_PATH,
        CINCINNATI_PATH,
        CHARLOTTE_PATH,
        BAYAREA_PATH,
    ]

    for path in regional_paths:
        assert os.path.exists(path), f"Regional page missing: {path}"
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()

        # Check for dedicated visual card header section
        assert "Regional Econometric Drivers & Physical Infrastructure Factors" in content, (
            f"Missing dedicated driver & infrastructure card header in {path}"
        )


def test_issue_154_dom_xss_sanitization(tmp_path):
    """Verify Issue #154: Ensure that generated technical breakdown reports sanitize DOM inputs,
    avoid unsafe .innerHTML assignments, use encodeURIComponent in switchRun(), and HTML-escape
    headline triggers and bulletins.
    """
    from src.dashboard_generator import generate_technical_breakdown_file

    audit_data = {
        "run_type": "INTRADAY_REVISION",
        "headline_trigger": "<script>alert('xss_trigger')</script>",
        "log_timestamp": "2026-08-30 20:00:00",
        "scores": {
            "supply_disruption": 0.50,
            "overall_price_pressure": 0.20,
            "geopolitical_risk": 0.10,
            "demand_sentiment": 0.00,
            "opec_action": 0.00
        },
        "decay_half_life": 5.0,
        "headline_items": [
            {
                "headline": "<b>Refinery Outage</b> <img src=x onerror=alert(1)>",
                "url": "https://example.com/test?q=<script>",
                "source": "<b>Test_Source</b>"
            }
        ],
        "region_deltas": [
            {"key": "Tulsa_OK", "name": "Tulsa & Metro <OK>", "base_price": 3.89, "predicted_price": 3.75, "delta": -0.14, "pct_change": -3.6}
        ]
    }

    docs_dir = str(tmp_path / "docs")
    generate_technical_breakdown_file(audit_data, docs_dir=docs_dir)

    html_file = tmp_path / "docs" / "technical_breakdown.html"
    assert html_file.exists()

    content = html_file.read_text(encoding="utf-8")

    # 1. Verify no unsafe innerHTML = '' DOM sink exists
    assert "sel.innerHTML = '';" not in content
    assert "sel.replaceChildren()" in content

    # 2. Verify encodeURIComponent is used in switchRun
    assert "encodeURIComponent(runId)" in content

    # 3. Verify HTML-escaping of un-sanitized triggers and news bulletins
    assert "<script>alert('xss_trigger')</script>" not in content
    assert "&lt;script&gt;alert(&#x27;xss_trigger&#x27;)&lt;/script&gt;" in content

    assert "<b>Refinery Outage</b>" not in content
    assert "&lt;b&gt;Refinery Outage&lt;/b&gt;" in content

    assert "&lt;b&gt;Test_Source&lt;/b&gt;" in content


def test_feature_attribution_card_in_regional_pages():
    """Verify that all regional model pages contain the Component-Level Feature Attribution card."""
    generate_public_dashboard()

    pages = [INDEX_PATH, NATIONAL_PATH, TULSA_PATH, NEWARK_PATH, CINCINNATI_PATH, CHARLOTTE_PATH, BAYAREA_PATH]

    for p in pages:
        with open(p, "r", encoding="utf-8") as f:
            html = f.read()
        assert "Component-Level Feature Attribution & Driver Breakdown" in html, f"Missing feature attribution card in {p}"
        assert "Executive Model Attribution Summary:" in html, f"Missing attribution summary in {p}"
        assert "Model Share Weight" in html, f"Missing model share weight in {p}"


def test_scoreboard_section_in_index_html():
    """Verify that index.html contains the Realized-vs-Predicted Rolling Scoreboard section."""
    generate_public_dashboard()

    with open(INDEX_PATH, "r", encoding="utf-8") as f:
        html = f.read()

    assert "Realized-vs-Predicted Rolling Model Scoreboard" in html
    assert "MLOps Continuous Performance Scoreboard" in html
    assert "Regional Accuracy Matrix" in html
    assert "Recent Completed Forecast Evaluations" in html


def test_hubs_map_section_in_index_html():
    """Verify that index.html contains the interactive modeled price hubs map section (Issue #646)."""
    from src.dashboard_generator import generate_public_dashboard, INDEX_PATH, build_hubs_map_data
    from src.locations.specs import get_canonical_region_specs

    generate_public_dashboard()

    with open(INDEX_PATH, "r", encoding="utf-8") as f:
        html = f.read()

    # Verify Map Container and Accessibility attributes
    assert 'id="hubsMap"' in html
    assert 'role="region"' in html
    assert 'aria-label="Modeled Fuel Price Hubs Geographic Map"' in html
    assert 'Geographic Model Footprint &amp; Modeled Price Hubs' in html

    # Verify Leaflet and Carto tile script/styles
    assert 'leaflet@1.9.4/dist/leaflet.css' in html
    assert 'leaflet@1.9.4/dist/leaflet.js' in html
    assert 'basemaps.cartocdn.com/dark_all' in html

    # Verify territory preset navigation buttons
    assert 'btnViewConus' in html
    assert 'btnViewPacific' in html
    assert 'btnViewCaribbean' in html
    assert 'btnViewAll' in html

    # Verify data points contain all 18 canonical regions + National benchmark
    specs = get_canonical_region_specs()
    assert len(specs) == 18
    for spec in specs:
        assert f'"{spec.slug}"' in html, f"Missing slug {spec.slug} in map dataset"

    assert '"national"' in html, "Missing national benchmark in map dataset"


def test_get_release_badge_dynamic_version(monkeypatch):
    """Verify that get_release_badge dynamically uses package version and branch env vars."""
    from src.dashboard_generator import get_release_badge
    from src import __version__

    # Test dev branch default
    monkeypatch.setenv("MIDGLEY_BRANCH", "dev")
    badge_dev = get_release_badge()
    assert f"Dev Branch v{__version__}-dev" in badge_dev
    assert "amber-500" in badge_dev

    # Test main branch release
    monkeypatch.setenv("MIDGLEY_BRANCH", "main")
    badge_main = get_release_badge()
    assert f"Release v{__version__}" in badge_main
    assert "orange-500" in badge_main

    # Test custom MIDGLEY_VERSION override
    monkeypatch.setenv("MIDGLEY_VERSION", "0.5.0")
    badge_custom = get_release_badge()
    assert "Release v0.5.0" in badge_custom


def test_dynamic_trend_badges_rendering():
    """Verify Issue #207: Ensure that regional dashboard HTML pages render
    dynamic trend percentage badges calculated from (predicted - base) / base * 100.0,
    rather than static hardcoded trend strings (e.g. '-3.0% Projected Trend').
    """
    generate_public_dashboard()

    all_regional_paths = [
        NATIONAL_PATH,
        TULSA_PATH,
        NEWARK_PATH,
        CINCINNATI_PATH,
        CHARLOTTE_PATH,
        BAYAREA_PATH,
    ]

    single_trend_paths = [
        NATIONAL_PATH,
        TULSA_PATH,
        NEWARK_PATH,
        CHARLOTTE_PATH,
    ]

    for path in all_regional_paths:
        assert os.path.exists(path), f"Page missing: {path}"
        with open(path, "r", encoding="utf-8") as f:
            html = f.read()

        # Verify un-substituted template placeholders are never present in generated HTML
        assert "{{NAT_TREND_TEXT}}" not in html, f"Unplaced template token found in {path}"
        assert "{{TULSA_TREND_TEXT}}" not in html, f"Unplaced template token found in {path}"
        assert "{{NEWARK_TREND_TEXT}}" not in html, f"Unplaced template token found in {path}"

    for path in single_trend_paths:
        with open(path, "r", encoding="utf-8") as f:
            html = f.read()
        # Verify dynamic badge structure with % Projected Trend exists on single-region pages
        assert "% Projected Trend" in html, f"Missing dynamic '% Projected Trend' badge in {path}"

    # Verify Oakland redirect and Bay Area target card
    with open(OAKLAND_PATH, "r", encoding="utf-8") as f:
        oak_html = f.read()
        assert "bayarea.html" in oak_html

    with open(BAYAREA_PATH, "r", encoding="utf-8") as f:
        bay_html = f.read()
        assert "5-Day Target:" in bay_html
        assert "%" in bay_html


def test_unlogged_regions_delta_preservation(monkeypatch, tmp_path):
    """Verify Issue #208: Ensure that when live prices update for unlogged regions,
    prices_map preserves the initial model delta (pred = base + delta)
    so forecast targets move in sync with live base price updates,
    preventing artificial trend drops.
    """
    empty_csv = tmp_path / "empty_history.csv"
    monkeypatch.setattr("src.dashboard_generator.HISTORY_CSV_PATH", str(empty_csv))

    def mock_fetch(region, use_cache=True):
        live_prices = {
            'Tulsa_OK': {'price': 3.614},
            'Cincinnati_OH': {'price': 3.916},
            'Cincinnati_KY': {'price': 3.952},
            'Port_St_Lucie_FL': {'price': 3.949},
        }
        return live_prices.get(region, None)

    import src.live_fuel_feed as lff
    monkeypatch.setattr(lff, "fetch_live_metro_retail_price", mock_fetch)

    generate_public_dashboard()

    with open(CINCINNATI_PATH, "r", encoding="utf-8") as f:
        cin_html = f.read()

    assert "$3.916" in cin_html
    assert any(p in cin_html for p in ["$3.904", "$3.862", "$3.832", "$3.822", "$3.816", "$3.885"])
    assert "-14.5%" not in cin_html
    assert "-18.4%" not in cin_html


def test_math_weather_vulnerability_matrix_all_regions():
    """Verify that docs/math.html Section 03 contains Equation 3.1 terms
    and NOAA NWS zone codes for all 7 active regional metro hubs.
    """
    generate_public_dashboard()

    with open(MATH_PATH, "r", encoding="utf-8") as f:
        math_html = f.read()

    # Verify Equation 3.1 includes all 7 regional metros and national basins
    expected_weather_terms = [
        r"\mathbf{W}_{\text{National Basins}}",
        r"\mathbf{W}_{\text{Tulsa}}",
        r"\mathbf{W}_{\text{Newark}}",
        r"\mathbf{W}_{\text{Cincinnati}}",
        r"\mathbf{W}_{\text{Greenville}}",
        r"\mathbf{W}_{\text{Charlotte}}",
        r"\mathbf{W}_{\text{Oakland}}",
        r"\mathbf{W}_{\text{Port St. Lucie}}",
    ]
    for term in expected_weather_terms:
        assert term in math_html, f"Expected weather term '{term}' not found in docs/math.html"

    # Verify all localized NOAA NWS zone codes are documented in Section 03
    expected_zone_codes = [
        "OKZ060",
        "OKZ066",
        "DEZ001",
        "OHZ077",
        "NCZ081",
        "NCZ071",
        "CAZ508",
        "CAZ511",
        "FLZ147",
    ]
    for zone in expected_zone_codes:
        assert zone in math_html, f"Expected NOAA zone code '{zone}' not found in docs/math.html"


def test_math_maritime_chokepoints_and_inland_waterways_all_regions():
    """Verify that docs/math.html Section 04 contains Equation 4.1 terms
    and comprehensive physical descriptions for Global Chokepoints,
    Inland River Barging (Cincinnati, Tulsa), and Coastal Waterborne Terminals
    (Newark, Port St. Lucie, Oakland, Greenville).
    """
    generate_public_dashboard()

    with open(MATH_PATH, "r", encoding="utf-8") as f:
        math_html = f.read()

    # Verify Equation 4.1 terms
    expected_equation_terms = [
        r"\Delta P_{\text{freight}, r}",
        r"\text{Index}_{\text{barge}}",
        r"\Delta \text{Margin}_{\text{waterborne}, r}",
    ]
    for term in expected_equation_terms:
        assert term in math_html, f"Expected maritime equation term '{term}' not found in docs/math.html"

    # Verify Global Strategic Chokepoints
    assert "Strait of Hormuz" in math_html
    assert "Suez Canal" in math_html
    assert "Bab-el-Mandeb" in math_html
    assert "Venezuela Orinoco" in math_html

    # Verify Inland River Barging Corridors (Cincinnati & Tulsa)
    assert "Cairo, IL" in math_html
    assert "07032000" in math_html  # Memphis gage
    assert "Markland Locks" in math_html
    assert "Catlettsburg" in math_html
    assert "MKARNS" in math_html
    assert "Port of Catoosa" in math_html

    # Verify Coastal Waterborne Terminals (Newark, Florida, Bay Area, Eastern NC)
    assert "Delaware Bay" in math_html
    assert "C&amp;D Canal" in math_html
    assert "Delmarva Peninsula" in math_html
    assert "Straits of Florida" in math_html
    assert "Port Everglades" in math_html
    assert "Port Canaveral" in math_html
    assert "Carquinez Strait" in math_html
    assert "Port of Wilmington" in math_html
    assert "Cape Fear River" in math_html


def test_data_sources_page_generation():
    """Verify that generate_public_dashboard generates docs/sources.html and docs/sources/index.html
    documenting all 26+ quantitative commodity futures, NOAA weather feeds, USGS hydrology,
    physical telemetry, state open data, and financial news streams without control character corruption.
    """
    generate_public_dashboard()

    assert os.path.exists(SOURCES_PATH), f"Expected file does not exist: {SOURCES_PATH}"
    assert os.path.getsize(SOURCES_PATH) > 0, f"Generated file is empty: {SOURCES_PATH}"

    assert os.path.exists(SOURCES_SUB_PATH), f"Expected file does not exist: {SOURCES_SUB_PATH}"
    assert os.path.getsize(SOURCES_SUB_PATH) > 0, f"Generated file is empty: {SOURCES_SUB_PATH}"

    with open(SOURCES_PATH, "r", encoding="utf-8") as f:
        sources_content = f.read()

    # Check for unwanted ASCII control characters in docs/sources.html
    ctrl_chars = [
        ("\t", "Tab"),
        ("\f", "Formfeed"),
        ("\r", "Carriage Return"),
        ("\a", "Bell"),
        ("\b", "Backspace"),
    ]
    for char, name in ctrl_chars:
        count = sources_content.count(char)
        assert count == 0, f"Found {count} unescaped '{name}' control character(s) in docs/sources.html"

    # Verify presence of all 6 category sections
    assert "Quantitative Commodity Futures &amp; Energy Benchmarks" in sources_content
    assert "Alternative Physical, Upstream &amp; Macroeconomic Telemetry" in sources_content
    assert "Real-Time Financial Media, Web Scraping &amp; Event Intelligence" in sources_content
    assert "Atmospheric, Hydrological &amp; Seismic Hazard Telemetry" in sources_content
    assert "State Open Data, Tax Portals &amp; Crowdsourced Retail Pump Feeds" in sources_content
    assert "Continuous Academic Literature &amp; Developer Catalog Feeds" in sources_content

    # Verify key monitored feeds across all categories
    assert sources_content.count("RB=F") > 0
    assert sources_content.count("CL=F") > 0
    assert sources_content.count("BZ=F") > 0
    assert sources_content.count("HO=F") > 0
    assert sources_content.count("api.eia.gov/v2") > 0
    assert sources_content.count("api.stlouisfed.org") > 0
    assert sources_content.count("marsapi.ams.usda.gov") > 0

    assert sources_content.count("^OVX") > 0
    assert sources_content.count("bakerhughes.com") > 0
    assert sources_content.count("cftc.gov") > 0
    assert sources_content.count("ferc.gov") > 0

    assert sources_content.count("api.finlight.me") > 0
    assert sources_content.count("api.firecrawl.dev") > 0
    assert sources_content.count("sec.gov/edgar/") > 0

    assert sources_content.count("api.weather.gov") > 0
    assert sources_content.count("t.wxs.us") > 0
    assert sources_content.count("spc.noaa.gov") > 0
    assert sources_content.count("nhc.noaa.gov") > 0
    assert sources_content.count("api.waterdata.usgs.gov") > 0
    assert sources_content.count("earthquake.usgs.gov") > 0
    assert sources_content.count("PurpleAir") > 0

    assert sources_content.count("api.census.gov") > 0
    assert sources_content.count("GasBuddy") > 0
    assert sources_content.count("export.arxiv.org") > 0
    assert sources_content.count("api.core.ac.uk") > 0
    assert sources_content.count("free-for-dev") > 0

    # Verify Master Governance Ledger Table and dynamic search/filter script
    assert "id=\"master-feed-table\"" in sources_content
    assert "function filterCategory(cat)" in sources_content
    assert "function searchFeeds()" in sources_content


def test_model_iteration_table_lineage():
    """Verify that the Model Iteration Comparison Table includes complete lineage
    from v1.0 through v1.6 and accurately describes each architecture.
    """
    generate_public_dashboard()

    with open(INDEX_PATH, "r", encoding="utf-8") as f:
        index_content = f.read()

    assert "v1.0 Baseline Quant" in index_content
    assert "v1.1 Gemini LLM Hybrid" in index_content
    assert "v1.2 NOAA-LLM Regional" in index_content
    assert "v1.3 Physics-LLM" in index_content
    assert "v1.4 Finlight-LLM" in index_content
    assert "v1.5 Multi-Tier & Sensor MLOps" in index_content
    assert "(Current)" in index_content
    assert "CoSPOT Spectral & Wavelet Prompting" in index_content
    assert "Real-Time Finlight.me Stream, Firecrawl Extraction & Anomaly Gating" in index_content
    assert "3-Tier Edge Cache, SWR Revalidation, USGS Water/Seismic & Multi-Feed AQI Flaring" in index_content


def test_dashboard_generator_html_escaping_and_csp(tmp_path):
    """Verifies that malicious payloads in headlines are strictly HTML escaped and CSP meta tags are present (Issue #438)."""
    import json
    import pandas as pd
    from src.dashboard_generator import (
        parse_last_run_intelligence,
        build_last_run_audit_card_html,
        get_head_meta_tags
    )

    # 1. Test CSP Meta Tag
    head_html = get_head_meta_tags("Test Title", "Test Desc")
    assert "Content-Security-Policy" in head_html
    assert "default-src 'self'" in head_html

    # 2. Test HTML escaping in anomaly audit card
    hist_file = tmp_path / "prediction_history.csv"
    malicious_headline = "<script>alert('XSS Attack!')</script>"
    df = pd.DataFrame([{
        "log_timestamp": "2026-09-01 12:00:00",
        "forecast_target_date": "2026-09-06",
        "region": "National",
        "model_version": "v1.5",
        "run_type": "INTRADAY_REVISION",
        "headline_trigger": malicious_headline,
        "current_base_price": 3.15,
        "predicted_5d_price": 3.20,
        "predicted_direction": "UP",
        "actual_5d_price": None,
        "actual_direction": "",
        "error_dollars": None,
        "directional_hit": None
    }])
    df.to_csv(hist_file, index=False)

    intraday_file = tmp_path / "intraday_events.json"
    with open(intraday_file, "w", encoding="utf-8") as f:
        json.dump([{
            "timestamp": "2026-09-01T12:00:00",
            "headline": malicious_headline,
            "source": "<img src=x onerror=alert(1)>",
            "url": "https://news.google.com/test",
            "is_anomaly": True,
            "scores": {"supply_disruption": 0.5, "overall_price_pressure": 0.1, "geopolitical_risk": 0.2}
        }], f)

    audit_data = parse_last_run_intelligence(history_path=str(hist_file), intraday_path=str(intraday_file))
    card_html = build_last_run_audit_card_html(audit_data)

    assert "<script>alert('XSS Attack!')</script>" not in card_html
    assert "&lt;script&gt;alert(&#x27;XSS Attack!&#x27;)&lt;/script&gt;" in card_html or "&lt;script&gt;alert(&#039;XSS Attack!&#039;)&lt;/script&gt;" in card_html
    assert "<img src=x onerror=alert(1)>" not in card_html


def test_dashboard_aria_accessibility_and_landmarks():
    """Verify WCAG 2.1 AA ARIA accessibility landmarks, table captions, chart descriptions,
    and lack of double-dollar formatting bugs across all generated pages (Issue #569).
    """
    from src.dashboard_generator import (
        SAVINGS_PATH,
        DIESEL_PATH,
        TELEMETRY_PATH,
        generate_telemetry_page,
    )

    generate_public_dashboard()
    generate_telemetry_page()

    all_pages = [
        INDEX_PATH,
        NATIONAL_PATH,
        TULSA_PATH,
        NEWARK_PATH,
        CINCINNATI_PATH,
        CHARLOTTE_PATH,
        BAYAREA_PATH,
        MATH_PATH,
        SOURCES_PATH,
        SOURCES_SUB_PATH,
        SAVINGS_PATH,
        DIESEL_PATH,
        TELEMETRY_PATH,
    ]

    assert os.path.exists(OAKLAND_PATH)
    with open(OAKLAND_PATH, "r", encoding="utf-8") as f:
        assert "bayarea.html" in f.read()

    assert os.path.exists(GREENVILLE_PATH)
    with open(GREENVILLE_PATH, "r", encoding="utf-8") as f:
        assert "charlotte.html" in f.read()

    for page_path in all_pages:
        assert os.path.exists(page_path), f"Page {page_path} was not generated"
        with open(page_path, "r", encoding="utf-8") as f:
            content = f.read()

        # 1. Verify skip link target exists
        assert '<main' in content and 'id="main-content"' in content and 'role="main"' in content, f"Missing main content landmark in {page_path}"
        assert 'href="#main-content"' in content, f"Missing skip to content link in {page_path}"

        # 2. Verify navigation landmark and dropdown accessibility
        assert '<header' in content and 'role="banner"' in content, f"Missing banner role in {page_path}"
        assert 'aria-label="Main Navigation"' in content, f"Missing Main Navigation aria-label in {page_path}"
        assert 'id="metro-menu-btn"' in content, f"Missing metro menu button ID in {page_path}"
        assert 'aria-haspopup="true"' in content, f"Missing aria-haspopup in {page_path}"

        # 3. Check for double dollar artefacts (except math.html KaTeX)
        if "math.html" not in page_path:
            assert "$$0." not in content, f"Found double dollar formatting artefact ($$0.) in {page_path}"
            assert "$${{" not in content, f"Found template double dollar artefact in {page_path}"

    # Specific tests for chart canvases and tables
    with open(INDEX_PATH, "r", encoding="utf-8") as f:
        index_content = f.read()
    assert 'canvas id="maeTrendChart" role="img" aria-label=' in index_content
    assert 'canvas id="hitRateTrendChart" role="img" aria-label=' in index_content
    assert '<caption class="sr-only">' in index_content
    assert 'scope="col"' in index_content

    with open(TULSA_PATH, "r", encoding="utf-8") as f:
        tulsa_content = f.read()
    assert 'canvas id="tulsaChart" role="img" aria-label=' in tulsa_content

    with open(NEWARK_PATH, "r", encoding="utf-8") as f:
        newark_content = f.read()
    assert 'canvas id="newarkChart" role="img" aria-label=' in newark_content

    with open(SAVINGS_PATH, "r", encoding="utf-8") as f:
        savings_content = f.read()
    assert '<label for="vehiclePreset"' in savings_content
    assert '<label for="tankCapacity"' in savings_content
    assert '<label for="fuelLevel"' in savings_content

    with open(TELEMETRY_PATH, "r", encoding="utf-8") as f:
        telemetry_content = f.read()
    assert 'id="zipMap"' in telemetry_content
    assert 'role="region"' in telemetry_content
    assert 'aria-label="Geographic Out-of-Metro ZIP Code Demand Heatmap"' in telemetry_content
    assert '<caption class="sr-only">' in telemetry_content


def test_dashboard_pillars_grid_structure():
    """Verify that all 6 Feature Ingestion Pillars are properly closed and that
    the Documentation & Data Sources CTA Ribbon is placed outside the 3-column grid,
    spanning the full container width (Issue #592).
    """
    generate_public_dashboard()

    with open(INDEX_PATH, "r", encoding="utf-8") as f:
        index_content = f.read()

    # Verify that Pillar 6 contains both its own closing tag and the grid's closing tag
    pillar_6_marker = "6. Alternative Physical Feeds"
    cta_marker = "Deep Dive into Model Architecture &amp; Data Streams"
    
    assert pillar_6_marker in index_content, "Pillar 6 not found in index.html"
    assert cta_marker in index_content, "CTA Ribbon not found in index.html"

    # Slice the content between Pillar 6 and the CTA ribbon
    p6_pos = index_content.find(pillar_6_marker)
    cta_pos = index_content.find(cta_marker)
    assert p6_pos < cta_pos, "Pillar 6 must appear before CTA Ribbon"

    between_p6_and_cta = index_content[p6_pos:cta_pos]
    
    # Must have at least two closing </div> tags between Pillar 6 title and CTA ribbon
    # (one to close Pillar 6 card, and one to close the grid container)
    div_close_count = between_p6_and_cta.count("</div>")
    assert div_close_count >= 2, (
        f"Expected at least 2 closing </div> tags between Pillar 6 and CTA ribbon (card + grid), "
        f"found {div_close_count}. The CTA ribbon must not be nested inside the 3-column grid (Issue #592)."
    )


def test_chicago_page_generation():
    """Verify that generate_public_dashboard generates docs/chicago.html and docs/chicago/index.html
    with Greater Chicago metro calibration content, Whiting/Lemont refining logistics,
    and shock scenarios (Issue #219).
    """
    generate_public_dashboard()

    assert os.path.exists(CHICAGO_PATH), f"Expected file does not exist: {CHICAGO_PATH}"
    assert os.path.getsize(CHICAGO_PATH) > 0, f"Generated file is empty: {CHICAGO_PATH}"
    assert os.path.exists(CHICAGO_SUB_PATH), f"Expected file does not exist: {CHICAGO_SUB_PATH}"
    assert os.path.getsize(CHICAGO_SUB_PATH) > 0, f"Generated file is empty: {CHICAGO_SUB_PATH}"

    with open(CHICAGO_PATH, "r", encoding="utf-8") as f:
        content = f.read()

    assert "Greater Chicago, IL/IN Metro Retail Gas Forecast" in content
    assert "BP Whiting" in content
    assert "Citgo Lemont" in content or "CITGO Lemont" in content
    assert "PADD 2 Great Lakes Hub" in content
    assert "file:///" not in content


def test_houston_page_generation():
    """Verify that generate_public_dashboard generates docs/houston.html and docs/houston/index.html
    with Houston & USGC refining corridor content, Baytown/Port Arthur logistics,
    and shock scenarios (Issue #220).
    """
    generate_public_dashboard()

    assert os.path.exists(HOUSTON_PATH), f"Expected file does not exist: {HOUSTON_PATH}"
    assert os.path.getsize(HOUSTON_PATH) > 0, f"Generated file is empty: {HOUSTON_PATH}"
    assert os.path.exists(HOUSTON_SUB_PATH), f"Expected file does not exist: {HOUSTON_SUB_PATH}"
    assert os.path.getsize(HOUSTON_SUB_PATH) > 0, f"Generated file is empty: {HOUSTON_SUB_PATH}"

    with open(HOUSTON_PATH, "r", encoding="utf-8") as f:
        content = f.read()

    assert "Houston, TX Metro Retail Gas Forecast" in content
    assert "Baytown" in content
    assert "Port Arthur" in content
    assert "PADD 3 USGC Refining Epicenter" in content
    assert "file:///" not in content


def test_los_angeles_page_generation():
    """Verify that generate_public_dashboard generates docs/los_angeles.html and docs/los_angeles/index.html
    with Los Angeles Basin CaRFG content, El Segundo/Torrance/Carson logistics,
    and shock scenarios (Issue #221).
    """
    generate_public_dashboard()

    assert os.path.exists(LOS_ANGELES_PATH), f"Expected file does not exist: {LOS_ANGELES_PATH}"
    assert os.path.getsize(LOS_ANGELES_PATH) > 0, f"Generated file is empty: {LOS_ANGELES_PATH}"
    assert os.path.exists(LOS_ANGELES_SUB_PATH), f"Expected file does not exist: {LOS_ANGELES_SUB_PATH}"
    assert os.path.getsize(LOS_ANGELES_SUB_PATH) > 0, f"Generated file is empty: {LOS_ANGELES_SUB_PATH}"

    with open(LOS_ANGELES_PATH, "r", encoding="utf-8") as f:
        content = f.read()

    assert "Los Angeles, CA Metro Retail Gas Forecast" in content
    assert "El Segundo" in content
    assert "Torrance" in content
    assert "PADD 5 South Coast CaRFG Hub" in content
    assert "file:///" not in content


def test_denver_page_generation():
    """Verify that generate_public_dashboard generates docs/denver.html and docs/denver/index.html
    with Denver & Rocky Mountain refining content, Suncor Commerce City logistics,
    and shock scenarios (Issue #618).
    """
    generate_public_dashboard()

    assert os.path.exists(DENVER_PATH), f"Expected file does not exist: {DENVER_PATH}"
    assert os.path.getsize(DENVER_PATH) > 0, f"Generated file is empty: {DENVER_PATH}"
    assert os.path.exists(DENVER_SUB_PATH), f"Expected file does not exist: {DENVER_SUB_PATH}"
    assert os.path.getsize(DENVER_SUB_PATH) > 0, f"Generated file is empty: {DENVER_SUB_PATH}"

    with open(DENVER_PATH, "r", encoding="utf-8") as f:
        content = f.read()

    assert "Denver, CO Metro Retail Gas Forecast" in content
    assert "Suncor Commerce City" in content
    assert "PADD 4 Rocky Mountain Refining Hub" in content
    assert "file:///" not in content


def test_new_york_page_generation():
    """Verify that generate_public_dashboard generates docs/new_york.html and docs/new_york/index.html
    with New York & PADD 1B refining content, Phillips 66 Bayway / Buckeye logistics,
    and shock scenarios (Issue #635).
    """
    generate_public_dashboard()

    assert os.path.exists(NEW_YORK_PATH), f"Expected file does not exist: {NEW_YORK_PATH}"
    assert os.path.getsize(NEW_YORK_PATH) > 0, f"Generated file is empty: {NEW_YORK_PATH}"
    assert os.path.exists(NEW_YORK_SUB_PATH), f"Expected file does not exist: {NEW_YORK_SUB_PATH}"
    assert os.path.getsize(NEW_YORK_SUB_PATH) > 0, f"Generated file is empty: {NEW_YORK_SUB_PATH}"

    with open(NEW_YORK_PATH, "r", encoding="utf-8") as f:
        content = f.read()

    assert "New York, NY Metro Retail Gas Forecast" in content
    assert "Phillips 66 Bayway" in content
    assert "PADD 1B Central Atlantic Refining Hub" in content
    assert "file:///" not in content


def test_shock_scenarios_computed_from_live_base_prices():
    """Verify shock scenario prices on National, Tulsa, Newark, and Cincinnati pages
    are computed dynamically from each page's live base price rather than hardcoded.
    """
    import re
    from src.dashboard_generator import (
        NATIONAL_PATH,
        TULSA_PATH,
        NEWARK_PATH,
        CINCINNATI_PATH,
    )

    generate_public_dashboard()

    # National: base + 0.500, + 0.170, + 0.080
    nat_html = open(NATIONAL_PATH, "r", encoding="utf-8").read()
    nat_match = re.search(r"Current Wholesale Futures</span>\s*<p[^>]*>\$(\d+\.\d{3})", nat_html)
    assert nat_match, "Could not find National base price in generated HTML"
    nat_base = float(nat_match.group(1))
    assert f"${nat_base + 0.500:.3f}" in nat_html
    assert f"${nat_base + 0.170:.3f}" in nat_html
    assert f"${nat_base + 0.080:.3f}" in nat_html

    # Tulsa: standardized delta-only cards with dynamic % from live base
    tul_html = open(TULSA_PATH, "r", encoding="utf-8").read()
    tul_match = re.search(r"Current Live Pump Base</span>\s*<p[^>]*>\$(\d+\.\d{3})", tul_html)
    assert tul_match, "Could not find Tulsa base price in generated HTML"
    tul_base = float(tul_match.group(1))
    assert f"+ $0.173/gal (+{0.173 / tul_base * 100:.2f}%)" in tul_html
    assert f"+ $0.145/gal (+{0.145 / tul_base * 100:.2f}%)" in tul_html
    assert "{{TULSA_SHOCK_" not in tul_html

    # Newark: standardized delta-only cards with dynamic % from live base
    new_html = open(NEWARK_PATH, "r", encoding="utf-8").read()
    new_match = re.search(r"Current Live Pump Base</span>\s*<p[^>]*>\$(\d+\.\d{3})", new_html)
    assert new_match, "Could not find Newark base price in generated HTML"
    new_base = float(new_match.group(1))
    assert f"+ $0.185/gal (+{0.185 / new_base * 100:.2f}%)" in new_html
    assert f"+ $0.097/gal (+{0.097 / new_base * 100:.2f}%)" in new_html
    assert f"+ $0.112/gal (+{0.112 / new_base * 100:.2f}%)" in new_html
    assert "{{NEWARK_SHOCK_" not in new_html

    # Cincinnati: standardized delta-only cards with dynamic % from live base
    cin_html = open(CINCINNATI_PATH, "r", encoding="utf-8").read()
    cin_match = re.search(r"Ohio Side \(Hamilton Co\.\).*?\$(\d+\.\d{3})\s*<span[^>]*>/gal base</span>", cin_html, re.S)
    assert cin_match, "Could not find Cincinnati base price in generated HTML"
    cin_base = float(cin_match.group(1))
    assert f"+ $0.165/gal (+{0.165 / cin_base * 100:.2f}%)" in cin_html
    assert f"+ $0.145/gal (+{0.145 / cin_base * 100:.2f}%)" in cin_html
    assert f"+ $0.112/gal (+{0.112 / cin_base * 100:.2f}%)" in cin_html
    assert f"+ $0.035/gal (+{0.035 / cin_base * 100:.2f}%)" in cin_html
    assert "{{CIN_SHOCK_" not in cin_html


def test_standardized_metro_layout_and_live_charts():
    """Verify all metro pages share standardized layout, live charts, and no dummy Jan-Aug arrays."""
    from src.dashboard_generator import (
        NATIONAL_PATH,
        TULSA_PATH,
        NEWARK_PATH,
        CINCINNATI_PATH,
        CHARLOTTE_PATH,
        PORT_ST_LUCIE_PATH,
        CHICAGO_PATH,
        HOUSTON_PATH,
        LOS_ANGELES_PATH,
        DENVER_PATH,
        NEW_YORK_PATH,
    )

    generate_public_dashboard()

    metro_charts = [
        (NATIONAL_PATH, "nationalChart"),
        (TULSA_PATH, "tulsaChart"),
        (NEWARK_PATH, "newarkChart"),
        (CINCINNATI_PATH, "cincinnatiChart"),
        (CHARLOTTE_PATH, "charlotteChart"),
        (PORT_ST_LUCIE_PATH, "portStLucieChart"),
        (CHICAGO_PATH, "chicagoChart"),
        (HOUSTON_PATH, "houstonChart"),
        (LOS_ANGELES_PATH, "losAngelesChart"),
        (DENVER_PATH, "denverChart"),
        (NEW_YORK_PATH, "newYorkChart"),
    ]
    for path, canvas_id in metro_charts:
        html = open(path, "r", encoding="utf-8").read()
        assert f'canvas id="{canvas_id}" role="img" aria-label=' in html, f"Missing live chart canvas in {path}"
        assert "['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug']" not in html, f"Dummy chart left in {path}"
        assert "{get_model_version()}" not in html, f"Unrendered footer placeholder in {path}"
        assert "{{HISTORY_CHART}}" not in html, f"Unreplaced chart token in {path}"
