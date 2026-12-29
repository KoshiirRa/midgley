"""
Prediction Logger & Model Performance Tracking Engine (src/prediction_logger.py)
Logs model predictions over time, backfills actual historical prices, evaluates rolling error metrics
(MAE, RMSE, Directional Hit Rate), and enables continuous iterative improvement.
"""

from __future__ import annotations

import os
import json
import uuid
import hashlib
import urllib.request
import urllib.error
import urllib.parse
from typing import Optional, Dict, Any, Union, List, Tuple
import pandas as pd
import numpy as np
import yfinance as yf
from datetime import datetime, timezone, timedelta
import logging
from src.storage_io import atomic_write_csv, atomic_write_json, file_lock

logger = logging.getLogger(__name__)

HISTORY_CSV_PATH = os.path.join("data", "prediction_history.csv")

PREDICTION_HISTORY_DTYPES = {
    "forecast_id": str,
    "issued_at_utc": str,
    "log_timestamp": str,
    "forecast_target_date": str,
    "region": str,
    "model_version": str,
    "run_type": str,
    "headline_trigger": str,
    "predicted_direction": str,
    "actual_direction": str,
    "data_source_provenance": str,
    "actual_generation_timestamp": str,
}


def classify_price_direction(
    target_price: float,
    base_price: float,
    tolerance: float = 1e-4
) -> str:
    """
    Classifies directional price movement using a symmetric deadband tolerance.
    Returns 'UP', 'DOWN', or 'FLAT' (avoiding >= defaulting zero-delta predictions to 'UP').
    """
    if target_price > base_price + tolerance:
        return "UP"
    if target_price < base_price - tolerance:
        return "DOWN"
    return "FLAT"


def _finite_float_or_none(val: Any) -> Optional[float]:
    """Converts a scalar to a finite float, returning None for missing, blank, NaN, or infinite values."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str) and not val.strip():
        return None
    try:
        if pd.isna(val):
            return None
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if np.isfinite(num) else None


def read_prediction_history(path: str = HISTORY_CSV_PATH) -> pd.DataFrame:
    """
    Safely reads prediction_history.csv with standardized column dtypes and low_memory=False
    to prevent DtypeWarning on mixed-type categorical / text columns (Issue #468).
    """
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return pd.DataFrame()
    return pd.read_csv(path, dtype=PREDICTION_HISTORY_DTYPES, low_memory=False)


def generate_forecast_id(
    region: str,
    model_version: str,
    target_date: str,
    horizon_days: Union[int, float],
    run_type: str,
    issued_at_utc: Optional[str] = None
) -> str:
    """
    Generates a deterministic 32-character hex SHA-256 hash forecast ID (Issue #559, #602).
    Canonical format:
    - LIVE_PROSPECTIVE: {region}|{model_version}|{issued_at_utc}|{target_date[:10]}|{horizon_int}|{run_type}
    - RETROSPECTIVE_BACKTEST: {region}|{model_version}|{target_date[:10]}|{horizon_int}|{run_type}
    """
    reg = str(region or "").strip()
    mv = str(model_version or "").strip()
    td = str(target_date or "")[:10].strip()
    try:
        h_int = int(round(float(horizon_days)))
    except (ValueError, TypeError):
        h_int = 5
    rt = str(run_type or "").strip()

    if rt == "LIVE_PROSPECTIVE" and issued_at_utc:
        ts = str(issued_at_utc).strip()
        raw_key = f"{reg}|{mv}|{ts}|{td}|{h_int}|{rt}"
    else:
        raw_key = f"{reg}|{mv}|{td}|{h_int}|{rt}"
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:32]


def ensure_history_store():
    """Ensures data directory and prediction_history.csv file exist with standard and extended MLOps schema."""
    os.makedirs("data", exist_ok=True)
    columns = [
        "forecast_id",
        "issued_at_utc",
        "log_timestamp",
        "forecast_target_date",
        "region",
        "model_version",
        "run_type",
        "headline_trigger",
        "current_base_price",
        "predicted_5d_price",
        "predicted_direction",
        "actual_5d_price",
        "actual_direction",
        "error_dollars",
        "directional_hit",
        "llm_price_pressure",
        "llm_supply_disruption",
        "quant_baseline_5d_price",
        "llm_augmentation_delta",
        "prediction_lower_95ci",
        "prediction_upper_95ci",
        "within_95ci_hit",
        "data_source_provenance",
        "forecast_horizon_days",
        "is_retroactive_backtest"
    ]
    with file_lock(HISTORY_CSV_PATH):
        if not os.path.exists(HISTORY_CSV_PATH) or os.path.getsize(HISTORY_CSV_PATH) == 0:
            df = pd.DataFrame(columns=columns)
            atomic_write_csv(HISTORY_CSV_PATH, df, index=False)
            logger.info(f"Initialized new prediction history log at {HISTORY_CSV_PATH}")
        else:
            # Migrate existing CSV if missing extended columns (Issue #389, #434)
            try:
                df = read_prediction_history(HISTORY_CSV_PATH)
                updated = False
                for col in columns:
                    if col not in df.columns:
                        if col == "is_retroactive_backtest":
                            log_ts = pd.to_datetime(df['log_timestamp'], errors='coerce')
                            tgt_dt = pd.to_datetime(df['forecast_target_date'], errors='coerce')
                            df['is_retroactive_backtest'] = (log_ts.dt.date >= tgt_dt.dt.date).fillna(True)
                        elif col == "forecast_id":
                            df['forecast_id'] = [str(uuid.uuid4()) for _ in range(len(df))]
                        elif col == "issued_at_utc":
                            if 'log_timestamp' in df.columns:
                                df['issued_at_utc'] = pd.to_datetime(df['log_timestamp'], errors='coerce').dt.tz_localize('UTC').dt.strftime("%Y-%m-%dT%H:%M:%SZ").fillna(datetime.now(timezone.utc).isoformat())
                            else:
                                df['issued_at_utc'] = datetime.now(timezone.utc).isoformat()
                        else:
                            df[col] = np.nan
                        updated = True
                if "is_retroactive_backtest" in df.columns and df["is_retroactive_backtest"].isna().any():
                    log_ts = pd.to_datetime(df['log_timestamp'], errors='coerce')
                    tgt_dt = pd.to_datetime(df['forecast_target_date'], errors='coerce')
                    df['is_retroactive_backtest'] = df['is_retroactive_backtest'].fillna(log_ts.dt.date >= tgt_dt.dt.date).fillna(True)
                    updated = True
                if "forecast_id" in df.columns and df["forecast_id"].isna().any():
                    df['forecast_id'] = df['forecast_id'].apply(lambda x: str(uuid.uuid4()) if pd.isna(x) else str(x))
                    updated = True
                if "issued_at_utc" in df.columns and df["issued_at_utc"].isna().any():
                    df['issued_at_utc'] = df['issued_at_utc'].fillna(df['log_timestamp'] if 'log_timestamp' in df.columns else datetime.now(timezone.utc).isoformat())
                    updated = True
                if updated:
                    atomic_write_csv(HISTORY_CSV_PATH, df, index=False)
                    logger.info(f"Migrated existing prediction history log with extended MLOps schema columns, forecast_id, and is_retroactive_backtest flags.")
            except Exception as e:
                logger.warning(f"Failed to inspect/migrate prediction history CSV: {e}")


def sync_predictions_to_cloud(df: Optional[pd.DataFrame] = None) -> dict:
    """
    Synchronizes prediction history records to Cloud DB (Turso Edge / Cloudflare D1 / Neon Postgres).
    Provides automatic fallback to local CSV datastore if offline or if credentials are missing.
    """
    turso_url = os.environ.get("TURSO_DATABASE_URL")
    turso_token = os.environ.get("TURSO_AUTH_TOKEN")
    cf_url = os.environ.get("CLOUDFLARE_CACHE_URL")
    cf_token = os.environ.get("CLOUDFLARE_AUTH_TOKEN")

    if df is None:
        ensure_history_store()
        try:
            df = read_prediction_history(HISTORY_CSV_PATH)
        except Exception as e:
            logger.warning(f"Could not read prediction history CSV for cloud sync: {e}")
            return {"status": "offline_fallback", "synced_rows": 0, "provider": "local_csv", "reason": "Failed to read prediction history CSV"}

    if df is None or df.empty:
        return {"status": "synced", "synced_rows": 0, "provider": "local_csv"}

    # 1. Attempt Turso Edge SQLite sync if credentials present
    if turso_url and turso_token:
        try:
            if turso_url.startswith("turso://"):
                turso_url = "https://" + turso_url[8:]
            elif turso_url.startswith("libsql://"):
                turso_url = "https://" + turso_url[9:]
            endpoint = f"{turso_url.rstrip('/')}/v2/pipeline"
            headers = {
                "Authorization": f"Bearer {turso_token}",
                "Content-Type": "application/json",
            }
            create_stmt = {
                "type": "execute",
                "stmt": {
                    "sql": """CREATE TABLE IF NOT EXISTS prediction_history (
                        forecast_id TEXT PRIMARY KEY,
                        issued_at_utc TEXT,
                        log_timestamp TEXT,
                        forecast_target_date TEXT,
                        forecast_horizon_days INTEGER,
                        region TEXT,
                        model_version TEXT,
                        run_type TEXT,
                        headline_trigger TEXT,
                        current_base_price REAL,
                        predicted_5d_price REAL,
                        predicted_direction TEXT,
                        actual_5d_price REAL,
                        actual_direction TEXT,
                        error_dollars REAL,
                        directional_hit REAL,
                        llm_price_pressure REAL,
                        llm_supply_disruption REAL,
                        quant_baseline_5d_price REAL,
                        llm_augmentation_delta REAL,
                        prediction_lower_95ci REAL,
                        prediction_upper_95ci REAL,
                        within_95ci_hit REAL,
                        data_source_provenance TEXT,
                        is_retroactive_backtest INTEGER
                    )"""
                }
            }
            total_synced = 0
            records_to_sync = df if len(df) <= 50 else df.tail(50)
            chunk_size = 25

            # Ensure table exists
            init_payload = json.dumps({"requests": [create_stmt, {"type": "close"}]}).encode("utf-8")
            init_req = urllib.request.Request(endpoint, data=init_payload, headers=headers, method="POST")
            with urllib.request.urlopen(init_req, timeout=10.0) as resp:
                pass

            for i in range(0, len(records_to_sync), chunk_size):
                chunk = records_to_sync.iloc[i:i+chunk_size]
                requests = []
                for _, row in chunk.iterrows():
                    f_id = str(row.get("forecast_id")) if pd.notna(row.get("forecast_id")) and str(row.get("forecast_id")).strip() else str(uuid.uuid4())
                    issued_utc = str(row.get("issued_at_utc")) if pd.notna(row.get("issued_at_utc")) and str(row.get("issued_at_utc")).strip() else datetime.now(timezone.utc).isoformat()
                    is_retro = 1 if bool(row.get("is_retroactive_backtest", False)) else 0
                    quant_val = _finite_float_or_none(row.get("quant_baseline_5d_price"))
                    delta_val = _finite_float_or_none(row.get("llm_augmentation_delta"))
                    requests.append({
                        "type": "execute",
                        "stmt": {
                            "sql": """INSERT OR REPLACE INTO prediction_history (
                                forecast_id, issued_at_utc, log_timestamp, forecast_target_date, forecast_horizon_days, region, model_version, run_type,
                                headline_trigger, current_base_price, predicted_5d_price, predicted_direction,
                                actual_5d_price, actual_direction, error_dollars, directional_hit,
                                llm_price_pressure, llm_supply_disruption, quant_baseline_5d_price,
                                llm_augmentation_delta, prediction_lower_95ci, prediction_upper_95ci,
                                within_95ci_hit, data_source_provenance, is_retroactive_backtest
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            "args": [
                                {"type": "text", "value": f_id},
                                {"type": "text", "value": issued_utc},
                                {"type": "text", "value": str(row.get("log_timestamp", ""))},
                                {"type": "text", "value": str(row.get("forecast_target_date", ""))},
                                {"type": "integer", "value": str(int(float(row.get("forecast_horizon_days", 5)))) if pd.notna(row.get("forecast_horizon_days")) else "5"},
                                {"type": "text", "value": str(row.get("region", ""))},
                                {"type": "text", "value": str(row.get("model_version", ""))},
                                {"type": "text", "value": str(row.get("run_type", ""))},
                                {"type": "text", "value": str(row.get("headline_trigger", ""))},
                                {"type": "float", "value": float(row.get("current_base_price", 0.0)) if pd.notna(row.get("current_base_price")) else 0.0},
                                {"type": "float", "value": float(row.get("predicted_5d_price", 0.0)) if pd.notna(row.get("predicted_5d_price")) else 0.0},
                                {"type": "text", "value": str(row.get("predicted_direction", ""))},
                                {"type": "float", "value": float(row.get("actual_5d_price", 0.0)) if pd.notna(row.get("actual_5d_price")) else 0.0},
                                {"type": "text", "value": str(row.get("actual_direction", ""))},
                                {"type": "float", "value": float(row.get("error_dollars", 0.0)) if pd.notna(row.get("error_dollars")) else 0.0},
                                {"type": "float", "value": float(row.get("directional_hit", 0.0)) if pd.notna(row.get("directional_hit")) else 0.0},
                                {"type": "float", "value": float(row.get("llm_price_pressure", 0.0)) if pd.notna(row.get("llm_price_pressure")) else 0.0},
                                {"type": "float", "value": float(row.get("llm_supply_disruption", 0.0)) if pd.notna(row.get("llm_supply_disruption")) else 0.0},
                                {"type": "float", "value": quant_val} if quant_val is not None else {"type": "null"},
                                {"type": "float", "value": delta_val} if delta_val is not None else {"type": "null"},
                                {"type": "float", "value": float(row.get("prediction_lower_95ci", 0.0)) if pd.notna(row.get("prediction_lower_95ci")) else 0.0},
                                {"type": "float", "value": float(row.get("prediction_upper_95ci", 0.0)) if pd.notna(row.get("prediction_upper_95ci")) else 0.0},
                                {"type": "float", "value": float(row.get("within_95ci_hit", 0.0)) if pd.notna(row.get("within_95ci_hit")) else 0.0},
                                {"type": "text", "value": str(row.get("data_source_provenance", "yfinance"))},
                                {"type": "integer", "value": str(is_retro)}
                            ]
                        }
                    })
                requests.append({"type": "close"})
                body = json.dumps({"requests": requests}).encode("utf-8")
                req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=15.0) as resp:
                    if resp.status in (200, 201):
                        total_synced += len(chunk)

            if total_synced > 0:
                logger.info(f"Successfully synced {total_synced} prediction records to Turso Edge database.")
                return {"status": "synced", "synced_rows": total_synced, "provider": "turso_edge"}
        except urllib.error.HTTPError as e:
            try:
                err_body = e.read().decode("utf-8", errors="replace")
            except Exception:
                err_body = ""
            err_msg = f"Turso prediction cloud sync failed with HTTP {e.code}: {e.reason} - {err_body}"
            logger.error(err_msg)
            return {"status": "error", "reason": f"Turso prediction cloud sync failed with HTTP {e.code}", "provider": "turso_edge"}
        except Exception as e:
            err_msg = f"Turso prediction cloud sync exception: {e}"
            logger.error(err_msg)
            return {"status": "error", "reason": "Turso prediction cloud sync failed", "provider": "turso_edge"}

    # 2. Attempt Cloudflare D1 / Edge Worker sync if credentials present
    if cf_url:
        try:
            if cf_url.startswith("http://"):
                cf_url = "https://" + cf_url[7:]
            endpoint = f"{cf_url.rstrip('/')}/api/v1/sync/predictions"
            headers = {"Content-Type": "application/json", "User-Agent": "MidgleyPredictionSync/1.0"}
            if cf_token:
                headers["Authorization"] = f"Bearer {cf_token}"
            records_to_sync = df if len(df) <= 200 else df.tail(200)
            clean_df = records_to_sync.copy()
            for col in ("quant_baseline_5d_price", "llm_augmentation_delta"):
                if col in clean_df.columns:
                    clean_df[col] = clean_df[col].map(_finite_float_or_none)
            clean_df = clean_df.astype(object).where(pd.notna(clean_df), None)
            all_records = clean_df.to_dict(orient="records")
            body = json.dumps({"predictions": all_records}).encode("utf-8")
            req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                if resp.status in (200, 201):
                    logger.info(f"Successfully synced {len(all_records)} prediction records to Cloudflare D1 Edge Worker.")
                    return {"status": "synced", "synced_rows": len(all_records), "provider": "cloudflare_d1"}
        except urllib.error.HTTPError as e:
            try:
                err_body = e.read().decode("utf-8", errors="replace")
            except Exception:
                err_body = ""
            err_msg = f"Cloudflare D1 prediction sync failed with HTTP Error {e.code}: {e.reason} - {err_body}"
            logger.error(err_msg)
            return {"status": "offline_fallback", "reason": f"Cloudflare D1 prediction sync failed with HTTP {e.code}", "provider": "local_csv", "synced_rows": len(df)}
        except Exception as e:
            err_msg = f"Cloudflare D1 prediction sync exception: {e}"
            logger.error(err_msg)
            return {"status": "error", "reason": "Cloudflare D1 prediction sync failed", "provider": "cloudflare_d1"}

    return {"status": "offline_fallback", "synced_rows": len(df), "provider": "local_csv"}


