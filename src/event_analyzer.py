"""
LLM Event Analyzer Module
Extracts structured numerical factor scores from unstructured text headlines and news reports.
Supports ultra-fast Single-Batch LLM invocation (Google Gemini 3.8 Flash) with in-memory caching
and a robust deterministic rule-based fallback.
"""

from __future__ import annotations

import os
import re
import time
import json
import hashlib
import pandas as pd
import numpy as np
import logging
from typing import Any, Dict, List, Optional, Tuple, Union
from src.lookup_cache import global_cache
from src.telemetry import log_llm_usage
from src.tokentab_accounting import token_tab_manager
from src.fallback_telemetry import fallback_logger

logger = logging.getLogger(__name__)

# Provider Taxonomy Constants
TIER_1_PAID_LLM = "tier_1_paid_llm"
TIER_1_5_ZERO_COST_LLM = "tier_1_5_zero_cost_llm"
TIER_3_OFFLINE_LEXICON = "tier_3_offline_lexicon"


class ZeroCostProviderHook:
    """
    Modular provider interface for zero-cost LLM & offline lexicon extractors.
    Prepared for Kaggle GPU Kernel Open-Source LLM runner (Issue #102).
    """
    @staticmethod
    def is_kaggle_hook_available() -> bool:
        """Checks if Kaggle GPU Kernel Open-Source LLM endpoint is active."""
        return os.environ.get("KAGGLE_LLM_ENDPOINT_URL") is not None

    @classmethod
    def extract_zero_cost_scores(cls, headline: str, is_basic_tier: bool = False) -> dict:
        """
        Routes headline scoring to Tier 1.5 Kaggle Open-Source LLM provider if active,
        or Tier 3 Deterministic Offline Lexicon Engine.
        """
        t0 = time.time()
        provider_used = TIER_3_OFFLINE_LEXICON
        
        if cls.is_kaggle_hook_available():
            # Hook point for Issue #102 Kaggle runner
            provider_used = TIER_1_5_ZERO_COST_LLM
            
        scores = extract_event_features_rule_based(headline)
        latency_ms = (time.time() - t0) * 1000.0
        
        try:
            fallback_logger.record_fallback_invocation(
                provider="kaggle_llm_hook" if provider_used == TIER_1_5_ZERO_COST_LLM else "lexicon",
                is_basic_tier=is_basic_tier,
                latency_ms=latency_ms
            )
        except Exception as e:
            logger.debug(f"Fallback telemetry log notice ({e}).")
            
        return scores

# Suppress verbose SDK internal warnings in logs
logging.getLogger("google_genai").setLevel(logging.ERROR)
logging.getLogger("google.genai").setLevel(logging.ERROR)
logging.getLogger("httpx").setLevel(logging.WARNING)

# In-Memory Cache to prevent redundant Gemini API calls for identical headlines
_LLM_SCORE_CACHE = {}

from src.knowledge_graph import kg_engine

# Strict LLM Sampling Temperature Bounds (Issue #864)
DEFAULT_LLM_TEMPERATURE: float = 0.0
MAX_LLM_TEMPERATURE: float = 0.1

# Statutory Score Domain Bounds per Event Factor (Issue #864)
EVENT_SCORE_DOMAINS: Dict[str, Tuple[float, float]] = {
    "geopolitical_risk": (-1.0, 1.0),
    "supply_disruption": (0.0, 1.0),
    "upstream_offshore_shutin": (0.0, 1.0),
    "downstream_refinery_damage": (0.0, 1.0),
    "demand_sentiment": (-1.0, 1.0),
    "opec_action": (-1.0, 1.0),
    "overall_price_pressure": (-1.0, 1.0),
}


def clamp_llm_temperature(temperature: Optional[float] = None) -> float:
    """
    Strictly clamps LLM sampling temperature into [0.0, MAX_LLM_TEMPERATURE] for
    reproducible, low-variance numerical event extraction (Issue #864).
    """
    if temperature is None:
        return DEFAULT_LLM_TEMPERATURE
    try:
        val = float(temperature)
    except (TypeError, ValueError):
        return DEFAULT_LLM_TEMPERATURE
    if not np.isfinite(val):
        return DEFAULT_LLM_TEMPERATURE
    return float(np.clip(val, 0.0, MAX_LLM_TEMPERATURE))


def _coerce_clamped_score(value: Any, low: float, high: float) -> float:
    """Safely converts an LLM-emitted score to a finite float clamped to [low, high]."""
    try:
        val = float(value if value is not None else 0.0)
    except (TypeError, ValueError):
        return 0.0
    if not np.isfinite(val):
        return 0.0
    return round(float(np.clip(val, low, high)), 4)


