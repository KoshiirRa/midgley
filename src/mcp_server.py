"""
Model Context Protocol (MCP) Server (src/mcp_server.py)
Exposes Midgley unleaded gas price forecasting tools, resources, and prompt templates
for external LLMs, AI agents (Claude Desktop, Antigravity, ChatGPT), and chatbots.
"""

import os
import json
import asyncio
import logging
from typing import Any, Sequence, Optional, Dict

import mcp.server.stdio
import mcp.types as types
from mcp.server import Server

from src.api_server import (
    _get_live_prices_impl,
    _get_forecast_impl,
    _get_combined_impl,
    SCENARIOS_CATALOG,
    SimulateRequest,
    simulate_shock
)

import contextvars

logger = logging.getLogger(__name__)

# Active session context for MCP requests over HTTP transport (Issue #431, #458)
_mcp_context_var: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar(
    "_mcp_context_var", default=None
)


def set_active_mcp_session_context(context: Optional[Dict[str, Any]]) -> None:
    """Sets the authenticated user context for the active MCP session in the current context."""
    _mcp_context_var.set(context)


def get_active_mcp_session_context() -> Optional[Dict[str, Any]]:
    """Retrieves the authenticated user context for the active MCP session in the current context."""
    return _mcp_context_var.get()


# Initialize MCP Server instance
app = Server("midgley-gas-prices")



