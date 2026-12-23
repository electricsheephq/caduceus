"""Oura answers match Oura: accounts, late data, deletions. A stand-in Oura service; no network."""
import io
import json
import time as clock
from datetime import date, datetime, timedelta, timezone
from threading import Event, Thread
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from caduceus import ops
from caduceus.core import jobs, sources
from caduceus.health import oura, oura_auth, oura_ext, oura_metrics, signals

DAY = timedelta(days=1)
MARCH = date(2026, 3, 8)


def score(day, value):
    return {"id": f"score-{day}", "day": str(day), "score": value}


def workout(ident, day, minutes):
    return {"id": ident, "day": str(day), "start_datetime": f"{day}T10:00:00+00:00",
            "end_datetime": f"{day}T10:{minutes:02d}:00+00:00", "calories": 100}


def night(ident, day, hours, hrv, **fields):
    return {"id": ident, "day": str(day), "type": "long_sleep", "bedtime_start": f"{day}T00:00:00+00:00",
            "bedtime_end": f"{day}T{hours:02d}:00:00+00:00", "total_sleep_duration": hours * 3600,
            "average_hrv": hrv, "lowest_heart_rate": hrv, "average_breath": hrv, **fields}


class Oura:
    """One stand-in account at a time. ``records`` is what Oura holds now; a sync reads it at ``today`` noon UTC."""

    def __init__(self, ctx, monkeypatch):
        self.ctx, self.today, self.minutes, self.person = ctx, MARCH, 0, "person-a"
        self.records, self.failing, self.requests = {}, {}, []
        service = self

        class Day(date):
            @classmethod
            def today(cls):
                return date.fromisoformat(str(service.today))

        class Moment(datetime):
            @classmethod
            def now(cls, tz=None):
                noon = datetime(service.today.year, service.today.month, service.today.day, 12, service.minutes, tzinfo=timezone.utc)
                return noon.astimezone(tz) if tz else noon.replace(tzinfo=None)

        for module in (ops, oura, sources, signals):
            monkeypatch.setattr(module, "datetime", Moment)
        for module in (ops, signals):
            monkeypatch.setattr(module, "date", Day)
        monkeypatch.setattr(oura, "open_request", self.reply)
        monkeypatch.setattr(oura_auth, "open_request", self.reply)
        self.waits = []
        monkeypatch.setitem(oura.OuraClient.__init__.__kwdefaults__, "sleep", self.waits.append)
        ctx.config["oura_backfill_days"] = 7
        self.connect()

    def connect(self, access="token", **fields):
        oura_auth.save_token({"access_token": access, "refresh_token": "refresh", "expires_at": clock.time() + 86400,
                              "scope": " ".join(oura_auth.DEFAULTS["oura_scopes"]), **fields})

    def reply(self, request, *, timeout=None):
        parts = urlsplit(request.full_url)
        name, query = parts.path.rsplit("/", 1)[-1], {key: value[0] for key, value in parse_qs(parts.query).items()}
        self.requests.append((name, query))
        if name == "token":
            return io.BytesIO(json.dumps({"access_token": "new", "refresh_token": "refresh", "expires_in": 86400}).encode())
        if self.failing.get(name) == "timeout":
            raise TimeoutError
        if name in self.failing:
            status = self.failing[name] if isinstance(self.failing[name], int) else self.failing[name].pop(0)
            if status != 200:
                raise HTTPError(request.full_url, status, "stand-in", {"Retry-After": "3"}, None)
        if name == "personal_info":
            return io.BytesIO(json.dumps({"id": self.person}).encode())
        low, high = (query.get("start_date") or query.get("start_datetime") or "",
                     query.get("end_date") or query.get("end_datetime") or "9")
        rows = [row for row in self.records.get(name, ())
                if not low or low <= (row.get("day") or row.get("start_day") or row.get("timestamp", ""))[:10] <= high]
        return io.BytesIO(json.dumps({"data": rows}).encode())

    def sync(self, today=None):
        self.today = today or self.today
        result = ops.capture_tool(self.ctx, {"op": "sync", "source": "oura"})
        assert jobs.join("oura-ext", timeout=30)
        return result

    def ask(self, op, **args):
        return ops.trend_tool(self.ctx, {"op": op, **args})

    def values(self, metric):
        return {point["day"]: point["value"] for point in self.ask("series", metric=metric, bucket="day")["points"]}