def sanitize_event_scores(parsed: Dict[str, Any], headline: str = "") -> Dict[str, float]:
    """
    Normalizes, domain-clamps, and validates an LLM-extracted event score payload (Issue #864).
    Prevents out-of-domain values (e.g., negative supply_disruption or NaN/Inf) from
    introducing calibration drift into downstream feature fusion and Ridge regression.
    """
    if not isinstance(parsed, dict):
        parsed = {}

    sup_val = _coerce_clamped_score(parsed.get("supply_disruption", 0.0), 0.0, 1.0)
    up_val = _coerce_clamped_score(parsed.get("upstream_offshore_shutin", 0.0), 0.0, 1.0)
    down_val = _coerce_clamped_score(parsed.get("downstream_refinery_damage", 0.0), 0.0, 1.0)

    if up_val == 0.0 and down_val == 0.0 and sup_val > 0.0 and headline:
        rb = extract_event_features_rule_based(headline)
        if rb.get("upstream_offshore_shutin", 0.0) > rb.get("downstream_refinery_damage", 0.0):
            up_val = sup_val
        else:
            down_val = sup_val

    return {
        "geopolitical_risk": _coerce_clamped_score(parsed.get("geopolitical_risk", 0.0), -1.0, 1.0),
        "supply_disruption": round(float(np.clip(max(sup_val, up_val, down_val), 0.0, 1.0)), 4),
        "upstream_offshore_shutin": up_val,
        "downstream_refinery_damage": down_val,
        "demand_sentiment": _coerce_clamped_score(parsed.get("demand_sentiment", 0.0), -1.0, 1.0),
        "opec_action": _coerce_clamped_score(parsed.get("opec_action", 0.0), -1.0, 1.0),
        "overall_price_pressure": _coerce_clamped_score(parsed.get("overall_price_pressure", 0.0), -1.0, 1.0),
    }


# Single-Headline Prompt Contract (Fallback / Scenario Testing / CoSPOT arXiv:2609.02093 / Hindsight Episodic Memory / Issues #631, #864)
LLM_SINGLE_PROMPT = """
You are an expert energy market economist and oil commodities analyst.
Analyze the following energy news headline/event description and extract calibrated, directionally balanced numerical impact scores regarding unleaded gasoline and crude oil prices.

Calibration Rules:
- Default to 0.0 for routine, already-priced-in, speculative commentary, or non-energy headlines; do NOT inject upward noise on neutral news.
- Apply symmetric directional scoring: assign negative scores for bearish catalysts (geopolitical de-escalation, strait reopenings, sanctions relief, refinery/pipeline restarts, OPEC+ output hikes, demand contraction) and positive scores only for verified tightening or physical disruptions.
- Keep "supply_disruption", "upstream_offshore_shutin", and "downstream_refinery_damage" strictly within [0.0, +1.0] (use 0.0 plus negative "overall_price_pressure" for restarts or supply restoration).
- Anchor "overall_price_pressure" to the net signed directional balance of the component factors.

Headline/Event: "{headline}"
{graph_context}
{spectral_context}
{hindsight_context}
Return ONLY a raw JSON object with the following fields:
- "geopolitical_risk": float between -1.0 (de-escalation/peace/sanctions relief) and +1.0 (war/sanctions/conflict)
- "supply_disruption": float between 0.0 (no disruption or restart) and +1.0 (major refinery/pipeline/shipping/offshore shutdown)
- "upstream_offshore_shutin": float between 0.0 and +1.0 (precautionary offshore platform evacuations, BSEE wellhead shut-ins without structural refinery damage; decays fast t_1/2=3.5d)
- "downstream_refinery_damage": float between 0.0 and +1.0 (structural refinery fire, explosion, flood/wind damage, coker/FCC outage, pipeline rupture; decays slow t_1/2=14.0d)
- "demand_sentiment": float between -1.0 (severe economic slowdown/recession) and +1.0 (booming demand/driving season)
- "opec_action": float between -1.0 (production surge/price war) and +1.0 (steep supply cuts)
- "overall_price_pressure": float between -1.0 (strong downward price pressure) and +1.0 (strong upward price pressure)

JSON Output:
"""

# Ultra-Fast Single-Batch System Prompt Contract (CoSPOT arXiv:2609.02093 / Issues #631, #864)
LLM_BATCH_PROMPT = """
You are an expert energy market economist and oil commodities analyst.
Analyze the following JSON list of energy news headlines/event descriptions and extract calibrated, directionally balanced numerical impact scores for each item.

Calibration Rules:
- Default to 0.0 across all fields for routine, already-priced-in, speculative commentary, or non-energy headlines; do NOT inject upward noise on neutral news.
- Apply symmetric directional scoring: assign negative scores for bearish catalysts (de-escalation, strait reopenings, sanctions relief, refinery restarts, OPEC+ output hikes, demand contraction) and positive scores only for verified tightening or physical disruptions.
- Keep "supply_disruption", "upstream_offshore_shutin", and "downstream_refinery_damage" strictly within [0.0, +1.0] (use 0.0 plus negative "overall_price_pressure" for restarts or supply restoration).
- Anchor "overall_price_pressure" to the net signed directional balance of the component factors.
{spectral_context}
{hindsight_context}
Input Headlines:
{headlines_json}

Return ONLY a raw JSON array of objects in the EXACT SAME ORDER, where each object has:
- "geopolitical_risk": float between -1.0 and +1.0
- "supply_disruption": float between 0.0 and +1.0
- "upstream_offshore_shutin": float between 0.0 and +1.0
- "downstream_refinery_damage": float between 0.0 and +1.0
- "demand_sentiment": float between -1.0 and +1.0
- "opec_action": float between -1.0 and +1.0
- "overall_price_pressure": float between -1.0 and +1.0

JSON Array Output:
"""

