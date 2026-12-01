"""Offline regression coverage for Oura v2 collection shapes and vault upgrades."""
import json
from contextlib import closing
from datetime import date, datetime, timedelta
from io import BytesIO
from threading import Event
from urllib.parse import parse_qs, urlsplit

import pytest

from caduceus.core import sources
from caduceus.core.db import SCHEMA, connect, open_samples, write_txn
from caduceus.health import oura, trends
from caduceus.health.apple import _key
from caduceus.tools import command, make_handler

from test_v050_oura_client import error
from test_v050_oura_sync import DAY, DAY_BEFORE, TODAY, CollectionClient, doc, single_sleep, store_token, sync, values


def cursors(samples):
    return dict(samples.execute("SELECT collection,next_day FROM oura_cursor"))


def reply(data):
    return BytesIO(json.dumps(data).encode())


def wire_client(**collections):
    def opener(request, **_):
        name = urlsplit(request.full_url).path.rsplit("/", 1)[-1]
        data = collections.get(name, {}) if name == "personal_info" else {"data": collections.get(name, [])}
        return reply(data)

    return oura.OuraClient(lambda: "synthetic-access", opener=opener)


def session(ident):
    return doc(ident, start_datetime=f"{DAY}T10:00:00Z", end_datetime=f"{DAY}T10:30:00Z")


def sleep_with_hrv():
    return single_sleep(sleep_phase_5_min="123", average_hrv=42,
                        hrv={"interval": 300, "timestamp": f"{DAY}T04:00:00Z", "items": [42]})


def stored_samples(samples):
    return [tuple(row)[1:] for row in samples.execute("SELECT * FROM sample WHERE provider='oura' ORDER BY dedupe_key")]


@pytest.mark.parametrize("skipped", ["missing-id", "oversized", "not-an-object", "unreadable"])
def test_skipped_session_preserves_window_until_clean_retry(samples, vault, skipped):
    profile, original = {"id": "account-a"}, session("original")
    scopes = ["session", "personal"]
    assert sync(wire_client(personal_info=profile, session=[original]), samples, vault, scopes=scopes).status == "succeeded"
    previous = cursors(samples)
    assert values(samples) == {"session_minutes": 30, "session_count": 1}
    malformed = {
        "missing-id": {key: value for key, value in original.items() if key != "id"},
        "oversized": {**original, "detail": "x" * oura.MAX_DOCUMENT},
        "not-an-object": "synthetic malformed record",
        "unreadable": {**original, "detail": float("nan")},
    }[skipped]
    new = {**session("new"), "end_datetime": f"{DAY}T10:10:00Z"}
    tomorrow = TODAY + timedelta(days=1)
    result = sync(wire_client(personal_info=profile, session=[malformed, new]), samples, vault,
                  scopes=scopes, today=tomorrow)
    query = "SELECT document_id,record_json FROM oura_document WHERE collection='session'"
    assert {ident: json.loads(raw) for ident, raw in samples.execute(query)} == {"original": original, "new": new}
    assert values(samples) == {"session_minutes": 10, "session_count": 1}
    assert cursors(samples) == previous
    assert result.status == "succeeded" and result.counts["documents_skipped"] == 1
    assert sum("session" in warning and "skipped 1 document" in warning for warning in result.warnings) == 1

    clean = sync(wire_client(personal_info=profile, session=[new]), samples, vault, scopes=scopes, today=tomorrow)
    assert clean.status == "succeeded" and clean.counts["since"] == previous["session"]
    assert {row[0] for row in samples.execute(query)} == {"original", "new"}
    assert values(samples) == {"session_minutes": 10, "session_count": 1}
    assert cursors(samples)["session"] == (tomorrow - timedelta(days=2)).isoformat()


def test_oversized_sleep_preserves_intervals_and_hrv(samples, vault):
    profile, original = {"id": "account-a"}, sleep_with_hrv()
    scopes = ["daily", "personal"]
    assert sync(wire_client(personal_info=profile, sleep=[original]), samples, vault, scopes=scopes).status == "succeeded"
    previous = cursors(samples)
    before = stored_samples(samples)
    assert {"sleep_hours", "hrv_rmssd", "hrv_rmssd_sleep"} <= values(samples).keys()
    oversized = {**original, "detail": "x" * oura.MAX_DOCUMENT}
    tomorrow = TODAY + timedelta(days=1)
    result = sync(wire_client(personal_info=profile, sleep=[oversized]), samples, vault, scopes=scopes, today=tomorrow)
    assert stored_samples(samples) == before
    assert result.counts["samples_replaced"] == result.counts["samples"] == 0
    assert cursors(samples)["sleep"] == previous["sleep"]
    assert cursors(samples)["daily_sleep"] != previous["daily_sleep"]
    assert result.status == "succeeded" and result.counts["documents_skipped"] == 1
    assert sum("sleep" in warning and "skipped 1 document" in warning for warning in result.warnings) == 1


def test_unverified_sleep_revision_waits_for_verified_retry(samples, vault):
    profile, original = {"id": "account-a"}, sleep_with_hrv()
    assert sync(wire_client(personal_info=profile, sleep=[original]), samples, vault,
                scopes=["daily", "personal"]).status == "succeeded"
    before = stored_samples(samples)
    revised = single_sleep(seconds=1800, hrv={"interval": 300, "timestamp": f"{DAY}T05:00:00Z", "items": [38]})
    result = sync(wire_client(sleep=[revised]), samples, vault, scopes=["daily"])
    assert result.status == "succeeded"
    assert "The Oura account could not be verified." in result.warnings and oura._ACCOUNT_HELD in result.warnings
    assert stored_samples(samples) == before
    retry = sync(wire_client(personal_info=profile, sleep=[revised]), samples, vault, scopes=["daily", "personal"])
    assert retry.status == "succeeded"
    intervals = samples.execute("SELECT start_utc FROM sample WHERE provider='oura' AND type=?",
                                (trends.type_id("sleep_hours"),))
    assert [row[0] for row in intervals] == [f"{DAY}T04:00:00Z"]
    assert values(samples)["sleep_hours"] == 0.5
    hrv = samples.execute("SELECT start_utc,value FROM sample WHERE type='oura:hrv_rmssd'")
    assert [tuple(row) for row in hrv] == [(f"{DAY}T05:00:00Z", 38)]


def test_initial_skipped_window_retries_from_original_start(samples, vault):
    profile, scopes = {"id": "account-a"}, ["session", "personal"]
    first = sync(wire_client(personal_info=profile, session=[{}]), samples, vault, scopes=scopes)
    assert first.counts["documents_skipped"] == 1
    retry = sync(wire_client(personal_info=profile), samples, vault, scopes=scopes, today=TODAY + timedelta(days=1))
    assert retry.status == "succeeded" and retry.counts["since"] == first.counts["since"]


def test_mismatched_account_stores_nothing(samples, vault):
    profile, scopes = {"id": "account-a"}, ["session", "personal"]
    first = sync(wire_client(personal_info=profile, session=[session("original")]), samples, vault, scopes=scopes)
    assert first.status == "succeeded"
    before = samples.total_changes
    tomorrow = TODAY + timedelta(days=1)
    other = CollectionClient(personal_info=[{"id": "account-b"}], session=[session("other-account")])
    result = sync(other, samples, vault, scopes=scopes, today=tomorrow)
    assert result.status == "failed"
    assert other.calls == [("personal_info", None, None)]
    assert samples.total_changes == before
    assert values(samples) == {"session_minutes": 30, "session_count": 1}
    assert {row[0] for row in samples.execute("SELECT document_id FROM oura_document")} == {"account-a", "original"}
    assert result.warnings.count(oura._ACCOUNT_MISMATCH) == 1

    clean = sync(wire_client(personal_info=profile), samples, vault, scopes=scopes, today=tomorrow)
    assert clean.status == "succeeded"
    assert {row[0] for row in samples.execute("SELECT document_id FROM oura_document")} == {"account-a", "original"}
    assert values(samples) == {}


@pytest.mark.parametrize(("unverified", "page_failure"),
                         [("no-scope", False), ("403", False), ("refresh", False), ("no-scope", True)])
def test_only_verified_retry_advances_held_cursor(samples, vault, unverified, page_failure):
    profile, scopes = {"id": "account-a"}, ["session", "workout", "personal"]
    start = "2026-01-24"
    today = date(2026, 3, 10)
    event = doc("repaired", day=start, start_datetime=f"{start}T10:00:00Z", end_datetime=f"{start}T10:30:00Z")
    malformed = {key: value for key, value in event.items() if key != "id"}

    def first_reply(request, **_):
        url = urlsplit(request.full_url)
        if url.path.endswith("/personal_info"):
            return reply(profile)
        if not url.path.endswith("/session"):
            return reply({"data": []})
        if "next_token" in parse_qs(url.query):
            raise error(400)
        if page_failure:
            return reply({"data": [{**event, "detail": "x" * oura.MAX_DOCUMENT}], "next_token": "second-page"})
        return reply({"data": [malformed]})

    initial = oura.OuraClient(lambda: "synthetic-access", opener=first_reply)
    first = sync(initial, samples, vault, scopes=scopes, today=today, days=45)
    assert first.status == ("failed" if page_failure else "succeeded")
    assert first.counts["documents_skipped"] == 1 and cursors(samples)["session"] == start

    def opener(request, **_):
        collection = urlsplit(request.full_url).path.rsplit("/", 1)[-1]
        if collection == "personal_info":
            if unverified == "403":
                raise error(403)
            return reply(profile)
        if collection == "session" and unverified == "refresh" and request.get_header("Authorization") == "Bearer initial":
            raise error(401)
        return reply({"data": []})

    def access(*, rejected=None):
        return "refreshed" if rejected else "initial"

    tomorrow = today + timedelta(days=1)
    retry_scopes = scopes[:-1] if unverified == "no-scope" else scopes
    retry = sync(oura.OuraClient(access, opener=opener), samples, vault, scopes=retry_scopes, today=tomorrow)
    assert retry.status == "succeeded"
    # An unverified read holds every dated cursor; a switch after the profile check holds the rest of the run.
    workout = "2026-03-09" if unverified == "refresh" else "2026-03-08"
    assert cursors(samples) == {"session": start, "workout": workout}
    assert "session" not in retry.counts["collections_read"]

    class DateFilteredClient(CollectionClient):
        def list(self, collection, first, last):
            docs = super().list(collection, first, last)
            return [record for record in docs if first <= record["day"] <= last] if collection == "session" else docs

    owner = DateFilteredClient(personal_info=[profile], session=[event])
    clean = sync(owner, samples, vault, scopes=scopes, today=tomorrow + timedelta(days=1))
    assert clean.status == "succeeded" and "session" in clean.counts["collections_read"]
    assert ("session", "2026-01-23", "2026-03-14") in owner.calls
    assert values(samples, start) == {"session_minutes": 30, "session_count": 1}
    assert cursors(samples)["session"] == "2026-03-10"