def get_cloud_sync_status() -> dict:
    """Returns active cloud database sync providers and local CSV store status."""
    turso_url = os.environ.get("TURSO_DATABASE_URL")
    cf_url = os.environ.get("CLOUDFLARE_CACHE_URL")
    neon_url = os.environ.get("NEON_DATABASE_URL") or os.environ.get("POSTGRES_URL")

    active_providers = []
    if turso_url:
        active_providers.append("turso_edge_sqlite")
    if cf_url:
        active_providers.append("cloudflare_d1")
    if neon_url:
        active_providers.append("neon_serverless_postgres")

    ensure_history_store()
    total_local_rows = 0
    if os.path.exists(HISTORY_CSV_PATH):
        try:
            df = read_prediction_history(HISTORY_CSV_PATH)
            total_local_rows = len(df)
        except Exception:
            pass

    return {
        "cloud_sync_enabled": len(active_providers) > 0,
        "active_providers": active_providers,
        "primary_store": active_providers[0] if active_providers else "local_csv",
        "fallback_store": "local_csv",
        "total_local_records": total_local_rows,
        "history_file_path": HISTORY_CSV_PATH
    }


def compute_regional_residual_std(
    region: str = None, 
    window_days: int = 30, 
    default_std: float = 0.0612,
    horizon_days: Optional[int] = None,
    as_of_date: Optional[Union[str, pd.Timestamp]] = None,
    df: Optional[pd.DataFrame] = None
) -> float:
    """
    Computes rolling 30-day root-mean-square error / standard error of regional prediction residuals (Issue #214, #394, #732).
    Uses max(RMSE, std) so systematic basis bias is reflected in symmetric prediction intervals
    rather than collapsing interval widths when residuals are systematically offset.
    Optionally scales by sqrt(horizon_days / 5) for multi-horizon forecast bounds.
    Enforces point-in-time safety via optional as_of_date (target_date <= as_of_date).
    Returns default_std (0.0612 $/gal) scaled by horizon if evaluated history has < 3 records.
    """
    base_std = default_std
    try:
        if df is None and os.path.exists(HISTORY_CSV_PATH):
            df = read_prediction_history(HISTORY_CSV_PATH)
        if df is not None and not df.empty:
            filtered = filter_evaluated_history_by_window(
                df,
                window_days=window_days,
                region=region,
                horizon_days=horizon_days,
                as_of_date=as_of_date
            )
            if not filtered.empty and 'actual_5d_price' in filtered.columns:
                actuals = filtered['actual_5d_price'].astype(float).values
                preds = filtered['predicted_5d_price'].astype(float).values
                residuals = actuals - preds
                if len(residuals) >= 3:
                    res_rmse = float(np.sqrt(np.mean(residuals ** 2)))
                    res_std = float(np.std(residuals, ddof=1))
                    return max(0.01, round(max(res_rmse, res_std), 4))
            
            # If not enough records for specific horizon, compute over all horizons for region
            if horizon_days is not None:
                all_h_filtered = filter_evaluated_history_by_window(
                    df,
                    window_days=window_days,
                    region=region,
                    as_of_date=as_of_date
                )
                if not all_h_filtered.empty and 'actual_5d_price' in all_h_filtered.columns:
                    actuals = all_h_filtered['actual_5d_price'].astype(float).values
                    preds = all_h_filtered['predicted_5d_price'].astype(float).values
                    residuals = actuals - preds
                    if len(residuals) >= 3:
                        res_rmse = float(np.sqrt(np.mean(residuals ** 2)))
                        res_std = float(np.std(residuals, ddof=1))
                        base_std = max(res_rmse, res_std)
    except Exception as e:
        logger.debug(f"Notice computing regional residual std for {region}: {e}")

    if horizon_days is not None and horizon_days > 0:
        scaled_std = base_std * np.sqrt(horizon_days / 5.0)
        return max(0.01, round(scaled_std, 4))

    return base_std


TIER3_BACKTEST_MIN_LOG_TIMESTAMP = pd.Timestamp("2026-12-26", tz="UTC")


def _filter_tier3_eligible_history(
    frame: pd.DataFrame,
    min_backtest_log_timestamp: pd.Timestamp = TIER3_BACKTEST_MIN_LOG_TIMESTAMP,
) -> pd.DataFrame:
    """
    Excludes pre-fix retroactive backtest rows logged before `min_backtest_log_timestamp`
    (or with missing/unparseable `log_timestamp`) from Tier 3 calibration while leaving
    live prospective rows unaffected (Issue #882).
    """
    if frame.empty:
        return frame
    is_bt = pd.Series(False, index=frame.index, dtype=bool)
    if 'is_retroactive_backtest' in frame.columns:
        is_bt = is_bt | frame['is_retroactive_backtest'].astype(str).str.strip().str.lower().isin(['true', '1', '1.0', 't'])
    if 'run_type' in frame.columns:
        is_bt = is_bt | frame['run_type'].astype(str).str.upper().str.contains('BACKTEST', na=False)
    if not is_bt.any():
        return frame
    if 'log_timestamp' not in frame.columns:
        return frame[~is_bt]
    log_ts = pd.to_datetime(frame['log_timestamp'], format='mixed', utc=True, errors='coerce')
    cutoff_utc = pd.Timestamp(min_backtest_log_timestamp)
    if cutoff_utc.tzinfo is None:
        cutoff_utc = cutoff_utc.tz_localize("UTC")
    else:
        cutoff_utc = cutoff_utc.tz_convert("UTC")
    keep_mask = (~is_bt) | (log_ts.notna() & (log_ts >= cutoff_utc))
    return frame[keep_mask]