@pytest.fixture
def ring(fake_ctx, monkeypatch):
    return Oura(fake_ctx, monkeypatch)


def test_late_data_within_two_weeks_still_arrives(ring):
    ring.records = {"daily_sleep": [score(MARCH, 80)]}
    ring.sync()
    ring.sync(MARCH + 5 * DAY)
    ring.records = {"daily_sleep": [score(MARCH, 55), score(MARCH + DAY, 81)], "workout": [workout("w", MARCH, 20)]}
    assert ring.sync(MARCH + 10 * DAY)["status"] == "succeeded"
    assert ring.values("sleep_score") == {str(MARCH): 55, str(MARCH + DAY): 81}
    assert ring.values("workout_minutes") == {str(MARCH): 20}


def test_a_permission_approved_later_fills_two_weeks(ring):
    ring.records = {"daily_stress": [{"id": "s", "day": str(MARCH), "stress_high": 600}]}
    ring.connect(scope="daily personal")
    ring.sync()
    ring.sync(MARCH + 9 * DAY)
    ring.connect()
    ring.sync(MARCH + 10 * DAY)
    assert ring.values("stress_high_minutes") == {str(MARCH): 10}


@pytest.mark.parametrize("expired", [False, True])
def test_another_account_changes_nothing(ring, monkeypatch, expired):
    monkeypatch.setenv("OURA_CLIENT_SECRET", "fixture-secret")
    ring.records = {"daily_sleep": [score(MARCH, 80)], "workout": [workout("a", MARCH, 20)],
                    "session": [workout("sa", MARCH, 5)]}
    ring.sync()
    ring.person = "person-b"
    ring.records = {"daily_sleep": [{**score(MARCH, 11), "id": "b"}], "workout": [workout("b", MARCH, 50)],
                    "session": [workout("sb", MARCH, 50)]}
    ring.connect(**({"expires_at": 0} if expired else {}))
    ring.ctx.config.update(oura_client_id="app")
    ring.requests.clear()
    reply = ring.sync(MARCH + DAY)
    assert reply["status"] == "failed"
    assert "different Oura account" in reply["warnings"][0] and "/caduceus erase" in reply["warnings"][0]
    assert "The last sync of" in ring.ask("series", metric="sleep_score", bucket="day")["notes"][0]
    assert [name for name, _ in ring.requests] == (["token"] if expired else []) + ["personal_info"]
    assert ring.values("sleep_score") == {str(MARCH): 80}
    assert ring.values("workout_minutes") == {str(MARCH): 20}
    assert ring.values("session_minutes") == {str(MARCH): 5}
    ring.person = "person-a"
    assert ring.sync()["status"] == "succeeded"


def test_an_unknown_account_syncs_as_before(ring):
    ring.sync()
    ring.failing = {"personal_info": 403}
    ring.records = {"daily_sleep": [score(MARCH, 80)]}
    assert ring.sync()["status"] == "succeeded"
    assert ring.values("sleep_score") == {str(MARCH): 80}


NIGHT = ("hrv_rmssd_sleep", "lowest_heart_rate_sleep", "breath_rate_sleep")


def test_a_deleted_workout_stops_counting_and_the_answer_says_so(ring):
    ring.records = {"workout": [workout("gone", MARCH, 30), workout("kept", MARCH, 10)]}
    ring.sync()
    ring.records["workout"].pop(0)
    ring.sync(MARCH + DAY)
    assert ring.values("workout_minutes") == {str(MARCH): 10}
    assert ring.values("workout_calories") == {str(MARCH): 100}
    assert [row["id"] for row in ring.ask("oura", collection="workout")["records"]] == ["kept"]
    note = f"1 workout on {MARCH} left out: Oura's latest sync no longer returned it."
    dates = {"from": str(MARCH - DAY), "to": str(MARCH + DAY)}
    for answer in (ring.ask("series", metric="workout_minutes"), ring.ask("oura", collection="workout"),
                   ring.ask("compare", metric="workout_minutes", pivot=str(MARCH)), ring.ask("metrics"),
                   ring.ask("tags", metric="workout_minutes", **dates)):
        assert answer["notes"] == [note]
    for answer in (ring.ask("series", metric="workout_minutes", start=str(MARCH + DAY)), ring.ask("tags", **dates),
                   ring.ask("series", metric="night_latency"), ring.ask("oura", collection="sleep")):
        assert "notes" not in answer


