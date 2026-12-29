"""
Bitemporal Vintage Store Module (src/vintage_store.py)

Unifies all 21 external data feed snapshots (EIA, CFTC, FERC, NOAA, AQI, USGS, Baker Hughes, Census, etc.)
into the centralized database `data_vintages` table.
Guarantees point-in-time querying, zero lookahead leakage, and data quality classification.
"""

import os
import json
import hashlib
import logging
from datetime import datetime, date, timedelta, timezone
from typing import Dict, Any, Optional, List, Tuple, Union
from src.db.client import get_db

logger = logging.getLogger(__name__)

QUALITY_LIVE = "LIVE"
QUALITY_CACHED = "CACHED"
QUALITY_BENCHMARK = "BENCHMARK"
QUALITY_STALE = "STALE"
QUALITY_SYNTHETIC = "SYNTHETIC"

DEFAULT_ALLOWED_QUALITIES: Tuple[str, ...] = (QUALITY_LIVE, QUALITY_CACHED, QUALITY_BENCHMARK)


def parse_vintage_timestamp(raw: Any) -> Optional[datetime]:
    """
    Parses a stored vintage timestamp (`published_at` / `fetched_at` / `as_of`) into a timezone-aware
    UTC `datetime` (Issue #902). Accepts `datetime`/`date` objects and ISO strings (with `Z`,
    explicit offsets, or naive values treated as UTC; date-only values resolve to midnight UTC).
    Returns `None` for missing or malformed values so callers can fail closed.
    """
    if raw is None or isinstance(raw, bool):
        return None
    try:
        if isinstance(raw, datetime):
            dt = raw
        elif isinstance(raw, date):
            dt = datetime(raw.year, raw.month, raw.day)
        else:
            text = str(raw).strip()
            if not text:
                return None
            if text.endswith(("Z", "z")):
                text = text[:-1] + "+00:00"
            dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _same_revision_value(a: Any, b: Any, tol: float = 1e-9) -> bool:
    """Compares two revision values (numeric within `tol`, else strict equality)."""
    try:
        return abs(float(a) - float(b)) <= tol
    except (TypeError, ValueError):
        return a == b


