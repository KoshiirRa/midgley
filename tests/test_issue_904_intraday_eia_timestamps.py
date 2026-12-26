"""
Issue #904: intraday EIA retail release timestamps and strict causal intraday alignment.

- `EIAClientV2` records timezone-aware, holiday/DST-aware release timestamps per observation.
- `EIARetailFeed` propagates them into series metadata (`obs_availability_dates`).
- `get_regional_retail_history()` provenance distinguishes verified intraday release timestamps
  from date-only schedule fallbacks.
- `align_retail_observations_causally()` / `build_causal_retail_history_column()` join with
  `published_at <= origin_timestamp` per market row, preserving distinct same-day intraday bars.

All tests are offline (no sockets) and isolated under TESTING=1.
"""

from typing import Any, Dict, Optional, Tuple
from unittest.mock import MagicMock

import pandas as pd
import pytest

from src import eia_retail_feed as erf
from src.eia_api_client import EIAClientV2
from src.feature_engineering import (
    RETAIL_CAUSAL_OBS_DATE_COL,
    RETAIL_CAUSAL_PUBLISHED_AT_COL,
    RETAIL_CAUSAL_VALUE_COL,
    align_retail_observations_causally,
    build_causal_retail_history_column,
)

# Weekly Monday surveys. 2026-09-07 is Labor Day -> published Wednesday 2026-09-09.
# 2026-09-14 is a regular Monday -> published Tuesday 2026-09-15 at 10:00 EDT (14:00Z).
HISTORY = {
    "2026-08-31": 3.10,
    "2026-09-07": 3.20,
    "2026-09-14": 3.30,
}
PRIOR_SURVEY_PRICE = 3.20
NEW_SURVEY_PRICE = 3.30

# Release day for survey 2026-09-14: pre-release bar 09:00 EDT, post-release bar 16:00 EDT.
PRE_RELEASE_BAR_UTC = "2026-09-15 13:00:00"
POST_RELEASE_BAR_UTC = "2026-09-15 20:00:00"


def _intraday_market_df(tz_aware: bool = False) -> pd.DataFrame:
    if tz_aware:
        dates = [
            pd.Timestamp("2026-09-14 16:00", tz="America/New_York"),
            pd.Timestamp("2026-09-15 09:00", tz="America/New_York"),
            pd.Timestamp("2026-09-15 16:00", tz="America/New_York"),
            pd.Timestamp("2026-09-16 16:00", tz="America/New_York"),
        ]
    else:
        dates = [
            pd.Timestamp("2026-09-14"),
            pd.Timestamp(PRE_RELEASE_BAR_UTC),
            pd.Timestamp(POST_RELEASE_BAR_UTC),
            pd.Timestamp("2026-09-16"),
        ]
    return pd.DataFrame({"date": dates, "gasoline_rbob": [2.40, 2.41, 2.45, 2.44]})


class _StubV2ClientWithTimestamps:
    """Offline EIA v2 client exposing per-observation release timestamps."""

    def __init__(self, history: Dict[str, float]):
        self._history = history

    def fetch_retail_gasoline_series_with_metadata(self, series_id: str) -> Tuple[Dict[str, float], Dict[str, str]]:
        pub_map = {
            d: erf.compute_eia_weekly_release_timestamp(d).strftime("%Y-%m-%dT%H:%M:%SZ")
            for d in self._history
        }
        return dict(self._history), pub_map

    def fetch_retail_gasoline_series(self, series_id: str) -> Dict[str, float]:
        return dict(self._history)


class _StubLegacyV2Client:
    """Offline legacy EIA v2 client without release timestamps (date-only schedule fallback)."""

    def __init__(self, history: Dict[str, float]):
        self._history = history

    def fetch_retail_gasoline_series(self, series_id: str) -> Dict[str, float]:
        return dict(self._history)


@pytest.fixture
def forced_feed(monkeypatch):
    """Builds an `EIARetailFeed` that exercises the real EIA v2 code path against an offline stub."""
    from src.lookup_cache import global_cache

    monkeypatch.setenv("TESTING", "1")
    monkeypatch.setenv("TEST_EIA_FORCE", "1")
    monkeypatch.setattr(global_cache, "get", lambda *a, **k: None)
    monkeypatch.setattr(global_cache, "set", lambda *a, **k: None)

    def _make(client: Any) -> erf.EIARetailFeed:
        monkeypatch.setattr("src.eia_api_client.get_eia_client", lambda: client)
        return erf.EIARetailFeed()

    return _make


