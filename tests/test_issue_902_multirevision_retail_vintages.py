"""
Issue #902: multi-revision bitemporal EIA retail vintage history keyed by
(series_id, obs_date, published_at).

A survey date `d` first published at `t1` with `v1` and revised at `t2 > t1` with `v2` must:
- resolve to `v1` (published `t1`) for every `t1 <= as_of < t2` (never `v2`, never dropped),
- resolve to `v2` (published `t2`) for every `as_of >= t2`,
- be absent for `as_of < t1`,
across the VintageStore, every EIARetailFeed persistence path, and the lookup-cache round trip.
"""

import json
import os
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from src.db.client import DatabaseClient
from src.eia_retail_feed import (
    RETAIL_REVISIONS_CACHE_PREFIX,
    EIARetailFeed,
    get_observed_regional_retail_observations_with_metadata,
    normalize_retail_revisions,
    resolve_retail_revision_as_of,
)
from src.vintage_store import VintageStore

D = "2026-03-02"  # Monday survey date (scheduled release Tue 2026-03-03 10:00 EST = 15:00Z)
T1 = "2026-03-03T15:00:00Z"
T2 = "2026-03-05T18:30:00Z"
V1 = 3.111
V2 = 3.222


@pytest.fixture
def isolated_store(tmp_path):
    db = DatabaseClient(sqlite_path=str(tmp_path / "isolated_vintages.db"))
    return db, VintageStore(db=db)


def _offline_env():
    return patch.dict(os.environ, {"TESTING": "1", "TEST_EIA_FORCE": "1", "EIA_API_KEY": ""})


# --------------------------------------------------------------------------------------------
# VintageStore cube
# --------------------------------------------------------------------------------------------


def test_record_revision_never_overwrites_and_replays_are_idempotent(isolated_store):
    _, store = isolated_store
    store.record_revision("eia_retail", "GASREGWOH", D, {"price": V1}, published_at=T1, fetched_at=T1)
    # Replaying the same value must not rewrite the row nor bump fetched_at.
    store.record_revision("eia_retail", "GASREGWOH", D, {"price": V1}, published_at=T1, fetched_at="2026-04-01T00:00:00Z")
    revs = store.get_revisions("eia_retail", "GASREGWOH", D)
    assert len(revs) == 1
    assert revs[0]["fetched_at"] == T1

    # Upstream re-serves a revised value under the ORIGINAL scheduled stamp, detected at T2.
    store.record_revision("eia_retail", "GASREGWOH", D, {"price": V2}, published_at=T1, fetched_at=T2)
    revs = store.get_revisions("eia_retail", "GASREGWOH", D)
    assert [r["values"]["price"] for r in revs] == [V1, V2]
    assert revs[0]["published_at"] == T1  # original publication preserved
    assert pd.Timestamp(revs[1]["published_at"]) == pd.Timestamp(T2)  # stamped at detection

    # Replaying the revised value is idempotent.
    store.record_revision("eia_retail", "GASREGWOH", D, {"price": V2}, published_at=T1, fetched_at="2026-03-09T00:00:00Z")
    assert len(store.get_revisions("eia_retail", "GASREGWOH", D)) == 2

    # A reversion to V1 is a new revision, not a no-op against the original row.
    store.record_revision("eia_retail", "GASREGWOH", D, {"price": V1}, published_at=T1, fetched_at="2026-03-10T12:00:00Z")
    assert [r["values"]["price"] for r in store.get_revisions("eia_retail", "GASREGWOH", D)] == [V1, V2, V1]


def test_query_series_as_of_resolves_latest_revision_published_by_as_of(isolated_store):
    _, store = isolated_store
    store.record_revision("eia_retail", "GASREGWOH", D, {"price": V1}, published_at=T1, fetched_at=T1)
    store.record_revision("eia_retail", "GASREGWOH", D, {"price": V2}, published_at=T1, fetched_at=T2)

    assert store.query_series_as_of("eia_retail", "GASREGWOH", "2026-03-03T14:59:59Z") == {}
    early = store.query_series_as_of("eia_retail", "GASREGWOH", "2026-03-05T18:29:59Z")
    assert early[D]["value"] == V1
    assert early[D]["published_at"] == T1
    late = store.query_series_as_of("eia_retail", "GASREGWOH", T2)
    assert late[D]["value"] == V2
    assert pd.Timestamp(late[D]["published_at"]) == pd.Timestamp(T2)


