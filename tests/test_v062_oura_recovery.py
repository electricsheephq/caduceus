"""Regression tests for the sync boundaries and replay rules in SPEC-062."""
import json
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from datetime import date, datetime, timedelta
from io import BytesIO
from threading import Event
from urllib.parse import parse_qs, urlsplit

import pytest

from caduceus.core import sources
from caduceus.core.db import connect, open_samples, open_vault
from caduceus.health import oura, oura_read, trends
from caduceus.ops import policy_for
from test_v061_oura_sequences import oracle_state, record
from test_v060_oura import wire_client

TODAY = date(2024, 3, 10)
PROFILE = {"id": "account-a"}


def wire_sync(samples, vault, records, *, today=TODAY, scopes=None, inclusive=False, cancel=None,
              partial=None, requests=None):
    def opener(request, **_):
        url = urlsplit(request.full_url)
        name = url.path.rsplit("/", 1)[-1]
        query = parse_qs(url.query)
        start = (query.get("start_date") or query.get("start_datetime") or [None])[0]
        end = (query.get("end_date") or query.get("end_datetime") or [None])[0]
        if requests is not None:
            requests.setdefault(name, []).append((start, end))
        if name == "personal_info":
            response = PROFILE
        else:
            docs = records.get(name, ())
            if start is not None:
                field = "timestamp" if "start_datetime" in query else "day"
                if field == "timestamp":
                    parse = datetime.fromisoformat
                    docs = [doc for doc in docs if parse(start) <= parse(doc[field])
                            and (parse(doc[field]) <= parse(end) if inclusive else parse(doc[field]) < parse(end))]
                else:
                    docs = [doc for doc in docs if start <= doc[field]
                            and (doc[field] <= end if inclusive else doc[field] < end)]
            response = {"data": [*docs, *([{}] if name == partial else [])]}
        return BytesIO(json.dumps(response).encode())

    client = oura.OuraClient(lambda: "synthetic", opener=opener)
    return oura.sync_oura(client, samples, vault, today=today, scopes=scopes, cancel=cancel, backfill_days=10)


def cancel_on_final_window(monkeypatch, cancel):
    update = sources.update_progress

    def progress(vault, run_id, counts):
        update(vault, run_id, counts)
        if counts.get("windows_done") is not None and counts["windows_done"] == counts.get("windows_total"):
            cancel.set()

    monkeypatch.setattr(sources, "update_progress", progress)


@pytest.mark.parametrize("collection", [name for name in oura.COLLECTIONS if name not in (
    "personal_info", "heartrate", "ring_battery_level",
)])
@pytest.mark.parametrize("fault", ["missing-id", "blank-id", "malformed", "oversized"])
def test_partial_document_retries_insert_readable_siblings_once(samples, vault, collection, fault):
    day, next_day = "2024-03-09", TODAY.isoformat()
    original = record(collection, "existing", day, 60)
    revised = record(collection, "existing", day, 75)
    sibling = record(collection, "new", next_day, 30)
    if collection in ("tag", "enhanced_tag"):
        for doc in (original, revised, sibling):
            doc.update(start_day=doc["day"], tag_type_code="tea")
    bad = {
        "missing-id": {name: value for name, value in revised.items() if name != "id"},
        "blank-id": {**revised, "id": " "},
        "malformed": False,
        "oversized": {**revised, "detail": "x" * oura.MAX_DOCUMENT},
    }[fault]
    scopes = ["personal", oura._COLLECTION_SCOPES[collection]]

    def run(reply, today):
        client = wire_client(personal_info=PROFILE, **{collection: reply})
        return oura.sync_oura(client, samples, vault, today=today, scopes=scopes, backfill_days=10)

    def raw():
        return {ident: json.loads(doc) for ident, doc in samples.execute(
            "SELECT document_id,record_json FROM oura_document WHERE collection=?", (collection,))}

    def sample_rows(day):
        return list(samples.execute("SELECT * FROM sample WHERE local_day=? ORDER BY dedupe_key", (day,)))

    assert run([original], TODAY).status == "succeeded"
    frozen = sample_rows(day)
    cursor = lambda: dict(samples.execute("SELECT collection,next_day FROM oura_cursor")).get(collection)
    first = cursor()
    tomorrow = TODAY + timedelta(days=1)
    after = None
    for _ in range(2):
        result = run([revised, bad, sibling], tomorrow)
        assert result.status == "succeeded" and result.counts["documents_skipped"] == 1
        assert raw() == {"existing": original, "new": sibling}
        assert sample_rows(day) == frozen and cursor() == first
        if after is None:
            after = sample_rows(next_day)
        else:
            assert sample_rows(next_day) == after
    if frozen:
        assert after
    assert run([revised, sibling], tomorrow).status == "succeeded"
    assert raw() == {"existing": revised, "new": sibling}