def test_scheduled_release_timestamp_is_timezone_aware_holiday_and_dst_aware():
    regular = erf.compute_eia_weekly_release_timestamp("2026-09-14")
    assert regular.tzinfo is not None
    assert regular == pd.Timestamp("2026-09-15 14:00:00", tz="UTC")  # 10:00 EDT
    labor_day = erf.compute_eia_weekly_release_timestamp("2026-09-07")
    assert labor_day == pd.Timestamp("2026-09-09 14:00:00", tz="UTC")  # Wednesday after holiday
    winter = erf.compute_eia_weekly_release_timestamp("2026-12-07")
    assert winter == pd.Timestamp("2026-12-08 15:00:00", tz="UTC")  # 10:00 EST


def test_eia_v2_client_records_intraday_release_timestamps_per_observation():
    client = EIAClientV2(api_key="DUMMY_TEST_EIA_KEY")
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "response": {
            "data": [
                {"period": "2026-09-07", "value": "3.20"},
                {"period": "2026-09-14", "value": "3.30"},
                {"period": "2026-12-07", "value": "3.05"},
            ]
        }
    }
    client.session = MagicMock()
    client.session.get.return_value = resp
    client.vintage_store = MagicMock()

    history, pub_map = client.fetch_retail_gasoline_series_with_metadata("EMM_EPMR_PTE_NUS_DPG")
    assert history == {"2026-09-07": 3.2, "2026-09-14": 3.3, "2026-12-07": 3.05}
    assert pub_map == {
        "2026-09-07": "2026-09-09T14:00:00Z",
        "2026-09-14": "2026-09-15T14:00:00Z",
        "2026-12-07": "2026-12-08T15:00:00Z",
    }
    recorded = {
        c.kwargs["obs_date"]: c.kwargs["published_at"]
        for c in client.vintage_store.record_observation.call_args_list
    }
    assert recorded == pub_map

    # Legacy dict-returning contract is preserved
    assert client.fetch_retail_gasoline_series("EMM_EPMR_PTE_NUS_DPG", record_vintages=False) == history


def test_causal_availability_distinguishes_verified_intraday_from_date_only_fallback():
    obs_ts = pd.Timestamp("2026-09-14")
    ts, precision = erf.resolve_eia_obs_causal_availability(
        obs_ts, "2026-09-14", {"2026-09-14": "2026-09-15T14:00:00Z"}
    )
    assert precision == erf.AVAILABILITY_PRECISION_INTRADAY
    assert ts == pd.Timestamp("2026-09-15 14:00:00")

    ts, precision = erf.resolve_eia_obs_causal_availability(obs_ts, "2026-09-14", {})
    assert precision == erf.AVAILABILITY_PRECISION_DATE_ONLY
    assert ts == pd.Timestamp("2026-09-15 23:59:59.999999")

    # Holiday-unaware legacy stamp (Tuesday) never moves a Wednesday post-holiday release earlier
    ts, precision = erf.resolve_eia_obs_causal_availability(
        pd.Timestamp("2026-09-07"), "2026-09-07", {"2026-09-07": "2026-09-08T15:00:00Z"}
    )
    assert precision == erf.AVAILABILITY_PRECISION_DATE_ONLY
    assert ts == pd.Timestamp("2026-09-09 23:59:59.999999")

    # Explicit intraday stamps earlier than the scheduled release clock are floored to it
    ts, precision = erf.resolve_eia_obs_causal_availability(
        obs_ts, "2026-09-14", {"2026-09-14": "2026-09-15T08:00:00Z"}
    )
    assert precision == erf.AVAILABILITY_PRECISION_INTRADAY
    assert ts == pd.Timestamp("2026-09-15 14:00:00")

    assert erf.resolve_eia_obs_causal_availability(obs_ts, "2026-09-14", {"2026-09-14": "garbage"}) is None


