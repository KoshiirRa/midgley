# Midgley MCP & REST API Gateway Documentation

The **Midgley MCP & REST API Gateway** exposes real-time unleaded gasoline pump price ingestion, 5-day out-of-time quantitative forecasting, counterfactual physical/geopolitical shock simulations, and Model Context Protocol (MCP) integrations for AI agents, LLMs, and external financial applications.

---

## 🚀 Quick Start & Endpoint Overview

* **Production Static JSON API (Zero-Cost CDN)**: `https://midgley.starfleetengineers.com/api/v1/`
* **Primary Dev API Base URL**: `http://localhost:8000` (or configured API Gateway)
* **Local Dev VM Direct Port**: `http://10.42.42.54:8000`
* **OpenAPI 3.1 Spec**: `https://midgley.starfleetengineers.com/openapi.json`
* **GPT Action Manifest**: `https://midgley.starfleetengineers.com/.well-known/ai-plugin.json`
* **MCP SSE Connection**: `http://localhost:8000/mcp/sse`

---

## 🌐 Production Zero-Cost Static JSON API (GitHub Pages CDN)

For lightweight client applications (such as mobile apps, automotive head units, and static dashboards) that do not require live parameter evaluation or real-time shock simulations, Midgley automatically exports pre-rendered, CDN-cached JSON feeds directly onto GitHub Pages on every daily forecast batch execution (`src/static_api_exporter.py`).

### Static Feed Endpoints
| URL Pattern | Method | Description |
| :--- | :--- | :--- |
| `https://midgley.starfleetengineers.com/api/v1/rbob.json` | `GET` | National Wholesale NYMEX RBOB Front-Month Futures 5-day forecast (matches `/national` HTML; strictly separated from AAA retail pump prices) |
| `https://midgley.starfleetengineers.com/api/v1/combined.json` | `GET` | Master index of retail locale combined live prices, 5-day forecasts, and top catalysts |
| `https://midgley.starfleetengineers.com/api/v1/combined_{locale}.json` | `GET` | Metro-specific combined feed (e.g., `combined_tulsa.json`, `combined_oakland.json`) |
| `https://midgley.starfleetengineers.com/api/v1/{locale}.json` | `GET` | Metro retail price and forecast payload alias |
| `https://midgley.starfleetengineers.com/api/v1/combined/{locale}.json` | `GET` | Sub-directory route alias for REST path compatibility |

### Available Locales for Static API
`national`, `tulsa`, `oakland`, `newark`, `cincinnati`, `greenville`, `charlotte`, `port_st_lucie`, `chicago`, `houston`, `los_angeles`, `denver`, `new_york`, `bayarea`

### Example Request
```bash
curl -s "https://midgley.starfleetengineers.com/api/v1/combined_tulsa.json"
```

### Static vs Dynamic Architecture
- **Static CDN Mode (GitHub Pages):** $0 infrastructure cost, 100% SLA global CDN delivery, zero server maintenance, ideal for end-user mobile/automotive apps (`midgley-auto`).
- **Dynamic Gateway Mode (`src/api_server.py`):** Real-time shock simulations (`/api/v1/forecast/simulate`), authenticated API key provisioning, webhooks, and Model Context Protocol (MCP) tool executions.

---

## 🔒 Security, Authentication & Key Management (Issue #40)

Midgley endpoints under `/api/v1/prices/*`, `/api/v1/forecast/*`, `/api/v1/combined*`, `/api/v1/diesel/*`, `/api/v1/connectors/headline-arena/submit`, and `/mcp/*` are secured with API Key authentication and per-key rate limiting (**default: 30 requests/minute**).

### Route Access Classification Matrix