async def list_tools() -> list[types.Tool]:
    """Exposes MCP tools available for agent function calling."""
    return [
        types.Tool(
            name="get_live_gas_prices",
            description="Fetches real-time unleaded gasoline pump prices by locale (national, tulsa, newark, cincinnati, oakland) or US zip code from GasBuddy GraphQL / AAA scraper feeds.",
            inputSchema={
                "type": "object",
                "properties": {
                    "locale": {
                        "type": "string",
                        "description": "Locale identifier (national, tulsa, newark, cincinnati, oakland, bayarea)",
                        "default": "national"
                    },
                    "zip_code": {
                        "type": "string",
                        "description": "Optional 5-digit US zip code for station-level GasBuddy search"
                    }
                }
            }
        ),
        types.Tool(
            name="get_gas_price_prediction",
            description="Returns Midgley 5-day out-of-time quantitative gasoline price forecast, expected dollar delta, projected direction (UP/DOWN/FLAT), and historical hit rate.",
            inputSchema={
                "type": "object",
                "properties": {
                    "locale": {
                        "type": "string",
                        "description": "Target locale code (national, tulsa, newark, cincinnati, oakland)",
                        "default": "national"
                    },
                    "days": {
                        "type": "integer",
                        "description": "Forecast horizon in days (default 5)",
                        "default": 5
                    }
                }
            }
        ),
        types.Tool(
            name="get_live_and_forecast",
            description="Unified tool returning current live pump price, predicted 5-day target forecast, regional rack margin, and top news/weather drivers.",
            inputSchema={
                "type": "object",
                "properties": {
                    "locale": {
                        "type": "string",
                        "description": "Target locale code (national, tulsa, newark, cincinnati, oakland)",
                        "default": "national"
                    }
                }
            }
        ),
        types.Tool(
            name="list_market_shock_scenarios",
            description="Lists all physical refinery outage, weather disaster, and geopolitical shock scenarios augmented with seasonal plausibility tiers (ACTIVE_THREAT, SEASONALLY_PLAUSIBLE, SEASONALLY_DORMANT, EVERGREEN, PROSPECTIVE_FORWARD) and live telemetry triggers.",
            inputSchema={
                "type": "object",
                "properties": {
                    "active_only": {
                        "type": "boolean",
                        "description": "Filter for currently active / plausible scenarios only (default: false)",
                        "default": False
                    },
                    "locale": {
                        "type": "string",
                        "description": "Optional metro hub code filter (e.g. tulsa, oakland, port_st_lucie, national)"
                    },
                    "target_date": {
                        "type": "string",
                        "description": "Optional target evaluation date (YYYY-MM-DD)"
                    }
                }
            }
        ),
        types.Tool(
            name="simulate_fuel_market_shock",
            description="Simulates counterfactual physical refinery outages, weather disasters, or geopolitical chokepoints with seasonal and climatological plausibility gating (e.g. greenville_hurricane, polar_vortex_freeze, summer_refinery_thermal_cutback, carb_transition, pge_psps_shutoff, hormuz_blockade, suez_rerouting, tulsa_tornado, hayward_quake).",
            inputSchema={
                "type": "object",
                "properties": {
                    "locale": {
                        "type": "string",
                        "description": "Target locale code (national, tulsa, newark, cincinnati, oakland, greenville, charlotte, port_st_lucie)",
                        "default": "national"
                    },
                    "scenario_id": {
                        "type": "string",
                        "description": "Scenario ID to simulate",
                        "default": "hormuz_blockade",
                        "enum": list(SCENARIOS_CATALOG.keys())
                    },
                    "custom_shock_pct": {
                        "type": "number",
                        "description": "Optional custom shock percentage override (e.g. 0.05 for +5%)"
                    },
                    "target_date": {
                        "type": "string",
                        "description": "Optional target evaluation date (YYYY-MM-DD) for seasonal plausibility scoring"
                    },
                    "enable_cohort_simulation": {
                        "type": "boolean",
                        "description": "Optional toggle for 4-persona multi-agent market simulation (defaults to system config)"
                    },
                    "custom_headline": {
                        "type": "string",
                        "description": "Optional custom breaking headline prose for dynamic shock modeling"
                    }
                },
                "required": ["scenario_id"]
            }
        ),
        types.Tool(
            name="get_live_diesel_prices",
            description="Returns live Ultra-Low Sulfur Diesel (ULSD) feed availability status. Currently returns an explicit unavailable result without placeholder prices or spreads pending verified live feed integration (Issue #41 / Issue #880).",
            inputSchema={
                "type": "object",
                "properties": {}
            }
        ),
        types.Tool(
            name="get_diesel_forecast",
            description="Returns 5-day ULSD wholesale and regional retail diesel forecast availability status. Currently returns an explicit unavailable result without numeric projections until a production-validated diesel model is available (Issue #880); caller-supplied prices do not enable inference.",
            inputSchema={
                "type": "object",
                "properties": {
                    "rbob": {"type": "number", "description": "Optional RBOB futures input ($/gal); does not enable disabled synthetic inference."},
                    "ulsd": {"type": "number", "description": "Optional ULSD futures input ($/gal); does not enable disabled synthetic inference."},
                    "wti": {"type": "number", "description": "Optional WTI crude input ($/bbl); does not enable disabled synthetic inference."}
                }
            }
        ),
        types.Tool(
            name="simulate_diesel_market_shock",
            description="Simulates counterfactual physical, weather, and geopolitical diesel shock scenarios (EXPERIMENTAL_SIMULATION, is_simulation: true) using caller-supplied or clearly labeled illustrative anchors without live retail lookups or production writes.",
            inputSchema={
                "type": "object",
                "properties": {
                    "scenario": {
                        "type": "string",
                        "default": "colonial_line2_outage",
                        "description": "Scenario key: colonial_line2_outage, northeast_polar_vortex, midwest_harvest_surge, imo_2020_marine_fuel_spike, winter_grid_emergency_backup"
                    },
                    "base_ulsd": {"type": "number", "description": "Optional caller-supplied base ULSD futures price ($/gal); uses illustrative anchor when omitted."},
                    "retail_anchors": {
                        "type": "object",
                        "additionalProperties": {"type": "number"},
                        "description": "Optional mapping of locale keys to caller-supplied retail diesel anchors ($/gal); uses clearly labeled illustrative anchors when omitted."
                    }
                }
            }
        ),
        types.Tool(
            name="query_knowledge_graph",
            description="Queries Knowledge Graph topology, refineries, pipelines, chokepoints, PADDs, and metro relations.",
            inputSchema={
                "type": "object",
                "properties": {
                    "entity": {
                        "type": "string",
                        "description": "Optional entity name or ID to filter sub-graph (e.g. 'Chevron_Richmond', 'Oakland_CA')"
                    },
                    "depth": {
                        "type": "integer",
                        "default": 2,
                        "description": "Graph traversal depth"
                    }
                }
            }
        ),
        types.Tool(
            name="retrieve_event_precedents",
            description="Searches episodic agent memory for historical qualitative shock analogs and model agreement scores.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Headline or market event query string (e.g. 'refinery explosion heatwave')"
                    },
                    "top_k": {
                        "type": "integer",
                        "default": 3,
                        "description": "Max precedents to return"
                    }
                },
                "required": ["query"]
            }
        ),
        types.Tool(
            name="get_usgs_water_telemetry",
            description="Fetches real-time USGS streamflow, gage height, water temperature, and specific conductance telemetry across inland waterways and refining corridors (Issue #56).",
            inputSchema={
                "type": "object",
                "properties": {
                    "cluster": {
                        "type": "string",
                        "description": "Optional regional cluster: inland_barge, gulf_coast, bay_area, delaware, tulsa, florida",
                        "default": "all"
                    }
                }
            }
        ),
        types.Tool(
            name="get_pirate_weather_telemetry",
            description="Fetches high-resolution NOAA HRRR / ERA5 weather reanalysis and physical risk indices for energy refining hubs and transit corridors via Pirate Weather (Issue #442).",
            inputSchema={
                "type": "object",
                "properties": {
                    "hub": {
                        "type": "string",
                        "description": "Refining hub or regional metro: tulsa_cushing, delaware_city, cincinnati_catlettsburg, oakland_richmond, greenville_selma, charlotte_paw_creek, port_st_lucie_everglades, gulf_coast_houston",
                        "default": "tulsa_cushing"
                    },
                    "target_date": {
                        "type": "string",
                        "description": "Optional ISO date (YYYY-MM-DD) for historical reanalysis (timemachine mode). Defaults to live."
                    }
                }
            }
        ),
        types.Tool(
            name="get_usgs_seismic_telemetry",
            description="Fetches real-time USGS earthquake and ground shaking telemetry evaluated against critical petroleum refining, pipeline, and storage infrastructure (Issue #55).",
            inputSchema={
                "type": "object",
                "properties": {
                    "corridor": {
                        "type": "string",
                        "description": "Regional corridor filter: bay_area, cushing_ok, socal, mid_atlantic, new_madrid, or 'all'",
                        "default": "bay_area"
                    },
                    "days": {
                        "type": "integer",
                        "description": "Rolling window in days (default: 30)",
                        "default": 30
                    },
                    "min_mag": {
                        "type": "number",
                        "description": "Optional minimum magnitude threshold"
                    }
                }
            }
        ),
        types.Tool(
            name="get_refinery_aqi_anomalies",
            description="Fetches real-time multi-feed air quality metrics (PurpleAir, OpenAQ, EPA AirNow) and flaring outage anomaly scores for petroleum refining hubs (Issue #54 & #73).",
            inputSchema={
                "type": "object",
                "properties": {
                    "corridor": {
                        "type": "string",
                        "description": "Regional corridor filter: bay_area, tulsa, delaware_valley, tri_state, carolinas_coastal, carolinas_piedmont, south_florida, or 'all'",
                        "default": "bay_area"
                    }
                }
            }
        ),
        types.Tool(
            name="get_regional_ozone_alerts",
            description="Fetches official EPA AirNow ground-level ozone (O3) action alerts and statutory seasonal Reid Vapor Pressure (RVP) summer-blend compliance surcharges (Issue #73).",
            inputSchema={
                "type": "object",
                "properties": {
                    "corridor": {
                        "type": "string",
                        "description": "Regional corridor filter: bay_area, tulsa, delaware_valley, tri_state, carolinas_coastal, carolinas_piedmont, south_florida, or 'all'",
                        "default": "all"
                    },
                    "zip_code": {
                        "type": "string",
                        "description": "Optional 5-digit US ZIP code to query EPA AirNow directly"
                    }
                }
            }
        ),
        types.Tool(
            name="search_academic_literature",
            description="Searches peer-reviewed academic literature across OpenAlex and Semantic Scholar for energy economics, petroleum refining, and fuel market dynamics (Issue #263, #264, #266).",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search topic or keywords (e.g., 'gasoline crack spread price asymmetry', 'refinery outage pass-through')"
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max papers to return (default: 5)",
                        "default": 5
                    },
                    "source": {
                        "type": "string",
                        "description": "Academic engine filter: 'all', 'openalex', or 'semantic_scholar'",
                        "default": "all",
                        "enum": ["all", "openalex", "semantic_scholar"]
                    }
                },
                "required": ["query"]
            }
        ),
        types.Tool(
            name="get_academic_paper_tldr",
            description="Fetches automated single-sentence TL;DR summary, citation counts, and open-access PDF for a specific academic paper by DOI or ID (Issue #264 & #266).",
            inputSchema={
                "type": "object",
                "properties": {
                    "paper_id_or_doi": {
                        "type": "string",
                        "description": "Paper DOI, OpenAlex ID, or Semantic Scholar paperId"
                    }
                },
                "required": ["paper_id_or_doi"]
            }
        )
    ]


