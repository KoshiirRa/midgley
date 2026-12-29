"""
Unified Multi-Layer Intraday Event Monitor (src/intraday_event_monitor.py)

Combines:
- Strategy 2: Free 15-minute RSS & Social Bridge Poller (Google News, NYT, CNBC)
- Strategy 1: Two-Stage Cascading Anomaly Keyword Filter
- Strategy 3: Trading Hours Adaptive Ingestion with Tiered LLM Failover
- Strategy 4: Webhook Ingestion Handler Integration

Flashes 15-minute response cache, logs intraday prediction revisions, and updates alert banners.
"""

import os
import sys
import json
import time
import re
import logging
import pandas as pd
from datetime import datetime, timezone
from typing import List, Dict, Tuple, Optional, Any

# Ensure project root is in sys.path when executed directly
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

try:
    import feedparser
except ImportError:
    feedparser = None

from src.event_analyzer import extract_event_features_llm, extract_event_features_rule_based
from src.finlight_feed import is_trading_hours, fetch_finlight_on_demand, UNIFIED_ENERGY_QUERY
from src.lookup_cache import clear_lookup_cache
from src.prediction_logger import log_predictions, resolve_model_tag
from src.hindsight_dedupe import HindsightEventDeduplicator
try:
    from src.discord_notifier import (
        send_intraday_discord_notification,
        send_duplicate_review_discord_notification
    )
except ImportError:
    send_intraday_discord_notification = None
    send_duplicate_review_discord_notification = None

logger = logging.getLogger(__name__)

# Primary Free Energy RSS Feeds for Zero-Cost 15-Min Polling
FREE_RSS_FEEDS = [
    "https://news.google.com/rss/search?q=unleaded+gasoline+when:1d&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=refinery+outage+when:1d&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=oil+tariff+when:1d&hl=en-US&gl=US&ceid=US:en",
    "https://rss.nytimes.com/services/xml/rss/nyt/EnergyEnvironment.xml"
]

# Excluded Keywords to Filter Non-Energy Outages & Noise
EXCLUDE_KEYWORDS = [
    "wikipedia", "software outage", "airline outage", "it outage", "cloud outage", "gaming outage", "network outage",
    "canola", "cooking oil", "palm oil", "olive oil", "soybean oil",
    "rice bran", "rice bran oil", "vegetable oil", "sunflower oil", "corn oil",
    "peanut oil", "sesame oil", "edible oil", "hydrogenated oil",
    # Non-commercial / municipal local facility spills (Issue #317)
    "data center", "data centre", "backup generator", "generator spill", "building spill",
    # Non-petroleum personal-care / herbal / ayurvedic oils (Issue #698)
    "ayurvedic", "medicament", "hair oil", "essential oil", "massage oil", "cosmetic oil", "herbal oil"
]

# Non-Energy Policy Keywords to Filter False Positive Trade/Policy Headlines
NON_ENERGY_TARIFF_EXCLUDE = [
    "house should not transfer", "tariff authority", "steel tariff", "aluminum tariff", "copper tariff",
    "lumber tariff", "auto tariff", "solar tariff", "washing machine", "semiconductor tariff", "chip tariff",
    "reciprocal trade act", "section 301", "section 232", "canola", "canola oil",
    "rice bran", "rice bran oil", "vegetable oil", "sunflower oil", "corn oil",
    "peanut oil", "sesame oil", "edible oil", "hydrogenated oil", "cooking oil",
    "palm oil", "olive oil", "soybean oil",
    # Provincial / sovereign fiscal budget deficit commentary citing tariffs/oil (Issue #696)
    "budget deficit", "bigger deficit", "larger deficit", "wider deficit", "fiscal deficit"
]

# Retrospective Monthly/Periodic Statistical Recaps to Filter Non-Breaking Historical Aggregations (Issue #658)
RETROSPECTIVE_RECAP_PATTERNS = [
    r"\b(january|february|march|april|may|june|july|august|september|october|november|december)\s+(marks|saw|recorded|reports?)\s+(highest|lowest|record|most|least)\b",
    r"\b(month|year|quarter)\s+in\s+review\b",
    r"\bmonthly\s+(recap|roundup|summary|review|report)\b",
    r"\bannual\s+(recap|roundup|summary|review|report)\b",
    r"\bquarterly\s+(recap|roundup|summary|review|report)\b",
]

# Speculative / Rhetorical Explainer Questions & Analytical Commentary (Issues #741, #791, #854)
SPECULATIVE_QUESTION_PATTERNS = [
    r"^\s*(could|would|can|will|should|might|may|what\s+if)\b.*\?\s*$",
    r"^\s*(why|how)\s+(are|is|do|does|did|have|has|were|was|could|would|might|will)\b.*\?\s*$",
    r"\bwhat(?:'s|’s|\s+is|\s+comes)\s+next\?\s*$",
    # Non-breaking think-piece / strategic commentary framing without trailing '?' (Issue #854)
    r"^\s*(thinking|looking)\s+beyond\b",
    r":\s*(how|why)\s+\S+(?:\s+\S+){0,4}\s+(could|would|might|may)\b",
]

# Retrospective First-Hand Narrative / Feature Story Framing (Issue #885)
# Anchored at the headline start and tied to "on/aboard/inside a ..." so that breaking
# headlines which only mention an ordeal later, or a strike/closure after days of chaos, still pass.
NARRATIVE_FEATURE_PATTERNS = [
    r"^\s*(the\s+)?\d+\s+(minutes|hours|days)\s+of\s+(terror|horror|fear|hell)\s+(on|aboard|inside)\s+(a|an|one)\b",
]

# Supply-Continuity / Resilience Headlines (Not Active Disruptions) (Issue #697)
SUPPLY_CONTINUITY_PATTERNS = [
    r"\bdefy\b.*\bkeep\s+(crude\s+oil|crude|oil|fuel|gasoline|petroleum|tankers?)\s+flowing\b",
    r"\bkeeps?\s+(crude\s+oil|crude|oil|fuel|gasoline|petroleum)\s+flowing\b",
    r"\b(crude\s+oil|crude|oil|fuel|gasoline|tankers?)\s+(continue|continues|keep|keeps)\s+flowing\b",
]