@pytest.mark.parametrize("collection,field,metric", [
    ("heartrate", "bpm", "heart_rate_oura"), ("ring_battery_level", "level", "ring_battery"),
])
def test_partial_direct_series_accepts_valid_correction_and_holds_start(samples, vault, collection, field, metric):
    scopes = ["personal", oura._COLLECTION_SCOPES[collection]]
    sample = {"timestamp": "2024-03-09T08:00:00Z", field: 60}
    assert wire_sync(samples, vault, {collection: [sample]}, scopes=scopes).status == "succeeded"
    start = dict(samples.execute("SELECT collection,next_day FROM oura_cursor"))[collection]
    request = wire_client(personal_info=PROFILE, **{collection: [{**sample, field: 72}, {field: 10}]})
    outcome = oura.sync_oura(request, samples, vault, today=TODAY + timedelta(days=1), scopes=scopes, backfill_days=10)
    assert outcome.status == "succeeded" and outcome.counts["documents_skipped"] == 1
    assert dict(samples.execute("SELECT collection,next_day FROM oura_cursor"))[collection] == start
    assert samples.execute("SELECT value FROM daily_rollup WHERE metric=?", (metric,)).fetchone()[0] == 72
    assert samples.execute("SELECT 1 FROM oura_document WHERE collection=?", (collection,)).fetchone() is None


@pytest.mark.parametrize("inclusive", [False, True])
@pytest.mark.parametrize("partial_first", [False, True])
@pytest.mark.parametrize("before,after", [("2024-03-07", "2024-03-09"), ("2024-03-09", "2024-03-07")])
def test_complete_workout_move_rebuilds_both_days(samples, vault, inclusive, partial_first, before, after):
    scopes = ["personal", "workout"]
    baseline = record("workout", "moving", before, 30)
    sibling = record("workout", "sibling", before, 10)
    records = {"workout": [baseline, sibling]}
    assert wire_sync(samples, vault, records, scopes=scopes, inclusive=inclusive).status == "succeeded"
    moved = record("workout", "moving", after, 30)
    records = {"workout": [moved, sibling]}

    def totals():
        return dict(samples.execute("SELECT day,value FROM daily_rollup WHERE metric='workout_minutes'"))

    if partial_first:
        assert wire_sync(samples, vault, records, scopes=scopes, inclusive=inclusive, partial="workout").status == "succeeded"
        assert totals() == {before: 40}
    outcome = wire_sync(samples, vault, records, scopes=scopes, inclusive=inclusive)
    assert outcome.status == "succeeded"
    assert dict(samples.execute("SELECT document_id,day FROM oura_document WHERE collection='workout'")) == {
        "moving": after, "sibling": before,
    }
    assert totals() == {after: 30, before: 10}


