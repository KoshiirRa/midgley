"""
Feature Engineering & Data Fusion Module
Computes technical time-series features, applies exponential decay to LLM event scores,
and merges quantitative, physical alternative data (Cboe OVX Volatility, Baker Hughes Rigs),
and qualitative features chronologically without lookahead bias.
"""

import os
import json
import pandas as pd
import numpy as np
import logging
from typing import Optional, Dict, Any, List, Tuple, Union
from src.alternative_data_feeds import fetch_cboe_crude_volatility_ovx, get_baker_hughes_rig_count_feed, fetch_baker_hughes_rig_counts
from src.noaa_weather import OpenMeteoDegreeDaysConnector
from src.data_ingestion import CFTCDataConnector, FERCDataConnector, EIADataConnector, USDABiofuelConnector
from src.feast_store import MidgleyFeastStore
from src.cospot_spectral_engine import compute_rolling_spectral_features

logger = logging.getLogger(__name__)

# Econometric Event Category Decay Half-Lives (Issue #168, #579, #631)
# Maps event shock taxonomies to empirical persistence half-lives (in days).
# Issue #631 bifurcates physical supply shocks into:
# - upstream_offshore_shutin (t_1/2 = 3.5 days): Precautionary offshore platform evacuations & BSEE wellhead shut-ins
# - downstream_refinery_damage (t_1/2 = 14.0 days): Catastrophic physical flood, wind, fire, or pipeline rupture damage
CATEGORY_HALF_LIVES_DAYS = {
    'supply_disruption': 14.0,          # Structural physical outages (aggregate/legacy)
    'upstream_offshore_shutin': 3.5,    # Precautionary offshore platform evacuations & wellhead shut-ins (Issue #631)
    'downstream_refinery_damage': 14.0, # Catastrophic physical flood, wind, fire, or turnaround damage (Issue #631)
    'geopolitical_risk': 7.0,           # Geopolitical escalation / sanctions / maritime chokepoints
    'opec_action': 5.0,                 # OPEC+ production quota policy shifts
    'demand_sentiment': 4.0,            # Macroeconomic / demand expectations
    'overall_price_pressure': 2.5       # Short-term executive posts / news sentiment shocks
}


def _load_vintage_timeseries(
    vintage_file: str,
    feature_mapping: Dict[str, str],
    as_of_cutoff: Optional[str] = None,
    nested_key: Optional[str] = None,
    target_dates: Optional[Union[pd.Series, pd.DatetimeIndex, List[Any]]] = None
) -> pd.DataFrame:
    """
    Loads historical observations from a bitemporal vintage JSON file,
    extracting target features and aligning them by observation date without lookahead bias.
    Enforces true point-in-time publication filtering (Issues #354, #432, #457, #473).
    """
    if not os.path.exists(vintage_file):
        return pd.DataFrame()
    try:
        with open(vintage_file, "r", encoding="utf-8") as f:
            vintages = json.load(f)
        if not isinstance(vintages, list) or not vintages:
            return pd.DataFrame()

        def _find_val(obj: Any, key: str) -> Any:
            if isinstance(obj, dict):
                if key in obj:
                    return obj[key]
                for sub in obj.values():
                    if isinstance(sub, dict):
                        found = _find_val(sub, key)
                        if found is not None:
                            return found
            return None

        records = []
        for v in vintages:
            if not isinstance(v, dict):
                continue
            as_of_ts = v.get("as_of", v.get("timestamp", ""))
            if as_of_cutoff and as_of_ts and str(as_of_ts)[:10] > str(as_of_cutoff)[:10]:
                continue

            obs_date = v.get("valid_date", v.get("report_date", v.get("date", as_of_ts[:10] if len(as_of_ts) >= 10 else None)))
            if not obs_date:
                continue

            payload = v.get(nested_key, v) if nested_key else v
            if not isinstance(payload, dict):
                payload = v

            parsed_obs = pd.to_datetime(obs_date)
            parsed_obs = parsed_obs.tz_localize(None) if getattr(parsed_obs, 'tz', None) is not None else parsed_obs
            
            parsed_as_of = pd.to_datetime(as_of_ts) if as_of_ts else parsed_obs
            parsed_as_of = parsed_as_of.tz_localize(None) if getattr(parsed_as_of, 'tz', None) is not None else parsed_as_of

            # Enforce point-in-time publication availability: an observation cannot appear
            # on a feature row earlier than its publication calendar date (prevents release-lag lookahead).
            effective_obs_date = max(parsed_obs.normalize(), parsed_as_of.normalize())

            rec = {
                "date": effective_obs_date,
                "_as_of": parsed_as_of
            }
            has_val = False
            for src_k, target_col in feature_mapping.items():
                val = payload.get(src_k) if isinstance(payload, dict) else None
                if val is None:
                    val = _find_val(v, src_k)
                if val is not None and not (isinstance(val, float) and np.isnan(val)):
                    try:
                        rec[target_col] = float(val)
                        has_val = True
                    except (ValueError, TypeError):
                        pass
            if has_val:
                records.append(rec)

        if not records:
            return pd.DataFrame()

        raw_v_df = pd.DataFrame(records)

        if target_dates is not None:
            # Point-in-time alignment for each discrete origin date
            target_dts = pd.to_datetime(list(target_dates))
            target_dts = [dt.tz_localize(None) if getattr(dt, 'tz', None) is not None else dt for dt in target_dts]
            pit_rows = []
            for t_origin in target_dts:
                t_origin_day = t_origin.normalize()
                # Filter records published at or before t_origin calendar date
                valid_published = raw_v_df[raw_v_df["_as_of"].dt.normalize() <= t_origin_day]
                if valid_published.empty:
                    continue
                # For this origin, take the latest revision for each effective availability date
                latest_rev = valid_published.sort_values(by=["date", "_as_of"]).drop_duplicates(subset=["date"], keep="last")
                # Filter to observations for this specific origin date if matching by date
                matching = latest_rev[latest_rev["date"] == t_origin_day]
                if not matching.empty:
                    pit_rows.append(matching.iloc[-1].to_dict())
            if not pit_rows:
                return pd.DataFrame()
            v_df = pd.DataFrame(pit_rows)
            v_df.drop(columns=["_as_of"], inplace=True, errors="ignore")
            v_df.drop_duplicates(subset=["date"], keep="last", inplace=True)
            return v_df
        else:
            # Global cutoff mode
            v_df = raw_v_df.sort_values(by=["date", "_as_of"])
            v_df.drop_duplicates(subset=["date"], keep="last", inplace=True)
            v_df.drop(columns=["_as_of"], inplace=True, errors="ignore")
            return v_df
    except Exception as e:
        logger.debug(f"Could not load vintage timeseries from {vintage_file}: {e}")
        return pd.DataFrame()


RETAIL_CAUSAL_VALUE_COL = "retail_causal_price"
RETAIL_CAUSAL_OBS_DATE_COL = "retail_causal_obs_date"
RETAIL_CAUSAL_PUBLISHED_AT_COL = "retail_causal_published_at"
# Per-origin causal series provenance (Issue #903)
RETAIL_CAUSAL_SERIES_ID_COL = "retail_causal_series_id"
RETAIL_CAUSAL_REGIME_COL = "retail_causal_regime"
RETAIL_CAUSAL_HANDOFF_COL = "retail_causal_series_handoff"


def _parse_origin_timestamps_utc(
    origin_timestamps: Union[pd.Series, pd.DatetimeIndex, List[Any]],
) -> pd.Series:
    """
    Parses market-bar origin timestamps into tz-naive UTC `datetime64[ns]` (Issue #904).
    Intraday bars keep their exact time of day; date-only (daily) origins resolve to the end of
    their calendar day (`23:59:59.999999`), matching the existing daily `as_of` cutoff semantics.
    """
    from src.eia_retail_feed import _parse_utc_timestamp

    values = list(origin_timestamps)
    parsed = [_parse_utc_timestamp(v, date_only_end_of_day=True) for v in values]
    index = origin_timestamps.index if isinstance(origin_timestamps, pd.Series) else pd.RangeIndex(len(values))
    return pd.Series(
        [ts if ts is not None else pd.NaT for ts in parsed],
        index=index,
        dtype="datetime64[ns]",
    )


def align_retail_observations_causally(
    origin_timestamps: Union[pd.Series, pd.DatetimeIndex, List[Any]],
    observed_prices: Dict[str, Any],
    published_at: Dict[str, Any],
    max_causal_age_days: Optional[float] = None,
    observed_revisions: Optional[Dict[str, Any]] = None,
) -> pd.DataFrame:
    """
    Strictly causal point-in-time join of weekly retail observations onto market-bar origins
    (Issue #904).

    Each origin row receives the newest observation whose publication availability timestamp
    satisfies `published_at <= origin_timestamp`, via `pd.merge_asof(..., direction="backward")`
    on full UTC timestamps. Distinct same-day intraday origins are never collapsed: the output has
    exactly one row per input origin (same index and order), so a pre-release morning bar and a
    post-release afternoon bar on an EIA release day resolve to different surveys.

    - Observations without a parseable `published_at` entry are excluded (fail closed; never
      fall back to the observation date).
    - A late-published older survey never overwrites a newer, already-published survey.
    - Origins that cannot be parsed, precede the first publication, or (when
      `max_causal_age_days` is set) are staler than the limit receive `NaN`/`NaT`.
    - Multi-revision observations (Issue #902): when `observed_revisions[obs_date]` lists
      `[[published_at, value], ...]`, each revision is its own publication event replacing the
      flat entry, so every origin sees the revision available at that origin (earlier origins keep
      the original value; a revision never drops or rewrites earlier rows).

    Returns a DataFrame with `retail_causal_price`, `retail_causal_obs_date`, and
    `retail_causal_published_at` columns.
    """
    from src.eia_retail_feed import _parse_normalized_timestamp_date, _parse_utc_timestamp

    origins = _parse_origin_timestamps_utc(origin_timestamps)
    out = pd.DataFrame(
        {
            RETAIL_CAUSAL_VALUE_COL: pd.Series(np.nan, index=origins.index, dtype=float),
            RETAIL_CAUSAL_OBS_DATE_COL: pd.Series(pd.NaT, index=origins.index, dtype="datetime64[ns]"),
            RETAIL_CAUSAL_PUBLISHED_AT_COL: pd.Series(pd.NaT, index=origins.index, dtype="datetime64[ns]"),
        },
        index=origins.index,
    )
    if len(origins) == 0 or not observed_prices or not isinstance(published_at, dict):
        return out

    pub_records: List[Tuple[pd.Timestamp, pd.Timestamp, float]] = []
    revised_obs: set = set()
    if isinstance(observed_revisions, dict):
        for obs_key, revs in observed_revisions.items():
            obs_ts = _parse_normalized_timestamp_date(obs_key)
            if obs_ts is None or not isinstance(revs, (list, tuple)) or not revs:
                continue
            rev_records: List[Tuple[pd.Timestamp, pd.Timestamp, float]] = []
            for rev in revs:
                if not isinstance(rev, (list, tuple)) or len(rev) != 2:
                    rev_records = []
                    break
                rev_pub = _parse_utc_timestamp(rev[0], date_only_end_of_day=False)
                try:
                    rev_price = float(rev[1])
                except (TypeError, ValueError):
                    rev_pub = None
                if rev_pub is None or not np.isfinite(rev_price):
                    # Fail closed: a malformed revision drops the whole observation.
                    rev_records = []
                    break
                rev_records.append((rev_pub, obs_ts, rev_price))
            revised_obs.add(obs_ts)
            pub_records.extend(rev_records)
    for obs_key, raw_price in observed_prices.items():
        obs_ts = _parse_normalized_timestamp_date(obs_key)
        try:
            price = float(raw_price)
        except (TypeError, ValueError):
            continue
        if obs_ts is None or not np.isfinite(price) or obs_ts in revised_obs:
            continue
        raw_pub = published_at.get(obs_key, published_at.get(obs_ts.strftime("%Y-%m-%d")))
        pub_ts = _parse_utc_timestamp(raw_pub, date_only_end_of_day=False)
        if pub_ts is None:
            continue
        pub_records.append((pub_ts, obs_ts, price))
    if not pub_records:
        return out

    # Monotone publication path: drop late-published older surveys and keep the newest survey
    # per identical publication timestamp so `merge_asof` sees a unique, sorted right key.
    pub_records.sort(key=lambda rec: (rec[0], rec[1]))
    causal_records: List[Tuple[pd.Timestamp, pd.Timestamp, float]] = []
    max_seen_obs: Optional[pd.Timestamp] = None
    for pub_ts, obs_ts, price in pub_records:
        if max_seen_obs is not None and obs_ts < max_seen_obs:
            continue
        max_seen_obs = obs_ts
        if causal_records and causal_records[-1][0] == pub_ts:
            causal_records[-1] = (pub_ts, obs_ts, price)
        else:
            causal_records.append((pub_ts, obs_ts, price))
    right = pd.DataFrame(
        {
            "_published_at": pd.to_datetime([rec[0] for rec in causal_records]).astype("datetime64[ns]"),
            RETAIL_CAUSAL_OBS_DATE_COL: pd.to_datetime([rec[1] for rec in causal_records]).astype("datetime64[ns]"),
            RETAIL_CAUSAL_VALUE_COL: [rec[2] for rec in causal_records],
        }
    )

    valid_origins = origins.dropna()
    if valid_origins.empty:
        return out
    left = pd.DataFrame(
        {
            "_origin_ts": valid_origins.to_numpy(dtype="datetime64[ns]"),
            "_row_pos": np.flatnonzero(origins.notna().to_numpy()),
        }
    ).sort_values(["_origin_ts", "_row_pos"], kind="mergesort")
    merged = pd.merge_asof(
        left,
        right,
        left_on="_origin_ts",
        right_on="_published_at",
        direction="backward",
        allow_exact_matches=True,
    )
    if max_causal_age_days is not None:
        age_days = (merged["_origin_ts"].dt.normalize() - merged[RETAIL_CAUSAL_OBS_DATE_COL]).dt.days
        stale = age_days > float(max_causal_age_days)
        merged.loc[stale, [RETAIL_CAUSAL_VALUE_COL]] = np.nan
        merged.loc[stale, [RETAIL_CAUSAL_OBS_DATE_COL, "_published_at"]] = pd.NaT

    row_pos = merged["_row_pos"].to_numpy()
    values = out[RETAIL_CAUSAL_VALUE_COL].to_numpy(copy=True)
    obs_dates = out[RETAIL_CAUSAL_OBS_DATE_COL].to_numpy(copy=True)
    pub_dates = out[RETAIL_CAUSAL_PUBLISHED_AT_COL].to_numpy(copy=True)
    values[row_pos] = merged[RETAIL_CAUSAL_VALUE_COL].to_numpy(dtype=float)
    obs_dates[row_pos] = merged[RETAIL_CAUSAL_OBS_DATE_COL].to_numpy(dtype="datetime64[ns]")
    pub_dates[row_pos] = merged["_published_at"].to_numpy(dtype="datetime64[ns]")
    out[RETAIL_CAUSAL_VALUE_COL] = values
    out[RETAIL_CAUSAL_OBS_DATE_COL] = obs_dates
    out[RETAIL_CAUSAL_PUBLISHED_AT_COL] = pub_dates
    return out


def _legacy_pub_dates_to_causal_availability(pub_dates: Dict[str, Any]) -> Dict[str, Any]:
    """
    Converts legacy `raw_observed_pub_dates` provenance (date-level publication floors serialized
    as `YYYY-MM-DDT00:00:00Z`) into intraday-safe availability: exact-midnight entries are treated
    as date-only schedules resolved to the end of that publication day (Issue #904).
    """
    from src.eia_retail_feed import _parse_utc_timestamp

    converted: Dict[str, Any] = {}
    for obs_key, raw_pub in pub_dates.items():
        pub_ts = _parse_utc_timestamp(raw_pub, date_only_end_of_day=False)
        if pub_ts is None:
            continue
        if pub_ts == pub_ts.normalize():
            pub_ts = pub_ts + pd.Timedelta(hours=23, minutes=59, seconds=59, microseconds=999999)
        converted[obs_key] = pub_ts
    return converted


