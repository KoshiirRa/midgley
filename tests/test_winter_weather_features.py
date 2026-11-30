"""
Unit and point-in-time (PIT) tests for climatology-relative HDD anomaly and
region-specific hard-freeze duration features.
"""

from unittest.mock import patch

import numpy as np
import pandas as pd

from src.feature_engineering import create_feature_matrix, prepare_chronological_splits
from src.noaa_weather import get_hub_hard_freeze_threshold_f

WINTER_WEATHER_COLS = [
    "hdd_anomaly",
    "hdd_anomaly_5d_rolling",
    "hard_freeze_warning_flag",
    "hard_freeze_consecutive_days",
]


def test_hub_hard_freeze_thresholds_are_region_aware():
    assert get_hub_hard_freeze_threshold_f("Houston_TX") == 20.0
    assert get_hub_hard_freeze_threshold_f("Gulf Coast") == 20.0
    assert get_hub_hard_freeze_threshold_f("Tulsa_OK") == 15.0
    assert get_hub_hard_freeze_threshold_f("Chicago_IL") == 5.0
    assert get_hub_hard_freeze_threshold_f("Los_Angeles_CA") == 28.0
    assert get_hub_hard_freeze_threshold_f("National") == 20.0


def test_hdd_anomaly_and_hard_freeze_consecutive_days_in_feature_matrix():
    dates = pd.date_range(start="2026-01-01", periods=60, freq="D")
    rng = np.random.default_rng(11)
    market_df = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": 2.25 + np.cumsum(rng.normal(0, 0.01, size=len(dates))),
        "wti_crude": 72.0 + np.cumsum(rng.normal(0, 0.3, size=len(dates))),
        "brent_crude": 76.0 + np.cumsum(rng.normal(0, 0.3, size=len(dates))),
        "heating_oil": 2.55 + np.cumsum(rng.normal(0, 0.01, size=len(dates))),
    })
    events_df = pd.DataFrame(columns=[
        "date", "headline", "geopolitical_risk", "supply_disruption",
        "demand_sentiment", "opec_action", "overall_price_pressure",
    ])

    # Inject a 3-day Gulf Coast hard freeze (mean temp 15F -> HDD = 50.0) on Jan 20-22
    vintage_rows = pd.DataFrame({
        "date": pd.to_datetime(["2026-01-20", "2026-01-21", "2026-01-22"]),
        "hdd_daily_v": [50.0, 52.0, 48.0],
        "cdd_daily_v": [0.0, 0.0, 0.0],
        "freeze_warning_flag_v": [1.0, 1.0, 1.0],
    })

    def _fake_vintage_loader(filepath, col_map, as_of_cutoff=None, nested_key=None):
        if "degree_days_vintages" in filepath:
            return vintage_rows.copy()
        return pd.DataFrame()

    with patch("src.feature_engineering.fetch_cboe_crude_volatility_ovx", return_value=pd.DataFrame()), \
         patch("src.feature_engineering.fetch_baker_hughes_rig_counts", return_value=pd.DataFrame()), \
         patch("src.feature_engineering._load_vintage_timeseries", side_effect=_fake_vintage_loader):
        feat_df = create_feature_matrix(market_df, events_df, region="Houston_TX")

    for col in WINTER_WEATHER_COLS:
        assert col in feat_df.columns
        assert feat_df[col].isna().sum() == 0

    freeze_slice = feat_df[feat_df["date"].isin(pd.to_datetime(["2026-01-19", "2026-01-20", "2026-01-21", "2026-01-22", "2026-01-23"]))].reset_index(drop=True)
    assert freeze_slice["hard_freeze_warning_flag"].tolist() == [0.0, 1.0, 1.0, 1.0, 0.0]
    assert freeze_slice["hard_freeze_consecutive_days"].tolist() == [0.0, 1.0, 2.0, 3.0, 0.0]
    assert (freeze_slice.loc[1:3, "hdd_anomaly"] > 20.0).all()

    splits = prepare_chronological_splits(feat_df, forecast_horizon=1)
    for col in WINTER_WEATHER_COLS:
        assert col in splits["quant_feature_names"]
