"""
Issue #903: causal per-origin regional retail series selection.

`get_regional_retail_history()` used to pick ONE candidate series (metro -> state -> PADD ->
national) over the full requested span. A second published observation on a higher-priority
series at `t_late` then flipped the whole span to that series, retroactively rewriting historical
feature rows at `t_early < t_late`. These tests pin the per-origin contract:

- the series used for origin `t` depends strictly on observations published `<= t`;
- every per-origin regime carries its own geographic provenance;
- series handoffs are explicit, and lag/return calculations never span a handoff.

All tests are offline (no sockets) and isolated under TESTING=1.
"""

from typing import Dict, Optional

import numpy as np
import pandas as pd
import pytest

from src.eia_retail_feed import (
    SERIES_ELIGIBILITY_MIN_PUBLISHED,
    EIARetailFeed,
    get_regional_retail_history,
)
from src.feature_engineering import (
    RETAIL_CAUSAL_HANDOFF_COL,
    RETAIL_CAUSAL_OBS_DATE_COL,
    RETAIL_CAUSAL_REGIME_COL,
    RETAIL_CAUSAL_SERIES_ID_COL,
    RETAIL_CAUSAL_VALUE_COL,
    build_causal_retail_history_column,
    compute_same_series_retail_change,
)

REGION = "Chicago_IL"
METRO_SID = "GASREGWCHI"
STATE_SID = "GASREGWIL"

DATES = pd.bdate_range("2026-06-01", "2026-08-31")
# The metro series' second observation (survey 2026-07-20) is published Tuesday 2026-07-21.
T_LATE = pd.Timestamp("2026-07-21")
T_EARLY = pd.Timestamp("2026-07-10")

STATE_HIST = {
    d.strftime("%Y-%m-%d"): round(3.40 + 0.05 * np.sin(i * 0.7), 4)
    for i, d in enumerate(pd.date_range("2026-05-04", "2026-08-31", freq="W-MON"))
}
METRO_BASE_HIST = {"2026-06-15": 3.62}
METRO_LATE_HIST = {**METRO_BASE_HIST, "2026-07-20": 3.71}


def _make_feed(series: Dict[str, Dict[str, float]]) -> EIARetailFeed:
    class _OfflineFeed(EIARetailFeed):
        def fetch_series_history(self, series_id: str) -> Dict[str, float]:
            hist = series.get(series_id)
            if not hist:
                return {}
            self._series_meta_cache[series_id] = self._default_series_meta(
                series_id,
                actual_source="eia_api_v2",
                actual_series_id=series_id,
            )
            return dict(hist)

    return _OfflineFeed()


def _history(metro_hist: Optional[Dict[str, float]], dates=DATES) -> pd.Series:
    series = {STATE_SID: STATE_HIST}
    if metro_hist:
        series[METRO_SID] = metro_hist
    return get_regional_retail_history(REGION, pd.Series(dates), feed=_make_feed(series))


def _features(retail: pd.Series, dates=DATES) -> pd.DataFrame:
    market_df = pd.DataFrame({"date": dates})
    out = build_causal_retail_history_column(market_df, retail)
    out["filled_value"] = retail.to_numpy(dtype=float)
    out["change_1d"] = compute_same_series_retail_change(out, periods=1)
    out["change_5d"] = compute_same_series_retail_change(out, periods=5)
    out["return_5d"] = compute_same_series_retail_change(out, periods=5, as_return=True)
    return out


def _assert_frames_equal_on(mask_a: np.ndarray, a: pd.DataFrame, b: pd.DataFrame, n_rows: int) -> None:
    cols = [
        RETAIL_CAUSAL_VALUE_COL,
        RETAIL_CAUSAL_OBS_DATE_COL,
        RETAIL_CAUSAL_SERIES_ID_COL,
        RETAIL_CAUSAL_REGIME_COL,
        RETAIL_CAUSAL_HANDOFF_COL,
        "filled_value",
        "change_1d",
        "change_5d",
        "return_5d",
    ]
    pd.testing.assert_frame_equal(
        a.loc[mask_a[: len(a)], cols].iloc[:n_rows].reset_index(drop=True),
        b.loc[mask_a[: len(b)], cols].iloc[:n_rows].reset_index(drop=True),
    )