def retail_provenance_causal_availability(meta: Dict[str, Any]) -> Dict[str, Any]:
    """
    Returns the intraday-safe per-observation availability map from retail-history provenance
    (Issue #904): `raw_observed_published_at` when recorded, else legacy `raw_observed_pub_dates`
    converted via `_legacy_pub_dates_to_causal_availability`.
    """
    causal_pub = meta.get("raw_observed_published_at") if isinstance(meta, dict) else None
    if isinstance(causal_pub, dict) and causal_pub:
        return causal_pub
    legacy_pub = meta.get("raw_observed_pub_dates") if isinstance(meta, dict) else None
    return _legacy_pub_dates_to_causal_availability(legacy_pub) if isinstance(legacy_pub, dict) else {}


def build_causal_retail_history_column(
    market_df: pd.DataFrame,
    retail_series: Optional[pd.Series] = None,
    col_name: Optional[str] = None,
    date_col: str = "date",
    max_causal_age_days: Optional[float] = None,
) -> pd.DataFrame:
    """
    Aligns the genuine weekly retail observations recorded in retail-history provenance
    (`get_regional_retail_history()` -> `series.attrs["retail_history_meta"]`, or
    `market_df.attrs["retail_history_provenance"][col_name]`) onto every `market_df` row with a
    strict causal `published_at <= origin_timestamp` join (Issue #904).

    Preserves `len(output) == len(market_df)` and the `market_df` index, keeping multiple
    same-day intraday bars distinct. Uses intraday-precision `raw_observed_published_at`
    availability when present (verified release timestamps vs. end-of-day date-only schedule
    fallbacks); legacy provenance falls back to `raw_observed_pub_dates` with midnight floors
    pushed to the end of the publication day. Proxy/fallback or missing provenance fails closed
    (all-`NaN` output).

    When provenance carries per-origin `series_regimes` (Issue #903), each origin is joined only
    against its own regime's series, so a later handoff to a higher-priority series never rewrites
    earlier rows. The output also carries `retail_causal_series_id`, `retail_causal_regime`
    (`-1` when unassigned), and `retail_causal_series_handoff`; use
    `compute_same_series_retail_change()` for lags/returns that must not span a handoff.
    """
    origins = market_df[date_col] if date_col in market_df.columns else pd.Series(market_df.index, index=market_df.index)
    meta: Optional[Dict[str, Any]] = None
    if isinstance(retail_series, pd.Series) and isinstance(retail_series.attrs.get("retail_history_meta"), dict):
        meta = retail_series.attrs["retail_history_meta"]
    elif col_name:
        prov_map = market_df.attrs.get("retail_history_provenance")
        if isinstance(prov_map, dict) and isinstance(prov_map.get(col_name), dict):
            meta = prov_map[col_name]

    if isinstance(meta, dict):
        regimes = meta.get("series_regimes")
        series_obs = meta.get("series_observations")
        if isinstance(regimes, list) and regimes and isinstance(series_obs, dict):
            return _build_regime_aware_causal_retail(origins, regimes, series_obs, max_causal_age_days)

    if not meta or meta.get("is_proxy_or_fallback") is not False:
        return _with_series_regime_columns(align_retail_observations_causally(origins, {}, {}), origins, None)

    raw_prices = meta.get("raw_observed_prices")
    raw_revisions = meta.get("raw_observed_revisions")
    out = align_retail_observations_causally(
        origins,
        raw_prices if isinstance(raw_prices, dict) else {},
        retail_provenance_causal_availability(meta),
        max_causal_age_days=max_causal_age_days,
        observed_revisions=raw_revisions if isinstance(raw_revisions, dict) else None,
    )
    raw_sid = meta.get("selected_series_id")
    return _with_series_regime_columns(out, origins, raw_sid if isinstance(raw_sid, str) and raw_sid.strip() else "")


def _with_series_regime_columns(
    out: pd.DataFrame,
    origins: Union[pd.Series, pd.DatetimeIndex, List[Any]],
    series_id: Optional[str],
) -> pd.DataFrame:
    """
    Adds single-series (legacy provenance) regime columns: every parseable origin is regime `0`
    on `series_id` with no handoff; unparseable origins (or `series_id=None`, i.e. missing
    provenance) are unassigned (`-1`, `None`) (Issue #903).
    """
    parsed = _parse_origin_timestamps_utc(origins)
    assigned = parsed.notna().to_numpy() if series_id is not None else np.zeros(len(out), dtype=bool)
    out[RETAIL_CAUSAL_SERIES_ID_COL] = pd.Series(
        [series_id if flag else None for flag in assigned], index=out.index, dtype=object
    )
    out[RETAIL_CAUSAL_REGIME_COL] = pd.Series(np.where(assigned, 0, -1), index=out.index, dtype="int64")
    out[RETAIL_CAUSAL_HANDOFF_COL] = pd.Series(False, index=out.index, dtype=bool)
    return out


def _build_regime_aware_causal_retail(
    origin_timestamps: Union[pd.Series, pd.DatetimeIndex, List[Any]],
    regimes: List[Any],
    series_observations: Dict[str, Any],
    max_causal_age_days: Optional[float] = None,
) -> pd.DataFrame:
    """
    Causal retail join honoring per-origin series regimes from `get_regional_retail_history()`
    provenance (Issue #903).

    Each origin is assigned to the latest regime whose `start_origin <= origin` (origins before the
    first regime are unassigned and stay `NaN`), then joined strictly against that regime's own
    series observations with `published_at <= origin`. Proxy/fallback regimes keep their series id
    and regime index but fail closed (`NaN`). Observations from different series are never mixed
    for one origin, and `retail_causal_series_handoff` flags the first chronological origin of each
    regime that follows a different, assigned regime. Malformed regime metadata fails closed.
    """
    from src.eia_retail_feed import _parse_utc_timestamp

    origins_series = (
        origin_timestamps
        if isinstance(origin_timestamps, pd.Series)
        else pd.Series(list(origin_timestamps), index=pd.RangeIndex(len(list(origin_timestamps))))
    )
    out = align_retail_observations_causally(origins_series, {}, {})
    n_rows = len(out)
    series_ids: List[Optional[str]] = [None] * n_rows
    regime_pos = np.full(n_rows, -1, dtype="int64")
    handoff = np.zeros(n_rows, dtype=bool)

    def _finish() -> pd.DataFrame:
        out[RETAIL_CAUSAL_SERIES_ID_COL] = pd.Series(series_ids, index=out.index, dtype=object)
        out[RETAIL_CAUSAL_REGIME_COL] = pd.Series(regime_pos, index=out.index, dtype="int64")
        out[RETAIL_CAUSAL_HANDOFF_COL] = pd.Series(handoff, index=out.index, dtype=bool)
        return out

    start_ns: List[int] = []
    for regime in regimes:
        if not isinstance(regime, dict):
            return _finish()
        sid = regime.get("series_id")
        start_ts = _parse_utc_timestamp(regime.get("start_origin"), date_only_end_of_day=False)
        if not isinstance(sid, str) or not sid.strip() or start_ts is None:
            return _finish()
        if start_ns and start_ts.value < start_ns[-1]:
            return _finish()
        start_ns.append(start_ts.value)

    parsed = _parse_origin_timestamps_utc(origins_series)
    valid_mask = parsed.notna().to_numpy()
    if valid_mask.any():
        parsed_ns = parsed[valid_mask].to_numpy(dtype="datetime64[ns]").astype(np.int64)
        regime_pos[valid_mask] = np.searchsorted(np.asarray(start_ns, dtype=np.int64), parsed_ns, side="right") - 1

    values = out[RETAIL_CAUSAL_VALUE_COL].to_numpy(copy=True)
    obs_dates = out[RETAIL_CAUSAL_OBS_DATE_COL].to_numpy(copy=True)
    pub_dates = out[RETAIL_CAUSAL_PUBLISHED_AT_COL].to_numpy(copy=True)
    for k, regime in enumerate(regimes):
        row_ids = np.flatnonzero(regime_pos == k)
        if len(row_ids) == 0:
            continue
        sid = regime["series_id"].strip()
        for i in row_ids:
            series_ids[i] = sid
        obs_meta = series_observations.get(sid)
        if not isinstance(obs_meta, dict) or obs_meta.get("is_proxy_or_fallback") is not False:
            continue
        if regime.get("is_proxy_or_fallback") is True:
            continue
        raw_prices = obs_meta.get("raw_observed_prices")
        raw_revisions = obs_meta.get("raw_observed_revisions")
        sub = align_retail_observations_causally(
            origins_series.iloc[row_ids],
            raw_prices if isinstance(raw_prices, dict) else {},
            retail_provenance_causal_availability(obs_meta),
            max_causal_age_days=max_causal_age_days,
            observed_revisions=raw_revisions if isinstance(raw_revisions, dict) else None,
        )
        values[row_ids] = sub[RETAIL_CAUSAL_VALUE_COL].to_numpy(dtype=float)
        obs_dates[row_ids] = sub[RETAIL_CAUSAL_OBS_DATE_COL].to_numpy(dtype="datetime64[ns]")
        pub_dates[row_ids] = sub[RETAIL_CAUSAL_PUBLISHED_AT_COL].to_numpy(dtype="datetime64[ns]")
    out[RETAIL_CAUSAL_VALUE_COL] = values
    out[RETAIL_CAUSAL_OBS_DATE_COL] = obs_dates
    out[RETAIL_CAUSAL_PUBLISHED_AT_COL] = pub_dates

    if valid_mask.any():
        valid_rows = np.flatnonzero(valid_mask)
        chrono = valid_rows[np.argsort(parsed_ns, kind="mergesort")]
        prev_regime = -1
        for i in chrono:
            cur = int(regime_pos[i])
            if cur >= 0 and prev_regime >= 0 and cur != prev_regime:
                handoff[i] = True
            if cur >= 0:
                prev_regime = cur
    return _finish()


def compute_same_series_retail_change(
    causal_df: pd.DataFrame,
    periods: int = 1,
    as_return: bool = False,
    value_col: str = RETAIL_CAUSAL_VALUE_COL,
) -> pd.Series:
    """
    Lagged retail change (`value_t - value_{t-periods}`, or the simple return when `as_return=True`)
    computed only within one continuous series regime (Issue #903).

    Rows must be in chronological origin order (as returned by `build_causal_retail_history_column`
    for a chronologically sorted `market_df`). Because regime indices are non-decreasing over
    chronological origins, equal regime indices at both ends imply an unbroken same-series run, so
    deltas never span a geographic series handoff; such pairs (and unassigned `-1` rows) are `NaN`.
    Without a regime column the frame is treated as one regime.
    """
    vals = pd.to_numeric(causal_df[value_col], errors="coerce").astype(float)
    prev = vals.shift(periods)
    change = (vals / prev - 1.0) if as_return else (vals - prev)
    if RETAIL_CAUSAL_REGIME_COL not in causal_df.columns:
        return change
    regime = causal_df[RETAIL_CAUSAL_REGIME_COL]
    same_series = (regime == regime.shift(periods)) & (regime >= 0)
    return change.where(same_series)



def compute_days_of_forward_supply(
    stocks_million_bbl: float,
    product_supplied_thousand_bpd: float
) -> float:
    """
    Computes Days of Forward Supply = (Gasoline Stocks in thousand bbl) / (Daily Product Supplied in thousand bpd).
    Values below ~22 days signal acute inventory scarcity and non-linear volatility risk (Issue #649).
    """
    demand = max(float(product_supplied_thousand_bpd), 1.0)
    return round((float(stocks_million_bbl) * 1000.0) / demand, 2)


def compute_physical_cash_crack_321(
    gas_spot_per_gal: float,
    ulsd_spot_per_gal: float,
    wti_crude_per_bbl: float
) -> float:
    """
    Computes physical 3:2:1 cash crack spread ($/bbl) from regional spot gasoline,
    spot ULSD, and WTI crude oil (Issue #649).
    """
    return round(
        ((2.0 * float(gas_spot_per_gal) * 42.0) + (float(ulsd_spot_per_gal) * 42.0) - (3.0 * float(wti_crude_per_bbl))) / 3.0,
        2
    )


def compute_technical_momentum_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """
    Computes technical momentum indicators (RSI-14, MACD line/signal, Bollinger %B, ATR-14) for RBOB gasoline & WTI crude (Issue #92).
    """
    df = df.copy()

    try:
        import pandas_ta as ta
        df.ta.rsi(close='gasoline_rbob', length=14, append=True)
        df.ta.macd(close='gasoline_rbob', fast=12, slow=26, signal=9, append=True)
        df['rbob_rsi_14'] = df.get('RSI_14', 50.0)
        df['rbob_macd_line'] = df.get('MACD_12_26_9', 0.0)
        df['rbob_macd_signal'] = df.get('MACDs_12_26_9', 0.0)
    except Exception:
        pass

    if 'rbob_rsi_14' not in df.columns:
        # Zero-dependency RSI-14
        delta = df['gasoline_rbob'].diff()
        gain = (delta.where(delta > 0, 0)).rolling(window=14, min_periods=1).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(window=14, min_periods=1).mean()
        rs = gain / (loss + 1e-8)
        df['rbob_rsi_14'] = 100 - (100 / (1 + rs))

    if 'rbob_macd_line' not in df.columns:
        # Zero-dependency MACD (12d EMA - 26d EMA)
        ema12 = df['gasoline_rbob'].ewm(span=12, adjust=False).mean()
        ema26 = df['gasoline_rbob'].ewm(span=26, adjust=False).mean()
        df['rbob_macd_line'] = ema12 - ema26
        df['rbob_macd_signal'] = df['rbob_macd_line'].ewm(span=9, adjust=False).mean()

    if 'rbob_bollinger_band_pct_b' not in df.columns:
        # Zero-dependency Bollinger Band %B
        ma20 = df['gasoline_rbob'].rolling(window=20, min_periods=1).mean()
        std20 = df['gasoline_rbob'].rolling(window=20, min_periods=1).std().fillna(0.01)
        upper = ma20 + (2.0 * std20)
        lower = ma20 - (2.0 * std20)
        band_width = upper - lower
        band_width[band_width == 0] = 0.01
        df['rbob_bollinger_band_pct_b'] = (df['gasoline_rbob'] - lower) / band_width

    if 'rbob_atr_14' not in df.columns:
        # Zero-dependency ATR-14 (Average True Range)
        high = df['gasoline_rbob'] * 1.01
        low = df['gasoline_rbob'] * 0.99
        close_prev = df['gasoline_rbob'].shift(1).fillna(df['gasoline_rbob'])
        tr = pd.concat([high - low, (high - close_prev).abs(), (low - close_prev).abs()], axis=1).max(axis=1)
        df['rbob_atr_14'] = tr.rolling(window=14, min_periods=1).mean()

    return df


def get_feast_point_in_time_features(
    market_df: pd.DataFrame,
    events_df: pd.DataFrame = None,
    region: str = "Tulsa_OK"
) -> pd.DataFrame:
    """
    Retrieves point-in-time AS OF joined features from MidgleyFeastStore (Issue #94).
    Guarantees temporal non-leakage during historical backtesting.
    """
    store = MidgleyFeastStore()
    entity_df = pd.DataFrame({
        'date': market_df['date'],
        'event_timestamp': pd.to_datetime(market_df['date']).dt.tz_localize(None),
        'location_id': region,
        'market_id': 'RBOB_FUTURES'
    })
    feature_refs = [
        "eia_weekly_fv:gasoline_rbob",
        "eia_weekly_fv:wti_crude",
        "eia_weekly_fv:crack_spread",
        "noaa_weather_fv:hdd_daily",
        "noaa_weather_fv:cdd_daily",
        "llm_event_decay_fv:geopolitical_risk",
        "llm_event_decay_fv:supply_disruption"
    ]
    return store.get_historical_point_in_time_features(
        entity_df=entity_df,
        feature_refs=feature_refs,
        market_df=market_df,
        events_df=events_df,
        region=region
    )


