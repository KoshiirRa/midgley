"""
Follow-up regression tests for Issue #900 (post-PR #901 live & 4-year out-of-time remediation):

1. `EIARetailFeed` live HTTP transport (`src.http_client.get_session` avoiding `www.eia.gov` HTTP 403,
   `urllib.request.urlopen` monkeypatch compatibility, `EIAClientV2.fetch_retail_gasoline_series`
   `TESTING=1` network suppression, and zero 24h `global_cache` poisoning on degraded
   `is_snapshot_fallback=True` fallbacks).
2. `PurgedFoldwiseRidgeCV` & `NONSTATIONARY_RETURN_LEVEL_FEATURES` (`RETURN_TARGET_LEVEL_FEATURE_WEIGHT=0.10`):
   eliminates cross-fold `StandardScaler` leakage inside `PurgedGroupTimeSeriesSplit` and prevents
   non-stationary secular level / linear-year tariff columns from injecting out-of-time return drift.
3. Point-in-time statutory tax-holiday normalization in regional `AsymmetricECM` fitting & inference
   (`_compute_pit_tax_relief_series`, `_fit_train_only_ecm`, `_resolve_production_ecm_fit_series`,
   `_evaluate_historical_ecm_and_oos_maes`, `run_regional_pipeline`): eliminates false upward "rocket"
   snap-back during active statutory tax holidays (e.g. Ohio HB 519 -38.5c/gal) with zero future
   announcement leakage and clean post-restoration level anchoring.
4. Statutory `forward_tax_delta` preservation across `apply_regional_ecm_validation_gating()` and
   `apply_live_skill_guardrail()` so persistence shrinkage shrinks only endogenous market forecast deltas
   and never wipes out announced statutory tax transitions.
"""

from __future__ import annotations

import json
import os
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest
from sklearn.linear_model import RidgeCV
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from src.asymmetric_ecm import AsymmetricECM
from src.eia_api_client import EIAClientV2
from src.eia_retail_feed import (
    EIARetailFeed,
    attach_retail_history_column,
    get_regional_retail_history,
)
from src.feature_engineering import create_feature_matrix, prepare_chronological_splits
from src.locations.runner import (
    _compute_pit_tax_relief_at_origin,
    _compute_pit_tax_relief_series,
    _evaluate_historical_ecm_and_oos_maes,
    _fit_train_only_ecm,
    _resolve_genuine_oos_retail_series,
    _resolve_production_ecm_fit_series,
    run_regional_pipeline,
)
from src.models import (
    NONSTATIONARY_RETURN_LEVEL_FEATURES,
    PurgedGroupTimeSeriesSplit,
    RETURN_TARGET_LEVEL_FEATURE_WEIGHT,
    RIDGE_CV_ALPHAS,
    StandardizedFeatureClipper,
    apply_live_skill_guardrail,
    apply_regional_ecm_validation_gating,
    train_and_compare_models,
)


@pytest.fixture(autouse=True)
def _testing_isolation(monkeypatch):
    monkeypatch.setenv("TESTING", "1")


