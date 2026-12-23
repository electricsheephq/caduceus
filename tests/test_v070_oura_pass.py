"""Offline pass, copy and account tests. The base lacks these mechanisms (4.7)."""
import io
import json
import logging
import os
from contextlib import closing
from datetime import date
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from caduceus.core import jobs
from caduceus.core.db import open_samples
from caduceus.health import oura_auth, oura_ext as ext

MARCH = date(2026, 3, 1)


def _personal(ident="person-a"):
    return {"id": ident, "email": "synthetic@example.invalid"}


def _reading(day, value, collection="heartrate"):
    return {"timestamp": f"{day}T12:00:00Z", ext.SERIES[collection][1]: value}


class Provider:
    def __init__(self):
        self.requests = []
        self.personal = _personal()
        self.routes = {}

    def __call__(self, request, *, timeout):
        parts = urlsplit(request.full_url)
        name, query = parts.path.rsplit("/", 1)[-1], parse_qs(parts.query)
        self.requests.append((name, query))
        reply = self.personal if name == "personal_info" else self.routes.get(name, [])
        if callable(reply):
            reply = reply(query)
        if isinstance(reply, int):
            raise HTTPError(request.full_url, reply, "synthetic response", {}, None)
        page = {"data": reply} if isinstance(reply, list) else reply
        return io.BytesIO(json.dumps(page).encode())

    def windows(self, name):
        return [tuple(values[0] for key, values in query.items() if key != "next_token")
                for collection, query in self.requests if collection == name]


@pytest.fixture
def provider(monkeypatch):
    service = Provider()
    monkeypatch.setattr(oura_auth, "load_token", lambda **_: {
        "access_token": "fixture", "expires_at": 4_000_000_000, "scope": "daily heartrate"
    })
    monkeypatch.setitem(ext.oura.OuraClient.__init__.__kwdefaults__, "sleep", lambda _seconds: None)  # retries wait between attempts
    return service


def _pass(samples, provider, today=MARCH, backfill=1, scopes=("heartrate",)):
    return ext.run_pass(ext.samples_path(), scopes, backfill, today, opener=provider)


def _series(samples):
    return [tuple(row) for row in samples.execute(
        "SELECT value,account_id,seq FROM oura_ext_series ORDER BY ts_us,seq")]


def test_verified_conflict_preserves_both_and_retries_only_held(samples, provider, caplog):
    provider.personal = 401
    provider.routes["heartrate"] = [_reading(MARCH, 60)]
    _pass(samples, provider)
    assert _series(samples)[0][:2] == (60, None)
    provider.personal = _personal()
    caplog.set_level(logging.INFO, logger=ext.__name__)
    for index, day in enumerate(date(2026, 3, n) for n in (20, 23, 25)):
        provider.requests.clear()

        def records(query):
            first, last = (date.fromisoformat(query[key][0]) for key in ("start_datetime", "end_datetime"))
            return [record for label, record in ((MARCH, _reading(MARCH, 75)), (day, _reading(day, 65)))
                    if first <= label < last]

        provider.routes["heartrate"] = records
        # First reproduce the old-day conflict in a window with no recent data.
        if index == 0:
            initial = _pass(samples, provider, MARCH)
            assert initial["kept_conflicts"] == initial["conflict_deferred"] == 1
            _pass(samples, provider, day - ext.DAY)
            provider.requests.clear()
        later = _pass(samples, provider, day)
        assert later["kept_conflicts"] == 0
        assert later["conflict_deferred"] == 1
        assert later["first_unfinished"]["heartrate"] <= str(MARCH)
        windows = provider.windows("heartrate")
        assert windows[0][0] >= str(day - 7 * ext.DAY)
        assert windows[-1][0] < str(MARCH)
        assert _series(samples)[-1][:2] == (65, "person-a")
    assert _series(samples)[0][:2] == (60, None)
    assert json.loads(samples.execute("SELECT record_json FROM oura_ext_conflict").fetchone()[0])["value"] == 75
    assert "conflict_deferred=1" in caplog.text

    provider.routes["heartrate"] = lambda query: (
        [_reading(MARCH, 60)] if query["start_datetime"][0] < str(MARCH) else [])
    latest = _pass(samples, provider, date(2026, 3, 26))
    assert latest["conflict_deferred"] == 0
    assert _series(samples)[0][:2] == (60, "person-a")
    assert samples.execute("SELECT count(*) FROM oura_ext_conflict").fetchone()[0] == 0
    assert ext._held(samples, "heartrate") == []


