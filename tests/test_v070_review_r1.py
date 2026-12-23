"""Reproductions for the first 0.7.0 review, using synthetic data only."""
from contextlib import closing
from datetime import date
from http.client import IncompleteRead
from pathlib import Path
import sqlite3

import pytest

from caduceus import ops
from caduceus.core import jobs
from caduceus.core.db import open_samples
from caduceus.health import oura, oura_ext as ext, oura_views, trends
from test_v070_oura_metrics import _document, _extra
from test_v070_oura_pass import _legacy_sample, _pass, _personal, _reading, provider

FIRST = date(2026, 3, 5)
TODAY = date(2026, 3, 11)
DAY = ext.DAY


def _records(ctx, collection, **args):
    return ops.trend_tool(ctx, {"op": "oura", "collection": collection, **args})["records"]


def _state(db):
    return [tuple(row) for row in db.execute("SELECT * FROM oura_ext_state ORDER BY key")]


@pytest.mark.parametrize("unreadable", [False, True])
def test_extension_waits_for_copy_marker(samples, fake_ctx, provider, monkeypatch, unreadable):
    samples.execute("DELETE FROM oura_ext_state WHERE key='migration:v060_copy'")
    before = _state(samples)

    def unreadable_snapshot(*_args):
        raise sqlite3.DatabaseError("synthetic busy before reading the copy result")

    with monkeypatch.context() as patch:
        if unreadable:
            patch.setattr(ext, "read_samples", unreadable_snapshot)
        result = _pass(samples, provider, TODAY)
    assert provider.requests == []
    assert [row for row in _state(samples) if row[0] != "last_pass"] == before
    assert result["status"] == "deferred"
    assert ops.capture_tool(fake_ctx, {"op": "settings"})["health_sources"]["oura"]["extension"]["last_pass"] == result
    assert "Oura extension: deferred;" in ops.command(fake_ctx, "oura status")


def test_failed_copy_reopens_and_verifies_overlapping_keys(samples, fake_ctx, monkeypatch):
    samples.execute("DELETE FROM oura_ext_state WHERE key='migration:v060_copy'")
    for name in ("overlap", "legacy-only"):
        _document(samples, "session", name, FIRST, mood="synthetic")
        _legacy_sample(samples, name, f"{FIRST}T12:00:00Z", 50)
    _extra(samples, "session", "overlap", FIRST, 10, mood="synthetic")
    samples.execute("INSERT INTO oura_ext_series VALUES "
                    "('overlap','heartrate',?,50,'awake',11,NULL,NULL,NULL,11)",
                    (ext.timestamp_us(oura._localized(_reading(FIRST, 50), ("timestamp",))),))
    existing = samples.execute("SELECT seq FROM oura_ext_document").fetchone()[0]
    verify = ext._verify_copy

    def busy(*_args):
        raise sqlite3.OperationalError("synthetic busy before commit")

    with monkeypatch.context() as patch:
        patch.setattr(ext, "_verify_copy", busy)
        with closing(open_samples()):
            pass
    assert ext._state(samples, "migration:v060_copy") is None
    assert ext._state(samples, "migration:v060_error") is None
    monkeypatch.setattr(ext, "_verify_copy", verify)
    with closing(open_samples()) as reopened:
        assert ext._state(reopened, "migration:v060_copy") == "1"
        assert reopened.execute(
            "SELECT seq FROM oura_ext_document WHERE document_id='overlap'").fetchone()[0] == existing
    assert {row["id"] for row in _records(fake_ctx, "session")} == {"overlap", "legacy-only"}
    assert len(_records(fake_ctx, "heartrate")) == 2


def test_deadline_rewinds_normal_window(samples, provider):
    _pass(samples, provider, TODAY - DAY)

    def deadline(_query):
        raise ext._Deadline

    provider.routes["heartrate"] = deadline
    result = _pass(samples, provider, TODAY)
    assert result["status"] == "failed"
    assert ext._state(samples, "frontier:heartrate") == str(FIRST)
    assert result["first_unfinished"]["heartrate"] == str(FIRST)


def test_failed_held_read_preserves_frontier(samples, provider):
    _pass(samples, provider, TODAY)
    old = FIRST - 30 * DAY
    ext._set(samples, "held:heartrate", oura._json([[str(old), str(old)]]))
    provider.routes["heartrate"] = lambda query: 503 if query["start_datetime"][0] < str(old) else []
    result = _pass(samples, provider, TODAY + DAY)
    assert result["collections"]["heartrate"] == "failed"
    assert ext._state(samples, "frontier:heartrate") == str(TODAY + 2 * DAY)
    assert ext._held(samples, "heartrate") == [[str(old), str(old)]]