def test_eia_retail_feed_http_session_testing_suppression_and_no_snapshot_cache_poisoning():
    """
    Issue #900 follow-up:
    1. Under `TESTING=1`, `EIAClientV2.fetch_retail_gasoline_series()` suppresses unmocked
       network sockets even when `EIA_API_KEY` is populated.
    2. Unpatched `EIARetailFeed.fetch_series_history()` under `TEST_EIA_FORCE=1` uses
       `src.http_client.get_session()` (avoiding `www.eia.gov` HTTP 403 on legacy `urllib` UA)
       and caches verified `eia_dnav` payloads.
    3. When upstream sources fail and Step 5 falls back to `vintages_json_snapshot`
       (`is_snapshot_fallback=True`), `global_cache.set()` is NOT called (preventing 24h
       cache poisoning of regional ECM and ground-truth backfill).
    """
    # 1. EIAClientV2.fetch_retail_gasoline_series respects TESTING=1 network suppression
    client = EIAClientV2(api_key="DUMMY_TEST_EIA_KEY")
    assert client._is_network_suppressed() is True
    assert client.fetch_retail_gasoline_series("EMM_EPMR_PTE_SOH_DPG", record_vintages=False) == {}

    # 2. Unpatched fetch_series_history routes through src.eia_retail_feed.get_session
    sample_dnav_html = (
        "<table><tbody>"
        "<tr><td class='B6'>  2026-Dec</td>"
        "<td class='B5'>12/14 </td><td class='B3'>2.879 </td>"
        "<td class='B5'>12/21 </td><td class='B3'>2.865 </td></tr>"
        "</tbody></table>"
    )
    mock_http_resp = MagicMock()
    mock_http_resp.status_code = 200
    mock_http_resp.text = sample_dnav_html
    mock_sess = MagicMock()
    mock_sess.get.return_value = mock_http_resp

    feed_ok = EIARetailFeed()
    with patch.dict(os.environ, {"TESTING": "1", "TEST_EIA_FORCE": "1", "EIA_API_KEY": ""}), \
         patch("src.lookup_cache.global_cache.get", return_value=None), \
         patch("src.lookup_cache.global_cache.set") as mock_cache_set, \
         patch("src.eia_retail_feed.get_session", return_value=mock_sess) as mock_get_sess:
        hist_oh, meta_oh = feed_ok.fetch_series_history_with_metadata("GASREGWOH")

    assert mock_get_sess.called
    called_url = mock_sess.get.call_args[0][0]
    assert "EMM_EPMR_PTE_SOH_DPG" in called_url
    assert hist_oh == {"2026-12-14": 2.879, "2026-12-21": 2.865}
    assert meta_oh["actual_source"] == "eia_dnav"
    assert meta_oh["is_snapshot_fallback"] is False
    assert mock_cache_set.call_count == 2

    # 3. Degraded Step-5 snapshot fallback (`is_snapshot_fallback=True`) MUST NOT poison global_cache
    fail_resp = MagicMock()
    fail_resp.status_code = 503
    fail_resp.text = ""
    fail_sess = MagicMock()
    fail_sess.get.return_value = fail_resp
    snap_records = [{"valid_date": "2026-09-22", "regional_retail_prices": {"Newark_DE": 3.195}}]

    feed_snap = EIARetailFeed()
    with patch.dict(os.environ, {"TESTING": "1", "TEST_EIA_FORCE": "1", "EIA_API_KEY": ""}), \
         patch("src.lookup_cache.global_cache.get", return_value=None), \
         patch("src.lookup_cache.global_cache.set") as mock_snap_cache_set, \
         patch("src.eia_retail_feed.get_session", return_value=fail_sess), \
         patch("src.db.client.get_db", side_effect=RuntimeError("offline db")), \
         patch.object(feed_snap, "load_eia_retail_vintages", return_value=snap_records):
        hist_snap, meta_snap = feed_snap.fetch_series_history_with_metadata("GASREGW01B")

    assert hist_snap == {"2026-09-22": 3.195}
    assert meta_snap["is_snapshot_fallback"] is True
    assert mock_snap_cache_set.call_count == 0


