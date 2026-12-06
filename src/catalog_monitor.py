"""
Catalog Monitor Engine (src/catalog_monitor.py)
Monitors curated developer catalog indexes (public-apis, free-for-dev, freestuff.dev,
free-for-life, awesome, awesome-selfhosted) for newly added entries.
Evaluates modeling relevance using Gemini 3.8 Flash (with a deterministic heuristic fallback)
and automatically opens GitHub Feature Request issues on KoshiirRa/midgley for worthwhile additions.
"""

import os
import re
import json
import logging
import subprocess
import urllib.request
import urllib.error
from datetime import datetime

logger = logging.getLogger(__name__)

STATE_FILE = os.path.join("data", "catalog_monitors_state.json")

CATALOG_SOURCES = {
    "public-apis": {
        "url": "https://raw.githubusercontent.com/public-apis/public-apis/master/README.md",
        "name": "Public APIs Index (public-apis/public-apis)"
    },
    "free-for-dev": {
        "url": "https://raw.githubusercontent.com/ripienaar/free-for-dev/master/README.md",
        "name": "Free for Developers (ripienaar/free-for-dev)"
    },
    "freestuff.dev": {
        "url": "https://freestuff.dev/",
        "name": "FreeStuff Dev Directory (freestuff.dev)"
    },
    "free-for-life": {
        "url": "https://raw.githubusercontent.com/wdhdev/free-for-life/main/README.md",
        "name": "Free For Life Directory (wdhdev/free-for-life)"
    },
    "awesome": {
        "url": "https://raw.githubusercontent.com/sindresorhus/awesome/main/readme.md",
        "name": "Awesome Meta-List (sindresorhus/awesome)"
    },
    "awesome-selfhosted": {
        "url": "https://raw.githubusercontent.com/awesome-selfhosted/awesome-selfhosted/master/README.md",
        "name": "Awesome Selfhosted (awesome-selfhosted/awesome-selfhosted)"
    },
    "awesome-quant": {
        "url": "https://raw.githubusercontent.com/wilsonfreitas/awesome-quant/master/README.md",
        "name": "Awesome Quant (wilsonfreitas/awesome-quant)"
    },
    "awesome-python": {
        "url": "https://raw.githubusercontent.com/vinta/awesome-python/master/README.md",
        "name": "Awesome Python (vinta/awesome-python)"
    },
    "awesome-nodejs": {
        "url": "https://raw.githubusercontent.com/sindresorhus/awesome-nodejs/main/readme.md",
        "name": "Awesome Node.js (sindresorhus/awesome-nodejs)"
    },
    "api-mega-list": {
        "url": "https://raw.githubusercontent.com/cporter202/API-mega-list/master/README.md",
        "name": "API Mega List (cporter202/API-mega-list)"
    },
    "signal-lab": {
        "url": "https://signal-lab.qdt.ai/catalog.json",
        "name": "Signal Lab Data Catalog (signal-lab.qdt.ai)",
        "format": "json"
    }
}


def load_catalog_state() -> dict:
    """Loads persistent catalog state from JSON file."""
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.warning(f"Could not load catalog state from {STATE_FILE}: {e}")
    return {"version": "1.0", "last_scan": None, "known_urls": {cat: [] for cat in CATALOG_SOURCES}}


def save_catalog_state(state: dict):
    """Saves persistent catalog state to JSON file."""
    if os.environ.get("TESTING") == "1" and os.environ.get("TEST_PERSIST_RECORD") != "1":
        return
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    state["last_scan"] = datetime.now().isoformat()
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        logger.info(f"Updated catalog state saved to {STATE_FILE}.")
    except Exception as e:
        logger.error(f"Failed to save catalog state to {STATE_FILE}: {e}")


def fetch_catalog_content(url: str, timeout: float = 8.0) -> str:
    """Fetches raw text content from the catalog URL with bounded network timeout."""
    if os.environ.get("TESTING") == "1" and os.environ.get("TEST_ALLOW_NETWORK") != "1":
        return ""
    try:
        headers = {"User-Agent": "Midgley-Catalog-Monitor/1.0"}
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="ignore")
    except Exception as e:
        logger.error(f"Error fetching catalog URL {url}: {e}")
        return ""