@pytest.mark.parametrize("inclusive", [False, True])
@pytest.mark.parametrize("collection", ["session", "workout"])
@pytest.mark.parametrize("old_day,old_total", [("2024-03-01", 40), ("2024-03-07", 10)], ids=["far", "spare"])
def test_event_move_rebuilds_old_day_only_if_requested(samples, vault, old_day, old_total, collection, inclusive):
    scopes = ["personal", collection]
    moving = record(collection, "moving", old_day, 30)
    sibling = record(collection, "sibling", old_day, 10)

    def totals():
        return dict(samples.execute("SELECT day,value FROM daily_rollup WHERE metric=?", (collection + "_minutes",)))

    assert wire_sync(samples, vault, {collection: [moving, sibling]}, scopes=scopes, inclusive=inclusive).status == "succeeded"
    assert totals() == {old_day: 40}
    new_day = TODAY.isoformat()
    requests = {}
    moved = record(collection, "moving", new_day, 30)
    result = wire_sync(samples, vault, {collection: [moved, sibling]}, today=TODAY + timedelta(days=1),
                       scopes=scopes, inclusive=inclusive, requests=requests)
    assert result.status == "succeeded"
    assert requests[collection] == [("2024-03-07", "2024-03-13")]
    assert totals() == {old_day: old_total, new_day: 30}
    assert dict(samples.execute("SELECT document_id,day FROM oura_document WHERE collection=?", (collection,))) == {
        "moving": new_day, "sibling": old_day,
    }


def test_partial_sleep_with_skipped_main_restores_main_hrv_on_clean_retry(samples, vault):
    scopes = ["personal", "daily"]
    day = "2024-03-09"
    main = record("sleep", "main", day, 60)
    nap = {**record("sleep", "nap", day, 20), "type": "sleep", "bedtime_start": f"{day}T08:00:00Z"}

    def sync(records):
        client = wire_client(personal_info=PROFILE, sleep=records)
        return oura.sync_oura(client, samples, vault, today=TODAY, scopes=scopes, backfill_days=10)

    def summary(metric):
        row = samples.execute("SELECT value FROM daily_rollup WHERE metric=? AND day=?", (metric, day)).fetchone()
        return row[0] if row else None

    assert sync([main]).status == "succeeded"
    assert summary("hrv_rmssd_sleep") == 60
    result = sync([{**main, "detail": "x" * oura.MAX_DOCUMENT}, nap])
    assert result.status == "succeeded" and result.counts["documents_skipped"] == 1
    assert {row[0] for row in samples.execute("SELECT document_id FROM oura_document WHERE collection='sleep'")} == {"main", "nap"}
    assert summary("sleep_hours") == pytest.approx(1 / 3)
    assert sync([main, nap]).status == "succeeded"
    assert summary("hrv_rmssd_sleep") == 60


@pytest.mark.parametrize("collection", ["session", "workout"])
def test_final_partial_event_cancellation_keeps_committed_samples(samples, vault, monkeypatch, collection):
    scopes = [collection, "personal"]
    assert wire_sync(samples, vault, {}, scopes=scopes).status == "succeeded"
    cancel = Event()
    cancel_on_final_window(monkeypatch, cancel)
    day = "2024-03-10"
    event = record(collection, "event", day, 30)
    result = wire_sync(samples, vault, {collection: [event]}, today=TODAY + timedelta(days=1),
                       scopes=scopes, partial=collection, cancel=cancel)
    assert result.status == "cancelled"
    assert vault.execute("SELECT status FROM import_run WHERE id=?", (result.run_id,)).fetchone()[0] == "cancelled"
    assert samples.execute("SELECT value FROM daily_rollup WHERE metric=? AND day=?",
                           (collection + "_minutes", day)).fetchone()[0] == 30
    assert samples.execute("SELECT next_day FROM oura_cursor WHERE collection=?", (collection,)).fetchone()[0] == "2024-03-08"