def get_regional_calibration_residuals(
    region: Optional[str] = None,
    horizon_days: Optional[int | str] = None,
    window_days: int | str = 60,
    min_samples: int = 10,
    as_of_date: Optional[Union[str, pd.Timestamp]] = None,
    df: Optional[pd.DataFrame] = None
) -> np.ndarray:
    """
    Extracts absolute out-of-sample prediction residuals |actual - predicted| for split/adaptive conformal
    interval calibration (Issues #358, #436, #732, #882).
    Strictly point-in-time safe when as_of_date is supplied (uses only matured targets with target_date <= as_of_date).
    Three-tier cascade:
      - Tier 1: Matured live prospective residuals for exact (region, horizon) within window_days (no backtests).
      - Tier 2: Matured live prospective residuals across all horizons for region within window_days (no backtests).
      - Tier 3: Broader matured history (all-time live rows plus post-2026-12-26 causal retroactive backtests only;
        pre-cutoff backtests or backtests with missing/unparseable log_timestamp are excluded) combined with any
        recent live residuals. When no eligible Tier 3 rows exist (fewer than 3 residuals returned), callers fall
        back to live-only compute_regional_residual_std() ($0.0612/gal default scaled by sqrt(h/5) under 3 rows).
    """
    def _extract_abs(frame: pd.DataFrame) -> np.ndarray:
        if frame.empty or 'actual_5d_price' not in frame.columns or 'predicted_5d_price' not in frame.columns:
            return np.array([], dtype=float)
        actuals = frame['actual_5d_price'].astype(float).values
        preds = frame['predicted_5d_price'].astype(float).values
        resids = np.abs(actuals - preds)
        return resids[np.isfinite(resids) & (resids >= 0.0)]

    try:
        if df is None and os.path.exists(HISTORY_CSV_PATH):
            df = read_prediction_history(HISTORY_CSV_PATH)
        if df is None or df.empty:
            return np.array([], dtype=float)

        # Tier 1: Matured live prospective residuals for exact (region, horizon)
        live_h = filter_evaluated_history_by_window(
            df,
            window_days=window_days,
            region=region,
            horizon_days=horizon_days,
            include_retroactive=False,
            as_of_date=as_of_date
        )
        res_live_h = _extract_abs(live_h)
        if len(res_live_h) >= min_samples:
            return res_live_h

        # Tier 2: Matured live prospective residuals across all horizons for region
        live_all = filter_evaluated_history_by_window(
            df,
            window_days=window_days,
            region=region,
            horizon_days=None,
            include_retroactive=False,
            as_of_date=as_of_date
        )
        res_live_all = _extract_abs(live_all)
        if len(res_live_all) >= max(5, min_samples // 2):
            return res_live_all

        # Tier 3: Broader matured history (live rows + post-2026-12-26 causal backtests only; Issue #882)
        # combined with any live residuals
        hist_h = _filter_tier3_eligible_history(
            filter_evaluated_history_by_window(
                df,
                window_days="all",
                region=region,
                horizon_days=horizon_days,
                include_retroactive=True,
                as_of_date=as_of_date
            )
        )
        res_hist = _extract_abs(hist_h)
        if len(res_hist) < min_samples:
            hist_all = _filter_tier3_eligible_history(
                filter_evaluated_history_by_window(
                    df,
                    window_days="all",
                    region=region,
                    horizon_days=None,
                    include_retroactive=True,
                    as_of_date=as_of_date
                )
            )
            res_hist = _extract_abs(hist_all)

        if len(res_live_all) > 0 and len(res_hist) > 0:
            return np.concatenate([res_hist, res_live_all])
        return res_hist if len(res_hist) > 0 else res_live_all
    except Exception as e:
        logger.debug(f"Notice extracting calibration residuals for {region} (h={horizon_days}): {e}")
    return np.array([], dtype=float)


def compute_adaptive_conformal_alpha(
    region: Optional[str] = None,
    target_alpha: float = 0.05,
    gamma: float = 0.02,
    lookback_rows: int = 30,
    as_of_date: Optional[Union[str, pd.Timestamp]] = None,
    df: Optional[pd.DataFrame] = None,
    horizon_days: Optional[int | str] = None
) -> float:
    """
    Replays Adaptive Conformal Inference (Gibbs & Candes 2021) over recent matured live prospective
    evaluations for a region (and horizon when >=5 horizon-specific evaluations exist) to dynamically
    adapt miscoverage alpha_t under distribution shift (Issues #732, #778).
    Deduplicates intraday issuances per (forecast_target_date, forecast_horizon_days) so bursty
    intraday triggers do not compress the calendar lookback window.
    Strictly PIT-safe when as_of_date is supplied (only matured target_dt <= as_of_date are observed).
    """
    try:
        from src.models import AdaptiveConformalInference

        if df is None and os.path.exists(HISTORY_CSV_PATH):
            df = read_prediction_history(HISTORY_CSV_PATH)
        if df is None or df.empty or 'within_95ci_hit' not in df.columns:
            return target_alpha

        def _prepare_hits(frame: pd.DataFrame) -> pd.Series:
            if frame.empty or 'within_95ci_hit' not in frame.columns:
                return pd.Series(dtype=float)
            clean = frame.dropna(subset=['within_95ci_hit']).copy()
            if clean.empty:
                return pd.Series(dtype=float)
            dedupe_cols = [c for c in ('forecast_target_date', 'forecast_horizon_days') if c in clean.columns]
            if dedupe_cols:
                clean = clean.drop_duplicates(subset=dedupe_cols, keep='last')
            return clean['within_95ci_hit'].astype(float).tail(lookback_rows)

        valid_hits = pd.Series(dtype=float)
        if horizon_days is not None:
            matured_h = filter_evaluated_history_by_window(
                df,
                window_days=60,
                region=region,
                horizon_days=horizon_days,
                include_retroactive=False,
                as_of_date=as_of_date
            )
            valid_hits = _prepare_hits(matured_h)

        if len(valid_hits) < 5:
            matured = filter_evaluated_history_by_window(
                df,
                window_days=60,
                region=region,
                horizon_days=None,
                include_retroactive=False,
                as_of_date=as_of_date
            )
            valid_hits = _prepare_hits(matured)

        if len(valid_hits) < 5:
            return target_alpha

        aci = AdaptiveConformalInference(target_alpha=target_alpha, gamma=gamma, initial_alpha=target_alpha)
        for hit_val in valid_hits:
            # Feed realized hit/miss to ACI update rule: alpha_{t+1} = alpha_t + gamma * (alpha* - miss_t)
            if hit_val >= 0.5:
                aci.update(y_true=1.0, lower_bound=0.0, upper_bound=2.0)
            else:
                aci.update(y_true=3.0, lower_bound=0.0, upper_bound=2.0)
        return float(np.clip(aci.current_alpha, 0.005, 0.25))
    except Exception as e:
        logger.debug(f"Notice computing adaptive conformal alpha for {region}: {e}")
        return target_alpha


def resolve_model_tag(
    region: str = "National", 
    model_type: str = "Ridge", 
    custom_version: Optional[str] = None,
    pipeline: Optional[str] = None
) -> str:
    """
    Standardizes model version tag generation across national and regional prediction loggers (Issues #402, #607).
    Dynamically resolves active model version (e.g. 'v1.6-Ipatieff') and attaches pipeline, region, and model type.
    Example: 'v1.6-Ipatieff-ECM-Tulsa-Ridge' or 'v1.6-Ipatieff-National-Ridge'
    """
    if custom_version:
        return custom_version
    try:
        from src.version import get_model_version
        base_version = get_model_version().replace(" ", "-")
    except Exception:
        base_version = "v1.6-Ipatieff"
    
    clean_region = region.replace("_", "").replace(" ", "")
    clean_model_type = model_type.capitalize()
    
    prefix = f"{base_version}"
    if pipeline:
        prefix = f"{base_version}-{pipeline.upper()}"
    return f"{prefix}-{clean_region}-{clean_model_type}"


def log_predictions(
    predictions_df: pd.DataFrame, 
    region: str = "Tulsa_OK", 
    model_version: Optional[str] = None,
    run_type: str = "DAILY_BATCH",
    headline_trigger: str = "",
    forecast_horizon_days: int = 5,
    is_retroactive_backtest: Optional[bool] = None
) -> int:
    """
    Logs a DataFrame of model predictions into prediction_history.csv.
    Expected columns: ['date', 'current_price', 'predicted_5d_price']
    Optional extended columns: ['forecast_horizon_days', 'llm_price_pressure', 'llm_supply_disruption', 'quant_baseline_5d_price',
                               'llm_augmentation_delta', 'prediction_lower_95ci', 'prediction_upper_95ci',
                               'data_source_provenance', 'is_retroactive_backtest']
    """
    if model_version is None:
        model_version = resolve_model_tag(region=region, model_type="Ridge")
    ensure_history_store()
    try:
        history_df = read_prediction_history(HISTORY_CSV_PATH)
    except Exception:
        history_df = pd.DataFrame()
    
    timestamp_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    now_utc_str = datetime.now(timezone.utc).isoformat()
    new_records = []
    
    for idx, row in predictions_df.iterrows():
        base_price = float(row['current_price'])
        pred_price = float(row['predicted_5d_price'])
        pred_dir = classify_price_direction(pred_price, base_price)
        
        # Determine forecast horizon
        row_h = row.get('forecast_horizon_days', row.get('horizon_days', row.get('horizon', forecast_horizon_days)))
        try:
            h_days = int(float(row_h)) if pd.notna(row_h) else int(forecast_horizon_days)
        except (ValueError, TypeError):
            h_days = int(forecast_horizon_days)

        base_dt = pd.to_datetime(row.get('date', row.get('log_timestamp', datetime.now())))
        if 'forecast_target_date' in row and pd.notna(row['forecast_target_date']):
            target_date = str(row['forecast_target_date'])
        else:
            try:
                from src.market_calendar import get_trading_calendar
                target_date = get_trading_calendar().get_target_date_for_horizon(base_dt, h_days)
            except Exception:
                target_date = pd.bdate_range(start=base_dt, periods=h_days + 1)[-1].strftime("%Y-%m-%d")

        # Check NYMEX contract roll straddling (Finding A-5, A-8)
        try:
            from src.market_calendar import get_trading_calendar
            is_straddle, expiry_dt = get_trading_calendar().is_roll_straddling(base_dt, target_date)
            if is_straddle:
                logger.warning(
                    f"[MarketCalendar] Forecast for {region} (origin {base_dt.strftime('%Y-%m-%d')}, "
                    f"target {target_date}, h={h_days}) straddles NYMEX RBOB contract roll expiry on {expiry_dt}."
                )
        except Exception as e:
            logger.debug(f"Roll straddling check notice: {e}")
        
        quant_base_opt = _finite_float_or_none(row.get('quant_baseline_5d_price')) if 'quant_baseline_5d_price' in row else None
        quant_base = quant_base_opt if quant_base_opt is not None else np.nan
        if quant_base_opt is None:
            aug_delta = np.nan
        else:
            raw_delta_opt = _finite_float_or_none(row.get('llm_augmentation_delta')) if 'llm_augmentation_delta' in row else None
            aug_delta = raw_delta_opt if raw_delta_opt is not None else round(pred_price - quant_base_opt, 4)

        # Wire discrete-horizon Adaptive Conformal Prediction Intervals (Issues #358, #436, #449, #732)
        if 'prediction_lower_95ci' in row and pd.notna(row['prediction_lower_95ci']) and 'prediction_upper_95ci' in row and pd.notna(row['prediction_upper_95ci']):
            lower_ci = float(row['prediction_lower_95ci'])
            upper_ci = float(row['prediction_upper_95ci'])
        else:
            try:
                from src.models import compute_conformal_prediction_intervals
                origin_as_of = base_dt.normalize() if pd.notna(base_dt) else None
                eff_alpha = compute_adaptive_conformal_alpha(
                    region=region,
                    target_alpha=0.05,
                    gamma=0.02,
                    lookback_rows=30,
                    as_of_date=origin_as_of,
                    df=history_df,
                    horizon_days=h_days
                )
                cal_resids = get_regional_calibration_residuals(
                    region=region,
                    horizon_days=h_days,
                    window_days=60,
                    min_samples=10,
                    as_of_date=origin_as_of,
                    df=history_df
                )
                if len(cal_resids) >= 3:
                    low_arr, high_arr = compute_conformal_prediction_intervals(
                        pred_price,
                        cal_resids,
                        alpha=eff_alpha,
                        min_calibration_samples=20,
                        target_alpha=0.05
                    )
                    lower_ci = float(low_arr[0] if hasattr(low_arr, '__len__') else low_arr)
                    upper_ci = float(high_arr[0] if hasattr(high_arr, '__len__') else high_arr)
                    # Recent 14-day matured live residual floor: prefer exact horizon first so 5D residuals
                    # do not bloat 1D-3D intervals; scale pooled fallback by sqrt(h/5) when sparse (Issue #778).
                    recent_live = filter_evaluated_history_by_window(
                        history_df,
                        window_days=14,
                        region=region,
                        horizon_days=h_days,
                        include_retroactive=False,
                        as_of_date=origin_as_of
                    )
                    recent_scale = 1.0
                    if len(recent_live) < 3:
                        recent_live = filter_evaluated_history_by_window(
                            history_df,
                            window_days=14,
                            region=region,
                            horizon_days=None,
                            include_retroactive=False,
                            as_of_date=origin_as_of
                        )
                        if h_days < 5:
                            recent_scale = float(np.sqrt(max(1, h_days) / 5.0))
                    if not recent_live.empty and 'actual_5d_price' in recent_live.columns and 'predicted_5d_price' in recent_live.columns:
                        rec_r = np.abs(
                            recent_live['actual_5d_price'].astype(float).values
                            - recent_live['predicted_5d_price'].astype(float).values
                        ) * recent_scale
                        rec_r = rec_r[np.isfinite(rec_r) & (rec_r >= 0.0)]
                        if len(rec_r) >= 3:
                            rec_low, rec_high = compute_conformal_prediction_intervals(
                                pred_price,
                                rec_r,
                                alpha=eff_alpha,
                                min_calibration_samples=15,
                                target_alpha=0.05
                            )
                            lower_ci = min(lower_ci, float(rec_low[0] if hasattr(rec_low, '__len__') else rec_low))
                            upper_ci = max(upper_ci, float(rec_high[0] if hasattr(rec_high, '__len__') else rec_high))
                else:
                    h_res_std = compute_regional_residual_std(
                        region=region,
                        window_days=30,
                        horizon_days=h_days,
                        as_of_date=origin_as_of,
                        df=history_df
                    )
                    lower_ci = round(pred_price - (1.96 * h_res_std), 4)
                    upper_ci = round(pred_price + (1.96 * h_res_std), 4)
            except Exception:
                h_res_std = compute_regional_residual_std(region=region, window_days=30, horizon_days=h_days)
                lower_ci = round(pred_price - (1.96 * h_res_std), 4)
                upper_ci = round(pred_price + (1.96 * h_res_std), 4)

        llm_press = float(row.get('llm_price_pressure')) if 'llm_price_pressure' in row and pd.notna(row['llm_price_pressure']) else (float(row.get('event_overall_price_pressure', row.get('overall_price_pressure', 0.0))) if pd.notna(row.get('event_overall_price_pressure', row.get('overall_price_pressure'))) else 0.0)
        llm_disr = float(row.get('llm_supply_disruption')) if 'llm_supply_disruption' in row and pd.notna(row['llm_supply_disruption']) else (float(row.get('event_supply_disruption', row.get('supply_disruption', 0.0))) if pd.notna(row.get('event_supply_disruption', row.get('supply_disruption'))) else 0.0)

        # Determine retroactive backtest status and run_type (Issue #389, #357)
        if is_retroactive_backtest is not None:
            is_retro = bool(is_retroactive_backtest)
        elif 'is_retroactive_backtest' in row and pd.notna(row['is_retroactive_backtest']):
            is_retro = bool(row['is_retroactive_backtest'])
        else:
            try:
                log_dt = pd.to_datetime(timestamp_str).date()
                tgt_dt = pd.to_datetime(target_date).date()
                is_retro = bool(log_dt >= tgt_dt)
            except Exception:
                is_retro = False

        # Normalize semantic run_type (Issue #357)
        record_run_type = run_type
        if record_run_type in ["DAILY_BATCH", "DAILY_FORECAST", None] or not record_run_type:
            record_run_type = "RETROSPECTIVE_BACKTEST" if is_retro else "LIVE_PROSPECTIVE"

        # Deterministic unique forecast identifier (Issue #559, #585, #602)
        issued_utc = str(row.get('issued_at_utc')) if ('issued_at_utc' in row and pd.notna(row['issued_at_utc'])) else now_utc_str
        f_id = str(row.get('forecast_id')) if ('forecast_id' in row and pd.notna(row['forecast_id'])) else generate_forecast_id(
            region=region,
            model_version=model_version,
            target_date=str(target_date)[:10],
            horizon_days=h_days,
            run_type=record_run_type,
            issued_at_utc=issued_utc
        )

        new_records.append({
            "forecast_id": f_id,
            "issued_at_utc": issued_utc,
            "log_timestamp": timestamp_str,
            "forecast_target_date": target_date,
            "forecast_horizon_days": h_days,
            "region": region,
            "model_version": model_version,
            "run_type": record_run_type,
            "headline_trigger": headline_trigger,
            "current_base_price": round(base_price, 4),
            "predicted_5d_price": round(pred_price, 4),
            "predicted_direction": pred_dir,
            "actual_5d_price": np.nan,
            "actual_direction": "",
            "error_dollars": np.nan,
            "directional_hit": np.nan,
            "llm_price_pressure": round(llm_press, 4),
            "llm_supply_disruption": round(llm_disr, 4),
            "quant_baseline_5d_price": round(quant_base, 4) if pd.notna(quant_base) else np.nan,
            "llm_augmentation_delta": round(aug_delta, 4) if pd.notna(aug_delta) else np.nan,
            "prediction_lower_95ci": round(lower_ci, 4),
            "prediction_upper_95ci": round(upper_ci, 4),
            "within_95ci_hit": np.nan,
            "data_source_provenance": str(row.get('data_source_provenance', 'yfinance')),
            "is_retroactive_backtest": is_retro
        })
        
    new_df = pd.DataFrame(new_records)
    with file_lock(HISTORY_CSV_PATH):
        try:
            history_df = read_prediction_history(HISTORY_CSV_PATH)
        except Exception:
            history_df = pd.DataFrame()

        combined = pd.concat([history_df, new_df], ignore_index=True)
        
        # Ledger Immutability & Concurrency Safety (Issue #434, #559):
        # Enforce deterministic deduplication on forecast_id.
        if not combined.empty and "forecast_id" in combined.columns:
            combined.drop_duplicates(subset=["forecast_id"], keep="last", inplace=True)
            combined.reset_index(drop=True, inplace=True)

        atomic_write_csv(HISTORY_CSV_PATH, combined, index=False)

    # Direct database batch logging (Turso libSQL / D1 / SQLite)
    try:
        from src.db.client import get_db
        db = get_db()
        db_stmts = []
        for rec in new_records:
            pit_meta = json.dumps({
                "current_base_price": _finite_float_or_none(rec.get("current_base_price")),
                "predicted_direction": rec.get("predicted_direction"),
                "quant_baseline_5d_price": _finite_float_or_none(rec.get("quant_baseline_5d_price")),
                "llm_augmentation_delta": _finite_float_or_none(rec.get("llm_augmentation_delta")),
                "data_source_provenance": rec.get("data_source_provenance")
            })
            sql = """
            INSERT INTO forecasts (
                forecast_id, region, model_version, origin_date, horizon, target_date,
                predicted_price, ci_lower_95, ci_upper_95, llm_price_pressure, llm_supply_disruption,
                point_in_time_features, run_type
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(forecast_id) DO UPDATE SET
                predicted_price = excluded.predicted_price,
                ci_lower_95 = excluded.ci_lower_95,
                ci_upper_95 = excluded.ci_upper_95,
                point_in_time_features = COALESCE(excluded.point_in_time_features, forecasts.point_in_time_features);
            """
            db_stmts.append((sql, (
                rec["forecast_id"], rec["region"], rec["model_version"], rec["log_timestamp"][:10],
                rec["forecast_horizon_days"], rec["forecast_target_date"], rec["predicted_5d_price"],
                rec["prediction_lower_95ci"], rec["prediction_upper_95ci"], rec["llm_price_pressure"],
                rec["llm_supply_disruption"], pit_meta, rec["run_type"]
            )))
        db.execute_batch(db_stmts)
    except Exception as db_err:
        logger.debug(f"Notice logging predictions to database: {db_err}")
    
    logger.info(f"Logged {len(new_records)} predictions ({forecast_horizon_days}d horizon) for region '{region}' under version '{model_version}' (Run Type: {run_type}).")
    try:
        from src.healthcheck_monitor import ping_healthcheck_success
        ping_healthcheck_success(
            log_message=f"Logged {len(new_records)} predictions for {region} ({model_version}, {run_type})"
        )
    except Exception as e:
        logger.debug(f"Healthcheck heartbeat notice: {e}")
    return len(new_records)



RBOB_ACTUALS_CACHE_FILE = "data/rbob_actuals_cache.json"
_GLOBAL_RBOB_ACTUALS_CACHE: Dict[str, float] = {}
_GLOBAL_ACTUALS_FETCHED_THIS_PROCESS: bool = False


CA_PLAUSIBILITY_REGIONS = frozenset({
    "Oakland_CA", "BayArea_CA", "SanFrancisco_CA", "SanJose_CA",
    "NorthBay_CA", "Los_Angeles_CA", "Oakland_Diesel",
})


def validate_price_plausibility(price: Optional[float], region: str = "National", is_retail: bool = True) -> bool:
    """
    Validates whether a price observation falls within economically plausible bands (Issue #399, #591, #734).
    Retail gasoline plausibility band: [$1.00, $10.00]/gal.
    California retail gasoline plausibility band: [$4.00, $10.00]/gal (PADD 5 CARB Phase 3 standards).
    Wholesale RBOB futures plausibility band: [$0.50, $7.00]/gal.
    """
    if price is None:
        return False
    try:
        val = float(price)
        if np.isnan(val) or np.isinf(val):
            return False
        if is_retail:
            if region in CA_PLAUSIBILITY_REGIONS:
                return 4.00 <= val <= 10.00
            if region != "National":
                return 1.00 <= val <= 10.00
        elif region == "National" and not is_retail:
            return 0.50 <= val <= 7.00
        return 0.50 <= val <= 10.00
    except (ValueError, TypeError):
        return False


def vectorized_price_plausibility_mask(prices: pd.Series, regions: pd.Series) -> pd.Series:
    """
    Vectorized equivalent of validate_price_plausibility(price, region, is_retail=(region != 'National')).
    Returns a boolean Series aligned to `prices.index` where True means the price is finite and within
    the region-appropriate plausibility band.
    """
    vals = pd.to_numeric(prices, errors="coerce")
    vals_arr = vals.to_numpy(dtype=float, na_value=np.nan)
    finite = np.isfinite(vals_arr)
    regs = regions.fillna("National").astype(str)
    is_nat = (regs == "National").to_numpy()
    is_ca = regs.isin(CA_PLAUSIBILITY_REGIONS).to_numpy()

    ok_nat = is_nat & (vals_arr >= 0.50) & (vals_arr <= 7.00)
    ok_ca = is_ca & (vals_arr >= 4.00) & (vals_arr <= 10.00)
    ok_other = (~is_nat) & (~is_ca) & (vals_arr >= 1.00) & (vals_arr <= 10.00)
    return pd.Series(finite & (ok_nat | ok_ca | ok_other), index=prices.index)


def vectorized_record_scale_plausibility_mask(df: pd.DataFrame) -> pd.Series:
    """
    Validates regional price-scale consistency across observed and predicted price columns
    (`actual_5d_price`, `current_base_price`, `predicted_5d_price`) when present and non-null
    (Issues #734, #866). Prevents unscaled wholesale/national prices (< $4.00/gal) leaked into
    California retail rows or non-fuel coordinate corruption from distorting MAE scoreboards.
    """
    ok = pd.Series(True, index=df.index)
    if df.empty or "region" not in df.columns:
        return ok
    regions = df["region"]
    for col in ("actual_5d_price", "current_base_price", "predicted_5d_price"):
        if col not in df.columns:
            continue
        col_num = pd.to_numeric(df[col], errors="coerce")
        has_val = col_num.notna()
        if has_val.any():
            plaus = vectorized_price_plausibility_mask(col_num, regions)
            ok = ok & (~has_val | plaus)
    return ok


def _detect_isolated_basis_padd_contamination_mask(
    df: pd.DataFrame,
    eia_feed: Optional[Any] = None,
) -> pd.Series:
    """
    Identifies legacy PADD-fallback-contaminated actuals on isolated-basis markets
    (Phoenix_AZ, Anchorage_AK, Honolulu_HI, Guam_GU, San_Juan_PR) where PADD 5xCA
    (GASREGW5XCA) or PADD 3 (GASREGWGC) weekly prices were substituted as local
    ground truth prior to Issue #774 / #781 / #785.

    Strictly offline-safe: never initiates external network requests.
    """
    mask = pd.Series(False, index=df.index)
    if df.empty or 'region' not in df.columns or 'actual_5d_price' not in df.columns:
        return mask

    try:
        from src.eia_retail_feed import (
            EIARetailFeed,
            FALLBACK_RETAIL_PRICES,
            FRED_TO_EIA_V2_SERIES,
            ISOLATED_BASIS_REGIONS,
            NON_EIA_WEEKLY_SURVEY_SERIES,
            REGION_TO_EIA_SERIES,
        )
    except Exception:
        return mask

    act_num = pd.to_numeric(df['actual_5d_price'], errors='coerce')
    iso_mask = df['region'].astype(str).isin(ISOLATED_BASIS_REGIONS) & act_num.notna()
    if 'data_source_provenance' in df.columns:
        prov_mask = df['data_source_provenance'].astype(str).str.startswith("eia_retail_feed:")
        iso_mask = iso_mask & prov_mask
    else:
        return mask

    if not iso_mask.any():
        return mask

    # 1. Cross-market identical actual price on the same target date across >= 2 isolated PADD-5 markets
    #    (Phoenix_AZ, Anchorage_AK, Honolulu_HI, Guam_GU cannot share identical pump prices across oceans).
    padd5_isolated = {"Phoenix_AZ", "Anchorage_AK", "Honolulu_HI", "Guam_GU"}
    if 'forecast_target_date' in df.columns:
        p5_cand = df.loc[iso_mask & df['region'].astype(str).isin(padd5_isolated), ['region', 'forecast_target_date']].copy()
        if not p5_cand.empty:
            p5_cand['_tgt'] = p5_cand['forecast_target_date'].astype(str).str.slice(0, 10)
            p5_cand['_act3'] = act_num.loc[p5_cand.index].round(3)
            reg_counts = p5_cand.groupby(['_tgt', '_act3'])['region'].transform('nunique')
            dup_indices = p5_cand.index[reg_counts >= 2]
            if len(dup_indices) > 0:
                mask.loc[dup_indices] = True

    # 2. Match against known secondary PADD series (from injected feed, local cache, or stored vintages)
    #    when primary local series has no observation for that target date.
    #    Pre-parse each series once into sorted (timestamps_ns, prices) arrays for O(log N) lookup.
    parsed_series_cache: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
    offline_vintages_loaded: Optional[List[dict]] = None

    def _load_offline_vintages() -> List[dict]:
        nonlocal offline_vintages_loaded
        if offline_vintages_loaded is None:
            try:
                offline_vintages_loaded = EIARetailFeed.load_eia_retail_vintages()
            except Exception:
                offline_vintages_loaded = []
        return offline_vintages_loaded

    def _get_offline_parsed_series(sid: str) -> Tuple[np.ndarray, np.ndarray]:
        if sid in parsed_series_cache:
            return parsed_series_cache[sid]
        raw_hist: Dict[str, float] = {}
        if eia_feed is not None:
            try:
                res = eia_feed.fetch_series_history(sid)
                if isinstance(res, dict):
                    raw_hist = res
            except Exception:
                raw_hist = {}
        else:
            try:
                from src.lookup_cache import global_cache
                try:
                    cached = global_cache.get(f"eia_retail_series_{sid}", local_only=True)
                except TypeError:
                    cached = global_cache.get(f"eia_retail_series_{sid}")
                if isinstance(cached, dict):
                    raw_hist = cached
            except Exception:
                raw_hist = {}

            # Fallback to local JSON vintages so genuine stored local observations are always preserved
            if not raw_hist:
                vintages = _load_offline_vintages()
                matching_regions = [
                    reg_k for reg_k, s_list in REGION_TO_EIA_SERIES.items()
                    if s_list and (s_list[0][0] == sid or FRED_TO_EIA_V2_SERIES.get(s_list[0][0]) == sid)
                ]
                fallback_const = FALLBACK_RETAIL_PRICES.get(sid)
                for rec in vintages:
                    if not isinstance(rec, dict):
                        continue
                    if rec.get("series_id") == sid and isinstance(rec.get("history"), dict):
                        for d_k, p_v in rec["history"].items():
                            if isinstance(p_v, (int, float)) and not isinstance(p_v, bool) and 0.50 <= float(p_v) <= 15.00:
                                raw_hist[str(d_k)[:10]] = round(float(p_v), 3)
                    v_date = str(rec.get("valid_date", rec.get("timestamp", "")))[:10]
                    reg_prices = rec.get("regional_retail_prices")
                    if v_date and len(v_date) == 10 and isinstance(reg_prices, dict):
                        for reg_k in matching_regions:
                            raw_p = reg_prices.get(reg_k)
                            if isinstance(raw_p, (int, float)) and not isinstance(raw_p, bool) and 0.50 <= float(raw_p) <= 15.00:
                                f_p = float(raw_p)
                                if fallback_const is None or abs(f_p - fallback_const) > 1e-4:
                                    raw_hist[v_date] = round(f_p, 3)
                                    break

        if not raw_hist:
            empty = (np.array([], dtype="datetime64[D]"), np.array([], dtype=float))
            parsed_series_cache[sid] = empty
            return empty

        valid_items = [
            (str(k)[:10], float(v))
            for k, v in raw_hist.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool) and 0.50 <= float(v) <= 15.00
        ]
        if not valid_items:
            empty = (np.array([], dtype="datetime64[D]"), np.array([], dtype=float))
            parsed_series_cache[sid] = empty
            return empty

        s_idx = pd.to_datetime([k for k, _ in valid_items], errors="coerce")
        vals = np.array([v for _, v in valid_items], dtype=float)
        ok = ~pd.isna(s_idx)
        if not ok.any():
            empty = (np.array([], dtype="datetime64[D]"), np.array([], dtype=float))
            parsed_series_cache[sid] = empty
            return empty

        d_arr = s_idx[ok].values.astype("datetime64[D]")
        v_arr = vals[ok]
        order = np.argsort(d_arr)
        result = (d_arr[order], v_arr[order])
        parsed_series_cache[sid] = result
        return result

    def _vectorized_lookup_window_prices(
        parsed: Tuple[np.ndarray, np.ndarray],
        tgt_days_arr: np.ndarray,
    ) -> Tuple[np.ndarray, np.ndarray]:
        """Vectorized O(M log N) PIT 0..7 day lookback match returning (found_mask, prices_arr)."""
        d_arr, v_arr = parsed
        n_rows = len(tgt_days_arr)
        found = np.zeros(n_rows, dtype=bool)
        prices = np.full(n_rows, np.nan, dtype=float)
        if d_arr.size == 0 or n_rows == 0:
            return found, prices
        valid_tgt = ~np.isnat(tgt_days_arr)
        if not valid_tgt.any():
            return found, prices
        valid_days = tgt_days_arr[valid_tgt]
        pos = np.searchsorted(d_arr, valid_days, side="right") - 1
        has_prior = pos >= 0
        if not has_prior.any():
            return found, prices
        prior_pos = pos[has_prior]
        diff_days = (valid_days[has_prior] - d_arr[prior_pos]).astype("timedelta64[D]").astype(np.int64)
        in_win = (diff_days >= 0) & (diff_days <= 7)
        if not in_win.any():
            return found, prices
        valid_positions = np.flatnonzero(valid_tgt)[has_prior][in_win]
        found[valid_positions] = True
        prices[valid_positions] = v_arr[prior_pos[in_win]]
        return found, prices

    remaining_indices = df.index[iso_mask & ~mask]
    if len(remaining_indices) > 0 and 'forecast_target_date' in df.columns:
        rem_regions = df.loc[remaining_indices, 'region'].astype(str)
        tgt_parsed = pd.to_datetime(
            df.loc[remaining_indices, 'forecast_target_date'].astype(str).str.slice(0, 10),
            errors="coerce",
        )
        tgt_days_all = tgt_parsed.values.astype("datetime64[D]")
        act_rem_all = act_num.loc[remaining_indices].to_numpy(dtype=float)

        for reg, grp_positions in pd.Series(np.arange(len(remaining_indices)), index=rem_regions).groupby(level=0, sort=False):
            series_list = REGION_TO_EIA_SERIES.get(str(reg), [])
            if len(series_list) < 2:
                continue
            pos_arr = grp_positions.to_numpy(dtype=np.intp)
            grp_idx = remaining_indices[pos_arr]
            grp_days = tgt_days_all[pos_arr]
            grp_acts = act_rem_all[pos_arr]

            primary_sid = series_list[0][0]
            padd_sid = series_list[1][0]
            primary_parsed = _get_offline_parsed_series(primary_sid)

            # Skip flagging rows where genuine primary local series has an observation for that target date
            prim_found, _ = _vectorized_lookup_window_prices(primary_parsed, grp_days)
            unmatched = ~prim_found
            if not unmatched.any():
                continue

            if (
                primary_sid in NON_EIA_WEEKLY_SURVEY_SERIES
                and primary_parsed[0].size == 0
            ):
                # EIA weekly retail surveys do not publish AZ, AK, HI, GU, or PR series.
                # When zero genuine local primary observations exist, any eia_retail_feed:<region>
                # actual on an isolated-basis market is provably legacy PADD-fallback contamination,
                # even when a cached PADD series was later revised or differs slightly (Issues #785, #862).
                mask.loc[grp_idx[unmatched]] = True
                continue

            padd_parsed = _get_offline_parsed_series(padd_sid)
            if padd_parsed[0].size > 0:
                padd_found, padd_vals = _vectorized_lookup_window_prices(padd_parsed, grp_days[unmatched])
                matched_padd = padd_found & (np.abs(grp_acts[unmatched] - padd_vals) <= 1e-3)
                if matched_padd.any():
                    mask.loc[grp_idx[unmatched][matched_padd]] = True

    return mask


