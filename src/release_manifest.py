"""
Release Reconciliation Manifest Engine (src/release_manifest.py)
Generates machine-readable release manifests and migration contracts (Issue #299).
"""

import os
import sys
import json
import logging
from datetime import datetime
from typing import Dict, Any, List, Optional

# Ensure repository root is in sys.path
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.version import get_version, get_model_engine_version

logger = logging.getLogger(__name__)

MANIFEST_SCHEMA_VERSION = 3
MANIFEST_FILE_PATH = "RELEASE_MANIFEST.json"


def generate_release_manifest() -> Dict[str, Any]:
    """
    Compiles structured release reconciliation manifest metadata for self-hosters and AI agents.
    """
    pkg_ver = get_version()
    model_ver = get_model_engine_version()

    manifest = {
        "version": pkg_ver,
        "model_version": model_ver,
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "release_date": datetime.now().strftime("%Y-%m-%d"),
        "compatibility": {
            "minimum_compatible_client": "0.5.0",
            "breaking_changes": False,
            "requires_regional_retraining": False
        },
        "environment_changes": {
            "added": [
                {
                    "name": "USGS_WATER_FEED_ENABLED",
                    "default": "true",
                    "required": False,
                    "description": "Enables inland waterway gauge tracking for river navigation constraints."
                },
                {
                    "name": "HINDSIGHT_API_URL",
                    "default": "",
                    "required": False,
                    "description": "Remote Vectorize Hindsight / Supabase pgvector episodic memory endpoint."
                },
                {
                    "name": "DISCORD_BOT_TOKEN",
                    "default": "",
                    "required": False,
                    "description": "Discord Bot token for delivering private Direct Message alerts and opening DM channels."
                },
                {
                    "name": "DISCORD_APP_ID",
                    "default": "",
                    "required": False,
                    "description": "Discord Application ID for registering /midgley slash commands."
                },
                {
                    "name": "DISCORD_PUBLIC_KEY",
                    "default": "",
                    "required": False,
                    "description": "Ed25519 public key for verifying incoming Discord interaction payloads."
                },
                {
                    "name": "CARTO_API_KEY",
                    "default": "",
                    "required": False,
                    "description": "Optional CARTO Basemaps API key for authenticated Leaflet dark tiles on telemetry dashboards."
                },
                {
                    "name": "MIDGLEY_SUBSCRIBERS_DB_PATH",
                    "default": "data/subscribers.sqlite",
                    "required": False,
                    "description": "Optional override path for the SQLite subscriber database."
                },
                {
                    "name": "EDGAR_8K_TICKERS",
                    "default": "PBF,DINO,MPC,VLO,PSX,XOM,CVX,SU,PARR,DK,KMI,EPD",
                    "required": False,
                    "description": "Comma-separated list of refinery and midstream operator stock tickers for SEC EDGAR 8-K monitoring."
                },
                {
                    "name": "CLOUDFLARE_ACCOUNT_ID",
                    "default": "",
                    "required": False,
                    "description": "Cloudflare account identifier for Workers Browser Rendering and Browser Run operations."
                },
                {
                    "name": "CLOUDFLARE_API_TOKEN",
                    "default": "",
                    "required": False,
                    "description": "Cloudflare API token with Browser Rendering, Workers, D1, and Vectorize permissions."
                },
                {
                    "name": "CLOUDFLARE_BROWSER_RUN_URL",
                    "default": "",
                    "required": False,
                    "description": "Optional deployed Cloudflare Worker endpoint for edge browser rendering."
                },
                {
                    "name": "FLAG_SIGNING_KEY",
                    "default": "",
                    "required": False,
                    "description": "HMAC secret key for signing Discord review button callback URLs."
                },
                {
                    "name": "HINDSIGHT_API_TOKEN",
                    "default": "",
                    "required": False,
                    "description": "Bearer token for authenticating with Hindsight SaaS episodic memory banks."
                },
                {
                    "name": "HINDSIGHT_DEDUPE_BANK_ID",
                    "default": "midgley-event-dedupe",
                    "required": False,
                    "description": "Hindsight episodic memory bank identifier for cross-environment deduplication."
                }
            ],
            "deprecated": []
        },
        "model_engine": {
            "feature_matrix_columns": [
                "rbob_return_1d",
                "wti_return_1d",
                "event_shock_decayed",
                "noaa_spc_risk",
                "ovx_implied_vol",
                "usgs_gauge_stage",
                "weekend_gap_shock",
                "enverus_permian_rigs",
                "enverus_gulf_coast_rigs"
            ],
            "added_features": [
                "usgs_gauge_stage",
                "weekend_gap_shock",
                "enverus_permian_rigs",
                "enverus_gulf_coast_rigs"
            ],
            "retrain_action": "retrain_regional_models",
            "retrain_command": "python scripts/manage_regions.py retrain --all"
        },
        "database_migrations": [
            {
                "id": "20260917_add_gauge_stations",
                "description": "Adds inland river gauge telemetry table",
                "automatic": True
            },
            {
                "id": "20260918_add_reachability_telemetry",
                "description": "Adds multi-protocol reachability tracking columns",
                "automatic": True
            },
            {
                "id": "20261010_add_discord_subscriptions",
                "description": "Adds multi-subscriber Discord webhook and direct message subscription registry table and indexes",
                "automatic": True
            },
            {
                "id": "20261012_add_unmapped_zip_telemetry",
                "description": "Adds persistent cross-run out-of-metro ZIP code query demand tracking table",
                "automatic": True
            },
            {
                "id": "20261022_create_edgar_8k_seen_table",
                "description": "Adds permanent edge deduplication table for SEC EDGAR 8-K filings in Cloudflare D1",
                "automatic": True
            },
            {
                "id": "20261024_create_queue_dlq_records_table",
                "description": "Adds dead-letter queue records table for Cloudflare Queue batch consumption triage in Cloudflare D1",
                "automatic": True
            }
        ],
        "agent_action_items": [
            "Verify optional environment variables are documented or defaulted.",
            "Inspect regional calibration model weights: run `python scripts/manage_regions.py check`.",
            "Execute `pytest tests/` to confirm all regression tests pass."
        ]
    }
    return manifest


def save_release_manifest(filepath: str | None = None) -> str:
    """Compiles and writes RELEASE_MANIFEST.json and docs/api/v1/system/releases/latest.json to disk."""
    from src.storage_config import resolve_docs_path

    if filepath is None:
        filepath = MANIFEST_FILE_PATH
    manifest = generate_release_manifest()
    try:
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)
        logger.info(f"Generated release manifest at {filepath}")

        # Also write static endpoint for GitHub Pages / docs
        static_api_path = resolve_docs_path("api", "v1", "system", "releases", "latest.json")
        os.makedirs(os.path.dirname(static_api_path), exist_ok=True)
        with open(static_api_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)
        logger.info(f"Generated static API release manifest at {static_api_path}")
    except Exception as e:
        logger.error(f"Failed to write release manifest to {filepath}: {e}")
    return filepath


if __name__ == "__main__":
    out_path = save_release_manifest()
    print(f"Release manifest saved to {out_path}")