@pytest.mark.parametrize("skipped", [True, False])
def test_cancelled_first_backfill_retries_from_committed_start(samples, vault, skipped):
    profile, scopes = {"id": "account-a"}, ["daily", "personal"]
    start = "2025-11-30"
    today = date(2026, 3, 10)
    event = doc("repaired", day=start, steps=42)
    sibling = doc("readable", day="2025-12-01", steps=100)
    cancel = Event()
    initial = [{key: value for key, value in event.items() if key != "id"}, sibling] if skipped else [sibling]

    class BackfillClient(CollectionClient):
        def list(self, collection, first, last):
            docs = super().list(collection, first, last)
            if collection != "daily_activity":
                return docs
            if first != start and self is interrupted:
                cancel.set()
            return [record for record in docs if first <= record["day"] < last]

    interrupted = BackfillClient(personal_info=[profile], daily_activity=initial)
    result = sync(interrupted, samples, vault, days=100, today=today, scopes=scopes, cancel=cancel)
    assert result.status == "cancelled" and result.counts["documents_skipped"] == int(skipped)
    assert samples.execute("SELECT 1 FROM oura_document WHERE document_id='readable'").fetchone()
    assert cursors(samples)["daily_activity"] == start

    owner = BackfillClient(personal_info=[profile], daily_activity=[event, sibling])
    clean = sync(owner, samples, vault, days=100, today=today + timedelta(days=1), scopes=scopes)
    assert clean.status == "succeeded" and ("daily_activity", start, "2026-02-28") in owner.calls
    assert values(samples, start) == {"steps": 42}


def test_partial_revised_night_preserves_samples_until_complete_reply(samples, vault):
    profile, scopes = {"id": "account-a"}, ["daily", "personal"]
    original = single_sleep(seconds=3600, average_hrv=42,
                            hrv={"interval": 300, "timestamp": f"{DAY}T04:00:00Z", "items": [42]})
    revised = single_sleep(start=f"{DAY}T06:00:00Z", seconds=3600, average_hrv=66,
                           hrv={"interval": 300, "timestamp": f"{DAY}T06:00:00Z", "items": [66]})
    assert sync(wire_client(personal_info=profile, sleep=[original]), samples, vault, scopes=scopes).status == "succeeded"
    before = stored_samples(samples)
    raw_query = "SELECT record_json,fetched_at FROM oura_document WHERE collection='sleep'"
    original_row = tuple(samples.execute(raw_query).fetchone())
    assert json.loads(original_row[0]) == original
    for _ in range(2):
        result = sync(wire_client(personal_info=profile, sleep=[revised, {}]), samples, vault, scopes=scopes)
        assert result.status == "succeeded" and result.counts["documents_skipped"] == 1
        assert [tuple(row) for row in samples.execute(raw_query)] == [original_row]
        assert stored_samples(samples) == before
        assert values(samples)["hrv_rmssd"] == 42

    clean = sync(wire_client(personal_info=profile, sleep=[revised]), samples, vault, scopes=scopes)
    assert clean.status == "succeeded"
    rollups = values(samples)
    assert (rollups["sleep_hours"], rollups["hrv_rmssd"], rollups["hrv_rmssd_sleep"]) == (1, 66, 66)


def test_reissued_night_derives_only_the_reply(samples, vault):
    profile, scopes = {"id": "account-a"}, ["daily", "personal"]
    original = single_sleep("original", seconds=3600, average_hrv=40,
                            hrv={"interval": 300, "timestamp": f"{DAY}T04:00:00Z", "items": [40]})
    revised = single_sleep("reissued", start=f"{DAY}T06:00:00Z", seconds=1800, average_hrv=70,
                           hrv={"interval": 300, "timestamp": f"{DAY}T06:00:00Z", "items": [70]})
    for night in (original, revised):
        assert sync(wire_client(personal_info=profile, sleep=[night]), samples, vault, scopes=scopes).status == "succeeded"
    assert {row[0] for row in samples.execute(
        "SELECT document_id FROM oura_document WHERE collection='sleep'")} == {"original", "reissued"}
    rollups = values(samples)
    assert (rollups["sleep_hours"], rollups["hrv_rmssd"], rollups["hrv_rmssd_sleep"]) == (0.5, 70, 70)


@pytest.mark.parametrize("account", ["account-a", "account-b", None, "no-personal-scope"])
def test_empty_reread_keeps_documents_for_any_account(samples, vault, fake_ctx, account):
    scopes = ["daily", "session", "personal"]
    profile = {"id": "account-a", "email": "synthetic-account@example.invalid"}
    original = session("original")
    assert sync(wire_client(personal_info=profile, sleep=[sleep_with_hrv()], session=[original]),
                samples, vault, scopes=scopes).status == "succeeded"
    before = stored_samples(samples)
    raw_query = "SELECT * FROM oura_document ORDER BY id"
    documents_before = [tuple(row) for row in samples.execute(raw_query)]
    store_token()
    assert "disconnected" in command(fake_ctx, "oura disconnect")
    if account == "no-personal-scope":
        scopes.remove("personal")
    client = CollectionClient(personal_info=[{"id": account}] if account != "no-personal-scope" else
                              oura.OuraForbidden())
    result = sync(client, samples, vault, scopes=scopes)
    assert result.status == ("failed" if account == "account-b" else "succeeded"), result.warnings
    event = samples.execute("SELECT record_json FROM oura_document WHERE collection='session'").fetchone()
    assert event is not None and json.loads(event[0]) == original
    if account == "account-b":
        assert stored_samples(samples) == before
        warning = ("This Oura account is not the one the stored data came from; Caduceus kept all stored Oura data. "
                   "Run /caduceus erase to start over.")
        assert result.warnings.count(warning) == 1
        assert all("disconnect" not in entry for entry in result.warnings)
    elif account == "account-a":
        assert stored_samples(samples) == []
        assert values(samples) == {}
    else:
        # An empty unverified reread leaves both the stored pool and the published trends alone.
        assert stored_samples(samples) == before
        assert [tuple(row) for row in samples.execute(raw_query)] == documents_before
        assert result.warnings.count("The Oura account could not be verified.") == 1
        assert oura._ACCOUNT_HELD in result.warnings
    if "personal" in scopes:
        assert client.calls[0][0] == "personal_info"
    else:
        assert all(name != "personal_info" for name, *_ in client.calls)
    assert json.loads(samples.execute("SELECT value_json FROM settings WHERE key='oura_account_id'").fetchone()[0]) == "account-a"
    assert profile["email"] not in json.dumps(result.as_dict())


def test_saved_profile_guards_first_sync_after_upgrade(samples, vault):
    scopes = ["session", "personal"]
    sync(wire_client(personal_info={"id": "account-a"}, session=[session("original")]), samples, vault, scopes=scopes)
    with write_txn(samples):
        samples.execute("DELETE FROM settings WHERE key IN ('oura_account_id','migration:oura_cursors_v060')")
    before = samples.total_changes
    result = sync(wire_client(personal_info={"id": "account-b"}), samples, vault, scopes=scopes)
    assert result.status == "failed"
    assert values(samples) == {"session_minutes": 30, "session_count": 1}
    assert any("is not the one" in warning for warning in result.warnings)
    assert samples.total_changes == before


@pytest.mark.parametrize("unverified", ["no-scope", "403", "refresh"])
def test_unverified_event_is_never_stored(samples, vault, unverified):
    profile, event = {"id": "account-a"}, session("other-account")
    scopes = ["session", "personal"]
    assert sync(wire_client(personal_info=profile), samples, vault, scopes=scopes).status == "succeeded"

    def opener(request, **_):
        if request.full_url.endswith("/personal_info"):
            if unverified == "403":
                raise error(403)
            return reply(profile)
        if unverified == "refresh" and request.get_header("Authorization") == "Bearer initial":
            raise error(401)
        return reply({"data": [event]})

    def access(*, rejected=None):
        return "reconnected" if rejected else "initial"

    unverified_scopes = ["session"] if unverified == "no-scope" else scopes
    result = sync(oura.OuraClient(access, opener=opener), samples, vault, scopes=unverified_scopes)
    assert result.status == "succeeded"
    assert values(samples) == {} and oura._ACCOUNT_HELD in result.warnings
    stored = "SELECT record_json FROM oura_document WHERE collection='session'"
    assert samples.execute(stored).fetchone() is None

    empty = sync(wire_client(personal_info=profile), samples, vault, scopes=scopes)
    assert empty.status == "succeeded"
    assert samples.execute(stored).fetchone() is None
    assert values(samples) == {}
    assert result.warnings.count("The Oura account could not be verified.") == 1