# --------------------------------------------------------------------------------------------
# Pure resolver
# --------------------------------------------------------------------------------------------


def test_resolver_returns_v1_before_t2_v2_after_and_absent_before_t1():
    revs = normalize_retail_revisions({D: [[T2, V2], [T1, V1]]})  # unordered input
    assert revs[D] == [(T1, V1), (T2, V2)]
    assert resolve_retail_revision_as_of(D, revs[D], pd.Timestamp("2026-03-03 14:59:59")) is None
    val, ts, pub = resolve_retail_revision_as_of(D, revs[D], pd.Timestamp("2026-03-05 18:29:59"))
    assert (val, ts, pub) == (V1, pd.Timestamp("2026-03-03 15:00:00"), T1)
    val, ts, pub = resolve_retail_revision_as_of(D, revs[D], pd.Timestamp("2026-03-05 18:30:00"))
    assert (val, ts, pub) == (V2, pd.Timestamp("2026-03-05 18:30:00"), T2)
    # A malformed revision stamp fails closed for the whole observation.
    assert resolve_retail_revision_as_of(D, [(T1, V1), ("not-a-ts", V2)], pd.Timestamp("2026-04-01")) is None


# --------------------------------------------------------------------------------------------
# EIARetailFeed persistence paths
# --------------------------------------------------------------------------------------------


def _assert_feed_pit(feed: EIARetailFeed, sid: str) -> None:
    before, _ = feed.fetch_series_history_as_of(sid, "2026-03-03T14:00:00Z")
    assert D not in before
    early, early_pub = feed.fetch_series_history_as_of(sid, "2026-03-05T18:29:00Z")
    assert early[D] == pytest.approx(V1)
    assert pd.Timestamp(early_pub[D]) == pd.Timestamp(T1)
    late, late_pub = feed.fetch_series_history_as_of(sid, "2026-03-05T18:30:00Z")
    assert late[D] == pytest.approx(V2)
    assert pd.Timestamp(late_pub[D]) == pd.Timestamp(T2)


def test_vintage_store_path_preserves_every_revision(isolated_store):
    db, store = isolated_store
    store.record_revision("eia_retail", "GASREGWOH", "2026-02-23", {"price": 3.05}, published_at="2026-02-24T15:00:00Z", fetched_at="2026-02-24T15:00:00Z")
    store.record_revision("eia_retail", "GASREGWOH", D, {"price": V1}, published_at=T1, fetched_at=T1)
    store.record_revision("eia_retail", "GASREGWOH", D, {"price": V2}, published_at=T1, fetched_at=T2)

    feed = EIARetailFeed()
    with _offline_env(), \
         patch("src.lookup_cache.global_cache.get", return_value=None), \
         patch("src.lookup_cache.global_cache.set"), \
         patch("src.eia_api_client.get_eia_client", side_effect=RuntimeError("offline")), \
         patch("urllib.request.urlopen", side_effect=OSError("offline")), \
         patch("src.db.client.get_db", return_value=db), \
         patch.object(feed, "load_eia_retail_vintages", return_value=[]):
        hist, meta = feed.fetch_series_history_with_metadata("GASREGWOH")
        _assert_feed_pit(feed, "GASREGWOH")

    # Legacy flat view stays leak-free: latest value with the latest revision's stamp.
    assert meta["actual_source"] == "vintage_store"
    assert hist[D] == pytest.approx(V2)
    assert pd.Timestamp(meta["obs_availability_dates"][D]) == pd.Timestamp(T2)
    assert hist["2026-02-23"] == pytest.approx(3.05)