async def call_tool(
    name: str, arguments: dict | None
) -> list[types.TextContent | types.ImageContent | types.EmbeddedResource]:
    """Executes requested tool and returns JSON formatted text response."""
    args = arguments or {}

    try:
        if name == "get_live_gas_prices":
            locale = args.get("locale", "national")
            zip_code = args.get("zip_code")
            res = _get_live_prices_impl(locale=locale, zip_code=zip_code)
            return [types.TextContent(type="text", text=json.dumps(res, indent=2))]

        elif name == "get_gas_price_prediction":
            locale = args.get("locale", "national")
            days = int(args.get("days", 5))
            res = _get_forecast_impl(locale=locale, days=days)
            return [types.TextContent(type="text", text=json.dumps(res, indent=2))]

        elif name == "get_live_and_forecast":
            locale = args.get("locale", "national")
            res = _get_combined_impl(locale=locale)
            return [types.TextContent(type="text", text=json.dumps(res, indent=2))]

        elif name == "list_market_shock_scenarios":
            from src.scenario_engine import get_all_scenarios_with_plausibility
            active_only = bool(args.get("active_only", False))
            locale = args.get("locale")
            target_date = args.get("target_date")
            res = get_all_scenarios_with_plausibility(
                target_date=target_date,
                active_only=active_only,
                locale=locale,
                include_prospective=True,
                live_telemetry=True
            )
            return [types.TextContent(type="text", text=json.dumps(res, indent=2))]

        elif name == "simulate_fuel_market_shock":
            locale = args.get("locale", "national")
            scenario_id = args.get("scenario_id", "hormuz_blockade")
            custom_shock_pct = args.get("custom_shock_pct")
            target_date = args.get("target_date")
            enable_cohort_simulation = args.get("enable_cohort_simulation")
            custom_headline = args.get("custom_headline")

            # Validate caller tier permissions when invoked over authenticated HTTP MCP transport (Issue #431)
            ctx = get_active_mcp_session_context()
            if ctx is not None:
                tier = ctx.get("tier", "basic").lower()
                is_testing = os.environ.get("TESTING") == "1"
                if (enable_cohort_simulation or custom_headline) and tier != "privileged" and not is_testing:
                    # Gracefully disallow unprivileged LLM execution
                    enable_cohort_simulation = False
                    custom_headline = None

            req = SimulateRequest(
                scenario_id=scenario_id,
                locale=locale,
                custom_shock_pct=custom_shock_pct,
                target_date=target_date,
                enable_cohort_simulation=enable_cohort_simulation,
                custom_headline=custom_headline
            )
            res = simulate_shock(req)
            return [types.TextContent(type="text", text=json.dumps(res, indent=2))]

        elif name == "get_live_diesel_prices":
            from src.api_server import get_diesel_live_prices
            res = get_diesel_live_prices()
            return [types.TextContent(type="text", text=json.dumps(res, indent=2))]

        elif name == "get_diesel_forecast":
            from src.api_server import get_diesel_forecast
            rbob = float(args["rbob"]) if args.get("rbob") is not None else None
            ulsd = float(args["ulsd"]) if args.get("ulsd") is not None else None
            wti = float(args["wti"]) if args.get("wti") is not None else None
            res = get_diesel_forecast(rbob=rbob, ulsd=ulsd, wti=wti)
            return [types.TextContent(type="text", text=json.dumps(res, indent=2))]

        elif name == "simulate_diesel_market_shock":
            from src.api_server import simulate_diesel_shock_endpoint
            scenario = args.get("scenario", "colonial_line2_outage")
            base_ulsd = float(args["base_ulsd"]) if args.get("base_ulsd") is not None else None
            retail_anchors = args.get("retail_anchors")
            res = simulate_diesel_shock_endpoint(
                scenario=scenario,
                base_ulsd=base_ulsd,
                retail_anchors=retail_anchors,
            )
            return [types.TextContent(type="text", text=json.dumps(res, indent=2))]

        elif name == "query_knowledge_graph":
            from src.knowledge_graph import kg_engine
            entity = args.get("entity")
            depth = int(args.get("depth", 2))
            if entity:
                matched = kg_engine.resolve_entities_in_text(entity) or [entity]
                schema = kg_engine.get_subgraph_context(matched, depth=depth)
                res = schema.to_dict()
            else:
                res = kg_engine.export_topology_dict()
            return [types.TextContent(type="text", text=json.dumps(res, indent=2))]

        elif name == "retrieve_event_precedents":
            from src.knowledge_graph import kg_engine
            query = args.get("query", "")
            top_k = int(args.get("top_k", 3))
            res = kg_engine.find_historical_precedents(query, top_k=top_k)
            return [types.TextContent(type="text", text=json.dumps(res, indent=2))]

        elif name == "get_usgs_water_telemetry":
            from src.usgs_water_feed import USGSWaterFeedConnector
            cluster = args.get("cluster")
            connector = USGSWaterFeedConnector()
            res = connector.fetch_live_water_telemetry(cluster=cluster)
            return [types.TextContent(type="text", text=json.dumps(res, indent=2))]

        elif name == "get_pirate_weather_telemetry":
            from src.noaa_weather import PirateWeatherConnector
            hub = args.get("hub", "tulsa_cushing")
            target_date = args.get("target_date")
            connector = PirateWeatherConnector()
            res = connector.fetch_hub_weather(hub_name_or_code=hub, target_date=target_date)
            return [types.TextContent(type="text", text=json.dumps(res, indent=2))]

        elif name == "get_usgs_seismic_telemetry":
            from src.usgs_seismic import USGSSeismicConnector
            corridor = args.get("corridor", "bay_area")
            days = int(args.get("days", 30))
            min_mag = args.get("min_mag")
            if min_mag is not None:
                min_mag = float(min_mag)
            corr_arg = None if corridor == "all" else corridor
            connector = USGSSeismicConnector()
            res = connector.fetch_live_seismic_telemetry(corridor=corr_arg, days=days, min_mag=min_mag)
            return [types.TextContent(type="text", text=json.dumps(res, indent=2))]

        elif name == "get_refinery_aqi_anomalies":
            from src.aqi_feed import AQIFeedConnector
            corridor = args.get("corridor", "bay_area")
            corr_arg = None if corridor == "all" else corridor
            connector = AQIFeedConnector()
            res = connector.fetch_live_aqi_telemetry(corridor=corr_arg)
            return [types.TextContent(type="text", text=json.dumps(res, indent=2))]

        elif name == "get_regional_ozone_alerts":
            from src.aqi_feed import AQIFeedConnector
            connector = AQIFeedConnector()
            zip_code = args.get("zip_code")
            if zip_code:
                airnow_res = connector.fetch_airnow_aqi(zip_code)
                rvp_res = connector.get_seasonal_rvp_surcharge(
                    corridor_or_zip=zip_code,
                    ozone_aqi=airnow_res.get("ozone_aqi"),
                    is_action_day=airnow_res.get("is_ozone_action_day", False)
                )
                res = {
                    "status": "SUCCESS",
                    "airnow": airnow_res,
                    "seasonal_rvp_compliance": rvp_res
                }
            else:
                corridor = args.get("corridor", "all")
                corr_arg = None if corridor == "all" else corridor
                res = connector.fetch_live_aqi_telemetry(corridor=corr_arg)
            return [types.TextContent(type="text", text=json.dumps(res, indent=2))]
        elif name == "search_academic_literature":
            query = args.get("query", "")
            limit = int(args.get("limit", 5))
            source = args.get("source", "all")
            results = {}

            if source in ["all", "openalex"]:
                try:
                    from src.academic_openalex import OpenAlexConnector
                    oa = OpenAlexConnector()
                    results["openalex"] = oa.search_energy_literature(topic=query, limit=limit)
                except Exception as e:
                    results["openalex_error"] = str(e)

            if source in ["all", "semantic_scholar"]:
                try:
                    from src.semantic_scholar_feed import SemanticScholarConnector
                    ss = SemanticScholarConnector()
                    results["semantic_scholar"] = ss.search_papers(query=query, limit=limit)
                except Exception as e:
                    results["semantic_scholar_error"] = str(e)

            return [types.TextContent(type="text", text=json.dumps({"query": query, "results": results}, indent=2))]

        elif name == "get_academic_paper_tldr":
            paper_id_or_doi = args.get("paper_id_or_doi", "")
            from src.semantic_scholar_feed import SemanticScholarConnector
            ss = SemanticScholarConnector()
            tldr = ss.get_paper_tldr(paper_id_or_doi)
            res = {
                "paper_id_or_doi": paper_id_or_doi,
                "tldr": tldr,
                "status": "SUCCESS" if tldr else "NOT_FOUND"
            }
            return [types.TextContent(type="text", text=json.dumps(res, indent=2))]

        else:
            raise ValueError(f"Unknown tool name: {name}")

    except Exception as e:
        logger.error(f"Error executing MCP tool '{name}': {e}")
        err_res = {"status": "error", "tool": name, "message": str(e)}
        return [types.TextContent(type="text", text=json.dumps(err_res, indent=2))]