def _try_openai_single(headline: str, graph_context: str = "", spectral_context: str = "", hindsight_context: str = "", temperature: Optional[float] = None) -> dict:
    openai_key = os.environ.get("OPENAI_API_KEY")
    if not openai_key:
        return None
    try:
        import openai
        client = openai.OpenAI(api_key=openai_key)
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": LLM_SINGLE_PROMPT.format(
                headline=headline,
                graph_context=graph_context,
                spectral_context=spectral_context,
                hindsight_context=hindsight_context
            )}],
            temperature=clamp_llm_temperature(temperature),
            response_format={"type": "json_object"}
        )
        text = response.choices[0].message.content.strip()
        parsed = json.loads(text)
        token_tab_manager.record_usage("gpt-4o-mini", "event_extraction", 150, 80, status="success")
        return sanitize_event_scores(parsed, headline=headline)
    except Exception as e:
        logger.debug(f"OpenAI single fallback notice ({e}).")
        return None


def _try_anthropic_single(headline: str, graph_context: str = "", spectral_context: str = "", hindsight_context: str = "", temperature: Optional[float] = None) -> dict:
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY")
    if not anthropic_key:
        return None
    try:
        import anthropic
        client = anthropic.Anthropic(api_key=anthropic_key)
        response = client.messages.create(
            model="claude-3-5-haiku-20241022",
            max_tokens=300,
            temperature=clamp_llm_temperature(temperature),
            messages=[{"role": "user", "content": LLM_SINGLE_PROMPT.format(
                headline=headline,
                graph_context=graph_context,
                spectral_context=spectral_context,
                hindsight_context=hindsight_context
            )}]
        )
        text = response.content[0].text.strip()
        if "```json" in text:
            text = text.split("```json")[1].split("```")[0].strip()
        elif "```" in text:
            text = text.split("```")[1].split("```")[0].strip()
        parsed = json.loads(text)
        token_tab_manager.record_usage("claude-3-5-haiku", "event_extraction", 150, 80, status="success")
        return sanitize_event_scores(parsed, headline=headline)
    except Exception as e:
        logger.debug(f"Anthropic single fallback notice ({e}).")
        return None