| Route Category | Authentication Required | Header / Param | Description |
| :--- | :--- | :--- | :--- |
| **Public / Unauthenticated** | None | None | `/health`, `/`, `/api/v1/locales`, `/api/v1/system/*` (read-only), `/api/v1/telemetry/*`, `/api/v1/usgs/*`, `/api/v1/aqi/*`, `/api/v1/macro/*`, `/api/v1/graph/topology`, `/api/v1/graph/subgraph`, `/api/v1/memory/precedents`, `/metrics` |
| **Basic Tier API Key** | API Key (`basic` or `privileged`) | `X-API-Key`, `Authorization: Bearer`, or `?api_key=` | `/api/v1/rbob`, `/api/v1/prices/live`, `/api/v1/forecast/predict`, `/api/v1/forecast/batch`, `/api/v1/combined`, `/api/v1/combined/batch`, `/api/v1/forecast/scenarios`, `/api/v1/forecast/simulate` (standard catalog scenarios), `/api/v1/forecast/scoreboard`, `/api/v1/forecast/purged-cv`, `/api/v1/diesel/*`, `/mcp/*` (standard catalog simulations & queries) |
| **Privileged Tier API Key** | API Key (`privileged` only) | `X-API-Key`, `Authorization: Bearer`, or `?api_key=` | `/api/v1/forecast/simulate` (with custom headline / LLM cohort simulation), `/api/v1/connectors/headline-arena/submit`, `/api/v1/graph/ingest` |
| **Admin Secret Protected** | Admin Secret | `X-Admin-Secret` | `/api/v1/admin/keys` (POST, GET), `/api/v1/admin/keys/{prefix}` (DELETE), `/api/v1/forecast/cloud-sync` (POST), `/api/v1/system/cache-status?probe=true` |
| **HMAC Webhook Signed** | HMAC-SHA256 Signature + Timestamp | `X-Midgley-Signature`, `X-Signature-Timestamp` | `/api/v1/events/webhook`, `/api/v1/events/queue-consumer`, `/api/v1/events/poll` |

### Authentication Headers & Parameter Methods
Callers can authenticate using any of the following methods:
* **Header**: `X-API-Key: mg_prod_a1b2c3d4_...`
* **Bearer Token Header**: `Authorization: Bearer mg_prod_a1b2c3d4_...`
* **Query Parameter** (for SSE/browser connections): `?api_key=mg_prod_a1b2c3d4_...`

Master environment key `MIDGLEY_API_KEY` operates seamlessly alongside SQLite provisioned user keys (`data/security.db`) across all header and query parameter formats. Key verification and rate limiting use non-blocking asynchronous threads (`verify_key_async`, `check_rate_limit_async`) to prevent event-loop latency.

### Key Access Tiers
* 👑 **`privileged` tier**: Full multi-agent LLM inference (Google Gemini 3.8 Flash event analysis, MiroFish multi-agent cohort simulation, custom headline scenario shocks, knowledge graph ingestion, and headline arena benchmark submission).
* 🛡️ **`basic` tier**: Standard forecasts and catalog shocks. Routes event scoring to zero-cost fallback providers (Tier 3 Rule-Based Lexicon, SPC weather mapping, cached news vectors, standard linear Ridge baseline) to conserve Gemini tokens and Finlight API quotas. Calling privileged-only endpoints returns `HTTP 403 Forbidden` (`Privileged API key tier required`).

### Key Provisioning Methods

#### Method A: Key Management CLI Utility (`scripts/manage_keys.py`)
Used by administrators directly on the host or `dev-vm` server:
```bash
# Provision a key for a user
python scripts/manage_keys.py create --user "alice" --tier privileged --env prod --rpm 30

# List active keys
python scripts/manage_keys.py list

# Revoke a key prefix
python scripts/manage_keys.py revoke --prefix mg_prod_a1b2c3d4
```