def test_purged_foldwise_ridge_cv_eliminates_out_of_time_nonstationary_level_drift():
    """
    Issue #900 follow-up:
    Verify `PurgedFoldwiseRidgeCV` + `NONSTATIONARY_RETURN_LEVEL_FEATURES` (`w_lvl=0.10`):
    - Retains all non-stationary level features in `quant_feature_names` / `hybrid_feature_names`.
    - Exposes `named_steps['standardscaler']` (training-only) and `named_steps['ridgecv']`
      (`fit_intercept=False`, `alpha_ in RIDGE_CV_ALPHAS`).
    - Eliminates severe out-of-time return-drift MAE degradation when training-period price/rig/year
      levels shift between training (2022-2025) and out-of-time holdout (2026).
    """
    rng = np.random.default_rng(9002026)
    n = 420
    dates = pd.bdate_range("2025-01-02", periods=n)
    # Secular downward level trend in first 80% followed by stable lower-level regime in final 20% holdout
    secular_drift = np.concatenate([
        np.linspace(3.60, 2.10, int(n * 0.80)),
        np.full(n - int(n * 0.80), 2.05),
    ])
    noise_walk = np.cumsum(rng.normal(0.0, 0.012, size=n))
    rbob = np.clip(secular_drift + 0.25 * (noise_walk - np.mean(noise_walk)), 1.60, 4.50)
    wti = rbob * 31.0 + rng.normal(0.0, 0.6, size=n)
    ho = rbob + 0.30 + rng.normal(0.0, 0.015, size=n)

    market_df = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": rbob,
        "wti_crude": wti,
        "heating_oil": ho,
        "us_active_oil_rigs": np.linspace(620.0, 470.0, n),
        "permian_rigs": np.linspace(350.0, 280.0, n),
    })

    with patch("src.feature_engineering.fetch_cboe_crude_volatility_ovx", return_value=pd.DataFrame()), \
         patch("src.feature_engineering.fetch_baker_hughes_rig_counts", return_value=pd.DataFrame()):
        feat_df = create_feature_matrix(market_df, None, forecast_horizon=5, region="National")
        splits = prepare_chronological_splits(feat_df, train_ratio=0.8, forecast_horizon=5, predict_returns=True)
        res = train_and_compare_models(splits, model_type="ridge")

    # All non-stationary level features remain present in feature matrices
    q_names = set(splits["quant_feature_names"])
    assert NONSTATIONARY_RETURN_LEVEL_FEATURES.issubset(q_names)
    assert RETURN_TARGET_LEVEL_FEATURE_WEIGHT == pytest.approx(0.10)

    est = res["model_quant"].named_steps["ridgecv"]
    assert est.fit_intercept is False
    assert est.alpha_ in RIDGE_CV_ALPHAS

    # Compare out-of-time MAE against legacy unweighted global-StandardScaler RidgeCV
    purged_cv = PurgedGroupTimeSeriesSplit(
        n_splits=5, label_horizon_steps=5, embargo_steps=5, chronological_only=True
    )
    legacy_quant = make_pipeline(
        StandardScaler(),
        StandardizedFeatureClipper(clip_value=3.5),
        RidgeCV(
            alphas=RIDGE_CV_ALPHAS,
            cv=purged_cv,
            fit_intercept=False,
            scoring="neg_mean_absolute_error",
        ),
    )
    legacy_quant.fit(splits["X_train_quant"], splits["y_train"])
    y_curr = splits["test_df"]["gasoline_rbob"].to_numpy(dtype=float)
    y_true = np.asarray(splits["y_test_price"], dtype=float)
    legacy_preds = y_curr * (1.0 + legacy_quant.predict(splits["X_test_quant"]))
    legacy_mae = float(np.mean(np.abs(y_true - legacy_preds)))
    new_mae = float(np.mean(np.abs(y_true - np.asarray(res["predictions_quant"], dtype=float))))

    assert new_mae < legacy_mae