async def list_resources() -> list[types.Resource]:
    """Exposes static context resources for Midgley supported locales."""
    locales = ["national", "tulsa", "newark", "cincinnati", "greenville", "charlotte", "oakland", "bayarea"]
    resources = []
    for loc in locales:
        resources.append(
            types.Resource(
                uri=f"resource://midgley/locales/{loc}",
                name=f"Midgley Market & Forecast Snapshot ({loc.upper()})",
                description=f"Complete baseline snapshot, 5-day forecast, error metrics, and key drivers for {loc}.",
                mimeType="application/json"
            )
        )
    return resources


async def read_resource(uri: str) -> str:
    """Reads snapshot data for requested resource URI."""
    if uri.startswith("resource://midgley/locales/"):
        locale = uri.replace("resource://midgley/locales/", "")
        res = _get_combined_impl(locale=locale)
        return json.dumps(res, indent=2)
    raise ValueError(f"Resource not found: {uri}")


async def list_prompts() -> list[types.Prompt]:
    """Exposes prompt templates for financial executive summaries."""
    return [
        types.Prompt(
            name="market_summary",
            description="System prompt helper instructing an LLM to generate an unleaded gas price intelligence summary.",
            arguments=[
                types.PromptArgument(
                    name="locale",
                    description="Target locale for intelligence summary (national, tulsa, newark, cincinnati, oakland)",
                    required=False
                )
            ]
        )
    ]


