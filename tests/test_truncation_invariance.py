"""
Truncation-Invariance Regression Test Harness (Issue #568)

Mathematically verifies that feature engineering across all quantitative,
physical alternative, and qualitative decay channels exhibits strict point-in-time
invariance and zero lookahead leakage:

    X_truncated[t] == X_full[t]   for all observation dates t in truncated dataset
"""

import pytest
import numpy as np
import pandas as pd
from unittest.mock import patch

from src.feature_engineering import create_feature_matrix


@pytest.fixture
def synthetic_multimodal_dataset():
    """Generates synthetic 120-day time series for market and events."""
    dates = pd.date_range(start="2026-01-01", periods=120, freq="D")
    
    np.random.seed(42)
    p_rbob = 2.40 + np.cumsum(np.random.normal(0, 0.02, size=len(dates)))
    p_wti = 75.0 + np.cumsum(np.random.normal(0, 0.50, size=len(dates)))
    p_brent = p_wti + 4.0 + np.random.normal(0, 0.10, size=len(dates))
    p_ho = p_rbob + 0.15 + np.random.normal(0, 0.01, size=len(dates))
    
    market_df = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": p_rbob,
        "wti_crude": p_wti,
        "brent_crude": p_brent,
        "heating_oil": p_ho
    })
    
    events_records = []
    for i in range(0, len(dates), 5):
        events_records.append({
            "date": dates[i],
            "headline": f"Synthetic energy event shock at {dates[i].strftime('%Y-%m-%d')}",
            "geopolitical_risk": float(np.random.uniform(-0.5, 0.8)),
            "supply_disruption": float(np.random.uniform(0.0, 0.9)),
            "demand_sentiment": float(np.random.uniform(-0.6, 0.6)),
            "opec_action": float(np.random.uniform(-0.4, 0.7)),
            "overall_price_pressure": float(np.random.uniform(-0.5, 0.5))
        })
    events_df = pd.DataFrame(events_records)
    
    return market_df, events_df


def test_truncation_invariance_national_feature_matrix(synthetic_multimodal_dataset):
    market_df, events_df = synthetic_multimodal_dataset
    
    # Define Cutoff date at Day 80 (out of 120)
    cutoff_date = market_df["date"].iloc[80]
    
    # Truncated dataset up to cutoff_date
    market_truncated = market_df[market_df["date"] <= cutoff_date].copy()
    events_truncated = events_df[events_df["date"] <= cutoff_date].copy()
    
    # Full dataset up to Day 120
    market_full = market_df.copy()
    events_full = events_df.copy()
    
    # Build feature matrices with network mocks
    with patch("src.feature_engineering.fetch_cboe_crude_volatility_ovx", return_value=pd.DataFrame()), \
         patch("src.feature_engineering.fetch_baker_hughes_rig_counts", return_value=pd.DataFrame()):
        feat_truncated = create_feature_matrix(market_truncated, events_truncated, region="National")
        feat_full = create_feature_matrix(market_full, events_full, region="National")
    
    assert not feat_truncated.empty
    assert not feat_full.empty
    
    # Common observation dates available in truncated training set
    common_dates = feat_truncated["date"].unique()
    
    feat_truncated_sub = feat_truncated[feat_truncated["date"].isin(common_dates)].sort_values("date").reset_index(drop=True)
    feat_full_sub = feat_full[feat_full["date"].isin(common_dates)].sort_values("date").reset_index(drop=True)
    
    assert len(feat_truncated_sub) == len(feat_full_sub)
    
    # Feature columns to check for zero lookahead leakage
    target_cols = [c for c in feat_truncated_sub.columns if "target" in c]
    feature_cols = [c for c in feat_truncated_sub.columns if c not in ["date"] + target_cols]
    
    for col in feature_cols:
        if col in feat_full_sub.columns:
            val_trunc = feat_truncated_sub[col].values
            val_full = feat_full_sub[col].values
            
            if np.issubdtype(val_trunc.dtype, np.number):
                valid_mask = ~(np.isnan(val_trunc) | np.isnan(val_full))
                np.testing.assert_allclose(
                    val_trunc[valid_mask],
                    val_full[valid_mask],
                    rtol=1e-5,
                    atol=1e-5,
                    err_msg=f"Lookahead leakage detected in feature column '{col}'!"
                )


