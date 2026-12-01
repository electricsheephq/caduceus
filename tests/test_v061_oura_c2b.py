"""Synthetic regressions for the second 0.6.1 fix round."""
from datetime import timedelta
from threading import Event

import pytest

from caduceus.core.db import write_txn
from caduceus.health import oura
from test_v050_oura_sync import CollectionClient, DAY, DAY_BEFORE, TODAY, doc, sync, values
from test_v060_oura import cursors, wire_client


PROFILE = {"id": "account-a"}


@pytest.mark.parametrize("collection", ["sleep", "session", "workout"])
def test_partial_new_nights_and_event_days(samples, vault, collection):
    scopes = ["personal", "daily" if collection == "sleep" else collection]

    def record(ident, day, hour, minutes):
        start = f"{day}T{hour:02d}:00:00Z"
        if collection == "sleep":
            return doc(ident, day=day, type="long_sleep", bedtime_start=start, total_sleep_duration=minutes * 60,
                       average_hrv=minutes, hrv={"interval": 300, "timestamp": start, "items": [minutes]})
        return doc(ident, day=day, start_datetime=start, end_datetime=f"{day}T{hour:02d}:{minutes:02d}:00Z",
                   calories=minutes, distance=minutes * 10)

    def read(records, today):
        return sync(wire_client(personal_info=PROFILE, **{collection: records}), samples, vault,
                    today=today, scopes=scopes, days=4)

    original = record("original", DAY_BEFORE, 3, 30)
    assert read([original], TODAY).status == "succeeded"
    untouched = "SELECT * FROM sample WHERE local_day=? ORDER BY id"
    before = samples.execute(untouched, (DAY_BEFORE,)).fetchall()
    assert before
    oversized = {**original, "detail": "x" * oura.MAX_DOCUMENT}
    for i in range(2):
        today = TODAY + timedelta(days=i)
        records = [oversized, record(f"new-{i}", today.isoformat(), 3, 30)]
        if i:
            records += [record("new-0", DAY, 3, 35), record("shorter", DAY, 5, 15), record("new-main", DAY, 6, 40)]
        result = read(records, today)
        assert result.status == "succeeded" and result.counts["documents_skipped"] == 1
        assert samples.execute(untouched, (DAY_BEFORE,)).fetchall() == before
        for day in {DAY, today.isoformat()}:
            totals = values(samples, day)
            minutes = 85 if i and day == DAY else 30
            if collection == "sleep":
                main = 40 if minutes == 85 else 30
                assert totals.get("sleep_hours") == pytest.approx(minutes / 60)
                assert totals["hrv_rmssd_sleep"] == totals["hrv_rmssd"] == main
                assert [v for (v,) in samples.execute("SELECT value FROM sample WHERE type='oura:hrv_rmssd' AND local_day=?",
                                                      (day,))] == [main]
            else:
                assert totals.get(collection + "_minutes") == minutes
                if collection == "session":
                    assert totals["session_count"] == (3 if minutes == 85 else 1)
                else:
                    assert totals["workout_calories"] == minutes and totals["workout_distance"] == minutes * 10


def test_accountless_retry_releases_cursor(samples, vault):
    assert sync(wire_client(session=[{}]), samples, vault, scopes=["session"], days=10).status == "succeeded"
    key = oura._CURSOR_HOLD_PREFIX + "session"
    assert oura._marked(samples, key)
    retry = sync(wire_client(), samples, vault, scopes=["session"])
    assert retry.status == "succeeded" and "session" in retry.counts["collections_read"]
    assert cursors(samples)["session"] == (TODAY - timedelta(days=2)).isoformat() and not oura._marked(samples, key)


def test_ambiguous_vault_refuses_unverified_profile(samples, vault):
    with write_txn(samples):
        samples.executemany("INSERT INTO oura_document(source_id,collection,document_id,record_json,fetched_at) "
                            "VALUES (1,'personal_info',?,'{}',?)", [(ident, DAY) for ident in ("a", "b")])
    query = "SELECT * FROM oura_document ORDER BY id"
    previous = samples.execute(query).fetchall()
    result = sync(wire_client(personal_info={"id": "c"}), samples, vault, scopes=["personal"])
    assert result.status == "succeeded" and oura._ACCOUNT_UNKNOWN in result.warnings
    assert samples.execute(query).fetchall() == previous


@pytest.mark.parametrize("partial", [False, True])
def test_inclusive_spare_day_is_projected(samples, vault, partial):
    start = TODAY - timedelta(days=93)
    spare = (start + timedelta(days=90)).isoformat()
    cancel = Event()

    class Inclusive(CollectionClient):
        def list(self, collection, first, last):
            if collection == "daily_activity":
                if last == spare:
                    return [doc("at-end", day=last, score=87)] + ([{}] if partial else [])
                cancel.set()
            return super().list(collection, first, last)

    result = sync(Inclusive(personal_info=[PROFILE]), samples, vault, days=93, scopes=["daily", "personal"], cancel=cancel)
    assert result.status == "cancelled" and result.counts["documents_skipped"] == int(partial)
    assert samples.execute("SELECT day FROM oura_document WHERE document_id='at-end'").fetchone()[0] == spare
    assert values(samples, spare) == {"activity_score": 87}


def test_unverified_first_read_creates_no_cursor(samples, vault):
    assert sync(wire_client(personal_info=PROFILE), samples, vault, scopes=["daily", "personal"]).status == "succeeded"
    previous = samples.execute("SELECT * FROM oura_cursor ORDER BY collection").fetchall()
    assert "session" not in cursors(samples)
    held = sync(wire_client(session=[doc("b-event")]), samples, vault, scopes=["daily", "session"])
    assert held.status == "succeeded" and oura._ACCOUNT_HELD in held.warnings
    assert samples.execute("SELECT * FROM oura_cursor ORDER BY collection").fetchall() == previous
    assert not oura._marked(samples, oura._CURSOR_HOLD_PREFIX + "session")
    assert not oura._marked(samples, oura._CURSOR_HOLD_PREFIX + "daily_activity")


def test_held_ring_configuration_is_skipped(samples, vault):
    scopes = ["ring_configuration", "personal"]
    assert sync(wire_client(personal_info=PROFILE), samples, vault, scopes=scopes).status == "succeeded"
    held = sync(wire_client(ring_configuration=[{"id": "b-ring"}]), samples, vault, scopes=scopes[:1])
    assert held.status == "succeeded" and "ring_configuration" not in held.counts["collections_read"]
    assert held.counts["collections_skipped"]["ring_configuration"] == "retry requires a verified Oura account"
    retry = sync(wire_client(personal_info=PROFILE), samples, vault, scopes=scopes)
    assert retry.status == "succeeded" and "ring_configuration" in retry.counts["collections_read"]