def test_feed_propagates_api_release_timestamps_into_metadata_and_provenance(forced_feed):
    feed = forced_feed(_StubV2ClientWithTimestamps(HISTORY))
    history = feed.fetch_series_history("GASREGW")
    assert history == HISTORY
    meta = feed.get_series_metadata("GASREGW")
    assert meta["actual_source"] == "eia_api_v2"
    assert meta["is_unverified_legacy_cache"] is False
    assert meta["obs_availability_dates"] == {
        "2026-08-31": "2026-09-01T14:00:00Z",
        "2026-09-07": "2026-09-09T14:00:00Z",
        "2026-09-14": "2026-09-15T14:00:00Z",
    }

    market_df = _intraday_market_df()
    series = erf.get_regional_retail_history("National", market_df["date"], feed=feed)
    prov = series.attrs["retail_history_meta"]
    assert prov["is_proxy_or_fallback"] is False
    assert set(prov["raw_observed_pub_precision"].values()) == {erf.AVAILABILITY_PRECISION_INTRADAY}
    assert prov["raw_observed_published_at"]["2026-09-14"].startswith("2026-09-15T14:00:00")


@pytest.mark.parametrize("tz_aware", [False, True])
def test_intraday_release_day_pre_and_post_release_bars_see_distinct_surveys(forced_feed, tz_aware):
    """Acceptance criterion for #904: two same-day origins on the EIA release day."""
    feed = forced_feed(_StubV2ClientWithTimestamps(HISTORY))
    market_df = _intraday_market_df(tz_aware=tz_aware)
    series = erf.get_regional_retail_history("National", market_df["date"], feed=feed)

    out = build_causal_retail_history_column(market_df, series)
    assert len(out) == len(market_df)
    assert list(out.index) == list(market_df.index)

    vals = out[RETAIL_CAUSAL_VALUE_COL].tolist()
    assert vals[1] == PRIOR_SURVEY_PRICE, "pre-release bar must only see the prior week's survey"
    assert vals[2] == NEW_SURVEY_PRICE, "post-release bar must see the newly released survey"
    assert vals[0] == PRIOR_SURVEY_PRICE
    assert vals[3] == NEW_SURVEY_PRICE
    assert out[RETAIL_CAUSAL_OBS_DATE_COL].iloc[1] == pd.Timestamp("2026-09-07")
    assert out[RETAIL_CAUSAL_OBS_DATE_COL].iloc[2] == pd.Timestamp("2026-09-14")
    # Strict causality on every row: published_at <= origin
    origins = pd.to_datetime(market_df["date"], utc=True).dt.tz_localize(None)
    if not tz_aware:
        origins = origins.where(origins != origins.dt.normalize(), origins.dt.normalize() + pd.Timedelta(hours=23, minutes=59, seconds=59, microseconds=999999))
    assert (out[RETAIL_CAUSAL_PUBLISHED_AT_COL] <= origins).all()


def test_date_only_fallback_never_leaks_into_same_day_intraday_bars(forced_feed):
    feed = forced_feed(_StubLegacyV2Client(HISTORY))
    market_df = _intraday_market_df()
    series = erf.get_regional_retail_history("National", market_df["date"], feed=feed)
    prov = series.attrs["retail_history_meta"]
    assert set(prov["raw_observed_pub_precision"].values()) == {erf.AVAILABILITY_PRECISION_DATE_ONLY}

    out = build_causal_retail_history_column(market_df, series)
    assert len(out) == len(market_df)
    # Without a verified release timestamp, the survey only becomes visible at end of publication day
    assert out[RETAIL_CAUSAL_VALUE_COL].tolist() == [3.20, 3.20, 3.20, 3.30]


def test_daily_market_frames_are_backward_compatible(forced_feed):
    """Daily (date-only) origins keep date-level publication semantics for both timestamp kinds."""
    daily_df = pd.DataFrame({"date": pd.to_datetime(["2026-09-14", "2026-09-15", "2026-09-16"])})
    for client in (_StubV2ClientWithTimestamps(HISTORY), _StubLegacyV2Client(HISTORY)):
        feed = forced_feed(client)
        series = erf.get_regional_retail_history("National", daily_df["date"], feed=feed)
        out = build_causal_retail_history_column(daily_df, series)
        assert len(out) == len(daily_df)
        assert out[RETAIL_CAUSAL_VALUE_COL].tolist() == [3.20, 3.30, 3.30]


