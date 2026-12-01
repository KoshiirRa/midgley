"""
Regional Metadata Loader & Storage Specification Module (src/regional_metadata.py)

Decouples regional econometric descriptions, refining logistics, tax structures,
and delivery hub dynamics from web UI presentation code by reading structured JSON
profiles under data/regional_metadata/.
"""

import os
import json
import logging
from typing import Dict, Any, Optional, List, Tuple

logger = logging.getLogger(__name__)

# Base directory for regional JSON profiles
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REGIONAL_METADATA_DIR = os.path.join(PROJECT_ROOT, "data", "regional_metadata")

# Cache in-memory for fast lookup
_METADATA_CACHE: Dict[str, Dict[str, Any]] = {}


# Region ID aliases for resilient metadata discovery
REGION_ALIASES: Dict[str, str] = {
    "newark": "newark_de",
    "tulsa": "tulsa_ok",
    "cincinnati": "cincinnati_oh",
    "greenville": "greenville_nc",
    "charlotte": "charlotte_nc",
    "oakland": "oakland_ca",
    "bayarea": "bayarea_ca",
    "bay_area": "bayarea_ca",
    "sf_bay_area": "bayarea_ca",
    "san_francisco": "bayarea_ca",
    "port_st_lucie": "port_st_lucie_fl",
    "portstlucie": "port_st_lucie_fl",
    "chicago": "chicago_il",
    "greater_chicago": "chicago_il",
    "houston": "houston_tx",
    "houston_metro": "houston_tx",
    "los_angeles": "los_angeles_ca",
    "la": "los_angeles_ca",
    "la_basin": "los_angeles_ca",
    "socal": "los_angeles_ca",
    "denver": "denver_co",
    "denver_metro": "denver_co",
    "rocky_mountain": "denver_co",
    "new_york": "new_york_ny",
    "nyc": "new_york_ny",
    "ny_state": "new_york_ny",
    "ny_harbor": "new_york_ny",
    "new_york_metro": "new_york_ny",
    "seattle": "seattle_wa",
    "puget_sound": "seattle_wa",
    "pnw": "seattle_wa",
    "phoenix": "phoenix_az",
    "phx": "phoenix_az",
    "desert_southwest": "phoenix_az",
    "anchorage": "anchorage_ak",
    "kenai": "anchorage_ak",
    "alaska": "anchorage_ak",
    "honolulu": "honolulu_hi",
    "oahu": "honolulu_hi",
    "hawaii": "honolulu_hi",
    "guam": "guam_gu",
    "guam_gu": "guam_gu",
    "hagatna": "guam_gu",
    "apra_harbor": "guam_gu",
    "padd7": "guam_gu",
    "padd_7": "guam_gu",
    "san_juan": "san_juan_pr",
    "san_juan_pr": "san_juan_pr",
    "puerto_rico": "san_juan_pr",
    "pr": "san_juan_pr",
    "sju": "san_juan_pr",
    "padd6": "san_juan_pr",
    "padd_6": "san_juan_pr",
    "caribbean": "san_juan_pr",
    "boston": "boston_ma",
    "boston_ma": "boston_ma",
    "bos": "boston_ma",
    "new_england": "boston_ma",
    "padd1a": "boston_ma",
    "padd_1a": "boston_ma",
}


def get_regional_metadata(region_id: str) -> Dict[str, Any]:
    """
    Loads and returns the metadata profile dictionary for a given region_id
    (e.g., 'tulsa_ok', 'newark_de', 'cincinnati_oh', 'greenville_nc', 'charlotte_nc',
    'oakland_ca', 'bayarea_ca').
    """
    reg_clean = region_id.lower().strip().replace(" ", "_")
    target_id = REGION_ALIASES.get(reg_clean, reg_clean)

    if target_id in _METADATA_CACHE:
        return _METADATA_CACHE[target_id]

    json_path = os.path.join(REGIONAL_METADATA_DIR, f"{target_id}.json")
    if not os.path.exists(json_path):
        logger.warning(f"Regional metadata file not found at {json_path}. Returning fallback dict.")
        return _generate_fallback_metadata(target_id)

    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
            _METADATA_CACHE[target_id] = data
            return data
    except Exception as e:
        logger.error(f"Error reading regional metadata file {json_path}: {e}")
        return _generate_fallback_metadata(target_id)


def list_all_regional_metadata() -> Dict[str, Dict[str, Any]]:
    """
    Scans data/regional_metadata/ and returns a dictionary mapping region_id -> metadata profile.
    Excludes non-metro reference catalogs (such as EIA-820 refinery registries).
    """
    result = {}
    if not os.path.exists(REGIONAL_METADATA_DIR):
        return result

    for fname in os.listdir(REGIONAL_METADATA_DIR):
        if fname.endswith(".json") and not fname.startswith("eia_") and not fname.startswith("refiner"):
            region_id = fname[:-5]
            result[region_id] = get_regional_metadata(region_id)
    return result


