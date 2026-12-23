"""Oura answers match Oura: accounts, late data, deletions. A stand-in Oura service; no network."""
import io
import json
import time as clock
from datetime import date, datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from caduceus import ops
from caduceus.core import jobs, sources
from caduceus.health import oura, oura_auth, oura_ext, signals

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
        self.ctx, self.today, self.person = ctx, MARCH, "person-a"
        self.records, self.failing, self.requests, self.accepted = {}, {}, [], None
        service = self

        class Day(date):
            @classmethod
            def today(cls):
                return date.fromisoformat(str(service.today))

        class Moment(datetime):
            @classmethod
            def now(cls, tz=None):
                noon = datetime(service.today.year, service.today.month, service.today.day, 12, tzinfo=timezone.utc)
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
        if name in self.failing:
            status = self.failing[name] if isinstance(self.failing[name], int) else self.failing[name].pop(0)
            if status != 200:
                raise HTTPError(request.full_url, status, "stand-in", {"Retry-After": "3"}, None)
        if name == "personal_info":
            return io.BytesIO(json.dumps({"id": self.person}).encode())
        low, high = (query.get("start_date") or query.get("start_datetime") or "",
                     query.get("end_date") or query.get("end_datetime") or "9")
        rows = [row for row in self.records.get(name, ())
                if not low or low <= (row.get("day") or row.get("timestamp", ""))[:10] <= high]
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
    assert "different Oura account" in reply["error"] and "/caduceus erase" in reply["error"]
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


def test_a_deleted_workout_stops_counting(ring):
    ring.records = {"workout": [workout("gone", MARCH, 30), workout("kept", MARCH, 10)]}
    ring.sync()
    ring.records["workout"].pop(0)
    ring.sync(MARCH + DAY)
    assert ring.values("workout_minutes") == {str(MARCH): 10}
    assert ring.values("workout_calories") == {str(MARCH): 100}
    assert [row["id"] for row in ring.ask("oura", collection="workout")["records"]] == ["kept"]


def test_a_rescored_night_replaces_the_old_one(ring):
    ring.records = {"sleep": [night("old", MARCH, 8, 40)]}
    ring.sync()
    ring.records = {"sleep": [night("new", MARCH, 5, 60)]}
    ring.sync(MARCH + DAY)
    assert ring.values("night_total_sleep_duration") == {str(MARCH): 300}
    assert ring.values("sleep_hours") == {str(MARCH): 5}
    assert all(ring.values(metric) == {str(MARCH): 60} for metric in NIGHT)
    assert [row["id"] for row in ring.ask("oura", collection="sleep")["records"]] == ["new"]
    recovery = ring.ask("recovery", days=7)["contributors"]
    assert next(row["value"] for row in recovery if row["signal"] == "resting_heart_rate") == 60


@pytest.mark.parametrize("left", ["other-night", "no-night", "marked-deleted"])
def test_a_deleted_night_leaves_no_readings(ring, left):
    ring.records = {"sleep": [night("gone", MARCH, 8, 40)]}
    ring.sync()
    ring.records = {"other-night": {"sleep": [night("next", MARCH + DAY, 7, 50)]}, "no-night": {},
                    "marked-deleted": {"sleep": [night("gone", MARCH, 8, 40, type="deleted")]}}[left]
    ring.sync(MARCH + DAY)
    expected = {str(MARCH + DAY): 50} if left == "other-night" else {}
    assert ring.values("sleep_hours").keys() == expected.keys()
    assert all(ring.values(metric) == expected for metric in NIGHT)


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
    assert "notes" not in ring.ask("series", metric="session_minutes")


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