def test_truncation_invariance_causal_decay(synthetic_multimodal_dataset):
    market_df, events_df = synthetic_multimodal_dataset
    cutoff_date = market_df["date"].iloc[60]
    
    market_truncated = market_df[market_df["date"] <= cutoff_date].copy()
    events_truncated = events_df[events_df["date"] <= cutoff_date].copy()
    
    with patch("src.feature_engineering.fetch_cboe_crude_volatility_ovx", return_value=pd.DataFrame()), \
         patch("src.feature_engineering.fetch_baker_hughes_rig_counts", return_value=pd.DataFrame()):
        feat_truncated = create_feature_matrix(market_truncated, events_truncated, region="National")
        feat_full = create_feature_matrix(market_df, events_df, region="National")
    
    # Find the latest available date in truncated feature matrix
    latest_common_date = feat_truncated["date"].max()
    
    decay_cols = [c for c in feat_truncated.columns if "decay" in c or "shock" in c or "event" in c]
    for col in decay_cols:
        if col in feat_full.columns:
            trunc_val = feat_truncated[feat_truncated["date"] == latest_common_date][col].values[0]
            full_val = feat_full[feat_full["date"] == latest_common_date][col].values[0]
            assert np.isclose(trunc_val, full_val, atol=1e-6), f"Decay feature {col} differs at {latest_common_date}!"


def test_truncation_invariance_cutoff_row(synthetic_multimodal_dataset):
    """
    Verifies that the final observation row (cutoff row) of a truncated dataset
    has identical feature values to the corresponding historical row in the full dataset (Issue #613 T-33).
    Ensures zero live connector pollution on the cutoff row.
    """
    market_df, events_df = synthetic_multimodal_dataset
    cutoff_date = market_df["date"].iloc[80]

    market_truncated = market_df[market_df["date"] <= cutoff_date].copy()
    events_truncated = events_df[events_df["date"] <= cutoff_date].copy()

    with patch("src.feature_engineering.fetch_cboe_crude_volatility_ovx", return_value=pd.DataFrame()), \
         patch("src.feature_engineering.fetch_baker_hughes_rig_counts", return_value=pd.DataFrame()):
        lbl_trunc, unlbl_trunc = create_feature_matrix(
            market_truncated, events_truncated, region="National", return_unlabelled_frame=True
        )
        lbl_full, unlbl_full = create_feature_matrix(
            market_df, events_df, region="National", return_unlabelled_frame=True
        )

    # In the truncated dataset, cutoff_date is the final row (unlabelled contemporary inference row)
    cutoff_row_trunc = unlbl_trunc[unlbl_trunc["date"] == cutoff_date]
    assert not cutoff_row_trunc.empty, f"Cutoff row {cutoff_date} not found in truncated dataset!"

    # In the full dataset, cutoff_date is at index 80 (part of labelled frame)
    full_matching_row = lbl_full[lbl_full["date"] == cutoff_date]
    if full_matching_row.empty:
        full_matching_row = unlbl_full[unlbl_full["date"] == cutoff_date]
    assert not full_matching_row.empty, f"Matching row {cutoff_date} not found in full dataset!"

    target_cols = [c for c in cutoff_row_trunc.columns if "target" in c]
    feature_cols = [c for c in cutoff_row_trunc.columns if c not in ["date"] + target_cols]

    for col in feature_cols:
        if col in full_matching_row.columns:
            v_trunc = cutoff_row_trunc[col].iloc[0]
            v_full = full_matching_row[col].iloc[0]
            if isinstance(v_trunc, (int, float, np.number)) and isinstance(v_full, (int, float, np.number)):
                if not (np.isnan(v_trunc) and np.isnan(v_full)):
                    np.testing.assert_allclose(
                        v_trunc, v_full, rtol=1e-5, atol=1e-5,
                        err_msg=f"Cutoff row lookahead mismatch in feature column '{col}' at {cutoff_date}!"
                    )