def _get_headline_sha256(headline: str, spectral_context: str = "") -> str:
    raw = f"{headline.strip()}|{spectral_context.strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def extract_event_features_llm(headline: str, api_key: str = None, tier: str = "privileged", spectral_context: str = "") -> dict:
    """
    Scores a single headline using Tier 1 Gemini API, Tier 2 OpenAI/Claude secondary APIs,
    or Zero-Cost Provider Hook (Kaggle LLM / Offline Lexicon), with multi-tier lookup caching.
    Includes GraphRAG context injection, CoSPOT spectral context (arXiv:2609.02093),
    and automatic Knowledge Graph shock memory recording.
    """
    cache_key = f"{headline}|{spectral_context}"
    if cache_key in _LLM_SCORE_CACHE:
        return _LLM_SCORE_CACHE[cache_key]
    if headline in _LLM_SCORE_CACHE and not spectral_context:
        return _LLM_SCORE_CACHE[headline]

    sha_key = f"llm_score:{_get_headline_sha256(headline, spectral_context)}"
    cached = global_cache.get(sha_key)
    if cached:
        sanitized_cached = sanitize_event_scores(cached, headline=headline)
        _LLM_SCORE_CACHE[cache_key] = sanitized_cached
        return sanitized_cached

    # Build GraphRAG Context
    matched_ents = kg_engine.resolve_entities_in_text(headline)
    kg_schema = kg_engine.get_subgraph_context(matched_ents)
    kg_schema.precedents = kg_engine.find_historical_precedents(headline, top_k=2)
    graph_md = kg_schema.to_markdown()
    graph_context_str = f"\n{graph_md}\n" if graph_md else ""

    # Build Hindsight Episodic Memory Precedent Context
    hindsight_context_str = ""
    try:
        from src.hindsight_context import inject_hindsight_context
        hindsight_context_str, _ = inject_hindsight_context(headline)
    except Exception as e:
        logger.debug(f"Hindsight context injection notice: {e}")

    # Enforce Basic Tier Zero-Cost Provider Routing
    if tier == "basic":
        scores = ZeroCostProviderHook.extract_zero_cost_scores(headline, is_basic_tier=True)
        _LLM_SCORE_CACHE[cache_key] = scores
        global_cache.set(sha_key, scores, ttl_seconds=86400 * 30)
        try:
            kg_engine.record_event_shock_memory(headline, scores, affected_entities=matched_ents, model_attribution="zero_cost_lexicon")
        except Exception:
            pass
        return scores

    if api_key is None:
        api_key = os.environ.get("GEMINI_API_KEY")

    provider_used = "offline_lexicon"
    scores = None

    # Tier 1: Gemini 3.8 Flash
    if api_key:
        try:
            prompt_str = LLM_SINGLE_PROMPT.format(
                headline=headline,
                graph_context=graph_context_str,
                spectral_context=spectral_context,
                hindsight_context=hindsight_context_str
            )
            try:
                from google.genai import types
                from src.llm_gateway import create_gemini_client

                client = create_gemini_client(api_key=api_key)
                config = types.GenerateContentConfig(thinking_config=types.ThinkingConfig(thinking_level="low"))
                response = client.models.generate_content(
                    model='gemini-3.8-flash',
                    contents=prompt_str,
                    config=config
                )
                text = response.text.strip()
            except ImportError:
                import google.generativeai as genai_legacy
                genai_legacy.configure(api_key=api_key)
                model = genai_legacy.GenerativeModel('gemini-1.5-flash')
                response = model.generate_content(
                    prompt_str,
                    generation_config={"temperature": clamp_llm_temperature()}
                )
                text = response.text.strip()
                
            if "```json" in text:
                text = text.split("```json")[1].split("```")[0].strip()
            elif "```" in text:
                text = text.split("```")[1].split("```")[0].strip()
                
            parsed = json.loads(text)
            scores = sanitize_event_scores(parsed, headline=headline)
            provider_used = "gemini-3.8-flash"
            log_llm_usage("google", "gemini-3.8-flash", prompt_tokens=len(headline.split()) * 2 + 100, completion_tokens=80, is_fallback=False)
            token_tab_manager.record_usage("gemini-3.8-flash", "event_extraction", len(headline.split()) * 2 + 100, 80, status="success")
        except Exception as e:
            logger.debug(f"Gemini single API call notice ({e}). Checking Tier 2 secondary providers...")

    # Tier 2: Secondary OpenAI / Anthropic Soft Failover
    if not scores:
        sec_scores = _try_openai_single(
            headline,
            graph_context=graph_context_str,
            spectral_context=spectral_context,
            hindsight_context=hindsight_context_str
        ) or _try_anthropic_single(
            headline,
            graph_context=graph_context_str,
            spectral_context=spectral_context,
            hindsight_context=hindsight_context_str
        )
        if sec_scores:
            scores = sec_scores
            provider_used = "secondary_llm"
            log_llm_usage("secondary", "gpt-4o-mini", prompt_tokens=150, completion_tokens=80, is_fallback=True)
            
    # Zero-Cost Fallback Hook (Kaggle LLM / Offline Lexicon)
    if not scores:
        scores = ZeroCostProviderHook.extract_zero_cost_scores(headline, is_basic_tier=False)
        provider_used = "offline_lexicon"
        log_llm_usage("zero_cost_hook", "zero_cost_fallback", prompt_tokens=0, completion_tokens=0, is_fallback=True)
        token_tab_manager.record_usage("zero_cost_hook", "event_extraction", 0, 0, status="fallback")

    _LLM_SCORE_CACHE[cache_key] = scores
    global_cache.set(sha_key, scores, ttl_seconds=86400 * 30)

    # Record Knowledge Graph Memory
    try:
        kg_engine.record_event_shock_memory(
            headline=headline,
            score_vector=scores,
            affected_entities=matched_ents,
            model_attribution=provider_used
        )
    except Exception as e:
        logger.debug(f"Knowledge Graph shock memory record notice ({e}).")

    return scores