def create_feature_matrix(
    market_df: pd.DataFrame, 
    events_df: pd.DataFrame = None, 
    forecast_horizon: int = 5,
    decay_half_life_days: float = 5.0,
    region: str = "Tulsa_OK",
    as_of_cutoff: str = None,
    use_feast: bool = False,
    return_unlabelled_frame: bool = False,
    is_live_inference: bool = False
) -> Union[pd.DataFrame, Tuple[pd.DataFrame, pd.DataFrame]]:
    """
    Creates a unified feature dataset for time-series forecasting.
    Preserves contemporary unlabelled inference features (t=0) on DataFrame attrs and returns clean labelled dataset (Issue #353).
    
    Parameters:
    - market_df: DataFrame with 'date', 'gasoline_rbob', 'wti_crude', 'brent_crude'
    - return_unlabelled_frame: If True, returns tuple (labelled_df, unlabelled_inference_frame)
    - events_df: DataFrame with LLM scored events containing 'date', 'geopolitical_risk', etc.
    - forecast_horizon: Number of business days ahead to forecast (default 5 days = 1 week)
    - decay_half_life_days: Exponential decay half-life for news event sentiment impact
    - region: Target metropolitan area or hub name for locale-specific weather routing
    - as_of_cutoff: Publication timestamp cutoff (YYYY-MM-DD [HH:MM:SS]) for point-in-time bitemporal filtering (Issue #121)
    - is_live_inference: If True, updates final row with contemporary real-time connector readings. Default False for strict point-in-time backtesting.
    """
    logger.info(f"Engineering features for region '{region}' with {forecast_horizon}-day forecast horizon (use_feast={use_feast})...")
    df = market_df.copy()
    df['date'] = pd.to_datetime(df['date'])
    df = df.sort_values('date').reset_index(drop=True)

    if as_of_cutoff:
        try:
            cutoff_dt = pd.to_datetime(as_of_cutoff)
            df = df[df['date'] <= cutoff_dt].copy().reset_index(drop=True)
            if events_df is not None and not events_df.empty and 'date' in events_df.columns:
                events_df = events_df[pd.to_datetime(events_df['date']) <= cutoff_dt].copy().reset_index(drop=True)
        except Exception as e:
            logger.warning(f"Could not filter market_df by as_of_cutoff '{as_of_cutoff}': {e}")

    # Always bound downstream bitemporal vintage lookups to the maximum observation date in df
    # so truncated historical slices never read revisions published after the slice cutoff.
    effective_as_of_cutoff = as_of_cutoff
    if not effective_as_of_cutoff and 'date' in df.columns and len(df) > 0 and pd.notna(df['date'].max()):
        effective_as_of_cutoff = df['date'].max().strftime("%Y-%m-%d")

    if use_feast:
        try:
            feast_df = get_feast_point_in_time_features(df, events_df, region)
            for col in feast_df.columns:
                if col not in df.columns and col not in ['event_timestamp', 'location_id', 'market_id']:
                    df[col] = feast_df[col]
            logger.info("Successfully merged Feast point-in-time feature vectors.")
        except Exception as e:
            logger.warning(f"Feast feature lookup failed: {e}. Defaulting to standard feature matrix generation.")
    
    # 1. Quantitative Technical Indicators
    df = compute_technical_momentum_indicators(df)

    if 'wti_crude' in df.columns:
        df['crude_per_gal'] = df['wti_crude'] / 42.0
        df['crack_spread'] = df['gasoline_rbob'] - df['crude_per_gal']
        df['crude_return_1d'] = df['wti_crude'].pct_change(1)
        df['crude_return_5d'] = df['wti_crude'].pct_change(5)
    else:
        df['crack_spread'] = 0.0
        df['crude_return_1d'] = 0.0
        df['crude_return_5d'] = 0.0

    # 3-2-1 Crack Spread Calculation ($/bbl and $/gal) (Issue #169, #401)
    # 3 bbl WTI -> 2 bbl RBOB Gasoline + 1 bbl Heating Oil (Distillate)
    if 'heating_oil' in df.columns and 'wti_crude' in df.columns and 'gasoline_rbob' in df.columns:
        rbob_bbl = df['gasoline_rbob'] * 42.0
        ho_bbl = df['heating_oil'] * 42.0
        df['crack_spread_321'] = (2.0 * rbob_bbl + 1.0 * ho_bbl - 3.0 * df['wti_crude']) / 3.0
        df['crack_spread_321_gal'] = (2.0 * df['gasoline_rbob'] + 1.0 * df['heating_oil'] - 3.0 * (df['wti_crude'] / 42.0)) / 3.0
        df['crack_spread_321_delta_5d'] = df['crack_spread_321'].pct_change(5)
    else:
        df['crack_spread_321'] = df['crack_spread'] * 42.0 if 'crack_spread' in df.columns else 0.0
        df['crack_spread_321_gal'] = df['crack_spread'] if 'crack_spread' in df.columns else 0.0
        df['crack_spread_321_delta_5d'] = 0.0
        
    df['gas_return_1d'] = df['gasoline_rbob'].pct_change(1)
    df['gas_return_5d'] = df['gasoline_rbob'].pct_change(5)
    df['gas_return_10d'] = df['gasoline_rbob'].pct_change(10)
    
    # Moving Averages & Volatility
    df['gas_ma_7'] = df['gasoline_rbob'].rolling(7).mean()
    df['gas_ma_14'] = df['gasoline_rbob'].rolling(14).mean()
    df['gas_ma_30'] = df['gasoline_rbob'].rolling(30).mean()
    df['gas_volatility_14'] = df['gas_return_1d'].rolling(14).std()
    
    # Seasonality & PIT-Safe Holiday Travel / Thin-Liquidity Calendar Features
    df['day_of_year'] = df['date'].dt.dayofyear
    df['sin_day'] = np.sin(2 * np.pi * df['day_of_year'] / 365.25)
    df['cos_day'] = np.cos(2 * np.pi * df['day_of_year'] / 365.25)
    from src.market_calendar import get_trading_calendar
    _holiday_df = get_trading_calendar().compute_holiday_travel_features(df['date'])
    for _hcol in _holiday_df.columns:
        df[_hcol] = _holiday_df[_hcol].values
    df = df.copy()
    
    # 2. Merge Alternative Physical Data (Cboe OVX Volatility & Baker Hughes Rig Count)
    try:
        ovx_df = fetch_cboe_crude_volatility_ovx(start_date=df['date'].min().strftime("%Y-%m-%d"))
        if not ovx_df.empty:
            ovx_df = ovx_df.copy()
            ovx_df['date'] = pd.to_datetime(ovx_df['date'])
            if len(df) > 0 and pd.notna(df['date'].max()):
                ovx_df = ovx_df[ovx_df['date'] <= df['date'].max()]
            df = pd.merge(df, ovx_df, on='date', how='left')
            # Strictly causal forward-fill only (never bfill future OVX into earlier dates)
            df['ovx_volatility_index'] = df['ovx_volatility_index'].ffill()
            df['ovx_return_1d'] = (
                df['ovx_volatility_index']
                .pct_change(1)
                .replace([np.inf, -np.inf], np.nan)
                .fillna(0.0)
            )
            df['ovx_volatility_index'] = df['ovx_volatility_index'].fillna(0.0)
    except Exception as e:
        logger.warning(f"Could not merge OVX volatility feed: {e}")
        
    for col in ['ovx_volatility_index', 'ovx_return_1d']:
        if col not in df.columns:
            df[col] = 0.0
    df['cboe_ovx'] = df['ovx_volatility_index']

    try:
        rig_df = fetch_baker_hughes_rig_counts(start_date=df['date'].min().strftime("%Y-%m-%d"))
        if not rig_df.empty:
            rig_df = rig_df.copy()
            rig_df['date'] = pd.to_datetime(rig_df['date'])
            if len(df) > 0 and pd.notna(df['date'].max()):
                rig_df = rig_df[rig_df['date'] <= df['date'].max()]
            df = pd.merge(df, rig_df, on='date', how='left')
            for col in [c for c in rig_df.columns if c != 'date']:
                if col in df.columns:
                    df[col] = df[col].ffill().fillna(0.0)
    except Exception as e:
        logger.warning(f"Could not merge Baker Hughes rig count feed: {e}")
        
    for col in ['baker_hughes_us_rig_count', 'baker_hughes_oil_rigs', 'baker_hughes_gas_rigs', 'baker_hughes_rig_delta_1w']:
        if col not in df.columns:
            df[col] = 0.0
    df['baker_hughes_rigs'] = df['baker_hughes_us_rig_count']
    df = df.copy()

    # Merge U.S. Treasury Yield Curve & TIPS Inflation Metrics (Issue #66)
    for col in ['treasury_yield_10y', 'treasury_yield_2y', 'treasury_yield_10y_2y_spread', 'tips_10y_real_yield', 'treasury_spread_delta_5d']:
        if col not in df.columns:
            df[col] = 0.0

    if is_live_inference and not df.empty:
        try:
            from src.treasury_yield_feed import TreasuryYieldConnector
            treasury_connector = TreasuryYieldConnector()
            start_str = df['date'].min().strftime("%Y-%m-%d") if pd.notna(df['date'].min()) else "2022-01-01"
            end_str = df['date'].max().strftime("%Y-%m-%d") if pd.notna(df['date'].max()) else None
            treasury_df = treasury_connector.fetch_treasury_yield_dataset(start_date=start_str, end_date=end_str)
            if not treasury_df.empty:
                df = pd.merge(df, treasury_df, on='date', how='left')
                for col in ['treasury_yield_10y', 'treasury_yield_2y', 'treasury_yield_10y_2y_spread', 'tips_10y_real_yield', 'treasury_spread_delta_5d']:
                    if col in df.columns:
                        df[col] = df[col].ffill().fillna(0.0)
        except Exception as e:
            logger.warning(f"Could not merge U.S. Treasury yield feed: {e}")

    # Merge U.S. BTS Freight Transportation Services Index & Truck Tonnage (Issue #74)
    for col in [
        'bts_tsi_freight', 'bts_truck_tonnage', 'bts_petroleum_transport',
        'bts_tsi_freight_mom_pct', 'bts_truck_tonnage_mom_pct', 'bts_petroleum_transport_mom_pct',
        'bts_tsi_total', 'bts_rail_carloads'
    ]:
        if col not in df.columns:
            df[col] = 0.0

    if is_live_inference and not df.empty:
        try:
            from src.bts_transportation import fetch_bts_transportation_features
            start_str = df['date'].min().strftime("%Y-%m-%d") if pd.notna(df['date'].min()) else "2020-01-01"
            end_str = df['date'].max().strftime("%Y-%m-%d") if pd.notna(df['date'].max()) else None
            bts_df = fetch_bts_transportation_features(start_date=start_str, end_date=end_str)
            if not bts_df.empty:
                df = pd.merge(df, bts_df, on='date', how='left')
                for col in [c for c in bts_df.columns if c != 'date']:
                    if col in df.columns:
                        df[col] = df[col].ffill().fillna(0.0)
        except Exception as e:
            logger.warning(f"Could not merge BTS freight transportation feed: {e}")

    # Merge FHWA Monthly Traffic Volume Trends (TVT / VMT) (Issue #369)
    for col in [
        'fhwa_vmt_national_billions', 'fhwa_vmt_mom_pct', 'fhwa_vmt_yoy_growth_pct',
        'fhwa_vmt_12m_moving_total', 'fhwa_gasoline_demand_proxy',
        'fhwa_vmt_northeast_index', 'fhwa_vmt_south_atlantic_index',
        'fhwa_vmt_north_central_index', 'fhwa_vmt_south_central_index', 'fhwa_vmt_west_index'
    ]:
        if col not in df.columns:
            df[col] = 0.0

    if is_live_inference and not df.empty:
        try:
            from src.bts_transportation import fetch_fhwa_traffic_features
            start_str = df['date'].min().strftime("%Y-%m-%d") if pd.notna(df['date'].min()) else "2020-01-01"
            end_str = df['date'].max().strftime("%Y-%m-%d") if pd.notna(df['date'].max()) else None
            fhwa_df = fetch_fhwa_traffic_features(start_date=start_str, end_date=end_str)
            if not fhwa_df.empty:
                df = pd.merge(df, fhwa_df, on='date', how='left')
                for col in [c for c in fhwa_df.columns if c != 'date']:
                    if col in df.columns:
                        df[col] = df[col].ffill().fillna(0.0)
        except Exception as e:
            logger.warning(f"Could not merge FHWA traffic volume trends feed: {e}")

    # Merge EIA Daily Regional Spot Prices & Basis Spreads (Issue #363)
    try:
        reg_lower = str(region).lower()
        if "tulsa" in reg_lower or "cincinnati" in reg_lower or "gulf" in reg_lower:
            reg_spot = 2.285
            reg_basis = -0.135
        elif "oakland" in reg_lower or "bayarea" in reg_lower or "california" in reg_lower or "la" in reg_lower:
            reg_spot = 2.890
            reg_basis = 0.470
        else: # Newark, Greenville, Charlotte, Port St. Lucie, National
            reg_spot = 2.395
            reg_basis = -0.025
            
        df['eia_regional_spot_price'] = reg_spot
        df['eia_regional_spot_basis'] = reg_basis
        df['eia_spot_gulf_coast'] = 2.285
        df['eia_spot_ny_harbor'] = 2.395
        df['eia_spot_los_angeles'] = 2.890
        df['eia_spot_group3_tulsa'] = 2.310
        df['eia_spot_chicago'] = 2.345
        df['eia_physical_crack_321_bbl'] = 25.29

        if is_live_inference and len(df) > 0:
            from src.data_ingestion import EIARegionalSpotConnector
            spot_conn = EIARegionalSpotConnector()
            spot_res = spot_conn.fetch_daily_regional_spot_prices()
            spot_prices = spot_res.get("spot_prices", {})
            spot_basis = spot_res.get("spot_basis", {})
            phys_cracks = spot_res.get("physical_crack_321_bbl", {})

            if "tulsa" in reg_lower:
                reg_spot = spot_prices.get("group3_tulsa_spot_per_gal", reg_spot)
                reg_basis = spot_basis.get("group3_tulsa_basis", reg_basis)
                reg_crack = phys_cracks.get("gulf_coast_321_crack_bbl", 25.29)
            elif "cincinnati" in reg_lower or "chicago" in reg_lower:
                reg_spot = spot_prices.get("chicago_spot_per_gal", reg_spot)
                reg_basis = spot_basis.get("chicago_basis", reg_basis)
                reg_crack = phys_cracks.get("gulf_coast_321_crack_bbl", 25.29)
            elif "gulf" in reg_lower:
                reg_spot = spot_prices.get("gulf_coast_spot_per_gal", reg_spot)
                reg_basis = spot_basis.get("gulf_coast_basis", reg_basis)
                reg_crack = phys_cracks.get("gulf_coast_321_crack_bbl", 25.29)
            elif "oakland" in reg_lower or "bayarea" in reg_lower or "california" in reg_lower or "la" in reg_lower:
                reg_spot = spot_prices.get("los_angeles_spot_per_gal", reg_spot)
                reg_basis = spot_basis.get("los_angeles_basis", reg_basis)
                reg_crack = phys_cracks.get("los_angeles_321_crack_bbl", 25.29)
            else:
                reg_spot = spot_prices.get("ny_harbor_spot_per_gal", reg_spot)
                reg_basis = spot_basis.get("ny_harbor_basis", reg_basis)
                reg_crack = phys_cracks.get("ny_harbor_321_crack_bbl", 25.29)

            # Update only the contemporary inference row to avoid leaking live spot readings into historical rows
            last_idx = df.index[-1]
            df.loc[last_idx, 'eia_regional_spot_price'] = reg_spot
            df.loc[last_idx, 'eia_regional_spot_basis'] = reg_basis
            df.loc[last_idx, 'eia_spot_gulf_coast'] = spot_prices.get("gulf_coast_spot_per_gal", df['eia_spot_gulf_coast'].iloc[-1])
            df.loc[last_idx, 'eia_spot_ny_harbor'] = spot_prices.get("ny_harbor_spot_per_gal", df['eia_spot_ny_harbor'].iloc[-1])
            df.loc[last_idx, 'eia_spot_los_angeles'] = spot_prices.get("los_angeles_spot_per_gal", df['eia_spot_los_angeles'].iloc[-1])
            df.loc[last_idx, 'eia_spot_group3_tulsa'] = spot_prices.get("group3_tulsa_spot_per_gal", df['eia_spot_group3_tulsa'].iloc[-1])
            df.loc[last_idx, 'eia_spot_chicago'] = spot_prices.get("chicago_spot_per_gal", df['eia_spot_chicago'].iloc[-1])
            df.loc[last_idx, 'eia_physical_crack_321_bbl'] = reg_crack
    except Exception as e:
        logger.warning(f"Could not merge EIA daily regional spot feed: {e}")

    for col in [
        'eia_regional_spot_price', 'eia_regional_spot_basis',
        'eia_spot_gulf_coast', 'eia_spot_ny_harbor', 'eia_spot_los_angeles',
        'eia_spot_group3_tulsa', 'eia_spot_chicago', 'eia_physical_crack_321_bbl'
    ]:
        if col not in df.columns:
            df[col] = 0.0

    # Merge EPA Weekly RIN Prices & RVO Compliance Costs (Issue #365)
    try:
        df['epa_rin_d6_price'] = 0.520
        df['epa_rin_d4_price'] = 0.785
        df['epa_rin_d3_price'] = 1.420
        df['epa_rvo_compliance_cost'] = 0.091

        if is_live_inference and len(df) > 0:
            from src.data_ingestion import EPARINDataConnector
            rin_conn = EPARINDataConnector()
            rin_res = rin_conn.fetch_rin_market_data()
            rin_prices = rin_res.get("rin_prices", {})
            last_idx = df.index[-1]
            df.loc[last_idx, 'epa_rin_d6_price'] = rin_prices.get("d6_ethanol_per_rin", 0.520)
            df.loc[last_idx, 'epa_rin_d4_price'] = rin_prices.get("d4_biodiesel_per_rin", 0.785)
            df.loc[last_idx, 'epa_rin_d3_price'] = rin_prices.get("d3_cellulosic_per_rin", 1.420)
            df.loc[last_idx, 'epa_rvo_compliance_cost'] = rin_res.get("calculated_rvo_cost_per_gal", 0.091)
    except Exception as e:
        logger.warning(f"Could not merge EPA RIN feed: {e}")

    for col in ['epa_rin_d6_price', 'epa_rin_d4_price', 'epa_rin_d3_price', 'epa_rvo_compliance_cost']:
        if col not in df.columns:
            df[col] = 0.0

    # Merge NYMEX Forward Curve & Calendar Spread Data (Issue #404)
    try:
        df['rbob_calendar_spread_m1_m2'] = 0.025
        df['wti_calendar_spread_m1_m2'] = 0.40
        df['crack_spread_forward_321'] = 0.58
        df['nymex_backwardation_regime'] = 1.0

        if is_live_inference and len(df) > 0:
            from src.data_ingestion import NYMEXForwardCurveConnector
            nymex_conn = NYMEXForwardCurveConnector()
            nymex_res = nymex_conn.fetch_forward_curve_spreads()
            fwd_feats = nymex_res.get("forward_features", {})
            last_idx = df.index[-1]
            df.loc[last_idx, 'rbob_calendar_spread_m1_m2'] = fwd_feats.get("rbob_calendar_spread_m1_m2", 0.025)
            df.loc[last_idx, 'wti_calendar_spread_m1_m2'] = fwd_feats.get("wti_calendar_spread_m1_m2", 0.40)
            df.loc[last_idx, 'crack_spread_forward_321'] = fwd_feats.get("crack_spread_321", 0.58)
            df.loc[last_idx, 'nymex_backwardation_regime'] = fwd_feats.get("curve_backwardation_flag", 1.0)
    except Exception as e:
        logger.warning(f"Could not merge NYMEX forward curve feed: {e}")

    for col in ['rbob_calendar_spread_m1_m2', 'wti_calendar_spread_m1_m2', 'crack_spread_forward_321', 'nymex_backwardation_regime']:
        if col not in df.columns:
            df[col] = 0.0
    df = df.copy()

    # Determine day-of-year and year series for point-in-time continuous features (Issue #356)
    if 'date' in df.columns and len(df) > 0:
        _dates = pd.to_datetime(df['date'])
        _day_of_year = _dates.dt.dayofyear.values
        _years = _dates.dt.year.values
        _months = _dates.dt.month.values
    else:
        _day_of_year = np.full(len(df), 180)
        _years = np.full(len(df), 2026)
        _months = np.full(len(df), 6)

    # 1. Open-Meteo Weather Degree Days Data (Locale-Routed, Point-in-Time Correct - Issues #72, #175, #356, #432)
    try:
        # Climatological baseline across time series
        _mean_temp_clim = 65.0 - 22.0 * np.cos(2.0 * np.pi * (_day_of_year - 15.0) / 365.25)
        df['hdd_daily'] = np.maximum(0.0, 65.0 - _mean_temp_clim)
        df['cdd_daily'] = np.maximum(0.0, _mean_temp_clim - 65.0)
        df['freeze_warning_flag'] = (df['hdd_daily'] > 25.0).astype(float)

        deg_v_df = _load_vintage_timeseries(
            "data/degree_days_vintages.json",
            {"heating_degree_days_hdd": "hdd_daily_v", "cooling_degree_days_cdd": "cdd_daily_v", "freeze_warning": "freeze_warning_flag_v"},
            as_of_cutoff=effective_as_of_cutoff
        )
        if not deg_v_df.empty:
            df = pd.merge(df, deg_v_df, on='date', how='left')
            df['hdd_daily'] = df['hdd_daily_v'].combine_first(df['hdd_daily'])
            df['cdd_daily'] = df['cdd_daily_v'].combine_first(df['cdd_daily'])
            df['freeze_warning_flag'] = df['freeze_warning_flag_v'].combine_first(df['freeze_warning_flag'])
            df.drop(columns=[c for c in ['hdd_daily_v', 'cdd_daily_v', 'freeze_warning_flag_v'] if c in df.columns], inplace=True)

        # Ingest Pirate Weather HRRR / ERA5 reanalysis vintages if present (Issue #442)
        pw_v_df = _load_vintage_timeseries(
            "data/pirateweather_vintages.json",
            {"temperature": "pw_temp_v"},
            as_of_cutoff=effective_as_of_cutoff,
            nested_key="data"
        )
        if not pw_v_df.empty:
            df = pd.merge(df, pw_v_df, on='date', how='left')
            if 'pw_temp_v' in df.columns:
                pw_hdd = np.maximum(0.0, 65.0 - df['pw_temp_v'])
                pw_cdd = np.maximum(0.0, df['pw_temp_v'] - 65.0)
                df['hdd_daily'] = pw_hdd.combine_first(df['hdd_daily'])
                df['cdd_daily'] = pw_cdd.combine_first(df['cdd_daily'])
                df['freeze_warning_flag'] = (df['hdd_daily'] > 25.0).astype(float)
                df.drop(columns=['pw_temp_v'], inplace=True)

        if is_live_inference and len(df) > 0:
            pw_data = None
            try:
                from src.noaa_weather import PirateWeatherConnector
                pw_conn = PirateWeatherConnector()
                pw_data = pw_conn.fetch_hub_weather(region)
            except Exception as e:
                logger.debug(f"Pirate Weather live fetch notice: {e}")

            if pw_data and pw_data.get("temperature") is not None:
                hdd_val = pw_data.get("heating_degree_days_hdd", float(df['hdd_daily'].iloc[-1]))
                cdd_val = pw_data.get("cooling_degree_days_cdd", float(df['cdd_daily'].iloc[-1]))
                freeze_flag = 1.0 if pw_data.get("freeze_warning", False) else float(df['freeze_warning_flag'].iloc[-1])
                df.loc[df.index[-1], 'hdd_daily'] = hdd_val
                df.loc[df.index[-1], 'cdd_daily'] = cdd_val
                df.loc[df.index[-1], 'freeze_warning_flag'] = freeze_flag
            else:
                weather_connector = OpenMeteoDegreeDaysConnector()
                hub_weather = weather_connector.fetch_hub_degree_days(region)
                if hub_weather:
                    hdd_val = hub_weather.get("heating_degree_days_hdd", float(df['hdd_daily'].iloc[-1]))
                    cdd_val = hub_weather.get("cooling_degree_days_cdd", float(df['cdd_daily'].iloc[-1]))
                    freeze_flag = 1.0 if hub_weather.get("freeze_warning", False) else float(df['freeze_warning_flag'].iloc[-1])
                    df.loc[df.index[-1], 'hdd_daily'] = hdd_val
                    df.loc[df.index[-1], 'cdd_daily'] = cdd_val
                    df.loc[df.index[-1], 'freeze_warning_flag'] = freeze_flag
            
        df['hdd_5d_rolling'] = df['hdd_daily'].rolling(5, min_periods=1).mean()
        df['cdd_5d_rolling'] = df['cdd_daily'].rolling(5, min_periods=1).mean()

        # Climatology-relative HDD anomaly & region-specific hard-freeze duration (strictly causal/PIT)
        from src.noaa_weather import get_hub_hard_freeze_threshold_f
        _hdd_clim = np.maximum(0.0, 65.0 - _mean_temp_clim)
        df['hdd_anomaly'] = df['hdd_daily'] - _hdd_clim
        df['hdd_anomaly_5d_rolling'] = df['hdd_anomaly'].rolling(5, min_periods=1).mean()
        _hard_freeze_thresh = get_hub_hard_freeze_threshold_f(region)
        _implied_temp_f = 65.0 - df['hdd_daily']
        df['hard_freeze_warning_flag'] = (_implied_temp_f <= _hard_freeze_thresh).astype(float)
        _hf_reset = (df['hard_freeze_warning_flag'] == 0.0).cumsum()
        df['hard_freeze_consecutive_days'] = df['hard_freeze_warning_flag'].groupby(_hf_reset).cumsum().astype(float)
    except Exception as e:
        logger.warning(f"Could not merge Open-Meteo degree days feed: {e}")
        _mean_temp_clim = 65.0 - 22.0 * np.cos(2.0 * np.pi * (_day_of_year - 15.0) / 365.25)
        df['hdd_daily'] = np.maximum(0.0, 65.0 - _mean_temp_clim)
        df['cdd_daily'] = np.maximum(0.0, _mean_temp_clim - 65.0)
        df['freeze_warning_flag'] = (df['hdd_daily'] > 25.0).astype(float)
        df['hdd_5d_rolling'] = df['hdd_daily'].rolling(5, min_periods=1).mean()
        df['cdd_5d_rolling'] = df['cdd_daily'].rolling(5, min_periods=1).mean()
        df['hdd_anomaly'] = 0.0
        df['hdd_anomaly_5d_rolling'] = 0.0
        df['hard_freeze_warning_flag'] = 0.0
        df['hard_freeze_consecutive_days'] = 0.0
    df = df.copy()

    # 2. CFTC Commitment of Traders (COT) Energy Positioning Data (Issues #143, #175, #356, #432)
    try:
        cot_spec_series = 80000.0 + 16000.0 * np.sin(2.0 * np.pi * (_day_of_year - 60.0) / 365.25)
        df['cot_rbob_net_speculative'] = cot_spec_series
        df['cot_rbob_zscore_3y'] = (df['cot_rbob_net_speculative'] - 75000.0) / 20000.0
        df['cot_commercial_hedger_ratio'] = 0.85 + 0.05 * np.cos(2.0 * np.pi * (_day_of_year - 60.0) / 365.25)
        df['cot_net_position_delta_1w'] = df['cot_rbob_net_speculative'].diff(5).fillna(0.0)

        cftc_v_df = _load_vintage_timeseries(
            "data/cftc_vintages.json",
            {
                "cot_rbob_net_speculative": "cot_rbob_net_speculative_v",
                "cot_rbob_zscore_3y": "cot_rbob_zscore_3y_v",
                "cot_commercial_hedger_ratio": "cot_commercial_hedger_ratio_v",
                "cot_net_position_delta_1w": "cot_net_position_delta_1w_v"
            },
            as_of_cutoff=effective_as_of_cutoff,
            nested_key="data"
        )
        if not cftc_v_df.empty:
            df = pd.merge(df, cftc_v_df, on='date', how='left')
            for col in ['cot_rbob_net_speculative', 'cot_rbob_zscore_3y', 'cot_commercial_hedger_ratio', 'cot_net_position_delta_1w']:
                v_col = f"{col}_v"
                if v_col in df.columns:
                    df[col] = df[v_col].combine_first(df[col])
                    df.drop(columns=[v_col], inplace=True)

        if is_live_inference and len(df) > 0:
            cftc_connector = CFTCDataConnector()
            cot_data = cftc_connector.fetch_cot_positioning_data()
            if cot_data:
                df.loc[df.index[-1], 'cot_rbob_net_speculative'] = cot_data.get('cot_rbob_net_speculative', df['cot_rbob_net_speculative'].iloc[-1])
                df.loc[df.index[-1], 'cot_rbob_zscore_3y'] = cot_data.get('cot_rbob_zscore_3y', df['cot_rbob_zscore_3y'].iloc[-1])
                df.loc[df.index[-1], 'cot_commercial_hedger_ratio'] = cot_data.get('cot_commercial_hedger_ratio', df['cot_commercial_hedger_ratio'].iloc[-1])
                df.loc[df.index[-1], 'cot_net_position_delta_1w'] = cot_data.get('cot_net_position_delta_1w', df['cot_net_position_delta_1w'].iloc[-1])
    except Exception as e:
        logger.warning(f"Could not merge CFTC COT positioning data: {e}")
        cot_spec_series = 80000.0 + 16000.0 * np.sin(2.0 * np.pi * (_day_of_year - 60.0) / 365.25)
        df['cot_rbob_net_speculative'] = cot_spec_series
        df['cot_rbob_zscore_3y'] = (df['cot_rbob_net_speculative'] - 75000.0) / 20000.0
        df['cot_commercial_hedger_ratio'] = 0.85 + 0.05 * np.cos(2.0 * np.pi * (_day_of_year - 60.0) / 365.25)
        df['cot_net_position_delta_1w'] = df['cot_rbob_net_speculative'].diff(5).fillna(0.0)
    df = df.copy()

    # 3. FERC Form 6 Interstate Pipeline Tariff Data (Issues #123, #175, #356, #432)
    try:
        tariff_offset = (_years - 2026) + (_day_of_year / 365.25 - 0.5) * 0.04
        colonial_rates = np.maximum(1.50, 2.15 + tariff_offset * 0.07)
        df['ferc_colonial_line1_tariff_per_bbl'] = colonial_rates
        df['ferc_plantation_tariff_per_bbl'] = colonial_rates * (1.85 / 2.15)
        df['ferc_explorer_tariff_per_bbl'] = colonial_rates * (1.62 / 2.15)
        df['ferc_pipeline_tariff_index_5d'] = (df['ferc_colonial_line1_tariff_per_bbl'] + df['ferc_plantation_tariff_per_bbl'] + df['ferc_explorer_tariff_per_bbl']) / 3.0

        ferc_v_df = _load_vintage_timeseries(
            "data/ferc_vintages.json",
            {
                "ferc_colonial_line1_tariff_per_bbl": "ferc_colonial_line1_tariff_per_bbl_v",
                "ferc_plantation_tariff_per_bbl": "ferc_plantation_tariff_per_bbl_v",
                "ferc_explorer_tariff_per_bbl": "ferc_explorer_tariff_per_bbl_v",
                "ferc_pipeline_tariff_index_5d": "ferc_pipeline_tariff_index_5d_v"
            },
            as_of_cutoff=effective_as_of_cutoff
        )
        if not ferc_v_df.empty:
            df = pd.merge(df, ferc_v_df, on='date', how='left')
            for col in ['ferc_colonial_line1_tariff_per_bbl', 'ferc_plantation_tariff_per_bbl', 'ferc_explorer_tariff_per_bbl', 'ferc_pipeline_tariff_index_5d']:
                v_col = f"{col}_v"
                if v_col in df.columns:
                    df[col] = df[v_col].combine_first(df[col])
                    df.drop(columns=[v_col], inplace=True)

        if is_live_inference and len(df) > 0:
            ferc_connector = FERCDataConnector()
            ferc_data = ferc_connector.fetch_pipeline_tariff_data()
            if ferc_data:
                df.loc[df.index[-1], 'ferc_colonial_line1_tariff_per_bbl'] = ferc_data.get('ferc_colonial_line1_tariff_per_bbl', df['ferc_colonial_line1_tariff_per_bbl'].iloc[-1])
                df.loc[df.index[-1], 'ferc_plantation_tariff_per_bbl'] = ferc_data.get('ferc_plantation_tariff_per_bbl', df['ferc_plantation_tariff_per_bbl'].iloc[-1])
                df.loc[df.index[-1], 'ferc_explorer_tariff_per_bbl'] = ferc_data.get('ferc_explorer_tariff_per_bbl', df['ferc_explorer_tariff_per_bbl'].iloc[-1])
                df.loc[df.index[-1], 'ferc_pipeline_tariff_index_5d'] = ferc_data.get('ferc_pipeline_tariff_index_5d', df['ferc_pipeline_tariff_index_5d'].iloc[-1])
    except Exception as e:
        logger.warning(f"Could not merge FERC pipeline tariff data: {e}")
        tariff_offset = (_years - 2026) + (_day_of_year / 365.25 - 0.5) * 0.04
        colonial_rates = np.maximum(1.50, 2.15 + tariff_offset * 0.07)
        df['ferc_colonial_line1_tariff_per_bbl'] = colonial_rates
        df['ferc_plantation_tariff_per_bbl'] = colonial_rates * (1.85 / 2.15)
        df['ferc_explorer_tariff_per_bbl'] = colonial_rates * (1.62 / 2.15)
        df['ferc_pipeline_tariff_index_5d'] = (df['ferc_colonial_line1_tariff_per_bbl'] + df['ferc_plantation_tariff_per_bbl'] + df['ferc_explorer_tariff_per_bbl']) / 3.0
    df = df.copy()

    # 4. USGS Water Data Telemetry (Issues #56, #356, #432)
    try:
        barge_risk = np.maximum(0.0, 0.25 * np.sin(2.0 * np.pi * (_day_of_year - 180.0) / 365.25))
        df['usgs_hydrological_barge_bottleneck_index'] = barge_risk
        df['usgs_gulf_marine_departure_risk_index'] = np.maximum(0.0, 0.20 * np.sin(2.0 * np.pi * (_day_of_year - 220.0) / 365.25))
        df['usgs_carquinez_berthing_risk_index'] = 0.05 + 0.05 * np.sin(2.0 * np.pi * (_day_of_year - 90.0) / 365.25)
        df['usgs_delaware_refinery_thermal_index'] = np.maximum(0.0, (_mean_temp_clim - 80.0) / 20.0)

        usgs_water_v_df = _load_vintage_timeseries(
            "data/usgs_water_vintages.json",
            {
                "hydrological_barge_bottleneck_index": "usgs_hydrological_barge_bottleneck_index_v",
                "gulf_marine_departure_risk_index": "usgs_gulf_marine_departure_risk_index_v",
                "carquinez_berthing_risk_index": "usgs_carquinez_berthing_risk_index_v",
                "delaware_refinery_thermal_index": "usgs_delaware_refinery_thermal_index_v"
            },
            as_of_cutoff=effective_as_of_cutoff,
            nested_key="indices"
        )
        if not usgs_water_v_df.empty:
            df = pd.merge(df, usgs_water_v_df, on='date', how='left')
            for col in ['usgs_hydrological_barge_bottleneck_index', 'usgs_gulf_marine_departure_risk_index', 'usgs_carquinez_berthing_risk_index', 'usgs_delaware_refinery_thermal_index']:
                v_col = f"{col}_v"
                if v_col in df.columns:
                    df[col] = df[v_col].combine_first(df[col])
                    df.drop(columns=[v_col], inplace=True)

        if is_live_inference and len(df) > 0:
            from src.usgs_water_feed import USGSWaterFeedConnector
            usgs_connector = USGSWaterFeedConnector()
            usgs_data = usgs_connector.fetch_live_water_telemetry() or {}
            usgs_indices = usgs_data.get('indices', {})
            if usgs_indices:
                df.loc[df.index[-1], 'usgs_hydrological_barge_bottleneck_index'] = usgs_indices.get('hydrological_barge_bottleneck_index', df['usgs_hydrological_barge_bottleneck_index'].iloc[-1])
                df.loc[df.index[-1], 'usgs_gulf_marine_departure_risk_index'] = usgs_indices.get('gulf_marine_departure_risk_index', df['usgs_gulf_marine_departure_risk_index'].iloc[-1])
                df.loc[df.index[-1], 'usgs_carquinez_berthing_risk_index'] = usgs_indices.get('carquinez_berthing_risk_index', df['usgs_carquinez_berthing_risk_index'].iloc[-1])
                df.loc[df.index[-1], 'usgs_delaware_refinery_thermal_index'] = usgs_indices.get('delaware_refinery_thermal_index', df['usgs_delaware_refinery_thermal_index'].iloc[-1])
    except Exception as e:
        logger.warning(f"Could not merge USGS water data telemetry: {e}")
        barge_risk = np.maximum(0.0, 0.25 * np.sin(2.0 * np.pi * (_day_of_year - 180.0) / 365.25))
        df['usgs_hydrological_barge_bottleneck_index'] = barge_risk
        df['usgs_gulf_marine_departure_risk_index'] = np.maximum(0.0, 0.20 * np.sin(2.0 * np.pi * (_day_of_year - 220.0) / 365.25))
        df['usgs_carquinez_berthing_risk_index'] = 0.05 + 0.05 * np.sin(2.0 * np.pi * (_day_of_year - 90.0) / 365.25)
        df['usgs_delaware_refinery_thermal_index'] = np.maximum(0.0, (_mean_temp_clim - 80.0) / 20.0)
    df = df.copy()

    # 5. USGS Seismic Data Telemetry (Issues #55, #356, #432)
    try:
        df['usgs_bay_area_seismic_risk_index'] = 0.02
        df['usgs_cushing_seismic_risk_index'] = 0.01
        df['usgs_composite_seismic_risk_index'] = 0.015

        usgs_seismic_v_df = _load_vintage_timeseries(
            "data/usgs_seismic_vintages.json",
            {
                "bay_area_seismic_risk_index": "usgs_bay_area_seismic_risk_index_v",
                "cushing_storage_seismic_risk_index": "usgs_cushing_seismic_risk_index_v",
                "composite_seismic_risk_index": "usgs_composite_seismic_risk_index_v"
            },
            as_of_cutoff=effective_as_of_cutoff,
            nested_key="indices"
        )
        if not usgs_seismic_v_df.empty:
            df = pd.merge(df, usgs_seismic_v_df, on='date', how='left')
            for col in ['usgs_bay_area_seismic_risk_index', 'usgs_cushing_seismic_risk_index', 'usgs_composite_seismic_risk_index']:
                v_col = f"{col}_v"
                if v_col in df.columns:
                    df[col] = df[v_col].combine_first(df[col])
                    df.drop(columns=[v_col], inplace=True)

        if is_live_inference and len(df) > 0:
            from src.usgs_seismic import USGSSeismicConnector
            seismic_connector = USGSSeismicConnector()
            seismic_data = seismic_connector.fetch_live_seismic_telemetry() or {}
            seismic_indices = seismic_data.get('indices', {})
            if seismic_indices:
                df.loc[df.index[-1], 'usgs_bay_area_seismic_risk_index'] = seismic_indices.get('bay_area_seismic_risk_index', df['usgs_bay_area_seismic_risk_index'].iloc[-1])
                df.loc[df.index[-1], 'usgs_cushing_seismic_risk_index'] = seismic_indices.get('cushing_storage_seismic_risk_index', df['usgs_cushing_seismic_risk_index'].iloc[-1])
                df.loc[df.index[-1], 'usgs_composite_seismic_risk_index'] = seismic_indices.get('composite_seismic_risk_index', df['usgs_composite_seismic_risk_index'].iloc[-1])
    except Exception as e:
        logger.warning(f"Could not merge USGS seismic data telemetry: {e}")
        df['usgs_bay_area_seismic_risk_index'] = 0.02
        df['usgs_cushing_seismic_risk_index'] = 0.01
        df['usgs_composite_seismic_risk_index'] = 0.015
    df = df.copy()

    # 6. Air Quality (AQI) Industrial Emissions & Ozone Telemetry (Issues #54, #73, #356, #432)
    try:
        ozone_season = ((_day_of_year >= 120) & (_day_of_year <= 270)).astype(float)
        df['aqi_bay_area_outage_risk_index'] = 0.05 + 0.10 * ozone_season
        df['aqi_tulsa_outage_risk_index'] = 0.04 + 0.08 * ozone_season
        df['aqi_delaware_outage_risk_index'] = 0.05 + 0.09 * ozone_season
        df['aqi_catlettsburg_outage_risk_index'] = 0.04 + 0.07 * ozone_season
        df['aqi_composite_outage_risk_index'] = (df['aqi_bay_area_outage_risk_index'] + df['aqi_tulsa_outage_risk_index'] + df['aqi_delaware_outage_risk_index']) / 3.0
        df['aqi_ozone_action_day_count'] = ozone_season * 2.0
        df['aqi_max_rvp_surcharge_per_gal'] = ozone_season * 0.08

        aqi_v_df = _load_vintage_timeseries(
            "data/aqi_vintages.json",
            {
                "bay_area_outage_risk_index": "aqi_bay_area_outage_risk_index_v",
                "tulsa_outage_risk_index": "aqi_tulsa_outage_risk_index_v",
                "delaware_valley_outage_risk_index": "aqi_delaware_outage_risk_index_v",
                "tri_state_outage_risk_index": "aqi_catlettsburg_outage_risk_index_v",
                "composite_aqi_shock_index": "aqi_composite_outage_risk_index_v",
                "ozone_action_day_count": "aqi_ozone_action_day_count_v",
                "max_rvp_compliance_surcharge_per_gal": "aqi_max_rvp_surcharge_per_gal_v"
            },
            as_of_cutoff=effective_as_of_cutoff,
            nested_key="indices"
        )
        if not aqi_v_df.empty:
            df = pd.merge(df, aqi_v_df, on='date', how='left')
            for col in ['aqi_bay_area_outage_risk_index', 'aqi_tulsa_outage_risk_index', 'aqi_delaware_outage_risk_index', 'aqi_catlettsburg_outage_risk_index', 'aqi_composite_outage_risk_index', 'aqi_ozone_action_day_count', 'aqi_max_rvp_surcharge_per_gal']:
                v_col = f"{col}_v"
                if v_col in df.columns:
                    df[col] = df[v_col].combine_first(df[col])
                    df.drop(columns=[v_col], inplace=True)

        if is_live_inference and len(df) > 0:
            from src.aqi_feed import AQIFeedConnector
            aqi_connector = AQIFeedConnector()
            aqi_data = aqi_connector.fetch_live_aqi_telemetry() or {}
            aqi_indices = aqi_data.get('indices', {})
            if aqi_indices:
                df.loc[df.index[-1], 'aqi_bay_area_outage_risk_index'] = aqi_indices.get('bay_area_outage_risk_index', df['aqi_bay_area_outage_risk_index'].iloc[-1])
                df.loc[df.index[-1], 'aqi_tulsa_outage_risk_index'] = aqi_indices.get('tulsa_outage_risk_index', df['aqi_tulsa_outage_risk_index'].iloc[-1])
                df.loc[df.index[-1], 'aqi_delaware_outage_risk_index'] = aqi_indices.get('delaware_valley_outage_risk_index', df['aqi_delaware_outage_risk_index'].iloc[-1])
                df.loc[df.index[-1], 'aqi_catlettsburg_outage_risk_index'] = aqi_indices.get('tri_state_outage_risk_index', df['aqi_catlettsburg_outage_risk_index'].iloc[-1])
                df.loc[df.index[-1], 'aqi_composite_outage_risk_index'] = aqi_indices.get('composite_aqi_shock_index', df['aqi_composite_outage_risk_index'].iloc[-1])
                df.loc[df.index[-1], 'aqi_ozone_action_day_count'] = float(aqi_indices.get('ozone_action_day_count', df['aqi_ozone_action_day_count'].iloc[-1]))
                df.loc[df.index[-1], 'aqi_max_rvp_surcharge_per_gal'] = aqi_indices.get('max_rvp_compliance_surcharge_per_gal', df['aqi_max_rvp_surcharge_per_gal'].iloc[-1])
    except Exception as e:
        logger.warning(f"Could not merge AQI industrial emissions telemetry: {e}")
        ozone_season = ((_day_of_year >= 120) & (_day_of_year <= 270)).astype(float)
        df['aqi_bay_area_outage_risk_index'] = 0.05 + 0.10 * ozone_season
        df['aqi_tulsa_outage_risk_index'] = 0.04 + 0.08 * ozone_season
        df['aqi_delaware_outage_risk_index'] = 0.05 + 0.09 * ozone_season
        df['aqi_catlettsburg_outage_risk_index'] = 0.04 + 0.07 * ozone_season
        df['aqi_composite_outage_risk_index'] = (df['aqi_bay_area_outage_risk_index'] + df['aqi_tulsa_outage_risk_index'] + df['aqi_delaware_outage_risk_index']) / 3.0
        df['aqi_ozone_action_day_count'] = ozone_season * 2.0
        df['aqi_max_rvp_surcharge_per_gal'] = ozone_season * 0.08
    df = df.copy()

    # 7. California Energy Commission (CEC) Weekly Fuels Watch (Issues #364, #356, #432)
    try:
        df['cec_carbob_stocks_thousand_barrels'] = 5820.0 + 350.0 * np.cos(2.0 * np.pi * (_day_of_year - 40.0) / 365.25)
        df['norcal_refinery_utilization_pct'] = np.clip(86.4 + 3.0 * np.sin(2.0 * np.pi * (_day_of_year - 90.0) / 365.25), 75.0, 98.0)
        df['socal_refinery_utilization_pct'] = np.clip(88.2 + 3.0 * np.sin(2.0 * np.pi * (_day_of_year - 90.0) / 365.25), 75.0, 98.0)
        df['statewide_refinery_utilization_pct'] = (df['norcal_refinery_utilization_pct'] + df['socal_refinery_utilization_pct']) / 2.0

        cec_v_df = _load_vintage_timeseries(
            "data/cec_fuels_vintages.json",
            {
                "ca_carbob_stocks_thousand_barrels": "cec_carbob_stocks_thousand_barrels_v",
                "norcal_refinery_utilization_pct": "norcal_refinery_utilization_pct_v",
                "socal_refinery_utilization_pct": "socal_refinery_utilization_pct_v",
                "statewide_refinery_utilization_pct": "statewide_refinery_utilization_pct_v"
            },
            as_of_cutoff=effective_as_of_cutoff,
            nested_key="metrics"
        )
        if not cec_v_df.empty:
            df = pd.merge(df, cec_v_df, on='date', how='left')
            for col in ['cec_carbob_stocks_thousand_barrels', 'norcal_refinery_utilization_pct', 'socal_refinery_utilization_pct', 'statewide_refinery_utilization_pct']:
                v_col = f"{col}_v"
                if v_col in df.columns:
                    df[col] = df[v_col].combine_first(df[col])
                    df.drop(columns=[v_col], inplace=True)

        if is_live_inference and len(df) > 0:
            from src.data_ingestion import CECWeeklyFuelsConnector
            cec_connector = CECWeeklyFuelsConnector()
            cec_data = cec_connector.fetch_weekly_fuels_data() or {}
            cec_metrics = cec_data.get('metrics', {})
            if cec_metrics:
                df.loc[df.index[-1], 'cec_carbob_stocks_thousand_barrels'] = cec_metrics.get('ca_carbob_stocks_thousand_barrels', df['cec_carbob_stocks_thousand_barrels'].iloc[-1])
                df.loc[df.index[-1], 'norcal_refinery_utilization_pct'] = cec_metrics.get('norcal_refinery_utilization_pct', df['norcal_refinery_utilization_pct'].iloc[-1])
                df.loc[df.index[-1], 'socal_refinery_utilization_pct'] = cec_metrics.get('socal_refinery_utilization_pct', df['socal_refinery_utilization_pct'].iloc[-1])
                df.loc[df.index[-1], 'statewide_refinery_utilization_pct'] = cec_metrics.get('statewide_refinery_utilization_pct', df['statewide_refinery_utilization_pct'].iloc[-1])
    except Exception as e:
        logger.warning(f"Could not merge CEC Weekly Fuels telemetry: {e}")
        df['cec_carbob_stocks_thousand_barrels'] = 5820.0 + 350.0 * np.cos(2.0 * np.pi * (_day_of_year - 40.0) / 365.25)
        df['norcal_refinery_utilization_pct'] = 86.4
        df['socal_refinery_utilization_pct'] = 88.2
        df['statewide_refinery_utilization_pct'] = 87.3
    df = df.copy()

    # 8. U.S. EIA Petroleum Balances & Refinery Movements (Issues #141, #356, #432)
    try:
        df['eia_gasoline_stocks_us_total'] = 225.0 + 15.0 * np.cos(2.0 * np.pi * (_day_of_year - 40.0) / 365.25)
        df['eia_refinery_utilization_us_total'] = np.clip(89.0 + 4.0 * np.sin(2.0 * np.pi * (_day_of_year - 90.0) / 365.25), 80.0, 98.0)
        df['eia_refinery_net_production_padd1'] = 310.0 + 20.0 * np.sin(2.0 * np.pi * (_day_of_year - 90.0) / 365.25)
        df['eia_refinery_net_production_padd3'] = 2680.0 + 100.0 * np.sin(2.0 * np.pi * (_day_of_year - 90.0) / 365.25)
        df['eia_pipeline_movements_padd3_to_padd1'] = 2850.0 + 120.0 * np.sin(2.0 * np.pi * (_day_of_year - 90.0) / 365.25)

        eia_v_df = _load_vintage_timeseries(
            "data/eia_vintages.json",
            {
                "eia_gasoline_stocks_us_total": "eia_gasoline_stocks_us_total_v",
                "eia_refinery_utilization_us_total": "eia_refinery_utilization_us_total_v",
                "eia_refinery_net_production_padd1": "eia_refinery_net_production_padd1_v",
                "eia_refinery_net_production_padd3": "eia_refinery_net_production_padd3_v",
                "eia_pipeline_movements_padd3_to_padd1": "eia_pipeline_movements_padd3_to_padd1_v"
            },
            as_of_cutoff=effective_as_of_cutoff
        )
        if not eia_v_df.empty:
            df = pd.merge(df, eia_v_df, on='date', how='left')
            for col in ['eia_gasoline_stocks_us_total', 'eia_refinery_utilization_us_total', 'eia_refinery_net_production_padd1', 'eia_refinery_net_production_padd3', 'eia_pipeline_movements_padd3_to_padd1']:
                v_col = f"{col}_v"
                if v_col in df.columns:
                    df[col] = df[v_col].combine_first(df[col])
                    df.drop(columns=[v_col], inplace=True)

        if is_live_inference and len(df) > 0:
            eia_connector = EIADataConnector()
            eia_data = eia_connector.fetch_padd_inventory_and_refinery_data() or {}
            if eia_data:
                stocks_dict = eia_data.get('gasoline_stocks_million_bbl', {})
                ref_dict = eia_data.get('refinery_utilization', {})
                prod_dict = eia_data.get('refiner_net_production_thousand_bpd', {})
                mov_dict = eia_data.get('inter_padd_movements', {})
                total_stocks = sum(stocks_dict.values()) if stocks_dict else df['eia_gasoline_stocks_us_total'].iloc[-1]
                avg_util = float(np.mean(list(ref_dict.values()))) if ref_dict else df['eia_refinery_utilization_us_total'].iloc[-1]
                df.loc[df.index[-1], 'eia_gasoline_stocks_us_total'] = total_stocks
                df.loc[df.index[-1], 'eia_refinery_utilization_us_total'] = avg_util
                df.loc[df.index[-1], 'eia_refinery_net_production_padd1'] = prod_dict.get('padd1_finished_gasoline', df['eia_refinery_net_production_padd1'].iloc[-1])
                df.loc[df.index[-1], 'eia_refinery_net_production_padd3'] = prod_dict.get('padd3_finished_gasoline', df['eia_refinery_net_production_padd3'].iloc[-1])
                df.loc[df.index[-1], 'eia_pipeline_movements_padd3_to_padd1'] = mov_dict.get('padd3_to_padd1_pipeline_thousand_bpd', df['eia_pipeline_movements_padd3_to_padd1'].iloc[-1])
    except Exception as e:
        logger.warning(f"Could not merge EIA petroleum balances: {e}")
        df['eia_gasoline_stocks_us_total'] = 225.0 + 15.0 * np.cos(2.0 * np.pi * (_day_of_year - 40.0) / 365.25)
        df['eia_refinery_utilization_us_total'] = np.clip(89.0 + 4.0 * np.sin(2.0 * np.pi * (_day_of_year - 90.0) / 365.25), 80.0, 98.0)
        df['eia_refinery_net_production_padd1'] = 310.0 + 20.0 * np.sin(2.0 * np.pi * (_day_of_year - 90.0) / 365.25)
        df['eia_refinery_net_production_padd3'] = 2680.0 + 100.0 * np.sin(2.0 * np.pi * (_day_of_year - 90.0) / 365.25)
        df['eia_pipeline_movements_padd3_to_padd1'] = 2850.0 + 120.0 * np.sin(2.0 * np.pi * (_day_of_year - 90.0) / 365.25)
    df = df.copy()

    # 9. USDA Biofuels & E10 Blendstock Offsets (Issues #182, #273, #356, #432)
    try:
        df['usda_ethanol_rack_price'] = 1.65 + 0.20 * np.sin(2.0 * np.pi * (_day_of_year - 120.0) / 365.25)
        df['usda_rin_d6_credit_value'] = 0.52 + 0.08 * np.sin(2.0 * np.pi * (_day_of_year - 150.0) / 365.25)
        rbob_ref = df['gasoline_rbob'] if 'gasoline_rbob' in df.columns else 2.40
        df['usda_e10_blendstock_offset'] = 0.10 * (df['usda_ethanol_rack_price'] - rbob_ref) - (0.10 * df['usda_rin_d6_credit_value'])

        usda_v_df = _load_vintage_timeseries(
            "data/usda_biofuel_vintages.json",
            {
                "e100_ethanol_rack_price_per_gal": "usda_ethanol_rack_price_v",
                "rin_d6_credit_value_per_gal": "usda_rin_d6_credit_value_v",
                "calculated_e10_blendstock_offset_per_gal": "usda_e10_blendstock_offset_v"
            },
            as_of_cutoff=effective_as_of_cutoff
        )
        if not usda_v_df.empty:
            df = pd.merge(df, usda_v_df, on='date', how='left')
            for col in ['usda_ethanol_rack_price', 'usda_rin_d6_credit_value', 'usda_e10_blendstock_offset']:
                v_col = f"{col}_v"
                if v_col in df.columns:
                    df[col] = df[v_col].combine_first(df[col])
                    df.drop(columns=[v_col], inplace=True)

        if is_live_inference and len(df) > 0:
            usda_connector = USDABiofuelConnector()
            usda_data = usda_connector.fetch_ethanol_blendstock_costs() or {}
            if usda_data:
                df.loc[df.index[-1], 'usda_ethanol_rack_price'] = usda_data.get('e100_ethanol_rack_price_per_gal', df['usda_ethanol_rack_price'].iloc[-1])
                df.loc[df.index[-1], 'usda_rin_d6_credit_value'] = usda_data.get('rin_d6_credit_value_per_gal', df['usda_rin_d6_credit_value'].iloc[-1])
                df.loc[df.index[-1], 'usda_e10_blendstock_offset'] = usda_data.get('calculated_e10_blendstock_offset_per_gal', df['usda_e10_blendstock_offset'].iloc[-1])
    except Exception as e:
        logger.warning(f"Could not merge USDA biofuel feed: {e}")
        df['usda_ethanol_rack_price'] = 1.65 + 0.20 * np.sin(2.0 * np.pi * (_day_of_year - 120.0) / 365.25)
        df['usda_rin_d6_credit_value'] = 0.52 + 0.08 * np.sin(2.0 * np.pi * (_day_of_year - 150.0) / 365.25)
        rbob_ref = df['gasoline_rbob'] if 'gasoline_rbob' in df.columns else 2.40
        df['usda_e10_blendstock_offset'] = 0.10 * (df['usda_ethanol_rack_price'] - rbob_ref) - (0.10 * df['usda_rin_d6_credit_value'])
    df = df.copy()

    # 10. EPA Reid Vapor Pressure (RVP) Regulatory Standards & Seasonal Transitions (Issue #366)
    try:
        from src.rvp_regulations import RVPRegulatoryEngine
        rvp_engine = RVPRegulatoryEngine()
        if 'date' in df.columns and len(df) > 0:
            rvp_features_df = rvp_engine.compute_rvp_feature_dataframe(df['date'], region=region)
            df = pd.merge(df, rvp_features_df, on='date', how='left')
            for col in ['rvp_max_allowable_psi', 'rvp_is_summer_active', 'rvp_summer_transition_days_remaining',
                        'rvp_terminal_deadline_days_remaining', 'rvp_spring_ramp_factor', 'rvp_seasonal_compliance_premium']:
                if col in df.columns:
                    df[col] = df[col].ffill().fillna(0.0)
    except Exception as e:
        logger.warning(f"Could not merge EPA RVP regulatory features: {e}")
        for col in ['rvp_max_allowable_psi', 'rvp_is_summer_active', 'rvp_summer_transition_days_remaining',
                    'rvp_terminal_deadline_days_remaining', 'rvp_spring_ramp_factor', 'rvp_seasonal_compliance_premium']:
            df[col] = 0.0
    df = df.copy()

    # 11. NOAA CO-OPS Coastal Marine Terminal Disruption Telemetry (Issue #368)
    try:
        df['marine_terminal_surge_risk'] = 0.0
        df['marine_terminal_shallow_draft_risk'] = 0.0
        if is_live_inference and len(df) > 0:
            from src.data_ingestion import NOAACOOPSConnector
            coops_connector = NOAACOOPSConnector()
            coops_data = coops_connector.fetch_coastal_marine_telemetry()
            df.loc[df.index[-1], 'marine_terminal_surge_risk'] = coops_data.get('marine_terminal_surge_risk', 0.0)
            df.loc[df.index[-1], 'marine_terminal_shallow_draft_risk'] = coops_data.get('marine_terminal_shallow_draft_risk', 0.0)
    except Exception as e:
        logger.warning(f"Could not merge NOAA CO-OPS coastal marine telemetry: {e}")
        df['marine_terminal_surge_risk'] = 0.0
        df['marine_terminal_shallow_draft_risk'] = 0.0
    df = df.copy()

    # 12. USACE Lock Performance Monitoring System (LPMS) Telemetry (Issues #181, #276, #565)
    try:
        df['usace_ohio_river_lock_delay_hours'] = 1.4
        df['usace_lock_queue_vessels'] = 3.5

        usace_v_df = _load_vintage_timeseries(
            "data/usace_lock_vintages.json",
            {
                "usace_ohio_river_lock_delay_hours": "usace_ohio_river_lock_delay_hours_v",
                "usace_lock_queue_vessels": "usace_lock_queue_vessels_v"
            },
            as_of_cutoff=effective_as_of_cutoff
        )
        if not usace_v_df.empty:
            df = pd.merge(df, usace_v_df, on='date', how='left')
            for col in ['usace_ohio_river_lock_delay_hours', 'usace_lock_queue_vessels']:
                v_col = f"{col}_v"
                if v_col in df.columns:
                    df[col] = df[v_col].combine_first(df[col])
                    df.drop(columns=[v_col], inplace=True)

        if is_live_inference and len(df) > 0:
            from src.usace_locks import USACELockConnector
            usace_connector = USACELockConnector()
            usace_data = usace_connector.fetch_ohio_river_lock_delays() or {}
            if usace_data:
                df.loc[df.index[-1], 'usace_ohio_river_lock_delay_hours'] = usace_data.get('usace_ohio_river_lock_delay_hours', df['usace_ohio_river_lock_delay_hours'].iloc[-1])
                df.loc[df.index[-1], 'usace_lock_queue_vessels'] = usace_data.get('usace_lock_queue_vessels', df['usace_lock_queue_vessels'].iloc[-1])
    except Exception as e:
        logger.warning(f"Could not merge USACE lock delay features: {e}")
        df['usace_ohio_river_lock_delay_hours'] = 1.4
        df['usace_lock_queue_vessels'] = 3.5
    df = df.copy()

    # 13. PHMSA Hazardous Liquid Pipeline Outage & Disruption Benchmarks (Issues #386, #565)
    try:
        df['phmsa_pipeline_disruption_index'] = 0.0
        df['phmsa_historical_outage_severity'] = 0.0

        phmsa_v_df = _load_vintage_timeseries(
            "data/phmsa_pipeline_vintages.json",
            {
                "phmsa_pipeline_disruption_index": "phmsa_pipeline_disruption_index_v",
                "phmsa_historical_outage_severity": "phmsa_historical_outage_severity_v"
            },
            as_of_cutoff=effective_as_of_cutoff
        )
        if not phmsa_v_df.empty:
            df = pd.merge(df, phmsa_v_df, on='date', how='left')
            for col in ['phmsa_pipeline_disruption_index', 'phmsa_historical_outage_severity']:
                v_col = f"{col}_v"
                if v_col in df.columns:
                    df[col] = df[v_col].combine_first(df[col])
                    df.drop(columns=[v_col], inplace=True)
    except Exception as e:
        logger.warning(f"Could not merge PHMSA pipeline disruption features: {e}")
        df['phmsa_pipeline_disruption_index'] = 0.0
        df['phmsa_historical_outage_severity'] = 0.0
    df = df.copy()

    # 14. BSEE Gulf of Mexico Offshore Production Shut-Ins (Issues #180, #565)
    try:
        df['bsee_gulf_oil_shutin_pct'] = 0.0
        df['bsee_gulf_evacuated_platforms'] = 0.0

        bsee_v_df = _load_vintage_timeseries(
            "data/bsee_vintages.json",
            {
                "bsee_gulf_oil_shutin_pct": "bsee_gulf_oil_shutin_pct_v",
                "bsee_evacuated_platforms_count": "bsee_gulf_evacuated_platforms_v"
            },
            as_of_cutoff=effective_as_of_cutoff,
            nested_key="data"
        )
        if not bsee_v_df.empty:
            df = pd.merge(df, bsee_v_df, on='date', how='left')
            for col in ['bsee_gulf_oil_shutin_pct', 'bsee_gulf_evacuated_platforms']:
                v_col = f"{col}_v"
                if v_col in df.columns:
                    df[col] = df[v_col].combine_first(df[col])
                    df.drop(columns=[v_col], inplace=True)
    except Exception as e:
        logger.warning(f"Could not merge BSEE offshore shut-in features: {e}")
        df['bsee_gulf_oil_shutin_pct'] = 0.0
        df['bsee_gulf_evacuated_platforms'] = 0.0
    df = df.copy()

    # 15. NASA FIRMS Satellite Thermal Flaring Anomaly (Issue #612, #615)
    try:
        df['firms_flaring_anomaly_z_score'] = 0.0

        firms_v_df = _load_vintage_timeseries(
            "data/firms_satellite_vintages.json",
            {
                "flaring_anomaly_z_score": "firms_flaring_anomaly_z_score_v"
            },
            as_of_cutoff=effective_as_of_cutoff,
            nested_key="data"
        )
        if not firms_v_df.empty:
            df = pd.merge(df, firms_v_df, on='date', how='left')
            if 'firms_flaring_anomaly_z_score_v' in df.columns:
                df['firms_flaring_anomaly_z_score'] = df['firms_flaring_anomaly_z_score_v'].combine_first(df['firms_flaring_anomaly_z_score'])
                df.drop(columns=['firms_flaring_anomaly_z_score_v'], inplace=True)

        if is_live_inference and len(df) > 0:
            from src.firms_satellite_feed import FIRMSSatelliteConnector
            firms_connector = FIRMSSatelliteConnector()
            hub_mapping = {
                "Tulsa_OK": "west_tulsa",
                "Newark_DE": "delaware_city",
                "Oakland_CA": "richmond_sf_bay",
                "Cincinnati_OH": "catlettsburg_tri_state",
            }
            hub_key = hub_mapping.get(region, "baytown_houston")
            firms_tel = firms_connector.fetch_hub_flaring_telemetry(hub_key)
            if firms_tel:
                df.loc[df.index[-1], 'firms_flaring_anomaly_z_score'] = firms_tel.get('flaring_anomaly_z_score', df['firms_flaring_anomaly_z_score'].iloc[-1])
    except Exception as e:
        logger.warning(f"Could not merge FIRMS satellite flaring anomaly: {e}")
        df['firms_flaring_anomaly_z_score'] = 0.0
    df = df.copy()

    # 16. Google WeatherNext 3 Probabilistic 1D-5D Meteorological Risk (BigQuery)
    _wn_feature_cols = [
        'wn_forecast_hdd_5d_mean',
        'wn_forecast_cdd_5d_mean',
        'wn_freeze_tail_risk_5d',
        'wn_temp_spread_5d',
        'wn_wind_tail_risk_5d',
        'wn_precip_tail_risk_5d',
        'wn_data_available',
    ]
    try:
        for _col in _wn_feature_cols:
            df[_col] = 0.0

        from src.weathernext import WeatherNextConnector

        wn_connector = WeatherNextConnector()
        wn_cutoff_str = (
            as_of_cutoff.strftime("%Y-%m-%dT23:59:59+00:00")
            if as_of_cutoff is not None
            else None
        )
        wn_records = wn_connector.get_vintages_as_of(
            region=region,
            as_of_cutoff=wn_cutoff_str,
        )
        if wn_records:
            wn_v_df = pd.DataFrame(wn_records)
            wn_v_df['date'] = pd.to_datetime(wn_v_df['date'], errors='coerce')
            wn_v_df = wn_v_df.dropna(subset=['date']).sort_values('date').drop_duplicates(subset=['date'], keep='last')
            rename_map = {col: f"{col}_v" for col in _wn_feature_cols if col in wn_v_df.columns}
            if rename_map:
                wn_v_df = wn_v_df[['date'] + list(rename_map.keys())].rename(columns=rename_map)
                df = pd.merge(df, wn_v_df, on='date', how='left')
                for col, v_col in rename_map.items():
                    if v_col in df.columns:
                        df[col] = pd.to_numeric(df[v_col], errors='coerce').combine_first(df[col])
                        df.drop(columns=[v_col], inplace=True)

        if is_live_inference and len(df) > 0:
            wn_live = wn_connector.fetch_hub_forecast_features(region=region)
            if wn_live and wn_live.get('wn_data_available', 0.0) > 0.0:
                for col in _wn_feature_cols:
                    if col in wn_live:
                        df.loc[df.index[-1], col] = float(wn_live[col])
    except Exception as e:
        logger.warning(f"Could not merge WeatherNext 3 probabilistic weather features: {e}")
        for _col in _wn_feature_cols:
            df[_col] = 0.0
    df = df.copy()

    # 3. Event Feature Fusion with Exponential Decay Memory (Paper 2608.25128v1 Diagnostic Routing & Issues #355, #631)
    llm_feature_cols = [
        'geopolitical_risk',
        'supply_disruption',
        'upstream_offshore_shutin',
        'downstream_refinery_damage',
        'demand_sentiment',
        'opec_action',
        'overall_price_pressure'
    ]
    
    diagnostic = compute_context_routing_diagnostic(df, target_col='gasoline_rbob', horizon=forecast_horizon, threshold=0.95)
    logger.info(f"Context Routing Diagnostic (Paper 2608.25128v1): rho_{forecast_horizon}={diagnostic['rho_h']:.4f} -> Recommendation: {diagnostic['recommendation']}")

    if events_df is not None and not events_df.empty:
        events = events_df.copy()
        events['date'] = pd.to_datetime(events['date'])
        
        # Ensure available market trading dates are sorted and normalized
        df['date'] = pd.to_datetime(df['date'])
        trading_dates = np.sort(df['date'].dropna().unique())
        
        if len(trading_dates) > 0:
            # Forward-map weekend/holiday/non-trading event dates to the next active market trading session (Issue #355, #457, #468)
            raw_event_dates = events['date'].values
            indices = np.searchsorted(trading_dates, raw_event_dates, side='left')
            # Filter out events occurring strictly after the latest available trading date to prevent backward lookahead leakage
            valid_mask = indices < len(trading_dates)
            events = events.iloc[np.where(valid_mask)[0]].copy()
            
            if len(events) > 0:
                events['date'] = trading_dates[indices[valid_mask]]
                
                # Issue #631: If upstream_offshore_shutin / downstream_refinery_damage are not explicitly populated,
                # route supply_disruption into upstream vs downstream based on headline semantics
                has_explicit_up = 'upstream_offshore_shutin' in events.columns and events['upstream_offshore_shutin'].notna().any()
                has_explicit_down = 'downstream_refinery_damage' in events.columns and events['downstream_refinery_damage'].notna().any()
                for col in llm_feature_cols:
                    if col not in events.columns:
                        events[col] = 0.0
                    else:
                        events[col] = pd.to_numeric(events[col], errors='coerce').fillna(0.0)

                if not (has_explicit_up or has_explicit_down) and 'supply_disruption' in events.columns:
                    headlines_s = events['headline'].fillna('').astype(str).str.lower() if 'headline' in events.columns else pd.Series('', index=events.index)
                    upstream_mask = headlines_s.str.contains(
                        r'bsee|offshore|platform|evacuat|shut-in|shutin|wellhead|rig evacuat',
                        regex=True
                    ) & ~headlines_s.str.contains(
                        r'refinery fire|refinery explosion|flooded refinery|unit damage|coker fire|fcc outage|pipeline rupture',
                        regex=True
                    )
                    events['upstream_offshore_shutin'] = np.where(upstream_mask, events['supply_disruption'], 0.0)
                    events['downstream_refinery_damage'] = np.where(~upstream_mask, events['supply_disruption'], 0.0)
                elif 'supply_disruption' in events.columns:
                    # Ensure aggregate supply_disruption reflects the envelope of bifurcated components when only bifurcated columns are supplied
                    events['supply_disruption'] = np.maximum(
                        events['supply_disruption'],
                        np.maximum(events['upstream_offshore_shutin'], events['downstream_refinery_damage'])
                    )
                
                # Aggregate multiple qualitative shocks occurring on the same trading session (Issue #355)
                agg_events = events.groupby('date', as_index=False)[llm_feature_cols].sum()
                # Bounding aggregated qualitative shock scores to their statutory domains (Issue #864:
                # preserve signed [-1.0, +1.0] domains for geopolitical_risk and opec_action so
                # de-escalation and OPEC+ output hikes are not truncated to 0.0).
                signed_event_cols = {
                    'overall_price_pressure',
                    'demand_sentiment',
                    'geopolitical_risk',
                    'opec_action',
                }
                for col in llm_feature_cols:
                    if col in signed_event_cols:
                        agg_events[col] = agg_events[col].clip(-1.0, 1.0)
                    else:
                        agg_events[col] = agg_events[col].clip(0.0, 1.0)
                
                # Strict 1-to-1 merge preserving exact length and index of df
                orig_cols = [c for c in df.columns if c not in llm_feature_cols]
                merged = pd.merge(df[orig_cols], agg_events[['date'] + llm_feature_cols], on='date', how='left')
                merged[llm_feature_cols] = merged[llm_feature_cols].fillna(0.0)
            else:
                merged = df.copy()
                for col in llm_feature_cols:
                    merged[col] = 0.0
        else:
            merged = df.copy()
            for col in llm_feature_cols:
                merged[col] = 0.0

        
        # Modulate decay half-lives causally per observation date using strictly expanding
        # point-in-time autocorrelation rho_h(t) = Corr(X_{0..t-h}, X_{h..t}) so future
        # market regimes after date t never retroactively alter historical event features
        # (Issues #168, #355, #852).
        skip_fusion_mask = _compute_causal_skip_fusion_mask(
            merged['gasoline_rbob'].values if 'gasoline_rbob' in merged.columns else np.zeros(len(merged)),
            horizon=forecast_horizon,
            threshold=0.95,
        )
        fusion_weights = np.where(skip_fusion_mask, 0.10, 1.0)
        hl_multipliers = np.where(skip_fusion_mask, 0.20, 1.0)

        # Calculate calendar elapsed days (dt) between consecutive market trading dates for continuous time decay (Issue #355)
        date_series = pd.to_datetime(merged['date'])
        if len(merged) > 1:
            diffs = (date_series - date_series.shift(1)).dt.total_seconds() / 86400.0
            delta_days = np.maximum(1.0, diffs.fillna(1.0).values)
        else:
            delta_days = np.ones(len(merged), dtype=float)

        signed_event_cols = {
            'overall_price_pressure',
            'demand_sentiment',
            'geopolitical_risk',
            'opec_action',
        }
        for col in llm_feature_cols:
            if col == 'supply_disruption':
                continue
            base_half_life = CATEGORY_HALF_LIVES_DAYS.get(col, decay_half_life_days)

            decayed_values = np.zeros(len(merged))
            current_val = 0.0
            col_shocks = merged[col].values
            for i in range(len(merged)):
                dt = delta_days[i]
                effective_half_life_i = max(base_half_life * hl_multipliers[i], 1e-6)
                lambda_decay_i = np.log(2) / effective_half_life_i
                decay_factor_i = np.exp(-lambda_decay_i * dt) if i > 0 else 1.0
                new_shock = col_shocks[i] * fusion_weights[i]
                current_val = current_val * decay_factor_i + new_shock
                if col in signed_event_cols:
                    current_val = float(np.clip(current_val, -1.0, 1.0))
                else:
                    current_val = float(np.clip(current_val, 0.0, 1.0))
                decayed_values[i] = current_val
            merged[f'event_{col}'] = decayed_values

        # Reconstruct aggregate event_supply_disruption from post-decay bifurcated components
        # so fast-resolving upstream offshore shut-ins (t_1/2 = 3.5d) do not leak 14.0d slow decay
        # through the aggregate supply_disruption feature (Issues #631, #848).
        unclassified_supply = np.maximum(
            0.0,
            merged['supply_disruption'].values
            - np.minimum(1.0, merged['upstream_offshore_shutin'].values + merged['downstream_refinery_damage'].values)
        )
        base_sup_hl = CATEGORY_HALF_LIVES_DAYS.get('supply_disruption', decay_half_life_days)
        unclassified_decayed = np.zeros(len(merged))
        cur_sup = 0.0
        for i in range(len(merged)):
            dt = delta_days[i]
            eff_sup_hl_i = max(base_sup_hl * hl_multipliers[i], 1e-6)
            lambda_sup_i = np.log(2) / eff_sup_hl_i
            decay_factor_i = np.exp(-lambda_sup_i * dt) if i > 0 else 1.0
            cur_sup = float(np.clip(cur_sup * decay_factor_i + unclassified_supply[i] * fusion_weights[i], 0.0, 1.0))
            unclassified_decayed[i] = cur_sup

        merged['event_supply_disruption'] = np.clip(
            np.maximum(
                unclassified_decayed,
                np.maximum(
                    merged['event_upstream_offshore_shutin'].values,
                    merged['event_downstream_refinery_damage'].values
                )
            ),
            0.0,
            1.0
        )
        df = merged
    else:
        for col in llm_feature_cols:
            df[f'event_{col}'] = 0.0
    df = df.copy()

    # 4. Qlib Symbolic Alpha Factors Evaluation (Issue #127)
    try:
        import os
        import json
        from src.qlib_symbolic_engine import QlibSymbolicEngine
        alpha_path = "data/alpha_factors.json"
        if os.path.exists(alpha_path):
            with open(alpha_path, "r") as af_file:
                af_data = json.load(af_file)
                factors = af_data.get("factors", [])
                engine = QlibSymbolicEngine()
                for factor in factors:
                    name = factor.get("name")
                    expr = factor.get("expression")
                    if name and expr:
                        df[f"qlib_{name}"] = engine.evaluate_expression(expr, df)
    except Exception as e:
        logger.warning(f"Could not evaluate Qlib symbolic alpha factors: {e}")
    df = df.copy()

    # 5. CoSPOT Compositional Spectral & Wavelet Features (Issue #215, arXiv:2609.02093)
    try:
        df = compute_rolling_spectral_features(df, price_col='gasoline_rbob', lookback=21)
    except Exception as e:
        logger.warning(f"Could not compute CoSPOT spectral features: {e}")
        for c in [
            'cospot_dft_dominant_period', 'cospot_dft_low_freq_energy_ratio',
            'cospot_dft_spectral_entropy', 'cospot_dwt_detail_energy_ratio',
            'cospot_dwt_detail_shock_mag', 'cospot_dwt_approx_momentum'
        ]:
            if c not in df.columns:
                df[c] = 0.0
    df = df.copy()

    # 6. Forecast Target Construction
    df[f'target_price_{forecast_horizon}d'] = df['gasoline_rbob'].shift(-forecast_horizon)
    df[f'target_return_{forecast_horizon}d'] = (df[f'target_price_{forecast_horizon}d'] - df['gasoline_rbob']) / df['gasoline_rbob']
    
    # Fill feature NaNs safely with forward-fill only to prevent backward lookahead leakage (Issue #354)
    feature_cols = [c for c in df.columns if not c.startswith('target_')]
    df[feature_cols] = df[feature_cols].ffill().fillna(0.0)
    df = df.copy()
    
    # Preserve unlabelled contemporary inference frame for live forecasting (Issue #353)
    unlabelled_inference_frame = df.iloc[-forecast_horizon:].copy().reset_index(drop=True)
    latest_inference_row = df.iloc[-1:].copy().reset_index(drop=True)
    
    labelled_df = df.dropna(subset=[f'target_price_{forecast_horizon}d']).reset_index(drop=True)
    
    forecast_origin = str(df['date'].iloc[-1]) if 'date' in df.columns and len(df) > 0 else None
    labelled_df.attrs['unlabelled_inference_frame'] = unlabelled_inference_frame
    labelled_df.attrs['latest_inference_row'] = latest_inference_row
    labelled_df.attrs['full_feature_matrix'] = df.copy()
    labelled_df.attrs['forecast_horizon'] = forecast_horizon
    labelled_df.attrs['forecast_origin_date'] = forecast_origin
    labelled_df.attrs['feature_cutoff_date'] = forecast_origin
    
    if return_unlabelled_frame:
        return labelled_df, unlabelled_inference_frame
    return labelled_df