def get_padd3_refineries() -> List[Dict[str, Any]]:
    """
    Loads and returns the list of EIA-820 PADD 3 Gulf Coast operating refineries,
    including geographic coordinates (latitude, longitude), company, facility name,
    subregion, and operable crude distillation capacity (bpd).
    """
    json_path = os.path.join(REGIONAL_METADATA_DIR, "eia_820_padd3_refineries.json")
    if not os.path.exists(json_path):
        logger.warning(f"EIA-820 PADD 3 refinery catalog not found at {json_path}.")
        return []
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            catalog = json.load(f)
            return catalog.get("refineries", [])
    except Exception as e:
        logger.error(f"Error loading EIA-820 PADD 3 refinery catalog: {e}")
        return []


def get_padd3_total_refinery_capacity_bpd() -> int:
    """
    Returns the total operable crude distillation capacity (bpd) for all registered
    PADD 3 Gulf Coast refineries in the EIA-820 catalog.
    """
    refineries = get_padd3_refineries()
    if refineries:
        return sum(r.get("operable_capacity_bpd", 0) for r in refineries)
    return 7818100



def render_regional_driver_cards_html(region_id: str) -> str:
    """
    Renders standardized Tailwind CSS visual cards detailing unique regional econometric drivers,
    refining logistics, tax structure, and physical infrastructure delivery dynamics for region_id.
    """
    meta = get_regional_metadata(region_id)
    theme_color = meta.get("theme_color", "emerald")
    icon_class = meta.get("icon_class", "fa-warehouse")

    eco = meta.get("econometric_drivers", {})
    ref = meta.get("refining_logistics", {})
    tax = meta.get("tax_structure", {})
    inf = meta.get("infrastructure_delivery", {})

    eco_title = eco.get("title", "Regional Econometric Drivers")
    eco_desc = eco.get("description", "")

    ref_title = ref.get("title", "Refining & Supply Logistics")
    ref_desc = ref.get("description", "")

    tax_title = tax.get("title", "Tax Structure & Statutory Overhead")
    tax_desc = tax.get("description", "")

    inf_title = inf.get("title", "Delivery Hub & Rack Margin")
    inf_desc = inf.get("description", "")
    latex_eq = inf.get("equation_latex", "")

    if latex_eq:
        inf_body = f"""<p>$${latex_eq}$$</p>
                    <p class="text-slate-400 pt-1">{inf_desc}</p>"""
    else:
        inf_body = f"<p>{inf_desc}</p>"

    html = f"""        <!-- Regional Econometric Drivers & Physical Infrastructure Factors -->
        <div class="p-6 rounded-2xl bg-slate-900 border border-slate-800 space-y-4">
            <h3 class="text-lg font-bold text-white flex items-center gap-2">
                <i class="fa-solid {icon_class} text-{theme_color}-400"></i> Regional Econometric Drivers & Physical Infrastructure Factors
            </h3>
            <div class="grid grid-cols-1 md:grid-cols-2 gap-4 text-xs text-slate-300">
                <div class="p-4 rounded-xl bg-slate-950 border border-slate-800/80 space-y-2">
                    <h4 class="font-bold text-{theme_color}-300 uppercase tracking-wider">{eco_title}</h4>
                    <p>{eco_desc}</p>
                </div>
                <div class="p-4 rounded-xl bg-slate-950 border border-slate-800/80 space-y-2">
                    <h4 class="font-bold text-blue-300 uppercase tracking-wider">{ref_title}</h4>
                    <p>{ref_desc}</p>
                </div>
                <div class="p-4 rounded-xl bg-slate-950 border border-slate-800/80 space-y-2">
                    <h4 class="font-bold text-amber-300 uppercase tracking-wider">{tax_title}</h4>
                    <p>{tax_desc}</p>
                </div>
                <div class="p-4 rounded-xl bg-slate-950 border border-slate-800/80 space-y-2 overflow-x-auto max-w-full">
                    <h4 class="font-bold text-purple-300 uppercase tracking-wider">{inf_title}</h4>
                    {inf_body}
                </div>
            </div>
        </div>"""
    return html


def _generate_fallback_metadata(region_id: str) -> Dict[str, Any]:
    return {
        "region_id": region_id,
        "display_name": region_id.replace("_", " ").title(),
        "theme_color": "emerald",
        "icon_class": "fa-warehouse",
        "econometric_drivers": {
            "title": "Regional Econometric Drivers",
            "description": f"Localized market dynamics calibrated for {region_id}."
        },
        "refining_logistics": {
            "title": "Refining & Supply Logistics",
            "description": "Regional refining infrastructure and distribution pipeline networks."
        },
        "tax_structure": {
            "title": "Tax Structure & Statutory Overhead",
            "description": "State motor fuel taxes, federal excise tax, and local environmental fees."
        },
        "infrastructure_delivery": {
            "title": "Delivery Hub & Rack Margins",
            "description": "Physical terminal dispatch and rack margin equations."
        },
        "shock_scenarios": []
    }