async def get_prompt(name: str, arguments: dict[str, str] | None) -> types.GetPromptResult:
    """Generates structured prompt template."""
    if name == "market_summary":
        args = arguments or {}
        locale = args.get("locale", "national")
        snapshot = _get_combined_impl(locale=locale)

        prompt_text = (
            f"You are Antigravity Energy & Commodity Analyst. Analyze the following real-time gas price "
            f"and 5-day forecast snapshot for '{locale.upper()}':\n\n"
            f"```json\n{json.dumps(snapshot, indent=2)}\n```\n\n"
            f"Provide a concise, professional executive briefing covering:\n"
            f"1. Current Retail / Wholesale Pump Price & Source Data\n"
            f"2. 5-Day Projected Forecast Target & Expected Directional Hit Confidence\n"
            f"3. Key Geopolitical, Weather, Refining, and Regulatory Drivers\n"
            f"4. Operational Risk Advice for Fleet & Fuel Buyers."
        )

        return types.GetPromptResult(
            description=f"Midgley Gas Price Intelligence Brief for {locale.upper()}",
            messages=[
                types.PromptMessage(
                    role="user",
                    content=types.TextContent(type="text", text=prompt_text)
                )
            ]
        )
    raise ValueError(f"Prompt not found: {name}")


# Register request handlers on low-level Server instance
async def _handle_list_tools(req: types.PaginatedRequestParams) -> types.ListToolsResult:
    tools = await list_tools()
    return types.ListToolsResult(tools=tools)