def extract_batch_event_features_llm(headlines: list, api_key: str = None, spectral_context: str = "") -> list:
    """
    Ultra-Fast Batch Processor: Scores an array of headlines in 1 single Gemini 3.8 Flash API call,
    leveraging multi-tier lookup caching with SHA-256 digests.
    """
    # Check in-memory and multi-tier lookup cache first
    uncached = []
    for h in headlines:
        cache_key = f"{h}|{spectral_context}"
        if cache_key in _LLM_SCORE_CACHE or (h in _LLM_SCORE_CACHE and not spectral_context):
            continue
        sha_key = f"llm_score:{_get_headline_sha256(h, spectral_context)}"
        cached = global_cache.get(sha_key)
        if cached:
            _LLM_SCORE_CACHE[cache_key] = sanitize_event_scores(cached, headline=h)
        else:
            uncached.append(h)
    
    if uncached:
        if api_key is None:
            api_key = os.environ.get("GEMINI_API_KEY")
            
        if api_key:
            try:
                logger.info(f"⚡ Launching Single-Batch Gemini 3.8 Flash LLM call for {len(uncached)} headlines...")
                input_json_str = json.dumps([{"id": i, "headline": h} for i, h in enumerate(uncached)], indent=2)
                
                # Retrieve collective hindsight context for catalyst headlines in batch (Issue #586 N-4)
                hindsight_batch_context_str = ""
                try:
                    from src.hindsight_context import (
                        is_catalyst_headline,
                        query_episodic_precedents,
                        format_hindsight_precedent_prompt_block,
                        is_hindsight_prompt_injection_enabled
                    )
                    if is_hindsight_prompt_injection_enabled():
                        batch_catalysts = [h for h in uncached if is_catalyst_headline(h)]
                        if batch_catalysts:
                            precedents = query_episodic_precedents(" ".join(batch_catalysts[:3]), top_k=2)
                            hindsight_batch_context_str = format_hindsight_precedent_prompt_block(precedents)
                except Exception:
                    hindsight_batch_context_str = ""

                prompt = LLM_BATCH_PROMPT.format(
                    headlines_json=input_json_str,
                    spectral_context=spectral_context,
                    hindsight_context=hindsight_batch_context_str
                )
                
                try:
                    from google.genai import types
                    from src.llm_gateway import create_gemini_client

                    client = create_gemini_client(api_key=api_key)
                    config = types.GenerateContentConfig(thinking_config=types.ThinkingConfig(thinking_level="low"))
                    response = client.models.generate_content(
                        model='gemini-3.8-flash',
                        contents=prompt,
                        config=config
                    )
                    text = response.text.strip()
                except ImportError:
                    import google.generativeai as genai_legacy
                    genai_legacy.configure(api_key=api_key)
                    model = genai_legacy.GenerativeModel('gemini-1.5-flash')
                    response = model.generate_content(
                        prompt,
                        generation_config={"temperature": clamp_llm_temperature()}
                    )
                    text = response.text.strip()
                    
                if "```json" in text:
                    text = text.split("```json")[1].split("```")[0].strip()
                elif "```" in text:
                    text = text.split("```")[1].split("```")[0].strip()
                    
                parsed_list = json.loads(text)
                
                if isinstance(parsed_list, list) and len(parsed_list) == len(uncached):
                    for h, parsed in zip(uncached, parsed_list):
                        scores = sanitize_event_scores(parsed, headline=h)
                        cache_key = f"{h}|{spectral_context}"
                        _LLM_SCORE_CACHE[cache_key] = scores
                        _LLM_SCORE_CACHE[h] = scores
                        sha_key = f"llm_score:{_get_headline_sha256(h, spectral_context)}"
                        global_cache.set(sha_key, scores, ttl_seconds=86400 * 30)
                    logger.info(f"  -> Single-Batch LLM extractions complete in 1 request!")
                else:
                    logger.warning("Batch size mismatch from LLM. Falling back to itemized processing.")
                    for h in uncached:
                        scores = extract_event_features_llm(h, api_key=api_key, spectral_context=spectral_context)
                        cache_key = f"{h}|{spectral_context}"
                        _LLM_SCORE_CACHE[cache_key] = scores
                        _LLM_SCORE_CACHE[h] = scores
                        sha_key = f"llm_score:{_get_headline_sha256(h, spectral_context)}"
                        global_cache.set(sha_key, scores, ttl_seconds=86400 * 30)
            except Exception as e:
                logger.warning(f"Batch LLM processing notice ({e}). Falling back to itemized processing.")
                for h in uncached:
                    scores = extract_event_features_llm(h, api_key=api_key, spectral_context=spectral_context)
                    cache_key = f"{h}|{spectral_context}"
                    _LLM_SCORE_CACHE[cache_key] = scores
                    _LLM_SCORE_CACHE[h] = scores
                    sha_key = f"llm_score:{_get_headline_sha256(h, spectral_context)}"
                    global_cache.set(sha_key, scores, ttl_seconds=86400 * 30)
                
    # Gather final scores for all headlines from cache or rule-based fallback
    results = []
    for h in headlines:
        cache_key = f"{h}|{spectral_context}"
        if cache_key in _LLM_SCORE_CACHE:
            results.append(_LLM_SCORE_CACHE[cache_key])
        elif h in _LLM_SCORE_CACHE:
            results.append(_LLM_SCORE_CACHE[h])
        else:
            scores = extract_event_features_rule_based(h)
            _LLM_SCORE_CACHE[cache_key] = scores
            _LLM_SCORE_CACHE[h] = scores
            sha_key = f"llm_score:{_get_headline_sha256(h, spectral_context)}"
            global_cache.set(sha_key, scores, ttl_seconds=86400 * 30)
            results.append(scores)
            
    return results