# High-Risk Keyword Lexicon for Stage 1 Cascading Gate
TRIGGER_KEYWORDS = [
    "energy tariff", "oil tariff", "fuel tariff", "crude tariff", "gasoline tariff", "retaliatory tariff", "counter-tariff",
    "opec emergency", "pipeline halt", "pipeline outage",
    "explosion", "tornado", "blackout", "blockade",
    "energy sanction", "oil sanction", "fuel sanction", "crude sanction", "petroleum sanction",
    "refinery outage", "refinery halt", "power grid outage", "plant outage", "terminal outage",
    "strait of hormuz", "red sea attack", "spill",
    # Market Technicals & Volatility
    "crack spread", "crack-spread", "ovx spike", "futures spike", "futures crash", "wti surge", "rbob surge", "barrel price",
    # Executive Policy & Geopolitics
    "executive order", "sanction threat", "strait blockade", "strategic petroleum reserve", "spr release", "opec cut", "opec quota",
    # Logistics & Infrastructure Hubs
    "colonial pipeline", "keystone pipeline", "refinery explosion", "refinery fire", "cushing inventory", "barge congestion",
    "catlettsburg", "delaware city", "west tulsa", "richmond refinery", "bp whiting", "citgo lemont", "whiting refinery", "lemont refinery",
    # Refinery Operator 8-K Signals (Issue #129 — EDGAR 8-K Monitor)
    "pbf energy", "hf sinclair", "holly frontier", "marathon petroleum", "valero", "phillips 66", "bp plc", "citgo",
    "force majeure", "unplanned outage", "crude distillation unit", "fcc unit",
    "hydrocracker", "coker unit", "capacity reduction", "el dorado refinery",
    "sweeny refinery", "bayway refinery", "chicago cbob", "chicago spot",
    "baytown", "port arthur", "deer park", "texas city", "houston ship channel", "galveston bay", "motiva",
    "el segundo", "torrance refinery", "carson refinery", "wilmington refinery", "la carbob", "watson station", "san pedro bay",
    "suncor", "commerce city", "suncor refinery", "denver rack", "rocky mountain refining", "dj basin",
    # PADD 5 Sub-Market Refining & Distribution (Issue #622)
    "puget sound", "olympic pipeline", "cherry point", "ferndale refinery", "anacortes refinery",
    "kinder morgan sfpp", "sfpp pipeline", "maricopa cbg", "phoenix rack",
    "kenai refinery", "cook inlet", "trans-alaska pipeline", "taps",
    "kapolei refinery", "par hawaii", "young brothers", "inter-island barge",
    # PADD 7 Pacific Island Territories Refining & Distribution (Issue #621)
    "apra harbor", "guam energy office", "mops 92", "mops mogas", "mobil oil guam",
    "ip&e guam", "shell guam", "sppc 76", "cabras island", "port of guam",
    # PADD 6 Caribbean Territories Logistics & DACO Regulation (Issue #620)
    "san juan", "daco", "puerto rico", "capeco", "jones act tanker", "luma energy",
    "san juan harbor", "puerto nuevo terminal", "puma energy caribe",
    # PADD 1A New England Refining & Waterborne Supply (Issue #619)
    "irving oil", "saint john refinery", "boston harbor", "chelsea river",
    "everett terminal", "padd 1a", "new england gasoline", "massachusetts fuel tax",
    # Tier-1/Tier-2 Refinery & Midstream Pipeline Disclosures (Issue #644)
    "exxonmobil", "chevron", "suncor", "par pacific", "delek", "calumet",
    "kinder morgan", "enterprise products", "energy transfer",
    "plantation pipeline", "teppco pipeline", "bsee evacuation", "bsee shut-in",
    "port condition zulu", "port condition yankee",
]

ANOMALY_LOG_FILE = os.path.join("data", "intraday_events.json")
EVALUATED_CACHE_FILE = os.path.join("data", "evaluated_headlines.json")


def _strip_trailing_publisher(headline: str) -> str:
    """Safely strips trailing publisher attribution without regex backtracking."""
    s = (headline or "").strip()
    last_idx = -1
    for sep in (" - ", " – ", " — ", " | "):
        idx = s.rfind(sep)
        if idx > last_idx:
            last_idx = idx
    if last_idx > 0:
        return s[:last_idx].strip()
    return s


def normalize_headline(headline: str) -> str:
    """
    Normalizes a news headline by stripping trailing RSS publisher attribution suffixes
    (e.g., ' - National Taxpayers Union', ' - Reuters', ' | OilPrice.com', ' — CNBC'),
    removing extraneous quotes/punctuation, and lowercasing for consistent deduplication.
    """
    if not headline:
        return ""
    import re
    # Strip trailing publisher tag: " - Publisher Name" or " | Publisher Name" or " — Publisher Name"
    cleaned = _strip_trailing_publisher(headline)
    # Lowercase and collapse whitespace
    cleaned = re.sub(r'\s+', ' ', cleaned.lower()).strip()
    # Strip surrounding quotes or brackets safely without regex
    cleaned = cleaned.strip("'\"“‘[]()”’")
    return cleaned


KNOWN_PAYWALLED_DOMAINS = [
    "energyintel.com", "wsj.com", "bloomberg.com", "ft.com", "reuters.com", "barrons.com"
]