def test_vintages_json_history_path_preserves_every_revision():
    json_vintages = [
        {"series_id": "GASREGWOH", "as_of": T2, "history": {D: V2}},  # file order must not matter
        {"series_id": "GASREGWOH", "as_of": T1, "history": {"2026-02-23": 3.05, D: V1}},
    ]
    feed = EIARetailFeed()
    with _offline_env(), \
         patch("src.lookup_cache.global_cache.get", return_value=None), \
         patch("src.lookup_cache.global_cache.set"), \
         patch("src.eia_api_client.get_eia_client", side_effect=RuntimeError("offline")), \
         patch("urllib.request.urlopen", side_effect=OSError("offline")), \
         patch("src.db.client.get_db", side_effect=RuntimeError("no db")), \
         patch.object(feed, "load_eia_retail_vintages", return_value=json_vintages):
        hist, meta = feed.fetch_series_history_with_metadata("GASREGWOH")
        _assert_feed_pit(feed, "GASREGWOH")
    assert meta["actual_source"] == "vintages_json_history"
    assert hist[D] == pytest.approx(V2)


def test_eia_v2_revision_detected_on_refetch_is_appended_not_backdated(isolated_store, monkeypatch):
    """
    EIA API v2 only serves the latest value under the original scheduled release stamp. A refetch
    that sees a revised value must persist it as a new revision at detection time, and the feed must
    keep serving v1 to origins before detection.
    """
    from src.eia_api_client import EIAClientV2

    db, store = isolated_store
    client = EIAClientV2(api_key="DUMMY_TEST_EIA_KEY")
    client.vintage_store = store
    client.session = MagicMock()

    def _resp(val):
        r = MagicMock()
        r.status_code = 200
        r.json.return_value = {"response": {"data": [
            {"period": "2026-02-23", "value": "3.05"},
            {"period": D, "value": str(val)},
        ]}}
        return r

    sched = client._retail_publication_timestamp(D)
    assert sched == T1
    client.session.get.return_value = _resp(V1)
    with patch.dict(os.environ, {"TESTING": "1"}):
        client.fetch_retail_gasoline_series_with_metadata("EMM_EPMR_PTE_SOH_DPG")
        client.session.get.return_value = _resp(V2)
        client.fetch_retail_gasoline_series_with_metadata("EMM_EPMR_PTE_SOH_DPG")
        client.fetch_retail_gasoline_series_with_metadata("EMM_EPMR_PTE_SOH_DPG")  # idempotent replay

    revs = store.get_revisions("eia_retail", "EMM_EPMR_PTE_SOH_DPG", D)
    assert [r["values"]["price"] for r in revs] == [V1, V2]
    assert revs[0]["published_at"] == T1
    detected = pd.Timestamp(revs[1]["published_at"])
    assert detected > pd.Timestamp(T1)

    # Feed v2 path merges the persisted revision history with the latest API snapshot.
    monkeypatch.setattr("src.eia_api_client.get_eia_client", lambda: client)
    feed = EIARetailFeed()
    with _offline_env(), \
         patch("src.lookup_cache.global_cache.get", return_value=None), \
         patch("src.lookup_cache.global_cache.set"), \
         patch("src.db.client.get_db", return_value=db):
        hist, meta = feed.fetch_series_history_with_metadata("GASREGWOH")
        assert meta["actual_source"] == "eia_api_v2"
        assert hist[D] == pytest.approx(V2)
        before_detect, pub = feed.fetch_series_history_as_of(
            "GASREGWOH", (detected - pd.Timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        )
        assert before_detect[D] == pytest.approx(V1)
        assert pd.Timestamp(pub[D]) == pd.Timestamp(T1)
        after_detect, pub = feed.fetch_series_history_as_of("GASREGWOH", None)
        assert after_detect[D] == pytest.approx(V2)
        assert pd.Timestamp(pub[D]) == detected


def test_lookup_cache_round_trip_preserves_revisions(isolated_store):
    db, store = isolated_store
    store.record_revision("eia_retail", "GASREGWOH", "2026-02-23", {"price": 3.05}, published_at="2026-02-24T15:00:00Z", fetched_at="2026-02-24T15:00:00Z")
    store.record_revision("eia_retail", "GASREGWOH", D, {"price": V1}, published_at=T1, fetched_at=T1)
    store.record_revision("eia_retail", "GASREGWOH", D, {"price": V2}, published_at=T1, fetched_at=T2)

    fake_cache = {}

    def _get(key, *args, **kwargs):
        raw = fake_cache.get(key)
        return json.loads(raw) if raw is not None else None

    def _set(key, value, *args, **kwargs):
        fake_cache[key] = json.dumps(value)

    common = (
        patch("src.lookup_cache.global_cache.get", side_effect=_get),
        patch("src.lookup_cache.global_cache.set", side_effect=_set),
        patch("src.eia_api_client.get_eia_client", side_effect=RuntimeError("offline")),
        patch("urllib.request.urlopen", side_effect=OSError("offline")),
    )
    feed = EIARetailFeed()
    with _offline_env(), common[0], common[1], common[2], common[3], \
         patch("src.db.client.get_db", return_value=db), \
         patch.object(feed, "load_eia_retail_vintages", return_value=[]):
        feed.fetch_series_history("GASREGWOH")
    assert f"{RETAIL_REVISIONS_CACHE_PREFIX}GASREGWOH" in fake_cache

    # Cold process: DB unavailable, served purely from the lookup cache.
    cold = EIARetailFeed()
    with _offline_env(), common[0], common[1], common[2], common[3], \
         patch("src.db.client.get_db", side_effect=RuntimeError("no db")), \
         patch.object(cold, "load_eia_retail_vintages", return_value=[]):
        _assert_feed_pit(cold, "GASREGWOH")
        assert cold.get_series_metadata("GASREGWOH")["actual_source"] == "vintage_store"

    # A stale revision entry that disagrees with the flat cache is ignored (flat, leak-free view).
    fake_cache[f"{RETAIL_REVISIONS_CACHE_PREFIX}GASREGWOH"] = json.dumps({D: [[T1, V1], [T2, 3.999]]})
    stale = EIARetailFeed()
    with _offline_env(), common[0], common[1], common[2], common[3], \
         patch("src.db.client.get_db", side_effect=RuntimeError("no db")):
        early, _ = stale.fetch_series_history_as_of("GASREGWOH", "2026-03-05T18:29:00Z")
        late, _ = stale.fetch_series_history_as_of("GASREGWOH", "2026-03-05T18:30:00Z")
    assert D not in early  # never leaks V2, never invents a value
    assert late[D] == pytest.approx(V2)


def test_observed_regional_observations_resolve_revision_at_cutoff(isolated_store):
    db, store = isolated_store
    store.record_revision("eia_retail", "GASREGWOH", "2026-02-23", {"price": 3.05}, published_at="2026-02-24T15:00:00Z", fetched_at="2026-02-24T15:00:00Z")
    store.record_revision("eia_retail", "GASREGWOH", D, {"price": V1}, published_at=T1, fetched_at=T1)
    store.record_revision("eia_retail", "GASREGWOH", D, {"price": V2}, published_at=T1, fetched_at=T2)
    feed = EIARetailFeed()
    dates = pd.bdate_range("2026-02-23", "2026-03-06")
    with _offline_env(), \
         patch("src.lookup_cache.global_cache.get", return_value=None), \
         patch("src.lookup_cache.global_cache.set"), \
         patch("src.eia_api_client.get_eia_client", side_effect=RuntimeError("offline")), \
         patch("urllib.request.urlopen", side_effect=OSError("offline")), \
         patch("src.db.client.get_db", return_value=db), \
         patch.object(feed, "load_eia_retail_vintages", return_value=[]):
        early, early_pub, src = get_observed_regional_retail_observations_with_metadata(
            "Cincinnati_OH", dates, feed=feed, include_cached_aaa=False, as_of_cutoff="2026-03-04"
        )
        late, late_pub, _ = get_observed_regional_retail_observations_with_metadata(
            "Cincinnati_OH", dates, feed=feed, include_cached_aaa=False, as_of_cutoff="2026-03-06"
        )
        ground_truth = feed.get_retail_price_with_metadata_for_date("Cincinnati_OH", D)
    assert src == "eia_weekly_observed:GASREGWOH"
    assert early[D] == pytest.approx(V1)
    assert pd.Timestamp(early_pub[D]) == pd.Timestamp(T1)
    assert late[D] == pytest.approx(V2)
    assert pd.Timestamp(late_pub[D]) == pd.Timestamp(T2)
    # Settlement as of now uses the latest published revision.
    assert ground_truth == (pytest.approx(V2), "2026-03-05T18:30:00Z")