def test_bifurcated_supply_shock_decay_half_lives_issue_631():
    """
    Verifies Issue #631 bifurcation of physical supply shocks:
    - upstream_offshore_shutin decays rapidly with half-life t_1/2 = 3.5 days
    - downstream_refinery_damage decays slowly with half-life t_1/2 = 14.0 days
    """
    from src.feature_engineering import CATEGORY_HALF_LIVES_DAYS
    from src.event_analyzer import extract_event_features_rule_based

    assert CATEGORY_HALF_LIVES_DAYS["upstream_offshore_shutin"] == 3.5
    assert CATEGORY_HALF_LIVES_DAYS["downstream_refinery_damage"] == 14.0
    assert CATEGORY_HALF_LIVES_DAYS["supply_disruption"] == 14.0

    # Rule-based classification check
    up_scores = extract_event_features_rule_based("BSEE reports precautionary offshore platform evacuations and shut-in in Gulf of Mexico")
    assert up_scores["upstream_offshore_shutin"] > 0.0
    assert up_scores["downstream_refinery_damage"] == 0.0

    down_scores = extract_event_features_rule_based("Major refinery fire and coker unit shutdown at Baytown complex")
    assert down_scores["downstream_refinery_damage"] > 0.0
    assert down_scores["upstream_offshore_shutin"] == 0.0

    # Construct 30-day daily market series with a single impulse at Day 5
    dates = pd.date_range(start="2026-06-01", periods=30, freq="D")
    np.random.seed(7)
    # Use moderate autocorrelation series so context routing diagnostic recommends TRY_FUSION (fusion_weight = 1.0)
    rbob = 2.50 + 0.08 * np.sin(np.linspace(0, 8 * np.pi, len(dates)))
    market_df = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": rbob,
        "wti_crude": 75.0 + np.cos(np.linspace(0, 6 * np.pi, len(dates))),
        "brent_crude": 79.0 + np.cos(np.linspace(0, 6 * np.pi, len(dates))),
        "heating_oil": rbob + 0.15
    })
    events_df = pd.DataFrame([{
        "date": dates[5],
        "headline": "Combined offshore shut-in and refinery outage test",
        "geopolitical_risk": 0.0,
        "supply_disruption": 0.8,
        "upstream_offshore_shutin": 0.8,
        "downstream_refinery_damage": 0.8,
        "demand_sentiment": 0.0,
        "opec_action": 0.0,
        "overall_price_pressure": 0.3
    }])

    with patch("src.feature_engineering.fetch_cboe_crude_volatility_ovx", return_value=pd.DataFrame()), \
         patch("src.feature_engineering.fetch_baker_hughes_rig_counts", return_value=pd.DataFrame()):
        lbl_df, _ = create_feature_matrix(market_df, events_df, region="National", return_unlabelled_frame=True)
        full_df = lbl_df.attrs["full_feature_matrix"]

    # At Day 5 (index 5), both receive the 0.8 impulse
    val_up_0 = full_df.loc[5, "event_upstream_offshore_shutin"]
    val_down_0 = full_df.loc[5, "event_downstream_refinery_damage"]
    assert np.isclose(val_up_0, 0.8, atol=1e-6)
    assert np.isclose(val_down_0, 0.8, atol=1e-6)

    # 7 days later (index 12 = 2 half-lives for 3.5d, 0.5 half-lives for 14.0d):
    # upstream should be 0.8 * (0.5)^2 = 0.20; downstream should be 0.8 * (0.5)^0.5 = 0.565685
    val_up_7d = full_df.loc[12, "event_upstream_offshore_shutin"]
    val_down_7d = full_df.loc[12, "event_downstream_refinery_damage"]
    assert np.isclose(val_up_7d, 0.8 * 0.25, atol=1e-5)
    assert np.isclose(val_down_7d, 0.8 * (0.5 ** 0.5), atol=1e-5)
    assert val_up_7d < val_down_7d