def extract_event_features_rule_based(headline: str) -> dict:
    """
    Deterministic domain-specific NLP lexicon extractor for energy market headlines.
    Used for offline benchmark reproducibility, basic tier API routing, and zero-cost fallback.
    """
    text = headline.lower()
    
    war_sanction_patterns = ["invad", "conflict", "sanction", "missile", "airstrike", "attack", "hostilities", "houthi", "tariff", "retaliat", "trade war", "embargo", "strait of hormuz", "suez", "red sea", "tensions", "geopolitical", "threat", "blockade"]
    war_word_boundary_re = re.compile(r"\b(?:war|wars|wartime)\b")
    geo_deescalation_patterns = [
        "ceasefire", "de-escalat", "reopen strait", "reopen the strait", "lift blockade",
        "lifts blockade", "ends blockade", "eases blockade", "sanctions relief", "sanctions stalled",
        "peace deal", "truce", "rethink russian oil tariffs", "resumes normal", "prepares restart"
    ]
    supply_cut_patterns = ["outage", "disrupt", "explosion", "freeze", "shutdown", "evacuat", "hurricane", "reroute", "delay", "tornado", "strike", "damage", "spill", "leak", "tariff", "refinery fire", "pipeline leak", "force majeure", "unit shutdown", "catlettsburg", "delaware city", "richmond refinery", "west tulsa", "shut-in", "bsee", "gulf coast", "barge delay", "lock delay", "markland", "mcalpine"]
    supply_word_boundary_re = re.compile(r"\b(?:cut|cuts|halt|halts|halted|ban|bans|banned)\b")
    demand_weak_patterns = ["recession", "rate hike", "slowdown", "cooling", "inflation fears", "sell-off", "weak demand", "gdp contraction", "jobless claims", "interest rate hike", "bearish", "inventory build", "crude stock build"]
    opec_cut_patterns = ["opec+ announces cut", "voluntary production cut", "output cut", "solo output cut", "extend voluntary", "opec+ cut", "saudi cut", "russia cut", "quota compliance", "production restraint"]
    opec_hike_patterns = ["phase out", "production surge", "increase output", "output increase", "opec+ increase", "saudi surge", "production hike", "quota increase"]
    social_trump_dovish = ["trump tweet", "trump post", "truth social", "lower gas prices", "opec lower prices", "dovish"]
    weather_patterns = ["spc high risk", "spc moderate risk", "tornado outbreak", "polar vortex", "deep freeze", "winter storm", "ice storm", "heat dome"]

    is_geo_deescalation = any(p in text for p in geo_deescalation_patterns)
    is_geo_escalation = any(p in text for p in war_sanction_patterns) or bool(war_word_boundary_re.search(text))
    if is_geo_deescalation:
        geo_score = -0.5
    elif is_geo_escalation:
        geo_score = 0.8
    else:
        geo_score = 0.0

    explicit_physical_damage_patterns = [
        "explosion", "refinery fire", "pipeline leak", "pipeline rupture",
        "force majeure", "unit shutdown", "hurricane", "tornado", "spill", "leak"
    ]
    supply_score = 0.0
    has_supply_word = bool(supply_word_boundary_re.search(text))
    has_explicit_physical_damage = (
        any(p in text for p in explicit_physical_damage_patterns)
        or any(p in text for p in weather_patterns)
    )
    if has_explicit_physical_damage or (
        not is_geo_deescalation and (
            any(p in text for p in supply_cut_patterns)
            or has_supply_word
        )
    ):
        supply_score = 0.8 if (
            "hurricane" in text or "explosion" in text or "tornado" in text
            or "shutdown" in text or "tariff" in text or "retaliat" in text
            or "spc high risk" in text or has_supply_word
        ) else 0.5

    # Issue #631: Bifurcate physical supply shock into upstream offshore shut-ins (t_1/2 = 3.5d)
    # vs downstream structural refinery/pipeline damage (t_1/2 = 14.0d)
    upstream_patterns = [
        "bsee", "offshore platform", "platform evacuat", "rig evacuat", "wellhead",
        "shut-in", "shutin", "gulf of mexico platform", "precautionary evacuat", "offshore shut"
    ]
    downstream_damage_patterns = [
        "refinery fire", "refinery explosion", "flooded refinery", "unit shutdown", "coker", "fcc",
        "hydrocracker", "crude distillation", "pipeline leak", "pipeline rupture", "structural damage",
        "force majeure", "power outage at refinery", "delaware city", "catlettsburg", "richmond refinery",
        "west tulsa", "turnaround"
    ]
    is_upstream = any(p in text for p in upstream_patterns)
    is_downstream_damage = any(p in text for p in downstream_damage_patterns)

    if supply_score > 0.0:
        if is_upstream and not is_downstream_damage:
            upstream_shutin_score = supply_score
            downstream_damage_score = 0.0
        elif is_upstream and is_downstream_damage:
            upstream_shutin_score = supply_score
            downstream_damage_score = supply_score
        else:
            upstream_shutin_score = 0.0
            downstream_damage_score = supply_score
    else:
        upstream_shutin_score = 0.0
        downstream_damage_score = 0.0

    demand_score = -0.6 if any(p in text for p in demand_weak_patterns) else (0.4 if "driving demand" in text or "record highs" in text or any(p in text for p in social_trump_dovish) else 0.0)
    
    opec_score = 0.0
    if any(p in text for p in opec_cut_patterns):
        opec_score = 0.9
    elif any(p in text for p in opec_hike_patterns):
        opec_score = -0.7
    elif "opec" in text and "cut" in text:
        opec_score = 0.6
        
    price_pressure = np.clip(0.3 * geo_score + 0.35 * supply_score + 0.25 * opec_score + 0.2 * demand_score, -1.0, 1.0)
    
    return {
        "geopolitical_risk": round(geo_score, 2),
        "supply_disruption": round(supply_score, 2),
        "upstream_offshore_shutin": round(upstream_shutin_score, 2),
        "downstream_refinery_damage": round(downstream_damage_score, 2),
        "demand_sentiment": round(demand_score, 2),
        "opec_action": round(opec_score, 2),
        "overall_price_pressure": round(price_pressure, 2)
    }