def cleanse_prediction_history(
    csv_path: Optional[str] = None,
    eia_feed: Optional[Any] = None,
) -> int:
    """
    Cleanses Test_Region, Test_*, and corrupted test fixture rows from prediction_history.csv (Issue #399, #427, #591, #734, #781).
    Also clears premature future actual prices (where forecast_target_date > today), resets implausible actual
    prices across all regions, and resets PADD-fallback-contaminated actuals on isolated-basis markets.
    Returns the number of rows purged or corrected.
    """
    path = csv_path or HISTORY_CSV_PATH
    if not os.path.exists(path):
        return 0
    try:
        with file_lock(path):
            df = read_prediction_history(path)
            initial_len = len(df)
            if initial_len == 0:
                return 0

            # 1. Filter out Test_Region and test artifacts (Issue #427)
            valid_mask = pd.Series(True, index=df.index)
            if 'region' in df.columns:
                valid_mask = valid_mask & ~df['region'].astype(str).str.startswith("Test_") & ~df['region'].astype(str).str.contains("Test", case=False)
            # Filter out NaN or completely invalid base prices
            if 'current_base_price' in df.columns:
                base_num = pd.to_numeric(df['current_base_price'], errors='coerce')
                valid_mask = valid_mask & base_num.notna() & (base_num > 0.10)
            cleansed_df = df[valid_mask].copy()
            purged = initial_len - len(cleansed_df)

            # 2. Reset implausible actual/base/predicted scale mismatches across ALL regions
            #    (CA < $4.00, retail outside [$1, $10], National wholesale outside [$0.50, $7.00],
            #    or non-fuel corruption like $275k) (Issues #591, #734, #781, #866)
            if 'region' in cleansed_df.columns and 'actual_5d_price' in cleansed_df.columns:
                act_num = pd.to_numeric(cleansed_df['actual_5d_price'], errors='coerce')
                has_act = act_num.notna()
                implausible_mask = has_act & ~vectorized_record_scale_plausibility_mask(cleansed_df)

                # 2b. Reset legacy PADD-fallback-contaminated actuals on isolated-basis markets (Issues #774, #781)
                padd_contaminated_mask = _detect_isolated_basis_padd_contamination_mask(cleansed_df, eia_feed=eia_feed)
                corrupted_actuals = implausible_mask | padd_contaminated_mask
                if corrupted_actuals.any():
                    cleansed_df.loc[corrupted_actuals, 'actual_5d_price'] = np.nan
                    if 'actual_direction' in cleansed_df.columns:
                        cleansed_df.loc[corrupted_actuals, 'actual_direction'] = np.nan
                    if 'error_dollars' in cleansed_df.columns:
                        cleansed_df.loc[corrupted_actuals, 'error_dollars'] = np.nan
                    if 'directional_hit' in cleansed_df.columns:
                        cleansed_df.loc[corrupted_actuals, 'directional_hit'] = np.nan
                    if 'within_95ci_hit' in cleansed_df.columns:
                        cleansed_df.loc[corrupted_actuals, 'within_95ci_hit'] = np.nan
                    purged += int(corrupted_actuals.sum())

            # 3. Reset unmatured future actual prices (Issue #427)
            today_str = datetime.now().strftime("%Y-%m-%d")
            future_actuals_count = 0
            if 'forecast_target_date' in cleansed_df.columns and 'actual_5d_price' in cleansed_df.columns:
                future_mask = cleansed_df['forecast_target_date'].astype(str) > today_str
                future_actuals_count = int((future_mask & cleansed_df['actual_5d_price'].notna()).sum())
                if future_actuals_count > 0:
                    cleansed_df.loc[future_mask, 'actual_5d_price'] = np.nan
                    if 'actual_direction' in cleansed_df.columns:
                        cleansed_df.loc[future_mask, 'actual_direction'] = ""
                    if 'error_dollars' in cleansed_df.columns:
                        cleansed_df.loc[future_mask, 'error_dollars'] = np.nan
                    if 'directional_hit' in cleansed_df.columns:
                        cleansed_df.loc[future_mask, 'directional_hit'] = np.nan
                    if 'within_95ci_hit' in cleansed_df.columns:
                        cleansed_df.loc[future_mask, 'within_95ci_hit'] = np.nan
                    logger.info(f"Cleanse: Cleared {future_actuals_count} premature future actuals from {path}.")

            if purged > 0 or future_actuals_count > 0:
                atomic_write_csv(path, cleansed_df, index=False)
                logger.info(f"Cleanse: Purged {purged} invalid/corrupted rows and corrected future actuals in {path}.")
            return purged + int(future_actuals_count)
    except Exception as e:
        logger.warning(f"Failed to cleanse prediction history at {path}: {e}")
        return 0