def test_upstream_shutin_post_decay_envelope_and_calibrator_issue_848(tmp_path):
    """
    Issue #848: A pure upstream offshore shut-in must decay rapidly (t_1/2 = 3.5d) in BOTH
    event_upstream_offshore_shutin and the aggregate event_supply_disruption envelope (no 14d leakage),
    while EventEconometricCalibrator exposes bifurcated supply half-lives cleanly.
    """
    from src.event_calibration import EventEconometricCalibrator

    dates = pd.date_range(start="2026-06-01", periods=30, freq="D")
    rbob = 2.50 + 0.08 * np.sin(np.linspace(0, 8 * np.pi, len(dates)))
    market_df = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": rbob,
        "wti_crude": 75.0 + np.cos(np.linspace(0, 6 * np.pi, len(dates))),
        "brent_crude": 79.0 + np.cos(np.linspace(0, 6 * np.pi, len(dates))),
        "heating_oil": rbob + 0.15,
    })
    upstream_only_events = pd.DataFrame([{
        "date": dates[5],
        "headline": "BSEE precautionary offshore platform evacuation and wellhead shut-in",
        "geopolitical_risk": 0.0,
        "supply_disruption": 0.8,
        "upstream_offshore_shutin": 0.8,
        "downstream_refinery_damage": 0.0,
        "demand_sentiment": 0.0,
        "opec_action": 0.0,
        "overall_price_pressure": 0.2,
    }])

    with patch("src.feature_engineering.fetch_cboe_crude_volatility_ovx", return_value=pd.DataFrame()), \
         patch("src.feature_engineering.fetch_baker_hughes_rig_counts", return_value=pd.DataFrame()):
        lbl_df, _ = create_feature_matrix(market_df, upstream_only_events, region="National", return_unlabelled_frame=True)
        full_df = lbl_df.attrs["full_feature_matrix"]

    # After 7 days (2 half-lives at 3.5d), both upstream and aggregate supply_disruption must equal 0.8 * 0.25 = 0.20
    assert np.isclose(full_df.loc[12, "event_upstream_offshore_shutin"], 0.20, atol=1e-5)
    assert np.isclose(full_df.loc[12, "event_downstream_refinery_damage"], 0.0, atol=1e-6)
    assert np.isclose(full_df.loc[12, "event_supply_disruption"], 0.20, atol=1e-5)

    # Verify calibrator exposes bifurcated defaults compatible with CATEGORY_HALF_LIVES_DAYS
    cal = EventEconometricCalibrator(
        benchmark_file=str(tmp_path / "events.csv"),
        calibrated_params_file=str(tmp_path / "params.json"),
    )
    hl_dict = cal.get_calibrated_half_lives_dict()
    assert hl_dict["upstream_offshore_shutin"] == 3.5
    assert hl_dict["downstream_refinery_damage"] == 14.0
    assert hl_dict["upstream_offshore_shutin"] < hl_dict["downstream_refinery_damage"]


def test_ovx_no_backward_fill_and_truncation_invariance_issue_852():
    """
    Issue #852: Missing early OVX observations must NEVER be backward-filled from future
    OVX values, preserving strict point-in-time truncation invariance.
    """
    dates = pd.date_range(start="2026-01-01", periods=40, freq="D")
    rng = np.random.default_rng(17)
    rbob = 2.45 + np.cumsum(rng.normal(0.0, 0.02, size=len(dates)))
    market_df = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": rbob,
        "wti_crude": 74.0 + np.cumsum(rng.normal(0.0, 0.4, size=len(dates))),
        "brent_crude": 78.0 + np.cumsum(rng.normal(0.0, 0.4, size=len(dates))),
        "heating_oil": rbob + 0.14,
    })

    # OVX feed starts only on Day 15 (earlier rows must remain 0.0, not bfilled with 38.5)
    ovx_full = pd.DataFrame({
        "date": dates[15:],
        "ovx_volatility_index": np.linspace(38.5, 44.0, len(dates) - 15),
    })

    with patch("src.feature_engineering.fetch_cboe_crude_volatility_ovx", return_value=ovx_full), \
         patch("src.feature_engineering.fetch_baker_hughes_rig_counts", return_value=pd.DataFrame()):
        lbl_full, _ = create_feature_matrix(market_df, region="National", return_unlabelled_frame=True)
        full_df = lbl_full.attrs["full_feature_matrix"]

        # Truncate before OVX starts (Day 12)
        market_trunc = market_df.iloc[:13].copy()
        lbl_trunc, _ = create_feature_matrix(market_trunc, region="National", return_unlabelled_frame=True)
        trunc_df = lbl_trunc.attrs["full_feature_matrix"]

    # Days 0..14 must be 0.0 (no future OVX leaked backward), and finite returns
    assert (full_df["ovx_volatility_index"].iloc[:15] == 0.0).all()
    assert np.isclose(full_df["ovx_volatility_index"].iloc[15], 38.5)
    assert np.isfinite(full_df["ovx_return_1d"]).all()
    np.testing.assert_allclose(
        trunc_df["ovx_volatility_index"].values,
        full_df["ovx_volatility_index"].iloc[:len(trunc_df)].values,
        atol=1e-6,
    )


