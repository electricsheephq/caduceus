"""Reproductions for the second 0.7.0 review, using synthetic data only."""
from contextlib import closing
from datetime import date
import sqlite3

import pytest

from caduceus import ops
from caduceus.core import jobs
from caduceus.core.db import open_samples
from caduceus.health import oura_ext as ext, oura_views, trends
from test_v070_oura_metrics import _document, _extra
from test_v070_oura_pass import _legacy_sample, _pass, _personal, _reading, provider

FIRST = date(2026, 3, 5)
TODAY = date(2026, 3, 11)


@pytest.mark.parametrize("collection,table,field,old,new", [
    ("session", "document", "mood", "old", "new"),
    ("heartrate", "series", "bpm", 50, 60),
])
def test_copy_retry_recovers_provenance(samples, fake_ctx, provider, monkeypatch, collection, table, field, old, new):
    samples.execute("DELETE FROM oura_ext_state WHERE key='migration:v060_copy'")
    if collection == "session":
        record = {"id": "overlap", "day": str(FIRST), field: old}
    else:
        record = dict(_reading(FIRST, old), source="awake")
    # Seed an unstamped extension row with the same content as the legacy source.
    folded, _ = ext._fold(collection, [record], TODAY, lambda: None)
    key, (values, raw, _) = next(iter(folded.items()))
    columns = ("dedupe_key",) if table == "series" else ("collection", "document_id")
    if table == "document":
        _document(samples, collection, "overlap", FIRST, mood=old)
        values = dict(values, record_json=samples.execute(
            "SELECT record_json FROM oura_document WHERE collection='session'").fetchone()[0])
        raw = values["record_json"]
    else:
        _legacy_sample(samples, key[0], record["timestamp"], old)
    ext._store(samples, table, dict(zip(columns, key)), values, raw, None, None)
    _document(samples, "personal_info", "person-a", FIRST)
    prior_seq = samples.execute(f"SELECT seq FROM oura_ext_{table} WHERE collection=?", (collection,)).fetchone()[0]

    def busy(*_args):
        raise sqlite3.OperationalError("synthetic busy before commit")

    with monkeypatch.context() as patch:
        patch.setattr(ext, "_verify_copy", busy)
        with closing(open_samples()):
            pass
    assert ext._state(samples, "migration:v060_copy") is None
    with closing(open_samples()) as reopened:
        assert ext._state(reopened, "migration:v060_copy") == "1"
        row = reopened.execute(f"SELECT account_id,seq,origin FROM oura_ext_{table} WHERE collection=?",
                               (collection,)).fetchone()
        assert tuple(row) == (None, prior_seq, "v060")
    provider.routes[collection] = [dict(record, **{field: new})]
    assert _pass(samples, provider, TODAY, scopes=(collection,))["conflict_deferred"] == 0
    result = ops.trend_tool(fake_ctx, {"op": "oura", "collection": collection})
    assert [row[field] for row in result["records"]] == [new]


@pytest.mark.parametrize("phase", ["fetch", "reverify", "before_fetch"])
def test_rotated_credential_deadline_rewinds_window(samples, provider, monkeypatch, phase):
    credential = ["first"]
    monkeypatch.setattr(ext.ExtensionClient, "credential", lambda self: credential[0])
    _pass(samples, provider, TODAY - ext.DAY)
    assert ext._state(samples, "frontier:heartrate") == str(TODAY)

    def fetch(_query):
        credential[0] = "second"
        if phase == "fetch":
            raise ext._Deadline
        return []

    def verify(_query):
        if credential[0] == "second":
            raise ext._Deadline
        return _personal()

    if phase == "before_fetch":
        publish = ext._publish

        def rotate_after_personal(path, collection, *args, **kwargs):
            state = publish(path, collection, *args, **kwargs)
            if collection == "personal_info":
                credential[0] = "second"
            return state

        monkeypatch.setattr(ext, "_publish", rotate_after_personal)
    provider.routes["heartrate"] = fetch
    provider.personal = verify
    result = _pass(samples, provider, TODAY)
    assert result["status"] == result["collections"]["heartrate"] == "failed"
    assert ext._state(samples, "frontier:heartrate") == str(FIRST)
    assert result["first_unfinished"]["heartrate"] == str(FIRST)


@pytest.mark.parametrize("copied", [False, True])
def test_series_pages_survive_reversed_physical_copy(samples, fake_ctx, provider, copied):
    plain = _reading(FIRST, 50)
    explicit = dict(plain, timestamp=f"{FIRST}T12:00:00.000000Z", bpm=60)
    if copied:
        samples.execute("DELETE FROM oura_ext_state WHERE key='migration:v060_copy'")
        _legacy_sample(samples, "z-first", plain["timestamp"], plain["bpm"])
        _legacy_sample(samples, "a-second", explicit["timestamp"], explicit["bpm"])
        ext.copy_v060(samples)
    else:
        provider.routes["heartrate"] = [plain, explicit]
        _pass(samples, provider, TODAY)

    def pages(db):
        return [oura_views.records(db, "heartrate", policy=ops.policy_for(fake_ctx), limit=1, offset=offset)
                for offset in range(2)]

    original = pages(samples)
    assert [page["records"][0]["bpm"] for page in original] == [50, 60]
    schema = samples.execute("SELECT sql FROM sqlite_master WHERE name='oura_ext_series'").fetchone()[0]
    rows = samples.execute("SELECT * FROM oura_ext_series ORDER BY rowid DESC").fetchall()
    with closing(sqlite3.connect(":memory:")) as shuffled:
        shuffled.execute(schema)
        marks = ",".join("?" for _ in rows[0])
        shuffled.executemany(f"INSERT INTO oura_ext_series VALUES ({marks})", rows)
        assert pages(shuffled) == original


@pytest.mark.parametrize("rebuilding", [False, True])
def test_registry_tags_run_rollup_freshness(samples, fake_ctx, monkeypatch, rebuilding):
    samples.execute("INSERT INTO daily_rollup(day,metric,value,n,source_name,calc_version) "
                    "VALUES (?,'steps',1,1,'[]','old')", (str(FIRST),))
    _extra(samples, "tag", "tag", FIRST, 1, tags=["synthetic"])
    _extra(samples, "session", "session", FIRST, 2)
    assert trends.rollups_stale(samples)
    if rebuilding:
        monkeypatch.setattr(jobs, "is_active", lambda name: name == "rollup-rebuild")
    result = ops.trend_tool(fake_ctx, {"op": "tags", "metric": "session_count", "from": str(FIRST), "to": str(FIRST)})
    assert result["comparison"]["tagged"]["mean"] == 1
    if rebuilding:
        assert result["rebuilding"] == ops._REBUILDING
    else:
        assert not trends.rollups_stale(samples)