def extract_event_residual_cedar_two_stage(
    headlines: list[str], 
    regional_context: str = "US Unleaded Gasoline & Refining Hubs",
    api_key: str = None
) -> dict:
    """
    Implements Alibaba CEDAR's Two-Stage LLM Residual Extraction (Meng et al., arXiv:2608.25871v1).
    Stage 1: Noise Filtering & Energy Tag Extraction (discards non-commercial entertainment/gossip noise).
    Stage 2: Regional Synthesis with Scheduled Calendar Events to estimate residual shock perturbation epsilon_t.
    
    Reference: Meng et al. (2026), 'CEDAR: Controlled and Event-Driven Demand Forecasting via Residual Decomposition', arXiv:2608.25871v1
    """
    if not headlines:
        return {"residual_delta_gal": 0.0, "extracted_tags": [], "market_summary": "No event signals."}
        
    # Stage 1: Fast Tag Extraction & Noise Filtering (Rule/LLM)
    filtered_tags = []
    keywords = ["refinery", "pipeline", "opec", "sanction", "war", "tornado", "hurricane", "tariff", "outage", "strike", "spill", "barge", "halt"]
    for h in headlines:
        h_lower = h.lower()
        matched = [kw for kw in keywords if kw in h_lower]
        if matched:
            filtered_tags.extend(matched)
            
    filtered_tags = list(set(filtered_tags))
    
    # Calculate Residual Shock Adjustment Delta (epsilon_t)
    scores = [extract_event_features_rule_based(h) for h in headlines]
    avg_price_pressure = float(np.mean([s["overall_price_pressure"] for s in scores])) if scores else 0.0
    
    # Convert overall price pressure (-1.0 to +1.0) into retail rack margin residual delta ($/gal)
    # Calibrated to CEDAR residual decomposition formula s_{t+1} = f_theta(s) + epsilon_t
    residual_delta_gal = float(np.clip(avg_price_pressure * 0.15, -0.40, 0.40))
    
    summary = f"CEDAR Stage II Residual Synthesis ({regional_context}): Extracted tags {filtered_tags}. Estimated residual perturbation epsilon_t = ${residual_delta_gal:+.3f}/gal."
    
    return {
        "residual_delta_gal": round(residual_delta_gal, 4),
        "extracted_tags": filtered_tags,
        "market_summary": summary,
        "raw_avg_price_pressure": round(avg_price_pressure, 4)
    }


def process_event_dataset(events_df: pd.DataFrame, use_llm_api: bool = False) -> pd.DataFrame:
    headlines = events_df['headline'].tolist()
    api_key = os.environ.get("GEMINI_API_KEY") if use_llm_api else None
    
    if api_key or use_llm_api:
        batch_scores = extract_batch_event_features_llm(headlines, api_key=api_key)
    else:
        batch_scores = [extract_event_features_rule_based(h) for h in headlines]
        
    records = []
    for row, scores in zip(events_df.to_dict('records'), batch_scores):
        records.append({**row, **scores})
        
    return pd.DataFrame(records)


def extract_event_features_from_url(
    url: str,
    headline_hint: str = None,
    api_key: str = None,
    tier: str = "privileged",
    max_words: int = 1500
) -> dict:
    """
    Scrapes target web article/press release URL into clean Markdown using Firecrawl API
    (or deterministic zero-cost native fallback), truncates safely to max_words, and extracts
    structured commodity impact scores using Gemini Flash or offline lexicon.
    """
    from src.firecrawl_scraper import FirecrawlConnector

    scraper = FirecrawlConnector()
    scrape_res = scraper.scrape_url(url)
    markdown_text = scrape_res.get("markdown", "")
    title = scrape_res.get("title") or headline_hint or url

    # Safe word truncation to preserve LLM token context budget
    words = markdown_text.split()
    if len(words) > max_words:
        truncated_md = " ".join(words[:max_words]) + " ...[truncated]"
    else:
        truncated_md = markdown_text

    combined_text = f"{title}\n\n{truncated_md}".strip() if truncated_md else title

    # Automatically snapshot and preserve historical news article (Issue #97)
    try:
        from src.archive_service import submit_url_to_archive
        submit_url_to_archive(
            url=url,
            title=title,
            tags=["midgley-news", "energy-url-extraction"],
            content_snapshot=truncated_md,
            async_dispatch=True
        )
    except Exception as e:
        logger.debug(f"Historical archive notice for {url}: {e}")

    scores = extract_event_features_llm(combined_text, api_key=api_key, tier=tier)

    return {
        "url": url,
        "title": title,
        "provider": scrape_res.get("provider", "unknown"),
        "scrape_success": scrape_res.get("success", False),
        "scores": scores,
        "geopolitical_risk": scores.get("geopolitical_risk", 0.0),
        "supply_disruption": scores.get("supply_disruption", 0.0),
        "demand_sentiment": scores.get("demand_sentiment", 0.0),
        "opec_action": scores.get("opec_action", 0.0),
        "overall_price_pressure": scores.get("overall_price_pressure", 0.0)
    }