@pytest.mark.parametrize("inclusive", [False, True])
def test_cancel_before_next_day_retry_preserves_every_collection_start(inclusive, monkeypatch):
    update = sources.update_progress
    for gap in (0, 1, 2):
        for interrupted in (False, True):
            with closing(open_samples(":memory:")) as samples, closing(open_vault(":memory:")) as vault:
                assert wire_sync(samples, vault, {}, inclusive=inclusive).status == "succeeded"
                later = TODAY + timedelta(days=gap)
                if interrupted:
                    cancel = Event()
                    cancelled = {"daily_activity": [record("daily_activity", "prior", "2024-03-09", 61)]}
                    with monkeypatch.context() as patched:
                        cancel_on_final_window(patched, cancel)
                        outcome = wire_sync(samples, vault, cancelled, today=later, cancel=cancel, inclusive=inclusive)
                    assert outcome.status == "cancelled" and sources.update_progress is update
                assert set(r[0] for r in samples.execute("SELECT next_day FROM oura_cursor")) == {"2024-03-08"}
                records = {}
                for collection in oura.COLLECTIONS:
                    if collection in ("personal_info", "ring_configuration"):
                        continue
                    records[collection] = []
                    for day in ("2024-03-08", "2024-03-09"):
                        doc = {"id": f"{collection}-{day}", "day": day}
                        if collection in ("sleep", "session", "workout", "daily_activity"):
                            doc = record(collection, doc["id"], day, 81)
                        if collection == "daily_activity" and day == "2024-03-09":
                            doc["id"] = "prior"
                        if collection in ("heartrate", "ring_battery_level"):
                            doc.update(timestamp=f"{day}T08:00:00Z", bpm=81, level=52)
                        records[collection].append(doc)
                requests = {}
                assert wire_sync(samples, vault, records, today=later, inclusive=inclusive,
                                 requests=requests).status == "succeeded"
                for collection in oura.COLLECTIONS:
                    wire_start = requests[collection][0][0]
                    if collection in ("personal_info", "ring_configuration"):
                        assert wire_start is None
                    elif collection in ("heartrate", "ring_battery_level"):
                        assert wire_start == "2024-03-08T00:00:00Z"
                    else:
                        expected = "2024-03-07" if collection in ("sleep", "workout", "session", "tag", "enhanced_tag") \
                            else "2024-03-08"
                        assert wire_start == expected
                        saved = {ident: json.loads(raw) for ident, raw in samples.execute(
                            "SELECT document_id,record_json FROM oura_document WHERE collection=?", (collection,))}
                        assert {doc["id"]: doc for doc in records[collection]}.items() <= saved.items()


@pytest.mark.parametrize("collection,established", [("session", True), ("session", False), ("sleep", False)],
                         ids=["verified-session", "no-account-session", "no-account-sleep"])
def test_empty_retry_recovers_every_publication_cut(samples, vault, monkeypatch, collection, established):
    scope = "session" if collection == "session" else "daily"
    scopes = ["personal", scope] if established else [scope]
    day = "2024-03-09"
    removed = record(collection, "removed", day, 30)
    assert wire_sync(samples, vault, {collection: [removed]}, scopes=scopes).status == "succeeded"
    assert oura._account_established(samples) == established
    later = TODAY + timedelta(days=1)
    real_txn = oura.write_txn
    cuts = {}

    def cut():
        state = oracle_state(samples)
        signature = (
            tuple(state["sample"]), tuple(state["daily_rollup"]), tuple(state["oura_cursor"]),
            tuple(row for row in state["settings"] if row[0].startswith("oura_pending_rollup:")),
        )
        if signature not in cuts:
            s, v = connect(":memory:"), connect(":memory:")
            samples.backup(s)
            vault.backup(v)
            cuts[signature] = (s, v)

    @contextmanager
    def observe(conn):
        outer = conn is samples and not conn.in_transaction
        if outer:
            cut()
        with real_txn(conn) as transaction:
            yield transaction
        if outer:
            cut()

    with ExitStack() as cleanup:
        try:
            with monkeypatch.context() as patched:
                patched.setattr(oura, "write_txn", observe)
                assert wire_sync(samples, vault, {}, scopes=scopes, today=later).status == "succeeded"
        finally:
            for s, v in cuts.values():
                cleanup.callback(s.close)
                cleanup.callback(v.close)
        assert any(not signature[0] and signature[1] for signature in cuts)
        assert samples.execute("SELECT 1 FROM daily_rollup").fetchone() is None
        for s, v in cuts.values():
            if established:
                saved = oracle_state(s)
                changes = s.total_changes
                assert wire_sync(s, v, {}, scopes=[scope], today=later).status == "succeeded"
                assert s.total_changes == changes and oracle_state(s) == saved
            for _ in range(2):
                result = wire_sync(s, v, {}, scopes=scopes, today=later)
                assert result.status == "succeeded" and result.counts["samples"] == 0
                published = sorted(tuple(row) for row in s.execute("SELECT * FROM daily_rollup"))
                assert published == sorted(trends._rollup_rows(s)[0]) == []
                assert oracle_state(s) == oracle_state(samples)