def backfill_actual_prices_and_evaluate(
    target_region: Optional[str] = None,
    actuals_map_override: Optional[dict] = None,
    eia_feed_override: Optional[Any] = None,
    csv_path: Optional[str] = None,
    force_eval: bool = False
) -> pd.DataFrame:
    """
    Fetches actual historical gas prices up to today, matches them against past forecasted target dates,
    updates actual prices, error metrics, and directional hit outcomes in prediction_history.csv.
    Uses official observed U.S. EIA weekly retail prices by PADD/State (Issue #403, #391, #392) as ground truth.
    Issue #427: Enforces strict maturity gating (forecast_target_date <= today).
    Strictly separates wholesale NYMEX RBOB (RB=F) and retail ground truth.
    """
    global _GLOBAL_RBOB_ACTUALS_CACHE, _GLOBAL_ACTUALS_FETCHED_THIS_PROCESS
    target_csv = csv_path or HISTORY_CSV_PATH
    if not csv_path:
        ensure_history_store()
    
    with file_lock(target_csv):
        try:
            history_df = read_prediction_history(target_csv)
        except Exception as e:
            logger.warning(f"Could not read prediction history log ({e}). Returning empty DataFrame.")
            return pd.DataFrame()
        
        if history_df.empty:
            logger.warning("Prediction history log is empty. No predictions to evaluate.")
            return history_df

        # If dependency injection or force_eval is active, proceed even under TESTING=1 (Issue #395)
        is_injected = (actuals_map_override is not None) or (eia_feed_override is not None) or (csv_path is not None) or force_eval
        if not is_injected and os.environ.get("TESTING") == "1" and os.environ.get("TEST_YFINANCE_FORCE") != "1":
            logger.debug("TESTING=1: Returning cached prediction history without online yfinance download.")
            return history_df
            
        history_df['actual_direction'] = history_df['actual_direction'].astype(object)
        history_df['predicted_direction'] = history_df['predicted_direction'].astype(object)
        
        today_str = datetime.now().strftime("%Y-%m-%d")
        unevaluated_mask = history_df['actual_5d_price'].isna()
        target_dates = history_df['forecast_target_date'].astype(str)
        matured_mask = unevaluated_mask & (target_dates <= today_str)
        if target_region:
            matured_mask = matured_mask & (history_df['region'] == target_region)
        matured_national = history_df[matured_mask & (history_df['region'] == "National")]

        if actuals_map_override is not None:
            actuals_map = actuals_map_override
        else:
            actuals_map = _GLOBAL_RBOB_ACTUALS_CACHE
            if not actuals_map and os.path.exists(RBOB_ACTUALS_CACHE_FILE):
                try:
                    with open(RBOB_ACTUALS_CACHE_FILE, "r", encoding="utf-8") as f:
                        actuals_map = json.load(f)
                        _GLOBAL_RBOB_ACTUALS_CACHE = actuals_map
                except Exception:
                    actuals_map = {}

            # Refresh RBOB actuals cache if empty, force_eval, or if unevaluated matured dates are missing (Issue #432, #498)
            needs_refresh = False
            if force_eval:
                needs_refresh = True
            elif not _GLOBAL_ACTUALS_FETCHED_THIS_PROCESS:
                if not actuals_map:
                    needs_refresh = True
                elif not matured_national.empty:
                    # Filter candidate missing dates to valid business days (Mon-Fri) to avoid weekend traps
                    nat_dates = matured_national['forecast_target_date'].astype(str).unique()
                    b_dates = [d for d in nat_dates if pd.to_datetime(d, errors='coerce').dayofweek < 5]
                    missing_dates = [d for d in b_dates if str(d) not in actuals_map]
                    if missing_dates:
                        needs_refresh = True

            if needs_refresh and (not is_injected or force_eval):
                logger.info("Fetching actual historical market prices to backfill prediction log...")
                try:
                    # Determine start date for download: full range if empty, incremental lookback if cached
                    start_dl = "2022-01-01"
                    if actuals_map:
                        valid_keys = [k for k in actuals_map.keys() if k and k != "null"]
                        if valid_keys:
                            latest_k = max(valid_keys)
                            start_dt = pd.to_datetime(latest_k) - pd.Timedelta(days=30)
                            start_dl = start_dt.strftime("%Y-%m-%d")

                    data = yf.download("RB=F", start=start_dl, progress=False)
                    if data is not None and not data.empty:
                        close_series = data['Close']['RB=F'] if isinstance(data.columns, pd.MultiIndex) and 'RB=F' in data['Close'].columns else data['Close']
                        if isinstance(close_series, pd.DataFrame):
                            close_series = close_series.iloc[:, 0]
                        dates_formatted = [d.strftime("%Y-%m-%d") for d in close_series.index]
                        actuals_df = pd.DataFrame({'date_str': dates_formatted, 'actual_rbob': close_series.values})
                        fresh_map = actuals_df.dropna().set_index('date_str')['actual_rbob'].to_dict()
                        if not actuals_map:
                            actuals_map = fresh_map
                        else:
                            actuals_map.update(fresh_map)
                        _GLOBAL_RBOB_ACTUALS_CACHE = actuals_map
                        _GLOBAL_ACTUALS_FETCHED_THIS_PROCESS = True
                        try:
                            atomic_write_json(RBOB_ACTUALS_CACHE_FILE, actuals_map, indent=2)
                        except Exception:
                            pass
                    else:
                        _GLOBAL_ACTUALS_FETCHED_THIS_PROCESS = True
                except Exception as e:
                    logger.warning(f"Could not download actuals from yfinance: {e}")
                    _GLOBAL_ACTUALS_FETCHED_THIS_PROCESS = True
                    if actuals_map is None:
                        actuals_map = {}
            elif not needs_refresh:
                _GLOBAL_ACTUALS_FETCHED_THIS_PROCESS = True
            
        if eia_feed_override is not None:
            eia_feed = eia_feed_override
        else:
            try:
                from src.eia_retail_feed import EIARetailFeed
                eia_feed = EIARetailFeed()
            except Exception as e:
                logger.debug(f"EIARetailFeed unavailable, fallback to basis: {e}")
                eia_feed = None

    today_str = datetime.now().strftime("%Y-%m-%d")
    unevaluated_mask = history_df['actual_5d_price'].isna()
    
    # ISSUE #427 FIX: Strict maturity gating - target date must be on or before today
    target_dates = history_df['forecast_target_date'].astype(str)
    matured_mask = unevaluated_mask & (target_dates <= today_str)
    if target_region:
        matured_mask = matured_mask & (history_df['region'] == target_region)
    target_indices = history_df[matured_mask].index
    if len(target_indices) == 0:
        return history_df

    updated = False
    evaluated_rows_indices = []
    aaa_gt_cache: dict = {}
    for idx in target_indices:
        row = history_df.loc[idx]
        target_date_str = str(row['forecast_target_date'])
        base_price = float(row['current_base_price'])
        pred_price = float(row['predicted_5d_price'])
        pred_dir = str(row['predicted_direction'])
        reg = str(row['region'])
        
        actual_price = None
        source_prov = None
        actual_gen_ts = None

        if reg == "National":
            # Wholesale RBOB Futures Ground Truth (RB=F)
            if actuals_map and target_date_str in actuals_map:
                candidate_price = float(actuals_map[target_date_str])
                if validate_price_plausibility(candidate_price, "National", is_retail=False):
                    actual_price = candidate_price
                    source_prov = "yfinance:RB=F"
            # Strict segregation: Never substitute retail GASREGW for wholesale National target (Issue #427)
        else:
            # Regional metro ground-truth lookup via EIA weekly retail feed (Issue #403, #391, #392, #427, #900)
            if eia_feed:
                from src.eia_retail_feed import (
                    EIARetailFeed,
                    _DEFAULT_GET_RETAIL_PRICE_FOR_DATE,
                )
                if (
                    isinstance(EIARetailFeed, type)
                    and isinstance(eia_feed, EIARetailFeed)
                    and "get_retail_price_for_date" not in getattr(eia_feed, "__dict__", {})
                    and type(eia_feed).get_retail_price_for_date is _DEFAULT_GET_RETAIL_PRICE_FOR_DATE
                ):
                    eia_res = eia_feed.get_retail_price_with_metadata_for_date(reg, target_date_str)
                    if eia_res is not None:
                        candidate_price, cand_gen_ts = eia_res
                        if validate_price_plausibility(candidate_price, reg, is_retail=True):
                            actual_price = candidate_price
                            source_prov = f"eia_retail_feed:{reg}"
                            actual_gen_ts = cand_gen_ts
                else:
                    candidate_price = eia_feed.get_retail_price_for_date(reg, target_date_str)
                    if candidate_price is not None and validate_price_plausibility(candidate_price, reg, is_retail=True):
                        actual_price = candidate_price
                        source_prov = f"eia_retail_feed:{reg}"
            # Isolated-basis US-50 metros (Phoenix_AZ, Anchorage_AK, Honolulu_HI) lack EIA weekly
            # state/metro surveys; use daily AAA CSV archives with explicit provenance (v0.8.7).
            # Territorial hubs (Guam_GU, San_Juan_PR) remain strictly on GEO/DACO surveys.
            if actual_price is None:
                try:
                    from src import live_fuel_feed as _lff
                    if reg in _lff.AAA_DAILY_GROUND_TRUTH_REGIONS:
                        aaa_key = (reg, target_date_str)
                        if aaa_key not in aaa_gt_cache:
                            use_compat_wrapper = (
                                _lff.fetch_aaa_csv_price_for_date
                                is not _lff._DEFAULT_FETCH_AAA_CSV_PRICE_FOR_DATE
                                and _lff.fetch_aaa_csv_price_with_metadata_for_date
                                is _lff._DEFAULT_FETCH_AAA_CSV_PRICE_WITH_METADATA_FOR_DATE
                            )
                            if use_compat_wrapper:
                                aaa_gt_cache[aaa_key] = _lff.fetch_aaa_csv_price_for_date(
                                    reg, target_date_str
                                )
                            else:
                                aaa_gt_cache[aaa_key] = _lff.fetch_aaa_csv_price_with_metadata_for_date(
                                    reg, target_date_str
                                )
                        aaa_res = aaa_gt_cache[aaa_key]
                        if aaa_res is not None:
                            if len(aaa_res) >= 3:
                                cand_price, cand_prov, cand_gen_ts = aaa_res[0], aaa_res[1], aaa_res[2]
                            else:
                                cand_price, cand_prov = aaa_res[0], aaa_res[1]
                                cand_gen_ts = None
                            if validate_price_plausibility(cand_price, reg, is_retail=True):
                                actual_price = cand_price
                                source_prov = cand_prov
                                actual_gen_ts = cand_gen_ts
                except Exception as aaa_err:
                    logger.debug(f"AAA daily ground-truth lookup notice for {reg} on {target_date_str}: {aaa_err}")

        if actual_price is not None:
            actual_dir = classify_price_direction(actual_price, base_price)
            err_dollars = abs(actual_price - pred_price)
            hit = 1 if pred_dir == actual_dir else 0

            # 95% Confidence Interval Coverage Hit Evaluation (Issue #394, #732)
            lower_ci = row.get('prediction_lower_95ci')
            upper_ci = row.get('prediction_upper_95ci')
            if pd.isna(lower_ci) or pd.isna(upper_ci):
                h_days = _infer_horizon_days(row)
                origin_as_of = str(row.get('log_timestamp', ''))[:10] or None
                r_std = compute_regional_residual_std(
                    reg,
                    window_days=30,
                    horizon_days=h_days,
                    as_of_date=origin_as_of,
                    df=history_df
                )
                half_width = 1.96 * r_std
                lower_ci = pred_price - half_width
                upper_ci = pred_price + half_width
                history_df.at[idx, 'prediction_lower_95ci'] = round(lower_ci, 4)
                history_df.at[idx, 'prediction_upper_95ci'] = round(upper_ci, 4)

            ci_hit = 1 if (float(lower_ci) <= actual_price <= float(upper_ci)) else 0

            history_df.at[idx, 'actual_5d_price'] = round(actual_price, 4)
            history_df.at[idx, 'actual_direction'] = str(actual_dir)
            history_df.at[idx, 'error_dollars'] = round(err_dollars, 4)
            history_df.at[idx, 'directional_hit'] = hit
            history_df.at[idx, 'within_95ci_hit'] = ci_hit
            if source_prov:
                history_df.at[idx, 'data_source_provenance'] = source_prov
            if actual_gen_ts:
                if 'actual_generation_timestamp' not in history_df.columns:
                    history_df['actual_generation_timestamp'] = pd.Series(np.nan, index=history_df.index, dtype=object)
                elif history_df['actual_generation_timestamp'].dtype != object:
                    history_df['actual_generation_timestamp'] = history_df['actual_generation_timestamp'].astype(object)
                history_df.at[idx, 'actual_generation_timestamp'] = str(actual_gen_ts)
            evaluated_rows_indices.append(idx)
            updated = True
            
    if updated:
        with file_lock(target_csv):
            try:
                disk_df = read_prediction_history(target_csv)
            except Exception:
                disk_df = history_df.copy()

            if 'actual_generation_timestamp' in history_df.columns and 'actual_generation_timestamp' not in disk_df.columns:
                disk_df['actual_generation_timestamp'] = pd.Series(np.nan, index=disk_df.index, dtype=object)

            for str_col in ['actual_direction', 'predicted_direction', 'data_source_provenance', 'actual_generation_timestamp']:
                if str_col in disk_df.columns:
                    disk_df[str_col] = disk_df[str_col].astype(object)

            if not disk_df.empty and 'forecast_id' in disk_df.columns and 'forecast_id' in history_df.columns:
                # Merge evaluated fields back into freshest on-disk dataframe using fast indexed map (Issue #591)
                eval_cols = [
                    'actual_5d_price', 'actual_direction', 'error_dollars',
                    'directional_hit', 'within_95ci_hit', 'data_source_provenance',
                    'actual_generation_timestamp',
                    'prediction_lower_95ci', 'prediction_upper_95ci'
                ]
                newly_evaluated_df = history_df.loc[evaluated_rows_indices]
                if not newly_evaluated_df.empty:
                    disk_id_map = {fid: idx for idx, fid in enumerate(disk_df['forecast_id']) if pd.notna(fid)}
                    for _, u_row in newly_evaluated_df.iterrows():
                        f_id = u_row.get('forecast_id')
                        target_idx = disk_id_map.get(f_id)
                        if target_idx is not None:
                            for col in eval_cols:
                                if col in u_row and pd.notna(u_row[col]):
                                    disk_df.at[target_idx, col] = u_row[col]
                history_df = disk_df
            elif not disk_df.empty and all(c in disk_df.columns and c in history_df.columns for c in ['log_timestamp', 'forecast_target_date', 'region']):
                eval_cols = [
                    'actual_5d_price', 'actual_direction', 'error_dollars',
                    'directional_hit', 'within_95ci_hit', 'data_source_provenance',
                    'actual_generation_timestamp',
                    'prediction_lower_95ci', 'prediction_upper_95ci'
                ]
                newly_evaluated_df = history_df.loc[evaluated_rows_indices]
                disk_composite_map = {
                    (r['log_timestamp'], r['forecast_target_date'], r['region']): idx
                    for idx, r in disk_df.iterrows()
                }
                for _, u_row in newly_evaluated_df.iterrows():
                    key = (u_row.get('log_timestamp'), u_row.get('forecast_target_date'), u_row.get('region'))
                    target_idx = disk_composite_map.get(key)
                    if target_idx is not None:
                        for col in eval_cols:
                            if col in u_row and pd.notna(u_row[col]):
                                disk_df.at[target_idx, col] = u_row[col]
                history_df = disk_df

            atomic_write_csv(target_csv, history_df, index=False)

        logger.info("Successfully backfilled actual prices and updated performance metrics.")
        
        # Direct database batch update (Turso libSQL / SQLite)
        try:
            from src.db.client import get_db
            import hashlib
            db = get_db()
            db_gt_stmts = []
            db_eval_stmts = []
            seen_gt = set()
            seen_ev = set()
            newly_evaluated_df = history_df.loc[evaluated_rows_indices]
            for _, row in newly_evaluated_df.iterrows():
                reg = str(row.get('region', 'National'))
                target_d = str(row.get('forecast_target_date', ''))[:10]
                act_p = float(row.get('actual_5d_price', 0.0))
                if act_p > 0 and target_d:
                    series_id = f"ACTUAL_{reg.upper()}"
                    gt_key = (series_id, target_d)
                    if gt_key not in seen_gt:
                        seen_gt.add(gt_key)
                        gt_sql = """
                        INSERT INTO ground_truth (series_id, obs_date, actual_price, settled_at, source)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(series_id, obs_date) DO UPDATE SET actual_price = excluded.actual_price;
                        """
                        src_prov = str(row.get('data_source_provenance', 'live_feed'))
                        db_gt_stmts.append((gt_sql, (series_id, target_d, act_p, target_d, src_prov)))

                f_id = row.get('forecast_id')
                if f_id and pd.notna(f_id) and str(f_id).strip():
                    eval_id = hashlib.sha256(f"{f_id}_{target_d}".encode("utf-8")).hexdigest()[:32]
                    if eval_id not in seen_ev:
                        seen_ev.add(eval_id)
                        pred_p = float(row.get('predicted_5d_price', 0.0))
                        err_d = float(row.get('error_dollars', abs(pred_p - act_p)))
                        pct_e = (err_d / act_p * 100.0) if act_p > 0 else 0.0
                        d_hit = int(row.get('directional_hit', 1)) if pd.notna(row.get('directional_hit')) else 1
                        w_95 = int(row.get('within_95ci_hit', 1)) if pd.notna(row.get('within_95ci_hit')) else 1
                        eval_sql = """
                        INSERT INTO evaluations (
                            evaluation_id, forecast_id, series_id, actual_price, absolute_error,
                            percentage_error, directional_correct, within_95ci
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(evaluation_id) DO UPDATE SET
                            actual_price = excluded.actual_price,
                            absolute_error = excluded.absolute_error,
                            percentage_error = excluded.percentage_error,
                            directional_correct = excluded.directional_correct,
                            within_95ci = excluded.within_95ci;
                        """
                        db_eval_stmts.append((eval_sql, (
                            eval_id, str(f_id), f"ACTUAL_{reg.upper()}", act_p, err_d, pct_e, d_hit, w_95
                        )))
            if db_gt_stmts:
                db.execute_batch(db_gt_stmts)
            if db_eval_stmts:
                db.execute_batch(db_eval_stmts)
        except Exception as db_err:
            logger.debug(f"Notice updating evaluations to database: {db_err}")

        # Ingest evaluated memories/anomalies into AgentMemoryManager (Retain - Issues #230, #326, #557)
        if target_csv == HISTORY_CSV_PATH and os.environ.get("TESTING") != "1":
            try:
                from src.agent_memory import AgentMemoryManager
                mem_mgr = AgentMemoryManager()
                
                # Priority 1: Retain records newly evaluated in this exact pass (Issue #557)
                if evaluated_rows_indices:
                    valid_eval_indices = [i for i in evaluated_rows_indices if i in history_df.index]
                    candidate_df = history_df.loc[valid_eval_indices]
                else:
                    # Priority 2: Fallback to temporally sorted recent evaluated records (Issue #557)
                    eval_df = history_df[history_df['actual_5d_price'].notna()]
                    if target_region:
                        eval_df = eval_df[eval_df['region'] == target_region]
                    candidate_df = eval_df.sort_values(
                        by=['forecast_target_date', 'log_timestamp'],
                        ascending=[False, False]
                    )

                # Exclude retrospective backtest rows from live episodic memory retention (Issue #591)
                if not candidate_df.empty:
                    if 'is_retroactive_backtest' in candidate_df.columns:
                        candidate_df = candidate_df[candidate_df['is_retroactive_backtest'].fillna(False).astype(bool) == False]
                    if 'run_type' in candidate_df.columns:
                        candidate_df = candidate_df[~candidate_df['run_type'].astype(str).str.upper().str.contains('BACKTEST', na=False)]
                    candidate_df = candidate_df.head(5)
                
                for _, row in candidate_df.iterrows():
                    err = float(row.get('error_dollars', 0.0))
                    reg = str(row.get('region', target_region or 'National'))
                    pred = float(row.get('predicted_5d_price', 0.0))
                    act = float(row.get('actual_5d_price', 0.0))
                    target_d = str(row.get('forecast_target_date', ''))
                    d_hit = row.get('directional_hit')
                    anom_type = (
                        "LARGE_OVERESTIMATE" if (pred - act) >= 0.25
                        else ("LARGE_UNDERESTIMATE" if (act - pred) >= 0.25
                        else ("DIRECTIONAL_FLIP" if d_hit == 0.0 and abs(pred - act) >= 0.05
                        else "NORMAL"))
                    )
                    if anom_type != "NORMAL":
                        mem_mgr.retain(
                            content=f"Evaluated forecast for {reg} on {target_d}: Predicted ${pred:.4f}, Actual ${act:.4f}, Error ${err:+.4f}/gal ({anom_type})",
                            region=reg,
                            memory_type="anomaly_shock",
                            anomaly_type=anom_type,
                            error_dollars=err,
                            predicted_price=pred,
                            actual_price=act,
                            forecast_target_date=target_d,
                            metadata={"provenance_source": str(row.get("data_source_provenance", row.get("provenance_source", "yfinance")))}
                        )
            except Exception as e:
                logger.debug(f"Agent memory retention notice: {e}")
            
    return history_df