def test_context_routing_regime_flip_truncation_invariance_issue_852():
    """
    Issue #852: Future market autocorrelation shifts (TRY_FUSION -> SKIP_FUSION) after cutoff
    must NEVER retroactively alter historical decayed event features prior to cutoff.
    """
    dates = pd.date_range(start="2026-01-01", periods=120, freq="D")
    # Days 0..59: oscillatory (rho_5 < 0.95 -> TRY_FUSION)
    seg1 = 2.50 + 0.10 * np.sin(np.linspace(0, 12 * np.pi, 60))
    # Days 60..119: steep trend pushing full-series rho_5 > 0.95 (SKIP_FUSION)
    seg2 = seg1[-1] + np.linspace(0.05, 3.00, 60)
    rbob = np.concatenate([seg1, seg2])

    market_df = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": rbob,
        "wti_crude": rbob * 30.0,
        "brent_crude": rbob * 30.0 + 4.0,
        "heating_oil": rbob + 0.15,
    })
    events_df = pd.DataFrame([{
        "date": dates[10],
        "headline": "Major geopolitical supply escalation",
        "geopolitical_risk": 0.9,
        "supply_disruption": 0.7,
        "demand_sentiment": -0.2,
        "opec_action": 0.5,
        "overall_price_pressure": 0.6,
    }])

    cutoff_date = dates[55]
    with patch("src.feature_engineering.fetch_cboe_crude_volatility_ovx", return_value=pd.DataFrame()), \
         patch("src.feature_engineering.fetch_baker_hughes_rig_counts", return_value=pd.DataFrame()):
        lbl_trunc, _ = create_feature_matrix(
            market_df[market_df["date"] <= cutoff_date].copy(),
            events_df[events_df["date"] <= cutoff_date].copy(),
            region="National",
            return_unlabelled_frame=True,
        )
        lbl_full, _ = create_feature_matrix(
            market_df.copy(),
            events_df.copy(),
            region="National",
            return_unlabelled_frame=True,
        )

    trunc_all = lbl_trunc.attrs["full_feature_matrix"]
    full_all = lbl_full.attrs["full_feature_matrix"]
    full_prefix = full_all[full_all["date"] <= cutoff_date].reset_index(drop=True)

    for col in ("event_geopolitical_risk", "event_supply_disruption", "event_overall_price_pressure"):
        np.testing.assert_allclose(
            trunc_all[col].values,
            full_prefix[col].values,
            rtol=1e-6,
            atol=1e-6,
            err_msg=f"Context-routing regime flip leaked future prices into historical '{col}'!",
        )