def test_the_note_counts_every_workout_left_out(ring):
    ring.records = {"workout": [workout(f"w{n}", MARCH - n * DAY, 30) for n in range(5)]}
    ring.sync()
    del ring.records["workout"][1:4]
    ring.sync(MARCH + DAY)
    assert ring.ask("series", metric="workout_minutes")["notes"] == [
        f"3 workouts between {MARCH - 3 * DAY} and {MARCH - DAY} left out: Oura's latest sync no longer returned them."]


def test_the_note_does_not_mention_a_hidden_workout(ring):
    ring.records = {"workout": [{**workout("w0", MARCH - DAY, 30), "label": "for my anxiety"}, workout("w1", MARCH, 30)]}
    ring.sync()
    del ring.records["workout"][0]
    ring.sync(MARCH + DAY)
    assert str(MARCH - DAY) in ring.ask("oura", collection="workout")["notes"][0]
    ring.ctx.config["hidden_categories"] = ["mental_health"]
    listed = ring.ask("oura", collection="workout")
    assert "notes" not in listed and str(MARCH - DAY) not in str(listed)


def test_a_night_marked_deleted_leaves_no_readings(ring):
    ring.records = {"sleep": [night("gone", MARCH, 8, 40)]}
    ring.sync()
    ring.records = {"sleep": [night("gone", MARCH, 8, 40, type="deleted")]}
    ring.sync(MARCH + DAY)
    for metric in (*NIGHT, "sleep_hours", "night_total_sleep_duration"):
        assert ring.values(metric) == {}
    result = ring.ask("series", metric="hrv_rmssd_sleep")
    assert "data_range" not in result
    recovery = ring.ask("recovery", days=7)["contributors"]
    assert next(row["value"] for row in recovery if row["signal"] == "resting_heart_rate") is None


def test_a_rest_beside_a_deleted_night_does_not_keep_its_readings(ring):
    ring.records = {"sleep": [night("gone", MARCH, 8, 40), night("rest", MARCH, 1, 90, type="rest")]}
    ring.sync()
    ring.records = {"sleep": [night("gone", MARCH, 8, 40, type="deleted"), night("rest", MARCH, 1, 90, type="rest")]}
    ring.sync(MARCH + DAY)
    assert all(ring.values(metric) == {} for metric in (*NIGHT, "sleep_hours"))


def test_a_rescored_night_replaces_the_one_marked_deleted(ring):
    ring.records = {"sleep": [night("old", MARCH, 8, 40)]}
    ring.sync()
    ring.records = {"sleep": [night("old", MARCH, 8, 40, type="deleted"), night("new", MARCH, 5, 60)]}
    ring.sync(MARCH + DAY)
    assert ring.values("night_total_sleep_duration") == {str(MARCH): 300}
    assert all(ring.values(metric) == {str(MARCH): 60} for metric in NIGHT)


@pytest.mark.parametrize("later", [[], [night("next", MARCH + DAY, 7, 50)]])
def test_a_night_that_only_stops_coming_back_stays(ring, later):
    ring.records = {"sleep": [night("n", MARCH, 8, 40)]}
    ring.sync()
    ring.records = {"sleep": later}
    ring.sync(MARCH + DAY)
    assert ring.values("hrv_rmssd_sleep")[str(MARCH)] == 40
    assert ring.values("night_total_sleep_duration")[str(MARCH)] == 480