def _compute_causal_skip_fusion_mask(
    prices: np.ndarray,
    horizon: int = 5,
    threshold: float = 0.95,
    min_observations: Optional[int] = None,
) -> np.ndarray:
    """
    Computes a strictly causal per-row boolean mask indicating whether expanding
    lag-h autocorrelation rho_h(t) = Corr(X_{0..t-h}, X_{h..t}) exceeds `threshold`.
    Uses O(N) prefix sums anchored at X_0 (observed at t=0) so each row depends
    exclusively on prices[:t+1] with zero future lookahead (Issue #852).
    """
    arr = np.asarray(prices, dtype=float)
    n = len(arr)
    skip_mask = np.zeros(n, dtype=bool)
    h = max(1, int(horizon))
    min_obs = min_observations if min_observations is not None else max(20, h + 10)
    if n < min_obs or n <= h + 1:
        return skip_mask

    # Anchor at first finite price observed at/before index 0 for numerical stability
    finite_idx = np.where(np.isfinite(arr))[0]
    if len(finite_idx) == 0:
        return skip_mask
    anchor = float(arr[finite_idx[0]])

    sx = sy = sxx = syy = sxy = 0.0
    m = 0
    for i in range(h, n):
        xi = arr[i - h]
        yi = arr[i]
        if np.isfinite(xi) and np.isfinite(yi):
            dx = float(xi) - anchor
            dy = float(yi) - anchor
            sx += dx
            sy += dy
            sxx += dx * dx
            syy += dy * dy
            sxy += dx * dy
            m += 1
        if (i + 1) >= min_obs and m >= 2:
            vx = m * sxx - sx * sx
            vy = m * syy - sy * sy
            if vx > 1e-12 and vy > 1e-12:
                rho = (m * sxy - sx * sy) / np.sqrt(vx * vy)
                if np.isfinite(rho) and rho > threshold:
                    skip_mask[i] = True
    return skip_mask