class VintageStore:
    """
    Standardized Bitemporal Vintage Store.
    """

    def __init__(self, db=None):
        self.db = db or get_db()

    def generate_vintage_id(self, feed: str, entity: str, obs_date: str, published_at: str) -> str:
        """Generates deterministic SHA-256 primary key for observation vintage."""
        raw = f"{feed.strip().lower()}_{entity.strip().lower()}_{obs_date.strip()}_{published_at.strip()}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    def record_observation(
        self,
        feed: str,
        entity: str,
        obs_date: Union[str, date, datetime],
        values: Dict[str, Any],
        published_at: Optional[Union[str, datetime]] = None,
        fetched_at: Optional[Union[str, datetime]] = None,
        quality: str = QUALITY_LIVE
    ) -> str:
        """
        Records or updates an observation vintage in the database.
        """
        obs_str = obs_date.strftime("%Y-%m-%d") if isinstance(obs_date, (date, datetime)) else str(obs_date)[:10]
        
        now_utc = datetime.now(timezone.utc).isoformat()
        pub_str = published_at.isoformat() if isinstance(published_at, datetime) else (str(published_at) if published_at else now_utc)
        fetch_str = fetched_at.isoformat() if isinstance(fetched_at, datetime) else (str(fetched_at) if fetched_at else now_utc)

        v_id = self.generate_vintage_id(feed, entity, obs_str, pub_str)
        values_json = json.dumps(values)

        sql = """
        INSERT INTO data_vintages (vintage_id, feed, entity, obs_date, published_at, fetched_at, quality, values_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(vintage_id) DO UPDATE SET
            values_json = excluded.values_json,
            fetched_at = excluded.fetched_at,
            quality = excluded.quality;
        """
        self.db.execute(sql, (v_id, feed, entity, obs_str, pub_str, fetch_str, quality, values_json))
        return v_id

    def get_revisions(
        self,
        feed: str,
        entity: str,
        obs_date: Optional[Union[str, date, datetime]] = None,
        allow_quality: Tuple[str, ...] = DEFAULT_ALLOWED_QUALITIES,
    ) -> List[Dict[str, Any]]:
        """
        Returns every recorded revision for `(feed, entity[, obs_date])` as dicts with `vintage_id`,
        `obs_date`, `published_at`, `fetched_at`, `quality`, and parsed `values`, sorted by
        `(obs_date, parsed published_at, parsed fetched_at)` (Issue #902). Rows with malformed
        `values_json` or unparseable `published_at` are skipped (fail closed).
        """
        placeholders = ",".join(["?"] * len(allow_quality))
        params: List[Any] = [feed, entity]
        obs_clause = ""
        if obs_date is not None:
            obs_str = obs_date.strftime("%Y-%m-%d") if isinstance(obs_date, (date, datetime)) else str(obs_date)[:10]
            obs_clause = " AND obs_date = ?"
            params.append(obs_str)
        params.extend(allow_quality)
        sql = (
            "SELECT vintage_id, obs_date, published_at, fetched_at, quality, values_json "
            "FROM data_vintages WHERE feed = ? AND entity = ?"
            f"{obs_clause} AND quality IN ({placeholders})"
        )
        rows = self.db.execute(sql, tuple(params)) or []
        out: List[Tuple[str, datetime, datetime, Dict[str, Any]]] = []
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        for r in rows:
            pub_dt = parse_vintage_timestamp(r.get("published_at"))
            if pub_dt is None:
                continue
            try:
                vals = json.loads(r["values_json"]) if isinstance(r.get("values_json"), str) else r.get("values_json")
            except Exception:
                continue
            if not isinstance(vals, dict):
                continue
            fetch_dt = parse_vintage_timestamp(r.get("fetched_at")) or epoch
            out.append((
                str(r.get("obs_date", ""))[:10],
                pub_dt,
                fetch_dt,
                {
                    "vintage_id": r.get("vintage_id"),
                    "obs_date": str(r.get("obs_date", ""))[:10],
                    "published_at": r.get("published_at"),
                    "fetched_at": r.get("fetched_at"),
                    "quality": r.get("quality"),
                    "values": vals,
                },
            ))
        out.sort(key=lambda item: (item[0], item[1], item[2]))
        return [item[3] for item in out]

    def record_revision(
        self,
        feed: str,
        entity: str,
        obs_date: Union[str, date, datetime],
        values: Dict[str, Any],
        published_at: Optional[Union[str, datetime]] = None,
        fetched_at: Optional[Union[str, datetime]] = None,
        quality: str = QUALITY_LIVE,
        value_key: str = "price",
    ) -> str:
        """
        Provenance-checked, non-destructive multi-revision persistence keyed by
        `(feed, entity, obs_date, published_at)` (Issue #902).

        `values` is the value currently served upstream for `obs_date`, whose original publication
        stamp is `published_at`, observed at `fetched_at` (default: now).

        - First sighting of `obs_date`: inserted at its stated `published_at`.
        - Replays matching the latest recorded revision's `values[value_key]` are idempotent
          no-ops: no row is rewritten and `fetched_at` is not bumped, so point-in-time
          availability never moves.
        - A different value (e.g. EIA API v2 re-serving a revised survey under its original
          scheduled release stamp) never overwrites an earlier revision. It is appended as a new
          revision stamped `max(published_at, fetched_at or now, latest recorded published_at + 1us)`,
          so queries at any earlier `as_of` keep returning the earlier value. Callers importing
          genuine historical revision timestamps should pass `fetched_at` explicitly.

        Returns the `vintage_id` of the effective (existing or newly recorded) revision.
        """
        obs_str = obs_date.strftime("%Y-%m-%d") if isinstance(obs_date, (date, datetime)) else str(obs_date)[:10]
        now_dt = datetime.now(timezone.utc)
        detected_dt = parse_vintage_timestamp(fetched_at) or now_dt
        pub_dt = parse_vintage_timestamp(published_at) or detected_dt
        new_val = values.get(value_key) if isinstance(values, dict) else None

        existing = self.get_revisions(feed, entity, obs_str)
        restamped = False
        if existing:
            latest = existing[-1]
            if _same_revision_value(latest["values"].get(value_key), new_val):
                return str(latest["vintage_id"])
            latest_pub = parse_vintage_timestamp(latest["published_at"])
            new_pub = max(pub_dt, detected_dt)
            if latest_pub is not None and new_pub <= latest_pub:
                new_pub = latest_pub + timedelta(microseconds=1)
            restamped = new_pub != pub_dt
            pub_dt = new_pub

        if restamped or published_at is None:
            pub_arg: Union[str, datetime] = pub_dt.isoformat()
        else:
            # Preserve the caller's exact string so deterministic vintage ids stay stable.
            pub_arg = published_at
        return self.record_observation(
            feed=feed,
            entity=entity,
            obs_date=obs_str,
            values=values,
            published_at=pub_arg,
            fetched_at=fetched_at if fetched_at is not None else detected_dt.isoformat(),
            quality=quality,
        )

    def query_series_as_of(
        self,
        feed: str,
        entity: str,
        as_of_time: Optional[Union[str, datetime]] = None,
        value_key: str = "price",
        allow_quality: Tuple[str, ...] = DEFAULT_ALLOWED_QUALITIES,
    ) -> Dict[str, Dict[str, Any]]:
        """
        Truncation-invariant point-in-time series query over the multi-revision cube (Issue #902).

        Resolves every `obs_date` to its latest revision whose parsed `published_at <= as_of_time`
        (default: now). Observation dates with no revision published by `as_of_time` are absent.
        Returns `obs_date -> {"value", "published_at", "quality", "vintage_id"}`.
        """
        as_of_dt = parse_vintage_timestamp(as_of_time) if as_of_time is not None else datetime.now(timezone.utc)
        if as_of_dt is None:
            return {}
        resolved: Dict[str, Dict[str, Any]] = {}
        for r in self.get_revisions(feed, entity, allow_quality=allow_quality):
            pub_dt = parse_vintage_timestamp(r["published_at"])
            if pub_dt is None or pub_dt > as_of_dt or value_key not in r["values"]:
                continue
            resolved[r["obs_date"]] = {
                "value": r["values"][value_key],
                "published_at": r["published_at"],
                "quality": r["quality"],
                "vintage_id": r["vintage_id"],
            }
        return resolved

    def query_as_of(
        self,
        feed: str,
        entity: str,
        target_date: Union[str, date, datetime],
        as_of_time: Optional[Union[str, datetime]] = None,
        allow_quality: Tuple[str, ...] = (QUALITY_LIVE, QUALITY_CACHED, QUALITY_BENCHMARK),
        publication_lag_days: int = 0
    ) -> Optional[Dict[str, Any]]:
        """
        Point-in-Time Query: Returns the most recent observation state published on or before as_of_time
        for the given observation date.
        """
        target_str = target_date.strftime("%Y-%m-%d") if isinstance(target_date, (date, datetime)) else str(target_date)[:10]
        
        now_utc = datetime.now(timezone.utc).isoformat()
        as_of_str = as_of_time.isoformat() if isinstance(as_of_time, datetime) else (str(as_of_time) if as_of_time else now_utc)

        # Apply publication lag if configured
        if publication_lag_days > 0 and as_of_time:
            if isinstance(as_of_time, str):
                try:
                    dt = datetime.fromisoformat(as_of_time.replace("Z", "+00:00"))
                    as_of_str = (dt - timedelta(days=publication_lag_days)).isoformat()
                except Exception:
                    pass
            elif isinstance(as_of_time, datetime):
                as_of_str = (as_of_time - timedelta(days=publication_lag_days)).isoformat()

        placeholders = ",".join(["?"] * len(allow_quality))
        sql = f"""
        SELECT values_json, quality, published_at, obs_date
        FROM data_vintages
        WHERE feed = ?
          AND entity = ?
          AND obs_date <= ?
          AND published_at <= ?
          AND quality IN ({placeholders})
        ORDER BY obs_date DESC, published_at DESC
        LIMIT 1;
        """
        params = [feed, entity, target_str, as_of_str] + list(allow_quality)
        rows = self.db.execute(sql, tuple(params))
        if not rows:
            return None

        row = rows[0]
        try:
            val_dict = json.loads(row["values_json"])
            if isinstance(val_dict, dict):
                val_dict["_provenance_quality"] = row["quality"]
                val_dict["_provenance_published_at"] = row["published_at"]
                val_dict["_provenance_obs_date"] = row["obs_date"]
            return val_dict
        except Exception as e:
            logger.error(f"Failed to parse vintage values_json: {e}")
            return None

    def get_all_vintages(self, feed: str, entity: Optional[str] = None) -> List[Dict[str, Any]]:
        """Returns all recorded vintages for a feed."""
        if entity:
            sql = "SELECT * FROM data_vintages WHERE feed = ? AND entity = ? ORDER BY obs_date ASC;"
            return self.db.execute(sql, (feed, entity))
        sql = "SELECT * FROM data_vintages WHERE feed = ? ORDER BY obs_date ASC;"
        return self.db.execute(sql, (feed,))


_DEFAULT_STORE: Optional[VintageStore] = None


def get_vintage_store(db=None) -> VintageStore:
    """Returns or lazily initializes the default VintageStore singleton."""
    global _DEFAULT_STORE
    if db is not None:
        return VintageStore(db=db)
    if _DEFAULT_STORE is None:
        _DEFAULT_STORE = VintageStore()
    return _DEFAULT_STORE


class _LazyVintageStoreProxy:
    """Transparent proxy that defers VintageStore initialization until first attribute access."""
    def __getattr__(self, name: str):
        return getattr(get_vintage_store(), name)


# Backward-compatible lazy singleton
vintage_store: VintageStore = _LazyVintageStoreProxy()  # type: ignore