def test_legacy_provenance_midnight_pub_dates_are_treated_as_date_only():
    market_df = _intraday_market_df()
    series = pd.Series([3.2, 3.2, 3.3, 3.3], index=market_df.index)
    series.attrs["retail_history_meta"] = {
        "is_proxy_or_fallback": False,
        "raw_observed_prices": dict(HISTORY),
        "raw_observed_pub_dates": {
            "2026-08-31": "2026-09-01T00:00:00Z",
            "2026-09-07": "2026-09-09T00:00:00Z",
            "2026-09-14": "2026-09-15T00:00:00Z",
        },
    }
    out = build_causal_retail_history_column(market_df, series)
    assert out[RETAIL_CAUSAL_VALUE_COL].tolist() == [3.20, 3.20, 3.20, 3.30]


def test_proxy_or_missing_provenance_fails_closed():
    market_df = _intraday_market_df()
    out = build_causal_retail_history_column(market_df, pd.Series([3.3] * 4, index=market_df.index))
    assert len(out) == len(market_df)
    assert out[RETAIL_CAUSAL_VALUE_COL].isna().all()

    proxy = pd.Series([3.3] * 4, index=market_df.index)
    proxy.attrs["retail_history_meta"] = {
        "is_proxy_or_fallback": True,
        "raw_observed_prices": dict(HISTORY),
        "raw_observed_published_at": {"2026-09-14": "2026-09-15T14:00:00Z"},
    }
    assert build_causal_retail_history_column(market_df, proxy)[RETAIL_CAUSAL_VALUE_COL].isna().all()


def test_aligner_rejects_late_published_older_survey_and_missing_published_at():
    origins = pd.Series(pd.to_datetime(["2026-09-10 12:00", "2026-09-20 12:00"]), index=[10, 20])
    prices = {"2026-09-07": 3.20, "2026-09-14": 3.30, "2026-08-31": 3.10}
    published = {
        "2026-09-07": "2026-09-09T14:00:00Z",
        "2026-09-14": "2026-09-15T14:00:00Z",
        # Older survey revised/published after a newer one must not overwrite it
        "2026-08-31": "2026-09-18T14:00:00Z",
    }
    out = align_retail_observations_causally(origins, prices, published)
    assert list(out.index) == [10, 20]
    assert out[RETAIL_CAUSAL_VALUE_COL].tolist() == [3.20, 3.30]

    out_missing = align_retail_observations_causally(origins, {"2026-09-14": 3.30}, {})
    assert out_missing[RETAIL_CAUSAL_VALUE_COL].isna().all()


def _runner_aligned(market_df: pd.DataFrame, series: pd.Series) -> Optional[pd.Series]:
    from src.locations.runner import _resolve_genuine_oos_retail_series

    info = _resolve_genuine_oos_retail_series(
        region_key="National",
        market_dates=market_df["date"],
        retail_series=series,
        matched_col=None,
        market_df=market_df,
    )
    assert info["training_series_is_genuine"] is True
    return info["causal_base_aligned"]


def test_runner_oos_alignment_preserves_intraday_rows_without_same_day_leakage(forced_feed):
    feed = forced_feed(_StubV2ClientWithTimestamps(HISTORY))
    market_df = _intraday_market_df()
    series = erf.get_regional_retail_history("National", market_df["date"], feed=feed)
    aligned = _runner_aligned(market_df, series)
    assert len(aligned) == len(market_df)
    assert aligned.tolist() == [PRIOR_SURVEY_PRICE, PRIOR_SURVEY_PRICE, NEW_SURVEY_PRICE, NEW_SURVEY_PRICE]

    daily_df = pd.DataFrame({"date": pd.to_datetime(["2026-09-14", "2026-09-15", "2026-09-16"])})
    daily_series = erf.get_regional_retail_history("National", daily_df["date"], feed=feed)
    assert _runner_aligned(daily_df, daily_series).tolist() == [3.20, 3.30, 3.30]