def test_pit_tax_holiday_normalized_ecm_eliminates_cincinnati_false_rocket_snapback(tmp_path):
    """
    Issue #900 follow-up:
    1. Enforces strict PIT announcement causality (`announced_on <= min(obs_date, max_as_of_date)`):
       before `announced_on`, tax relief is `0.0`.
    2. During an active announced `-0.385 $/gal` statutory tax holiday (`Cincinnati_OH` HB 519),
       raw un-normalized `AsymmetricECM` sees a fake `-$0.385/gal` cointegration squeeze and predicts
       spurious `>+$0.08/gal` upward rocket jumps on flat wholesale markets, whereas PIT-tax-normalized
       `_fit_train_only_ecm` + `_evaluate_historical_ecm_and_oos_maes` and `_resolve_production_ecm_fit_series`
       eliminate the phantom jump and reduce out-of-time MAE.
    3. Post-holiday level anchoring (`last_date` after holiday restoration while latest published
       weekly EIA observation is from the final holiday week) anchors in matched constant-tax space
       without a `$0.385/gal` basis jump.
    """
    events_file = tmp_path / "known_events_oh.json"
    events_file.write_text(
        json.dumps([
            {
                "region": "cincinnati_oh",
                "event_type": "EXCISE_TAX_HOLIDAY",
                "effective_date": "2026-10-04",
                "expiration_date": "2027-01-02",
                "announced_on": "2026-09-18",
                "delta_tax_dollars": -0.385,
            },
            {
                "region": "cincinnati_oh",
                "event_type": "EXCISE_TAX_RESTORATION",
                "effective_date": "2027-01-03",
                "announced_on": "2026-09-18",
                "delta_tax_dollars": 0.385,
            },
        ]),
        encoding="utf-8",
    )

    with patch("src.locations.runner.DEFAULT_EVENTS_PATH", str(events_file)), \
         patch("src.rvp_regulations.DEFAULT_EVENTS_PATH", str(events_file)):
        # Before announcement (2026-09-10) -> 0.0; during holiday after announcement -> +0.385;
        # if max_as_of_date is 2026-09-15 (before Sept 18 announcement), holiday date MUST return 0.0!
        assert _compute_pit_tax_relief_at_origin("Cincinnati_OH", "2026-10-15", as_of_date="2026-09-15") == 0.0
        assert _compute_pit_tax_relief_at_origin("Cincinnati_OH", "2026-10-15", as_of_date="2026-10-15") == pytest.approx(0.385)
        assert _compute_pit_tax_relief_at_origin("Cincinnati_OH", "2027-01-05", as_of_date="2027-01-05") == 0.0

        # Build cointegrated weekly EIA Ohio retail series (2025-01..2026-12) dropping -0.385 on 2026-10-05
        rng = np.random.default_rng(519)
        dates = pd.bdate_range("2025-01-06", "2026-12-18")
        n = len(dates)
        rbob = np.clip(2.30 + np.cumsum(rng.normal(0.0, 0.01, size=n)), 1.90, 2.80)
        # Hold RBOB nearly flat during Nov-Dec 2026 holiday evaluation window
        nov_mask = dates >= pd.Timestamp("2026-10-05")
        rbob[nov_mask] = 2.10 + 0.005 * np.sin(np.arange(int(nov_mask.sum())))

        mon_dates = [d for d in dates if d.weekday() == 0]
        eia_oh = {}
        for i, md in enumerate(mon_dates):
            pos = dates.get_loc(md)
            const_tax_ret = 0.85 * float(rbob[pos]) + 1.35 + 0.12 * np.sin(i * 0.7)
            holiday_cut = -0.385 if md >= pd.Timestamp("2026-10-05") else 0.0
            eia_oh[md.strftime("%Y-%m-%d")] = round(const_tax_ret + holiday_cut, 3)

        mock_feed = MagicMock()
        mock_feed.fetch_series_history.side_effect = lambda sid: dict(eia_oh) if sid == "GASREGWOH" else {}
        mock_feed.get_series_metadata.side_effect = lambda sid: {
            "requested_series_id": sid,
            "actual_source": "eia_dnav",
            "actual_series_id": "EMM_EPMR_PTE_SOH_DPG",
            "is_broader_geography_fallback": False,
            "is_snapshot_fallback": False,
            "is_unverified_legacy_cache": False,
            "obs_availability_dates": {},
        }

        mkt = pd.DataFrame({"date": dates, "gasoline_rbob": rbob})
        ret_s = get_regional_retail_history("Cincinnati_OH", mkt["date"], live_price=None, feed=mock_feed)
        attach_retail_history_column(mkt, "cincinnati_oh_retail_gasoline", ret_s)
        oos_info = _resolve_genuine_oos_retail_series(
            "Cincinnati_OH", mkt["date"], mkt["cincinnati_oh_retail_gasoline"], "cincinnati_oh_retail_gasoline", mkt
        )

        # Cutoff on 2026-10-20 (pre-holiday dominated training history), evaluate Nov-Dec 2026 holiday window
        cutoff_dt = pd.Timestamp("2026-10-20")
        test_slice = mkt[mkt["date"] >= cutoff_dt].copy()
        zeros_whl = np.zeros(len(test_slice), dtype=float)

        raw_eval_ecm = _fit_train_only_ecm(
            mkt["date"], oos_info["causal_base_aligned"], mkt["gasoline_rbob"], cutoff_dt, region_key=None
        )
        norm_eval_ecm = _fit_train_only_ecm(
            mkt["date"], oos_info["causal_base_aligned"], mkt["gasoline_rbob"], cutoff_dt, region_key="Cincinnati_OH"
        )
        assert raw_eval_ecm is not None and norm_eval_ecm is not None

        raw_pred, _, raw_maes = _evaluate_historical_ecm_and_oos_maes(
            region_key="Cincinnati_OH",
            horizon_days=5,
            h_test_dates=test_slice["date"],
            rbob_hist=test_slice["gasoline_rbob"],
            whl_delta_hybrid_hist=zeros_whl,
            whl_delta_quant_hist=zeros_whl,
            hist_base=test_slice["cincinnati_oh_retail_gasoline"],
            ca_mult=1.0,
            is_ca=False,
            oos_retail_info=oos_info,
            eval_ecm_model=raw_eval_ecm,
        )
        norm_pred, _, norm_maes = _evaluate_historical_ecm_and_oos_maes(
            region_key="Cincinnati_OH",
            horizon_days=5,
            h_test_dates=test_slice["date"],
            rbob_hist=test_slice["gasoline_rbob"],
            whl_delta_hybrid_hist=zeros_whl,
            whl_delta_quant_hist=zeros_whl,
            hist_base=test_slice["cincinnati_oh_retail_gasoline"],
            ca_mult=1.0,
            is_ca=False,
            oos_retail_info=oos_info,
            eval_ecm_model=norm_eval_ecm,
        )

        causal_test_base = oos_info["causal_base_by_date"].reindex(test_slice["date"].dt.normalize()).to_numpy()
        raw_mean_jump = float(np.nanmean(raw_pred.to_numpy() - causal_test_base))
        norm_mean_jump = float(np.nanmean(norm_pred.to_numpy() - causal_test_base))
        # Raw ECM fires a false upward rocket jump (> +$0.04/gal across weekly step-filled days),
        # while PIT-tax-normalized ECM stays near 0.0 and cuts OOS validation MAE.
        assert raw_mean_jump > 0.04
        assert abs(norm_mean_jump) < 0.015
        assert raw_mean_jump > 3.0 * abs(norm_mean_jump)
        assert norm_maes["ecm_val_mae"] < raw_maes["ecm_val_mae"]

        # 3. Post-restoration anchor check on 2027-01-04 (live pump restored to $3.14, last EIA Dec 28 at $2.755)
        post_dates = pd.Series(pd.to_datetime(["2026-12-22", "2026-12-29", "2027-01-04"]))
        post_causal = pd.Series([2.760, 2.755, 2.755], index=post_dates.index, dtype=float)
        post_oos = {
            "training_series_is_genuine": True,
            "has_genuine_observations": True,
            "uses_unshifted_eval_space": True,
            "causal_base_aligned": post_causal,
            "as_of_cutoff_date": pd.Timestamp("2027-01-04"),
        }
        anchored_const = _resolve_production_ecm_fit_series(
            post_oos,
            post_causal,
            live_anchor=3.140,
            market_dates=post_dates,
            region_key="Cincinnati_OH",
            as_of_date=pd.Timestamp("2027-01-04"),
        )
        # Dec 29 causal $2.755 + $0.385 relief == $3.140 constant-tax == live $3.140 (0.0 post-restoration relief)
        assert anchored_const is not None
        assert float(anchored_const.iloc[-1]) == pytest.approx(3.140, abs=1e-4)
        assert float(anchored_const.iloc[0]) == pytest.approx(3.145, abs=1e-4)