class IntradayEventMonitor:
    def __init__(self, shock_threshold: float = 0.40):
        self.shock_threshold = shock_threshold
        self.deduplicator = HindsightEventDeduplicator()

    def fetch_rss_headlines(self, max_age_hours: float = 72.0) -> List[Dict[str, str]]:
        """Fetches breaking titles from free RSS feeds without using API quotas, discarding stale entries older than max_age_hours."""
        headlines = []
        if feedparser is None:
            logger.warning("feedparser module not installed. Falling back to rule-based scanner.")
            return headlines

        from datetime import timezone
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for url in FREE_RSS_FEEDS:
            try:
                feed = feedparser.parse(url)
                for entry in feed.entries[:15]:
                    title = entry.get("title", "").strip()
                    published = entry.get("published", "")
                    link = entry.get("link", "")

                    # Filter out stale articles if published_parsed exists
                    pub_parsed = entry.get("published_parsed")
                    if pub_parsed:
                        try:
                            pub_dt = datetime(*pub_parsed[:6])
                            age_hours = (now - pub_dt).total_seconds() / 3600.0
                            if age_hours > max_age_hours:
                                logger.info(f"Skipping stale RSS article ({age_hours:.1f}h old): '{title}'")
                                continue
                        except Exception as parse_err:
                            logger.debug(f"Could not calculate RSS item age: {parse_err}")

                    if title:
                        headlines.append({
                            "headline": title,
                            "published": published if published else now.isoformat(),
                            "url": link,
                            "source": "RSS_Feed"
                        })
            except Exception as e:
                logger.warning(f"Failed to parse RSS feed '{url}': {e}")
        return headlines

    def fetch_executive_social_headlines(self) -> List[Dict[str, str]]:
        """Fetches breaking energy commentary from executive social feeds (Issue #268)."""
        headlines = []
        try:
            from src.executive_social_feed import ExecutiveSocialFeedConnector
            connector = ExecutiveSocialFeedConnector()
            posts = connector.fetch_live_posts()
            for p in posts:
                post_text = p.get("post_text", "").strip()
                if post_text:
                    headlines.append({
                        "headline": post_text,
                        "published": p.get("date", datetime.now().isoformat()),
                        "url": f"https://truthsocial.com/post/{abs(hash(post_text)) % 10000000}",
                        "source": "Executive_Social_Media"
                    })
        except Exception as e:
            logger.debug(f"Could not poll live executive social headlines: {e}")
        return headlines

    def fetch_key_movers_headlines(self) -> List[Dict[str, str]]:
        """Fetches breaking statements from key energy policymakers (Issue #270)."""
        headlines = []
        try:
            from src.key_movers_feed import KeyMoversFeedConnector
            connector = KeyMoversFeedConnector()
            events = connector.fetch_live_events()
            for ev in events:
                hl = ev.get("headline", "").strip()
                if hl:
                    headlines.append({
                        "headline": hl,
                        "published": ev.get("date", datetime.now().isoformat()),
                        "url": f"https://news.google.com/search?q={abs(hash(hl)) % 10000000}",
                        "source": f"Key_Mover_{ev.get('entity', 'Official')}"
                    })
        except Exception as e:
            logger.debug(f"Could not poll live key movers headlines: {e}")
        return headlines

    def fetch_geopolitical_headlines(self) -> List[Dict[str, str]]:
        """Fetches breaking geopolitical and maritime chokepoints news (Issue #278)."""
        headlines = []
        try:
            from src.geopolitical_feeds import GeopoliticalFeedConnector
            connector = GeopoliticalFeedConnector()
            events = connector.fetch_geopolitical_headlines()
            for ev in events:
                hl = ev.get("headline", "").strip()
                if hl:
                    headlines.append({
                        "headline": hl,
                        "published": ev.get("date", datetime.now().isoformat()),
                        "url": ev.get("url", f"https://news.google.com/search?q={abs(hash(hl)) % 10000000}"),
                        "source": f"Geopolitical_{ev.get('chokepoint', 'Maritime')}"
                    })
        except Exception as e:
            logger.debug(f"Could not poll live geopolitical headlines: {e}")
        return headlines

    def evaluate_headline_anomaly(self, headline: str) -> Tuple[bool, Dict[str, float]]:
        """
        Stage 1 & 2 Cascading Filter:
        Scans headline for trigger keywords. If matched, extracts factor scores
        via Tiered LLM / Lexicon failover. Returns (is_anomaly, scores).
        """
        text_lower = headline.lower()
        if any(re.search(rf"\b{re.escape(ex)}\b", text_lower) for ex in EXCLUDE_KEYWORDS):
            return False, {"overall_price_pressure": 0.0, "supply_disruption": 0.0}

        if any(re.search(rf"\b{re.escape(ex)}\b", text_lower) for ex in NON_ENERGY_TARIFF_EXCLUDE):
            return False, {"overall_price_pressure": 0.0, "supply_disruption": 0.0}

        # Filter non-breaking retrospective monthly/periodic statistical recaps (Issue #658)
        if any(re.search(pat, text_lower) for pat in RETROSPECTIVE_RECAP_PATTERNS):
            return False, {"overall_price_pressure": 0.0, "supply_disruption": 0.0}

        # Filter speculative / rhetorical explainer questions (Issue #741)
        if any(re.search(pat, text_lower) for pat in SPECULATIVE_QUESTION_PATTERNS):
            return False, {"overall_price_pressure": 0.0, "supply_disruption": 0.0}

        # Filter retrospective narrative / feature coverage of an incident (Issue #885)
        if any(re.search(pat, text_lower) for pat in NARRATIVE_FEATURE_PATTERNS):
            return False, {"overall_price_pressure": 0.0, "supply_disruption": 0.0}

        # Filter supply-continuity / resilience headlines that do not represent active outages (Issue #697)
        if any(re.search(pat, text_lower) for pat in SUPPLY_CONTINUITY_PATTERNS):
            return False, {"overall_price_pressure": 0.0, "supply_disruption": 0.0}


        has_keyword = any(kw in text_lower for kw in TRIGGER_KEYWORDS)

        # Broad macro policy, sanctions & tariff keywords require co-occurrence with core energy terms (Issues #258, #312, #318)
        if not has_keyword:
            has_macro_policy = bool(re.search(r"\b(tariffs?|sanctions?|embargo|trade\s+war|retaliat\w*)\b", text_lower))
            if has_macro_policy:
                energy_context = any(e in text_lower for e in [
                    "oil", "crude", "gasoline", "fuel", "petroleum", "refin", "diesel",
                    "opec", "energy", "rbob", "distillate", "cushing", "wti", "brent",
                    "spr", "crack spread", "barrel", "pipeline", "tanker"
                ])
                if energy_context:
                    has_keyword = True

        if not has_keyword:
            return False, {"overall_price_pressure": 0.0, "supply_disruption": 0.0}

        # Generate CoSPOT Spectral Context if market data is available (Issue #215, #327)
        spectral_ctx = ""
        try:
            from src.cospot_spectral_engine import generate_spectral_prompt_context
            from src.data_ingestion import fetch_market_data
            m_df = fetch_market_data()
            if m_df is not None and not m_df.empty and 'gasoline_rbob' in m_df.columns:
                spectral_ctx = generate_spectral_prompt_context(m_df['gasoline_rbob'].values)
        except Exception as e:
            logger.debug(f"CoSPOT spectral context generation notice in intraday anomaly evaluator: {e}")

        # Keyword matched -> Trigger impact scoring
        scores = extract_event_features_llm(headline, spectral_context=spectral_ctx)
        overall_pressure = abs(scores.get("overall_price_pressure", 0.0))
        supply_disruption = scores.get("supply_disruption", 0.0)

        is_anomaly = (overall_pressure >= self.shock_threshold) or (supply_disruption >= 0.50)
        return is_anomaly, scores

    def is_headline_already_processed(self, headline: str, url: str = "", max_age_hours: float = 72.0) -> bool:
        """
        Checks data/intraday_events.json and data/evaluated_headlines.json to see if this
        headline or URL has already been evaluated and logged within the last max_age_hours.
        Uses normalized headline matching to handle publisher attribution variations.
        """
        from datetime import timezone
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        clean_headline = headline.lower().strip()
        norm_headline = normalize_headline(headline)

        # 1. Check positive anomaly records
        if os.path.exists(ANOMALY_LOG_FILE):
            try:
                with open(ANOMALY_LOG_FILE, "r", encoding="utf-8") as f:
                    events = json.load(f)
                    if isinstance(events, list):
                        for evt in events:
                            evt_headline = evt.get("headline", "").lower().strip()
                            evt_norm = normalize_headline(evt.get("headline", ""))
                            evt_url = evt.get("url", "").strip()
                            evt_ts_str = evt.get("timestamp", "")

                            url_match = bool(url and evt_url and url == evt_url)
                            headline_match = bool(clean_headline == evt_headline or (norm_headline and norm_headline == evt_norm))

                            if url_match or headline_match:
                                if evt_ts_str:
                                    try:
                                        evt_dt = datetime.fromisoformat(evt_ts_str).replace(tzinfo=None)
                                        age_hours = (now - evt_dt).total_seconds() / 3600.0
                                        if age_hours <= max_age_hours:
                                            return True
                                    except Exception:
                                        return True
                                else:
                                    return True
            except Exception as e:
                logger.warning(f"Failed to check anomaly deduplication log: {e}")

        # 2. Check rolling evaluated ledger (captures non-anomalies as well)
        if os.path.exists(EVALUATED_CACHE_FILE):
            try:
                with open(EVALUATED_CACHE_FILE, "r", encoding="utf-8") as f:
                    evaluated = json.load(f)
                    if isinstance(evaluated, list):
                        for evt in evaluated:
                            evt_headline = evt.get("headline", "").lower().strip()
                            evt_norm = evt.get("norm_headline") or normalize_headline(evt.get("headline", ""))
                            evt_url = evt.get("url", "").strip()
                            evt_ts_str = evt.get("timestamp", "")

                            url_match = bool(url and evt_url and url == evt_url)
                            headline_match = bool(clean_headline == evt_headline or (norm_headline and norm_headline == evt_norm))

                            if url_match or headline_match:
                                if evt_ts_str:
                                    try:
                                        evt_dt = datetime.fromisoformat(evt_ts_str).replace(tzinfo=None)
                                        age_hours = (now - evt_dt).total_seconds() / 3600.0
                                        if age_hours <= max_age_hours:
                                            return True
                                    except Exception:
                                        return True
                                else:
                                    return True
            except Exception as e:
                logger.warning(f"Failed to check evaluated headlines cache: {e}")

        return False

    def discover_open_source_coverage(self, headline: str, url: str = "") -> Dict[str, Any]:
        """
        Queries free Google News RSS for open/non-paywalled syndicated or local sister articles
        when an article originates from a paywalled or ambiguous source (Issue #311).
        Returns a dict with discovered articles, additional context text, and resolved facility tokens.
        Under TESTING=1 or when feedparser is absent, returns an empty discovery structure without network requests.
        """
        is_paywalled = any(dom in (url or "").lower() for dom in KNOWN_PAYWALLED_DOMAINS)
        has_generic_loc = any(g in headline.lower() for g in ["regional fuel", "refinery outage", "refinery trip", "regional prices"])

        if not is_paywalled and not has_generic_loc:
            return {"discovered_articles": [], "enriched_context": ""}

        if os.environ.get("TESTING") == "1" or feedparser is None:
            return {"discovered_articles": [], "enriched_context": ""}

        import urllib.parse
        clean_hl = _strip_trailing_publisher(headline)
        tokens = [w for w in clean_hl.split() if w.lower() not in {"adds", "pressure", "to", "regional", "fuel", "prices", "the", "in", "a"}]
        query_str = " ".join(tokens[:5])
        if not query_str:
            return {"discovered_articles": [], "enriched_context": ""}

        search_url = f"https://news.google.com/rss/search?q={urllib.parse.quote_plus(query_str)}+when:3d&hl=en-US&gl=US&ceid=US:en"
        discovered = []
        context_snippets = []

        try:
            feed = feedparser.parse(search_url)
            for entry in feed.entries[:5]:
                title = entry.get("title", "").strip()
                link = entry.get("link", "").strip()
                if title and link and link != url:
                    discovered.append({"title": title, "url": link})
                    context_snippets.append(title)
        except Exception as e:
            logger.debug(f"Open-source discovery RSS query failed: {e}")

        return {
            "discovered_articles": discovered,
            "enriched_context": " ".join(context_snippets)
        }

    def resolve_target_locales(self, headline: str, enriched_context: str = "") -> List[str]:
        """
        Maps incoming headline keywords to affected regional metro calibration agents.
        Returns a sorted list of target locale identifiers (e.g. ['Tulsa'], ['Greenville', 'Charlotte'], or ['National']).
        """
        text = (headline + " " + (enriched_context or "")).lower()
        targets = set()

        # Tulsa / Cushing / West Tulsa (PADD 2 Mid-Continent)
        if any(k in text for k in ["tulsa", "cushing", "sinclair", "hf sinclair", "west tulsa", "oklahoma"]):
            targets.add("Tulsa")

        # Newark / Delaware City / PADD 1B
        if any(k in text for k in ["newark", "delaware city", "delaware", "padd 1b", "padd1b", "new jersey", "pennsylvania"]):
            targets.add("Newark")

        # Cincinnati / Catlettsburg / Ohio River (PADD 2 Ohio Valley)
        if any(k in text for k in [
            "cincinnati", "catlettsburg", "ohio river", "markland lock", "mcalpine lock", "hamilton county", "kenton county",
            "ohio", "ohio valley", "kentucky"
        ]):
            targets.add("Cincinnati")

        # Chicago / Whiting / Lemont / Joliet / Des Plaines (PADD 2 Great Lakes)
        if any(k in text for k in [
            "chicago", "whiting", "lemont", "joliet", "will county", "cook county",
            "bp whiting", "citgo lemont", "exxonmobil joliet", "illinois", "illinois waterway", "chicago cbob", "chicago spot",
            "indiana", "michigan", "wisconsin", "detroit"
        ]):
            targets.add("Chicago")

        # Midwest / Great Lakes Regional Corridor (PADD 2 Multi-Hub Routing - Issue #659)
        if any(k in text for k in ["midwest", "midwestern", "great lakes"]):
            targets.add("Chicago")
            targets.add("Cincinnati")

        # Midcontinent / Group 3 Refining Corridor
        if any(k in text for k in ["midcontinent", "mid-continent", "group 3"]):
            targets.add("Tulsa")
            targets.add("Cincinnati")

        # Greenville & Charlotte / Colonial Pipeline / Selma / Paw Creek (PADD 1C Carolinas)
        if any(k in text for k in [
            "colonial pipeline", "greenville", "charlotte", "selma", "paw creek",
            "north carolina", "south carolina", "carolinas"
        ]):
            targets.add("Greenville")
            targets.add("Charlotte")

        # Oakland & SF Bay Area / Richmond / CARB / California
        if any(k in text for k in ["oakland", "sf bay", "san francisco", "richmond refinery", "carb", "california"]):
            targets.add("Oakland")

        # Los Angeles Basin / South Bay Refining Hub (El Segundo, Torrance, Carson, Wilmington)
        if any(k in text for k in [
            "los angeles", "el segundo", "torrance", "carson refinery", "wilmington refinery",
            "san pedro bay", "port of long beach", "watson station", "la carbob", "south coast aqmd",
            "scaqmd", "palos verdes", "newport-inglewood", "socal"
        ]):
            targets.add("Los_Angeles")

        # Port St. Lucie / Florida / Waterborne Freight
        if any(k in text for k in ["port st. lucie", "port st lucie", "florida", "waterborne freight"]):
            targets.add("Port_St_Lucie")

        # Houston / USGC Refining Complex / Baytown / Port Arthur / Deer Park / Texas City
        if any(k in text for k in [
            "houston", "baytown", "port arthur", "deer park", "texas city", "houston ship channel",
            "galveston bay", "harris county", "padd 3", "padd3", "motiva", "texas", "gulf coast", "usgc"
        ]):
            targets.add("Houston")

        # Refinery Operator 8-K Locale Routing (Issue #129 — EDGAR 8-K Monitor)
        # PBF Energy → Newark (Delaware City Refinery, PADD 1B)
        if any(k in text for k in ["pbf energy", "pbf 8-k", "delaware city refinery"]):
            targets.add("Newark")

        # HF Sinclair → Tulsa (El Dorado / Tulsa-area, PADD 2 Mid-Continent)
        if any(k in text for k in ["hf sinclair", "holly frontier", "el dorado refinery"]):
            targets.add("Tulsa")

        # Marathon Petroleum → Cincinnati (Catlettsburg, PADD 3/2 junction)
        if any(k in text for k in ["marathon petroleum", "marathon 8-k"]):
            targets.add("Cincinnati")

        # BP / Citgo → Chicago (Whiting & Lemont Refineries, PADD 2 Great Lakes)
        if any(k in text for k in ["bp whiting", "citgo lemont", "whiting refinery", "lemont refinery"]):
            targets.add("Chicago")

        # Motiva / Baytown / Port Arthur → Houston (USGC Refining Hub)
        if any(k in text for k in ["motiva", "baytown refinery", "port arthur refinery"]):
            targets.add("Houston")

        # Denver / Suncor Commerce City / Rocky Mountain (PADD 4)
        if any(k in text for k in [
            "denver", "commerce city", "suncor", "suncor refinery", "padd 4", "padd4",
            "rocky mountain", "rockies", "front range", "dj basin", "colorado", "wyoming"
        ]):
            targets.add("Denver")

        # New York Harbor & New York State / Bayway Refinery / Buckeye Pipeline (PADD 1B)
        if any(k in text for k in [
            "new york", "ny harbor", "new york harbor", "buckeye pipeline", "bayway refinery", "long island",
            "hudson river", "arthur kill", "albany rack", "buffalo rack"
        ]):
            targets.add("New_York")

        # Seattle / Puget Sound / PNW / Olympic Pipeline (PADD 5 Northwest)
        if any(k in text for k in [
            "seattle", "puget sound", "olympic pipeline", "cherry point", "ferndale",
            "anacortes", "washington state", "pnw", "pacific northwest", "bp cherry point", "phillips 66 ferndale",
            "hf sinclair puget sound", "oregon"
        ]):
            targets.add("Seattle")

        # Phoenix / Desert Southwest / SFPP Pipeline / Maricopa CBG (PADD 5 Southwest)
        if any(k in text for k in [
            "phoenix", "desert southwest", "sfpp", "kinder morgan sfpp", "east line", "west line",
            "maricopa county", "maricopa cbg", "arizona fuel", "arizona", "nevada"
        ]):
            targets.add("Phoenix")

        # Anchorage / Cook Inlet / Kenai / TAPS / Alaska (PADD 5 Alaska)
        if any(k in text for k in [
            "anchorage", "cook inlet", "kenai", "kenai refinery", "trans-alaska pipeline",
            "taps", "ans crude", "alaska north slope", "alaska railbelt"
        ]):
            targets.add("Anchorage")

        # Honolulu / Oahu / Kapolei / Par Hawaii / Inter-Island Barge (PADD 5 Hawaii)
        if any(k in text for k in [
            "honolulu", "kapolei", "par hawaii", "oahu", "young brothers", "inter-island barge",
            "hawaiian islands", "barbers point", "par pacific"
        ]):
            targets.add("Honolulu")

        # Guam / Hagåtña / Apra Harbor / Marianas / MOPS / Trans-Pacific (PADD 7 Pacific Territories)
        if any(k in text for k in [
            "guam", "hagatna", "apra harbor", "cabras island", "marianas", "mops 92",
            "mobil oil guam", "ip&e guam", "shell guam", "sppc", "guam energy office", "port of guam"
        ]):
            targets.add("Guam")

        # San Juan / Puerto Rico / DACO / Caribbean / PADD 6 (Issue #620)
        if any(k in text for k in [
            "san juan", "puerto rico", "daco", "capeco", "luma energy", "san juan harbor",
            "puerto nuevo", "puma energy caribe", "caribbean petroleum", "caribbean territories"
        ]):
            targets.add("San_Juan")

        # Boston / New England / Irving Oil / PADD 1A (Issue #619)
        if any(k in text for k in [
            "boston", "new england", "irving oil", "saint john refinery", "chelsea river",
            "everett terminal", "padd 1a", "massachusetts gasoline", "boston harbor",
            "massachusetts", "maine", "new hampshire", "vermont", "rhode island", "connecticut"
        ]):
            targets.add("Boston")

        # Suncor Energy → Denver (Commerce City Refinery, PADD 4 Rocky Mountain)
        if any(k in text for k in ["suncor 8-k", "su 8-k", "suncor energy"]):
            targets.add("Denver")

        # Par Pacific → Honolulu (Kapolei Refinery, PADD 5 Hawaii) & Seattle (Tacoma)
        if any(k in text for k in ["par pacific", "par pacific 8-k", "parr 8-k", "par hawaii"]):
            targets.add("Honolulu")
        if "par tacoma" in text or ("parr 8-k" in text and "tacoma" in text):
            targets.add("Seattle")

        # Delek US Holdings → Tulsa (PADD 2 Mid-Continent)
        if any(k in text for k in ["delek 8-k", "dk 8-k", "delek us"]):
            targets.add("Tulsa")

        # Midstream Operators (Issue #644)
        # Kinder Morgan → Carolinas (Plantation Pipeline) or Southwest (SFPP)
        if any(k in text for k in ["kmi 8-k", "kinder morgan 8-k"]):
            if any(p in text for p in ["sfpp", "calnev", "west line", "east line", "arizona"]):
                targets.add("Phoenix")
            elif any(p in text for p in ["plantation", "southeast", "carolinas"]):
                targets.add("Charlotte")
                targets.add("Greenville")
            else:
                targets.add("National")

        # Enterprise Products / Energy Transfer → Houston (USGC Terminal & Logistics)
        if any(k in text for k in ["epd 8-k", "enterprise products 8-k", "teppco", "energy transfer 8-k", "et 8-k"]):
            targets.add("Houston")

        # Supermajors (XOM, CVX) 8-K routing if specific refinery not already caught
        if any(k in text for k in ["xom 8-k", "exxonmobil 8-k", "exxon 8-k"]):
            if "joliet" in text:
                targets.add("Chicago")
            else:
                targets.add("Houston")

        if any(k in text for k in ["cvx 8-k", "chevron 8-k"]):
            if "el segundo" in text:
                targets.add("Los_Angeles")
            elif "richmond" in text:
                targets.add("Oakland")
            elif "salt lake" in text:
                targets.add("Denver")
            else:
                targets.add("Oakland")

        # Valero / Phillips 66 → National (multi-PADD footprint, no single dominant locale)
        if any(k in text for k in ["valero 8-k", "phillips 66 8-k", "sweeny refinery"]):
            targets.add("National")

        if not targets:
            return ["National"]

        return sorted(list(targets))

    def process_incoming_headline(self, headline: str, source: str = "Webhook", url: str = "", skip_dedup: bool = False) -> Dict:
        """
        Evaluates an individual incoming headline (from Webhook or RSS), logs anomalies,
        and triggers cache invalidation / prediction revision logging if threshold is met.
        Deduplicates against previously processed headlines within 72 hours.
        """
        # 1. Discover open-source coverage for paywalled or ambiguous headlines (Issue #311)
        discovery = self.discover_open_source_coverage(headline, url=url)
        enriched_context = discovery.get("enriched_context", "")

        target_locales = self.resolve_target_locales(headline, enriched_context=enriched_context)

        # Deduplication check unless explicitly skipped or running automated test runner
        if not skip_dedup and not source.startswith("Test_"):
            if self.is_headline_already_processed(headline, url=url):
                logger.info(f"Skipping duplicate headline within 72h window: '{headline}'")
                return {
                    "timestamp": datetime.now().isoformat(),
                    "headline": headline,
                    "source": source,
                    "url": url,
                    "is_anomaly": False,
                    "duplicate": True,
                    "target_locales": target_locales,
                    "scores": {"overall_price_pressure": 0.0, "supply_disruption": 0.0}
                }

        is_anomaly, scores = self.evaluate_headline_anomaly(headline)
        clean_scores = {
            k: float(v) for k, v in scores.items()
            if not k.startswith("_") and isinstance(v, (int, float))
        }
        is_anomaly_bool = bool(is_anomaly)

        archive_url = ""
        resolved_url = url
        if url and os.environ.get("TESTING") != "1":
            try:
                from src.wayback_archiver import archive_url_to_wayback
                arch_res = archive_url_to_wayback(url, headline=headline)
                archive_url = arch_res.get("archive_url", "")
                resolved_url = arch_res.get("canonical_url") or url
                logger.info(f"  -> Wayback Machine archive URL logged: {archive_url}")
            except Exception as e:
                logger.warning(f"Wayback Machine archive trigger error: {e}")

        result = {
            "timestamp": datetime.now().isoformat(),
            "headline": headline,
            "source": source,
            "url": resolved_url or url,
            "raw_url": url,
            "archive_url": archive_url,
            "is_anomaly": is_anomaly_bool,
            "target_locales": target_locales,
            "discovered_sources": discovery.get("discovered_articles", []),
            "scores": clean_scores
        }

        is_test = source.startswith("Test_") or os.environ.get("TESTING") == "1"
        if not is_test:
            self._save_evaluated_record(result)

        if is_anomaly:
            # 2. Check for potential duplicate / follow-up reports sharing same entity (Issue #258)
            dedup_check = self.deduplicator.check_potential_duplicate(headline, source=source, url=url)
            if dedup_check and not source.startswith("Test_"):
                logger.warning(
                    f"⚠️ Potential duplicate anomaly detected on entity '{dedup_check['matched_entity']}' "
                    f"({dedup_check['similarity']*100:.0f}% overlap). Holding for operator review: '{headline}'"
                )
                result["pending_review"] = True
                result["duplicate_candidate_of"] = (
                    dedup_check["prior_event"].get("hash")
                    or dedup_check["prior_event"].get("headline")
                )
                result["matched_entity"] = dedup_check["matched_entity"]
                result["similarity"] = dedup_check["similarity"]

                # Dispatch duplicate disambiguation notification to Discord
                if send_duplicate_review_discord_notification:
                    try:
                        sent = send_duplicate_review_discord_notification(
                            new_event=result,
                            prior_event=dedup_check["prior_event"],
                            matched_entity=dedup_check["matched_entity"],
                            similarity=dedup_check["similarity"]
                        )
                        result["duplicate_review_notified"] = bool(sent)
                    except Exception as e:
                        logger.warning(f"Failed to dispatch duplicate review Discord notification: {e}")

                if not is_test:
                    self._save_anomaly_record(result)
                return result

            logger.info(f"🚨 HIGH-IMPACT INTRADAY ANOMALY DETECTED [{source}] (Targets: {target_locales}): '{headline}' (Scores: {scores})")

            # Dispatch Discord Webhook Notification (Issue #234)
            if send_intraday_discord_notification:
                try:
                    discord_sent = send_intraday_discord_notification(result)
                    result["discord_notified"] = bool(discord_sent)
                except Exception as e:
                    logger.warning(f"Discord notification dispatch error: {e}")
                    result["discord_notified"] = False

            if is_test:
                logger.info(f"  -> Skipping persistent storage & dashboard rebuild for test execution [{source}].")
            else:
                # 1. Log anomaly event to disk
                self._save_anomaly_record(result)

                # 1b. Retain confirmed non-duplicate anomaly into Hindsight SaaS memory bank (midgley-event-dedupe)
                try:
                    self.deduplicator.retain_event_in_hindsight(result)
                except Exception as h_err:
                    logger.debug(f"Hindsight retention notice: {h_err}")

                # 2. Flush 15-minute SQLite response cache
                clear_lookup_cache()
                logger.info("  -> Cleared SQLite response cache for API gateway.")


                # 3. Log Intraday Revision Record across target locales (Issue #559, Item E-3)
                try:
                    from src.db.client import get_db
                    import hashlib
                    db = get_db()
                    
                    # Record the anomaly event in intraday_events table
                    evt_id = hashlib.sha256(f"{headline}_{source}_{datetime.now(timezone.utc).isoformat()}".encode("utf-8")).hexdigest()[:32]
                    evt_sql = """
                    INSERT INTO intraday_events (
                        event_id, headline, source, url, published_at,
                        geopolitical_risk, supply_disruption, demand_sentiment, opec_action, is_anomaly
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                    ON CONFLICT(event_id) DO NOTHING;
                    """
                    db.execute(evt_sql, (
                        evt_id, headline, source, url or "", datetime.now(timezone.utc).isoformat(),
                        scores.get("geopolitical_risk", 0.0), scores.get("supply_disruption", 0.0),
                        scores.get("demand_sentiment", 0.0), scores.get("opec_action", 0.0)
                    ))

                    for loc in target_locales:
                        # Find the parent forecast for this locale
                        parent_rows = db.execute(
                            "SELECT forecast_id, predicted_price, horizon FROM forecasts WHERE region = ? AND run_type = 'LIVE_PROSPECTIVE' ORDER BY created_at DESC LIMIT 1;",
                            (loc,)
                        )
                        if not parent_rows:
                            logger.warning(f"No active LIVE_PROSPECTIVE parent forecast found in db for region '{loc}'; skipping intraday revision insert.")
                            continue

                        parent_f_id = parent_rows[0]["forecast_id"]
                        base_p = float(parent_rows[0]["predicted_price"])
                        h_step = int(parent_rows[0].get("horizon", 5))

                        pressure = scores.get("overall_price_pressure", 0.0)
                        delta_p = round(base_p * pressure * 0.04, 4)
                        revised_p = round(base_p + delta_p, 4)
                        rev_id = hashlib.sha256(f"{parent_f_id}_{evt_id}_{datetime.now(timezone.utc).isoformat()}".encode("utf-8")).hexdigest()[:32]

                        rev_sql = """
                        INSERT INTO intraday_revisions (
                            revision_id, parent_forecast_id, region, horizon,
                            delta_price, revised_predicted_price, event_id, rationale
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(revision_id) DO NOTHING;
                        """
                        db.execute(rev_sql, (
                            rev_id, parent_f_id, loc, h_step, delta_p, revised_p, evt_id,
                            f"Shock alert: {headline[:80]}"
                        ))
                except Exception as rev_err:
                    logger.debug(f"Notice recording intraday revision to database: {rev_err}")

                # 4. Regenerate Public Web Dashboard
                try:
                    from src.dashboard_generator import generate_public_dashboard
                    generate_public_dashboard()
                    logger.info("  -> Regenerated public dashboard web app (docs/).")
                except Exception as e:
                    logger.warning(f"Failed to regenerate dashboard after anomaly: {e}")

                # 5. Headline Arena Benchmark Submission for Intraday Anomaly Revisions (Issue #182)
                try:
                    from src.headline_arena_connector import HeadlineArenaConnector, submit_midgley_energy_forecasts
                    from src.data_ingestion import fetch_market_data
                    ha_conn = HeadlineArenaConnector()
                    live_dev = os.environ.get("HEADLINE_ARENA_DEV_SUBMIT") == "1"
                    if ha_conn.is_configured and (ha_conn.is_prod or live_dev):
                        m_df = fetch_market_data(start_date="2024-01-01")
                        if not m_df.empty:
                            cl_col = 'wti_crude' if 'wti_crude' in m_df.columns else ('crude_wti' if 'crude_wti' in m_df.columns else None)
                            rb_open = float(m_df['gasoline_rbob'].iloc[-1])
                            cl_open = float(m_df[cl_col].iloc[-1]) if cl_col else 75.0
                            pressure = scores.get("overall_price_pressure", 0.0)
                            rb_revised = rb_open * (1.0 + pressure * 0.04)
                            cl_revised = cl_open * (1.0 + pressure * 0.035)
                            ha_res = submit_midgley_energy_forecasts(
                                rb_open_price=rb_open,
                                rb_p50=rb_revised,
                                cl_open_price=cl_open,
                                cl_p50=cl_revised,
                                live_in_dev=live_dev
                            )
                            logger.info(f"  -> Headline Arena Intraday Benchmark Submission: {ha_res.get('status')}")
                            result["headline_arena_submission"] = ha_res
                except Exception as ha_err:
                    logger.debug(f"Notice during Headline Arena intraday submission: {ha_err}")

        return result

    def run_polling_cycle(self) -> Dict:
        """Executes a full 15-minute polling cycle across free RSS, executive social, and key mover streams."""
        logger.info("Executing 15-minute Intraday Event Monitor cycle...")
        headlines_data = self.fetch_rss_headlines()
        social_data = self.fetch_executive_social_headlines()
        if social_data:
            headlines_data.extend(social_data)
        movers_data = self.fetch_key_movers_headlines()
        if movers_data:
            headlines_data.extend(movers_data)
        geo_data = self.fetch_geopolitical_headlines()
        if geo_data:
            headlines_data.extend(geo_data)
        anomalies_found = []

        for item in headlines_data:
            headline = item["headline"]
            url = item.get("url", "")
            res = self.process_incoming_headline(headline, source=item.get("source", "RSS"), url=url)
            if res["is_anomaly"]:
                anomalies_found.append(res)
                # Process primary anomaly per polling cycle to avoid multiple sequential dashboard rebuilds
                break

        return {
            "status": "success",
            "timestamp": datetime.now().isoformat(),
            "headlines_scanned": len(headlines_data),
            "anomalies_detected": len(anomalies_found),
            "trading_hours_active": is_trading_hours(),
            "anomalies": anomalies_found
        }

    def _save_anomaly_record(self, record: Dict):
        """Appends anomaly record to data/intraday_events.json."""
        os.makedirs("data", exist_ok=True)
        events = []
        if os.path.exists(ANOMALY_LOG_FILE):
            try:
                with open(ANOMALY_LOG_FILE, "r", encoding="utf-8") as f:
                    events = json.load(f)
            except Exception:
                events = []
        events.append(record)
        try:
            with open(ANOMALY_LOG_FILE, "w", encoding="utf-8") as f:
                json.dump(events, f, indent=2)
        except Exception as e:
            logger.warning(f"Failed to write anomaly log '{ANOMALY_LOG_FILE}': {e}")

    def _save_evaluated_record(self, record: Dict):
        """Appends evaluated headline record to data/evaluated_headlines.json and prunes records older than 48 hours."""
        if os.environ.get("TESTING") == "1" and not os.environ.get("TEST_TELEMETRY_PERSIST"):
            return
        os.makedirs("data", exist_ok=True)
        from datetime import timezone
        now = datetime.now(timezone.utc).replace(tzinfo=None)

        evaluated = []
        if os.path.exists(EVALUATED_CACHE_FILE):
            try:
                with open(EVALUATED_CACHE_FILE, "r", encoding="utf-8") as f:
                    evaluated = json.load(f)
                    if not isinstance(evaluated, list):
                        evaluated = []
            except Exception:
                evaluated = []

        entry = {
            "timestamp": record.get("timestamp", datetime.now().isoformat()),
            "headline": record.get("headline", ""),
            "norm_headline": normalize_headline(record.get("headline", "")),
            "url": record.get("url", ""),
            "is_anomaly": record.get("is_anomaly", False),
            "source": record.get("source", "")
        }

        # Keep records within rolling 48h
        pruned = []
        for e in evaluated:
            ts_str = e.get("timestamp", "")
            if ts_str:
                try:
                    dt = datetime.fromisoformat(ts_str).replace(tzinfo=None)
                    if (now - dt).total_seconds() <= 48 * 3600.0:
                        pruned.append(e)
                except Exception:
                    pruned.append(e)
            else:
                pruned.append(e)

        pruned.append(entry)
        try:
            with open(EVALUATED_CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump(pruned, f, indent=2)
        except Exception as e:
            logger.warning(f"Failed to write evaluated headlines cache '{EVALUATED_CACHE_FILE}': {e}")


    def check_feed_health(self) -> Dict[str, Any]:
        """
        Diagnostic Health Check across all intraday news and event ingestion feeds (Issue #267).
        Probes RSS feeds, Executive Social Media, Key Movers, and Geopolitical feeds with latency profiling.
        """
        results = []
        overall_healthy = True

        # 1. Probe Free RSS Feeds
        for feed_url in FREE_RSS_FEEDS:
            start_t = time.time()
            feed_res = {
                "source": "RSS",
                "target": feed_url,
                "status": "UNKNOWN",
                "latency_ms": 0.0,
                "item_count": 0,
                "error": None
            }
            try:
                import urllib.request
                from src.http_client import is_offline_test_fast_path
                if is_offline_test_fast_path(urllib.request.urlopen):
                    raise RuntimeError("Offline test fast path")
                req = urllib.request.Request(
                    feed_url,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
                )
                with urllib.request.urlopen(req, timeout=8) as resp:
                    code = resp.getcode()
                    content = resp.read().decode("utf-8", errors="ignore")
                    latency = (time.time() - start_t) * 1000.0
                    item_count = 0
                    if feedparser:
                        parsed = feedparser.parse(content)
                        item_count = len(parsed.entries)
                    else:
                        item_count = len(re.findall(r'<item>|<entry>', content, re.I))
                    feed_res["status"] = "HEALTHY" if code == 200 and item_count > 0 else "DEGRADED"
                    feed_res["http_code"] = code
                    feed_res["latency_ms"] = round(latency, 2)
                    feed_res["item_count"] = item_count
            except Exception as e:
                feed_res["status"] = "FAILED"
                feed_res["error"] = str(e)
                feed_res["latency_ms"] = round((time.time() - start_t) * 1000.0, 2)
                overall_healthy = False
            results.append(feed_res)

        # 2. Probe Executive Social Feed
        start_t = time.time()
        soc_res = {"source": "Executive_Social", "target": "TruthSocial / RSS Mirror", "status": "UNKNOWN"}
        try:
            posts = self.fetch_executive_social_headlines()
            soc_res["status"] = "HEALTHY" if posts else "DEGRADED"
            soc_res["latency_ms"] = round((time.time() - start_t) * 1000.0, 2)
            soc_res["item_count"] = len(posts)
        except Exception as e:
            soc_res["status"] = "FAILED"
            soc_res["error"] = str(e)
            soc_res["latency_ms"] = round((time.time() - start_t) * 1000.0, 2)
        results.append(soc_res)

        # 3. Probe Key Movers Feed
        start_t = time.time()
        mov_res = {"source": "Key_Movers", "target": "KeyMoversFeedConnector", "status": "UNKNOWN"}
        try:
            movers = self.fetch_key_movers_headlines()
            mov_res["status"] = "HEALTHY" if movers else "DEGRADED"
            mov_res["latency_ms"] = round((time.time() - start_t) * 1000.0, 2)
            mov_res["item_count"] = len(movers)
        except Exception as e:
            mov_res["status"] = "FAILED"
            mov_res["error"] = str(e)
            mov_res["latency_ms"] = round((time.time() - start_t) * 1000.0, 2)
        results.append(mov_res)

        # 4. Probe Geopolitical Feed
        start_t = time.time()
        geo_res = {"source": "Geopolitical", "target": "GeopoliticalFeedConnector", "status": "UNKNOWN"}
        try:
            geo_items = self.fetch_geopolitical_headlines()
            geo_res["status"] = "HEALTHY" if geo_items else "DEGRADED"
            geo_res["latency_ms"] = round((time.time() - start_t) * 1000.0, 2)
            geo_res["item_count"] = len(geo_items)
        except Exception as e:
            geo_res["status"] = "FAILED"
            geo_res["error"] = str(e)
            geo_res["latency_ms"] = round((time.time() - start_t) * 1000.0, 2)
        results.append(geo_res)

        return {
            "timestamp": datetime.now().isoformat(),
            "overall_healthy": overall_healthy,
            "feeds_tested": len(results),
            "feed_details": results
        }


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Multi-Layer Intraday Event Monitor")
    parser.add_argument("--headline", type=str, default="", help="Single headline string to process")
    parser.add_argument("--source", type=str, default="Cloudflare_Worker", help="Headline source identifier")
    parser.add_argument("--url", type=str, default="", help="Headline URL")
    parser.add_argument("--skip-dedup", action="store_true", help="Skip 24h deduplication check")
    parser.add_argument("--check-feeds", action="store_true", help="Execute feed health and latency diagnostics")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)
    monitor = IntradayEventMonitor()

    if args.check_feeds:
        print("\n[DIAGNOSTICS] Executing Intraday Ingestion Feed Health Diagnostics...")
        health = monitor.check_feed_health()
        health_status = "[HEALTHY]" if health['overall_healthy'] else "[DEGRADED/ISSUES]"
        print(f"\nOverall Health: {health_status}")
        print(f"Feeds Tested: {health['feeds_tested']}")
        print("\n" + "=" * 80)
        print(f"{'Source':<18} | {'Status':<10} | {'Latency':<10} | {'Items':<6} | Target / Error")
        print("-" * 80)
        for f in health["feed_details"]:
            target_desc = f.get("error") if f.get("error") else f.get("target", "")[:40]
            lat_str = f"{f.get('latency_ms', 0):.1f}ms"
            print(f"{f.get('source'):<18} | {f.get('status'):<10} | {lat_str:<10} | {f.get('item_count', 0):<6} | {target_desc}")
        print("=" * 80 + "\n")
        return health

    if args.headline:
        res = monitor.process_incoming_headline(
            headline=args.headline,
            source=args.source,
            url=args.url,
            skip_dedup=args.skip_dedup
        )
    else:
        res = monitor.run_polling_cycle()

    print(json.dumps(res, indent=2))
    return res


if __name__ == "__main__":
    main()