@pytest.mark.parametrize("established", [True, False], ids=["verified", "no-account"])
def test_empty_resync_without_markers_does_not_publish(samples, vault, monkeypatch, established):
    scopes = ["personal", "heartrate"] if established else ["heartrate"]
    reading = {"timestamp": "2024-03-09T08:00:00Z", "bpm": 60}
    assert wire_sync(samples, vault, {"heartrate": [reading]}, scopes=scopes).status == "succeeded"
    assert oura._account_established(samples) == established
    assert samples.execute("SELECT 1 FROM daily_rollup").fetchone() is not None
    assert samples.execute("SELECT 1 FROM oura_heart_rate_range").fetchone() is not None
    assert not samples.execute("SELECT 1 FROM settings WHERE key GLOB 'oura_pending_rollup:*'").fetchone()
    calls, writes = [], []
    publish = oura.recompute_rollups

    def count_publish(*args, **kwargs):
        calls.append(True)
        return publish(*args, **kwargs)

    def observe_write(action, table, *_):
        if table in {"daily_rollup", "oura_heart_rate_range"} and action in (
            sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
        ):
            writes.append((action, table))
        return sqlite3.SQLITE_OK

    monkeypatch.setattr(oura, "recompute_rollups", count_publish)
    samples.set_authorizer(observe_write)
    try:
        assert wire_sync(samples, vault, {}, scopes=scopes, today=TODAY + timedelta(days=1)).status == "succeeded"
    finally:
        samples.set_authorizer(None)
    assert calls == writes == []


def test_replayed_tied_daily_winner_survives_reply_order(monkeypatch):
    scopes = ["personal", "daily"]
    day = TODAY.isoformat()
    records = [record("daily_activity", "a", day, 90), record("daily_activity", "z", day, 42)]
    for partial, cooperative_cancel in ((None, False), ("daily_activity", False), (None, True)):
        first_order = None
        for reply in (records, list(reversed(records))):
            with closing(open_samples(":memory:")) as samples, closing(open_vault(":memory:")) as vault:
                cancel = Event()
                with monkeypatch.context() as patched:
                    if cooperative_cancel:
                        cancel_on_final_window(patched, cancel)
                    result = wire_sync(samples, vault, {"daily_activity": reply}, scopes=scopes,
                                       partial=partial, cancel=cancel)
                assert result.status == ("cancelled" if cooperative_cancel else "succeeded")
                if first_order is None:
                    first_order = oracle_state(samples)
                else:
                    assert first_order == oracle_state(samples)
                for resync in (False, True, True):
                    if resync:
                        assert wire_sync(samples, vault, {"daily_activity": list(reversed(reply))},
                                         scopes=scopes).status == "succeeded"
                    assert samples.execute("SELECT value FROM daily_rollup WHERE metric='activity_score'").fetchone()[0] == 90
                    shown = oura_read.scores(samples, TODAY, TODAY, policy=policy_for(None))["days"]
                    assert shown[0]["daily_activity"]["score"] == 90