def test_oura_may_filter_workouts_by_their_utc_start(ring):
    """Training at 06:00 in +07:00 starts the day before in UTC, so a window's first day comes back incomplete."""
    reply = ring.reply

    def by_utc_day(request, *, timeout=None):
        if "/workout?" not in request.full_url:
            return reply(request, timeout=timeout)
        query = {key: value[0] for key, value in parse_qs(urlsplit(request.full_url).query).items()}
        rows = [row for row in ring.records["workout"]
                if query["start_date"] <= str(date.fromisoformat(row["day"]) - DAY) <= query["end_date"]]
        return io.BytesIO(json.dumps({"data": rows}).encode())

    oura.open_request = by_utc_day  # the fixture restores it
    ring.records = {"workout": []}
    for index in range(18):
        ring.records["workout"].append({**workout(f"w{index}", MARCH + index * DAY, 30),
                                        "start_datetime": f"{MARCH + index * DAY}T06:00:00+07:00",
                                        "end_datetime": f"{MARCH + index * DAY}T06:30:00+07:00"})
        ring.sync(MARCH + index * DAY)
    assert len(ring.values("workout_minutes")) == 18


@pytest.mark.parametrize("doubt", ["old-parser", "long-window", "five-minutes"])
def test_a_run_that_proves_too_little_hides_nothing(ring, vault, doubt):
    ring.records = {"workout": [workout("w", MARCH, 30), workout("x", MARCH - DAY, 10)]}
    ring.sync(MARCH + DAY)
    ring.records["workout"].pop(0)
    ring.minutes = 5
    ring.sync(MARCH + (100 if doubt == "long-window" else 1) * DAY)
    if doubt == "old-parser":
        ring.minutes = 0
        ring.sync(MARCH + 2 * DAY)
        assert str(MARCH) not in ring.values("workout_minutes")
        vault.execute("UPDATE import_run SET parser_version='2'")
        vault.commit()
    assert ring.values("workout_minutes")[str(MARCH)] == 30


def test_a_sync_that_ends_during_an_answer_hides_nothing(ring):
    ring.records = {"workout": [workout("w", MARCH, 30)]}
    ring.sync()
    with oura_ext.read_samples() as snapshot:
        before = oura_metrics.points(snapshot, "workout_minutes")
        ring.sync(MARCH + DAY)
        assert oura_metrics.points(snapshot, "workout_minutes") == before != []


@pytest.mark.parametrize("doubt", ["empty", "failed", "skipped", "unapproved"])
def test_a_read_in_doubt_hides_nothing(ring, doubt):
    ring.records = {"workout": [workout("w", MARCH, 30)], "sleep": [night("n", MARCH, 8, 40)]}
    ring.sync()
    ring.records = {"workout": [workout("x", MARCH + DAY, 10)], "sleep": [night("m", MARCH + DAY, 7, 50)]}
    if doubt == "empty":
        ring.records["workout"] = []
    elif doubt == "failed":
        ring.failing = {"daily_spo2": 404}
    elif doubt == "skipped":
        ring.records["workout"].append({"day": str(MARCH), "calories": 1})
    else:
        ring.connect(scope="personal stress")
    ring.sync(MARCH + DAY)
    assert ring.values("workout_minutes")[str(MARCH)] == 30
    if doubt == "unapproved":
        assert ring.values("hrv_rmssd_sleep") == {str(MARCH): 40}


def test_records_older_than_the_reread_stay(ring):
    ring.records = {"workout": [workout("old", MARCH, 30)]}
    ring.sync()
    ring.sync(MARCH + DAY)
    ring.records = {"workout": [workout("new", MARCH + 30 * DAY, 10)]}
    ring.sync(MARCH + 16 * DAY)
    ring.sync(MARCH + 31 * DAY)
    assert ring.values("workout_minutes") == {str(MARCH): 30, str(MARCH + 30 * DAY): 10}


def test_a_clock_set_back_hides_nothing(ring):
    ring.records = {"workout": [workout("w", MARCH, 30)]}
    ring.sync(MARCH + 5 * DAY)
    ring.failing = {"daily_spo2": 404}
    ring.sync(MARCH + DAY)
    assert ring.values("workout_minutes") == {str(MARCH): 30}


def test_heart_rate_uploaded_late_for_an_earlier_hour(ring):
    def reading(day, hour, bpm):
        return {"timestamp": f"{day}T{hour:02d}:00:00+00:00", "bpm": bpm}

    ring.records = {"heartrate": [reading(MARCH, 8, 60)]}
    ring.sync()
    ring.records["heartrate"] += [reading(MARCH - DAY, 20, 100), reading(MARCH + 10 * DAY, 8, 70)]
    ring.sync(MARCH + 10 * DAY)
    assert ring.values("heart_rate_oura") == {str(MARCH - DAY): 100, str(MARCH): 60, str(MARCH + 10 * DAY): 70}