@pytest.mark.parametrize("collection,scope", [("heartrate", "heartrate"), ("ring_battery_level", "ring_configuration")])
def test_skipped_row_holds_window_without_losing_correction(samples, provider, collection, scope):
    provider.routes[collection] = [_reading(MARCH, 60, collection)]
    _pass(samples, provider, scopes=(scope,))
    provider.routes[collection] = [_reading(MARCH, 55, collection), {}]
    result = _pass(samples, provider, scopes=(scope,))
    assert result["skipped"] == 1
    assert _series(samples)[0][:2] == (55, "person-a")
    first = result["first_unfinished"][collection]
    assert first <= str(MARCH) and ext._held(samples, collection)
    provider.routes[collection] = []
    result = _pass(samples, provider, scopes=(scope,))
    assert not ext._held(samples, collection)
    assert _series(samples)[0][:2] == (55, "person-a")
    assert result["first_unfinished"][collection] > first


def test_normal_span_precedes_capped_held_replay(samples, provider):
    held = [[str(MARCH + n * ext.DAY)] * 2 for n in range(20)]
    ext._set(samples, "held:heartrate", json.dumps(held))
    today = date(2026, 4, 10)
    _pass(samples, provider, today)
    windows = provider.windows("heartrate")
    assert len(windows) == 17
    assert windows[0][1] == str(today + 2 * ext.DAY)
    assert [first for first, _ in windows[1:]] == [str(date.fromisoformat(a) - ext.DAY) for a, _ in held[:16]]
    assert ext._held(samples, "heartrate") == held[16:]


def test_persistent_holds_rotate_without_starving_recent_span(samples, provider, fake_ctx):
    from caduceus import ops

    held = [[str(MARCH + n * ext.DAY)] * 2 for n in range(20)]
    ext._set(samples, "held:heartrate", json.dumps(held))
    today = date(2026, 4, 10)
    provider.routes["heartrate"] = lambda query: (
        [{}] if query["start_datetime"][0] < "2026-03-30" else [_reading(today, 60)])
    observed = set()
    for pass_number in (1, 2):
        provider.requests.clear()
        _pass(samples, provider, today)
        newest, *retried = provider.windows("heartrate")
        assert newest[1] == str(today + 2 * ext.DAY)
        assert len(retried) == 16
        observed.update(first for first, _ in retried)
        assert ext._state(samples, "held_cursor:heartrate") == str(16 * pass_number)
        assert ops.capture_tool(fake_ctx, {"op": "settings"})["health_sources"]["oura"][
            "extension"]["held_counts"]["heartrate"] == 20
    assert observed == {str(date.fromisoformat(day) - ext.DAY) for day, _ in held}
    assert _series(samples)[0][0] == 60


def test_padding_conflict_keeps_its_day_retryable(samples, provider):
    observed = date(2026, 3, 4)
    provider.personal = 401
    provider.routes["heartrate"] = [_reading(observed, 60)]
    _pass(samples, provider, observed)
    provider.personal = _personal()

    def reply(query):
        first, last = (values[0] for values in query.values())
        return [_reading(observed, 75)] if first <= str(observed) < last else []

    provider.routes["heartrate"] = reply
    initial = _pass(samples, provider, date(2026, 3, 11))
    assert initial["conflict_deferred"] == 1
    assert ext._held(samples, "heartrate") == [["2026-03-04", "2026-03-11"]]
    assert initial["first_unfinished"]["heartrate"] == "2026-03-04"
    provider.requests.clear()
    later = _pass(samples, provider, date(2026, 3, 12))
    assert later["conflict_deferred"] == 1 and later["kept_conflicts"] == 0
    assert provider.windows("heartrate")[0][0] == "2026-03-05"
    assert provider.windows("heartrate")[1][0] == "2026-03-03"