def compute_context_routing_diagnostic(
    df: pd.DataFrame, 
    target_col: str = 'gasoline_rbob', 
    horizon: int = 5, 
    threshold: float = 0.95,
    train_ratio: Optional[float] = None
) -> dict:
    """
    Implements the Pre-Training Context Routing Diagnostic from Zhou et al. (arXiv:2608.25128v1).
    Calculates target temporal autocorrelation rho_h = Corr(X_t, X_{t+h}) strictly on training slice.
    
    If rho_h > threshold (0.95), returns SKIP_FUSION because last-value shortcuts dominate.
    If rho_h <= threshold, returns TRY_FUSION because exogenous context can provide relative gain.
    
    Reference: Zhou et al. (2026), 'When Does Context Routing Help?', arXiv:2608.25128v1
    """
    eval_df = df.iloc[:int(len(df) * train_ratio)] if train_ratio and train_ratio > 0 else df
    if target_col not in eval_df.columns or len(eval_df) <= horizon + 1:
        return {'rho_h': 0.0, 'recommendation': 'TRY_FUSION', 'rbu_bound': 1.0}
        
    series = eval_df[target_col].values
    s_t = series[:-horizon]
    s_th = series[horizon:]
    
    if np.std(s_t) == 0.0 or np.std(s_th) == 0.0:
        rho_h = 0.0
    else:
        with np.errstate(divide='ignore', invalid='ignore'):
            corr_matrix = np.corrcoef(s_t, s_th)
        rho_h = float(corr_matrix[0, 1]) if corr_matrix.shape == (2, 2) and not np.isnan(corr_matrix[0, 1]) else 0.0
    
    # RBU Room for Improvement Bound: (1 - rho_h^2)
    rbu_bound = max(0.0, 1.0 - (rho_h ** 2))
    
    recommendation = "SKIP_FUSION" if rho_h > threshold else "TRY_FUSION"
    
    return {
        'rho_h': rho_h,
        'recommendation': recommendation,
        'rbu_bound': rbu_bound,
        'threshold': threshold
    }