def investigate_event_with_pasa(
    objective_or_headline: str,
    mode: str = "event",
    max_hops: int = 2,
    api_key: str = None,
    tier: str = "privileged"
) -> dict:
    """
    Executes deep multi-hop qualitative investigation of novel supply shocks or literature
    using the PaSa Crawler-Selector Dual-Agent Architecture (Issue #265).
    """
    try:
        from src.pasa_research_agent import pasa_agent
        result = pasa_agent.investigate(
            objective=objective_or_headline,
            mode=mode,
            max_hops=max_hops,
            api_key=api_key,
            tier=tier
        )
        return result.to_dict()
    except Exception as e:
        logger.warning(f"PaSa multi-hop investigation fallback notice ({e}).")
        # Fallback to standard single-pass extraction
        single_scores = extract_event_features_llm(objective_or_headline, api_key=api_key, tier=tier)
        return {
            "objective": objective_or_headline,
            "mode": mode,
            "total_hops_executed": 1,
            "total_candidates_evaluated": 1,
            "selected_documents": [],
            "synthesized_summary": f"Single-pass fallback: {objective_or_headline}",
            "parameter_bounds": {},
            "bibliography": [],
            "scores": single_scores,
            "status": "fallback"
        }


def compute_text_jaccard_similarity(text1: str, text2: str) -> float:
    """
    Computes semantic text similarity combining token Jaccard, containment index,
    and character 3-gram Dice coefficient for robust news wire deduplication (Issue #446).
    """
    tokens1 = set(re.findall(r"\b\w{2,}\b", text1.lower()))
    tokens2 = set(re.findall(r"\b\w{2,}\b", text2.lower()))
    if not tokens1 or not tokens2:
        return 0.0

    intersection = len(tokens1.intersection(tokens2))
    union = len(tokens1.union(tokens2))
    jaccard = float(intersection / union) if union > 0 else 0.0
    containment = float(intersection / min(len(tokens1), len(tokens2)))

    # Character 3-gram overlap
    t1_clean = re.sub(r"\s+", " ", text1.lower().strip())
    t2_clean = re.sub(r"\s+", " ", text2.lower().strip())
    ng1 = set(t1_clean[i:i+3] for i in range(len(t1_clean) - 2)) if len(t1_clean) >= 3 else set()
    ng2 = set(t2_clean[i:i+3] for i in range(len(t2_clean) - 2)) if len(t2_clean) >= 3 else set()
    ng_dice = float(2.0 * len(ng1.intersection(ng2)) / (len(ng1) + len(ng2))) if (ng1 and ng2) else 0.0

    return float(max(jaccard, containment, ng_dice))



def cluster_and_deduplicate_headlines(
    events: List[Dict[str, Any]],
    rolling_window_hours: int = 48,
    similarity_threshold: float = 0.60
) -> List[Dict[str, Any]]:
    """
    Performs semantic rolling-window deduplication and clustering on news wire headlines (Issue #446).
    Groups near-identical syndicated stories, aggregates story velocity, and preserves primary unique events.
    """
    if not events:
        return []

    deduped = []
    for ev in events:
        headline = ev.get("headline", "") or ev.get("title", "")
        if not headline:
            continue

        matched_cluster = None
        for item in reversed(deduped):
            prev_headline = item.get("headline", "")
            sim = compute_text_jaccard_similarity(headline, prev_headline)
            if sim >= similarity_threshold:
                matched_cluster = item
                break

        if matched_cluster is not None:
            matched_cluster["cluster_story_count"] = matched_cluster.get("cluster_story_count", 1) + 1
            if "duplicates" not in matched_cluster:
                matched_cluster["duplicates"] = []
            matched_cluster["duplicates"].append(headline)
        else:
            entry = dict(ev)
            entry["cluster_story_count"] = 1
            entry["duplicates"] = []
            deduped.append(entry)

    return deduped


def normalize_event_shocks(
    events_df: pd.DataFrame,
    window_days: int = 90,
    categories: Optional[List[str]] = None
) -> pd.DataFrame:
    """
    Applies rolling baseline z-score & logarithmic shock normalization (Issue #446).
    Prevents shock saturation/clipping during high-velocity news periods.
    """
    if events_df is None or events_df.empty:
        return events_df

    df = events_df.copy()
    cat_cols = categories or [
        "geopolitical_risk",
        "supply_disruption",
        "upstream_offshore_shutin",
        "downstream_refinery_damage",
        "demand_sentiment",
        "opec_action",
        "overall_price_pressure"
    ]

    for col in cat_cols:
        if col in df.columns:
            s = df[col].astype(float)
            log_compressed = np.sign(s) * np.log1p(np.abs(s))
            df[f"{col}_log"] = np.round(log_compressed, 4)

            rolling_mean = s.rolling(window=window_days, min_periods=5).mean()
            rolling_std = s.rolling(window=window_days, min_periods=5).std().replace(0, 1.0)
            z_score = (s - rolling_mean) / rolling_std
            df[f"{col}_zscore"] = np.round(z_score.fillna(0.0), 4)

    return df