@pytest.mark.parametrize("seconds", [0, -1], ids=["equal-clock", "backward-clock"])
def test_unattributed_event_survives_first_verified_empty_reply(samples, vault, monkeypatch, seconds):
    event = session("unattributed")
    assert sync(wire_client(session=[event]), samples, vault, scopes=["session"]).status == "succeeded"
    query = "SELECT record_json,fetched_at FROM oura_document WHERE collection='session'"
    stored = tuple(samples.execute(query).fetchone())
    adjusted = datetime.fromisoformat(stored[1]) + timedelta(seconds=seconds)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return adjusted.astimezone(tz)

    monkeypatch.setattr(oura, "datetime", FixedClock)
    result = sync(wire_client(personal_info={"id": "account-b"}), samples, vault, scopes=["session", "personal"])
    assert result.status == "succeeded"
    assert [tuple(row) for row in samples.execute(query)] == [stored]
    assert values(samples) == {}



def unverified_client(unverified, profile, data):
    def opener(request, **_):
        name = urlsplit(request.full_url).path.rsplit("/", 1)[-1]
        if name == "personal_info":
            if unverified == "403":
                raise error(403)
            return reply(profile)
        if unverified == "refresh" and request.get_header("Authorization") == "Bearer initial":
            raise error(401)
        return reply({"data": data.get(name, [])})

    def access(*, rejected=None):
        return "reconnected" if rejected else "initial"

    return oura.OuraClient(access, opener=opener)


@pytest.mark.parametrize("reply_from", ["empty", "account-b"])
@pytest.mark.parametrize("unverified", ["no-scope", "403", "refresh"])
def test_unverified_read_keeps_established_trends_until_verified_retry(samples, vault, unverified, reply_from):
    profile, scopes = {"id": "account-a"}, ["daily", "session", "heartrate", "ring_configuration", "personal"]
    owner = {"sleep": [sleep_with_hrv()], "session": [session("a-session")],
             "daily_activity": [doc("a-activity", steps=840, score=84)]}
    assert sync(wire_client(personal_info=profile, **owner), samples, vault, scopes=scopes).status == "succeeded"
    trends_before, cursors_before = values(samples), cursors(samples)
    other = {} if reply_from == "empty" else {
        "sleep": [single_sleep("b-sleep", seconds=1800)],
        "session": [doc("b-session", start_datetime=f"{DAY}T11:00:00Z", end_datetime=f"{DAY}T11:15:00Z")],
        "ring_configuration": [{"id": "b-ring", "color": "synthetic"}],
        "ring_battery_level": [{"timestamp": f"{DAY}T11:00:00Z", "level": 28}],
        "heartrate": [{"timestamp": f"{DAY}T11:00:00Z", "bpm": 28}],
        "daily_activity": [doc("b-activity", steps=280, score=28), doc("b-only", day=DAY_BEFORE, score=28)]}
    later = TODAY + timedelta(days=4)
    unverified_scopes = scopes[:-1] if unverified == "no-scope" else scopes
    result = sync(unverified_client(unverified, profile, other), samples, vault, scopes=unverified_scopes, today=later)
    assert result.status == "succeeded" and oura._ACCOUNT_HELD in result.warnings
    assert values(samples) == trends_before and values(samples, DAY_BEFORE) == {}
    assert cursors(samples) == cursors_before
    assert not samples.execute("SELECT 1 FROM oura_document WHERE document_id GLOB 'b-*'").fetchone()
    assert not samples.execute("SELECT 1 FROM sample WHERE value=28").fetchone()

    retry = sync(wire_client(personal_info=profile, **owner), samples, vault, scopes=scopes, today=later)
    assert retry.status == "succeeded" and oura._ACCOUNT_HELD not in retry.warnings
    assert values(samples) == trends_before and values(samples, DAY_BEFORE) == {}
    assert cursors(samples)["daily_activity"] == (later - timedelta(days=2)).isoformat()


def test_unverified_read_on_a_new_vault_still_builds_trends(samples, vault):
    result = sync(wire_client(daily_activity=[doc("activity", steps=100)]), samples, vault, scopes=["daily"])
    assert result.status == "succeeded" and oura._ACCOUNT_HELD not in result.warnings
    assert values(samples) == {"steps": 100}


def activity_scores(samples, trend):
    published = {day: values(samples, day).get("activity_score") for day in (DAY_BEFORE, DAY)}
    shown = json.loads(trend({"op": "scores", "from": DAY_BEFORE, "to": DAY}))["days"]
    return published, {day["day"]: day["daily_activity"]["score"] for day in shown}


@pytest.mark.parametrize("unverified", ["no-scope", "403", "refresh"])
def test_f1_unverified_record_never_reappears_after_verified_move(samples, vault, fake_ctx, unverified):
    profile, scopes = {"id": "account-a"}, ["daily", "personal"]
    original = doc("a-activity", day=DAY_BEFORE, score=90)
    assert sync(wire_client(personal_info=profile, daily_activity=[original]), samples, vault,
                scopes=scopes).status == "succeeded"
    assert values(samples, DAY_BEFORE) == {"activity_score": 90}
    later = TODAY + timedelta(days=4)
    other = {"daily_activity": [doc("b-activity", day=DAY_BEFORE, score=28)]}
    unverified_scopes = ["daily"] if unverified == "no-scope" else scopes
    held = sync(unverified_client(unverified, profile, other), samples, vault, today=later, scopes=unverified_scopes)
    assert held.status == "succeeded" and held.warnings.count(oura._ACCOUNT_HELD) == 1

    trend = make_handler("caduceus_trend", fake_ctx)
    for _ in range(2):
        retry = sync(wire_client(personal_info=profile, daily_activity=[{**original, "day": DAY}]),
                     samples, vault, today=later, scopes=scopes)
        assert retry.status == "succeeded"
        assert activity_scores(samples, trend) == ({DAY_BEFORE: None, DAY: 90}, {DAY: 90})
        assert not samples.execute("SELECT 1 FROM oura_document WHERE document_id GLOB 'b-*' "
                                   "OR json_extract(record_json,'$.score')=28").fetchone()
        assert not samples.execute("SELECT 1 FROM sample WHERE value=28").fetchone()
        assert not samples.execute("SELECT 1 FROM daily_rollup WHERE value=28").fetchone()


def test_f2_partial_move_preserves_the_other_score_on_the_old_day(samples, vault, fake_ctx):
    profile, scopes = {"id": "account-a"}, ["daily", "personal"]
    low, high = doc("a-low", day=DAY_BEFORE, score=42), doc("a-high", day=DAY_BEFORE, score=90)
    assert sync(wire_client(personal_info=profile, daily_activity=[low, high]), samples, vault,
                scopes=scopes).status == "succeeded"
    assert values(samples, DAY_BEFORE) == {"activity_score": 90}
    moved = {**high, "day": DAY}
    partial = sync(wire_client(personal_info=profile, daily_activity=[moved, {}]), samples, vault, scopes=scopes)
    assert partial.status == "succeeded" and partial.counts["documents_skipped"] == 1

    trend = make_handler("caduceus_trend", fake_ctx)
    for _ in range(2):
        assert sync(wire_client(personal_info=profile, daily_activity=[moved]), samples, vault,
                    scopes=scopes).status == "succeeded"
        expected = {DAY_BEFORE: 42, DAY: 90}
        assert activity_scores(samples, trend) == (expected, expected)


def test_f3_cancel_publishes_committed_samples_and_held_sync_leaves_rollups_alone(samples, vault):
    profile = {"id": "account-a"}
    scopes = ["daily", "heartrate", "personal"]
    rate = {"timestamp": f"{DAY}T10:00:00Z", "bpm": 64}
    original = doc("a-activity", score=84)
    assert sync(wire_client(personal_info=profile, daily_activity=[original], heartrate=[rate]),
                samples, vault, scopes=scopes).status == "succeeded"
    assert values(samples)["activity_score"] == 84
    assert samples.execute("SELECT 1 FROM oura_heart_rate_range").fetchone()

    cancel = Event()

    class CancelAfterActivity(CollectionClient):
        def list(self, collection, first, last):
            if collection == "heartrate":
                cancel.set()
            return super().list(collection, first, last)

    corrected = CancelAfterActivity(personal_info=[profile], daily_activity=[{**original, "score": 70}])
    assert sync(corrected, samples, vault, scopes=scopes, cancel=cancel).status == "cancelled"
    assert samples.execute("SELECT value FROM sample WHERE type='oura:activity_score'").fetchone()[0] == 70
    published_on_cancel = values(samples)["activity_score"]

    samples.execute("CREATE TEMP TABLE rollup_writes (table_name TEXT)")
    for table in ("daily_rollup", "oura_heart_rate_range"):
        for operation in ("INSERT", "UPDATE", "DELETE"):
            samples.execute(f"CREATE TEMP TRIGGER audit_{table}_{operation} AFTER {operation} ON {table} "
                            f"BEGIN INSERT INTO rollup_writes VALUES ('{table}'); END")
    held = sync(wire_client(), samples, vault, scopes=scopes[:-1])
    assert held.status == "succeeded" and held.warnings.count(oura._ACCOUNT_HELD) == 1
    writes = [row[0] for row in samples.execute("SELECT table_name FROM rollup_writes")]
    assert (published_on_cancel, writes, values(samples)["activity_score"]) == (70, [], 70)