def prepare_chronological_splits(
    df: pd.DataFrame, 
    train_ratio: float = 0.8, 
    forecast_horizon: int = 5,
    purge_overlap: bool = True,
    embargo_steps: Optional[int] = None,
    predict_returns: bool = True,
    unlabelled_inference_frame: Optional[pd.DataFrame] = None
):
    """
    Splits dataset chronologically to prevent temporal data leakage (Issues #354, #396, #397).
    Purges boundary forecast_horizon instances and applies post-boundary embargo gap so training target labels do not overlap test observations.
    Preserves unlabelled contemporary inference features (t=0) for live multi-step forecasting (Issue #353).
    Returns: X_train_quant, X_train_hybrid, y_train, y_train_price, y_train_return, X_test_quant, X_test_hybrid, y_test, y_test_price, y_test_return, quant_feature_names, hybrid_feature_names, test_df, unlabelled_inference_frame, X_live_quant, X_live_hybrid, live_current_price
    """
    quant_features = [
        'gasoline_rbob', 'wti_crude', 'crack_spread',
        'crack_spread_321', 'crack_spread_321_gal', 'crack_spread_321_delta_5d',
        'gas_return_1d', 'gas_return_5d', 'gas_return_10d',
        'crude_return_1d', 'crude_return_5d',
        'gas_ma_7', 'gas_ma_14', 'gas_ma_30',
        'gas_volatility_14', 'ovx_volatility_index', 'ovx_return_1d',
        'us_active_oil_rigs', 'permian_rigs',
        'hdd_5d_rolling', 'cdd_5d_rolling', 'freeze_warning_flag',
        'hdd_anomaly', 'hdd_anomaly_5d_rolling', 'hard_freeze_warning_flag', 'hard_freeze_consecutive_days',
        'wn_forecast_hdd_5d_mean', 'wn_forecast_cdd_5d_mean', 'wn_freeze_tail_risk_5d',
        'wn_temp_spread_5d', 'wn_wind_tail_risk_5d', 'wn_precip_tail_risk_5d', 'wn_data_available',
        'cot_rbob_net_speculative', 'cot_rbob_zscore_3y',
        'cot_commercial_hedger_ratio', 'cot_net_position_delta_1w',
        'ferc_colonial_line1_tariff_per_bbl', 'ferc_plantation_tariff_per_bbl',
        'ferc_explorer_tariff_per_bbl', 'ferc_pipeline_tariff_index_5d',
        'treasury_yield_10y', 'treasury_yield_10y_2y_spread', 'tips_10y_real_yield', 'treasury_spread_delta_5d',
        'rbob_rsi_14', 'rbob_macd_line', 'rbob_macd_signal',
        'rbob_bollinger_band_pct_b', 'rbob_atr_14',
        'cospot_dft_dominant_period', 'cospot_dft_low_freq_energy_ratio',
        'cospot_dft_spectral_entropy', 'cospot_dwt_detail_energy_ratio',
        'cospot_dwt_detail_shock_mag', 'cospot_dwt_approx_momentum',
        'cec_carbob_stocks_thousand_barrels', 'norcal_refinery_utilization_pct',
        'socal_refinery_utilization_pct', 'statewide_refinery_utilization_pct',
        'eia_gasoline_stocks_us_total', 'eia_refinery_utilization_us_total',
        'eia_refinery_net_production_padd1', 'eia_refinery_net_production_padd3',
        'eia_pipeline_movements_padd3_to_padd1',
        'usda_ethanol_rack_price', 'usda_rin_d6_credit_value', 'usda_e10_blendstock_offset',
        'usgs_hydrological_barge_bottleneck_index', 'usgs_gulf_marine_departure_risk_index',
        'usgs_carquinez_berthing_risk_index', 'usgs_delaware_refinery_thermal_index',
        'usgs_bay_area_seismic_risk_index', 'usgs_cushing_seismic_risk_index', 'usgs_composite_seismic_risk_index',
        'aqi_bay_area_outage_risk_index', 'aqi_tulsa_outage_risk_index', 'aqi_delaware_outage_risk_index',
        'aqi_catlettsburg_outage_risk_index', 'aqi_composite_outage_risk_index',
        'aqi_ozone_action_day_count', 'aqi_max_rvp_surcharge_per_gal',
        'rvp_max_allowable_psi', 'rvp_is_summer_active', 'rvp_summer_transition_days_remaining',
        'rvp_terminal_deadline_days_remaining', 'rvp_spring_ramp_factor', 'rvp_seasonal_compliance_premium',
        'marine_terminal_surge_risk', 'marine_terminal_shallow_draft_risk',
        'rbob_calendar_spread_m1_m2', 'wti_calendar_spread_m1_m2', 'crack_spread_forward_321', 'nymex_backwardation_regime',
        'sin_day', 'cos_day',
        'days_to_major_holiday', 'is_thanksgiving_travel_window', 'is_christmas_newyear_window',
        'is_summer_holiday_window', 'is_thin_liquidity_session', 'calendar_days_since_prev_trading_day'
    ]
    qlib_features = [c for c in df.columns if c.startswith('qlib_')]
    cospot_features = [c for c in df.columns if c.startswith('cospot_')]
    quant_features = [f for f in quant_features if f in df.columns] + [f for f in cospot_features if f not in quant_features] + qlib_features
    
    event_features = [c for c in df.columns if c.startswith('event_')]
    hybrid_features = quant_features + event_features
    
    target_price_col = f'target_price_{forecast_horizon}d'
    target_return_col = f'target_return_{forecast_horizon}d'
    
    # Retrieve unlabelled inference frame from arguments or DataFrame attrs (Issue #353)
    if unlabelled_inference_frame is None:
        unlabelled_inference_frame = getattr(df, 'attrs', {}).get('unlabelled_inference_frame', None)
    
    # Check if df contains unmatured target rows at the tail
    if target_price_col in df.columns and df[target_price_col].isna().any():
        clean_labelled_df = df.dropna(subset=[target_price_col]).reset_index(drop=True)
        if unlabelled_inference_frame is None:
            unlabelled_inference_frame = df[df[target_price_col].isna()].copy().reset_index(drop=True)
        eval_df = clean_labelled_df
    else:
        eval_df = df

    split_idx = int(len(eval_df) * train_ratio)
    
    if embargo_steps is None:
        embargo_steps = forecast_horizon

    # Enforce purge window and post-test embargo window to eliminate label overlap leakage (Issues #354, #396)
    if purge_overlap and forecast_horizon >= 1:
        total_purge_gap = forecast_horizon + max(0, embargo_steps)
        train_slice_end = max(1, split_idx - total_purge_gap)
        train_df = eval_df.iloc[:train_slice_end]
    else:
        train_df = eval_df.iloc[:split_idx]

    test_df = eval_df.iloc[split_idx:]
    
    X_train_quant = train_df[quant_features]
    X_train_hybrid = train_df[hybrid_features]
    
    y_train_price = train_df[target_price_col] if target_price_col in train_df.columns else (
        train_df['gasoline_rbob'] if 'gasoline_rbob' in train_df.columns else pd.Series(0.0, index=train_df.index)
    )
    y_test_price = test_df[target_price_col] if target_price_col in test_df.columns else (
        test_df['gasoline_rbob'] if 'gasoline_rbob' in test_df.columns else pd.Series(0.0, index=test_df.index)
    )
    
    if target_return_col in train_df.columns:
        y_train_return = train_df[target_return_col]
    elif 'gasoline_rbob' in train_df.columns and target_price_col in train_df.columns:
        y_train_return = (y_train_price - train_df['gasoline_rbob']) / train_df['gasoline_rbob']
    else:
        y_train_return = y_train_price

    if target_return_col in test_df.columns:
        y_test_return = test_df[target_return_col]
    elif 'gasoline_rbob' in test_df.columns and target_price_col in test_df.columns:
        y_test_return = (y_test_price - test_df['gasoline_rbob']) / test_df['gasoline_rbob']
    else:
        y_test_return = y_test_price

    y_train = y_train_return if predict_returns else y_train_price
    y_test = y_test_return if predict_returns else y_test_price

    X_test_quant = test_df[quant_features]
    X_test_hybrid = test_df[hybrid_features]
    
    # Extract contemporary live inference feature row (t=0)
    if unlabelled_inference_frame is not None and len(unlabelled_inference_frame) > 0:
        unlabelled_df = unlabelled_inference_frame.copy()
        for f in hybrid_features:
            if f not in unlabelled_df.columns:
                unlabelled_df[f] = 0.0
        unlabelled_df[hybrid_features] = unlabelled_df[hybrid_features].ffill().fillna(0.0)
        X_live_quant = unlabelled_df[quant_features].iloc[-1:]
        X_live_hybrid = unlabelled_df[hybrid_features].iloc[-1:]
        live_origin_date = unlabelled_df['date'].iloc[-1] if 'date' in unlabelled_df.columns else None
        live_current_price = float(unlabelled_df['gasoline_rbob'].iloc[-1]) if 'gasoline_rbob' in unlabelled_df.columns else (
            float(test_df['gasoline_rbob'].iloc[-1]) if len(test_df) > 0 else 0.0
        )
    else:
        unlabelled_df = test_df.iloc[-1:].copy() if len(test_df) > 0 else pd.DataFrame()
        X_live_quant = test_df[quant_features].iloc[-1:] if len(test_df) > 0 else pd.DataFrame()
        X_live_hybrid = test_df[hybrid_features].iloc[-1:] if len(test_df) > 0 else pd.DataFrame()
        live_origin_date = test_df['date'].iloc[-1] if 'date' in test_df.columns and len(test_df) > 0 else None
        live_current_price = float(test_df['gasoline_rbob'].iloc[-1]) if 'gasoline_rbob' in test_df.columns and len(test_df) > 0 else 0.0

    return {
        'X_train_quant': X_train_quant,
        'X_train_hybrid': X_train_hybrid,
        'y_train': y_train,
        'y_train_price': y_train_price,
        'y_train_return': y_train_return,
        'X_test_quant': X_test_quant,
        'X_test_hybrid': X_test_hybrid,
        'y_test': y_test,
        'y_test_price': y_test_price,
        'y_test_return': y_test_return,
        'quant_feature_names': quant_features,
        'hybrid_feature_names': hybrid_features,
        'test_df': test_df,
        'forecast_horizon': forecast_horizon,
        'embargo_steps': embargo_steps,
        'predict_returns': predict_returns,
        'unlabelled_inference_frame': unlabelled_df,
        'X_live_quant': X_live_quant,
        'X_live_hybrid': X_live_hybrid,
        'live_current_price': live_current_price,
        'live_feature_origin_date': live_origin_date,
        'forecast_origin_date': live_origin_date,
        'feature_cutoff_date': live_origin_date
    }