def test_series_selection_uses_only_publications_up_to_each_origin():
    meta = _history(METRO_LATE_HIST).attrs["retail_history_meta"]
    regimes = meta["series_regimes"]
    assert [r["series_id"] for r in regimes] == [STATE_SID, METRO_SID]
    # The metro series becomes eligible exactly when its second observation is published.
    assert regimes[1]["start_origin"] == "2026-07-21T23:59:59.999999Z"
    assert regimes[0]["end_origin"] == "2026-07-20T23:59:59.999999Z"
    assert regimes[1]["eligibility_at_start"] == SERIES_ELIGIBILITY_MIN_PUBLISHED
    assert regimes[1]["handoff_from_series_id"] == STATE_SID
    assert meta["has_series_handoff"] is True
    assert meta["series_handoffs"] == [
        {
            "origin": "2026-07-21T23:59:59.999999Z",
            "regime_index": 1,
            "from_series_id": STATE_SID,
            "to_series_id": METRO_SID,
        }
    ]
    # Top-level keys keep describing the latest origin's series (legacy single-series contract)
    assert meta["selected_series_id"] == METRO_SID
    assert set(meta["raw_observed_prices"]) == set(METRO_LATE_HIST)


def test_no_handoff_keeps_single_series_contract():
    meta = _history(METRO_BASE_HIST).attrs["retail_history_meta"]
    assert meta["selected_series_id"] == STATE_SID
    assert meta["has_series_handoff"] is False
    assert meta["series_handoffs"] == []
    assert [r["series_id"] for r in meta["series_regimes"]] == [STATE_SID]
    assert meta["series_regimes"][0]["n_origins"] == len(DATES)
    assert meta["is_proxy_or_fallback"] is False
    assert meta["retail_source"] == "eia_weekly_filled"
    assert set(meta["raw_observed_prices"]) == set(STATE_HIST)


def test_later_metro_publication_never_rewrites_earlier_rows():
    """Acceptance criterion for #903 (also covered in tests/test_truncation_invariance.py)."""
    base = _features(_history(METRO_BASE_HIST))
    late = _features(_history(METRO_LATE_HIST))
    before = (DATES < T_LATE)
    _assert_frames_equal_on(np.asarray(before), base, late, int(before.sum()))

    # From T_LATE on, the higher-priority metro series takes over with an explicit handoff
    late_idx = int(np.flatnonzero(DATES == T_LATE)[0])
    assert late[RETAIL_CAUSAL_SERIES_ID_COL].iloc[late_idx] == METRO_SID
    assert bool(late[RETAIL_CAUSAL_HANDOFF_COL].iloc[late_idx]) is True
    assert int(late[RETAIL_CAUSAL_HANDOFF_COL].sum()) == 1
    assert late[RETAIL_CAUSAL_VALUE_COL].iloc[late_idx] == pytest.approx(3.71)
    assert late[RETAIL_CAUSAL_OBS_DATE_COL].iloc[late_idx] == pd.Timestamp("2026-07-20")
    assert late["filled_value"].iloc[late_idx] == pytest.approx(3.71)
    # Deltas/returns never span the geographic handoff
    raw_delta = late[RETAIL_CAUSAL_VALUE_COL].diff()
    assert pd.notna(raw_delta.iloc[late_idx])
    assert pd.isna(late["change_1d"].iloc[late_idx])
    for k in range(5):
        assert pd.isna(late["change_5d"].iloc[late_idx + k])
        assert pd.isna(late["return_5d"].iloc[late_idx + k])
    assert pd.notna(late["change_5d"].iloc[late_idx + 5])
    assert pd.notna(late["change_1d"].iloc[late_idx - 1])


def test_truncated_origin_span_matches_full_span_rows():
    """Each origin's series and features match whether or not later origins are requested."""
    full = _features(_history(METRO_LATE_HIST))
    for cut in (T_EARLY, T_LATE, pd.Timestamp("2026-08-14")):
        trunc_dates = DATES[DATES <= cut]
        trunc = _features(_history(METRO_LATE_HIST, dates=trunc_dates), dates=trunc_dates)
        mask = np.ones(len(DATES), dtype=bool)
        _assert_frames_equal_on(mask, trunc, full, len(trunc_dates))

    early_meta = _history(METRO_LATE_HIST, dates=DATES[DATES <= T_EARLY]).attrs["retail_history_meta"]
    assert early_meta["selected_series_id"] == STATE_SID
    assert early_meta["has_series_handoff"] is False


def test_regime_provenance_flags_are_per_series():
    meta = _history(METRO_LATE_HIST).attrs["retail_history_meta"]
    obs = meta["series_observations"]
    assert set(obs) == {STATE_SID, METRO_SID}
    for sid in (STATE_SID, METRO_SID):
        assert obs[sid]["series_id"] == sid
        assert obs[sid]["actual_series_id"] == sid
        assert obs[sid]["is_proxy_or_fallback"] is False
        assert obs[sid]["is_broader_geography_fallback"] is False
    assert set(obs[STATE_SID]["raw_observed_prices"]) == set(STATE_HIST)
    assert set(obs[METRO_SID]["raw_observed_prices"]) == set(METRO_LATE_HIST)
    for regime in meta["series_regimes"]:
        assert regime["actual_series_id"] == regime["series_id"]
        assert regime["retail_source"] == "eia_weekly_filled"
        assert regime["is_proxy_or_fallback"] is False