#### Method B: Admin REST API Gateway (`/api/v1/admin/keys`)
Secured by the `MIDGLEY_ADMIN_SECRET` environment variable (passed via `X-Admin-Secret` header). **Fail-Closed Security (Issue #341):** If `MIDGLEY_ADMIN_SECRET` is unset, empty, or whitespace-only on the server, all admin provisioning endpoints immediately fail closed with `HTTP 401 Unauthorized` (`Admin secret is not configured or invalid`). No default or fallback admin secret is permitted.

```bash
# Provision a new key programmatically
curl -X POST "http://localhost:8000/api/v1/admin/keys" \
  -H "X-Admin-Secret: $MIDGLEY_ADMIN_SECRET" \
  -H "Content-Type: application/json" \
  -d '{
    "user_id": "partner_app",
    "tier": "privileged",
    "environment": "prod",
    "rate_limit_rpm": 30
  }'

# List active keys
curl -X GET "http://localhost:8000/api/v1/admin/keys" \
  -H "X-Admin-Secret: $MIDGLEY_ADMIN_SECRET"

# Revoke a key by prefix
curl -X DELETE "http://localhost:8000/api/v1/admin/keys/mg_prod_a1b2c3d4" \
  -H "X-Admin-Secret: $MIDGLEY_ADMIN_SECRET"
```

---

## 📡 REST API Endpoints

### 1. `GET /api/v1/prices/live`
Fetches real-time unleaded gas price data using the multi-tiered fallback chain (GasBuddy GraphQL -> AAA Web Scraper -> EIA/yfinance Benchmark -> Prediction History -> Static Anchor) with 15-minute response caching.

**Query Parameters:**
* `locale` (optional, string): `national`, `tulsa`, `newark`, `cincinnati`, `greenville`, `charlotte`, `port_st_lucie`, `chicago`, `houston`, `los_angeles`, `denver`, `new_york`, `oakland`, `bayarea`. Default: `national`.
* `zip_code` (optional, string): 5-digit US zip code for station-level GasBuddy search.

**Example Request:**
```bash
curl -X GET "http://localhost:8000/api/v1/prices/live?locale=oakland" \
  -H "X-API-Key: $MIDGLEY_API_KEY"
```

---

### 2. `GET /api/v1/forecast/predict`
Generates 1-to-5 day out-of-time discrete quantitative price predictions, expected dollar delta, projected direction (UP/DOWN/FLAT), component-level feature attributions (XAI), and natural language driver summary text.

**Query Parameters:**
* `locale` (optional, string): Target locale code (`national`, `tulsa`, `newark`, `cincinnati`, `greenville`, `charlotte`, `port_st_lucie`, `chicago`, `houston`, `los_angeles`, `denver`, `new_york`, `oakland`, `bayarea`).
* `days` (optional, integer): Forecast horizon in days (1 to 30). Default: `5`.

**Example Request:**
```bash
curl -X GET "http://localhost:8000/api/v1/forecast/predict?locale=tulsa&days=5" \
  -H "X-API-Key: $MIDGLEY_API_KEY"
```

---

### 3. `POST /api/v1/forecast/batch` (Issue #377)
Generates 5-day out-of-time forecasts across multiple regional locales in a single batched HTTP request.

**Example Request:**
```bash
curl -X POST "http://localhost:8000/api/v1/forecast/batch" \
  -H "X-API-Key: $MIDGLEY_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "locales": ["national", "tulsa", "newark", "oakland"],
    "days": 5
  }'
```

---

### 4. `GET /api/v1/combined`
Unified endpoint returning live current pump price, predicted 5-day target forecast, regional rack margin, and key market drivers.

**Example Request:**
```bash
curl -X GET "http://localhost:8000/api/v1/combined?locale=cincinnati" \
  -H "X-API-Key: $MIDGLEY_API_KEY"
```

---

### 5. `POST /api/v1/combined/batch` (Issue #377)
Batch unified endpoint returning live current pump prices, 5-day forecasts, and top drivers for multiple locales concurrently.

**Example Request:**
```bash
curl -X POST "http://localhost:8000/api/v1/combined/batch" \
  -H "X-API-Key: $MIDGLEY_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "locales": ["national", "tulsa", "cincinnati", "port_st_lucie"]
  }'
```

---

### 6. `GET /api/v1/forecast/scoreboard`
Returns continuous out-of-time MLOps model accuracy metrics (MAE, RMSE, MAPE, Directional Hit Rate %, Naive Persistence MAE, Model MAE Uplift %, and paired Quant-vs-LLM attribution metrics) evaluated against actual ground-truth market prices.

**Query Parameters:**
* `locale` (optional, string): Filter by locale (`national`, `tulsa`, `newark`, `cincinnati`, `greenville`, `charlotte`, `port_st_lucie`, `chicago`, `houston`, `los_angeles`, `denver`, `new_york`, `oakland`, `bayarea`, `all`). Default: `all`.
* `window` (optional, string): Rolling evaluation window in days (`30`, `60`, `90`, `all`). Default: `30`.
* `horizon` (optional, string): Filter by forecast target horizon in days (`1`, `2`, `3`, `4`, `5`, `all`). Default: `all`.
* `include_retroactive` (optional, boolean): Restrict strictly to forward out-of-time predictions (`false`). Default: `false`.

**Nullable Quant-Comparison Fields (Issue #884):**
Rows without a recorded pure-quantitative baseline (`quant_baseline_5d_price`) remain in overall forecast and naive persistence metrics (`total_evaluations`, `mae_dollars`, `naive_persistence_mae`, `model_uplift_mae_pct`, `model_vs_persistence_win_rate_pct`) and are never imputed from persistence, hybrid forecasts, or other rows. In `summary`, `horizon_breakdown[*]`, and `regional_breakdown[*]`:
* `quant_compared_evaluations`, `llm_active_evaluations`, and `llm_tie_evaluations` are always integers (reporting `0` when no paired quant rows exist).
* `quant_baseline_mae`, `quant_baseline_mae_exact`, `quant_compared_hybrid_mae`, `quant_compared_hybrid_mae_exact`, `llm_mae_uplift_pct`, and `llm_vs_quant_win_rate_pct` return JSON `null` when `quant_compared_evaluations == 0` (rendered as `N/A` alongside the paired count in reports and telemetry views).
* `llm_active_win_rate_pct` returns JSON `null` when `llm_active_evaluations == 0` (including zero-pair and all-tie windows).
* Genuine ties where `quant_baseline_5d_price` equals the base or hybrid forecast are preserved and counted in `quant_compared_evaluations` and `llm_tie_evaluations`.

**Example Request:**
```bash
curl -X GET "http://localhost:8000/api/v1/forecast/scoreboard?locale=tulsa&window=30&horizon=5&include_retroactive=false" \
  -H "X-API-Key: $MIDGLEY_API_KEY"
```

---

### 7. `GET /api/v1/forecast/purged-cv`
Returns out-of-sample purged and combinatorial cross-validation metrics for Ridge, Stacking Ensemble, and Baseline models with enforced embargo gaps to ensure temporal leakage prevention.

**Example Request:**
```bash
curl -X GET "http://localhost:8000/api/v1/forecast/purged-cv" \
  -H "X-API-Key: $MIDGLEY_API_KEY"
```

---

### 8. `GET /api/v1/forecast/scenarios` & `POST /api/v1/forecast/simulate`
Discovers and executes counterfactual market shocks with seasonal plausibility gating and MiroFish multi-agent cohort simulation (`Agent_Refiner`, `Agent_Logistics`, `Agent_Consumer`, `Agent_Macro`).

**Example Request:**
```bash
curl -X POST "http://localhost:8000/api/v1/forecast/simulate" \
  -H "X-API-Key: $MIDGLEY_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "scenario_id": "port_st_lucie_hurricane",
    "locale": "port_st_lucie",
    "target_date": "2026-09-25",
    "enable_cohort_simulation": true
  }'
```

---

### 9. Distillate & Ultra-Low Sulfur Diesel (ULSD) Endpoints (Issues #41, #880)

> [!NOTE]
> **Experimental Containment (Issue #880):** Verified live ULSD feeds (Issue #41) and production-validated 5-day diesel forecasting are currently **unavailable**. REST clients, MCP agents, and downstream consumers (including `midgley-auto`) must check `status` and `available` before reading numeric diesel fields. Only the counterfactual shock simulator remains active, and it is always tagged `EXPERIMENTAL_SIMULATION` (`is_simulation: true`) with explicit baseline provenance and zero production writes.

* `GET /api/v1/diesel/live` (MCP tool: `get_live_diesel_prices`): Remains addressable and returns an explicit unavailable payload (`status: "unavailable"`, `available: false`, `response_generated_at`, `observation_timestamp: null`) with **no** hardcoded prices, derived crack spreads, or observation freshness timestamps while verified live diesel feeds remain unintegrated (Issue #41).
* `GET /api/v1/diesel/forecast` (MCP tool: `get_diesel_forecast`): Remains addressable and returns an explicit unavailable payload (`status: "unavailable"`, `available: false`, `wholesale_forecast: null`, `regional_retail_calibrations: null`) without numeric 5-day projections. Supplying optional `rbob`, `ulsd`, or `wti` query parameters does **not** enable synthetic Ridge inference.
* `GET /api/v1/diesel/simulate` (MCP tool: `simulate_diesel_market_shock`): Active counterfactual distillate market shock simulator (`colonial_line2_outage`, `northeast_polar_vortex`, `midwest_harvest_surge`, `imo_2020_marine_fuel_spike`, `winter_grid_emergency_backup`).
  * Accepts optional `base_ulsd` (`$/gal`) and optional `retail_anchors` (JSON object mapping locale keys to positive retail diesel prices in `$/gal` for REST, or JSON object in MCP).
  * Always returns `status: "EXPERIMENTAL_SIMULATION"`, `is_simulation: true`, `is_counterfactual: true`, and `provenance` distinguishing `CALLER_SUPPLIED` vs `ILLUSTRATIVE_ANCHOR` baselines (`uses_live_retail_lookup: false`, `writes_production_records: false`).
  * Never performs live retail lookups or writes benchmark, vintage, or production prediction records.

**Example Counterfactual Simulation Request:**
```bash
curl -X GET "http://localhost:8000/api/v1/diesel/simulate?scenario=colonial_line2_outage&base_ulsd=3.10" \
  -H "X-API-Key: $MIDGLEY_API_KEY"
```

---

### 10. Knowledge Graph Endpoints (Issue #230)

* `GET /api/v1/graph/topology`: Returns full knowledge graph topology (nodes, edges, node degrees) mapping refineries, pipelines, delivery hubs, and regulatory bodies.
* `GET /api/v1/graph/subgraph?entity={entity_name}&depth={depth}`: Traverses localized subgraph neighborhood around a specific entity.
* `POST /api/v1/graph/ingest`: Ingests a new event shock or observation into the persistent graph structure.

**Example Request:**
```bash
curl -X GET "http://localhost:8000/api/v1/graph/subgraph?entity=Colonial_Pipeline&depth=2"
```

---

### 11. Headline Arena Benchmarking Connectors (Issue #182 & #408)

* `GET /api/v1/connectors/headline-arena/status`: Returns current pending forecast cache status, submitted challenge ledger, and settlement rules.
* `POST /api/v1/connectors/headline-arena/submit`: Triggers forecast dispatching to Headline Arena civic / macro challenges.

**Example Request:**
```bash
curl -X GET "http://localhost:8000/api/v1/connectors/headline-arena/status"
```

---

### 12. Physical & Macro Data Feed Endpoints

* `GET /api/v1/macro/freight-tsi`: Returns U.S. Bureau of Transportation Statistics (BTS) Freight Transportation Services Index (TSI) and truck tonnage demand momentum.
* `GET /api/v1/macro/traffic-volume`: Returns Federal Highway Administration (FHWA) Monthly Traffic Volume Trends (TVT) and Vehicle Miles Traveled (VMT).
* `GET /api/v1/usgs/water_levels?cluster={cluster}`: Real-time river gage height, streamflow, and water temperature across 6 marine clusters.
* `GET /api/v1/usgs/seismic?corridor={corridor}`: Real-time USGS earthquake telemetry evaluated near refining assets.
* `GET /api/v1/aqi/live`: Fence-line air quality metrics (PurpleAir, OpenAQ, AirNow) for refinery flaring detection.
* `GET /api/v1/aqi/ozone-alerts`: EPA AirNow regional ground-level ozone action days and summer RVP compliance surcharges.

---

### 13. System Observability & Prometheus Metrics

* `GET /metrics` and `GET /api/v1/metrics`: Exports Prometheus-compatible plaintext metrics for scrape collectors (Grafana, Datadog).
* `GET /api/v1/system/quota`: Real-time safety valve quota accounting (Firecrawl 800/mo cap, Finlight 150/mo cap, IPASIS 100/day cap).
* `GET /api/v1/system/telemetry`: 7-day health audit across zero-cost open data connectors.
* `GET /api/v1/system/token-costs`: TokenTab cumulative LLM token consumption and USD costs.
* `GET /api/v1/system/cache-status`: 3-tier cache gateway health and edge probe latencies.

**Example Request:**
```bash
curl -s "http://localhost:8000/metrics"
```

---

### 14. Freeform Location Geocoding & Locale Fuel Tax Ingestion (Issues #622, #623)

Provides arbitrary nationwide location resolution (via 5-digit US ZIP code or GPS coordinates) with automatic mapping to calibrated econometric PADD hubs, regional rack margins, and granular point-in-time motor fuel tax pass-through schedules.

#### A. Freeform Location Resolution Endpoints
* `GET /api/v1/forecast/predict?zip_code={zip}`: Resolves 5-digit ZIP code to calibrated metro hub or state PADD fallback, returning 5-day forecast and tax regulatory burden.
* `GET /api/v1/forecast/predict?lat={lat}&lon={lon}`: Spatial resolution for arbitrary latitude/longitude coordinates.
* `GET /api/v1/prices/live?zip_code={zip}`: Scrapes real-time station-level retail prices for the target ZIP cluster.
* `GET /api/v1/location/resolve?zip_code={zip}&lat={lat}&lon={lon}`: Standalone resolution endpoint returning resolution tier (`METRO_CLUSTER_HIT`, `STATE_PADD_FALLBACK`, `SPATIAL_PROXIMITY_FALLBACK`), target state, PADD district, and applicable tax burden.

#### B. Motor Fuel Tax Lookup & 50-State Schedules (Issue #623)
* `GET /api/v1/tax/lookup?zip={zip}&lat={lat}&lon={lon}&target_date={YYYY-MM-DD}&as_of_date={YYYY-MM-DD}`: Returns itemized federal excise, point-in-time state excise (incorporating active emergency tax holidays), environmental UST fee, county/municipal LOFT adder (`data/local_tax_schedules.json`), and estimated sales tax ($/gal).
* `GET /api/v1/tax/schedule`: Returns the full 50-state + DC motor fuel tax schedule from `STATE_METADATA` / `IFTAFuelTaxConnector` alongside local option fuel tax (LOFT) schedule metadata.

**Example Tax Lookup Payload (`GET /api/v1/tax/lookup?zip=60601`):**
```json
{
  "status": "success",
  "locale": "Chicago, IL (PADD 2)",
  "state": "IL",
  "zip_code": "60601",
  "padd_region": "PADD 2",
  "tax_breakdown": {
    "federal_excise": 0.184,
    "state_excise": 0.47,
    "environmental_ust_fee": 0.011,
    "county_municipal_tax": 0.14,
    "sales_tax_est": 0.15,
    "total_tax_burden_per_gal": 0.955,
    "local_jurisdiction": "City of Chicago & Cook County (RTA)"
  }
}
```

---

## ⚡ Strategy 4 Incoming Webhook Gateway (`POST /api/v1/events/webhook`)

* **Endpoint:** `POST /api/v1/events/webhook`
* **Content-Type:** `application/json`
* **Security Headers:**
  * `X-Midgley-Signature: sha256=<hmac_hex>` (HMAC-SHA256 signature; **mandatory in production** under fail-closed security when `MIDGLEY_ENV=prod`).
  * `X-Signature-Timestamp: <unix_timestamp>` (Unix epoch seconds; prevents replay attacks by enforcing a $\pm 300\text{s}$ freshness window).
* **Signature Verification Algorithm (Issue #437):**
  1. If `X-Signature-Timestamp` is provided, the signature is computed over `f"{timestamp}.{raw_body_utf8}"`.
  2. The timestamp must fall within $|t_{\text{server}} - t_{\text{header}}| \le 300\text{ seconds}$.
  3. Constant-time comparison (`hmac.compare_digest`) validates authenticity.
* **Authentication Behavior:**
  - **Production (`MIDGLEY_ENV=prod`):** Fails closed with `401 Unauthorized` if `MIDGLEY_WEBHOOK_SECRET` is unset or signature is missing/invalid.
  - **Development (`MIDGLEY_ENV=dev` / `TESTING=1`):** Permits unauthenticated pushes when `MIDGLEY_WEBHOOK_SECRET` is unset for local testing convenience.

For provider integration recipes (Google Alerts, Zapier, IFTTT, TradingView), security matrix, and copy-pasteable HMAC signature snippets, see **[WEBHOOK_FORMATTING_GUIDE.md](docs/WEBHOOK_FORMATTING_GUIDE.md)**.

---

## 💬 Multi-Subscriber Discord Webhooks, Direct Message (DM) Alerts & `/midgley` Slash Commands (Issue #235)

Allows external fleet operators, regional traders, and individual members sharing a Discord server to subscribe to locale-filtered intraday shock revisions via either **Channel Incoming Webhooks (`delivery_type: "webhook"`)** or **Private Direct Messages (`delivery_type: "discord_dm"`)**, and interact with the Midgley Bot via `/midgley` slash commands without spamming server chat channels.

### 1. REST Subscription Endpoints (`src/api_server.py`)
* `POST /api/v1/notifications/discord/subscribe`: Registers a channel webhook or personal Discord User ID (`discord_user_id`) for locale-filtered alerts (`target_locales`, `minimum_shock_threshold`, `direction_filter`: `all_shocks` | `spikes_only` | `drops_only`). Encrypted at rest and protected by IPASIS IP reputation checks. Returns `subscription_id` and `manage_token`.
* `DELETE /api/v1/notifications/discord/subscriptions/{subscription_id}`: Unsubscribes a webhook or DM subscription using `?manage_token=...` or `X-Manage-Token` header.
* `GET /api/v1/notifications/discord/subscriptions/status`: *(Requires API Key)* Returns active subscriber counts grouped by metro hub and delivery type (`webhook` vs `discord_dm`).
* `POST /api/v1/notifications/discord/test`: Sends an immediate dry-run diagnostic embed to a Discord channel webhook or user DM.

### 2. Interactive `/midgley` Discord Slash Commands (`POST /discord/interactions`)
Handled on the Cloudflare Edge Worker (`workers/intraday_monitor_worker.ts`) with Ed25519 signature verification (`X-Signature-Ed25519`) and ephemeral in-channel acknowledgments (`flags: 64`) paired with Direct Message delivery (`DISCORD_BOT_TOKEN`):
* `/midgley subscribe locale:<hub> [min_shock:0.25] [direction:all_shocks|spikes_only|drops_only] [delivery:dm|channel_ephemeral]`
* `/midgley unsubscribe [locale:<hub>|all]`
* `/midgley status`
* `/midgley forecast locale:<hub> [horizon:1..5]`
* `/midgley test-alert [locale:<hub>]`

Register or update the global/guild command manifest via:
```bash
python scripts/register_discord_commands.py --dry-run
```

---

## 📦 Cloudflare Queue Batch Consumer Endpoint (`POST /api/v1/events/queue-consumer`)

* **Endpoint:** `POST /api/v1/events/queue-consumer`
* **Content-Type:** `application/json`
* **Security Header:** `X-Midgley-Signature: sha256=<hmac_hex>` (HMAC-SHA256 signature when `MIDGLEY_WEBHOOK_SECRET` is configured).
* **Description:** Asynchronously receives batch queued event payloads pushed by Cloudflare Queue consumers or local queue workers.

---

## 🤖 Model Context Protocol (MCP) Server Integration (Issue #431)

The Midgley MCP Server exposes tools, resources, and prompt templates for integration with Claude Desktop, Antigravity CLI (`agy`), and OpenAI Custom GPTs.

### Transport Modes & Security Architecture

1. **Local CLI `stdio` Mode (Unrestricted)**:
   ```bash
   python -m src.mcp_server
   ```
   * Runs locally on server/workstation.
   * Unauthenticated and unrestricted (full access to all tools, simulations, and parameters).

2. **Remote HTTP / SSE Transport (`GET /mcp/sse` & `POST /mcp/messages`)**:
   * **Authentication Required**: All HTTP/SSE connections require a valid API key (`MIDGLEY_API_KEY` or provisioned key via `X-API-Key`, `Authorization: Bearer`, or query parameter `?api_key=mg_prod_...`).
   * **Rate Limiting**: Enforces 30 requests/minute per key on connection and tool message dispatches.
   * **Session Context & Tier Binding**: Each SSE session maps connection parameters to the client's tier (`basic` vs `privileged`). Unprivileged callers running `simulate_fuel_market_shock` are safely downgraded to catalog scenario shocks, preventing unauthorized LLM token spend.

### Example MCP SSE Connection URL
```
http://localhost:8000/mcp/sse?api_key=mg_prod_a1b2c3d4_example
```

---

## ⚙️ Service Orchestration (Dev VM)

Managed by systemd user service `midgley-api.service`:
```bash
systemctl --user status midgley-api.service
systemctl --user restart midgley-api.service
```

---

## 🚗 Mobile & In-Dash Client Ecosystem (`midgley-auto`)

The Midgley REST API Gateway powers the dedicated **[Android Auto & Automotive Fuel Assistant (`midgley-auto`)](https://github.com/KoshiirRa/midgley-auto)**.

For complete client schemas, SDK configuration, and AndroidX Car App integration guidelines, see **[API_CONTRACT.md](https://github.com/KoshiirRa/midgley-auto/blob/main/docs/API_CONTRACT.md)** in `midgley-auto`.