def backfill_new_region_history(
    test_dates,
    base_prices,
    predicted_prices,
    region: str,
    model_version: Optional[str] = None,
    forecast_horizon_days: int = 5,
    quant_baseline_prices: Optional[Any] = None,
    llm_price_pressures: Optional[Any] = None,
    llm_supply_disruptions: Optional[Any] = None
) -> int:
    """
    Backfills historical test split predictions for a newly added region into prediction_history.csv
    and automatically matches/evaluates mature target dates against ground-truth market prices (Issue #314, #390).
    """
    if model_version is None:
        try:
            from src.version import get_model_version
            model_version = get_model_version().replace(" ", "-")
        except Exception:
            model_version = "v1.6-Ipatieff"

    skip_backfill = os.environ.get("MIDGLEY_SKIP_BACKFILL") == "1" or (
        os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("TESTING") != "1"
        and os.environ.get("MIDGLEY_FORCE_BACKFILL") != "1"
    )
    if skip_backfill:
        logger.info(
            f"Skipping historical backfill for {region} ({forecast_horizon_days}d) - "
            f"policy enforces offloading backfills to local dev environment."
        )
        return 0

    # Fast skip if history has already been backfilled in database (Turso / SQLite)
    try:
        from src.db.client import get_db
        db = get_db()
        db_rows = db.execute(
            "SELECT COUNT(*) as cnt FROM forecasts WHERE region = ? AND model_version = ? AND horizon = ?",
            (region, model_version, forecast_horizon_days)
        )
        if db_rows and db_rows[0].get("cnt", 0) >= 30:
            logger.debug(f"History already backfilled in database for {region} ({model_version}, {forecast_horizon_days}d). Skipping redundant backfill.")
            return 0
    except Exception as e:
        logger.debug(f"Notice checking database history in backfill_new_region_history: {e}")

    # Fast skip if history has already been backfilled in local CSV ledger (Issue #591)
    if os.path.exists(HISTORY_CSV_PATH):
        try:
            hist_df = read_prediction_history(HISTORY_CSV_PATH)
            if not hist_df.empty and 'region' in hist_df.columns and 'model_version' in hist_df.columns:
                mask = (hist_df['region'] == region) & (hist_df['model_version'] == model_version)
                if 'forecast_horizon_days' in hist_df.columns:
                    mask = mask & (hist_df['forecast_horizon_days'].fillna(5).astype(int) == forecast_horizon_days)
                if mask.sum() >= 30:
                    logger.debug(f"History already backfilled for {region} ({model_version}, {forecast_horizon_days}d). Skipping redundant backfill.")
                    return 0
        except Exception as e:
            logger.debug(f"Notice checking existing history in backfill_new_region_history: {e}")

    dates_arr = getattr(test_dates, 'values', test_dates)
    base_arr = getattr(base_prices, 'values', base_prices)
    pred_arr = getattr(predicted_prices, 'values', predicted_prices)

    log_dict = {
        'date': dates_arr,
        'current_price': base_arr,
        'predicted_5d_price': pred_arr,
        'forecast_horizon_days': forecast_horizon_days
    }
    if quant_baseline_prices is not None:
        log_dict['quant_baseline_5d_price'] = getattr(quant_baseline_prices, 'values', quant_baseline_prices)
    if llm_price_pressures is not None:
        log_dict['llm_price_pressure'] = getattr(llm_price_pressures, 'values', llm_price_pressures)
    if llm_supply_disruptions is not None:
        log_dict['llm_supply_disruption'] = getattr(llm_supply_disruptions, 'values', llm_supply_disruptions)

    pred_log_df = pd.DataFrame(log_dict)
    base_num = pd.to_numeric(pred_log_df['current_price'], errors='coerce')
    pred_num = pd.to_numeric(pred_log_df['predicted_5d_price'], errors='coerce')
    finite_mask = (
        base_num.notna()
        & pred_num.notna()
        & np.isfinite(base_num.to_numpy(dtype=float, na_value=np.nan))
        & np.isfinite(pred_num.to_numpy(dtype=float, na_value=np.nan))
    )
    pred_log_df = pred_log_df.loc[finite_mask].reset_index(drop=True)
    if pred_log_df.empty:
        logger.debug(
            f"Skipping historical backfill for {region} ({forecast_horizon_days}d): "
            "no rows with finite causal base and predicted prices."
        )
        return 0
    
    n_logged = log_predictions(
        pred_log_df, 
        region=region, 
        model_version=model_version, 
        run_type="RETROSPECTIVE_BACKTEST",
        forecast_horizon_days=forecast_horizon_days,
        is_retroactive_backtest=True
    )
    backfill_actual_prices_and_evaluate()
    logger.info(f"Backfilled and evaluated {n_logged} historical prediction records for region '{region}' ({forecast_horizon_days}d horizon).")
    return n_logged


STANDARD_EVALUATION_WINDOW_DAYS = 30


def _normalize_as_of_timestamp(as_of_date: Optional[Union[str, pd.Timestamp]]) -> pd.Timestamp:
    """Normalizes an optional as_of_date into a tz-naive date-level Timestamp (or pd.NaT)."""
    if as_of_date is None:
        return pd.NaT
    ts = pd.to_datetime(as_of_date, errors='coerce')
    if pd.isna(ts):
        return pd.NaT
    if getattr(ts, 'tzinfo', None) is not None:
        ts = ts.tz_convert('UTC').tz_localize(None)
    return ts.normalize()


def _is_test_region_identifier(region: Any) -> bool:
    """Returns True if region represents a test fixture/artifact."""
    reg_str = str(region or "").strip()
    if not reg_str:
        return True
    lower = reg_str.lower()
    return lower.startswith("test_") or "test" in lower


def generate_performance_report(
    window_days: int | str = STANDARD_EVALUATION_WINDOW_DAYS,
    include_retroactive: bool = False,
    as_of_date: Optional[Union[str, pd.Timestamp]] = None,
) -> pd.DataFrame:
    """
    Calculates summary performance metrics aggregated by Model Version and Region
    using the standardized evaluation window (default: 30-day rolling prospective window, Issue #783).
    """
    df = backfill_actual_prices_and_evaluate()
    if df.empty or df['actual_5d_price'].dropna().empty:
        print("\n[Prediction Tracker] No completed prediction evaluations available yet.")
        return pd.DataFrame()

    evaluated_df = filter_evaluated_history_by_window(
        df,
        window_days=window_days,
        include_retroactive=include_retroactive,
        as_of_date=as_of_date,
    )
    if evaluated_df.empty:
        print("\n[Prediction Tracker] No completed prediction evaluations available in standardized window.")
        return pd.DataFrame()

    evaluated_df = evaluated_df[~evaluated_df['region'].apply(_is_test_region_identifier)].copy()
    if evaluated_df.empty:
        return pd.DataFrame()

    report_rows = []
    grouped = evaluated_df.groupby(['region', 'model_version'])

    for (region, version), group in grouped:
        mae = group['error_dollars'].mean()
        rmse = np.sqrt((group['error_dollars'] ** 2).mean())
        hit_rate = group['directional_hit'].mean() * 100.0
        n_eval = len(group)
        n_days = int(group['target_dt'].dt.normalize().nunique()) if 'target_dt' in group.columns else n_eval

        report_rows.append({
            "Region": region,
            "Model Version": version,
            "Evaluated Days": n_days,
            "Evaluated Obs": n_eval,
            "MAE ($/gal)": round(mae, 4),
            "RMSE ($/gal)": round(rmse, 4),
            "Directional Accuracy (%)": round(hit_rate, 2)
        })

    report_df = pd.DataFrame(report_rows)
    return report_df