async def _handle_call_tool(req: types.CallToolRequestParams) -> types.CallToolResult:
    res = await call_tool(req.name, req.arguments)
    return types.CallToolResult(content=res)

async def _handle_list_resources(req: types.PaginatedRequestParams) -> types.ListResourcesResult:
    resources = await list_resources()
    return types.ListResourcesResult(resources=resources)

async def _handle_read_resource(req: types.ReadResourceRequestParams) -> types.ReadResourceResult:
    content = await read_resource(req.uri)
    return types.ReadResourceResult(
        contents=[
            types.TextResourceContents(
                uri=req.uri,
                mimeType="application/json",
                text=content
            )
        ]
    )

async def _handle_list_prompts(req: types.PaginatedRequestParams) -> types.ListPromptsResult:
    prompts = await list_prompts()
    return types.ListPromptsResult(prompts=prompts)

async def _handle_get_prompt(req: types.GetPromptRequestParams) -> types.GetPromptResult:
    return await get_prompt(req.name, req.arguments)


app.add_request_handler("tools/list", types.PaginatedRequestParams, _handle_list_tools)
app.add_request_handler("tools/call", types.CallToolRequestParams, _handle_call_tool)
app.add_request_handler("resources/list", types.PaginatedRequestParams, _handle_list_resources)
app.add_request_handler("resources/read", types.ReadResourceRequestParams, _handle_read_resource)
app.add_request_handler("prompts/list", types.PaginatedRequestParams, _handle_list_prompts)
app.add_request_handler("prompts/get", types.GetPromptRequestParams, _handle_get_prompt)


async def main():
    """Runs stdio server loop when executed directly."""
    logger.info("Starting Midgley MCP Server in stdio mode...")
    async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
        await app.run(
            read_stream,
            write_stream,
            app.create_initialization_options()
        )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