def test_reverified_mismatch_never_initializes_frontier(samples, fake_ctx, provider, monkeypatch):
    credential = ["first"]
    verified = {"first": _personal(), "second": _personal("person-b")}
    read_page = ext.ExtensionClient.page

    def page(self, collection, access, query):
        if collection == "personal_info":
            return dict(verified[access])
        return read_page(self, collection, access, query)

    publish = ext._publish

    def protected():
        return (
            [(key, value) for key, value in _state(samples)
             if key in ("seq", "account_id") or key.startswith("frontier:")],
            [samples.execute(f"SELECT * FROM oura_ext_{table} ORDER BY seq").fetchall()
             for table in ("document", "series", "conflict")],
        )

    before = None

    def switch(path, collection, *args, **kwargs):
        nonlocal before
        result = publish(path, collection, *args, **kwargs)
        if collection == "personal_info":
            before = protected()
            credential[0] = "second"
        return result

    monkeypatch.setattr(ext.ExtensionClient, "credential", lambda self: credential[0])
    monkeypatch.setattr(ext.ExtensionClient, "page", page)
    monkeypatch.setattr(ext, "_publish", switch)
    result = _pass(samples, provider, TODAY)
    assert result["status"] == "held"
    assert protected() == before
    assert ops.capture_tool(fake_ctx, {"op": "settings"})["health_sources"]["oura"]["extension"]["last_pass"] == result
    assert "Oura extension: held;" in ops.command(fake_ctx, "oura status")

    def first_request(_query):
        assert ext._state(samples, "frontier:heartrate") == str(TODAY)
        return []

    credential[0] = "first"
    monkeypatch.setattr(ext, "_publish", publish)
    provider.routes["heartrate"] = first_request
    assert _pass(samples, provider, TODAY)["status"] == "ok"


def test_held_windows_stay_bounded_and_clean_reads_split(samples):
    for i in range(40):
        first = FIRST + i * DAY
        ext._update_holds(samples, "heartrate", first, first + 6 * DAY, [first])
    holds = ext._held(samples, "heartrate")
    assert max((date.fromisoformat(b) - date.fromisoformat(a)).days + 1 for a, b in holds) <= 9
    for i in range(46):
        first = FIRST + i * DAY
        ext._update_holds(samples, "heartrate", first, first, [])
        assert all(not a <= str(first) <= b for a, b in ext._held(samples, "heartrate"))
    assert not ext._held(samples, "heartrate")


@pytest.mark.parametrize(("op", "collection", "fields"), [
    ("oura", "session", {"mood": "synthetic"}),
    ("tags", "tag", {"tags": ["synthetic"]}),
])
def test_first_oura_read_copies_v060_without_sync(samples, fake_ctx, op, collection, fields):
    for table in ("document", "series", "state", "conflict"):
        samples.execute(f"DROP TABLE oura_ext_{table}")
    _document(samples, collection, "legacy-only", FIRST, **fields)
    assert ops.capture_tool(fake_ctx, {"op": "settings"})["health_sources"]["oura"]["extension"] == {}
    assert "Oura extension: no pass recorded." in ops.command(fake_ctx, "oura status")
    assert not samples.execute("SELECT 1 FROM sqlite_master WHERE name='oura_ext_state'").fetchone()
    result = ops.trend_tool(fake_ctx, {"op": op, "collection": collection, "from": str(FIRST), "to": str(FIRST)})
    assert len(result["records" if op == "oura" else "tags"]) == 1
    assert ext._state(samples, "migration:v060_copy") == "1"


def test_scores_fall_back_without_partial_extension_fields(samples, fake_ctx, monkeypatch):
    _document(samples, "daily_readiness", "readiness", FIRST, score=75)
    _extra(samples, "sleep_time", "guidance", FIRST, 1, recommendation="synthetic")
    base = oura.scores(samples, FIRST, FIRST)

    def damaged(*_args):
        raise sqlite3.DatabaseError("synthetic snapshot error")

    monkeypatch.setattr(oura_views, "_tag_events", damaged)
    assert ops.trend_tool(fake_ctx, {"op": "scores", "from": str(FIRST), "to": str(FIRST)}) == base


def test_snapshot_tracks_writer_between_read_transactions(samples, monkeypatch):
    path = Path(samples.execute("PRAGMA database_list").fetchone()[2])
    samples.close()
    connect = sqlite3.connect
    uris = []

    def inspect(database, **kwargs):
        uris.append(database)
        return connect(database, **kwargs)

    monkeypatch.setattr(ext.sqlite3, "connect", inspect)
    with ext.read_samples(path) as db:
        assert ext._state(db, "migration:v060_copy") == "1"
    assert all("immutable" not in uri for uri in uris)