def _infer_horizon_days(row) -> int:
    """Infers the forecast horizon in trading/business days from record or date difference."""
    if 'forecast_horizon_days' in row and pd.notna(row['forecast_horizon_days']):
        try:
            val = int(float(row['forecast_horizon_days']))
            if 1 <= val <= 30:
                return val
        except (ValueError, TypeError):
            pass
    try:
        if pd.notna(row.get('forecast_target_date')) and pd.notna(row.get('log_timestamp')):
            log_d = str(row['log_timestamp'])[:10]
            tgt_d = str(row['forecast_target_date'])[:10]
            if tgt_d > log_d:
                bdays = int(np.busday_count(log_d, tgt_d))
                return max(1, min(30, bdays))
    except Exception:
        pass
    return 5


def filter_evaluated_history_by_window(
    df: pd.DataFrame, 
    window_days: int | str = STANDARD_EVALUATION_WINDOW_DAYS, 
    region: str = None,
    horizon_days: Optional[int | str] = None,
    include_retroactive: bool = False,
    as_of_date: Optional[Union[str, pd.Timestamp]] = None,
    pre_sanitized: bool = False,
) -> pd.DataFrame:
    """
    Filters evaluated prediction history records by rolling window (in days), region, forecast horizon,
    retroactive backtest status, and optional PIT as_of_date cutoff (Issue #389, #732, #783).
    When as_of_date is supplied, both the upper PIT cutoff (target_dt <= as_of_date) and the rolling
    window anchor (target_dt >= as_of_date - window_days) are locked to as_of_date so cross-region
    and cross-branch comparisons share an identical calendar evaluation period.
    """
    if df.empty or 'actual_5d_price' not in df.columns:
        return pd.DataFrame()

    eval_df = df.dropna(subset=['actual_5d_price']).copy()
    if eval_df.empty:
        return eval_df

    if not include_retroactive:
        if 'is_retroactive_backtest' in eval_df.columns:
            is_retro = eval_df['is_retroactive_backtest'].astype(str).str.strip().str.lower().isin(['true', '1', '1.0', 't'])
            eval_df = eval_df[~is_retro]
        if 'run_type' in eval_df.columns:
            is_backtest_run = eval_df['run_type'].astype(str).str.upper().str.contains('BACKTEST', na=False)
            eval_df = eval_df[~is_backtest_run]

    if eval_df.empty:
        return eval_df

    # Exclude PADD-fallback-contaminated isolated-basis actuals before any single-region slicing
    # so dashboards, APIs, scoreboards, and live guardrails never consume proxy actuals (Issue #785).
    if not pre_sanitized:
        try:
            from src.eia_retail_feed import ISOLATED_BASIS_REGIONS
            reg_filter_lower = str(region).lower() if region and str(region).lower() not in ["all", "none", ""] else None
            iso_lower = {r.lower() for r in ISOLATED_BASIS_REGIONS}
            if reg_filter_lower is None or reg_filter_lower in iso_lower:
                padd_mask = _detect_isolated_basis_padd_contamination_mask(eval_df)
                if padd_mask.any():
                    eval_df = eval_df[~padd_mask]
        except Exception:
            pass

    if eval_df.empty:
        return eval_df

    if region and str(region).lower() not in ["all", "none", ""]:
        reg_target = str(region).lower()
        eval_df = eval_df[eval_df['region'].astype(str).str.lower() == reg_target]

    if eval_df.empty:
        return eval_df

    # Exclude implausible non-fuel / corrupted actual, base, or predicted price scales
    # (e.g., $275k FRED retail sales or unscaled wholesale/national prices < $4.00 in CA) (Issues #734, #781, #866)
    if 'region' in eval_df.columns:
        plausible_mask = vectorized_record_scale_plausibility_mask(eval_df)
        if not plausible_mask.all():
            eval_df = eval_df[plausible_mask]

    if eval_df.empty:
        return eval_df

    eval_df['target_dt'] = pd.to_datetime(
        eval_df['forecast_target_date'].astype(str).str.slice(0, 10),
        errors='coerce',
    )
    eval_df = eval_df.dropna(subset=['target_dt']).sort_values('target_dt')

    as_of_ts = _normalize_as_of_timestamp(as_of_date)
    as_of_cutoff_ts: Optional[pd.Timestamp] = None
    if as_of_date is not None:
        from src.eia_retail_feed import _parse_utc_timestamp
        as_of_cutoff_ts = _parse_utc_timestamp(as_of_date, date_only_end_of_day=True)

    if pd.notna(as_of_ts) and not eval_df.empty:
        eval_df = eval_df[eval_df['target_dt'] <= as_of_ts]
        if (
            not eval_df.empty
            and as_of_cutoff_ts is not None
            and 'actual_generation_timestamp' in eval_df.columns
        ):
            def _gen_ts_is_available(raw_val: Any) -> bool:
                if raw_val is None:
                    return True
                try:
                    if pd.isna(raw_val):
                        return True
                except Exception:
                    pass
                s_val = str(raw_val).strip()
                if not s_val or s_val.lower() in ("nan", "nat", "none"):
                    return True
                parsed_gen = _parse_utc_timestamp(raw_val, date_only_end_of_day=False)
                if parsed_gen is None:
                    return False
                return bool(parsed_gen <= as_of_cutoff_ts)

            eval_df = eval_df[eval_df['actual_generation_timestamp'].apply(_gen_ts_is_available)]

    if eval_df.empty:
        return eval_df

    if window_days is not None and str(window_days).lower() != "all":
        try:
            w_int = int(window_days)
            anchor_dt = as_of_ts if pd.notna(as_of_ts) else eval_df['target_dt'].max()
            cutoff_dt = anchor_dt - pd.to_timedelta(w_int, unit='D')
            eval_df = eval_df[eval_df['target_dt'] >= cutoff_dt]
        except (ValueError, TypeError):
            pass

    if eval_df.empty:
        return eval_df

    if horizon_days is not None and str(horizon_days).lower() not in ["all", "none", ""]:
        try:
            h_int = int(horizon_days)
            if 'forecast_horizon_days' in eval_df.columns:
                h_num = pd.to_numeric(eval_df['forecast_horizon_days'], errors='coerce')
                valid_h = h_num.notna() & (h_num >= 1) & (h_num <= 30)
                inferred = pd.Series(5, index=eval_df.index, dtype=int)
                if valid_h.any():
                    inferred.loc[valid_h] = h_num.loc[valid_h].astype(int)
                missing_h = ~valid_h
                if missing_h.any():
                    inferred.loc[missing_h] = eval_df.loc[missing_h].apply(_infer_horizon_days, axis=1)
            else:
                inferred = eval_df.apply(_infer_horizon_days, axis=1)
            eval_df = eval_df[inferred == h_int]
        except (ValueError, TypeError):
            pass

    return eval_df


def _compute_scoreboard_metrics_from_filtered(
    filtered_df: pd.DataFrame,
    window_days: int | str = STANDARD_EVALUATION_WINDOW_DAYS,
    region: Optional[str] = None,
    horizon_days: Optional[int | str] = None,
    include_retroactive: bool = False,
    as_of_date: Optional[Union[str, pd.Timestamp]] = None,
) -> dict:
    """Computes scoreboard metric dictionary from an already-filtered DataFrame with `target_dt`."""
    h_filter = int(horizon_days) if (horizon_days is not None and str(horizon_days).lower() not in ["all", "none", ""]) else "All"
    as_of_ts = _normalize_as_of_timestamp(as_of_date)

    win_end_ts = as_of_ts if pd.notna(as_of_ts) else (filtered_df['target_dt'].max() if not filtered_df.empty else pd.NaT)
    win_start_ts = pd.NaT
    if pd.notna(win_end_ts) and window_days is not None and str(window_days).lower() != "all":
        try:
            win_start_ts = win_end_ts - pd.to_timedelta(int(window_days), unit='D')
        except (ValueError, TypeError):
            win_start_ts = filtered_df['target_dt'].min() if not filtered_df.empty else pd.NaT
    elif not filtered_df.empty:
        win_start_ts = filtered_df['target_dt'].min()

    window_start_str = win_start_ts.strftime("%Y-%m-%d") if pd.notna(win_start_ts) else None
    window_end_str = win_end_ts.strftime("%Y-%m-%d") if pd.notna(win_end_ts) else None

    if filtered_df.empty:
        return {
            "window_days": window_days,
            "window_start_date": window_start_str,
            "window_end_date": window_end_str,
            "region_filter": region or "All",
            "horizon_filter": h_filter,
            "include_retroactive": include_retroactive,
            "evaluated_days": 0,
            "total_evaluations": 0,
            "quant_compared_evaluations": 0,
            "llm_active_evaluations": 0,
            "llm_tie_evaluations": 0,
            "mae_dollars": 0.0,
            "mae_dollars_exact": 0.0,
            "rmse_dollars": 0.0,
            "mape_pct": 0.0,
            "directional_hit_rate_pct": 0.0,
            "naive_persistence_mae": 0.0,
            "naive_persistence_mae_exact": 0.0,
            "quant_baseline_mae": None,
            "quant_baseline_mae_exact": None,
            "quant_compared_hybrid_mae": None,
            "quant_compared_hybrid_mae_exact": None,
            "model_uplift_mae_pct": 0.0,
            "llm_mae_uplift_pct": None,
            "model_vs_persistence_win_rate_pct": 0.0,
            "llm_vs_quant_win_rate_pct": None,
            "llm_active_win_rate_pct": None,
            "empirical_95ci_coverage_pct": 0.0,
        }

    actuals = filtered_df['actual_5d_price'].astype(float).values
    preds = filtered_df['predicted_5d_price'].astype(float).values
    bases = filtered_df['current_base_price'].astype(float).values
    hits = filtered_df['directional_hit'].astype(float).values

    n_eval = len(filtered_df)
    n_days = int(filtered_df['target_dt'].dt.normalize().nunique()) if 'target_dt' in filtered_df.columns else n_eval
    hybrid_errors = np.abs(actuals - preds)
    mae = float(np.mean(hybrid_errors))
    rmse = float(np.sqrt(np.mean((actuals - preds) ** 2)))
    mape = float(np.mean(np.abs((actuals - preds) / actuals)) * 100.0)
    hit_rate = float(np.mean(hits) * 100.0)

    # Empirical 95% Confidence Interval Coverage Hit Rate (Issue #394)
    if 'within_95ci_hit' in filtered_df.columns and filtered_df['within_95ci_hit'].notna().any():
        ci_hits = filtered_df['within_95ci_hit'].dropna().astype(float)
        ci_coverage = float(ci_hits.mean() * 100.0) if len(ci_hits) > 0 else 0.0
    else:
        ci_coverage = 0.0

    naive_errors = np.abs(actuals - bases)
    naive_mae = float(np.mean(naive_errors)) if len(naive_errors) > 0 else 0.0

    if naive_mae > 0:
        model_uplift = float(((naive_mae - mae) / naive_mae) * 100.0)
    elif n_eval > 0 and mae > 1e-12:
        model_uplift = -100.0
    else:
        model_uplift = 0.0

    # Model vs Persistence win rate & LLM vs Quant win rate (Issues #390, #789)
    pers_wins = int((hybrid_errors <= naive_errors).sum())
    model_vs_pers_win_rate = float((pers_wins / n_eval) * 100.0)

    quant_compared_evaluations = 0
    quant_mae: Optional[float] = None
    q_hybrid_mae: Optional[float] = None
    llm_active_evaluations = 0
    llm_tie_evaluations = 0
    llm_vs_quant_win_rate: Optional[float] = None
    llm_active_win_rate: Optional[float] = None
    llm_mae_uplift_pct: Optional[float] = None

    if 'quant_baseline_5d_price' in filtered_df.columns:
        raw_quant_series = pd.to_numeric(filtered_df['quant_baseline_5d_price'], errors='coerce')
        raw_quant_arr = raw_quant_series.to_numpy(dtype=float, na_value=np.nan)
        valid_q_mask = np.isfinite(raw_quant_arr)
    else:
        raw_quant_arr = np.full(n_eval, np.nan, dtype=float)
        valid_q_mask = np.zeros(n_eval, dtype=bool)

    if valid_q_mask.any():
        # Strictly evaluate LLM vs Pure Quant over rows with genuine quant_baseline_5d_price
        # (never silently substitute naive persistence current_base_price for missing rows, Issues #789, #884).
        q_actuals = actuals[valid_q_mask]
        q_preds = preds[valid_q_mask]
        q_quant = raw_quant_arr[valid_q_mask]
        q_hybrid_errors = np.abs(q_actuals - q_preds)
        q_quant_errors = np.abs(q_actuals - q_quant)
        quant_compared_evaluations = int(len(q_quant))
        quant_mae = float(np.mean(q_quant_errors))
        q_hybrid_mae = float(np.mean(q_hybrid_errors))
        if quant_mae > 0:
            llm_mae_uplift_pct = float(((quant_mae - q_hybrid_mae) / quant_mae) * 100.0)
        elif q_hybrid_mae > 1e-12:
            llm_mae_uplift_pct = -100.0
        else:
            llm_mae_uplift_pct = 0.0

        llm_wins = int((q_hybrid_errors <= q_quant_errors).sum())
        llm_vs_quant_win_rate = float((llm_wins / quant_compared_evaluations) * 100.0)

        active_mask = np.abs(q_preds - q_quant) > 1e-6
        llm_active_evaluations = int(active_mask.sum())
        llm_tie_evaluations = int(quant_compared_evaluations - llm_active_evaluations)
        if llm_active_evaluations > 0:
            active_wins = int((q_hybrid_errors[active_mask] < q_quant_errors[active_mask]).sum())
            llm_active_win_rate = float((active_wins / llm_active_evaluations) * 100.0)

    return {
        "window_days": window_days,
        "window_start_date": window_start_str,
        "window_end_date": window_end_str,
        "region_filter": region or "All",
        "horizon_filter": h_filter,
        "include_retroactive": include_retroactive,
        "evaluated_days": n_days,
        "total_evaluations": n_eval,
        "quant_compared_evaluations": quant_compared_evaluations,
        "llm_active_evaluations": llm_active_evaluations,
        "llm_tie_evaluations": llm_tie_evaluations,
        "mae_dollars": round(mae, 4),
        "mae_dollars_exact": float(mae),
        "rmse_dollars": round(rmse, 4),
        "mape_pct": round(mape, 2),
        "directional_hit_rate_pct": round(hit_rate, 2),
        "naive_persistence_mae": round(naive_mae, 4),
        "naive_persistence_mae_exact": float(naive_mae),
        "quant_baseline_mae": round(quant_mae, 4) if quant_mae is not None else None,
        "quant_baseline_mae_exact": float(quant_mae) if quant_mae is not None else None,
        "quant_compared_hybrid_mae": round(q_hybrid_mae, 4) if q_hybrid_mae is not None else None,
        "quant_compared_hybrid_mae_exact": float(q_hybrid_mae) if q_hybrid_mae is not None else None,
        "model_uplift_mae_pct": round(model_uplift, 2),
        "llm_mae_uplift_pct": round(llm_mae_uplift_pct, 2) if llm_mae_uplift_pct is not None else None,
        "model_vs_persistence_win_rate_pct": round(model_vs_pers_win_rate, 2),
        "llm_vs_quant_win_rate_pct": round(llm_vs_quant_win_rate, 2) if llm_vs_quant_win_rate is not None else None,
        "llm_active_win_rate_pct": round(llm_active_win_rate, 2) if llm_active_win_rate is not None else None,
        "empirical_95ci_coverage_pct": round(ci_coverage, 2),
    }