@pytest.mark.parametrize("path", ["clean-twice", "skipped-sibling"])
def test_moved_daily_record_leaves_its_old_day(samples, vault, fake_ctx, path):
    profile, scopes = {"id": "account-a"}, ["daily", "personal"]
    assert sync(wire_client(personal_info=profile, daily_activity=[doc("activity", day=DAY_BEFORE, score=80)]),
                samples, vault, scopes=scopes).status == "succeeded"
    assert values(samples, DAY_BEFORE) == {"activity_score": 80}
    moved = doc("activity", score=90)
    if path == "skipped-sibling":
        partial = sync(wire_client(personal_info=profile, daily_activity=[moved, {"day": DAY, "score": 10}]),
                       samples, vault, scopes=scopes)
        assert partial.counts["documents_skipped"] == 1
        assert values(samples, DAY_BEFORE) == {"activity_score": 80} and values(samples) == {}
    trend = make_handler("caduceus_trend", fake_ctx)
    for _ in range(2):
        assert sync(wire_client(personal_info=profile, daily_activity=[moved]), samples, vault,
                    scopes=scopes).status == "succeeded"
        assert values(samples, DAY_BEFORE) == {} and values(samples) == {"activity_score": 90}
        days = json.loads(trend({"op": "scores", "from": DAY_BEFORE, "to": DAY}))["days"]
        assert [(day["day"], day["daily_activity"]["score"]) for day in days] == [(DAY, 90)]


def test_two_records_for_one_day_agree_in_trends_and_scores(samples, vault, fake_ctx):
    profile, scopes = {"id": "account-a"}, ["daily", "personal"]
    high, low = doc("high", score=90), doc("low", score=42)
    assert sync(wire_client(personal_info=profile, daily_activity=[high, low]), samples, vault,
                scopes=scopes).status == "succeeded"
    trend = make_handler("caduceus_trend", fake_ctx)
    for _ in range(2):
        assert sync(wire_client(personal_info=profile, daily_activity=[low, high]), samples, vault,
                    scopes=scopes).status == "succeeded"
        shown = json.loads(trend({"op": "scores", "from": DAY, "to": DAY}))["days"][0]["daily_activity"]["score"]
        assert values(samples)["activity_score"] == shown == 90  # Stable document ID, independent of first insertion.
        assert samples.execute("SELECT count(*) FROM sample WHERE type=?",
                               (trends.type_id("activity_score"),)).fetchone()[0] == 1