def test_live_inference_does_not_overwrite_historical_spot_rin_nymex_issue_852():
    """
    Issue #852: Live spot, RIN, and NYMEX forward readings under is_live_inference=True
    must update ONLY the final contemporary inference row and never overwrite historical training rows.
    """
    dates = pd.date_range(start="2026-01-01", periods=30, freq="B")
    market_df = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": np.linspace(2.40, 2.60, len(dates)),
        "wti_crude": np.linspace(72.0, 76.0, len(dates)),
        "brent_crude": np.linspace(76.0, 80.0, len(dates)),
        "heating_oil": np.linspace(2.55, 2.75, len(dates)),
    })

    fake_spot = {
        "spot_prices": {"group3_tulsa_spot_per_gal": 3.999, "gulf_coast_spot_per_gal": 3.888},
        "spot_basis": {"group3_tulsa_basis": 0.420},
        "physical_crack_321_bbl": {"gulf_coast_321_crack_bbl": 41.25},
    }
    fake_rin = {
        "rin_prices": {"d6_ethanol_per_rin": 1.234, "d4_biodiesel_per_rin": 1.567, "d3_cellulosic_per_rin": 2.345},
        "calculated_rvo_cost_per_gal": 0.222,
    }
    fake_nymex = {
        "forward_features": {
            "rbob_calendar_spread_m1_m2": 0.199,
            "wti_calendar_spread_m1_m2": 1.88,
            "crack_spread_321": 0.99,
            "curve_backwardation_flag": 0.0,
        }
    }

    with patch("src.feature_engineering.fetch_cboe_crude_volatility_ovx", return_value=pd.DataFrame()), \
         patch("src.feature_engineering.fetch_baker_hughes_rig_counts", return_value=pd.DataFrame()), \
         patch("src.data_ingestion.EIARegionalSpotConnector.fetch_daily_regional_spot_prices", return_value=fake_spot), \
         patch("src.data_ingestion.EPARINDataConnector.fetch_rin_market_data", return_value=fake_rin), \
         patch("src.data_ingestion.NYMEXForwardCurveConnector.fetch_forward_curve_spreads", return_value=fake_nymex):
        lbl_hist, _ = create_feature_matrix(market_df, region="Tulsa_OK", is_live_inference=False, return_unlabelled_frame=True)
        lbl_live, _ = create_feature_matrix(market_df, region="Tulsa_OK", is_live_inference=True, return_unlabelled_frame=True)

    hist_all = lbl_hist.attrs["full_feature_matrix"]
    live_all = lbl_live.attrs["full_feature_matrix"]

    # Historical rows (all rows except the final live row) must remain completely uncontaminated
    for col in ("eia_regional_spot_price", "epa_rin_d6_price", "rbob_calendar_spread_m1_m2"):
        np.testing.assert_allclose(
            live_all[col].iloc[:-1].values,
            hist_all[col].iloc[:-1].values,
            atol=1e-6,
            err_msg=f"Live reading leaked into historical training rows for '{col}'!",
        )

    # Final contemporary inference row must carry the live readings
    assert np.isclose(live_all["eia_regional_spot_price"].iloc[-1], 3.999)
    assert np.isclose(live_all["epa_rin_d6_price"].iloc[-1], 1.234)
    assert np.isclose(live_all["rbob_calendar_spread_m1_m2"].iloc[-1], 0.199)


def test_vintage_loader_enforces_publication_date_availability_issue_852(tmp_path):
    """
    Issue #852: Bitemporal vintage records published after their observation date (release lag)
    must only become available on their publication date (max(valid_date, as_of)), never earlier.
    """
    import json
    from src.feature_engineering import _load_vintage_timeseries

    vfile = tmp_path / "lagged_vintages.json"
    vfile.write_text(
        json.dumps([
            {"valid_date": "2026-01-10", "as_of": "2026-01-15 10:30:00", "metric": 100.0},
            {"valid_date": "2026-01-18", "as_of": "2026-01-18 14:00:00", "metric": 105.0},
            {"valid_date": "2026-01-19", "as_of": "2026-01-25 10:30:00", "metric": 110.0},
        ]),
        encoding="utf-8",
    )

    df_cut = _load_vintage_timeseries(str(vfile), {"metric": "m_val"}, as_of_cutoff="2026-01-20")
    assert list(df_cut["date"].dt.strftime("%Y-%m-%d")) == ["2026-01-15", "2026-01-18"]
    assert df_cut["m_val"].tolist() == [100.0, 105.0]