def test_rest_mode_longer_than_a_week_ends(ring):
    rest = {"id": "rest", "start_day": str(MARCH), "end_day": None, "start_time": None, "end_time": None, "episodes": []}
    ring.records = {"rest_mode_period": [rest]}
    for day in range(16):
        if day == 10:
            rest["end_day"] = str(MARCH + 9 * DAY)
        ring.sync(MARCH + day * DAY)
    days = ring.ask(op="scores", **{"from": str(MARCH), "to": str(MARCH + 15 * DAY)})["days"]
    assert [row["day"] for row in days if row.get("rest_mode")] == [str(MARCH + index * DAY) for index in range(10)]


def test_a_tag_that_ends_weeks_later_gets_its_end(ring):
    tag = {"id": "sick", "tag_type_code": "tag_generic_sick", "start_day": str(MARCH), "end_day": None,
           "start_time": f"{MARCH}T08:00:00+00:00", "end_time": None, "custom_name": None, "comment": None}
    ring.records = {"enhanced_tag": [tag]}
    for day in range(14):
        if day == 12:
            tag["end_day"], tag["end_time"] = str(MARCH + 11 * DAY), f"{MARCH + 11 * DAY}T20:00:00+00:00"
        ring.sync(MARCH + day * DAY)
    tags = ring.ask(op="tags", **{"from": str(MARCH), "to": str(MARCH + 13 * DAY)})["tags"]
    assert [(row["start_day"], row["end_day"]) for row in tags] == [(str(MARCH), str(MARCH + 11 * DAY))]


def test_records_dated_tomorrow_are_counted_and_named(ring):
    ring.ctx.config["checkin_signal"] = True
    ring.records = {"sleep": [night("n", MARCH + DAY, 7, 50)], "daily_sleep": [score(MARCH + DAY, 80)]}
    reply = ring.sync()
    assert reply["status"] == "succeeded"
    assert [text for text in reply["warnings"] if "dated after today" in text and ": 2." in text]
    assert "date: 2." in ring.ask("checkin")["reason"]
    assert ring.values("sleep_score") == {}
    ring.today = MARCH + 3 * DAY
    assert ring.ask("checkin")["reason"] == "no fresh night"
    assert not [text for text in ring.sync()["warnings"] if "dated after today" in text]
    assert ring.values("sleep_score") == {str(MARCH + DAY): 80}
    assert ring.ask("checkin")["reason"] == "no fresh night"


def test_a_busy_oura_is_asked_again(ring):
    ring.records = {"session": [workout("s", MARCH, 20)],
                    "heartrate": [{"timestamp": f"{MARCH}T08:00:00+00:00", "bpm": 60}]}
    ring.failing = {"session": [429, 503, 200], "heartrate": [429, 200, 200]}
    ring.sync()
    assert ring.waits == [3, 3, 6]  # heart rate comes first; Oura's own wait for 429, the core client's for 5xx
    assert ring.values("session_minutes") == {str(MARCH): 20}
    assert ring.values("heart_rate_oura") == {str(MARCH): 60}
    assert "could not read" not in str(ring.ask("series", metric="session_minutes"))


def test_an_answer_names_a_failed_read(ring):
    ring.failing = {"session": 503, "tag": 403}
    ring.sync()
    assert ring.waits == [2, 6]  # a refusal is not repeated
    for answer in (ring.ask("series", metric="session_minutes"), ring.ask("oura", collection="session")):
        assert answer["notes"] == ["The last Oura sync could not read session, so data may be missing."]
    assert "tag" in ring.ask("tags")["notes"][0]
    assert "notes" not in ring.ask("series", metric="heart_rate_oura")
    assert "notes" not in ring.ask("series", metric="workout_minutes")
    ring.failing = {}
    ring.sync()
    assert "notes" not in ring.ask("oura", collection="session")


def test_a_retry_never_waits_past_the_time_limit(ring, monkeypatch):
    monkeypatch.setattr(oura_ext, "RUN_SECONDS", 2.5)
    ring.failing = {"session": 429}
    ring.sync()
    assert ring.waits == []
    assert ring.ask("oura", collection="session")["notes"]