def extract_items_from_content(content: str, catalog_key: str) -> list:
    """
    Parses Markdown / HTML or JSON catalog content to extract item dicts with:
    title, url, description, catalog_key.
    """
    items = []
    seen_urls = set()

    is_json_catalog = CATALOG_SOURCES.get(catalog_key, {}).get("format") == "json"
    if is_json_catalog:
        try:
            payload = json.loads(content)
        except Exception as e:
            logger.error(f"Failed to parse JSON catalog '{catalog_key}': {e}")
            return []

        resources = payload.get("resources", []) if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
        for entry in resources:
            if not isinstance(entry, dict):
                continue
            title = str(entry.get("name") or entry.get("title") or entry.get("slug") or "").strip()
            url = str(entry.get("providerUrl") or entry.get("docsUrl") or entry.get("sitePageUrl") or entry.get("url") or "").strip()
            if not title or not url:
                continue

            url_clean = url.rstrip("/")
            if url_clean in seen_urls:
                continue
            seen_urls.add(url_clean)

            meta_parts = [
                p for p in [
                    entry.get("domain"),
                    entry.get("category"),
                    entry.get("badge"),
                    f"auth: {entry['auth']}" if entry.get("auth") else None,
                ]
                if p
            ]
            coverage = str(entry.get("coverage") or entry.get("description") or "").strip()
            if len(coverage) > 300:
                coverage = coverage[:297].rstrip() + "..."
            prefix = f"[{' | '.join(meta_parts)}] " if meta_parts else ""
            desc = f"{prefix}{coverage}".strip() or title

            items.append({
                "title": title,
                "url": url,
                "description": desc,
                "catalog_key": catalog_key
            })

        logger.info(f"Extracted {len(items)} item(s) from JSON catalog '{catalog_key}'.")
        return items

    # Regex pattern for markdown links: [Title](URL) - Description or | [Title](URL) | Description |
    link_pattern = re.compile(r'\[([^\]]+)\]\((https?://[^\)]+)\)(?:\s*[\:\-\|]\s*|\s+)(.*)', re.IGNORECASE)

    for line in content.splitlines():
        line_str = line.strip()
        if not line_str or line_str.startswith("#"):
            continue

        match = link_pattern.search(line_str)
        if match:
            title = match.group(1).strip()
            url = match.group(2).strip()
            desc = match.group(3).strip().strip("|").strip()

            # Clean URL trailing slashes or quotes
            url_clean = url.rstrip("/")
            if url_clean in seen_urls:
                continue
            seen_urls.add(url_clean)

            # Skip common repo meta links
            if any(skip in url_clean.lower() for skip in ["github.com/sponsors", "twitter.com", "badge", "license"]):
                continue

            items.append({
                "title": title,
                "url": url,
                "description": desc or title,
                "catalog_key": catalog_key
            })

    logger.info(f"Extracted {len(items)} item(s) from catalog '{catalog_key}'.")
    return items


_TERM_REGEX_CACHE: dict[str, re.Pattern] = {}

DEFAULT_MAX_ISSUES_PER_RUN = 10

BARRED_TERMS = (
    "apify",
    "edgar-geo-revenue",
)

# Explicit out-of-scope signals that repeatedly generate catalog noise
OUT_OF_SCOPE_TERMS = (
    # Crypto / Web3
    "bitcoin", "ethereum", "crypto", "cryptocurrency", "blockchain", "mempool",
    "on-chain", "altcoin", "defi", "nft", "wallet balances", "miners-revenue",
    # Unrelated equities / consumer SaaS / HR / waitlists
    "waitlist", "job listings", "salary averages", "brazilian b3",
    "stock quotes", "dividends", "company results filings",
    # Non-US subnational public finance / macro / agriculture / tourism / housing
    "state budget", "capital plan", "general revenue fund", "budget de dépenses",
    "personal property securities", "ocean economy", "economic multipliers",
    "industry output multipliers", "outdoor recreation", "tourism indicators",
    "housing gap", "housing affordability", "agri-food", "hog prices", "hog margins",
    "eurostat", "harmonised index of consumer prices", "gridded gdp",
    "ontario economic accounts",
    # Unrelated foreign port micro-ops, OSINT, static climate/CO2/hydro archives
    "anchorage-shift", "wharf locations", "counterterrorism", "coast guard",
    "hadsst", "sea-surface temperature", "co2 emissions", "carbon monitor",
    "cost of capital for energy technologies", "storage tanks in china",
    "italian industrial", "reservoir-filling", "avalanche", "wildfire data",
    "meteosource", "powered by met norway",
)