def test_proxy_regime_fails_closed_without_borrowing_other_geography():
    market_df = pd.DataFrame({"date": pd.to_datetime(["2026-09-08", "2026-09-15", "2026-09-22"])})
    series = pd.Series([3.1, 3.2, 3.3], index=market_df.index)
    series.attrs["retail_history_meta"] = {
        "is_proxy_or_fallback": False,
        "selected_series_id": "PRIMARY",
        "raw_observed_prices": {"2026-09-07": 3.20, "2026-09-14": 3.30},
        "raw_observed_published_at": {
            "2026-09-07": "2026-09-09T14:00:00Z",
            "2026-09-14": "2026-09-15T14:00:00Z",
        },
        "series_regimes": [
            {"series_id": "PROXY", "start_origin": "2026-09-08T23:59:59.999999Z", "is_proxy_or_fallback": True},
            {"series_id": "PRIMARY", "start_origin": "2026-09-15T23:59:59.999999Z", "is_proxy_or_fallback": False},
        ],
        "series_observations": {
            "PROXY": {"is_proxy_or_fallback": True, "raw_observed_prices": {"2026-09-07": 9.99}},
            "PRIMARY": {
                "is_proxy_or_fallback": False,
                "raw_observed_prices": {"2026-09-07": 3.20, "2026-09-14": 3.30},
                "raw_observed_published_at": {
                    "2026-09-07": "2026-09-09T14:00:00Z",
                    "2026-09-14": "2026-09-15T14:00:00Z",
                },
            },
        },
    }
    out = build_causal_retail_history_column(market_df, series)
    assert pd.isna(out[RETAIL_CAUSAL_VALUE_COL].iloc[0])
    assert out[RETAIL_CAUSAL_SERIES_ID_COL].tolist() == ["PROXY", "PRIMARY", "PRIMARY"]
    assert out[RETAIL_CAUSAL_VALUE_COL].iloc[1:].tolist() == [3.30, 3.30]
    assert out[RETAIL_CAUSAL_HANDOFF_COL].tolist() == [False, True, False]

    # Origins before the first regime are unassigned and stay missing
    early_df = pd.DataFrame({"date": pd.to_datetime(["2026-09-01", "2026-09-16"])})
    early = build_causal_retail_history_column(early_df, series)
    assert early[RETAIL_CAUSAL_REGIME_COL].tolist() == [-1, 1]
    assert pd.isna(early[RETAIL_CAUSAL_VALUE_COL].iloc[0])
    assert early[RETAIL_CAUSAL_HANDOFF_COL].tolist() == [False, False]

    # Malformed regime metadata fails closed
    bad = series.copy()
    bad.attrs["retail_history_meta"] = {
        **series.attrs["retail_history_meta"],
        "series_regimes": [{"series_id": "PRIMARY", "start_origin": "garbage"}],
    }
    bad_out = build_causal_retail_history_column(market_df, bad)
    assert bad_out[RETAIL_CAUSAL_VALUE_COL].isna().all()
    assert (bad_out[RETAIL_CAUSAL_REGIME_COL] == -1).all()


def test_legacy_single_series_provenance_gets_regime_columns():
    market_df = pd.DataFrame({"date": pd.to_datetime(["2026-09-14", "2026-09-15", "2026-09-16"])})
    series = pd.Series([3.2, 3.3, 3.3], index=market_df.index)
    series.attrs["retail_history_meta"] = {
        "is_proxy_or_fallback": False,
        "selected_series_id": "GASREGW",
        "raw_observed_prices": {"2026-09-07": 3.20, "2026-09-14": 3.30},
        "raw_observed_published_at": {
            "2026-09-07": "2026-09-09T14:00:00Z",
            "2026-09-14": "2026-09-15T14:00:00Z",
        },
    }
    out = build_causal_retail_history_column(market_df, series)
    assert out[RETAIL_CAUSAL_VALUE_COL].tolist() == [3.20, 3.30, 3.30]
    assert out[RETAIL_CAUSAL_SERIES_ID_COL].tolist() == ["GASREGW"] * 3
    assert out[RETAIL_CAUSAL_REGIME_COL].tolist() == [0, 0, 0]
    assert not out[RETAIL_CAUSAL_HANDOFF_COL].any()
    assert compute_same_series_retail_change(out).iloc[1] == pytest.approx(0.10)

    missing = build_causal_retail_history_column(market_df, pd.Series([3.3] * 3, index=market_df.index))
    assert (missing[RETAIL_CAUSAL_REGIME_COL] == -1).all()
    assert missing[RETAIL_CAUSAL_SERIES_ID_COL].isna().all()