@pytest.mark.parametrize("stop", ["deadline", "expired"])
def test_collections_the_pass_never_reached_are_named(ring, monkeypatch, stop):
    ring.connect(scope="daily heartrate session personal")
    if stop == "deadline":
        monkeypatch.setattr(oura_ext, "RUN_SECONDS", 0)
    else:
        ring.connect(scope="daily heartrate session personal", expires_at=clock.time() + 200)
    ring.sync()
    for metric in ("heart_rate_oura", "session_minutes"):
        assert "could not read" in ring.ask("series", metric=metric)["notes"][0]
    assert "notes" not in ring.ask("oura", collection="tag")  # not approved, so never asked for


def test_erase_waits_for_the_account_check(ring, monkeypatch):
    monkeypatch.setenv("OURA_CLIENT_SECRET", "fixture-secret")
    ring.ctx.config["oura_client_id"] = "app"
    ring.sync()
    ring.connect(expires_at=0)
    refreshing, release, reply = Event(), Event(), ring.reply

    def slow_refresh(request, *, timeout=None):
        if request.full_url.endswith("/token"):
            refreshing.set()
            release.wait(10)
        return reply(request, timeout=timeout)

    oura_auth.open_request = slow_refresh  # the fixture restores it
    sync = Thread(target=ring.sync)
    sync.start()
    try:
        assert refreshing.wait(10)
        assert "still running" in ops._erase(ring.ctx, True)
    finally:
        release.set()
        sync.join(20)
    assert oura_auth.load_token()["access_token"] == "new"


def test_another_account_on_a_vault_from_060(ring, samples):
    """0.6.0 stored personal_info with the core records; opening its vault copies the account id."""
    samples.execute("DELETE FROM oura_ext_state")
    samples.execute("INSERT INTO oura_document(source_id,collection,document_id,day,record_json,fetched_at) "
                    "VALUES (1,'personal_info','person-a',NULL,'{\"id\": \"person-a\"}','2026-03-01T00:00:00+00:00')")
    samples.commit()
    ring.person = "person-b"
    ring.records = {"daily_sleep": [score(MARCH, 11)]}
    assert "different Oura account" in ring.sync()["warnings"][0]
    assert ring.values("sleep_score") == {}
    ring.person = "person-a"
    assert ring.sync()["status"] == "succeeded"


@pytest.mark.parametrize("failure", [429, 503, "timeout"])
def test_an_account_that_cannot_be_checked_is_not_synced(ring, failure):
    ring.failing = {"personal_info": failure}
    ring.records = {"daily_sleep": [score(MARCH, 80)]}
    assert ring.sync()["status"] == "succeeded"  # nothing stored yet to compare with
    ring.failing = {}
    ring.sync()
    ring.failing, ring.person = {"personal_info": failure}, "person-b"
    ring.records = {"daily_sleep": [score(MARCH, 11)]}
    reply = ring.sync(MARCH + DAY)
    assert reply["status"] == "failed"
    assert "could not be checked" in reply["warnings"][0] and "later" in reply["warnings"][0]
    assert ring.values("sleep_score") == {str(MARCH): 80}
    note, = ring.ask("series", metric="sleep_score", bucket="day")["notes"]
    assert "The last sync of" in note and "failed" in note
    ring.failing, ring.person = {}, "person-a"
    assert ring.sync(MARCH + DAY)["status"] == "succeeded"
    assert "notes" not in ring.ask("series", metric="sleep_score", bucket="day")


def test_a_refused_client_secret_is_named(ring, monkeypatch):
    monkeypatch.setenv("OURA_CLIENT_SECRET", "fixture-secret")
    ring.sync()
    ring.connect(expires_at=0)
    ring.ctx.config.update(oura_client_id="app")
    reply = ring.reply

    def refuse(request, *, timeout=None):
        if request.full_url.endswith("/token"):
            raise HTTPError(request.full_url, 401, "Unauthorized", {}, io.BytesIO(b"{}"))
        return reply(request, timeout=timeout)

    monkeypatch.setattr(oura_auth, "open_request", refuse)
    result = ring.sync(MARCH + DAY)
    assert result["status"] == "failed" and "Check the Oura app settings" in result["warnings"][0]