@pytest.mark.parametrize("seconds", [0, -1], ids=["equal-clock", "backward-clock"])
def test_latest_read_wins_under_an_equal_or_backward_clock(samples, vault, fake_ctx, monkeypatch, seconds):
    profile, scopes = {"id": "account-a"}, ["daily", "personal"]
    now = datetime.fromisoformat("2024-03-10T12:00:00+00:00")

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(oura, "datetime", FixedClock)
    trend = make_handler("caduceus_trend", fake_ctx)
    for ident, steps in (("original", 100), ("second", 200), ("original", 300)):
        assert sync(wire_client(personal_info=profile, daily_activity=[doc(ident, steps=steps, score=steps // 10)]),
                    samples, vault, scopes=scopes).status == "succeeded"
        shown = json.loads(trend({"op": "scores", "from": DAY, "to": DAY}))["days"][0]["daily_activity"]["score"]
        assert values(samples)["steps"] == steps and shown == steps // 10
        now += timedelta(seconds=seconds)

def test_corrected_activity_updates_steps_and_fetch_time(samples, vault, monkeypatch):
    profile = {"id": "account-a"}
    now = datetime.fromisoformat("2024-03-10T12:00:00+00:00")

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(oura, "datetime", FixedClock)
    for ident, steps in (("original", 100), ("second", 200), ("original", 300)):
        scopes = ["daily"] if steps == 100 else ["daily", "personal"]
        result = sync(wire_client(personal_info=profile, daily_activity=[doc(ident, steps=steps)]),
                      samples, vault, scopes=scopes)
        assert result.status == "succeeded"
        assert values(samples) == {"steps": steps}
        assert samples.execute(
            "SELECT fetched_at FROM oura_document WHERE collection='daily_activity' AND document_id=?", (ident,)
        ).fetchone()[0] == now.isoformat()
        now += timedelta(seconds=1)



def test_complete_reply_missing_a_day_keeps_that_days_daily_values(samples, vault):
    profile, scopes = {"id": "account-a"}, ["daily", "personal"]
    first = sync(wire_client(personal_info=profile, daily_activity=[doc("earlier", day=DAY_BEFORE, steps=100),
                                                                   doc("later", steps=200)]),
                 samples, vault, scopes=scopes)
    assert first.status == "succeeded"
    assert cursors(samples)["daily_activity"] <= DAY_BEFORE
    result = sync(wire_client(personal_info=profile, daily_activity=[doc("later", steps=250)]),
                  samples, vault, scopes=scopes)
    assert result.status == "succeeded"
    assert values(samples, DAY_BEFORE) == {"steps": 100}
    assert values(samples) == {"steps": 250}


@pytest.mark.parametrize("blank", [" ", "\t"])
def test_blank_profile_id_never_blocks_a_valid_account(samples, vault, blank):
    scopes = ["session", "personal"]
    first = sync(wire_client(personal_info={"id": blank}, session=[session("original")]), samples, vault,
                 scopes=scopes)
    assert first.status == "succeeded" and first.counts["documents_skipped"] == 1
    query = "SELECT count(*) FROM oura_document WHERE collection='personal_info'"
    assert samples.execute(query).fetchone()[0] == 0
    # A blank profile saved by an earlier version is not account evidence either.
    with write_txn(samples):
        samples.execute("INSERT INTO oura_document(source_id,collection,document_id,day,record_json,fetched_at) "
                        "SELECT source_id,'personal_info',?,NULL,'{}',fetched_at FROM oura_document LIMIT 1",
                        (blank,))
    retry = sync(wire_client(personal_info={"id": "account-a"}, session=[session("original")]), samples, vault,
                 scopes=scopes)
    assert retry.status == "succeeded"
    assert oura._ACCOUNT_MISMATCH not in retry.warnings
    recorded = samples.execute("SELECT value_json FROM settings WHERE key=?", (oura._ACCOUNT_KEY,)).fetchone()
    assert json.loads(recorded[0]) == "account-a"

def test_unverified_revision_waits_for_verified_retry(samples, vault):
    profile = {"id": "account-a"}
    assert sync(wire_client(personal_info=profile, daily_activity=[doc("activity", steps=100)]),
                samples, vault, scopes=["daily", "personal"]).status == "succeeded"
    updated = doc("activity", score=90)
    result = sync(wire_client(daily_activity=[updated]), samples, vault, scopes=["daily"])
    assert result.status == "succeeded"
    assert values(samples) == {"steps": 100}
    retry = sync(wire_client(personal_info=profile, daily_activity=[updated]), samples, vault,
                 scopes=["daily", "personal"])
    assert retry.status == "succeeded"
    assert values(samples) == {"activity_score": 90}
    assert json.loads(samples.execute("SELECT record_json FROM oura_document WHERE collection='daily_activity'")
                      .fetchone()[0]) == updated


def test_complete_sync_and_query(samples, vault, fake_ctx, data_dir):
    earlier = "2024-03-09T23:59:00Z"
    timestamp = "2024-03-10T00:01:00Z"
    email = "synthetic-oura-email@example.invalid"
    fixtures = {
        "heartrate": [{"timestamp": earlier, "bpm": 65, "source": "awake", "producer_timestamp": timestamp},
                      {"timestamp": timestamp, "bpm": 75, "source": "rest"},
                      {"timestamp": "2024-03-10T00:02:00Z", "bpm": 55, "source": "sleep"}],
        "ring_battery_level": [{"timestamp": timestamp, "level": 44, "in_charger": True, "charging": False,
                                "producer_timestamp": timestamp}],
        "personal_info": {"id": "person", "email": email, "age": 31, "weight": 70, "height": 1.7,
                          "biological_sex": "female"},
        "ring_configuration": [{"id": "ring", "hardware_type": "gen4", "color": "silver",
                                "firmware_version": "1.0", "size": 8, "set_up_at": "2024-02-01T04:05:06Z"}],
        "sleep_time": [doc("optimal", recommendation="earlier_bedtime",
                           optimal_bedtime={"day_tz": 0, "start_offset": 79200, "end_offset": 82800})],
        "rest_mode_period": [{"id": "rest", "start_day": "2024-03-07", "end_day": DAY}],
        "enhanced_tag": [{"id": "tag", "tag_type_code": "tea", "custom_name": "Evening", "comment": "Synthetic note",
                          "start_day": DAY, "start_time": timestamp}],
        "tag": [doc("legacy", timestamp=timestamp, tags=["tea"], text="Legacy note")],
        "session": [doc("a", start_datetime=timestamp, end_datetime="2024-03-10T00:21:00Z", type="breathing"),
                    doc("b", start_datetime=timestamp, end_datetime="2024-03-10T00:31:00Z", type="meditation")],
        "workout": [doc("w", start_datetime=timestamp, end_datetime="2024-03-10T00:41:00Z", calories=100, distance=800)],
        "daily_activity": [doc("activity", steps=100, medium_activity_time=180, target_meters=1200)],
        "sleep": [single_sleep(start="2024-03-10T00:00:00Z", seconds=1200, efficiency=98,
                               hrv={"interval": 300, "timestamp": timestamp, "items": [24, None, 36]},
                               heart_rate={"interval": 300, "timestamp": timestamp, "items": [58]})],
    }
    calls = []

    def opener(request, **_):
        url = urlsplit(request.full_url)
        name = url.path.rsplit("/", 1)[-1]
        params = parse_qs(url.query)
        calls.append((name, params))
        if name == "personal_info":
            return reply(fixtures[name])
        if name == "ring_configuration" and "next_token" not in params:
            return reply({"data": [], "next_token": "second-page"})
        return reply({"data": fixtures.get(name, [])})

    client = oura.OuraClient(lambda: "synthetic-access", opener=opener)
    result = sync(client, samples, vault, days=8)
    assert result.status == "succeeded", result.warnings
    assert len(oura.COLLECTIONS) == 19 and set(oura.COLLECTIONS) == {name for name, _ in calls}
    assert [params for name, params in calls if name == "personal_info"] == [{}]
    assert [params for name, params in calls if name == "ring_configuration"] == [{}, {"next_token": ["second-page"]}]
    for name in ("heartrate", "ring_battery_level"):
        windows = [params for c, params in calls if c == name]
        assert len(windows) == 2
        assert all(set(w) == {"start_datetime", "end_datetime"} for w in windows)
        assert windows[0]["end_datetime"] == windows[1]["start_datetime"]
        assert windows[0]["start_datetime"] == ["2024-03-02T00:00:00Z"]
        assert windows[1]["end_datetime"] == ["2024-03-11T00:00:00Z"]
    records = dict(samples.execute("SELECT document_id,record_json FROM oura_document"))
    assert set(records) == {"person", "ring", "optimal", "rest", "tag", "legacy", "a", "b", "w", "activity", "one"}
    assert "email" not in json.loads(records["person"])
    assert email not in json.dumps(result.as_dict())
    assert all(email.encode() not in path.read_bytes() for path in data_dir.glob("*.db*") if path.is_file())
    assert set(cursors(samples)) == set(oura.COLLECTIONS) - {"personal_info", "ring_configuration"}
    assert tuple(samples.execute("SELECT value_text,source_name,unit,dedupe_key FROM sample "
                                 "WHERE type='oura:heart_rate' AND start_utc=?", (timestamp,)).fetchone()) == (
        "rest", "Oura", "bpm", _key(["oura", "oura:heart_rate", timestamp]))
    assert [tuple(row) for row in samples.execute("SELECT start_utc,value FROM sample WHERE type='oura:hrv_rmssd' "
                                                  "ORDER BY start_utc")] == [
        (timestamp, 24), ("2024-03-10T00:11:00Z", 36)]
    expected = {"ring_battery": 44, "hrv_rmssd": 30, "heart_rate_oura": 65, "session_minutes": 50,
                "session_count": 2, "workout_minutes": 40, "workout_calories": 100, "workout_distance": 800,
                "activity_medium_activity_time": 3, "activity_target_meters": 1200, "night_efficiency": 98}
    assert {metric: values(samples)[metric] for metric in expected} == expected
    assert samples.execute("SELECT count(*) FROM workout").fetchone()[0] == 0
    trend = make_handler("caduceus_trend", fake_ctx)
    series = json.loads(trend({"op": "series", "metric": "heart_rate_oura", "bucket": "day"}))
    assert [(p["min"], p["value"], p["max"]) for p in series["points"]] == [(65, 65, 65), (55, 65, 75)]
    listing = json.loads(trend({"op": "oura", "collection": "personal_info"}))
    assert listing["records"] == [{k: v for k, v in fixtures["personal_info"].items() if k != "email"}]
    battery = json.loads(trend({"op": "oura", "collection": "ring_battery_level", "from": DAY, "to": DAY}))
    assert battery["records"] == [{"timestamp": timestamp, "level": 44, "in_charger": True, "charging": False}]
    scores = json.loads(trend({"op": "scores", "from": DAY, "to": DAY}))
    assert scores["days"][0]["rest_mode"] is True
    assert scores["days"][0]["sleep_time"]["optimal_bedtime"]["start_offset"] == 79200
    assert "Synthetic note" not in json.dumps(scores) and "Evening" in json.dumps(scores)
    status = command(fake_ctx, "oura status")
    assert "gen4" in status and "silver" in status and "2024-02-01" in status and "Read:" in status
    assert email not in status and "ring_battery" not in json.dumps(trends.daily_check(samples))


def test_unapproved_and_denied_collections_keep_their_own_start(samples, vault):
    scopes = ["daily", "workout"]
    first = sync(CollectionClient(), samples, vault, scopes=scopes, days=10)
    assert first.status == "succeeded"
    previous = cursors(samples)
    assert "heartrate" not in previous and previous["workout"] == "2024-03-08"
    scopes.append("heartrate")
    client = CollectionClient(workout=oura.OuraForbidden())
    second = sync(client, samples, vault, today=TODAY + timedelta(days=1), scopes=scopes, days=10)
    assert second.status == "succeeded"
    assert [args for name, *args in client.calls if name == "heartrate"][0][0] == "2024-03-01T00:00:00Z"
    assert cursors(samples)["workout"] == previous["workout"]
    assert cursors(samples)["heartrate"] == "2024-03-09"
    assert sum("workout not allowed by Oura; reconnect to approve it" in w for w in second.warnings) == 1
    assert second.counts["collections_skipped"]["workout"] == "not allowed by Oura"
    client = CollectionClient(daily_activity=oura.OuraError("synthetic transport issue"))
    third = sync(client, samples, vault, today=TODAY + timedelta(days=2), scopes=scopes)
    assert third.status == "failed"
    assert cursors(samples)["daily_activity"] == "2024-03-09"
    assert cursors(samples)["daily_sleep"] == "2024-03-10"


@pytest.mark.parametrize("collection, totals", [
    ("workout", {"workout_minutes": 30, "workout_calories": 100, "workout_distance": 800}),
    ("session", {"session_minutes": 30, "session_count": 1}),
])
def test_empty_event_reread_clears_totals_and_keeps_document(samples, vault, collection, totals):
    first = (TODAY - timedelta(days=2)).isoformat()
    event = doc("event", day=first, start_datetime=f"{first}T10:00:00+07:00",
                end_datetime=f"{first}T10:30:00+07:00", calories=100, distance=800)
    profile, scopes = [{"id": "account-a"}], [collection, "personal"]
    populated = CollectionClient(personal_info=profile, **{collection: [event]})
    assert sync(populated, samples, vault, days=2, scopes=scopes).status == "succeeded"
    assert populated.calls[1][:2] == (collection, (TODAY - timedelta(days=3)).isoformat())  # one spare day
    assert values(samples, first) == totals
    stored = "SELECT document_id FROM oura_document WHERE collection=?"
    assert samples.execute(stored, (collection,)).fetchone()[0] == "event"

    empty = CollectionClient(personal_info=profile)
    assert sync(empty, samples, vault, days=2, scopes=scopes).status == "succeeded"
    assert empty.calls == populated.calls
    assert not samples.execute("SELECT 1 FROM sample WHERE provider='oura' AND local_day=?", (first,)).fetchone()
    assert values(samples, first) == {}
    assert [row[0] for row in samples.execute(stored, (collection,))] == ["event"]


@pytest.mark.parametrize("collection, event", [
    ("enhanced_tag", {"id": "event", "start_day": DAY, "tag_type_code": "tea"}),
    ("tag", doc("event", tags=["tea"])),
])
def test_empty_tag_reread_keeps_tag_in_views(samples, vault, fake_ctx, collection, event):
    older = (TODAY - timedelta(days=3)).isoformat()
    older_event = {**event, "id": "older", "start_day" if collection == "enhanced_tag" else "day": older}
    profile = [{"id": "account-a"}]
    populated = CollectionClient(personal_info=profile, daily_activity=[doc("activity", steps=100)],
                                 **{collection: [event, older_event]})
    assert sync(populated, samples, vault, days=3, scopes=["tag", "daily", "personal"]).status == "succeeded"
    trend = make_handler("caduceus_trend", fake_ctx)
    query = {"from": DAY, "to": DAY}
    assert json.loads(trend({"op": "scores", **query}))["days"][0]["tags"]
    tags = json.loads(trend({"op": "tags", "metric": "steps", **query}))
    assert len(tags["tags"]) == 1 and tags["comparison"]["tagged"] == {"mean": 100, "n": 1}

    empty = CollectionClient(personal_info=profile)
    assert sync(empty, samples, vault, scopes=["tag", "personal"]).status == "succeeded"
    assert (collection, (TODAY - timedelta(days=3)).isoformat(), (TODAY + timedelta(days=2)).isoformat()) in empty.calls
    assert dict(samples.execute("SELECT document_id, day FROM oura_document WHERE collection=?", (collection,))) == {
        "event": DAY, "older": older,
    }
    assert json.loads(trend({"op": "scores", **query}))["days"][0]["tags"]
    tags = json.loads(trend({"op": "tags", "metric": "steps", **query}))
    assert len(tags["tags"]) == 1 and tags["comparison"]["tagged"] == {"mean": 100, "n": 1}


def test_future_dated_tag_is_ignored_and_cursor_advances(samples, vault):
    profile, scopes = {"id": "account-a"}, ["tag", "personal"]
    original = {"id": "original", "start_day": DAY, "tag_type_code": "tea"}
    assert sync(wire_client(personal_info=profile, enhanced_tag=[original]), samples, vault,
                scopes=scopes).status == "succeeded"
    tomorrow = TODAY + timedelta(days=1)
    future = {"id": "future", "start_day": (tomorrow + timedelta(days=1)).isoformat(), "tag_type_code": "tea"}
    result = sync(wire_client(personal_info=profile, enhanced_tag=[future]), samples, vault,
                  scopes=scopes, today=tomorrow)
    assert result.status == "succeeded" and result.counts["documents_skipped"] == 0
    assert result.counts["documents"]["enhanced_tag"] == 0
    assert not any("skipped" in warning for warning in result.warnings)
    assert cursors(samples)["enhanced_tag"] == (tomorrow - timedelta(days=2)).isoformat()
    assert [row[0] for row in samples.execute(
        "SELECT document_id FROM oura_document WHERE collection='enhanced_tag'")] == ["original"]


def test_partial_tag_reread_keeps_stored_tag(samples, vault):
    tag = {"id": "stored", "start_day": DAY, "tag_type_code": "tea"}
    profile, scopes = {"id": "account-a"}, ["tag", "personal"]
    assert sync(wire_client(personal_info=profile, enhanced_tag=[tag]), samples, vault, scopes=scopes).status == "succeeded"

    def opener(request, **_):
        url = urlsplit(request.full_url)
        if url.path.endswith("/personal_info"):
            return reply(profile)
        if url.path.endswith("/enhanced_tag"):
            if "next_token" in parse_qs(url.query):
                raise error(503)
            return reply({"data": [{**tag, "id": "new"}], "next_token": "second-page"})
        return reply({"data": []})

    client = oura.OuraClient(lambda: "synthetic-access", opener=opener, sleep=lambda _: None)
    result = sync(client, samples, vault, scopes=scopes)
    assert result.status == "failed" and result.counts["windows_failed"] == 1
    assert dict(samples.execute("SELECT document_id, day FROM oura_document WHERE collection='enhanced_tag'")) == {"stored": DAY}


def test_paged_tag_reread_with_skip_keeps_absent_ids(samples, vault):
    tags = [{"id": ident, "start_day": DAY, "tag_type_code": "tea"} for ident in ("oversized", "last", "removed")]
    profile, scopes = {"id": "account-a"}, ["tag", "personal"]
    assert sync(wire_client(personal_info=profile, enhanced_tag=tags), samples, vault, scopes=scopes).status == "succeeded"

    def opener(request, **_):
        url = urlsplit(request.full_url)
        if url.path.endswith("/personal_info"):
            return reply(profile)
        if url.path.endswith("/enhanced_tag"):
            if "next_token" in parse_qs(url.query):
                return reply({"data": [tags[1]]})
            oversized = {**tags[0], "comment": "x" * oura.MAX_DOCUMENT}
            return reply({"data": [oversized], "next_token": "second-page"})
        return reply({"data": []})

    result = sync(oura.OuraClient(lambda: "synthetic-access", opener=opener), samples, vault, scopes=scopes)
    assert result.status == "succeeded" and result.counts["documents_skipped"] == 1
    stored = dict(samples.execute("SELECT document_id, day FROM oura_document WHERE collection='enhanced_tag'"))
    assert stored == {tag["id"]: DAY for tag in tags}


@pytest.mark.parametrize("failure", [oura.OuraReconnect, oura.OuraCredentialsError])
def test_refresh_failure_is_fatal_after_sleep_succeeds(samples, vault, failure):
    assert sync(CollectionClient(), samples, vault, scopes=["daily"]).status == "succeeded"
    previous = cursors(samples)
    requests = []
    warning = "Synthetic Oura refresh failure. Run /caduceus oura connect."

    def access(*, rejected=None):
        if rejected is not None:
            raise failure(warning)
        return "initial"

    def opener(request, **_):
        name = request.full_url.split("?")[0].rsplit("/", 1)[-1]
        requests.append(name)
        if name == "sleep":
            return reply({"data": []})
        raise error(401)

    result = sync(oura.OuraClient(access, opener=opener), samples, vault,
                  today=TODAY + timedelta(days=1), scopes=["daily"])
    assert result.status == "failed"
    assert result.warnings[-1] == warning
    assert result.counts["collections_read"] == ["sleep"]
    assert requests == ["sleep", "daily_sleep"]
    assert cursors(samples) == dict(previous, sleep="2024-03-09")


def test_pulse_wave_velocity_uses_meters_per_second(samples, vault):
    client = CollectionClient(daily_cardiovascular_age=[doc("cardio", pulse_wave_velocity=7.5)])
    assert sync(client, samples, vault, scopes=["heart_health"]).status == "succeeded"
    metric = "cv_pulse_wave_velocity"
    with write_txn(samples):
        samples.execute("UPDATE sample SET unit='count' WHERE type=?", (trends.type_id(metric),))

    assert sync(client, samples, vault, scopes=["heart_health"]).status == "succeeded"
    assert samples.execute("SELECT unit FROM sample WHERE type=?", (trends.type_id(metric),)).fetchone()[0] == "m/s"
    assert trends.trend(samples, metric, bucket="day")["unit"] == "m/s"
    assert values(samples)[metric] == 7.5


@pytest.mark.parametrize("eligible", [True, False])
def test_one_refresh_per_sync_and_all_denied_fail(samples, vault, eligible):
    auth_calls, requests = [], []

    def access(**kwargs):
        auth_calls.append(kwargs)
        return "renewed" if any(auth_calls) else "initial"

    def opener(request, **_):
        name = request.full_url.split("?")[0].rsplit("/", 1)[-1]
        requests.append(name)
        if name == "tag" and eligible:
            return reply({"data": []})
        raise error(401)

    result = sync(oura.OuraClient(access, opener=opener), samples, vault, scopes=["tag"])
    assert [kw for kw in auth_calls if kw] == [{"rejected": "initial"}]
    assert requests == ["enhanced_tag", "enhanced_tag", "tag"]
    assert result.status == ("succeeded" if eligible else "failed")
    assert result.counts["collections_read"] == (["tag"] if eligible else [])
    if not eligible:
        assert "Run /caduceus oura connect." in result.warnings[-1]
    result = sync(CollectionClient(enhanced_tag=oura.OuraForbidden(), tag=oura.OuraForbidden()),
                  samples, vault, scopes=["tag"])
    assert result.status == "failed" and "active Oura membership" in result.warnings[-1]


def test_upgrade_rederives_stored_docs_and_seeds_old_collections(tmp_path, vault):
    path = tmp_path / "legacy-samples.db"
    src = oura.source_for(vault)
    run = sources.begin_run(vault, src, oura.PARSER, "1")
    sources.finish_import(vault, run.id, counts={"through": DAY}, status="succeeded")
    with closing(connect(path)) as old:
        for name in ("20_samples.sql", "21_oura.sql"):
            old.executescript((SCHEMA / "samples" / name).read_text())
        for collection, document in (
            ("daily_activity", doc("activity", steps=123, equivalent_walking_distance=300)),
            ("sleep", single_sleep(seconds=1200, efficiency=90,
                                   hrv={"interval": 300, "timestamp": "2024-03-10T05:10:00Z", "items": [42]})),
        ):
            with write_txn(old):
                old.execute("INSERT INTO oura_document(source_id,collection,document_id,day,record_json,fetched_at) "
                            "VALUES (?,?,?,?,?,?)", (src.id, collection, document["id"], DAY, json.dumps(document), DAY))
    for _ in range(2):
        with closing(open_samples(path)) as upgraded:
            assert values(upgraded) == {"activity_equivalent_walking_distance": 300, "night_total_sleep_duration": 20,
                                        "night_efficiency": 90, "hrv_rmssd": 42}
            assert upgraded.execute("SELECT count(*) FROM sample").fetchone()[0] == 4
    with closing(open_samples(path)) as upgraded:
        client = CollectionClient()
        result = sync(client, upgraded, vault, days=30, scopes=["daily", "tag"])
        assert result.status == "succeeded"
        starts = {name: first for name, first, _ in client.calls}
        assert starts["daily_activity"] == "2024-03-08" and starts["sleep"] == "2024-03-07"
        assert starts["tag"] == "2024-02-08"  # one spare day before the window
        assert "workout" not in cursors(upgraded)
        assert {"heartrate", "ring_battery_level", "daily_stress", "daily_resilience"}.isdisjoint(cursors(upgraded))


def _legacy_events(path, vault, entries):
    source = oura.source_for(vault)
    run = sources.begin_run(vault, source, oura.PARSER, "1")
    sources.finish_import(vault, run.id, counts={"through": DAY}, status="succeeded")
    with closing(connect(path)) as old:
        for name in ("20_samples.sql", "21_oura.sql"):
            old.executescript((SCHEMA / "samples" / name).read_text())
        with write_txn(old):
            old.executemany(
                "INSERT INTO oura_document(source_id,collection,document_id,day,record_json,fetched_at) VALUES (?,?,?,?,?,?)",
                ((source.id, collection, document["id"], document["day"], json.dumps(document), DAY)
                 for collection, document in entries))


def test_upgrade_without_profile_keeps_all_workout_documents(tmp_path, vault):
    path = tmp_path / "legacy-workouts.db"
    legacy = doc("old", calories=30)
    _legacy_events(path, vault, [("workout", legacy)])
    profile, scopes = {"id": "account-b"}, ["workout", "personal"]
    query = "SELECT document_id,fetched_at FROM oura_document WHERE collection='workout' ORDER BY document_id"

    with closing(open_samples(path)) as upgraded:
        for _ in range(2):
            assert sync(wire_client(personal_info=profile), upgraded, vault, scopes=scopes).status == "succeeded"
            assert [tuple(row) for row in upgraded.execute(query)] == [("old", DAY)]
            assert values(upgraded) == {}

        assert json.loads(upgraded.execute(
            "SELECT value_json FROM settings WHERE key='oura_account_id'").fetchone()[0]) == "account-b"
        assert not upgraded.execute("SELECT 1 FROM settings WHERE key='oura_account_since'").fetchone()

        current = doc("new", calories=70)
        assert sync(wire_client(personal_info=profile, workout=[legacy, current]), upgraded, vault,
                    scopes=scopes).status == "succeeded"
        stored = [tuple(row) for row in upgraded.execute(query)]
        assert [ident for ident, _ in stored] == ["new", "old"]
        assert all(fetched > DAY for _, fetched in stored)
        assert values(upgraded)["workout_calories"] == 100

        assert sync(wire_client(personal_info=profile), upgraded, vault, scopes=scopes).status == "succeeded"
        assert [tuple(row) for row in upgraded.execute(query)] == stored
        assert values(upgraded) == {}


def test_upgrade_rederives_year_of_event_totals(tmp_path, vault):
    path = tmp_path / "legacy-events.db"
    days = [(TODAY - timedelta(days=i)).isoformat() for i in range(365)]
    entries = [
        ("workout", doc(f"{day}-{hour}", day=day, start_datetime=f"{day}T{hour:02d}:00:00Z",
                        end_datetime=f"{day}T{hour:02d}:30:00Z", calories=50, distance=300))
        for day in days for hour in (7, 18)
    ]
    entries.append(("session", doc("session", start_datetime=f"{DAY}T11:00:00Z", end_datetime=f"{DAY}T11:20:00Z")))
    _legacy_events(path, vault, entries)
    with closing(open_samples(path)) as upgraded:
        for day in days:
            assert {k: v for k, v in values(upgraded, day).items() if k.startswith("workout_")} == {
                "workout_minutes": 60, "workout_calories": 100, "workout_distance": 600}
        assert values(upgraded)["session_minutes"] == 20
        assert values(upgraded)["session_count"] == 1
        assert upgraded.execute("SELECT count(*) FROM sample").fetchone()[0] == 365 * 3 + 2
    with closing(open_samples(path)) as upgraded:
        assert upgraded.execute("SELECT count(*) FROM sample").fetchone()[0] == 365 * 3 + 2


def test_upgrade_backfills_previously_declined_stress(tmp_path, vault):
    path = tmp_path / "legacy-stress.db"
    _legacy_events(path, vault, [("daily_activity", doc("activity", steps=123))])
    with closing(open_samples(path)) as upgraded:
        assert sync(CollectionClient(), upgraded, vault, days=180, scopes=["daily"]).status == "succeeded"
        client = CollectionClient()
        assert sync(client, upgraded, vault, days=180, scopes=["daily", "stress"]).status == "succeeded"
    expected = [
        ((TODAY - timedelta(days=180)).isoformat(), (TODAY - timedelta(days=90)).isoformat()),
        ((TODAY - timedelta(days=90)).isoformat(), DAY),
        (DAY, (TODAY + timedelta(days=1)).isoformat()),
    ]
    for collection in ("daily_stress", "daily_resilience"):
        assert [(start, end) for name, start, end in client.calls if name == collection] == expected


def test_hidden_tag_withholds_whole_record_before_matching(samples, vault, fake_ctx):
    yesterday = "2024-03-09"
    hidden = {"id": "hidden", "start_day": yesterday, "start_time": f"{yesterday}T06:00:00Z",
              "tag_type_code": "custom", "custom_name": "depression"}
    visible = {"id": "visible", "start_day": DAY, "tag_type_code": "tea"}
    assert sync(CollectionClient(enhanced_tag=[hidden, visible],
                                 daily_activity=[doc("a", day=yesterday, steps=20), doc("b", steps=50)]),
                samples, vault).status == "succeeded"
    fake_ctx.config["hidden_categories"] = ["mental_health"]
    trend = make_handler("caduceus_trend", fake_ctx)
    query = {"from": yesterday, "to": DAY}
    tags = json.loads(trend({"op": "tags", "metric": "steps", **query}))
    assert [tag["tag_type_code"] for tag in tags["tags"]] == ["tea"]
    assert tags["withheld"] == 1
    assert tags["comparison"]["tagged"] == {"mean": 50, "n": 1}
    assert tags["comparison"]["untagged"] == {"mean": 20, "n": 1}
    exact = json.loads(trend({"op": "tags", "tag": "custom", "metric": "steps", **query}))
    assert exact["tags"] == [] and exact["withheld"] == 1
    assert exact["comparison"]["tagged"]["n"] == 0
    scores = json.loads(trend({"op": "scores", **query}))
    assert scores["withheld"] == 1
    assert all(not day.get("tags") for day in scores["days"] if day["day"] == yesterday)
    records = json.loads(trend({"op": "oura", "collection": "enhanced_tag", **query}))
    assert records["records"] == [visible] and records["withheld"] == 1


def test_tag_word_checks_and_comparison(samples, vault, fake_ctx):
    yesterday = "2024-03-09"
    docs = [
        {"id": "visible", "start_day": DAY, "start_time": f"{DAY}T06:00:00Z",
         "tag_type_code": "tea", "custom_name": "evening"},
        {"id": "comment", "start_day": yesterday, "tag_type_code": "custom", "comment": "depression"},
        {"id": "hidden", "start_day": yesterday, "start_time": f"{yesterday}T06:00:00Z",
         "tag_type_code": "tag_generic_panic_disorder", "custom_name": "depression"},
    ]
    assert sync(CollectionClient(enhanced_tag=docs,
                                 tag=[doc("old", day=yesterday, timestamp=f"{yesterday}T06:00:00Z",
                                          tags=["depression"], text="depression")],
                                 session=[doc("session", type="depression", mood="depression")],
                                 workout=[doc("workout", activity="depression", label="depression")],
                                 daily_activity=[doc("a", day=yesterday, steps=20), doc("b", steps=50)]),
                samples, vault).status == "succeeded"
    fake_ctx.config["hidden_categories"] = ["mental_health"]
    trend = make_handler("caduceus_trend", fake_ctx)
    query = {"from": yesterday, "to": DAY}
    result = json.loads(trend({"op": "tags", "metric": "steps", **query}))
    assert all(text not in json.dumps(result) for text in ("depression", "panic_disorder"))
    assert result["withheld"] == 3
    assert [event["tag_type_code"] for event in result["tags"]] == ["tea"]
    assert result["comparison"]["tagged"] == {"mean": 50, "n": 1}
    assert result["comparison"]["untagged"] == {"mean": 20, "n": 1}
    assert result["comparison"]["difference"] == 30
    scores = json.loads(trend({"op": "scores", **query}))
    assert all(text not in json.dumps(scores) for text in ("depression", "panic_disorder"))
    assert scores["withheld"] == 3
    for collection in ("session", "workout"):
        result = json.loads(trend({"op": "oura", "collection": collection, **query}))
        assert result["records"] == [] and result["withheld"] == 1


@pytest.mark.parametrize(("collection", "record", "removed", "series_fields", "metric"), [
    ("daily_activity", doc("activity", met={"items": [1, 2]}, class_5_min="123"), {"met", "class_5_min"},
     (), "activity_average_met_minutes"),
    ("sleep", single_sleep(sleep_phase_5_min="11", sleep_phase_30_sec="111", app_sleep_phase_5_min="11",
                           movement_30_sec="000", heart_rate={"interval": 300, "items": [60]},
                           hrv={"interval": 300, "items": [42]}),
     {"sleep_phase_5_min", "sleep_phase_30_sec", "app_sleep_phase_5_min", "movement_30_sec"},
     ("heart_rate", "hrv"), "hrv_rmssd"),
    ("session", doc("session", heart_rate={"interval": 5, "items": [60]},
                    heart_rate_variability={"interval": 5, "items": [42]},
                    motion_count={"interval": 5, "items": [3]}), set(),
     ("heart_rate", "heart_rate_variability", "motion_count"), "session_minutes"),
])
def test_oura_omits_intervals_from_records(samples, vault, fake_ctx, collection, record, removed, series_fields, metric):
    assert sync(CollectionClient(**{collection: [record]}), samples, vault).status == "succeeded"
    trend = make_handler("caduceus_trend", fake_ctx)
    result = json.loads(trend({"op": "oura", "collection": collection}))
    returned, = result["records"]
    assert not removed.intersection(returned)
    assert all(returned[field] == {"interval": record[field]["interval"]} for field in series_fields)
    assert "op=series" in result["intervals_note"] and metric in result["intervals_note"]
    stored = samples.execute("SELECT record_json FROM oura_document WHERE collection=?", (collection,)).fetchone()[0]
    assert json.loads(stored) == record


def test_oura_pages_cap_utf8_json_and_resume_at_next_record(samples, vault, fake_ctx):
    docs = [doc("first", day="2024-03-09", detail="雪" * 8000), doc("second", detail="é" * 8000)]
    assert sync(CollectionClient(daily_activity=docs), samples, vault).status == "succeeded"
    trend = make_handler("caduceus_trend", fake_ctx)
    query = {"op": "oura", "collection": "daily_activity"}
    raw = trend(query)
    assert len(raw.encode("utf-8")) <= 32 * 1024
    first = json.loads(raw)
    assert first["records"] == docs[:1] and first["next_offset"] == 1
    raw = trend({**query, "offset": first["next_offset"]})
    assert len(raw.encode("utf-8")) <= 32 * 1024
    second = json.loads(raw)
    assert second["records"] == docs[1:] and second["next_offset"] is None


def test_oura_oversized_record_does_not_stall_pagination(samples, vault, fake_ctx):
    docs = [doc("oversized", day="2024-03-09", detail="a" * 32768), doc("small", steps=17)]
    assert sync(CollectionClient(daily_activity=docs), samples, vault).status == "succeeded"
    raw = make_handler("caduceus_trend", fake_ctx)({"op": "oura", "collection": "daily_activity"})
    assert len(raw.encode("utf-8")) <= 32 * 1024
    page = json.loads(raw)
    assert page["records"] == docs[1:] and page["oversized_records"] == 1 and page["next_offset"] is None


def test_oura_series_rows_use_only_sample_columns(samples, vault, fake_ctx):
    times = [f"{DAY}T00:0{i}:00Z" for i in range(3)]
    client = CollectionClient(
        heartrate=[{"timestamp": times[0], "bpm": 65, "source": "awake", "producer_timestamp": times[1]}],
        ring_battery_level=[{"timestamp": times[0], "level": 44, "charging": True, "in_charger": True},
                            {"timestamp": times[1], "level": 48, "in_charger": True},
                            {"timestamp": times[2], "level": 50, "producer_timestamp": times[1]}],
    )
    assert sync(client, samples, vault).status == "succeeded"
    assert samples.execute("SELECT 1 FROM sqlite_master WHERE name='oura_sample_detail'").fetchone() is None
    assert [row[0] for row in samples.execute("SELECT value_text FROM sample WHERE type='oura:ring_battery' "
                                              "ORDER BY start_utc")] == ["charging", "in_charger", ""]
    trend = make_handler("caduceus_trend", fake_ctx)
    heart = json.loads(trend({"op": "oura", "collection": "heartrate"}))
    assert heart["records"] == [{"timestamp": times[0], "bpm": 65, "source": "awake"}]
    battery = json.loads(trend({"op": "oura", "collection": "ring_battery_level"}))
    assert battery["records"] == [
        {"timestamp": times[0], "level": 44, "charging": True, "in_charger": False},
        {"timestamp": times[1], "level": 48, "charging": False, "in_charger": True},
        {"timestamp": times[2], "level": 50, "charging": False, "in_charger": False},
    ]


def test_disconnect_keeps_and_erase_removes_oura_rows(fake_ctx, vault, samples):
    store_token()
    client = CollectionClient(personal_info=[{"id": "account-a"}], daily_activity=[doc("activity", steps=10)],
                              heartrate=[{"timestamp": f"{DAY}T00:00:00Z", "source": "awake", "bpm": 67}],
                              ring_battery_level=[{"timestamp": f"{DAY}T00:00:00Z", "level": 80}])
    sync(client, samples, vault)
    assert "disconnected" in command(fake_ctx, "oura disconnect")
    assert "Skipped:" not in command(fake_ctx, "oura status")
    account = "SELECT value_json FROM settings WHERE key='oura_account_id'"
    assert json.loads(samples.execute(account).fetchone()[0]) == "account-a"
    tables = ("oura_cursor", "oura_document", "sample", "oura_heart_rate_range")
    for table in tables:
        assert samples.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    samples.close()
    vault.close()
    assert "Erased" in command(fake_ctx, "erase confirm")
    with closing(open_samples()) as fresh:
        assert fresh.execute(account).fetchone() is None
        for table in tables:
            assert fresh.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_day_metric_table_derives_every_field_and_matches_docs(samples, vault):
    import re
    from pathlib import Path

    from caduceus.health.oura_metrics import DAY_METRICS, NEW_METRICS, OTHER_METRICS

    table = Path(__file__).resolve().parents[1] / "docs" / "oura-fields.md"
    documented = {}
    for line in table.read_text().splitlines():
        if line.startswith("| `"):
            _, collection, _, metrics, _, _ = line.split("|")
            documented[collection.strip(" `")] = dict(re.findall(r"`([^\x60]+)` \(([^)]+)\)", metrics))
    assert set(documented) == set(oura.COLLECTIONS)
    legacy = {key: set(fields) for key, fields in oura._DAY_FIELDS.items()}
    legacy["sleep"].add("sleep_hours")
    fixtures, expected = {}, {}
    for collection in oura.COLLECTIONS:
        entries = DAY_METRICS.get(collection, ())
        names = {name for name, *_ in (*entries, *OTHER_METRICS.get(collection, ()))}
        assert set(documented[collection]) == names | legacy.get(collection, set())
        assert all(trends.METRICS[name][1] == unit for name, unit in documented[collection].items())
        if not entries:
            continue
        document = single_sleep(seconds=120) if collection == "sleep" else doc(collection)
        for name, unit, field in entries:
            expected[name] = (2 if unit == "min" else 120, unit, f"oura:{name}")
            key, dot, subkey = field.partition(".")
            if dot:
                document.setdefault(key, {})[subkey] = 120
            else:
                document[key] = 120
        fixtures[collection] = [document]
    assert set(expected) == {name for name in NEW_METRICS if name not in
                             {item[0] for entries in OTHER_METRICS.values() for item in entries}}
    assert sync(CollectionClient(**fixtures), samples, vault).status == "succeeded"
    for name, (value, unit, kind) in expected.items():
        assert values(samples)[name] == value
        assert samples.execute("SELECT unit FROM sample WHERE type=?", (kind,)).fetchone()[0] == unit


def test_battery_is_excluded_from_brief_and_session_plan(samples, vault, fake_ctx, tmp_path):
    from caduceus.brief import write_brief
    from caduceus.ops import capture_tool, policy_for

    client = CollectionClient(
        ring_battery_level=[{"timestamp": f"{DAY}T00:00:00Z", "level": 44}],
        daily_activity=[doc("activity", steps=1234)],
    )
    assert sync(client, samples, vault).status == "succeeded"
    assert values(samples)["ring_battery"] == 44
    assert "ring_battery" not in json.dumps(trends.daily_check(samples, today=TODAY))
    brief = write_brief(vault, samples, tmp_path, policy=policy_for(fake_ctx), today=TODAY).read_text()
    assert "Steps" in brief and "battery" not in brief.lower()
    plan = capture_tool(fake_ctx, {"op": "session_plan"})
    assert "own_numbers" in json.dumps(plan) and "battery" not in json.dumps(plan).lower()


def test_session_plan_counts_only_legacy_metrics(samples, vault, fake_ctx):
    client = CollectionClient(
        daily_activity=[doc("activity", steps=1234, total_calories=1800)],
        daily_sleep=[doc("score", score=80, contributors={"efficiency": 99})],
        heartrate=[{"timestamp": f"{DAY}T00:00:00Z", "bpm": 60}],
        ring_battery_level=[{"timestamp": f"{DAY}T00:00:00Z", "level": 44}],
    )
    assert sync(client, samples, vault).status == "succeeded"
    assert set(values(samples)) == {"steps", "activity_total_calories", "sleep_score", "sleep_efficiency",
                                    "heart_rate_oura", "ring_battery"}
    capture = make_handler("caduceus_capture", fake_ctx)
    own_numbers = json.loads(capture({"op": "session_plan", "max_items": 25}))["areas"][0]
    assert [row["metric"] for row in own_numbers["items"]] == ["sleep_score", "steps"]
    assert own_numbers["more"] == 0
    own_numbers = json.loads(capture({"op": "session_plan", "max_items": 1}))["areas"][0]
    assert len(own_numbers["items"]) == 1 and own_numbers["more"] == 1


def test_empty_recorded_scopes_try_all_collections(fake_ctx, monkeypatch):
    from caduceus.health import oura_auth

    store_token(scope="")
    fake_ctx.config.update(oura_backfill_days=1, oura_client_id="app-1")
    requests, refreshes = [], []

    def token_reply(request, **_):
        refreshes.append(request.full_url)
        return reply({"access_token": "at-2", "refresh_token": "rt-2", "expires_in": 3600,
                      "scope": "extapi:daily"})

    def opener(request, **_):
        name = request.full_url.split("?")[0].rsplit("/", 1)[-1]
        requests.append(name)
        if oura._COLLECTION_SCOPES[name] == "daily":
            return reply({"data": []})
        raise error(401)

    monkeypatch.setenv("OURA_CLIENT_SECRET", "synthetic-client-secret")
    real_access = oura_auth.access_token
    client_class = oura.OuraClient
    monkeypatch.setattr(oura_auth, "access_token", lambda ctx, **kw: real_access(ctx, opener=token_reply, **kw))
    monkeypatch.setattr(oura, "OuraClient", lambda provider: client_class(provider, opener=opener))
    result = json.loads(make_handler("caduceus_capture", fake_ctx)({"op": "sync", "source": "oura"}))
    assert result["status"] == "succeeded"
    assert set(requests) == set(oura.COLLECTIONS)
    assert set(result["counts"]["collections_read"]) == {name for name in oura.COLLECTIONS
                                                          if oura._COLLECTION_SCOPES[name] == "daily"}
    assert set(result["counts"]["collections_skipped"].values()) == {"not allowed by Oura"}
    assert len(refreshes) == 1 and oura_auth.status()["scopes"] == ["daily"]


def test_late_window_failure_does_not_consume_cursor(samples, vault):
    class FailSecondWindow(CollectionClient):
        def list(self, collection, first, last):
            docs = super().list(collection, first, last)
            if collection == "daily_activity" and first == "2024-03-08":
                raise oura.OuraError("synthetic transport issue")
            return docs

    starts = {"daily_activity": "2023-12-09", "daily_sleep": "2023-12-09"}
    with write_txn(samples):
        samples.executemany("INSERT INTO oura_cursor VALUES (?,?,'synthetic')", starts.items())
    client = FailSecondWindow(daily_activity=[doc("old", day="2023-12-28", steps=42)])
    result = sync(client, samples, vault, scopes=["daily"])
    assert result.status == "failed" and result.counts["windows_failed"] == 1
    assert cursors(samples)["daily_activity"] == starts["daily_activity"]
    assert cursors(samples)["daily_sleep"] == "2024-03-08"
    assert values(samples, "2023-12-28")["steps"] == 42


def test_email_scope_is_filtered_even_if_configured():
    from caduceus.health import oura_auth

    assert oura_auth._scopes("daily email personal") == ["daily", "personal"]
    assert oura_auth._scopes("extapi:email extapi:session", granted=True) == ["session"]


def test_event_requests_have_a_spare_day_each_side():
    from datetime import date, timedelta as td
    first, last = date(2026, 3, 10), date(2026, 3, 20)
    for collection in ("enhanced_tag", "tag", "session", "workout"):
        assert oura._request_bounds(collection, first, last, td(hours=7)) == ("2026-03-09", "2026-03-22")
    assert oura._request_bounds("daily_sleep", first, last, td(hours=7)) == ("2026-03-10", "2026-03-21")
    assert oura._request_bounds("sleep", first, last, td(hours=7)) == ("2026-03-09", "2026-03-21")