def test_unverified_conflict_counts_once_but_defers_every_pass(samples, provider, monkeypatch):
    provider.routes["heartrate"] = [_reading(MARCH, 60)]
    _pass(samples, provider)
    main = _series(samples)[0]
    provider.personal = 401
    provider.routes["heartrate"] = [_reading(MARCH, 75), _reading(MARCH + ext.DAY, 70)]
    if os.environ.get("CADUCEUS_V070_MUTATION") == "accounts":
        store = ext._store

        def trust_unknown(db, kind, key, values, raw, observed, old_owner):
            return store(db, kind, key, values, raw, observed or ext._state(db, "account_id"), old_owner)

        monkeypatch.setattr(ext, "_store", trust_unknown)
    for count in (1, 0, 0):
        result = _pass(samples, provider, MARCH + ext.DAY)
        assert result["unverified_deferred"] == 1
        assert result["kept_conflicts"] == count
        assert _series(samples)[0] == main
        assert _series(samples)[1][:2] == (70, None)
    provider.personal = _personal()
    assert _pass(samples, provider, MARCH + ext.DAY)["unverified_deferred"] == 0
    assert _series(samples)[0][:2] == (75, "person-a")


def test_transport_rewinds_and_keeps_range_across_nine_failures(samples, provider):
    today = date(2026, 3, 10)
    _pass(samples, provider, today)
    provider.routes["heartrate"] = 503
    for delta in range(1, 10):
        result = _pass(samples, provider, today + delta * ext.DAY)
        assert result["first_unfinished"]["heartrate"] == "2026-03-05"
    provider.requests.clear()
    provider.routes["heartrate"] = [_reading(date(2026, 3, 5), 60)]
    _pass(samples, provider, today + 10 * ext.DAY)
    assert provider.windows("heartrate")[0][0] == "2026-03-02"  # frontier, one padding day and two for late uploads
    assert len(_series(samples)) == 1


def test_repeated_cursor_does_not_publish_partial_page(samples, provider):
    provider.routes["heartrate"] = {"data": [_reading(MARCH, 60)], "next_token": "repeat"}
    result = _pass(samples, provider)
    assert len(provider.windows("heartrate")) == 2
    assert result["collections"]["heartrate"] == "failed"
    assert not _series(samples)


def test_same_instant_different_keys_and_fold_last(samples, provider, monkeypatch):
    mutation = os.environ.get("CADUCEUS_V070_MUTATION")
    if mutation == "fold":
        fold = ext._fold

        class NoFold(list):
            def items(self):
                return iter(self)

        def unfold(collection, docs, today, check_time):
            all_rows, skipped = NoFold(), []
            for doc in docs:
                one, bad = fold(collection, [doc], today, check_time)
                all_rows.extend(one.items())
                skipped.extend(bad)
            return all_rows, skipped

        monkeypatch.setattr(ext, "_fold", unfold)
    if mutation == "unchanged_seq":
        store = ext._store

        def advance_unchanged(db, kind, key, values, raw, observed, old_owner):
            prior = ext._state(db, "seq")
            result = store(db, kind, key, values, raw, observed, old_owner)
            if kind == "series" and prior == ext._state(db, "seq"):
                db.execute("UPDATE oura_ext_series SET seq=? WHERE dedupe_key=?",
                           (ext._next_seq(db), key["dedupe_key"]))
            return result

        monkeypatch.setattr(ext, "_store", advance_unchanged)
    timestamp = _reading(MARCH, 50)
    provider.routes["heartrate"] = [timestamp, {**timestamp, "bpm": 60},
                                    {**timestamp, "timestamp": timestamp["timestamp"].replace("Z", "+00:00")}]
    _pass(samples, provider)
    first = _series(samples)
    _pass(samples, provider)
    assert first == _series(samples)
    assert [row[0] for row in first] == [60, 50]


