"""
Google WeatherNext 3 (BigQuery) Probabilistic Forecast Connector (src/weathernext.py)

Ingests forward-looking 1D-5D (24h-120h) ensemble weather forecast quantiles from
Google DeepMind's WeatherNext 3 BigQuery Analytics Hub table
(`weathernext_3_0_0_0p1deg`) for U.S. refining/production corridors and all
Midgley metro hubs (`REGIONAL_SPECS`).

Terms of Use & Compliance:
- Real-Time Experimental Data (< 1h old and future): governed by the GDM
  Real-Time Weather Forecasting Experimental Data Terms of Use
  (https://storage.googleapis.com/weathernext-public/terms-of-use.pdf).
- Historic Data (>= 1h old): licensed under CC BY 4.0.
- Non-Retrievable VAS Guardrail: Only bounded, derived meteorological risk
  indicators are persisted internally for model feature engineering. Raw
  WeatherNext forecast grids/temperatures/winds must never be exposed in public
  HTML dashboards or open APIs.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from src.connector_telemetry import log_connector_event
from src.lookup_cache import global_cache

logger = logging.getLogger("midgley.weathernext")

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
WEATHERNEXT_VINTAGES_FILE = os.path.join(DATA_DIR, "weathernext_vintages.json")

DEFAULT_BQ_PROJECT = "midgley"
DEFAULT_BQ_DATASET = "weathernext_3"
DEFAULT_BQ_TABLE = "weathernext_3_0_0_0p1deg"
# BigQuery validates maximum_bytes_billed against pre-clustering partition upper bounds
# (~755 GB for a completed 24-hour 0.1deg day partition), whereas actual clustered
# execution with OR-ed ST_DWITHIN predicates bills ~450 MB.
# 1.5 TB blocks multi-day / 630 TB runaway scans while allowing single-day clustered runs.
DEFAULT_MAX_BYTES_BILLED = 1_500_000_000_000
SYNOPTIC_CACHE_TTL_SECONDS = 6 * 3600  # 6 hours aligned with 00/06/12/18Z synoptic runs
LIVE_VINTAGE_CACHE_KEY = "weathernext:v3:live_vintages"
LIVE_VINTAGE_CACHE_TTL_SECONDS = 7 * 24 * 3600  # 7 days in D1 / global_cache until CC BY 4.0 maturity
CC_BY_MATURITY_HOURS = 121  # 120h max forecast horizon + 1h historic CC BY 4.0 threshold
HUB_SEARCH_RADIUS_METERS = 15_000.0

WEATHERNEXT_ATTRIBUTION_NOTICE = (
    "© 2024-6 Google LLC, whose machine learning models were used to create the "
    "experimental data made available under the following licence terms "
    "https://storage.googleapis.com/weathernext-public/terms-of-use.pdf. "
    "This data is intended for experimental modelling only and is not intended, "
    "validated, or approved for real world use."
)

# Core U.S. refining & upstream production corridors (supply-side risk)
CORE_REFINING_CORRIDORS: Dict[str, Dict[str, Any]] = {
    "baytown_houston": {
        "name": "Houston Ship Channel / Baytown Refining Complex (PADD 3)",
        "lat": 29.7604,
        "lon": -95.1500,
        "padd": "PADD 3",
        "region_key": "Houston_TX",
    },
    "port_arthur_beaumont": {
        "name": "Port Arthur / Beaumont Refining Complex (PADD 3)",
        "lat": 29.9500,
        "lon": -94.0000,
        "padd": "PADD 3",
        "region_key": "Houston_TX",
    },
    "garyville_norco_baton_rouge": {
        "name": "Louisiana Mississippi River Refining Corridor (PADD 3)",
        "lat": 30.2500,
        "lon": -90.8500,
        "padd": "PADD 3",
        "region_key": "National",
    },
    "permian_midland": {
        "name": "Permian Basin Production Hub (Midland, TX)",
        "lat": 31.9973,
        "lon": -102.0779,
        "padd": "PADD 3",
        "region_key": "National",
    },
    "west_tulsa_cushing": {
        "name": "Tulsa Refining & Cushing Storage Hub (PADD 2)",
        "lat": 36.0500,
        "lon": -96.3500,
        "padd": "PADD 2",
        "region_key": "Tulsa_OK",
    },
    "catlettsburg_ohio_valley": {
        "name": "Catlettsburg / Ohio Valley Refining Complex (PADD 2)",
        "lat": 38.4000,
        "lon": -82.5800,
        "padd": "PADD 2",
        "region_key": "Cincinnati_OH",
    },
    "delaware_city_delmarva": {
        "name": "Delaware City / PADD 1B Refining Complex",
        "lat": 39.5800,
        "lon": -75.6000,
        "padd": "PADD 1B",
        "region_key": "Newark_DE",
    },
    "richmond_martinez_bay_area": {
        "name": "SF Bay Area Richmond / Martinez Refining Complex (PADD 5)",
        "lat": 37.9500,
        "lon": -122.2500,
        "padd": "PADD 5",
        "region_key": "BayArea_CA",
    },
}

DEFAULT_ZERO_FEATURES: Dict[str, float] = {
    "wn_forecast_hdd_5d_mean": 0.0,
    "wn_forecast_cdd_5d_mean": 0.0,
    "wn_freeze_tail_risk_5d": 0.0,
    "wn_temp_spread_5d": 0.0,
    "wn_wind_tail_risk_5d": 0.0,
    "wn_precip_tail_risk_5d": 0.0,
    "wn_data_available": 0.0,
}


def kelvin_to_fahrenheit(temp_k: Optional[float]) -> Optional[float]:
    """Converts Kelvin temperature to degrees Fahrenheit."""
    if temp_k is None:
        return None
    return (float(temp_k) - 273.15) * 9.0 / 5.0 + 32.0


def build_unified_hub_registry() -> Dict[str, Dict[str, Any]]:
    """
    Returns all target coordinate hubs combining core refining corridors and
    all metro hubs declared in src/locations/specs.py (REGIONAL_SPECS).
    """
    hubs: Dict[str, Dict[str, Any]] = dict(CORE_REFINING_CORRIDORS)
    try:
        from src.locations.specs import REGIONAL_SPECS

        for slug, spec in REGIONAL_SPECS.items():
            if spec.latitude == 0.0 and spec.longitude == 0.0:
                continue
            hubs[spec.region_key] = {
                "name": spec.display_name,
                "lat": float(spec.latitude),
                "lon": float(spec.longitude),
                "padd": spec.padd,
                "region_key": spec.region_key,
                "slug": slug,
            }
    except Exception as e:
        logger.debug(f"Could not load REGIONAL_SPECS for WeatherNext hubs: {e}")
    return hubs


def compute_derived_risk_features(
    mean_temp_k: Optional[float],
    min_p10_temp_k: Optional[float],
    mean_p10_temp_k: Optional[float],
    mean_p90_temp_k: Optional[float],
    max_wind_100m_p90_ms: Optional[float],
    max_precip_1hr_p90_m: Optional[float],
    hard_freeze_threshold_f: float = 20.0,
) -> Dict[str, float]:
    """
    Transforms aggregated WeatherNext 3 24h-120h forecast quantiles into
    bounded, non-retrievable derived risk features suitable for ML modeling.
    """
    if mean_temp_k is None:
        return dict(DEFAULT_ZERO_FEATURES)

    mean_temp_f = kelvin_to_fahrenheit(mean_temp_k)
    min_p10_f = kelvin_to_fahrenheit(min_p10_temp_k)
    mean_p10_f = kelvin_to_fahrenheit(mean_p10_temp_k)
    mean_p90_f = kelvin_to_fahrenheit(mean_p90_temp_k)

    hdd_mean = max(0.0, 65.0 - float(mean_temp_f))
    cdd_mean = max(0.0, float(mean_temp_f) - 65.0)

    # Tail freeze severity relative to region-specific hard-freeze threshold
    if min_p10_f is not None and min_p10_f < hard_freeze_threshold_f:
        freeze_tail = min(1.0, max(0.0, (hard_freeze_threshold_f - min_p10_f) / 20.0))
    else:
        freeze_tail = 0.0

    # Ensemble temperature uncertainty spread (p90 - p10 in degrees F)
    if mean_p90_f is not None and mean_p10_f is not None:
        temp_spread = max(0.0, float(mean_p90_f) - float(mean_p10_f))
    else:
        temp_spread = 0.0

    # 100m tail wind disruption risk (15 m/s gale onset -> 40 m/s hurricane force)
    if max_wind_100m_p90_ms is not None:
        wind_tail = min(1.0, max(0.0, (float(max_wind_100m_p90_ms) - 15.0) / 25.0))
    else:
        wind_tail = 0.0

    # 1hr tail precipitation disruption risk (meters/hr -> mm/hr; 25 mm/hr heavy storm)
    if max_precip_1hr_p90_m is not None:
        precip_mm_hr = max(0.0, float(max_precip_1hr_p90_m) * 1000.0)
        precip_tail = min(1.0, precip_mm_hr / 25.0)
    else:
        precip_tail = 0.0

    return {
        "wn_forecast_hdd_5d_mean": round(hdd_mean, 4),
        "wn_forecast_cdd_5d_mean": round(cdd_mean, 4),
        "wn_freeze_tail_risk_5d": round(freeze_tail, 4),
        "wn_temp_spread_5d": round(temp_spread, 4),
        "wn_wind_tail_risk_5d": round(wind_tail, 4),
        "wn_precip_tail_risk_5d": round(precip_tail, 4),
        "wn_data_available": 1.0,
    }


def _atomic_write_json(filepath: str, payload: Any) -> None:
    """Atomically writes JSON using a staged temp file + flush + fsync + replace."""
    parent_dir = os.path.dirname(os.path.abspath(filepath))
    os.makedirs(parent_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".weathernext_", suffix=".tmp", dir=parent_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, filepath)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


class WeatherNextConnector:
    """
    Cache-first, point-in-time-safe BigQuery connector for Google WeatherNext 3.
    """

    def __init__(
        self,
        project_id: Optional[str] = None,
        dataset_id: Optional[str] = None,
        table_id: Optional[str] = None,
        max_bytes_billed: Optional[int] = None,
        vintages_path: Optional[str] = None,
        bq_client: Any = None,
    ) -> None:
        self.project_id = project_id or os.environ.get("WEATHERNEXT_BQ_PROJECT", DEFAULT_BQ_PROJECT)
        self.dataset_id = dataset_id or os.environ.get("WEATHERNEXT_BQ_DATASET", DEFAULT_BQ_DATASET)
        self.table_id = table_id or os.environ.get("WEATHERNEXT_BQ_TABLE", DEFAULT_BQ_TABLE)
        self.max_bytes_billed = int(
            max_bytes_billed
            if max_bytes_billed is not None
            else os.environ.get("WEATHERNEXT_MAX_BYTES_BILLED", DEFAULT_MAX_BYTES_BILLED)
        )
        self.vintages_path = vintages_path or WEATHERNEXT_VINTAGES_FILE
        self._bq_client = bq_client

    @property
    def fully_qualified_table(self) -> str:
        return f"{self.project_id}.{self.dataset_id}.{self.table_id}"

    @staticmethod
    def is_enabled() -> bool:
        raw = os.environ.get("WEATHERNEXT_ENABLED", "1").strip().lower()
        return raw not in {"0", "false", "no", "off"}

    def _get_bigquery_client(self) -> Tuple[Any, Optional[str]]:
        """Lazily instantiates a BigQuery client using ADC or service-account credentials."""
        if self._bq_client is not None:
            return self._bq_client, None

        try:
            from google.cloud import bigquery  # type: ignore
        except ImportError:
            return None, "UNAVAILABLE_NO_CLIENT"

        try:
            client = bigquery.Client(project=self.project_id)
            self._bq_client = client
            return client, None
        except Exception as e:
            logger.info(f"WeatherNext BigQuery credentials unavailable: {e}")
            return None, "UNAVAILABLE_NO_CREDENTIALS"

    @staticmethod
    def _synoptic_cache_bucket(now_utc: Optional[datetime] = None) -> str:
        ts = now_utc or datetime.now(timezone.utc)
        synoptic_hour = (ts.hour // 6) * 6
        return ts.strftime(f"%Y-%m-%d-{synoptic_hour:02d}")

    @staticmethod
    def _candidate_synoptic_init_times(now_utc: Optional[datetime] = None) -> List[datetime]:
        """
        Returns deterministic 6-hourly synoptic init_time candidates (00/06/12/18Z)
        in descending order starting from (now_utc - 4h) so no separate table scan
        is needed to discover the latest published synoptic partition.
        """
        ref = (now_utc or datetime.now(timezone.utc)) - timedelta(hours=4)
        latest_slot = ref.replace(hour=(ref.hour // 6) * 6, minute=0, second=0, microsecond=0)
        return [latest_slot - timedelta(hours=6 * i) for i in range(3)]

    def _build_batched_synoptic_query(
        self,
        init_dt: datetime,
        hub_registry: Dict[str, Dict[str, Any]],
    ) -> str:
        """
        Builds a single statically partition-pruned and spatially cluster-pruned
        BigQuery SQL query aggregating 24h-120h (1D-5D) forecast quantiles across all hubs.
        Uses explicit OR-ed ST_DWITHIN(t.geography, ST_GEOGPOINT(lon, lat), radius)
        predicates and a CASE hub mapper (avoiding MULTIPOINT bounding-box wraparound
        across Guam/Hawaii/CONUS and avoiding JOIN overhead).
        """
        table_ref = f"`{self.fully_qualified_table}`"
        ts_literal = init_dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        sorted_hubs = sorted(hub_registry.items())
        when_clauses = "\n                ".join(
            f"WHEN ST_DWITHIN(t.geography, ST_GEOGPOINT({float(meta['lon'])}, {float(meta['lat'])}), {HUB_SEARCH_RADIUS_METERS}) THEN '{hub_id}'"
            for hub_id, meta in sorted_hubs
        )
        or_predicates = "\n            OR ".join(
            f"ST_DWITHIN(t.geography, ST_GEOGPOINT({float(meta['lon'])}, {float(meta['lat'])}), {HUB_SEARCH_RADIUS_METERS})"
            for _, meta in sorted_hubs
        )

        return f"""
        SELECT
            t.init_time,
            CASE
                {when_clauses}
            END AS hub_id,
            AVG(f.temperature_2m_mean) AS mean_temp_k,
            MIN(f.temperature_2m_p10) AS min_p10_temp_k,
            AVG(f.temperature_2m_p10) AS mean_p10_temp_k,
            AVG(f.temperature_2m_p90) AS mean_p90_temp_k,
            MAX(f.wind_speed_100m_p90) AS max_wind_100m_p90_ms,
            MAX(f.total_precipitation_1hr_p90) AS max_precip_1hr_p90_m
        FROM {table_ref} AS t,
        UNNEST(t.forecast) AS f
        WHERE t.init_time = TIMESTAMP('{ts_literal}')
          AND (
            {or_predicates}
          )
          AND f.hours BETWEEN 24 AND 120
        GROUP BY t.init_time, hub_id
        HAVING hub_id IS NOT NULL
        """

    def _get_hard_freeze_threshold(self, region_key: str) -> float:
        try:
            from src.noaa_weather import get_hub_hard_freeze_threshold_f

            return float(get_hub_hard_freeze_threshold_f(region_key))
        except Exception:
            return 20.0

    def _rows_to_hub_features(
        self,
        rows: List[Any],
        hub_registry: Dict[str, Dict[str, Any]],
    ) -> Tuple[Optional[str], Dict[str, Dict[str, float]]]:
        init_time_iso: Optional[str] = None
        hub_features: Dict[str, Dict[str, float]] = {}

        for row in rows:
            row_dict = dict(row) if not isinstance(row, dict) else row
            raw_init = row_dict.get("init_time")
            if raw_init is not None and init_time_iso is None:
                if isinstance(raw_init, datetime):
                    init_time_iso = raw_init.astimezone(timezone.utc).isoformat()
                else:
                    init_time_iso = str(raw_init)

            hub_id = str(row_dict.get("hub_id", "")).strip()
            if not hub_id:
                continue

            region_key = hub_registry.get(hub_id, {}).get("region_key", hub_id)
            thresh_f = self._get_hard_freeze_threshold(region_key)

            hub_features[hub_id] = compute_derived_risk_features(
                mean_temp_k=row_dict.get("mean_temp_k"),
                min_p10_temp_k=row_dict.get("min_p10_temp_k"),
                mean_p10_temp_k=row_dict.get("mean_p10_temp_k"),
                mean_p90_temp_k=row_dict.get("mean_p90_temp_k"),
                max_wind_100m_p90_ms=row_dict.get("max_wind_100m_p90_ms"),
                max_precip_1hr_p90_m=row_dict.get("max_precip_1hr_p90_m"),
                hard_freeze_threshold_f=thresh_f,
            )

        return init_time_iso, hub_features

    def fetch_all_hubs(self, target_init_time: Optional[str] = None) -> Dict[str, Any]:
        """
        Fetches 1D-5D WeatherNext 3 derived risk features for all refining
        corridors and regional metro hubs in a single batched BigQuery query.
        """
        if os.environ.get("TESTING") == "1" and self._bq_client is None:
            return {
                "status": "TEST_SUPPRESSED",
                "init_time": None,
                "hubs": {},
                "bytes_processed": 0,
            }

        if not self.is_enabled():
            return {
                "status": "DISABLED",
                "init_time": None,
                "hubs": {},
                "bytes_processed": 0,
            }

        cache_bucket = target_init_time or self._synoptic_cache_bucket()
        cache_key = f"weathernext:v3:synoptic:{cache_bucket}"
        cached = global_cache.get(cache_key)
        if isinstance(cached, dict) and cached.get("hubs"):
            log_connector_event(
                "WeatherNext_3_BQ",
                target=self.fully_qualified_table,
                status="CACHED",
                latency_ms=0.0,
                details=f"cache_key={cache_key}",
            )
            return cached

        client, err_status = self._get_bigquery_client()
        if client is None:
            log_connector_event(
                "WeatherNext_3_BQ",
                target=self.fully_qualified_table,
                status=err_status or "UNAVAILABLE",
                latency_ms=0.0,
                details="BigQuery client or GCP ADC credentials not available",
            )
            return {
                "status": err_status or "UNAVAILABLE",
                "init_time": None,
                "hubs": {},
                "bytes_processed": 0,
            }

        hub_registry = build_unified_hub_registry()
        t0 = time.monotonic()

        if target_init_time:
            parsed = datetime.fromisoformat(
                str(target_init_time).replace(" UTC", "+00:00").replace("Z", "+00:00")
            )
            candidate_dts = [
                parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
            ]
        else:
            candidate_dts = self._candidate_synoptic_init_times()

        try:
            from google.cloud import bigquery  # type: ignore

            job_config = bigquery.QueryJobConfig(
                maximum_bytes_billed=self.max_bytes_billed,
            )
        except ImportError:
            # Allows unit tests with injected mock bq_client without google-cloud-bigquery installed
            job_config = {
                "maximum_bytes_billed": self.max_bytes_billed,
            }

        try:
            rows: List[Any] = []
            bytes_processed = 0
            for cand_dt in candidate_dts:
                sql = self._build_batched_synoptic_query(cand_dt, hub_registry)
                job = client.query(sql, job_config=job_config)
                rows = list(job.result())
                bytes_processed += int(getattr(job, "total_bytes_processed", 0) or 0)
                if rows:
                    break
            latency_ms = (time.monotonic() - t0) * 1000.0
            init_time_iso, hub_features = self._rows_to_hub_features(rows, hub_registry)

            payload: Dict[str, Any] = {
                "status": "LIVE" if hub_features else "EMPTY",
                "init_time": init_time_iso,
                "as_of": init_time_iso,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "bytes_processed": bytes_processed,
                "source": f"Google BigQuery ({self.fully_qualified_table})",
                "hubs": hub_features,
            }

            if hub_features:
                global_cache.set(cache_key, payload, ttl_seconds=SYNOPTIC_CACHE_TTL_SECONDS)
                self.save_vintage_record(payload)

            log_connector_event(
                "WeatherNext_3_BQ",
                target=self.fully_qualified_table,
                status="SUCCESS" if hub_features else "EMPTY",
                latency_ms=latency_ms,
                details=f"init_time={init_time_iso} hubs={len(hub_features)} bytes={bytes_processed}",
            )
            return payload
        except Exception as e:
            latency_ms = (time.monotonic() - t0) * 1000.0
            logger.warning(f"WeatherNext BigQuery query failed: {e}")
            log_connector_event(
                "WeatherNext_3_BQ",
                target=self.fully_qualified_table,
                status="ERROR",
                latency_ms=latency_ms,
                details=str(e)[:200],
            )
            return {
                "status": "ERROR",
                "init_time": None,
                "hubs": {},
                "bytes_processed": 0,
                "error": str(e),
            }

    def fetch_hub_forecast_features(self, region: str = "National") -> Dict[str, float]:
        """
        Returns the 7 derived WeatherNext 3 1D-5D risk features for a given
        Midgley region key (reusing the cached single-batch pull across regions).
        """
        batch = self.fetch_all_hubs()
        hubs = batch.get("hubs") or {}
        if not hubs:
            return dict(DEFAULT_ZERO_FEATURES)

        if region in hubs:
            return dict(hubs[region])

        # Fall back to the primary Gulf Coast refining benchmark for National / unmapped hubs
        for fallback_key in ("baytown_houston", "garyville_norco_baton_rouge"):
            if fallback_key in hubs:
                return dict(hubs[fallback_key])

        return dict(DEFAULT_ZERO_FEATURES)

    @staticmethod
    def is_mature_cc_by_vintage(init_time_iso: str, now_utc: Optional[datetime] = None) -> bool:
        """
        Returns True only when all 24h-120h forecast valid times from init_time_iso
        are >= 1 hour in the past (i.e. init_time <= now_utc - 121h), making the
        vintage legally Historic CC BY 4.0 and safe to persist in git-tracked data/.
        """
        try:
            ref = now_utc or datetime.now(timezone.utc)
            init_dt = datetime.fromisoformat(str(init_time_iso).replace(" UTC", "+00:00").replace("Z", "+00:00"))
            if init_dt.tzinfo is None:
                init_dt = init_dt.replace(tzinfo=timezone.utc)
            return init_dt <= (ref - timedelta(hours=CC_BY_MATURITY_HOURS))
        except ValueError:
            return False

    def save_vintage_record(
        self,
        payload: Dict[str, Any],
        filepath: Optional[str] = None,
        now_utc: Optional[datetime] = None,
    ) -> bool:
        """
        Routes bitemporal WeatherNext vintage snapshots by ToU maturity:
        - Mature snapshots (>= 121h old -> CC BY 4.0): atomically persisted to
          data/weathernext_vintages.json (safe for git tracking).
        - Immature live snapshots (< 121h old -> Real-Time ToU): persisted ONLY
          to global_cache (Cloudflare D1 / SQLite) under LIVE_VINTAGE_CACHE_KEY,
          never written to git-tracked data/. Matured entries in global_cache
          automatically graduate to disk on subsequent runs.
        """
        init_time_iso = payload.get("init_time") or payload.get("as_of")
        hubs = payload.get("hubs") or {}
        if not init_time_iso or not hubs:
            return False

        ref_now = now_utc or datetime.now(timezone.utc)
        obs_date = str(init_time_iso)[:10]
        national_summary = hubs.get("baytown_houston") or next(iter(hubs.values()))
        new_entry = {
            "date": obs_date,
            "as_of": str(init_time_iso),
            "fetched_at": payload.get("fetched_at") or ref_now.isoformat(),
            "source": payload.get("source", f"Google BigQuery ({self.fully_qualified_table})"),
            "data": dict(national_summary),
            "hubs": hubs,
        }

        # Check live D1/global_cache buffer and separate newly matured entries
        live_records: List[Dict[str, Any]] = []
        cached_live = global_cache.get(LIVE_VINTAGE_CACHE_KEY)
        if isinstance(cached_live, dict) and isinstance(cached_live.get("records"), list):
            live_records = list(cached_live["records"])

        mature_to_persist: List[Dict[str, Any]] = []
        remaining_live: List[Dict[str, Any]] = []

        # Upsert new_entry into the appropriate bucket
        all_candidates = [
            rec
            for rec in live_records
            if not (rec.get("date") == obs_date and rec.get("as_of") == str(init_time_iso))
        ]
        all_candidates.append(new_entry)

        for rec in all_candidates:
            rec_as_of = str(rec.get("as_of", ""))
            if self.is_mature_cc_by_vintage(rec_as_of, now_utc=ref_now):
                mature_to_persist.append(rec)
            else:
                remaining_live.append(rec)

        remaining_live.sort(key=lambda r: (str(r.get("date", "")), str(r.get("as_of", ""))))
        global_cache.set(
            LIVE_VINTAGE_CACHE_KEY,
            {"records": remaining_live},
            ttl_seconds=LIVE_VINTAGE_CACHE_TTL_SECONDS,
        )

        if not mature_to_persist:
            return False

        target_path = filepath or self.vintages_path
        if os.environ.get("TESTING") == "1" and os.path.abspath(target_path) == os.path.abspath(
            WEATHERNEXT_VINTAGES_FILE
        ):
            return False

        existing: List[Dict[str, Any]] = []
        if os.path.exists(target_path):
            try:
                with open(target_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, list):
                        existing = loaded
            except Exception as e:
                logger.warning(f"Could not read existing WeatherNext vintages: {e}")

        mature_keys = {(str(r.get("date", "")), str(r.get("as_of", ""))) for r in mature_to_persist}
        deduped = [
            rec
            for rec in existing
            if (str(rec.get("date", "")), str(rec.get("as_of", ""))) not in mature_keys
        ]
        deduped.extend(mature_to_persist)
        deduped.sort(key=lambda r: (str(r.get("date", "")), str(r.get("as_of", ""))))

        _atomic_write_json(target_path, deduped)
        return True

    def get_vintages_as_of(
        self,
        region: str = "National",
        as_of_cutoff: Optional[str] = None,
        filepath: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Loads point-in-time WeatherNext vintage records strictly filtered by
        as_of <= as_of_cutoff for the requested region, merging mature CC BY 4.0
        records on disk with recent live (< 5D) snapshots from global_cache / D1.
        """
        records: List[Dict[str, Any]] = []
        target_path = filepath or self.vintages_path
        if os.path.exists(target_path):
            try:
                with open(target_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, list):
                        records.extend(loaded)
            except Exception as e:
                logger.debug(f"Could not load WeatherNext vintages from {target_path}: {e}")

        cached_live = global_cache.get(LIVE_VINTAGE_CACHE_KEY)
        if isinstance(cached_live, dict) and isinstance(cached_live.get("records"), list):
            records.extend(cached_live["records"])

        if not records:
            return []

        cutoff_dt: Optional[datetime] = None
        if as_of_cutoff:
            try:
                cutoff_str = str(as_of_cutoff).replace("Z", "+00:00")
                cutoff_dt = datetime.fromisoformat(cutoff_str)
                if cutoff_dt.tzinfo is None:
                    cutoff_dt = cutoff_dt.replace(tzinfo=timezone.utc)
            except ValueError:
                cutoff_dt = None

        latest_by_date: Dict[str, Tuple[str, Dict[str, Any]]] = {}
        for rec in records:
            obs_date = rec.get("date")
            rec_as_of = rec.get("as_of")
            if not obs_date or not rec_as_of:
                continue

            if cutoff_dt is not None:
                try:
                    rec_dt = datetime.fromisoformat(str(rec_as_of).replace("Z", "+00:00"))
                    if rec_dt.tzinfo is None:
                        rec_dt = rec_dt.replace(tzinfo=timezone.utc)
                    if rec_dt > cutoff_dt:
                        continue
                except ValueError:
                    continue

            hubs_map = rec.get("hubs") or {}
            if region in hubs_map:
                feat = hubs_map[region]
            elif "baytown_houston" in hubs_map:
                feat = hubs_map["baytown_houston"]
            else:
                feat = rec.get("data") or {}

            prev = latest_by_date.get(str(obs_date))
            if prev is None or str(rec_as_of) >= prev[0]:
                latest_by_date[str(obs_date)] = (
                    str(rec_as_of),
                    {"date": str(obs_date), "as_of": str(rec_as_of), **feat},
                )

        return [latest_by_date[d][1] for d in sorted(latest_by_date.keys())]

    def backfill_vintages(
        self,
        start_date: str,
        end_date: str,
        chunk_days: int = 14,
        filepath: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Populates historical 00Z WeatherNext 3 vintages (CC BY 4.0 for data >= 1h old)
        across [start_date, end_date] in bounded BigQuery chunks.
        """
        if os.environ.get("TESTING") == "1" and self._bq_client is None:
            return {"status": "TEST_SUPPRESSED", "days_written": 0, "total_bytes_processed": 0}

        client, err_status = self._get_bigquery_client()
        if client is None:
            return {
                "status": err_status or "UNAVAILABLE",
                "days_written": 0,
                "total_bytes_processed": 0,
            }

        start_dt = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        end_dt = datetime.strptime(end_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        hub_registry = build_unified_hub_registry()
        table_ref = f"`{self.fully_qualified_table}`"

        total_bytes = 0
        days_written = 0
        cursor = start_dt

        while cursor <= end_dt:
            chunk_end = min(end_dt, cursor + timedelta(days=max(1, chunk_days) - 1))
            sorted_hubs = sorted(hub_registry.items())
            when_clauses = "\n                ".join(
                f"WHEN ST_DWITHIN(t.geography, ST_GEOGPOINT({float(meta['lon'])}, {float(meta['lat'])}), {HUB_SEARCH_RADIUS_METERS}) THEN '{hub_id}'"
                for hub_id, meta in sorted_hubs
            )
            or_predicates = "\n            OR ".join(
                f"ST_DWITHIN(t.geography, ST_GEOGPOINT({float(meta['lon'])}, {float(meta['lat'])}), {HUB_SEARCH_RADIUS_METERS})"
                for _, meta in sorted_hubs
            )
            if cursor == chunk_end:
                time_predicate = f"t.init_time = TIMESTAMP('{cursor.strftime('%Y-%m-%d 00:00:00 UTC')}')"
            else:
                time_predicate = (
                    f"t.init_time BETWEEN TIMESTAMP('{cursor.strftime('%Y-%m-%d 00:00:00 UTC')}') "
                    f"AND TIMESTAMP('{chunk_end.strftime('%Y-%m-%d 00:00:00 UTC')}') "
                    f"AND EXTRACT(HOUR FROM t.init_time) = 0"
                )
            sql = f"""
            SELECT
                t.init_time,
                CASE
                    {when_clauses}
                END AS hub_id,
                AVG(f.temperature_2m_mean) AS mean_temp_k,
                MIN(f.temperature_2m_p10) AS min_p10_temp_k,
                AVG(f.temperature_2m_p10) AS mean_p10_temp_k,
                AVG(f.temperature_2m_p90) AS mean_p90_temp_k,
                MAX(f.wind_speed_100m_p90) AS max_wind_100m_p90_ms,
                MAX(f.total_precipitation_1hr_p90) AS max_precip_1hr_p90_m
            FROM {table_ref} AS t,
            UNNEST(t.forecast) AS f
            WHERE {time_predicate}
              AND (
                {or_predicates}
              )
              AND f.hours BETWEEN 24 AND 120
            GROUP BY t.init_time, hub_id
            HAVING hub_id IS NOT NULL
            ORDER BY t.init_time ASC
            """
            try:
                from google.cloud import bigquery  # type: ignore

                job_config = bigquery.QueryJobConfig(
                    maximum_bytes_billed=self.max_bytes_billed,
                )
            except ImportError:
                job_config = {
                    "maximum_bytes_billed": self.max_bytes_billed,
                }

            job = client.query(sql, job_config=job_config)
            rows = list(job.result())
            total_bytes += int(getattr(job, "total_bytes_processed", 0) or 0)

            rows_by_init: Dict[str, List[Any]] = {}
            for row in rows:
                row_dict = dict(row) if not isinstance(row, dict) else row
                raw_init = row_dict.get("init_time")
                if isinstance(raw_init, datetime):
                    key = raw_init.astimezone(timezone.utc).isoformat()
                else:
                    key = str(raw_init)
                rows_by_init.setdefault(key, []).append(row_dict)

            for init_iso, grouped_rows in sorted(rows_by_init.items()):
                _, hub_features = self._rows_to_hub_features(grouped_rows, hub_registry)
                if hub_features:
                    saved = self.save_vintage_record(
                        {
                            "init_time": init_iso,
                            "as_of": init_iso,
                            "hubs": hub_features,
                            "source": f"Google BigQuery ({self.fully_qualified_table}) [CC BY 4.0 Backfill]",
                        },
                        filepath=filepath,
                    )
                    if saved:
                        days_written += 1

            cursor = chunk_end + timedelta(days=1)

        return {
            "status": "SUCCESS",
            "days_written": days_written,
            "total_bytes_processed": total_bytes,
        }


def _main() -> None:
    parser = argparse.ArgumentParser(description="Google WeatherNext 3 BigQuery Connector CLI")
    parser.add_argument("--smoke-test", action="store_true", help="Run a single synoptic pull")
    parser.add_argument(
        "--backfill",
        nargs=2,
        metavar=("START_DATE", "END_DATE"),
        help="Backfill 00Z historical vintages (YYYY-MM-DD YYYY-MM-DD)",
    )
    parser.add_argument("--chunk-days", type=int, default=14, help="Days per BigQuery backfill chunk")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    connector = WeatherNextConnector()

    if args.backfill:
        res = connector.backfill_vintages(args.backfill[0], args.backfill[1], chunk_days=args.chunk_days)
        print(json.dumps(res, indent=2))
    else:
        res = connector.fetch_all_hubs()
        summary = {
            "status": res.get("status"),
            "init_time": res.get("init_time"),
            "hub_count": len(res.get("hubs") or {}),
            "bytes_processed": res.get("bytes_processed", 0),
        }
        print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    _main()