def test_persistence_guardrails_preserve_announced_statutory_forward_tax_delta():
    """
    Issue #900 follow-up:
    Reproduces the 2026-12-24 -> 2027-01-04 Cincinnati_OH statutory `+$0.385/gal` tax restoration
    crossing `2027-01-03` while the 14-day live scoreboard is degraded (`alpha=0.90`).
    Both `apply_regional_ecm_validation_gating` and `apply_live_skill_guardrail` MUST shrink only
    the uncertain market delta toward `base_price + forward_tax_delta` ($2.851 + $0.385 = $3.236),
    preserving the full statutory tax restoration (~$3.2355 instead of crushing it to $2.8890)
    and keeping `predicted - quant_baseline` uncontaminated.
    """
    live_base = 2.8510
    tax_delta = 0.3850
    prop_hyb = round(live_base - 0.0050 + tax_delta, 4)   # $3.2310 (-0.5c market delta + 38.5c tax law)
    prop_quant = round(live_base - 0.0050 + tax_delta, 4)
    ecm_hyb = round(live_base + 0.0900 + tax_delta, 4)    # $3.3260

    degraded_sb = {
        "total_evaluations": 25,
        "quant_compared_evaluations": 25,
        "mae_dollars": 0.1450,
        "quant_compared_hybrid_mae": 0.1450,
        "quant_baseline_mae": 0.1450,
        "naive_persistence_mae": 0.0650,
        "model_uplift_mae_pct": -123.08,
        "directional_hit_rate_pct": 12.0,
    }

    g_hyb, g_quant, ecm_meta = apply_regional_ecm_validation_gating(
        ecm_hybrid_price=ecm_hyb,
        ecm_quant_price=ecm_hyb,
        prop_hybrid_price=prop_hyb,
        prop_quant_price=prop_quant,
        base_price=live_base,
        ecm_val_mae=0.090,
        prop_val_mae=0.080,
        persistence_val_mae=0.050,
        ecm_is_cointegrated=True,
        live_scoreboard=degraded_sb,
        forward_tax_delta=tax_delta,
    )
    assert ecm_meta["ecm_weight"] == 0.0
    assert ecm_meta["retail_model_weight"] < 1.0
    # Must stay anchored near $3.236 (live_base + tax_delta), NEVER crushed toward $2.851!
    assert g_hyb == pytest.approx(g_quant, abs=1e-4)
    assert 3.2310 <= g_hyb <= 3.2360

    final_hyb, guard_meta = apply_live_skill_guardrail(
        raw_hybrid_price=g_hyb,
        raw_quant_price=g_quant,
        current_base_price=live_base,
        live_scoreboard=degraded_sb,
        adaptive_persistence_alpha=True,
        forward_tax_delta=tax_delta,
    )
    final_quant = guard_meta["gated_quant_price"]
    assert guard_meta["persistence_blended"] is True
    assert guard_meta["effective_guardrail_alpha"] == pytest.approx(0.90, abs=1e-4)
    assert final_hyb == pytest.approx(final_quant, abs=1e-4)
    # Full +$0.385 statutory restoration preserved (market -0.5c shrunk by 90% -> ~$3.2359)
    assert final_hyb == pytest.approx(live_base + tax_delta + 0.10 * (g_hyb - (live_base + tax_delta)), abs=2e-4)
    assert final_hyb >= 3.2350