def test_verified_mismatch_holds_and_near_expiry_makes_no_request(samples, provider, monkeypatch):
    provider.routes["heartrate"] = [_reading(MARCH, 60)]
    _pass(samples, provider)
    rows = _series(samples)
    owner = ext._state(samples, "account_id")
    provider.personal = _personal("person-b")
    provider.routes["heartrate"] = [_reading(MARCH, 75)]
    assert _pass(samples, provider)["status"] == "held"
    assert _series(samples) == rows
    assert ext._state(samples, "account_id") == owner
    provider.requests.clear()
    monkeypatch.setattr(oura_auth, "load_token", lambda **_: {
        "access_token": "fixture", "expires_at": ext.time.time() + 200
    })
    assert _pass(samples, provider)["status"] == "deferred"
    assert provider.requests == []


def test_deadline_and_cancelled_job(samples, provider, monkeypatch):
    clock = [0]
    monkeypatch.setattr(ext.time, "monotonic", lambda: clock[0])

    def slow_reply(_query):
        clock[0] = ext.RUN_SECONDS
        return _personal()

    provider.personal = slow_reply
    result = _pass(samples, provider)
    assert result["status"] == "failed"
    assert "time limit" in result["warnings"][0]
    assert not _series(samples)
    monkeypatch.setattr(jobs, "submit", lambda *a, **k: pytest.fail("cancel started an extension"))
    ext.start_extension("cancelled", (), 1, MARCH)


def _legacy_sample(samples, key, time, value):
    samples.execute(
        "INSERT INTO sample(source_id,type,source_name,unit,start_utc,end_utc,tz_offset_min,local_day,"
        "value,value_text,dedupe_key,provider) VALUES (1,'oura:heart_rate','Oura','bpm',?,?,0,'2026-03-01',?,?,?,'oura')",
        (time, time, value, "awake", key),
    )


def test_v060_copy_keeps_source_keys_and_second_open_does_not_write(samples):
    samples.execute("DELETE FROM oura_ext_state WHERE key='migration:v060_copy'")
    _legacy_sample(samples, "legacy-1", "2026-03-01T12:00:00Z", 50)
    _legacy_sample(samples, "legacy-2", "2026-03-01T12:00:00.000000Z", 60)
    _legacy_sample(samples, "legacy-3", "2026-03-01T12:00:00.500000Z", 70)
    ext.copy_v060(samples)
    query = "SELECT dedupe_key,ts_us,value,value_text FROM oura_ext_series ORDER BY dedupe_key"
    expected = [("legacy-1", 1_772_366_400_000_000, 50, "awake"),
                ("legacy-2", 1_772_366_400_000_000, 60, "awake"),
                ("legacy-3", 1_772_366_400_500_000, 70, "awake")]
    assert [tuple(row) for row in samples.execute(query)] == expected
    assert ext._state(samples, "migration:v060_copy") == "1"
    with closing(open_samples()) as reopened:
        assert reopened.total_changes == 0
        assert [tuple(row) for row in reopened.execute(query)] == expected


def test_v060_copy_verification_failure_returns_open_connection(samples, monkeypatch):
    samples.execute("DELETE FROM oura_ext_state WHERE key='migration:v060_copy'")
    _legacy_sample(samples, "legacy", "2026-03-01T12:00:00Z", 50)

    def inconsistent(*_args):
        raise ValueError("synthetic set mismatch")

    monkeypatch.setattr(ext, "_verify_copy", inconsistent)
    other = open_samples()
    try:
        assert not _series(other)
        assert ext._state(other, "migration:v060_copy") is None
        assert ext._state(other, "migration:v060_error") == "1"
    finally:
        other.close()