def compute_rolling_scoreboard_metrics(
    window_days: int | str = STANDARD_EVALUATION_WINDOW_DAYS, 
    region: str = None,
    horizon_days: Optional[int | str] = None,
    include_retroactive: bool = False,
    df: Optional[pd.DataFrame] = None,
    as_of_date: Optional[Union[str, pd.Timestamp]] = None,
) -> dict:
    """
    Computes rolling performance metrics (MAE, RMSE, MAPE, Directional Hit Rate %,
    Naive Persistence Baseline MAE, and Model MAE Uplift %) over a given rolling day window and horizon.
    Reports both distinct evaluated calendar days (`evaluated_days`) and total evaluated forecast
    observations (`total_evaluations`), along with explicit `window_start_date` and `window_end_date` bounds.
    """
    if df is None:
        df = backfill_actual_prices_and_evaluate()
    filtered_df = filter_evaluated_history_by_window(
        df, 
        window_days=window_days, 
        region=region, 
        horizon_days=horizon_days,
        include_retroactive=include_retroactive,
        as_of_date=as_of_date,
    )
    return _compute_scoreboard_metrics_from_filtered(
        filtered_df,
        window_days=window_days,
        region=region,
        horizon_days=horizon_days,
        include_retroactive=include_retroactive,
        as_of_date=as_of_date,
    )


def compute_regional_scoreboard_breakdown(
    window_days: int | str = STANDARD_EVALUATION_WINDOW_DAYS,
    horizon_days: Optional[int | str] = None,
    include_retroactive: bool = False,
    df: Optional[pd.DataFrame] = None,
    as_of_date: Optional[Union[str, pd.Timestamp]] = None,
    pre_sanitized: bool = False,
) -> list[dict]:
    """Computes rolling performance metrics for each active region under optional horizon and PIT as_of_date filters."""
    if df is None:
        df = backfill_actual_prices_and_evaluate()
    if df.empty or 'actual_5d_price' not in df.columns:
        return []

    as_of_ts = _normalize_as_of_timestamp(as_of_date)
    # When as_of_date is supplied, all regions share the exact same rolling calendar window,
    # so we can filter once upfront; otherwise filter globally on non-window predicates and
    # apply each region's own max-date window anchor below.
    upfront_window = window_days if pd.notna(as_of_ts) else "all"
    base_df = filter_evaluated_history_by_window(
        df,
        window_days=upfront_window,
        region=None,
        horizon_days=horizon_days,
        include_retroactive=include_retroactive,
        as_of_date=as_of_date,
        pre_sanitized=pre_sanitized,
    )
    if base_df.empty or 'region' not in base_df.columns:
        return []

    regions = [
        str(r)
        for r in base_df['region'].dropna().unique()
        if pd.notna(r) and str(r).strip() and not _is_test_region_identifier(r)
    ]
    if not regions:
        return []

    reg_lower_series = base_df['region'].astype(str).str.lower()
    grouped = {k: grp for k, grp in base_df.groupby(reg_lower_series, sort=False)}
    breakdown = []

    apply_per_region_window = (
        pd.isna(as_of_ts)
        and window_days is not None
        and str(window_days).lower() != "all"
    )
    w_delta = None
    if apply_per_region_window:
        try:
            w_delta = pd.to_timedelta(int(window_days), unit='D')
        except (ValueError, TypeError):
            apply_per_region_window = False

    for reg in sorted(regions):
        reg_df = grouped.get(reg.lower())
        if reg_df is None or reg_df.empty:
            continue
        if apply_per_region_window and w_delta is not None:
            cutoff_dt = reg_df['target_dt'].max() - w_delta
            reg_df = reg_df[reg_df['target_dt'] >= cutoff_dt]
            if reg_df.empty:
                continue

        metrics = _compute_scoreboard_metrics_from_filtered(
            reg_df,
            window_days=window_days,
            region=reg,
            horizon_days=horizon_days,
            include_retroactive=include_retroactive,
            as_of_date=as_of_date,
        )
        if metrics["total_evaluations"] > 0:
            breakdown.append({
                "region": reg,
                "evaluated_days": metrics["evaluated_days"],
                "evaluations": metrics["total_evaluations"],
                "window_start_date": metrics["window_start_date"],
                "window_end_date": metrics["window_end_date"],
                "mae_dollars": metrics["mae_dollars"],
                "rmse_dollars": metrics["rmse_dollars"],
                "mape_pct": metrics["mape_pct"],
                "directional_hit_rate_pct": metrics["directional_hit_rate_pct"],
                "naive_persistence_mae": metrics["naive_persistence_mae"],
                "quant_baseline_mae": metrics.get("quant_baseline_mae"),
                "quant_compared_hybrid_mae": metrics.get("quant_compared_hybrid_mae"),
                "model_uplift_mae_pct": metrics["model_uplift_mae_pct"],
                "llm_mae_uplift_pct": metrics.get("llm_mae_uplift_pct"),
                "model_vs_persistence_win_rate_pct": metrics.get("model_vs_persistence_win_rate_pct", 0.0),
                "llm_vs_quant_win_rate_pct": metrics.get("llm_vs_quant_win_rate_pct"),
                "llm_active_win_rate_pct": metrics.get("llm_active_win_rate_pct"),
                "llm_active_evaluations": metrics.get("llm_active_evaluations", 0),
                "llm_tie_evaluations": metrics.get("llm_tie_evaluations", 0),
                "quant_compared_evaluations": metrics.get("quant_compared_evaluations", 0),
                "empirical_95ci_coverage_pct": metrics["empirical_95ci_coverage_pct"],
            })

    return breakdown


def compute_horizon_scoreboard_breakdown(
    window_days: int | str = STANDARD_EVALUATION_WINDOW_DAYS, 
    region: str = None,
    horizons: Optional[list[int]] = None,
    include_retroactive: bool = False,
    df: Optional[pd.DataFrame] = None,
    as_of_date: Optional[Union[str, pd.Timestamp]] = None,
) -> list[dict]:
    """
    Computes rolling performance metrics broken down across discrete forecast horizons (1d through 5d).
    """
    if horizons is None:
        horizons = [1, 2, 3, 4, 5]

    if df is None:
        df = backfill_actual_prices_and_evaluate()

    breakdown = []
    horizon_labels = {
        1: "1-Day (24h Ahead)",
        2: "2-Day (48h Ahead)",
        3: "3-Day (72h Ahead)",
        4: "4-Day (96h Ahead)",
        5: "5-Day (1-Week Ahead)"
    }

    for h in horizons:
        metrics = compute_rolling_scoreboard_metrics(
            window_days=window_days, 
            region=region, 
            horizon_days=h,
            include_retroactive=include_retroactive,
            df=df,
            as_of_date=as_of_date,
        )
        label = horizon_labels.get(h, f"{h}-Day Forward")
        breakdown.append({
            "horizon_days": h,
            "horizon_label": label,
            "evaluated_days": metrics["evaluated_days"],
            "evaluations": metrics["total_evaluations"],
            "window_start_date": metrics["window_start_date"],
            "window_end_date": metrics["window_end_date"],
            "mae_dollars": metrics["mae_dollars"],
            "rmse_dollars": metrics["rmse_dollars"],
            "mape_pct": metrics["mape_pct"],
            "directional_hit_rate_pct": metrics["directional_hit_rate_pct"],
            "naive_persistence_mae": metrics["naive_persistence_mae"],
            "quant_baseline_mae": metrics.get("quant_baseline_mae"),
            "quant_compared_hybrid_mae": metrics.get("quant_compared_hybrid_mae"),
            "model_uplift_mae_pct": metrics["model_uplift_mae_pct"],
            "llm_mae_uplift_pct": metrics.get("llm_mae_uplift_pct"),
            "model_vs_persistence_win_rate_pct": metrics.get("model_vs_persistence_win_rate_pct", 0.0),
            "llm_vs_quant_win_rate_pct": metrics.get("llm_vs_quant_win_rate_pct"),
            "llm_active_win_rate_pct": metrics.get("llm_active_win_rate_pct"),
            "llm_active_evaluations": metrics.get("llm_active_evaluations", 0),
            "llm_tie_evaluations": metrics.get("llm_tie_evaluations", 0),
            "quant_compared_evaluations": metrics.get("quant_compared_evaluations", 0),
            "empirical_95ci_coverage_pct": metrics["empirical_95ci_coverage_pct"],
        })

    return breakdown


def get_recent_evaluated_records(
    region: str = None, 
    limit: int = 50,
    horizon_days: Optional[int | str] = None,
    include_retroactive: bool = False,
    df: Optional[pd.DataFrame] = None
) -> list[dict]:
    """Returns chronologically sorted evaluated forecast records."""
    if df is None:
        df = backfill_actual_prices_and_evaluate()
    filtered_df = filter_evaluated_history_by_window(
        df, 
        window_days="all", 
        region=region, 
        horizon_days=horizon_days,
        include_retroactive=include_retroactive
    )

    if filtered_df.empty:
        return []

    recent_df = filtered_df.tail(limit).copy()
    records = []

    for idx, row in recent_df.iterrows():
        h_val = int(float(row.get("forecast_horizon_days"))) if pd.notna(row.get("forecast_horizon_days")) else _infer_horizon_days(row)
        records.append({
            "log_timestamp": str(row.get("log_timestamp", "")),
            "forecast_target_date": str(row.get("forecast_target_date", "")),
            "forecast_horizon_days": h_val,
            "region": str(row.get("region", "")),
            "model_version": str(row.get("model_version", "")),
            "current_base_price": float(row.get("current_base_price", 0.0)),
            "predicted_5d_price": float(row.get("predicted_5d_price", 0.0)),
            "actual_5d_price": float(row.get("actual_5d_price", 0.0)),
            "predicted_direction": str(row.get("predicted_direction", "")),
            "actual_direction": str(row.get("actual_direction", "")),
            "error_dollars": round(float(row.get("error_dollars", 0.0)), 4),
            "directional_hit": int(row.get("directional_hit", 0)),
            "is_retroactive_backtest": bool(str(row.get("is_retroactive_backtest", "False")).lower() in ["true", "1", "1.0", "t"])
        })

    return records


def compute_mlops_observability_summary(
    window_days: int | str = STANDARD_EVALUATION_WINDOW_DAYS,
    include_retroactive: bool = False,
    df: Optional[pd.DataFrame] = None,
    as_of_date: Optional[Union[str, pd.Timestamp]] = None,
    pre_sanitized: bool = False,
) -> dict:
    """
    Computes MLOps observability statistics over evaluated predictions:
    - LLM Intelligence Augmentation Win Rate (vs Pure Quant Baseline)
    - 95% Confidence Interval Coverage Hit Rate %
    - Average LLM Price Pressure & Supply Disruption
    - Performance Breakdown by Data Source Provenance
    """
    if df is None:
        df = backfill_actual_prices_and_evaluate()
    filtered_df = filter_evaluated_history_by_window(
        df, 
        window_days=window_days, 
        include_retroactive=include_retroactive,
        as_of_date=as_of_date,
        pre_sanitized=pre_sanitized,
    )

    if filtered_df.empty:
        return {
            "window_days": window_days,
            "include_retroactive": include_retroactive,
            "evaluated_days": 0,
            "total_evaluations": 0,
            "quant_compared_evaluations": 0,
            "llm_active_evaluations": 0,
            "llm_tie_evaluations": 0,
            "llm_augmentation_win_rate_pct": None,
            "llm_active_win_rate_pct": None,
            "llm_mae_uplift_pct": None,
            "hybrid_mae_dollars": 0.0,
            "quant_baseline_mae": None,
            "quant_compared_hybrid_mae": None,
            "model_vs_persistence_win_rate_pct": 0.0,
            "ci_95_coverage_pct": 0.0,
            "avg_llm_price_pressure": 0.0,
            "avg_llm_supply_disruption": 0.0,
            "provenance_breakdown": {}
        }

    # Reuse the single canonical scoreboard evaluator so MLOps observability and rolling
    # scoreboards never diverge on pure-quant comparison or tie accounting (Issue #789).
    sb = _compute_scoreboard_metrics_from_filtered(
        filtered_df,
        window_days=window_days,
        region=None,
        horizon_days=None,
        include_retroactive=include_retroactive,
        as_of_date=as_of_date,
    )
    n_eval = sb["total_evaluations"]
    n_days = sb["evaluated_days"]

    # 3. Average Feature Attribution Scores
    avg_pressure = float(filtered_df['llm_price_pressure'].dropna().mean()) if 'llm_price_pressure' in filtered_df.columns and filtered_df['llm_price_pressure'].notna().any() else 0.0
    avg_disruption = float(filtered_df['llm_supply_disruption'].dropna().mean()) if 'llm_supply_disruption' in filtered_df.columns and filtered_df['llm_supply_disruption'].notna().any() else 0.0

    # 4. Vectorized Data Source Provenance Breakdown (Issue #850)
    provenance_bdown = {}
    if 'data_source_provenance' in filtered_df.columns and 'error_dollars' in filtered_df.columns:
        prov_series = filtered_df['data_source_provenance']
        valid_prov = prov_series.notna()
        if valid_prov.any():
            err_series = pd.to_numeric(filtered_df.loc[valid_prov, 'error_dollars'], errors='coerce')
            prov_stats = err_series.groupby(prov_series.loc[valid_prov], sort=True).agg(['size', 'mean'])
            for prov, row_stats in prov_stats.iterrows():
                mean_val = row_stats['mean']
                provenance_bdown[str(prov)] = {
                    "count": int(row_stats['size']),
                    "mae_dollars": round(float(mean_val), 4) if pd.notna(mean_val) else float('nan'),
                }

    return {
        "window_days": window_days,
        "include_retroactive": include_retroactive,
        "evaluated_days": n_days,
        "total_evaluations": n_eval,
        "quant_compared_evaluations": sb["quant_compared_evaluations"],
        "llm_active_evaluations": sb["llm_active_evaluations"],
        "llm_tie_evaluations": sb["llm_tie_evaluations"],
        "llm_augmentation_win_rate_pct": sb["llm_vs_quant_win_rate_pct"],
        "llm_active_win_rate_pct": sb["llm_active_win_rate_pct"],
        "llm_mae_uplift_pct": sb["llm_mae_uplift_pct"],
        "hybrid_mae_dollars": sb["mae_dollars"],
        "quant_baseline_mae": sb["quant_baseline_mae"],
        "quant_compared_hybrid_mae": sb["quant_compared_hybrid_mae"],
        "model_vs_persistence_win_rate_pct": sb["model_vs_persistence_win_rate_pct"],
        "ci_95_coverage_pct": sb["empirical_95ci_coverage_pct"],
        "avg_llm_price_pressure": round(avg_pressure, 4),
        "avg_llm_supply_disruption": round(avg_disruption, 4),
        "provenance_breakdown": provenance_bdown
    }