def test_regional_retail_series_selection_truncation_invariance_issue_903():
    """
    Issue #903: a second publication on the higher-priority metro series at t_late must not
    mutate the retail features, series provenance, or lag/return calculations of any origin
    t_early < t_late, and earlier origins must match a run truncated at t_early.
    """
    from src.eia_retail_feed import EIARetailFeed, get_regional_retail_history
    from src.feature_engineering import (
        RETAIL_CAUSAL_HANDOFF_COL,
        RETAIL_CAUSAL_REGIME_COL,
        RETAIL_CAUSAL_SERIES_ID_COL,
        RETAIL_CAUSAL_VALUE_COL,
        build_causal_retail_history_column,
        compute_same_series_retail_change,
    )

    dates = pd.bdate_range("2026-06-01", "2026-08-31")
    t_late = pd.Timestamp("2026-07-21")  # publication day of metro survey 2026-07-20
    state_hist = {
        d.strftime("%Y-%m-%d"): round(3.40 + 0.05 * np.sin(i * 0.7), 4)
        for i, d in enumerate(pd.date_range("2026-05-04", "2026-08-31", freq="W-MON"))
    }

    def _features(metro_hist, origin_dates):
        histories = {"GASREGWIL": state_hist, "GASREGWCHI": metro_hist}

        class _OfflineFeed(EIARetailFeed):
            def fetch_series_history(self, series_id):
                hist = histories.get(series_id)
                if not hist:
                    return {}
                self._series_meta_cache[series_id] = self._default_series_meta(
                    series_id, actual_source="eia_api_v2", actual_series_id=series_id
                )
                return dict(hist)

        retail = get_regional_retail_history("Chicago_IL", pd.Series(origin_dates), feed=_OfflineFeed())
        out = build_causal_retail_history_column(pd.DataFrame({"date": origin_dates}), retail)
        out["filled"] = retail.to_numpy(dtype=float)
        out["lag_change_1"] = compute_same_series_retail_change(out, periods=1)
        out["lag_return_5"] = compute_same_series_retail_change(out, periods=5, as_return=True)
        cols = [
            RETAIL_CAUSAL_VALUE_COL,
            RETAIL_CAUSAL_SERIES_ID_COL,
            RETAIL_CAUSAL_REGIME_COL,
            RETAIL_CAUSAL_HANDOFF_COL,
            "filled",
            "lag_change_1",
            "lag_return_5",
        ]
        return out[cols], retail.attrs["retail_history_meta"]

    base, base_meta = _features({"2026-06-15": 3.62}, dates)
    late, late_meta = _features({"2026-06-15": 3.62, "2026-07-20": 3.71}, dates)
    n_early = int((dates < t_late).sum())
    pd.testing.assert_frame_equal(base.iloc[:n_early], late.iloc[:n_early])
    assert base_meta["selected_series_id"] == "GASREGWIL"
    assert late_meta["selected_series_id"] == "GASREGWCHI"
    assert set(late[RETAIL_CAUSAL_SERIES_ID_COL].iloc[:n_early]) == {"GASREGWIL"}
    assert set(late[RETAIL_CAUSAL_SERIES_ID_COL].iloc[n_early:]) == {"GASREGWCHI"}
    assert bool(late[RETAIL_CAUSAL_HANDOFF_COL].iloc[n_early]) is True
    assert pd.isna(late["lag_change_1"].iloc[n_early])

    for cut in (pd.Timestamp("2026-07-10"), t_late):
        trunc_dates = dates[dates <= cut]
        trunc, _ = _features({"2026-06-15": 3.62, "2026-07-20": 3.71}, trunc_dates)
        pd.testing.assert_frame_equal(trunc, late.iloc[: len(trunc_dates)])