# Narrow overrides so genuine US/North American petroleum/weather-demand feeds are never excluded
CORE_OVERRIDE_TERMS = (
    "rbob", "ulsd", "eia-814", "u.s. eia", "us crude", "corpus christi",
    "new york harbor", "heating degree", "wholesale gasoline",
)

# At least one core anchor is required for heuristic worthwhile=True
CORE_DOMAIN_KEYWORDS = (
    # Petroleum, refining, fuel pricing, and North American energy logistics
    "gasoline", "diesel", "ulsd", "rbob", "petroleum", "crude oil", "crude",
    "refinery", "refining", "refined products", "fuel price", "fuel prices",
    "pump price", "pump prices", "wholesale gasoline", "crack spread",
    "heating oil", "distillate", "bunker", "new york harbor",
    "eia", "eia-814", "opec", "pipeline",
    # Operational US weather / hazard intelligence
    "noaa", "nws", "nhc", "hurricane", "heating degree", "cooling degree",
    "severe weather", "weather alert", "weather alerts",
    # Quantitative time-series & Midgley MLOps / LLM tooling
    "time series", "time-series", "mlops", "feature store",
    "llm api", "vector database", "rag",
)

# Supporting signals boost score once a core domain anchor is present
SUPPORTING_KEYWORDS = (
    "energy", "fuel", "oil", "weather", "commodity", "futures",
    "forecast", "forecasts", "forecasting", "price", "prices",
    "macro", "inflation", "treasury", "edgar", "vintage", "bitemporal",
    "port", "ports", "maritime", "shipping", "tanker", "exports", "imports",
    "api", "dataset", "open-source", "python", "duckdb", "postgres", "sqlite",
    "cloudflare", "webhook", "mcp", "llm", "monitoring", "dashboard",
    "analytics", "cache", "token",
)


def _strip_catalog_metadata(text: str) -> str:
    """Remove synthetic catalog metadata tokens (e.g., `auth: none`) that cause false keyword hits."""
    cleaned = re.sub(r"\bauth\s*:\s*[^|\]]+", " ", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"\|\s*`?apiKey`?\s*\|", " ", cleaned, flags=re.IGNORECASE)
    return cleaned


