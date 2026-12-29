"""
Global Pytest Fixtures and Sandbox Isolation (tests/conftest.py)
Issue #427, #469: Prevents test artifact pollution in data/prediction_history.csv, databases, and working tree.
"""

import hashlib
import os
import socket
import subprocess
from pathlib import Path
import pytest


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "allow_network: opt-in marker to allow real outbound network sockets in a test",
    )


def _snapshot_tree(dirs: list[Path]) -> dict[str, str]:
    """Return {posix_path: sha256} for every file under the given directories."""
    snapshot: dict[str, str] = {}
    for d in dirs:
        if d.exists():
            for p in d.rglob("*"):
                if p.is_file():
                    try:
                        snapshot[p.as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
                    except Exception:
                        snapshot[p.as_posix()] = "<unreadable>"
    return snapshot


def _git_status_porcelain(paths: list[str]) -> str | None:
    """Return `git status --porcelain -- <paths>` output, or None if git is unavailable."""
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain", "--", *paths],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout
    except Exception:
        pass
    return None


@pytest.fixture(scope="session", autouse=True)
def verify_data_directory_unpolluted(tmp_path_factory):
    """
    Session fixture that snapshots file checksums and git status of data/ and docs/
    (including SQLite files and newly created files) to verify zero pollution occurs
    during test execution (Issues #427, #469, #915).
    """
    # Ensure even session/class-scoped setups resolve storage to a temp dir
    session_tmp = tmp_path_factory.mktemp("midgley_session")
    os.environ.setdefault("TESTING", "1")
    os.environ.setdefault("SUPPRESS_OUTBOUND_APIS", "1")
    os.environ.setdefault("MIDGLEY_DATA_DIR", str(session_tmp / "data"))
    os.environ.setdefault("MIDGLEY_DOCS_DIR", str(session_tmp / "docs"))
    os.environ.setdefault("MIDGLEY_SUBSCRIBERS_DB_PATH", str(session_tmp / "subscribers.sqlite"))

    dirs_to_guard = [Path("data"), Path("docs")]
    initial_hashes = _snapshot_tree(dirs_to_guard)
    initial_git_status = _git_status_porcelain(["data", "docs"])

    yield

    final_hashes = _snapshot_tree(dirs_to_guard)
    mutated_files = []
    for path_str, orig_hash in sorted(initial_hashes.items()):
        if path_str not in final_hashes:
            mutated_files.append(f"Deleted: {path_str}")
        elif final_hashes[path_str] != orig_hash:
            mutated_files.append(f"Modified: {path_str}")

    for path_str in sorted(final_hashes.keys()):
        if path_str not in initial_hashes:
            mutated_files.append(f"Created: {path_str}")

    final_git_status = _git_status_porcelain(["data", "docs"])
    if (
        initial_git_status is not None
        and final_git_status is not None
        and final_git_status != initial_git_status
        and not mutated_files
    ):
        mutated_files.append(f"Git status changed:\n{final_git_status}")

    assert not mutated_files, (
        f"Production data/ or docs/ files polluted during test run ({len(mutated_files)}): "
        f"{mutated_files[:25]}"
    )


_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", ""}


def _is_loopback_address(address) -> bool:
    """Allow local loopback / Unix domain sockets (needed by asyncio socketpair & TestClient)."""
    if not isinstance(address, tuple) or not address:
        # AF_UNIX or non-IP socket address
        return True
    host = address[0]
    if isinstance(host, bytes):
        host = host.decode("ascii", errors="ignore")
    return str(host).lower() in _LOOPBACK_HOSTS


@pytest.fixture(autouse=True)
def block_network_sockets(request, monkeypatch):
    """
    Global autouse fixture that blocks real outbound network connections under TESTING=1
    (Issue #915). Tests that genuinely need real sockets must opt in with
    `@pytest.mark.allow_network`.
    """
    if request.node.get_closest_marker("allow_network") is not None:
        return
    if os.environ.get("TEST_ALLOW_REAL_SOCKETS") == "1":
        return

    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_create_connection = socket.create_connection

    def _guarded_connect(self, address):
        if getattr(self, "family", None) in (socket.AF_INET, socket.AF_INET6) and not _is_loopback_address(address):
            pytest.fail(
                f"Real outbound network socket.connect({address!r}) blocked under TESTING=1. "
                "Mock the connector or mark the test with @pytest.mark.allow_network.",
                pytrace=True,
            )
        return orig_connect(self, address)

    def _guarded_connect_ex(self, address):
        if getattr(self, "family", None) in (socket.AF_INET, socket.AF_INET6) and not _is_loopback_address(address):
            pytest.fail(
                f"Real outbound network socket.connect_ex({address!r}) blocked under TESTING=1. "
                "Mock the connector or mark the test with @pytest.mark.allow_network.",
                pytrace=True,
            )
        return orig_connect_ex(self, address)

    def _guarded_create_connection(address, *args, **kwargs):
        if not _is_loopback_address(address):
            pytest.fail(
                f"Real outbound network socket.create_connection({address!r}) blocked under TESTING=1. "
                "Mock the connector or mark the test with @pytest.mark.allow_network.",
                pytrace=True,
            )
        return orig_create_connection(address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded_connect_ex)
    monkeypatch.setattr(socket, "create_connection", _guarded_create_connection)


@pytest.fixture(autouse=True)
def isolate_test_environment(tmp_path, monkeypatch):
    """
    Global autouse fixture that isolates prediction history CSV, test caches,
    databases (security.db, agent_memory.sqlite, lookup_cache.sqlite), and vintages to tmp_path.
    """
    monkeypatch.setenv("TESTING", "1")
    monkeypatch.setenv("SUPPRESS_OUTBOUND_APIS", "1")
    monkeypatch.setenv("MIDGLEY_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MIDGLEY_DOCS_DIR", str(tmp_path / "docs"))
    monkeypatch.setenv("MIDGLEY_SUBSCRIBERS_DB_PATH", str(tmp_path / "subscribers.sqlite"))
    test_docs_dir = str(tmp_path / "docs")
    
    # 1. Isolate prediction logger HISTORY_CSV_PATH
    test_csv = tmp_path / "prediction_history.csv"
    try:
        import src.prediction_logger as pred_logger
        monkeypatch.setattr(pred_logger, "HISTORY_CSV_PATH", str(test_csv))
    except (ImportError, AttributeError):
        pass

    # 2. Isolate SQLite databases and Turso cloud env
    test_sec_db = str(tmp_path / "security.db")
    test_mem_db = str(tmp_path / "agent_memory.sqlite")
    test_cache_db = str(tmp_path / "lookup_cache.sqlite")
    test_midgley_db = str(tmp_path / "midgley.db")

    monkeypatch.setenv("MIDGLEY_DB_PATH", test_midgley_db)
    monkeypatch.delenv("TURSO_DATABASE_URL", raising=False)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)

    try:
        import src.db.client as db_client
        monkeypatch.setattr(db_client, "DEFAULT_SQLITE_PATH", test_midgley_db)
        if hasattr(db_client, "_global_db_client"):
            monkeypatch.setattr(db_client, "_global_db_client", None)
    except (ImportError, AttributeError):
        pass



    try:
        import src.connector_telemetry as ct
        monkeypatch.setattr(ct, "TELEMETRY_FILE_PATH", str(tmp_path / "connector_telemetry.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.ipasis_security as isec
        monkeypatch.setattr(isec, "TELEMETRY_FILE", str(tmp_path / "ipasis_telemetry.json"))
        if hasattr(isec, "ipasis_service") and hasattr(isec.ipasis_service, "telemetry_file"):
            monkeypatch.setattr(isec.ipasis_service, "telemetry_file", str(tmp_path / "ipasis_telemetry.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.key_manager as km
        monkeypatch.setattr(km, "DEFAULT_DB_PATH", test_sec_db)
        if hasattr(km, "global_key_manager"):
            if hasattr(km.global_key_manager, "reset"):
                km.global_key_manager.reset()
            km_inst = km.global_key_manager.get_instance() if hasattr(km.global_key_manager, "get_instance") else km.global_key_manager
            monkeypatch.setattr(km_inst, "db_path", test_sec_db)
            km_inst.init_db()
    except (ImportError, AttributeError):
        pass

    try:
        import src.agent_memory as am
        monkeypatch.setattr(am, "DEFAULT_SQLITE_PATH", test_mem_db)
        monkeypatch.setattr(am, "DEFAULT_VINTAGES_PATH", str(tmp_path / "agent_memory_vintages.json"))
        monkeypatch.setattr(am, "HISTORY_CSV", str(test_csv))
        monkeypatch.setattr(am, "TELEMETRY_LEDGER_PATH", str(tmp_path / "telemetry_ledger.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.lookup_cache as lc
        monkeypatch.setattr(lc, "DEFAULT_CACHE_DB", test_cache_db)
        if hasattr(lc, "reset_global_cache"):
            lc.reset_global_cache(lc.LookupCache(db_path=test_cache_db))
    except (ImportError, AttributeError):
        pass

    try:
        import src.learning_tracker as lt
        monkeypatch.setattr(lt, "AGENT_MEMORY_DB", test_mem_db)
        monkeypatch.setattr(lt, "MODEL_LEARNING_MD", str(tmp_path / "MODEL_LEARNING.md"))
    except (ImportError, AttributeError):
        pass

    # Isolate dashboard, sources, and social embed output directories to tmp_path/docs (Issue #915)
    try:
        import src.dashboard_generator as dg
        monkeypatch.setattr(dg, "DOCS_DIR", test_docs_dir)
        monkeypatch.setattr(dg, "HISTORY_CSV_PATH", str(test_csv))
        page_files = {
            "INDEX_PATH": "index.html",
            "NATIONAL_PATH": "national.html",
            "TULSA_PATH": "tulsa.html",
            "NEWARK_PATH": "newark.html",
            "CINCINNATI_PATH": "cincinnati.html",
            "GREENVILLE_PATH": "greenville.html",
            "CHARLOTTE_PATH": "charlotte.html",
            "PORT_ST_LUCIE_PATH": "port_st_lucie.html",
            "CHICAGO_PATH": "chicago.html",
            "HOUSTON_PATH": "houston.html",
            "LOS_ANGELES_PATH": "los_angeles.html",
            "DENVER_PATH": "denver.html",
            "NEW_YORK_PATH": "new_york.html",
            "OAKLAND_PATH": "oakland.html",
            "BAYAREA_PATH": "bayarea.html",
            "SAVINGS_PATH": "savings.html",
            "MATH_PATH": "math.html",
            "SOURCES_PATH": "sources.html",
            "DIESEL_PATH": "diesel.html",
            "TECHNICAL_BREAKDOWN_PATH": "technical_breakdown.html",
            "TECHNICAL_BREAKDOWN_MD_PATH": "technical_breakdown.md",
            "TELEMETRY_PATH": "telemetry.html",
        }
        for attr, filename in page_files.items():
            if hasattr(dg, attr):
                monkeypatch.setattr(dg, attr, os.path.join(test_docs_dir, filename))

        sub_dirs = {
            "NATIONAL": "national",
            "TULSA": "tulsa",
            "NEWARK": "newark",
            "CINCINNATI": "cincinnati",
            "GREENVILLE": "greenville",
            "CHARLOTTE": "charlotte",
            "PORT_ST_LUCIE": "port_st_lucie",
            "CHICAGO": "chicago",
            "HOUSTON": "houston",
            "LOS_ANGELES": "los_angeles",
            "DENVER": "denver",
            "NEW_YORK": "new_york",
            "OAKLAND": "oakland",
            "BAYAREA": "bayarea",
            "SAVINGS": "savings",
            "SOURCES": "sources",
            "DIESEL": "diesel",
            "TELEMETRY": "telemetry",
        }
        for prefix, subdir in sub_dirs.items():
            sub_dir_path = os.path.join(test_docs_dir, subdir)
            if hasattr(dg, f"{prefix}_SUB_DIR"):
                monkeypatch.setattr(dg, f"{prefix}_SUB_DIR", sub_dir_path)
            if hasattr(dg, f"{prefix}_SUB_PATH"):
                monkeypatch.setattr(dg, f"{prefix}_SUB_PATH", os.path.join(sub_dir_path, "index.html"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.sources_generator as sg
        monkeypatch.setattr(sg, "DOCS_DIR", test_docs_dir)
        monkeypatch.setattr(sg, "SOURCES_PATH", os.path.join(test_docs_dir, "sources.html"))
        monkeypatch.setattr(sg, "SOURCES_SUB_DIR", os.path.join(test_docs_dir, "sources"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.social_embed_generator as seg
        monkeypatch.setattr(seg, "DOCS_EMBEDS_DIR", os.path.join(test_docs_dir, "assets", "embeds"))
        monkeypatch.setattr(seg, "LATEST_RUN_PATH", os.path.join(test_docs_dir, "runs", "latest.json"))
        monkeypatch.setattr(seg, "HISTORY_CSV_PATH", str(test_csv))
    except (ImportError, AttributeError):
        pass

    try:
        import src.zip_geocoding as zg
        monkeypatch.setattr(zg, "TELEMETRY_FILE", str(tmp_path / "unmapped_zip_telemetry.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.intraday_event_monitor as iem
        monkeypatch.setattr(iem, "EVALUATED_CACHE_FILE", str(tmp_path / "evaluated_headlines.json"))
        monkeypatch.setattr(iem, "ANOMALY_LOG_FILE", str(tmp_path / "intraday_events.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.reachability_adapters as ra
        monkeypatch.setattr(ra, "EVALUATED_HEADLINES_FILE", str(tmp_path / "evaluated_headlines.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.wayback_archiver as wa
        monkeypatch.setattr(wa, "CACHE_PATH", str(tmp_path / "wayback_archive_cache.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.agent_memory as am
        monkeypatch.setattr(am, "DEFAULT_VINTAGES_PATH", str(tmp_path / "agent_memory_vintages.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.benchmark_updater as bu
        monkeypatch.setattr(bu, "BENCHMARK_STORAGE_DIR", str(tmp_path / "data"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.usgs_seismic as u_seis
        monkeypatch.setattr(u_seis, "USGS_SEISMIC_VINTAGE_FILE", str(tmp_path / "usgs_seismic_vintages.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.carb_compliance as carb_comp
        monkeypatch.setattr(carb_comp, "CARB_VINTAGE_FILE", str(tmp_path / "carb_compliance_vintages.json"))
        if hasattr(carb_comp, "carb_connector"):
            monkeypatch.setattr(carb_comp.carb_connector, "vintage_file", str(tmp_path / "carb_compliance_vintages.json"))
            monkeypatch.setattr(carb_comp.carb_connector, "history_csv", str(tmp_path / "carb_history.csv"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.noaa_weather as noaa_w
        monkeypatch.setattr(noaa_w, "PIRATEWEATHER_VINTAGES_FILE", str(tmp_path / "pirateweather_vintages.json"))
        monkeypatch.setattr(noaa_w, "DEGREE_DAYS_VINTAGE_FILE", str(tmp_path / "degree_days_vintages.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.bts_transportation as bts_t
        monkeypatch.setattr(bts_t, "BTS_VINTAGE_FILE", str(tmp_path / "bts_vintages.json"))
        monkeypatch.setattr(bts_t, "FHWA_VINTAGE_FILE", str(tmp_path / "fhwa_vmt_vintages.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.knowledge_graph as kg
        test_kg_db = str(tmp_path / "knowledge_graph.db")
        monkeypatch.setattr(kg, "DEFAULT_KG_DB_PATH", test_kg_db)
        if hasattr(kg, "kg_engine"):
            if hasattr(kg.kg_engine, "reset"):
                kg.kg_engine.reset()
            elif hasattr(kg.kg_engine, "db_path"):
                monkeypatch.setattr(kg.kg_engine, "db_path", test_kg_db)
                kg.kg_engine._init_db()
    except (ImportError, AttributeError):
        pass

    try:
        import src.tokentab_accounting as tta
        if hasattr(tta, "token_tab_manager"):
            monkeypatch.setattr(tta.token_tab_manager, "ledger_path", str(tmp_path / "token_usage_ledger.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.telemetry as telem
        monkeypatch.setattr(telem, "TELEMETRY_LEDGER_PATH", str(tmp_path / "telemetry_ledger.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.fallback_telemetry as ft
        monkeypatch.setattr(ft, "TELEMETRY_FILE", str(tmp_path / "fallback_telemetry.json"))
        if hasattr(ft, "fallback_logger") and hasattr(ft.fallback_logger, "filepath"):
            monkeypatch.setattr(ft.fallback_logger, "filepath", str(tmp_path / "fallback_telemetry.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.executive_social_feed as esf
        monkeypatch.setattr(esf, "DEFAULT_EXECUTIVE_VINTAGE_FILE", str(tmp_path / "executive_social_vintages.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.geopolitical_feeds as gpf
        monkeypatch.setattr(gpf, "GEOPOLITICAL_VINTAGE_FILE", str(tmp_path / "geopolitical_vintages.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.key_movers_feed as kmf
        monkeypatch.setattr(kmf, "DEFAULT_KEY_MOVERS_VINTAGE_FILE", str(tmp_path / "key_movers_vintages.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.aqi_feed as aqi
        monkeypatch.setattr(aqi, "AQI_VINTAGE_FILE", str(tmp_path / "aqi_vintages.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.noaa_weather as nw
        monkeypatch.setattr(nw, "DEGREE_DAYS_VINTAGE_FILE", str(tmp_path / "degree_days_vintages.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.portwatch_connector as pwc
        monkeypatch.setattr(pwc, "PORTWATCH_VINTAGE_FILE", str(tmp_path / "imf_portwatch_vintages.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.census_demographics as cd
        monkeypatch.setattr(cd, "CENSUS_VINTAGE_FILE", str(tmp_path / "census_demographics_vintages.json"))
        monkeypatch.setattr(cd, "CENSUS_CACHE_FILE", str(tmp_path / "census_demographics_cache.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.firms_satellite_feed as fsf
        monkeypatch.setattr(fsf, "FIRMS_VINTAGES_FILE", str(tmp_path / "firms_satellite_vintages.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.state_open_data as sod
        monkeypatch.setattr(sod, "STATE_SURVEYS_VINTAGE_FILE", str(tmp_path / "state_surveys_vintages.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.bsee_shutins as bss
        monkeypatch.setattr(bss, "BSEE_VINTAGE_FILE", str(tmp_path / "bsee_vintages.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.nhc_hurricane as nhc
        monkeypatch.setattr(nhc, "NHC_VINTAGE_FILE", str(tmp_path / "nhc_hurricane_vintages.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.energy_equities_feed as eef
        monkeypatch.setattr(eef, "ENERGY_EQUITIES_VINTAGE_FILE", str(tmp_path / "energy_equities_vintages.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.headline_arena_connector as hac
        monkeypatch.setattr(hac, "SUBMITTED_LEDGER_FILE", str(tmp_path / "headline_arena_submitted_ledger.json"))
        monkeypatch.setattr(hac, "PENDING_FORECASTS_FILE", str(tmp_path / "headline_arena_pending_forecasts.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.catalog_monitor as cm
        monkeypatch.setattr(cm, "STATE_FILE", str(tmp_path / "catalog_monitors_state.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.treasury_yield_feed as tyf
        monkeypatch.setattr(tyf, "TREASURY_VINTAGE_FILE", str(tmp_path / "treasury_vintages.json"))
        monkeypatch.setattr(tyf, "TREASURY_CACHE_PATH", str(tmp_path / "treasury_cache.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.diesel_regional as dr
        monkeypatch.setattr(dr, "DIESEL_VINTAGE_FILE", str(tmp_path / "diesel_vintages.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.data_ingestion as di
        monkeypatch.setattr(di, "FRED_VINTAGE_FILE", str(tmp_path / "fred_vintages.json"))
        monkeypatch.setattr(di, "RADAR_VINTAGE_FILE", str(tmp_path / "radar_vintages.json"))
        monkeypatch.setattr(di, "CFTC_VINTAGE_FILE", str(tmp_path / "cftc_vintages.json"))
        monkeypatch.setattr(di, "ALPHA_VANTAGE_QUOTA_FILE", str(tmp_path / "alpha_vantage_quota.json"))
        monkeypatch.setattr(di, "ALPHA_VANTAGE_CACHE_FILE", str(tmp_path / "alpha_vantage_cache.json"))
        monkeypatch.setattr(di, "ALPHA_VANTAGE_VINTAGE_FILE", str(tmp_path / "alpha_vantage_vintages.json"))
        if hasattr(di, "OpenSourceAIRadarConnector"):
            monkeypatch.setattr(di.OpenSourceAIRadarConnector, "CACHE_FILE", str(tmp_path / "radar_cache.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.event_calibration as ec
        monkeypatch.setattr(ec, "CALIBRATED_PARAMS_FILE", str(tmp_path / "calibrated_event_decay_parameters.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.academic_openalex as ao
        monkeypatch.setattr(ao, "CACHE_PATH", str(tmp_path / "openalex_cache.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.semantic_scholar_feed as ssf
        monkeypatch.setattr(ssf, "CACHE_PATH", str(tmp_path / "semantic_scholar_cache.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.release_manifest as rm
        monkeypatch.setattr(rm, "MANIFEST_FILE_PATH", str(tmp_path / "RELEASE_MANIFEST.json"))
    except (ImportError, AttributeError):
        pass

    try:
        import src.firecrawl_scraper as fcs
        monkeypatch.setattr(fcs, "CACHE_FILE", str(tmp_path / "firecrawl_cache.json"))
        monkeypatch.setattr(fcs, "QUOTA_FILE", str(tmp_path / "firecrawl_quota.json"))
    except (ImportError, AttributeError):
        pass

    yield tmp_path

    # Reset lazy singletons on teardown so no test-scoped db_path leaks across tests
    try:
        import src.lookup_cache as lc
        if hasattr(lc, "reset_global_cache"):
            lc.reset_global_cache()
    except (ImportError, AttributeError):
        pass
    try:
        import src.key_manager as km
        if hasattr(km, "global_key_manager") and hasattr(km.global_key_manager, "reset"):
            km.global_key_manager.reset()
    except (ImportError, AttributeError):
        pass
    try:
        import src.knowledge_graph as kg
        if hasattr(kg, "kg_engine") and hasattr(kg.kg_engine, "reset"):
            kg.kg_engine.reset()
    except (ImportError, AttributeError):
        pass