def test_multi_revision_retail_vintage_truncation_invariance_issue_902():
    """
    Issue #902: survey date d first published at t1 with v1 and later revised at t2 > t1 with v2.
    Appending the revision (d, t2, v2) must not change retail features at any origin < t2 (they
    keep v1 -- never v2, never dropped), origins >= t2 must see v2 published at t2, and earlier
    origins must match runs truncated before t2 even though the revision is already recorded.
    """
    from src.eia_retail_feed import (
        EIARetailFeed,
        _flatten_retail_revisions,
        get_observed_regional_retail_observations_with_metadata,
        get_regional_retail_history,
        normalize_retail_revisions,
    )
    from src.feature_engineering import (
        RETAIL_CAUSAL_OBS_DATE_COL,
        RETAIL_CAUSAL_PUBLISHED_AT_COL,
        RETAIL_CAUSAL_VALUE_COL,
        build_causal_retail_history_column,
        compute_same_series_retail_change,
    )

    dates = pd.bdate_range("2026-06-01", "2026-08-31")
    d_rev = "2026-07-13"  # Monday survey, scheduled publication Tue 2026-07-14 (date-only stamp)
    t2_raw = "2026-07-16T15:30:00Z"
    t2 = pd.Timestamp("2026-07-16 15:30:00")
    mondays = pd.date_range("2026-05-04", "2026-08-31", freq="W-MON")
    base_raw = {
        d.strftime("%Y-%m-%d"): [[None, round(3.50 + 0.04 * np.sin(i * 0.6), 3)]]
        for i, d in enumerate(mondays)
    }
    v1 = base_raw[d_rev][0][1]
    v2 = round(v1 + 0.137, 3)
    revised_raw = {k: [list(r) for r in v] for k, v in base_raw.items()}
    revised_raw[d_rev].append([t2_raw, v2])

    class _RevisionFeed(EIARetailFeed):
        def __init__(self, raw):
            super().__init__()
            self._raw = raw

        def fetch_series_history(self, series_id):
            if series_id != "GASREGWCHI":
                return {}
            revs = normalize_retail_revisions(self._raw)
            flat, avail = _flatten_retail_revisions(revs)
            self._series_meta_cache[series_id] = self._default_series_meta(
                series_id,
                actual_source="eia_api_v2",
                actual_series_id=series_id,
                obs_availability_dates=avail,
            )
            self._series_revisions_cache[series_id] = revs
            return flat

    def _features(raw, origin_dates):
        retail = get_regional_retail_history("Chicago_IL", pd.Series(origin_dates), feed=_RevisionFeed(raw))
        out = build_causal_retail_history_column(pd.DataFrame({"date": origin_dates}), retail)
        out["filled"] = retail.to_numpy(dtype=float)
        out["lag_change_1"] = compute_same_series_retail_change(out, periods=1)
        out["lag_return_5"] = compute_same_series_retail_change(out, periods=5, as_return=True)
        return out.reset_index(drop=True), retail.attrs["retail_history_meta"]

    base, _ = _features(base_raw, dates)
    revised, revised_meta = _features(revised_raw, dates)
    n_early = int((dates < t2.normalize()).sum())  # daily origins resolve to end of day

    # 1. Appending the revision leaves every origin < t2 untouched.
    pd.testing.assert_frame_equal(base.iloc[:n_early], revised.iloc[:n_early])

    by_date = revised.set_index(pd.DatetimeIndex(dates))
    for day in ("2026-07-14", "2026-07-15"):  # t1 <= origin < t2 -> v1, never dropped, never v2
        row = by_date.loc[pd.Timestamp(day)]
        assert row[RETAIL_CAUSAL_VALUE_COL] == pytest.approx(v1)
        assert row[RETAIL_CAUSAL_OBS_DATE_COL] == pd.Timestamp(d_rev)
        assert row["filled"] == pytest.approx(v1)
    for day in ("2026-07-16", "2026-07-17", "2026-07-20"):  # origin >= t2 -> v2 published at t2
        row = by_date.loc[pd.Timestamp(day)]
        assert row[RETAIL_CAUSAL_VALUE_COL] == pytest.approx(v2)
        assert row[RETAIL_CAUSAL_OBS_DATE_COL] == pd.Timestamp(d_rev)
        assert row[RETAIL_CAUSAL_PUBLISHED_AT_COL] == t2
    assert by_date.loc[pd.Timestamp("2026-07-16"), "filled"] == pytest.approx(v2)
    assert revised_meta["raw_observed_prices"][d_rev] == pytest.approx(v2)
    assert [r[1] for r in revised_meta["raw_observed_revisions"][d_rev]] == [v1, v2]

    # 2. Runs truncated before/at t2 (revision already recorded) match the full run's prefix.
    for cut in (pd.Timestamp("2026-07-15"), pd.Timestamp("2026-07-16"), pd.Timestamp("2026-07-20")):
        trunc_dates = dates[dates <= cut]
        trunc, _ = _features(revised_raw, trunc_dates)
        pd.testing.assert_frame_equal(trunc, revised.iloc[: len(trunc_dates)].reset_index(drop=True))

    # 3. Observed ground-truth maps at cutoffs < t2 are identical with and without the revision.
    for cutoff in ("2026-07-14", "2026-07-15T23:00:00Z", "2026-07-16T15:29:59Z"):
        obs_b, pub_b, _ = get_observed_regional_retail_observations_with_metadata(
            "Chicago_IL", dates, feed=_RevisionFeed(base_raw), include_cached_aaa=False, as_of_cutoff=cutoff
        )
        obs_r, pub_r, _ = get_observed_regional_retail_observations_with_metadata(
            "Chicago_IL", dates, feed=_RevisionFeed(revised_raw), include_cached_aaa=False, as_of_cutoff=cutoff
        )
        assert obs_b == obs_r and pub_b == pub_r
        assert obs_r[d_rev] == pytest.approx(v1)
    obs_late, pub_late, _ = get_observed_regional_retail_observations_with_metadata(
        "Chicago_IL", dates, feed=_RevisionFeed(revised_raw), include_cached_aaa=False, as_of_cutoff=t2_raw
    )
    assert obs_late[d_rev] == pytest.approx(v2)
    assert pd.Timestamp(pub_late[d_rev]).tz_convert("UTC").tz_localize(None) == t2