def _contains_term(text: str, term: str) -> bool:
    """Whole-token boundary match (avoids substring bugs like rag->average, sec->sector, go->gov)."""
    pat = _TERM_REGEX_CACHE.get(term)
    if pat is None:
        pat = re.compile(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", re.IGNORECASE)
        _TERM_REGEX_CACHE[term] = pat
    return pat.search(text) is not None


def _check_exclusion(item: dict) -> dict | None:
    """Returns a rejection dict if the item is explicitly barred or out-of-scope, else None."""
    raw_text = f"{item.get('title', '')} {item.get('description', '')} {item.get('url', '')}"
    text = _strip_catalog_metadata(raw_text).lower()

    if any(barred in text for barred in BARRED_TERMS):
        return {
            "impact_score": 0.0,
            "category": "Barred Platform",
            "target_component": "N/A",
            "is_worthwhile": False,
            "reasoning": "Tool is explicitly barred from ingestion due to platform cost constraints or prior architecture review rejection.",
        }

    matched_oos = [term for term in OUT_OF_SCOPE_TERMS if _contains_term(text, term)]
    if matched_oos and not any(_contains_term(text, ov) for ov in CORE_OVERRIDE_TERMS):
        return {
            "impact_score": 0.0,
            "category": "Out of Scope",
            "target_component": "N/A",
            "is_worthwhile": False,
            "reasoning": f"Filtered out as out-of-scope for Midgley fuel forecasting (matched exclusion: {matched_oos[0]}).",
        }
    return None


def evaluate_item_heuristic(item: dict) -> dict:
    """
    Deterministic domain-specific keyword scoring fallback to rank new catalog items.
    Scored on a scale of 0.0 - 10.0 with whole-token matching, explicit out-of-scope
    exclusions, and a required core domain anchor.
    """
    rejection = _check_exclusion(item)
    if rejection is not None:
        return rejection

    raw_text = f"{item.get('title', '')} {item.get('description', '')} {item.get('url', '')}"
    text = _strip_catalog_metadata(raw_text).lower()

    score = 2.0
    category = "General Infrastructure"
    target_component = "src/data_ingestion.py"

    core_hits = sum(1 for k in CORE_DOMAIN_KEYWORDS if _contains_term(text, k))
    support_hits = sum(1 for k in SUPPORTING_KEYWORDS if _contains_term(text, k))

    score += core_hits * 2.5 + support_hits * 1.0
    if core_hits == 0:
        score = min(score, 6.0)
    score = min(round(score, 1), 9.8)

    if any(_contains_term(text, k) for k in ("gasoline", "diesel", "ulsd", "rbob", "petroleum", "crude", "refinery", "refining", "refined products", "fuel price", "fuel prices", "pump price", "pump prices", "eia", "bunker")):
        category = "Energy & Petroleum Data Feed"
        target_component = "src/data_ingestion.py"
    elif any(_contains_term(text, k) for k in ("noaa", "nws", "nhc", "weather", "hurricane", "heating degree", "cooling degree")):
        category = "NOAA & Weather Intelligence"
        target_component = "src/noaa_weather.py"
    elif any(_contains_term(text, k) for k in ("rag", "llm", "llm api", "vector database")):
        category = "LLM & RAG Event Extraction"
        target_component = "src/event_analyzer.py"
    elif any(_contains_term(text, k) for k in ("time series", "time-series", "futures", "commodity")):
        category = "Quantitative Time-Series Modeling"
        target_component = "src/models.py"
    elif any(_contains_term(text, k) for k in ("mlops", "feature store", "analytics", "dashboard", "monitoring")):
        category = "MLOps & Monitoring Infrastructure"
        target_component = "src/prediction_logger.py"

    return {
        "impact_score": score,
        "category": category,
        "target_component": target_component,
        "is_worthwhile": core_hits >= 1 and score >= 7.0,
        "reasoning": f"Item matched {core_hits} core domain anchor(s) and {support_hits} supporting keyword(s).",
    }


def evaluate_item_with_llm(item: dict) -> dict:
    """
    Evaluates new catalog item using Google Gemini Flash via google-genai SDK if GEMINI_API_KEY is present,
    falling back seamlessly to evaluate_item_heuristic().
    """
    rejection = _check_exclusion(item)
    if rejection is not None:
        return rejection

    gemini_key = os.environ.get("GEMINI_API_KEY")
    if not gemini_key:
        return evaluate_item_heuristic(item)

    try:
        from src.llm_gateway import create_gemini_client

        client = create_gemini_client(api_key=gemini_key)
        prompt = f"""You are an expert MLOps & Energy Quantitative Analyst evaluating a new software tool/API for the Midgley U.S. Unleaded Gasoline & Diesel Price Prediction Engine.

CRITICAL EXCLUSION RULES (set impact_score <= 2.0 and is_worthwhile to false):
- Apify tools, scrapers, and actors MUST BE REJECTED.
- Crypto / Web3 / equities / SEC company earnings feeds MUST BE REJECTED.
- Non-US subnational government budgets, tourism, agriculture/livestock, housing, or generic foreign macro series MUST BE REJECTED.
- Non-petroleum foreign port schedules, static historical CO2/climate archives, generic SaaS/waitlist/job boards, and redundant paid weather wrappers MUST BE REJECTED.
- Only mark is_worthwhile=true (impact_score >= 7.0) for tools directly valuable to U.S. gasoline/diesel/refining/crude/pipeline forecasting, NOAA/NWS operational weather hazards, or Midgley MLOps/LLM cost efficiency.

Evaluate the following candidate tool:
- Title: {item['title']}
- URL: {item['url']}
- Description: {item['description']}
- Source Catalog: {item['catalog_key']}

Respond strictly in valid JSON format with:
{{
    "impact_score": <float 0.0 to 10.0>,
    "category": "<Category Name>",
    "target_component": "<src/file.py or dev-vm>",
    "is_worthwhile": <true/false>,
    "reasoning": "<Concise 1-2 sentence explanation of value for gas price modeling or devops>"
}}"""

        response = client.models.generate_content(
            model="gemini-3.8-flash",
            contents=prompt
        )
        text_resp = response.text.strip()
        if "```json" in text_resp:
            text_resp = text_resp.split("```json")[1].split("```")[0].strip()
        elif "```" in text_resp:
            text_resp = text_resp.split("```")[1].split("```")[0].strip()

        eval_data = json.loads(text_resp)
        eval_data["impact_score"] = float(eval_data.get("impact_score", 5.0))
        eval_data["is_worthwhile"] = eval_data.get("is_worthwhile", eval_data["impact_score"] >= 7.0)
        return eval_data

    except Exception as e:
        logger.debug(f"Gemini LLM evaluation notice ({e}). Falling back to heuristic scorer...")
        return evaluate_item_heuristic(item)


def infer_issue_domain_labels(eval_res: dict, item: dict) -> list:
    """
    Infers standard repository domain labels (data-ingestion, infrastructure, modeling,
    dashboard, integration, api, security) based on catalog evaluation metadata.
    Returns a list of label names starting with 'enhancement'.
    """
    labels = ["enhancement"]
    cat = (eval_res.get("category", "") or "").lower()
    comp = (eval_res.get("target_component", "") or "").lower()
    title = (item.get("title", "") or "").lower()
    desc = _strip_catalog_metadata(item.get("description", "") or "").lower()
    text = f"{title} {desc} {cat} {comp}"

    if any(_contains_term(text, k) for k in ("feed", "ingest", "weather", "noaa", "nws", "news", "data source", "eia", "usgs", "census", "sec", "edgar", "stream", "dataset", "petroleum", "gasoline", "diesel")):
        labels.append("data-ingestion")

    if any(_contains_term(text, k) for k in ("cron", "database", "postgres", "sql", "runner", "workflow", "tunnel", "docker", "mlops", "metabase", "archivebox", "dagu", "trigger.dev", "serverless")):
        labels.append("infrastructure")

    if any(_contains_term(text, k) for k in ("model", "modeling", "time series", "time-series", "forecasting", "predict", "feature", "estimator", "neuralprophet", "xgboost", "ridge", "geopandas", "prophet")):
        labels.append("modeling")

    if any(_contains_term(text, k) for k in ("ui", "dashboard", "frontend", "card", "embed", "design system", "visual")):
        labels.append("dashboard")

    if any(_contains_term(text, k) for k in ("integration", "home assistant", "lubelogger", "android auto", "coupler", "sync")):
        labels.append("integration")

    if any(_contains_term(text, k) for k in ("mcp", "endpoint", "webhook", "gateway", "rest api")):
        labels.append("api")

    if any(_contains_term(text, k) for k in ("security", "hmac", "access control", "oauth", "encryption", "vulnerability")):
        labels.append("security")

    if any(_contains_term(text, k) for k in ("token", "prompt", "token-efficiency", "quota", "cost savings", "lightweight", "pre-filter", "wxs.us", "zero-token", "llm api")):
        labels.append("token-efficiency")

    if len(labels) == 1:
        if any(_contains_term(text, k) for k in ("ingest", "data", "api")):
            labels.append("data-ingestion")
        else:
            labels.append("infrastructure")

    return list(dict.fromkeys(labels))


AUDIT_REPOSITORIES = [
    "KoshiirRa/midgley",
    "KoshiirRa/agentic-trading-robinhood",
]

_EXISTING_ISSUES_CACHE = None


def clear_existing_issues_cache():
    """Clears the existing issues in-memory cache (useful for testing or after issue creation)."""
    global _EXISTING_ISSUES_CACHE
    _EXISTING_ISSUES_CACHE = None


def get_existing_issues_cache(force_refresh: bool = False) -> list:
    """
    Fetches and caches open and closed issues across target repositories
    (KoshiirRa/midgley and companion repos like KoshiirRa/agentic-trading-robinhood)
    to prevent duplicate issue creation across runs or when issues are moved.
    """
    global _EXISTING_ISSUES_CACHE
    if _EXISTING_ISSUES_CACHE is not None and not force_refresh:
        return _EXISTING_ISSUES_CACHE

    if os.environ.get("TESTING") == "1" and os.environ.get("TEST_ALLOW_SUBPROCESS") != "1":
        _EXISTING_ISSUES_CACHE = []
        return _EXISTING_ISSUES_CACHE

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")

    def _fetch_repo_issues(repo: str) -> list:
        repo_issues = []
        fetched_for_repo = False
        try:
            cmd = ["gh", "issue", "list", "--repo", repo, "--state", "all", "--limit", "1000", "--json", "number,title,state,body"]
            env = dict(os.environ)
            if token:
                env["GH_TOKEN"] = token
                env["GITHUB_TOKEN"] = token
            res = subprocess.run(
                cmd, capture_output=True, text=True, check=True, env=env, encoding="utf-8", errors="replace", timeout=10
            )
            issues = json.loads(res.stdout.strip())
            for iss in issues:
                iss["repo"] = repo
            repo_issues.extend(issues)
            fetched_for_repo = True
        except Exception as e:
            logger.debug(f"Notice checking existing issues via gh CLI for {repo} ({e}).")

        if fetched_for_repo or not token:
            return repo_issues

        try:
            api_url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=100"
            headers = {
                "Accept": "application/vnd.github.v3+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "Midgley-Catalog-Monitor"
            }
            req = urllib.request.Request(api_url, headers=headers)
            with urllib.request.urlopen(req, timeout=8) as response:
                res_data = json.loads(response.read().decode("utf-8"))
                for iss in res_data:
                    iss["repo"] = repo
                repo_issues.extend(res_data)
        except Exception as e:
            logger.debug(f"Notice checking existing issues via REST API for {repo} ({e}).")
        return repo_issues

    from concurrent.futures import ThreadPoolExecutor

    all_issues = []
    with ThreadPoolExecutor(max_workers=min(len(AUDIT_REPOSITORIES), 4)) as pool:
        for repo_issues in pool.map(_fetch_repo_issues, AUDIT_REPOSITORIES):
            all_issues.extend(repo_issues)

    _EXISTING_ISSUES_CACHE = all_issues
    return _EXISTING_ISSUES_CACHE


def check_existing_issue(title: str, item_url: str, item_title: str = "") -> bool:
    """Checks if an issue (open or closed) for this item/title or URL already exists across midgley and companion repos."""
    clean_title = title.lower().strip()
    clean_url = (item_url or "").rstrip("/").lower()

    tool_name = item_title.lower().strip() if item_title else ""
    if not tool_name:
        match = re.search(r"ingest\s+([^\(\n]+)", clean_title)
        if match:
            tool_name = match.group(1).strip()

    issues = get_existing_issues_cache()
    for iss in issues:
        iss_title = (iss.get("title") or "").lower().strip()
        iss_body = (iss.get("body") or "").lower()
        repo = iss.get("repo", "KoshiirRa/midgley")
        num = iss.get("number")
        state = iss.get("state")

        # 1. Exact title match
        if clean_title == iss_title:
            logger.info(f"Existing issue ({state}) found on {repo} matching title '{title}': #{num}. Skipping creation.")
            return True

        # 2. Tool name match in ingestion title
        if tool_name and f"ingest {tool_name}" in iss_title:
            logger.info(f"Existing issue ({state}) found on {repo} matching tool '{tool_name}' in title '{iss.get('title')}': #{num}. Skipping creation.")
            return True

        # 3. Item URL match in issue body or title
        if clean_url and (clean_url in iss_body or clean_url in iss_title):
            logger.info(f"Existing issue ({state}) found on {repo} matching URL '{item_url}' in #{num}: '{iss.get('title')}'. Skipping creation.")
            return True

    return False


def open_github_issue_for_item(item: dict, eval_res: dict, dry_run: bool = False) -> str:
    """
    Opens a GitHub Feature Request issue on KoshiirRa/midgley for worthwhile catalog additions,
    tagging it with standard domain labels.
    """
    labels = infer_issue_domain_labels(eval_res, item)
    labels_str = ",".join(labels)
    title = f"[Feature Request] Ingest {item['title']} ({eval_res['category']})"

    if not dry_run and check_existing_issue(title, item.get('url', ''), item.get('title', '')):
        return ""

    body = f"""## Summary
Automatically discovered new candidate tool **[{item['title']}]({item['url']})** from developer catalog `{item['catalog_key']}`.

**Description:** {item['description']}

## Modeling Evaluation & Value
- **Modeling Category:** `{eval_res['category']}`
- **Estimated Impact Score:** **`{eval_res['impact_score']}/10.0`**
- **Architecture Target:** `{eval_res['target_component']}`
- **Rationale:** {eval_res['reasoning']}
- **Assigned Labels:** `{labels_str}`

## Acceptance Criteria
- [ ] Implement {item['title']} client/connector in `{eval_res['target_component']}`.
- [ ] Add integration test suite.
- [ ] Verify non-null data retrieval."""

    if dry_run:
        safe_title = title.encode('ascii', errors='replace').decode('ascii')
        logger.info(f"[DRY-RUN] Would create issue: {safe_title} with labels [{labels_str}]")
        print(f"[DRY-RUN] Created Issue Title: {safe_title} | Labels: [{labels_str}]")
        return f"https://github.com/KoshiirRa/midgley/issues/dry-run-{item['title'].lower().replace(' ', '-')}"

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    try:
        issue_file = "temp_catalog_issue.md"
        with open(issue_file, "w", encoding="utf-8") as f:
            f.write(body)

        env = dict(os.environ)
        if token:
            env["GH_TOKEN"] = token
            env["GITHUB_TOKEN"] = token

        cmd = ["gh", "issue", "create", "--repo", "KoshiirRa/midgley", "--title", title, "--body-file", issue_file, "--label", labels_str]
        res = subprocess.run(
            cmd, capture_output=True, text=True, check=True, env=env, encoding="utf-8", errors="replace"
        )
        url = res.stdout.strip()
        if os.path.exists(issue_file):
            os.remove(issue_file)
        logger.info(f"GitHub issue created via gh CLI: {url} with labels [{labels_str}]")
        if _EXISTING_ISSUES_CACHE is not None:
            _EXISTING_ISSUES_CACHE.append({
                "number": int(url.split("/")[-1]) if "/" in url and url.split("/")[-1].isdigit() else None,
                "title": title,
                "body": body,
                "state": "OPEN",
                "repo": "KoshiirRa/midgley"
            })
        return url
    except Exception as e:
        logger.warning(f"gh CLI issue creation notice ({e}). Trying REST API fallback...")

    if not token:
        logger.warning("No GH_TOKEN or GITHUB_TOKEN set for REST API issue creation.")
        return ""

    try:
        api_url = "https://api.github.com/repos/KoshiirRa/midgley/issues"
        headers = {
            "Accept": "application/vnd.github.v3+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "Midgley-Catalog-Monitor",
            "Content-Type": "application/json"
        }
        payload = json.dumps({"title": title, "body": body, "labels": labels}).encode("utf-8")
        req = urllib.request.Request(api_url, data=payload, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=15) as response:
            res_data = json.loads(response.read().decode("utf-8"))
            html_url = res_data.get("html_url", "")
            logger.info(f"GitHub issue created via REST API: {html_url} with labels [{labels_str}]")
            return html_url
    except Exception as e:
        logger.error(f"Failed to create GitHub issue via REST API: {e}")
        return ""


def run_catalog_monitors(
    dry_run: bool = False,
    init_baseline: bool = False,
    max_issues_per_run: int | None = None,
) -> dict:
    """
    Main runner for checking all developer catalogs, detecting diffs against catalog_monitors_state.json,
    evaluating new items, and opening GitHub issues for worthwhile additions (bounded by max_issues_per_run).
    Returns a summary dict.
    """
    if max_issues_per_run is None:
        try:
            max_issues_per_run = int(os.environ.get("CATALOG_MONITOR_MAX_ISSUES", str(DEFAULT_MAX_ISSUES_PER_RUN)))
        except ValueError:
            max_issues_per_run = DEFAULT_MAX_ISSUES_PER_RUN
    max_issues_per_run = max(0, max_issues_per_run)

    state = load_catalog_state()
    known_urls = state.get("known_urls", {})

    discovered_new_items = []
    worthwhile_candidates = []
    issues_created = []

    from concurrent.futures import ThreadPoolExecutor

    catalog_items = list(CATALOG_SOURCES.items())
    fetched_contents = {}
    with ThreadPoolExecutor(max_workers=min(len(catalog_items), 8)) as pool:
        future_map = {
            cat_key: pool.submit(fetch_catalog_content, info["url"])
            for cat_key, info in catalog_items
        }
        for cat_key, fut in future_map.items():
            try:
                fetched_contents[cat_key] = fut.result()
            except Exception as e:
                logger.error(f"Error fetching catalog '{cat_key}': {e}")
                fetched_contents[cat_key] = ""

    for cat_key, info in catalog_items:
        logger.info(f"Scanning catalog: {info['name']}...")
        content = fetched_contents.get(cat_key, "")
        if not content:
            continue

        extracted = extract_items_from_content(content, cat_key)
        cat_known = set(known_urls.get(cat_key, []))

        # Check if this is the initial baseline run for this catalog
        is_initial_run = len(cat_known) == 0 or init_baseline

        new_for_cat = []
        for item in extracted:
            item_url_clean = item["url"].rstrip("/")
            if item_url_clean not in cat_known:
                if not is_initial_run:
                    new_for_cat.append(item)
                cat_known.add(item_url_clean)

        logger.info(f"Catalog '{cat_key}': total {len(cat_known)} URLs recorded ({len(new_for_cat)} new items for evaluation).")
        known_urls[cat_key] = list(cat_known)

        for new_item in new_for_cat:
            eval_res = evaluate_item_with_llm(new_item)
            discovered_new_items.append({
                "item": new_item,
                "evaluation": eval_res
            })

            if eval_res["is_worthwhile"]:
                worthwhile_candidates.append((new_item, eval_res))

    # Rank worthwhile candidates by impact score descending and enforce per-run cap
    worthwhile_candidates.sort(key=lambda pair: pair[1].get("impact_score", 0.0), reverse=True)
    deferred_by_cap = 0
    for new_item, eval_res in worthwhile_candidates:
        if len(issues_created) >= max_issues_per_run:
            deferred_by_cap += 1
            continue
        logger.info(f"Item '{new_item['title']}' scored {eval_res['impact_score']}/10. Opening GitHub issue...")
        issue_url = open_github_issue_for_item(new_item, eval_res, dry_run=dry_run)
        if issue_url:
            issues_created.append({
                "title": new_item["title"],
                "url": issue_url,
                "score": eval_res["impact_score"],
                "category": eval_res["category"]
            })

    if deferred_by_cap:
        logger.warning(
            f"Per-run issue cap ({max_issues_per_run}) reached; skipped creating {deferred_by_cap} lower-ranked candidate issue(s)."
        )

    state["known_urls"] = known_urls
    if not dry_run or init_baseline:
        save_catalog_state(state)

    summary = {
        "catalogs_scanned": len(CATALOG_SOURCES),
        "new_items_discovered": len(discovered_new_items),
        "worthwhile_items": len(issues_created),
        "deferred_by_cap": deferred_by_cap,
        "issues_created": issues_created,
        "details": discovered_new_items
    }
    return summary


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print("Running Catalog Monitor Engine (dry-run)...")
    res = run_catalog_monitors(dry_run=True)
    print(f"Catalog Monitor Summary: Discovered {res['new_items_discovered']} new items across {res['catalogs_scanned']} catalogs. {res['worthwhile_items']} issues created.")
