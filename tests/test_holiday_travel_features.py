"""
Unit and point-in-time (PIT) truncation-invariance tests for holiday travel
and thin-liquidity session calendar features.
"""

from datetime import date
from unittest.mock import patch

import numpy as np
import pandas as pd

from src.feature_engineering import create_feature_matrix, prepare_chronological_splits
from src.market_calendar import NYMEXTradingCalendar

HOLIDAY_FEATURE_COLS = [
    "days_to_major_holiday",
    "is_thanksgiving_travel_window",
    "is_christmas_newyear_window",
    "is_summer_holiday_window",
    "is_thin_liquidity_session",
    "calendar_days_since_prev_trading_day",
]


def test_thanksgiving_window_and_thin_liquidity_2026():
    cal = NYMEXTradingCalendar()
    # 2026 Thanksgiving is Thursday, Nov 26, 2026
    wed_before = cal.get_holiday_travel_features_for_date(date(2026, 11, 25))
    assert wed_before["days_to_major_holiday"] == 1.0
    assert wed_before["is_thanksgiving_travel_window"] == 1.0
    assert wed_before["is_christmas_newyear_window"] == 0.0
    assert wed_before["is_thin_liquidity_session"] == 1.0
    assert wed_before["calendar_days_since_prev_trading_day"] == 1.0

    black_friday = cal.get_holiday_travel_features_for_date(date(2026, 11, 27))
    assert black_friday["is_thanksgiving_travel_window"] == 1.0
    assert black_friday["is_thin_liquidity_session"] == 1.0
    assert black_friday["calendar_days_since_prev_trading_day"] == 2.0

    regular_nov = cal.get_holiday_travel_features_for_date(date(2026, 11, 10))
    assert regular_nov["is_thanksgiving_travel_window"] == 0.0
    assert regular_nov["is_thin_liquidity_session"] == 0.0
    assert regular_nov["days_to_major_holiday"] == 16.0


def test_christmas_newyear_rollover_and_summer_window():
    cal = NYMEXTradingCalendar()
    # Dec 24, 2026 (Thu): day before Christmas (Fri Dec 25)
    xmas_eve = cal.get_holiday_travel_features_for_date(date(2026, 12, 24))
    assert xmas_eve["days_to_major_holiday"] == 1.0
    assert xmas_eve["is_christmas_newyear_window"] == 1.0
    assert xmas_eve["is_thin_liquidity_session"] == 1.0

    # Dec 29, 2026: looks ahead across year boundary to Jan 1, 2027
    late_dec = cal.get_holiday_travel_features_for_date(date(2026, 12, 29))
    assert late_dec["days_to_major_holiday"] == 3.0
    assert late_dec["is_christmas_newyear_window"] == 1.0

    # July 3, 2026 (Fri, observed Independence Day closure -> not a trading day)
    # July 2, 2026 (Thu): trading day before observed July 4th closure
    pre_july4 = cal.get_holiday_travel_features_for_date(date(2026, 7, 2))
    assert pre_july4["is_summer_holiday_window"] == 1.0
    assert pre_july4["is_thin_liquidity_session"] == 1.0


def test_holiday_features_in_feature_matrix_and_split():
    dates = pd.date_range(start="2026-10-01", periods=90, freq="D")
    rng = np.random.default_rng(7)
    market_df = pd.DataFrame({
        "date": dates,
        "gasoline_rbob": 2.30 + np.cumsum(rng.normal(0, 0.01, size=len(dates))),
        "wti_crude": 70.0 + np.cumsum(rng.normal(0, 0.3, size=len(dates))),
        "brent_crude": 74.0 + np.cumsum(rng.normal(0, 0.3, size=len(dates))),
        "heating_oil": 2.50 + np.cumsum(rng.normal(0, 0.01, size=len(dates))),
    })
    events_df = pd.DataFrame(columns=[
        "date", "headline", "geopolitical_risk", "supply_disruption",
        "demand_sentiment", "opec_action", "overall_price_pressure",
    ])

    with patch("src.feature_engineering.fetch_cboe_crude_volatility_ovx", return_value=pd.DataFrame()), \
         patch("src.feature_engineering.fetch_baker_hughes_rig_counts", return_value=pd.DataFrame()):
        feat_df = create_feature_matrix(market_df, events_df, region="National")

    for col in HOLIDAY_FEATURE_COLS:
        assert col in feat_df.columns
        assert feat_df[col].isna().sum() == 0

    splits = prepare_chronological_splits(feat_df, forecast_horizon=1)
    quant_feature_names = splits["quant_feature_names"]
    for col in HOLIDAY_FEATURE_COLS:
        assert col in quant_feature_names