def test_moved_conflict_uses_its_own_day(samples, fake_ctx, provider):
    samples.execute("DELETE FROM oura_ext_state WHERE key='migration:v060_copy'")
    _document(samples, "session", "moved", FIRST, mood="old")
    ext.copy_v060(samples)
    provider.routes["session"] = [{"id": "moved", "day": str(TODAY), "mood": "new"}]
    _pass(samples, provider, TODAY, scopes=("session",))
    moved, = _records(fake_ctx, "session", **{"from": str(TODAY), "to": str(TODAY)})
    assert moved["mood"] == "new" and moved["conflict_version"] is True
    original, = _records(fake_ctx, "session", **{"from": str(FIRST), "to": str(FIRST)})
    assert original["mood"] == "old"


def test_series_correction_preserves_tied_pages(samples, fake_ctx, provider):
    plain = _reading(FIRST, 50)
    explicit = dict(plain, timestamp=f"{FIRST}T12:00:00.000000Z", bpm=60)
    provider.routes["heartrate"] = [plain, explicit]
    _pass(samples, provider, TODAY)
    assert _records(fake_ctx, "heartrate", limit=1)[0]["bpm"] == 50
    provider.routes["heartrate"] = [dict(plain, bpm=55)]
    _pass(samples, provider, TODAY)
    assert _records(fake_ctx, "heartrate", limit=1)[0]["bpm"] == 55
    assert _records(fake_ctx, "heartrate", limit=1, offset=1)[0]["bpm"] == 60


def test_tags_refresh_after_source_preference_switch(samples, fake_ctx):
    later = FIRST + DAY  # the ranking decides every day but Apple's last one
    for source, value, day in (("apple", 1000, FIRST), ("oura", 1200, FIRST), ("apple", 1, later)):
        samples.execute(
            "INSERT INTO sample(source_id,provider,type,source_name,unit,start_utc,end_utc,tz_offset_min,"
            "local_day,value,dedupe_key) VALUES (1,?,?,?,'count',?,?,0,?,?,?)",
            (source, trends.type_id("steps"), source, str(day), str(day), str(day), value, f"{source}/{day}"),
        )
    trends.recompute_rollups(samples)
    _extra(samples, "tag", "tag", FIRST, 1, tags=["synthetic"])
    args = {"op": "tags", "metric": "steps", "from": str(FIRST), "to": str(FIRST)}
    assert ops.trend_tool(fake_ctx, args)["comparison"]["tagged"]["mean"] == 1000
    fake_ctx.config["source_preference"] = ["steps:oura,apple"]
    assert ops.trend_tool(fake_ctx, args)["comparison"]["tagged"]["mean"] == 1200


@pytest.mark.parametrize("unverified", [False, True])
def test_rolled_back_window_does_not_count_conflicts(samples, provider, monkeypatch, unverified):
    if not unverified:
        provider.personal = 401
    provider.routes["heartrate"] = [_reading(FIRST, 50)]
    _pass(samples, provider, TODAY)
    provider.personal = 401 if unverified else _personal()
    provider.routes["heartrate"] = [_reading(FIRST, 60)]

    unfinished = ext._unfinished

    def interrupted(*args):
        monkeypatch.setattr(ext, "_unfinished", unfinished)
        raise ext._Deadline

    monkeypatch.setattr(ext, "_unfinished", interrupted)
    result = _pass(samples, provider, TODAY)
    assert result["status"] == "failed"
    assert (result["kept_conflicts"], result["conflict_deferred"], result["unverified_deferred"]) == (0, 0, 0)


@pytest.mark.parametrize("route", ["personal_info", "heartrate"])
def test_http_exception_isolates_failed_window(samples, provider, route):
    def interrupted(_query):
        raise IncompleteRead(b"synthetic")

    if route == "personal_info":
        provider.personal = interrupted
    else:
        provider.routes[route] = interrupted
    provider.routes["session"] = [{"id": "survives", "day": str(FIRST)}]
    result = _pass(samples, provider, TODAY, scopes=("heartrate", "session"))
    assert result["collections"][route] == "failed"
    assert result["collections"]["session"] == "ok"


def test_metrics_deduplicate_v060_rollups_before_rebuild(samples, fake_ctx, monkeypatch):
    samples.execute("INSERT INTO daily_rollup(day,metric,value,n,source_name,calc_version) "
                    "VALUES (?,'session_count',1,1,'[\"Oura\"]','old')", (str(FIRST),))
    _extra(samples, "session", "session", FIRST, 1)
    monkeypatch.setattr(jobs, "any_active", lambda: True)
    metrics = ops.trend_tool(fake_ctx, {"op": "metrics"})["metrics"]
    assert [row["metric"] for row in metrics].count("session_count") == 1
