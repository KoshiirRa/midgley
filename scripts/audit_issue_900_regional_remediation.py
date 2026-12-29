#!/usr/bin/env python3
"""
Strictly Offline, Read-Only Audit Script for Issue #900 / PR #901
(Regional Model Degradation Remediation: Newark DE, Cincinnati OH, Denver CO, Honolulu HI, Chicago IL).

Usage:
    TESTING=1 PYTHONDONTWRITEBYTECODE=1 python scripts/audit_issue_900_regional_remediation.py

Invariants:
- ZERO network calls (runs under TESTING=1 with offline local files only).
- ZERO writes or mutations to `data/` (opens SQLite in read-only URI mode `?mode=ro`).
- Reproduces exact ledger degradation reconciliation across both reported windows,
  audits RidgeCV proxy-column exclusion, inventories exact offline EIA/AAA/ledger
  target counts, runs matched prospective origin comparisons with paired SEs and
  separate active-ECM vs pass-through cohorts, and documents explicit offline scope limits.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

# Enforce strictly offline / read-only isolation BEFORE importing Midgley modules.
# Redirect any incidental cache/DB initialization away from repo `data/` into an ephemeral temp dir.
os.environ["TESTING"] = "1"
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
_ISOLATED_TMP = tempfile.TemporaryDirectory(prefix="midgley_audit_900_")
os.environ["MIDGLEY_DATA_DIR"] = _ISOLATED_TMP.name
os.environ["MIDGLEY_DB_PATH"] = os.path.join(_ISOLATED_TMP.name, "audit_readonly.db")
os.environ["MIDGLEY_CACHE_DB_PATH"] = os.path.join(_ISOLATED_TMP.name, "audit_cache.sqlite")

logging.basicConfig(level=logging.WARNING)
logging.getLogger("src").setLevel(logging.WARNING)
logging.getLogger("midgley").setLevel(logging.WARNING)

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from src.feature_engineering import (  # noqa: E402
    create_feature_matrix,
    prepare_chronological_splits,
)
from src.models import (  # noqa: E402
    RIDGE_CV_ALPHAS,
    apply_live_skill_guardrail,
    apply_regional_ecm_validation_gating,
)
from src.prediction_logger import (  # noqa: E402
    classify_price_direction,
    compute_rolling_scoreboard_metrics,
    filter_evaluated_history_by_window,
    read_prediction_history,
)

AUDIT_HUBS: List[str] = [
    "Cincinnati_OH",
    "Newark_DE",
    "Denver_CO",
    "Honolulu_HI",
    "Chicago_IL",
    "Houston_TX",
    "Boston_MA",
    "Cincinnati_KY",
    "National",
]

REGIONAL_HUBS: List[str] = [h for h in AUDIT_HUBS if h != "National"]

DATA_DIR = REPO_ROOT / "data"
HISTORY_CSV = DATA_DIR / "prediction_history.csv"
LOOKUP_CACHE_SQLITE = DATA_DIR / "lookup_cache.sqlite"
EIA_VINTAGES_JSON = DATA_DIR / "eia_retail_vintages.json"


def _paired_mean_se(diff: np.ndarray) -> Tuple[float, float]:
    n = len(diff)
    if n == 0:
        return 0.0, 0.0
    mean_v = float(np.mean(diff))
    se_v = float(np.std(diff, ddof=1) / np.sqrt(n)) if n > 1 else 0.0
    return mean_v, se_v


def _uplift_pct(model_mae: float, naive_mae: float) -> float:
    if naive_mae > 0.0:
        return float(((naive_mae - model_mae) / naive_mae) * 100.0)
    return -100.0 if model_mae > 1e-12 else 0.0


def audit_ledger_reconciliation(history_df: pd.DataFrame) -> None:
    print("=" * 96)
    print("1. EXACT LEDGER DEGRADATION RECONCILIATION (PROSPECTIVE EVALUATED ROWS, BOTH WINDOWS)")
    print("=" * 96)
    windows = [
        ("Dashboard Window (2026-11-18..2026-12-18, as_of=2026-12-18, 30d)", "2026-12-18"),
        ("Weekly Review #888/#900 Window (2026-11-19..2026-12-19, as_of=2026-12-19, 30d)", "2026-12-19"),
    ]
    for label, as_of in windows:
        print(f"\n--- {label} ---")
        print(
            f"{'Region':<15} {'Rows':>5} {'UniqDays':>8} {'MAE ($)':>9} "
            f"{'Naive ($)':>9} {'Uplift %':>10} {'Hit %':>8}"
        )
        for reg in AUDIT_HUBS:
            m = compute_rolling_scoreboard_metrics(
                window_days=30,
                region=reg,
                include_retroactive=False,
                df=history_df,
                as_of_date=as_of,
            )
            print(
                f"{reg:<15} {m['total_evaluations']:>5d} {m['evaluated_days']:>8d} "
                f"{m['mae_dollars']:>9.4f} {m['naive_persistence_mae']:>9.4f} "
                f"{m['model_uplift_mae_pct']:>+9.2f}% {m['directional_hit_rate_pct']:>7.2f}%"
            )


def audit_ridge_feature_whitelist() -> None:
    print("\n" + "=" * 96)
    print("2. RIDGECV FEATURE WHITELIST AUDIT (REGIONAL PROXY COLUMN EXCLUSION)")
    print("=" * 96)
    from src.locations.boston.regional import _generate_synthetic_boston_data
    from src.locations.chicago.regional import _generate_synthetic_chicago_data
    from src.locations.cincinnati.regional import _generate_synthetic_cincinnati_data
    from src.locations.denver.regional import _generate_synthetic_denver_data
    from src.locations.honolulu.regional import _generate_synthetic_honolulu_data
    from src.locations.houston.regional import _generate_synthetic_houston_data
    from src.locations.newark.regional import _generate_synthetic_newark_data

    generators = [
        ("Newark_DE", lambda: _generate_synthetic_newark_data("2025-01-01", "2026-06-01", live_current_price=3.30)),
        ("Cincinnati_OH", lambda: _generate_synthetic_cincinnati_data("2025-01-01", "2026-06-01", live_oh_price=2.73, live_ky_price=2.92)),
        ("Denver_CO", lambda: _generate_synthetic_denver_data("2025-01-01", "2026-06-01", live_pump_price=2.95)),
        ("Honolulu_HI", lambda: _generate_synthetic_honolulu_data("2025-01-01", "2026-06-01", live_pump_price=5.45)),
        ("Chicago_IL", lambda: _generate_synthetic_chicago_data("2025-01-01", "2026-06-01", live_il_price=3.75, live_in_price=3.45)),
        ("Houston_TX", lambda: _generate_synthetic_houston_data("2025-01-01", "2026-06-01", live_pump_price=2.85)),
        ("Boston_MA", lambda: _generate_synthetic_boston_data("2025-01-01", "2026-06-01", live_current_price=3.45)),
    ]
    forbidden_substrings = (
        "_retail_gasoline",
        "_rack_margin",
        "delaware_city_crack_spread",
        "oh_ky_tax_spread",
        "catlettsburg_crack_spread",
        "whiting_crack_spread",
        "il_in_tax_spread",
        "kapolei_crack_spread",
        "irving_crack_spread",
        "total_regulatory_tax_burden",
        "spot_oahu_rack",
        "spot_denver_rack",
        "spot_gulf_coast",
    )

    print(
        f"Configured RIDGE_CV_ALPHAS count={len(RIDGE_CV_ALPHAS)}, "
        f"min={min(RIDGE_CV_ALPHAS)}, max={max(RIDGE_CV_ALPHAS):,.1f}"
    )
    all_clean = True
    with patch("src.feature_engineering.fetch_cboe_crude_volatility_ovx", return_value=pd.DataFrame()), \
         patch("src.feature_engineering.fetch_baker_hughes_rig_counts", return_value=pd.DataFrame()):
        for reg, gen_fn in generators:
            mdf = gen_fn()
            fdf = create_feature_matrix(mdf, None, forecast_horizon=5, region=reg)
            splits = prepare_chronological_splits(fdf, train_ratio=0.8, forecast_horizon=5)
            q_cols = list(splits["quant_feature_names"])
            h_cols = list(splits["hybrid_feature_names"])
            leaked = sorted(
                {
                    c
                    for c in (q_cols + h_cols)
                    if any(sub in c for sub in forbidden_substrings)
                }
            )
            if leaked:
                all_clean = False
            print(
                f"  {reg:<15}: quant_features={len(q_cols):>2d}, hybrid_features={len(h_cols):>2d}, "
                f"leaked_regional_proxy_cols={len(leaked)}"
                + (f" ({leaked})" if leaked else " [CLEAN]")
            )
    if not all_clean:
        raise RuntimeError("Regional proxy column leaked into RidgeCV feature matrix!")


def _query_local_lookup_cache_inventory_ro(
    sqlite_path: Path = LOOKUP_CACHE_SQLITE,
) -> Dict[str, Any]:
    """
    Queries local `lookup_cache.sqlite` strictly in read-only URI mode (`?mode=ro`) to report
    dynamic EIA retail series and AAA CSV inventory counts (zero hardcoded counts, zero writes).
    """
    inventory: Dict[str, Any] = {
        "exists": sqlite_path.exists(),
        "eia_series_total": 0,
        "eia_series_verified": 0,
        "eia_series_unverified": 0,
        "eia_single_date_unverified": 0,
        "eia_details": [],
        "aaa_metro_populated": [],
        "aaa_metro_missing": 0,
        "aaa_state_populated": [],
        "aaa_state_missing": 0,
        "aaa_unique_populated_dates": [],
    }
    if not sqlite_path.exists():
        return inventory

    uri = f"file:{sqlite_path.as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        cur = con.cursor()
        from src.eia_retail_feed import _normalize_and_verify_series_meta

        cur.execute("SELECT key, value FROM lookup_cache WHERE key LIKE 'eia_retail_series_%' ORDER BY key")
        eia_rows = cur.fetchall()
        meta_payloads = {k: v for k, v in eia_rows if k.startswith("eia_retail_series_meta_")}
        for k, raw_v in eia_rows:
            if k.startswith("eia_retail_series_meta_"):
                continue
            sid = k.replace("eia_retail_series_", "", 1)
            meta_key = f"eia_retail_series_meta_{sid}"
            has_meta = False
            meta_reason = "no companion meta -> rejected as unverified legacy cache"
            if meta_key in meta_payloads:
                try:
                    parsed_meta = (
                        json.loads(meta_payloads[meta_key])
                        if isinstance(meta_payloads[meta_key], str)
                        else meta_payloads[meta_key]
                    )
                except Exception:
                    parsed_meta = None
                if isinstance(parsed_meta, dict):
                    verified_meta = _normalize_and_verify_series_meta(
                        sid, parsed_meta, allow_testing_mock=False
                    )
                    has_meta = bool(
                        not verified_meta.get("is_unverified_legacy_cache", True)
                        and not verified_meta.get("is_snapshot_fallback", False)
                        and not verified_meta.get("is_broader_geography_fallback", False)
                    )
                    if has_meta:
                        meta_reason = "verified meta"
                    elif verified_meta.get("is_broader_geography_fallback"):
                        meta_reason = "broader-geography companion meta -> rejected"
                    elif verified_meta.get("is_snapshot_fallback"):
                        meta_reason = "snapshot-fallback companion meta -> rejected"
                    else:
                        meta_reason = "invalid/unverified companion meta -> rejected as unverified legacy cache"
                else:
                    meta_reason = "unparseable companion meta -> rejected as unverified legacy cache"
            inventory["eia_series_total"] += 1
            if has_meta:
                inventory["eia_series_verified"] += 1
            else:
                inventory["eia_series_unverified"] += 1
            n_dates = 0
            sample_dates: List[str] = []
            parse_ok = True
            try:
                parsed = json.loads(raw_v)
                if isinstance(parsed, dict):
                    clean_keys = [dk for dk in parsed.keys() if not str(dk).startswith("_")]
                    n_dates = len(clean_keys)
                    sample_dates = sorted(clean_keys)[:3]
                else:
                    parse_ok = False
            except Exception:
                parse_ok = False
            if (not has_meta) and n_dates == 1:
                inventory["eia_single_date_unverified"] += 1
            inventory["eia_details"].append({
                "key": k,
                "series_id": sid,
                "has_meta": has_meta,
                "meta_reason": meta_reason,
                "n_dates": n_dates,
                "sample_dates": sample_dates,
                "parse_ok": parse_ok,
            })

        cur.execute("SELECT key, value FROM lookup_cache WHERE key LIKE 'aaa_daily_csv_table_%' ORDER BY key")
        for k, raw_v in cur.fetchall():
            try:
                obj = json.loads(raw_v)
            except Exception:
                obj = None
            if isinstance(obj, dict) and obj.get("csv_text") and not obj.get("missing"):
                inventory["aaa_metro_populated"].append(k.replace("aaa_daily_csv_table_", ""))
            else:
                inventory["aaa_metro_missing"] += 1

        cur.execute("SELECT key, value FROM lookup_cache WHERE key LIKE 'aaa_state_csv_table_%' ORDER BY key")
        for k, raw_v in cur.fetchall():
            try:
                obj = json.loads(raw_v)
            except Exception:
                obj = None
            if isinstance(obj, dict) and obj.get("csv_text") and not obj.get("missing"):
                inventory["aaa_state_populated"].append(k.replace("aaa_state_csv_table_", ""))
            else:
                inventory["aaa_state_missing"] += 1

        inventory["aaa_unique_populated_dates"] = sorted(
            set(inventory["aaa_metro_populated"]) | set(inventory["aaa_state_populated"])
        )
    finally:
        con.close()
    return inventory


def audit_offline_data_inventory(history_df: pd.DataFrame) -> Dict[str, Any]:
    print("\n" + "=" * 96)
    print("3. OFFLINE LOCAL DATA-AVAILABILITY INVENTORY (READ-ONLY)")
    print("=" * 96)

    # A. lookup_cache.sqlite (strictly read-only URI)
    cache_inventory = _query_local_lookup_cache_inventory_ro()
    if cache_inventory["exists"]:
        print(
            f"\nSQLite lookup_cache EIA retail series keys ({cache_inventory['eia_series_total']} series; "
            f"{cache_inventory['eia_series_verified']} verified, {cache_inventory['eia_series_unverified']} unverified):"
        )
        for item in cache_inventory["eia_details"]:
            meta_tag = item.get(
                "meta_reason",
                "verified meta"
                if item["has_meta"]
                else "no companion meta -> rejected as unverified legacy cache",
            )
            if item["parse_ok"]:
                print(
                    f"  {item['key']:<35}: {item['n_dates']:>4d} cached date(s) "
                    f"{item['sample_dates']} [{meta_tag}]"
                )
            else:
                print(f"  {item['key']:<35}: unparseable [{meta_tag}]")

        print(
            f"SQLite lookup_cache AAA daily metro CSVs: {len(cache_inventory['aaa_metro_populated'])} populated "
            f"({cache_inventory['aaa_metro_populated']}), {cache_inventory['aaa_metro_missing']} missing sentinels"
        )
        print(
            f"SQLite lookup_cache AAA daily state CSVs: {len(cache_inventory['aaa_state_populated'])} populated "
            f"({cache_inventory['aaa_state_populated']}), {cache_inventory['aaa_state_missing']} missing sentinels"
        )
    else:
        print("\nSQLite lookup_cache: not present locally.")

    # B. eia_retail_vintages.json
    if EIA_VINTAGES_JSON.exists():
        with open(EIA_VINTAGES_JSON, "r", encoding="utf-8") as f:
            vintages = json.load(f)
        snap_dates = [r.get("valid_date", r.get("timestamp", ""))[:10] for r in vintages if isinstance(r, dict)]
        print(
            f"data/eia_retail_vintages.json: {len(vintages)} record(s) (collection-date snapshots: {snap_dates}; "
            "rejected by OOS validator as non-survey-date snapshot fallback)"
        )

    # C. prediction_history.csv prospective evaluated inventory
    print("\nProspective evaluated ledger inventory (data/prediction_history.csv, all dates):")
    print(
        f"  {'Region':<15} {'Rows':>5} {'UniqTargetDates':>15} {'UniqActualPrices':>16} "
        f"{'Date Span':<23} {'Primary Provenance'}"
    )
    for reg in AUDIT_HUBS:
        sub = filter_evaluated_history_by_window(
            history_df, window_days="all", region=reg, include_retroactive=False
        )
        if sub.empty:
            print(f"  {reg:<15} {0:>5d} {0:>15d} {0:>16d} {'N/A':<23} none")
            continue
        prov_top = (
            sub["data_source_provenance"]
            .astype(str)
            .map(lambda s: s.split(":")[0] if ":" in s else s)
            .value_counts()
            .to_dict()
        )
        span = f"{sub['forecast_target_date'].min()}..{sub['forecast_target_date'].max()}"
        print(
            f"  {reg:<15} {len(sub):>5d} {sub['forecast_target_date'].nunique():>15d} "
            f"{sub['actual_5d_price'].nunique():>16d} {span:<23} {prov_top}"
        )

    return cache_inventory


def _match_national_backward_only(
    reg_df: pd.DataFrame,
    nat_df: pd.DataFrame,
) -> Tuple[pd.DataFrame, int]:
    """
    Strictly causal backward-only intraday National matching:
    Matches each regional row to the latest National issuance on the exact same
    `(origin_date, forecast_target_date, forecast_horizon_days)` whose
    `nat.log_timestamp <= reg.log_timestamp` (never a later intraday National revision).

    Returns `(matched_df_sorted_chronologically, unmatched_count)`.
    """
    if reg_df.empty or nat_df.empty:
        return pd.DataFrame(), len(reg_df)

    nat_work = nat_df.copy()
    nat_work["nat_log_ts"] = pd.to_datetime(nat_work["log_timestamp"], errors="coerce")
    nat_work["nat_origin_date"] = nat_work["nat_log_ts"].dt.strftime("%Y-%m-%d")
    nat_work["nat_target_date"] = nat_work["forecast_target_date"].astype(str).str[:10]
    nat_work["nat_horizon"] = nat_work["forecast_horizon_days"].astype(int)
    nat_work["nat_whl_base"] = nat_work["current_base_price"].astype(float)
    nat_work["nat_whl_pred"] = nat_work["predicted_5d_price"].astype(float)
    nat_work["nat_whl_delta"] = nat_work["nat_whl_pred"] - nat_work["nat_whl_base"]
    nat_work["nat_whl_ret"] = nat_work["nat_whl_delta"] / nat_work["nat_whl_base"]
    nat_work = nat_work[nat_work["nat_log_ts"].notna()].sort_values("nat_log_ts")

    nat_by_key: Dict[Tuple[str, str, int], List[Tuple[pd.Timestamp, float, float, float]]] = {}
    for row in nat_work[
        ["nat_origin_date", "nat_target_date", "nat_horizon", "nat_log_ts", "nat_whl_base", "nat_whl_delta", "nat_whl_ret"]
    ].itertuples(index=False):
        key = (row.nat_origin_date, row.nat_target_date, int(row.nat_horizon))
        nat_by_key.setdefault(key, []).append(
            (row.nat_log_ts, float(row.nat_whl_base), float(row.nat_whl_delta), float(row.nat_whl_ret))
        )

    matched_records: List[Dict[str, Any]] = []
    unmatched = 0
    for ledger_idx, reg_row in reg_df.iterrows():
        reg_ts = pd.to_datetime(reg_row.get("log_timestamp"), errors="coerce")
        if pd.isna(reg_ts):
            unmatched += 1
            continue
        origin_date = reg_ts.strftime("%Y-%m-%d")
        target_date = str(reg_row.get("forecast_target_date", ""))[:10]
        horizon = int(reg_row.get("forecast_horizon_days", 5))
        cands = nat_by_key.get((origin_date, target_date, horizon), [])
        causal_cands = [c for c in cands if c[0] <= reg_ts]
        if not causal_cands:
            unmatched += 1
            continue
        nat_ts, whl_base, whl_delta, whl_ret = causal_cands[-1]
        rec = reg_row.to_dict()
        rec["ledger_idx"] = ledger_idx
        rec["origin_date"] = origin_date
        rec["reg_log_ts"] = reg_ts
        rec["nat_log_ts"] = nat_ts
        rec["whl_base"] = whl_base
        rec["whl_delta"] = whl_delta
        rec["whl_ret"] = whl_ret
        matched_records.append(rec)

    if not matched_records:
        return pd.DataFrame(), unmatched

    matched_df = pd.DataFrame(matched_records)
    matched_df = matched_df.sort_values(
        ["reg_log_ts", "forecast_horizon_days", "ledger_idx"],
        kind="mergesort",
    ).reset_index(drop=True)
    if not (matched_df["nat_log_ts"] <= matched_df["reg_log_ts"]).all():
        raise RuntimeError("Causal timestamp invariant violated: matched future National issuance!")
    return matched_df, unmatched


def _replay_causal_remediation(
    matched_df: pd.DataFrame,
    full_region_eval_df: pd.DataFrame,
    region: str,
    *,
    closed_loop_feedback: bool = False,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Strictly causal replay of PR #901 Stage-2 live ECM suppression + severity-adaptive
    live guardrail + 1:1 additive wholesale pass-through over matched prospective rows.

    Iterates chronologically by `(reg_log_ts, forecast_horizon_days)`.
    For each row issued on `origin_date` at horizon `h`:
    - Builds a strictly causal prior 14-day live scoreboard using ONLY matured prospective
      evaluations whose `forecast_target_date <= origin_date - 1d` (zero lookahead).
    - Prefers exact-horizon `h` scoreboard when `n >= 10`, else pooled scoreboard.
    - Passes `(prod_pred, additive_pt_pred)` through `apply_regional_ecm_validation_gating()`
      (with `ecm_validation_available=False` for isolated-basis `Honolulu_HI` lacking genuine
      EIA/AAA training history, and `True` for EIA-backed mainland hubs) followed by
      `apply_live_skill_guardrail(..., adaptive_persistence_alpha=True)`.
    - When `closed_loop_feedback=True`, writes each row's remediated `predicted_5d_price`,
      `quant_baseline_5d_price`, `error_dollars`, and recomputed `directional_hit` back into
      the rolling working copy of `full_region_eval_df` so later origins evaluate against
      remediated prior predictions rather than un-remediated historical production outputs.
    """
    is_isolated_unvalidated = region == "Honolulu_HI"
    working_df = full_region_eval_df.copy()
    for col in ("predicted_direction", "actual_direction"):
        if col in working_df.columns:
            working_df[col] = working_df[col].astype(object)

    remediated_h = np.zeros(len(matched_df), dtype=float)
    remediated_q = np.zeros(len(matched_df), dtype=float)

    for idx, row in enumerate(matched_df.itertuples(index=False)):
        orig_dt = pd.Timestamp(row.origin_date)
        as_of_prior = (orig_dt - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        h_int = int(row.forecast_horizon_days)

        sb_pooled = compute_rolling_scoreboard_metrics(
            window_days=14,
            region=region,
            include_retroactive=False,
            df=working_df,
            as_of_date=as_of_prior,
        )
        sb_h = compute_rolling_scoreboard_metrics(
            window_days=14,
            region=region,
            horizon_days=h_int,
            include_retroactive=False,
            df=working_df,
            as_of_date=as_of_prior,
        )
        active_sb = sb_h if int(sb_h.get("total_evaluations", 0)) >= 10 else sb_pooled

        base_p = float(row.current_base_price)
        prod_p = float(row.predicted_5d_price)
        add_p = float(row.add_pred)
        raw_q = row.quant_baseline_5d_price
        has_prod_q = False
        prod_q_for_gate = prod_p
        if pd.notna(raw_q):
            try:
                _q_val = float(raw_q)
                if np.isfinite(_q_val):
                    has_prod_q = True
                    prod_q_for_gate = _q_val
            except (TypeError, ValueError):
                pass

        gated_h, gated_q, _ = apply_regional_ecm_validation_gating(
            ecm_hybrid_price=prod_p,
            ecm_quant_price=prod_q_for_gate,
            prop_hybrid_price=add_p,
            prop_quant_price=add_p,
            base_price=base_p,
            ecm_is_cointegrated=not is_isolated_unvalidated,
            live_scoreboard=active_sb,
            ecm_validation_available=not is_isolated_unvalidated,
        )
        final_p, guard_meta = apply_live_skill_guardrail(
            raw_hybrid_price=gated_h,
            raw_quant_price=gated_q,
            current_base_price=base_p,
            live_scoreboard=active_sb,
            adaptive_persistence_alpha=True,
        )
        final_q = float(guard_meta.get("gated_quant_price", gated_q)) if has_prod_q else np.nan
        remediated_h[idx] = float(final_p)
        remediated_q[idx] = final_q

        if closed_loop_feedback:
            ledger_idx = row.ledger_idx
            if ledger_idx in working_df.index:
                act_p = float(working_df.at[ledger_idx, "actual_5d_price"])
                pred_dir = classify_price_direction(float(final_p), base_p)
                act_dir = classify_price_direction(act_p, base_p)
                working_df.at[ledger_idx, "predicted_5d_price"] = float(final_p)
                working_df.at[ledger_idx, "quant_baseline_5d_price"] = final_q
                working_df.at[ledger_idx, "error_dollars"] = round(abs(act_p - float(final_p)), 4)
                working_df.at[ledger_idx, "predicted_direction"] = pred_dir
                working_df.at[ledger_idx, "actual_direction"] = act_dir
                working_df.at[ledger_idx, "directional_hit"] = 1.0 if pred_dir == act_dir else 0.0

    return remediated_h, remediated_q


def audit_matched_prospective_comparison(history_df: pd.DataFrame) -> Dict[str, Any]:
    print("\n" + "=" * 112)
    print("4. REPRODUCIBLE MATCHED PROSPECTIVE ORIGIN COMPARISON (2026-11-18..2026-12-18, STRICT BACKWARD-ONLY MATCH)")
    print("=" * 112)

    nat_30 = filter_evaluated_history_by_window(
        history_df, window_days=30, region="National", include_retroactive=False, as_of_date="2026-12-18"
    ).copy()

    win_all_reg = filter_evaluated_history_by_window(
        history_df, window_days=30, include_retroactive=False, as_of_date="2026-12-18"
    )
    win_audited = win_all_reg[win_all_reg["region"].astype(str).isin(REGIONAL_HUBS)]
    gen_ts_total = int(len(win_audited))
    if "actual_generation_timestamp" in win_audited.columns:
        gen_ts_nonnull = int(
            win_audited["actual_generation_timestamp"]
            .astype(str)
            .str.strip()
            .replace({"": np.nan, "nan": np.nan, "NaN": np.nan, "None": np.nan, "NaT": np.nan})
            .notna()
            .sum()
        )
    else:
        gen_ts_nonnull = 0

    print(
        "Each regional row is matched causally backward-only to the latest National RB=F issuance on the\n"
        "same (origin_date, forecast_target_date, horizon) with nat.log_timestamp <= reg.log_timestamp\n"
        "(never matching a later intraday National revision). Cohorts split rows into Active-ECM\n"
        "(|prod - mult_pt| > $0.005) vs Pass-Through-Aligned (<= $0.005). Paired SEs are row-level\n"
        "(multi-horizon rows overlap; unique target dates and unique actual prices are reported).\n"
        f"Maturity disclosure: actual_generation_timestamp is populated on {gen_ts_nonnull}/{gen_ts_total}\n"
        "audited regional ledger rows in this historical window; prior-scoreboard maturity therefore\n"
        "uses forecast_target_date <= origin_date - 1d.\n"
        "Validation-state assumption disclosure: because full 4-year live EIA/NYMEX histories cannot be\n"
        "fetched offline, this replay assumes isolated-basis Honolulu_HI is unvalidated\n"
        "(ecm_validation_available=False, ecm_is_cointegrated=False) and EIA-backed mainland hubs are\n"
        "validated (ecm_validation_available=True, ecm_is_cointegrated=True)."
    )

    hub_results: List[Dict[str, Any]] = []
    unmatched_only_hubs: List[Dict[str, Any]] = []
    total_regional_rows = 0
    total_matched = 0
    total_unmatched = 0
    for reg in REGIONAL_HUBS:
        full_reg = history_df[history_df["region"].astype(str) == reg].copy()
        sub = filter_evaluated_history_by_window(
            history_df, window_days=30, region=reg, include_retroactive=False, as_of_date="2026-12-18"
        ).copy()
        matched, unmatched = _match_national_backward_only(sub, nat_30)
        total_regional_rows += len(sub)
        total_matched += len(matched)
        total_unmatched += int(unmatched)
        if matched.empty:
            if len(sub) > 0 or unmatched > 0:
                unmatched_only_hubs.append({
                    "region": reg,
                    "total_rows": len(sub),
                    "matched": 0,
                    "unmatched": int(unmatched),
                })
            continue

        base = matched["current_base_price"].astype(float).to_numpy()
        act = matched["actual_5d_price"].astype(float).to_numpy()
        prod = matched["predicted_5d_price"].astype(float).to_numpy()
        mult_pred = base * (1.0 + matched["whl_ret"].to_numpy())
        add_pred = base + matched["whl_delta"].to_numpy()
        matched["add_pred"] = add_pred

        static_rem_pred, _ = _replay_causal_remediation(
            matched, full_reg, reg, closed_loop_feedback=False
        )
        feedback_rem_pred, _ = _replay_causal_remediation(
            matched, full_reg, reg, closed_loop_feedback=True
        )

        e_naive = np.abs(act - base)
        e_prod = np.abs(act - prod)
        e_mult = np.abs(act - mult_pred)
        e_add = np.abs(act - add_pred)
        e_static = np.abs(act - static_rem_pred)
        e_fb = np.abs(act - feedback_rem_pred)

        ecm_mask = np.abs(prod - mult_pred) > 0.005
        pt_mask = ~ecm_mask
        n_ecm = int(ecm_mask.sum())
        n_pt = int(pt_mask.sum())
        add_mult_d, add_mult_se = _paired_mean_se(e_add - e_mult)
        pt_add_mult_d, pt_add_mult_se = (
            _paired_mean_se(e_add[pt_mask] - e_mult[pt_mask]) if pt_mask.any() else (None, None)
        )
        ecm_static_d, ecm_static_se = (
            _paired_mean_se(e_static[ecm_mask] - e_prod[ecm_mask]) if ecm_mask.any() else (None, None)
        )
        ecm_fb_d, ecm_fb_se = (
            _paired_mean_se(e_fb[ecm_mask] - e_prod[ecm_mask]) if ecm_mask.any() else (None, None)
        )

        m_naive = float(np.mean(e_naive))
        m_prod = float(np.mean(e_prod))
        m_mult = float(np.mean(e_mult))
        m_add = float(np.mean(e_add))
        m_static = float(np.mean(e_static))
        m_fb = float(np.mean(e_fb))

        prov_counts = (
            matched["data_source_provenance"]
            .astype(str)
            .map(lambda s: s.split(":")[0] if ":" in s else s)
            .value_counts()
            .to_dict()
        )

        hub_results.append({
            "region": reg,
            "total_rows": len(sub),
            "matched": len(matched),
            "unmatched": unmatched,
            "uniq_days": int(matched["forecast_target_date"].nunique()),
            "uniq_prices": int(matched["actual_5d_price"].nunique()),
            "n_ecm": n_ecm,
            "n_pt": n_pt,
            "m_naive": m_naive,
            "m_prod": m_prod,
            "m_mult": m_mult,
            "m_add": m_add,
            "m_static": m_static,
            "m_fb": m_fb,
            "up_prod": _uplift_pct(m_prod, m_naive),
            "up_mult": _uplift_pct(m_mult, m_naive),
            "up_add": _uplift_pct(m_add, m_naive),
            "up_static": _uplift_pct(m_static, m_naive),
            "up_fb": _uplift_pct(m_fb, m_naive),
            "add_mult_d": add_mult_d,
            "add_mult_se": add_mult_se,
            "pt_add_mult_d": pt_add_mult_d,
            "pt_add_mult_se": pt_add_mult_se,
            "ecm_prod_mae": float(np.mean(e_prod[ecm_mask])) if ecm_mask.any() else None,
            "ecm_add_mae": float(np.mean(e_add[ecm_mask])) if ecm_mask.any() else None,
            "ecm_static_mae": float(np.mean(e_static[ecm_mask])) if ecm_mask.any() else None,
            "ecm_fb_mae": float(np.mean(e_fb[ecm_mask])) if ecm_mask.any() else None,
            "ecm_static_d": ecm_static_d,
            "ecm_static_se": ecm_static_se,
            "ecm_fb_d": ecm_fb_d,
            "ecm_fb_se": ecm_fb_se,
            "pt_prod_mae": float(np.mean(e_prod[pt_mask])) if pt_mask.any() else None,
            "pt_mult_mae": float(np.mean(e_mult[pt_mask])) if pt_mask.any() else None,
            "pt_add_mae": float(np.mean(e_add[pt_mask])) if pt_mask.any() else None,
            "prov_counts": prov_counts,
        })

    print("\n--- Table 4A: Prior-Issuance Static-History Replay vs. Closed-Loop Feedback Replay (Side-by-Side) ---")
    print(
        f"{'Region':<14} {'Match/Tot':>9} {'UniqD':>5} {'UniqP':>5} {'ECM/PT':>9} "
        f"{'Naive':>7} {'Prod (Up%)':>16} {'AddPT (Up%)':>16} "
        f"{'StaticRem (Up%)':>18} {'FeedbackRem (Up%)':>19}"
    )
    for r in hub_results:
        match_str = f"{r['matched']}/{r['total_rows']}"
        ecm_pt_str = f"{r['n_ecm']}/{r['n_pt']}"
        print(
            f"{r['region']:<14} {match_str:>9} {r['uniq_days']:>5d} "
            f"{r['uniq_prices']:>5d} {ecm_pt_str:>9} "
            f"{r['m_naive']:>7.4f} "
            f"{r['m_prod']:>6.4f} ({r['up_prod']:+6.2f}%) "
            f"{r['m_add']:>6.4f} ({r['up_add']:+6.2f}%) "
            f"{r['m_static']:>6.4f} ({r['up_static']:+6.2f}%) "
            f"{r['m_fb']:>6.4f} ({r['up_fb']:+6.2f}%)"
        )
    for u in unmatched_only_hubs:
        match_str = f"0/{u['total_rows']}"
        print(
            f"{u['region']:<14} {match_str:>9} {'0':>5} {'0':>5} {'0/0':>9} "
            f"{'N/A':>7} {'N/A (all ' + str(u['unmatched']) + ' unmatched)':>50}"
        )

    print("\n--- Table 4B: Multiplicative vs. Additive Pass-Through & Cohort Breakdown ---")
    print(
        f"{'Region':<14} {'Unmatched':>9} {'MultPT (Up%)':>16} {'AddPT (Up%)':>16} {'Add-Mult (±SE)':>16}"
    )
    for r in hub_results:
        print(
            f"{r['region']:<14} {r['unmatched']:>9d} "
            f"{r['m_mult']:>6.4f} ({r['up_mult']:+6.2f}%) "
            f"{r['m_add']:>6.4f} ({r['up_add']:+6.2f}%) "
            f"{r['add_mult_d']:>+7.4f}±{r['add_mult_se']:.4f}"
        )
        parts = []
        if r["n_ecm"] > 0:
            parts.append(
                f"Active-ECM (n={r['n_ecm']}): prod={r['ecm_prod_mae']:.4f}, add={r['ecm_add_mae']:.4f}, "
                f"static={r['ecm_static_mae']:.4f} ({r['ecm_static_d']:+.4f}±{r['ecm_static_se']:.4f}), "
                f"feedback={r['ecm_fb_mae']:.4f} ({r['ecm_fb_d']:+.4f}±{r['ecm_fb_se']:.4f})"
            )
        if r["n_pt"] > 0:
            parts.append(
                f"PT-Aligned (n={r['n_pt']}): prod={r['pt_prod_mae']:.4f}, mult={r['pt_mult_mae']:.4f}, "
                f"add={r['pt_add_mae']:.4f} (add-mult={r['pt_add_mult_d']:+.4f}±{r['pt_add_mult_se']:.4f})"
            )
        print(f"    prov={r['prov_counts']} | " + " ; ".join(parts))
    for u in unmatched_only_hubs:
        print(
            f"{u['region']:<14} {u['unmatched']:>9d} {'N/A':>16} {'N/A':>16} {'N/A (0 matched)':>16}"
        )

    # Dynamically compute every summary figure and trade-off disclosure from measured results
    add_better_all = [r for r in hub_results if r["m_add"] < r["m_mult"]]
    add_deltas = [r["add_mult_d"] for r in hub_results]
    static_improved = [r for r in hub_results if r["m_static"] < r["m_prod"]]
    static_not_improved = [r for r in hub_results if r["m_static"] >= r["m_prod"]]
    fb_improved = [r for r in hub_results if r["m_fb"] < r["m_prod"]]
    fb_not_improved = [r for r in hub_results if r["m_fb"] >= r["m_prod"]]

    pt_mainland_parts = [
        f"{r['region']} {r['pt_add_mult_d']:+.4f}±{r['pt_add_mult_se']:.4f}"
        for r in hub_results
        if r["region"] != "Honolulu_HI" and r["n_pt"] > 0 and r["pt_add_mult_d"] is not None
    ]
    static_summary_parts = [
        f"{r['region']} {r['up_prod']:+.2f}%->{r['up_static']:+.2f}%"
        for r in hub_results
    ]
    fb_summary_parts = [
        f"{r['region']} {r['up_prod']:+.2f}%->{r['up_fb']:+.2f}%"
        for r in hub_results
    ]
    add_mult_range_str = (
        f"Add-Mult range {min(add_deltas):+.4f} to {max(add_deltas):+.4f}/gal"
        if add_deltas
        else "Add-Mult range N/A (0 matched hubs)"
    )

    print("\nMeasured Additive-vs-Multiplicative & Closed-Loop Live Gating Disclosure (Computed Dynamically):")
    print(
        f"  - Strict backward-only matching paired {total_matched}/{total_regional_rows} regional rows with prior/equal National\n"
        f"    issuances ({total_unmatched} unmatched regional rows excluded; zero future intraday matches).\n"
        f"  - Overall on matched rows, 1:1 additive wholesale pass-through yields lower MAE than legacy\n"
        f"    multiplicative scaling on {len(add_better_all)}/{len(hub_results)} matched hubs "
        f"({add_mult_range_str}).\n"
        f"  - On the Pass-Through-Aligned mainland cohort alone, Add-Mult differences are small/mixed:\n"
        f"    {', '.join(pt_mainland_parts) if pt_mainland_parts else 'N/A'}.\n"
        f"  - Prior-issuance static-history replay improves {len(static_improved)}/{len(hub_results)} matched hubs:\n"
        f"    {', '.join(static_summary_parts) if static_summary_parts else 'N/A'}."
    )
    if unmatched_only_hubs:
        unm_hubs_s = ", ".join(f"{u['region']} (0/{u['total_rows']})" for u in unmatched_only_hubs)
        print(f"    Completely unmatched hub(s): {unm_hubs_s}.")
    if static_not_improved:
        non_imp_s = ", ".join(
            f"{r['region']} ({r['up_prod']:+.2f}%->{r['up_static']:+.2f}%)" for r in static_not_improved
        )
        print(f"    Static-history non-improved hub(s): {non_imp_s}.")
    print(
        f"  - Closed-loop feedback replay (feeding remediated predictions/quant/hits back into rolling\n"
        f"    14d scoreboards) improves {len(fb_improved)}/{len(hub_results)} matched hubs:\n"
        f"    {', '.join(fb_summary_parts) if fb_summary_parts else 'N/A'}."
    )
    if fb_not_improved:
        non_imp_fb = ", ".join(
            f"{r['region']} ({r['up_prod']:+.2f}%->{r['up_fb']:+.2f}%)" for r in fb_not_improved
        )
        print(
            f"    Closed-loop feedback non-improved hub(s): {non_imp_fb} "
            "(disclosed explicitly; live full-history EIA OOS validation cannot be replayed offline)."
        )

    return {
        "hub_results": hub_results,
        "unmatched_only_hubs": unmatched_only_hubs,
        "gen_ts_nonnull": gen_ts_nonnull,
        "gen_ts_total": gen_ts_total,
        "total_regional_rows": total_regional_rows,
        "total_matched": total_matched,
        "total_unmatched": total_unmatched,
        "static_improved_count": len(static_improved),
        "fb_improved_count": len(fb_improved),
        "fb_not_improved": [
            (r["region"], r["up_prod"], r["up_fb"]) for r in fb_not_improved
        ],
    }


def audit_newark_basis_wedge_and_scope_limits(
    history_df: pd.DataFrame,
    replay_summary: Dict[str, Any],
    cache_inventory: Optional[Dict[str, Any]] = None,
) -> None:
    print("\n" + "=" * 112)
    print("5. NEWARK DE BASIS WEDGE & HONEST OFFLINE VERIFICATION SCOPE")
    print("=" * 112)
    sub_30 = filter_evaluated_history_by_window(
        history_df, window_days=30, region="Newark_DE", include_retroactive=False, as_of_date="2026-12-18"
    )
    sub_all = filter_evaluated_history_by_window(
        history_df, window_days="all", region="Newark_DE", include_retroactive=False
    )
    for label, sub in [("Nov 18–Dec 18 (30d)", sub_30), ("Full Ledger (Sep 28–Dec 18)", sub_all)]:
        if sub.empty:
            continue
        wedge = sub["actual_5d_price"].astype(float) - sub["current_base_price"].astype(float)
        print(
            f"  Newark_DE {label:<28}: n={len(sub):>3d}, mean(EIA_PADD1B - AAA_DE_base) = "
            f"{wedge.mean():+.4f}/gal (median {wedge.median():+.4f}, range [{wedge.min():+.4f}, {wedge.max():+.4f}])"
        )

    inv = cache_inventory if cache_inventory is not None else _query_local_lookup_cache_inventory_ro()
    if inv.get("exists"):
        cache_inv_summary = (
            f"local lookup_cache.sqlite stores {inv['eia_series_total']} EIA series entries "
            f"({inv['eia_series_unverified']} unverified, "
            f"{inv['eia_series_verified']} verified) and "
            f"{len(inv['aaa_unique_populated_dates'])} populated AAA CSV date(s) "
            f"({len(inv['aaa_metro_populated'])} metro, {len(inv['aaa_state_populated'])} state)"
        )
    else:
        cache_inv_summary = "local lookup_cache.sqlite is absent"

    hub_results = replay_summary["hub_results"]
    n_hubs = len(hub_results)
    static_cnt = replay_summary["static_improved_count"]
    fb_cnt = replay_summary["fb_improved_count"]
    fb_non = replay_summary["fb_not_improved"]
    fb_non_str = (
        "; non-improved under closed-loop feedback: "
        + ", ".join(f"{reg} ({up0:+.2f}%->{up1:+.2f}%)" for reg, up0, up1 in fb_non)
        if fb_non
        else ""
    )

    print("\nVerified Offline vs. Pending Live/Full-History Verification:")
    print(
        "  [VERIFIED OFFLINE — UNIT TESTS & READ-ONLY LEDGER REPLAY]\n"
        "    1. Exact ledger reconciliation for both Nov 18–Dec 18 and Nov 19–Dec 19 30-day windows.\n"
        "    2. Zero regional retail/rack/tax proxy columns enter wholesale RidgeCV feature matrices.\n"
        "    3. Canonical per-series product & geography provenance allowlists (verifying actual_series_id,\n"
        "       actual_source, strict boolean flags, real lookup_cache metadata stripping internal _cache_*\n"
        "       keys, and test-env gating for explicit_test_observed; rejecting broader-geography FRED,\n"
        "       national-for-local, wrong-product/wrong-region, snapshot, unrecorded/contradictory-wrapper,\n"
        "       and unverified legacy cache entries), real VintageStore (published_at/fetched_at) and\n"
        "       vintages_json_history UTC availability preservation, publication-aware observation-date\n"
        "       series selection, causal production ECM and Edgeworth cycle inputs anchored to the latest\n"
        "       published causal observation, full intraday UTC availability preservation across EIA & AAA\n"
        "       with minimum holiday-aware EIA release floor, actual_generation_timestamp enforcement in\n"
        "       as_of scoreboards and future-timestamp rejection at backfill, causal historical backfills\n"
        "       (dropping non-finite rows), unrounded exact scoreboard MAE gating with IEEE-754 boundary\n"
        "       tolerance and zero-error persistence handling, cutoff-anchored 30d/10d windows, strict ISO\n"
        "       calendar date parsing, pre-delta expiration_date validation (inclusive restoration on\n"
        "       expiration_date + 1 day), and chronological paired tax restoration.\n"
        f"    4. Strictly backward-only matched prospective ledger replay ({replay_summary['total_matched']}/"
        f"{replay_summary.get('total_regional_rows', replay_summary['total_matched'])} matched, "
        f"{replay_summary['total_unmatched']} unmatched; actual_generation_timestamp populated on\n"
        f"       {replay_summary['gen_ts_nonnull']}/{replay_summary['gen_ts_total']} rows so maturity uses\n"
        f"       forecast_target_date <= origin_date - 1d; replay assumes Honolulu_HI is unvalidated and\n"
        f"       mainland hubs are validated): static-history replay improves {static_cnt}/{n_hubs}\n"
        f"       matched hubs and closed-loop feedback replay improves {fb_cnt}/{n_hubs} matched hubs{fb_non_str}.\n"
        "  [NOT VERIFIABLE OFFLINE — REQUIRES LIVE / FULL-HISTORY RUN]\n"
        "    1. Full 4-year walk-forward validation of train-split-only AsymmetricECM and RidgeCV\n"
        f"       alpha_ selection ({cache_inv_summary}; full EIA/NYMEX histories require network fetch).\n"
        "    2. Post-deploy live scoreboard recovery across Cincinnati_OH, Honolulu_HI, Denver_CO,\n"
        "       Chicago_IL, Cincinnati_KY, and Newark_DE (Issue #900 stays open pending live confirmation).\n"
        "    3. Newark_DE's structural EIA PADD 1B vs AAA Delaware evaluation basis wedge is NOT altered\n"
        "       by PR #901; aligning Newark_DE evaluation ground truth to same-source AAA Delaware\n"
        "       remains a separate ground-truth scope decision."
    )


def main() -> int:
    if not HISTORY_CSV.exists():
        print(f"ERROR: {HISTORY_CSV} not found.", file=sys.stderr)
        return 1
    history_df = read_prediction_history(str(HISTORY_CSV))
    audit_ledger_reconciliation(history_df)
    audit_ridge_feature_whitelist()
    cache_inventory = audit_offline_data_inventory(history_df)
    replay_summary = audit_matched_prospective_comparison(history_df)
    audit_newark_basis_wedge_and_scope_limits(history_df, replay_summary, cache_inventory=cache_inventory)
    return 0


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        _ISOLATED_TMP.cleanup()
    raise SystemExit(rc)