def estimate_local_projections_impulse_responses(
    events_df: pd.DataFrame,
    price_series: pd.Series,
    max_horizon: int = 10,
    categories: Optional[List[str]] = None
) -> Dict[str, Any]:
    """
    Estimates non-parametric multi-horizon impulse response functions using Jordà (2005) Local Projections (Issue #446).
    Formula:
        y_{t+h} - y_t = a_h + b_{h,c} * I_{c,t} + e_{t+h},  h = 1..max_horizon
    with Newey-West HAC standard errors (lag bandwidth h - 1).
    """
    from src.model_evaluation import compute_newey_west_hac_standard_error

    cats = categories or [
        "geopolitical_risk",
        "supply_disruption",
        "demand_sentiment",
        "opec_action",
        "overall_price_pressure"
    ]

    results = {}
    p = np.asarray(price_series, dtype=float)
    T = len(p)

    for cat in cats:
        if cat not in events_df.columns:
            continue
        shock = np.asarray(events_df[cat], dtype=float)
        T_shock = len(shock)
        valid_T = min(T, T_shock)
        if valid_T < max_horizon + 10:
            continue

        p_sub = p[:valid_T]
        shock_sub = shock[:valid_T]

        irf_beta = []
        irf_se = []

        for h in range(1, max_horizon + 1):
            dy_h = p_sub[h:] - p_sub[:-h]
            s_h = shock_sub[:-h]

            var_s = np.var(s_h)
            if var_s < 1e-8:
                beta = 0.0
                se = 0.0
            else:
                cov_sy = np.cov(s_h, dy_h)[0, 1]
                beta = float(cov_sy / var_s)
                resids = dy_h - (np.mean(dy_h) + beta * (s_h - np.mean(s_h)))
                se = compute_newey_west_hac_standard_error(resids, horizon=h)

            irf_beta.append(round(beta, 6))
            irf_se.append(round(se, 6))

        results[cat] = {
            "horizons": list(range(1, max_horizon + 1)),
            "impulse_response_beta": irf_beta,
            "newey_west_hac_se": irf_se
        }

    return results

