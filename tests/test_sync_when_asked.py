"""``refresh_after_hours``: a question about recent days syncs first, and says what it could not include."""
import json
import threading
import time
from datetime import UTC, date, datetime, timedelta

import pytest

from caduceus import fresh, tools
from caduceus.core import jobs
from caduceus.core.db import open_samples, open_vault
from caduceus.health import conduit, eva01, oura, oura_auth, trends

TODAY = date.today()
YESTERDAY = TODAY - timedelta(days=1)


def night(day, hours):
    return {"id": f"night-{day}", "day": str(day), "type": "long_sleep", "bedtime_start": f"{day}T00:00:00+00:00",
            "bedtime_end": f"{day}T{hours:02d}:00:00+00:00", "total_sleep_duration": hours * 3600, "average_hrv": 50,
            "lowest_heart_rate": 50, "average_breath": 14}


class World:
    """One Oura account and one phone that answers only the main conversation."""

    def __init__(self, ctx):
        self.ctx, self.nights, self.steps, self.asked, self.phone_asked = ctx, [night(YESTERDAY, 7)], {str(YESTERDAY): 9000}, 0, 0
        self.down, self.gate, self.cut, self.shares, self.heart = False, None, False, True, []
        self.sleep, self.phones, self.sent = [], ["d"], {}

    def oura(self, request, *, timeout=None):
        import io
        from urllib.parse import parse_qs, urlsplit

        self.asked += 1
        if self.gate:
            self.gate.wait(30)
        if self.down:
            raise OSError("invented outage")
        parts = urlsplit(request.full_url)
        name, query = parts.path.rsplit("/", 1)[1], parse_qs(parts.query)
        if name == "personal_info":
            return io.BytesIO(b'{"id": "invented"}')
        rows = [n for n in self.nights if query["start_date"][0] <= n["day"] <= query["end_date"][0]] if name == "sleep" else []
        if name == "heartrate":
            rows = self.heart
        return io.BytesIO(json.dumps({"data": rows, "next_token": None}).encode())

    def phone(self, args, session_id=None, **_kw):
        self.phone_asked += 1
        if session_id != "main":
            return json.dumps({"ok": False, "error": "subagent"})
        if not self.shares:
            return json.dumps({"ok": False, "error": "nothing_shared"})
        if args["kind"] == "overview":
            return json.dumps({"ok": True, "devices": [
                {"id": i, "name": f"Phone {i}", "time_zone": "UTC", "last_sync": self.sent.get(i)} for i in self.phones]})
        if self.cut is True or self.cut == args["device_id"]:
            return "cut off"
        days = {"daily": [{"date": day, "steps": n} for day, n in self.steps.items()], "sleep": self.sleep}.get(args["kind"], [])
        return json.dumps({"ok": True, {"daily": "days", "sleep": "nights", "workouts": "workouts"}[args["kind"]]: days})

    def call(self, tool="caduceus_trend", session="main", **args):
        reply = json.loads(tools.make_handler(tool, self.ctx)(args, session_id=session))
        assert "internal error" not in str(reply.get("error"))
        return reply

    def ask(self, metric, session="main", **args):
        reply = self.call(op="series", metric=metric, bucket="day", session=session, **args)
        return {p["day"]: p["value"] for p in reply.get("points", [])}, " ".join(reply.get("notes", []))

    def settle(self):
        while jobs.any_active():
            for key in list(jobs._ACTIVE):
                assert jobs.join(key, 30)

    def age(self, hours, parser="%"):
        self.settle()
        at = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
        vault = open_vault()
        vault.execute("UPDATE import_run SET started_at=?,finished_at=? WHERE parser LIKE ?", (at, at, parser))
        vault.commit()
        vault.close()
        fresh._no_record.clear()

    def forget_the_time(self):
        """As synced by 0.11.0."""
        self.settle()
        vault = open_vault()
        vault.execute("UPDATE import_run SET counts_json=json_remove(counts_json,'$.phone_last_sent')")
        vault.commit()
        vault.close()

    def statuses(self, parser):
        vault = open_vault()
        try:
            return [row[0] for row in vault.execute("SELECT status FROM import_run WHERE parser=? ORDER BY id", (parser,))]
        finally:
            vault.close()


@pytest.fixture
def world(fake_ctx, monkeypatch, caplog):
    world = World(fake_ctx)
    monkeypatch.setattr(oura, "open_request", world.oura)
    monkeypatch.setattr(oura_auth, "open_request", world.oura)
    monkeypatch.setitem(oura.OuraClient.__init__.__kwdefaults__, "sleep", lambda _s: None)
    monkeypatch.setattr(fresh, "_MORNING", 0)
    oura_auth.save_token({"access_token": "t", "refresh_token": "r", "expires_at": 4_000_000_000,
                          "scope": " ".join(oura_auth.DEFAULTS["oura_scopes"])})
    fake_ctx.plugins.add(eva01.EVA01_PLUGIN)
    fake_ctx.tool_handlers["eva01_health"] = world.phone
    fake_ctx.config["refresh_after_hours"] = 3
    for source in ("oura", "eva01"):
        assert world.call("caduceus_capture", op="sync", source=source)["status"] == "succeeded"
    world.settle()
    fresh._no_record.clear()
    fresh._began.clear()
    yield world
    if world.gate:
        world.gate.set()
    world.settle()
    assert "could not check how old" not in caplog.text  # tools.py would hide the error from the answer


def test_off_by_default(world):
    del world.ctx.config["refresh_after_hours"]
    world.age(10)
    world.nights.append(night(TODAY, 8))
    before = world.asked, world.phone_asked
    assert world.ask("sleep_hours") == ({str(YESTERDAY): 7}, "")
    assert (world.asked, world.phone_asked) == before


@pytest.mark.parametrize("value", [0, -1, True, "3", None])
def test_only_a_positive_number_turns_it_on(world, value):
    world.ctx.config["refresh_after_hours"] = value
    world.age(10)
    before = world.asked
    world.ask("sleep_hours")
    assert world.asked == before


def test_the_overview_says_that_it_syncs_nothing(world):
    world.age(10)
    world.nights.append(night(TODAY, 8))
    before = world.asked, world.phone_asked
    reply = world.call(op="metrics")
    assert reply["metrics"] and "syncs nothing" in " ".join(reply["notes"]) and (world.asked, world.phone_asked) == before
    world.ctx.config["refresh_after_hours"] = 0
    assert "syncs nothing" not in " ".join(world.call(op="metrics").get("notes", []))


def test_the_question_itself_brings_the_new_night_and_the_next_one_does_not_sync(world):
    world.age(10)
    world.nights.append(night(TODAY, 8))
    values, _ = world.ask("sleep_hours")
    assert values == {str(YESTERDAY): 7, str(TODAY): 8}
    world.steps[str(TODAY)] = 100
    world.settle()
    before = world.asked
    world.ask("sleep_hours")
    assert world.asked == before


def test_each_source_has_its_own_age(world):
    """Fresh Oura data must not hide old phone data."""
    world.steps[str(TODAY)] = 1200
    world.nights.append(night(TODAY, 8))
    world.age(10, "eva01_sync")
    before = world.asked  # Oura was read minutes ago
    assert world.ask("steps")[0] == {str(YESTERDAY): 9000, str(TODAY): 1200}
    world.settle()
    assert world.asked == before and world.statuses("oura_sync") == ["succeeded"]


@pytest.mark.parametrize(("tool", "args"), [
    ("caduceus_trend", {"op": "labs", "lab": "HbA1c"}), ("caduceus_trend", {"op": "metrics"}),
    ("caduceus_genome", {"op": "summary"}), ("caduceus_search", {"query": "sleep"}), ("caduceus_capture", {"op": "status"}),
    ("caduceus_trend", {"op": "series", "metric": "sleep_hours", "end": str(TODAY - timedelta(days=2))}),
    ("caduceus_trend", {"op": "scores", "from": "2026-01-01", "to": "2026-01-20"}),
    ("caduceus_trend", {"op": "compare", "metric": "steps", "pivot": "2020-01-01"}),
    ("caduceus_trend", {"op": "series", "metric": "nonsense"}),
    ("caduceus_trend", {"op": "series", "metric": "steps", "end": "not a date"}),
])
def test_dna_labs_and_times_long_past_never_sync(world, tool, args):
    world.age(10)
    before = world.asked, world.phone_asked
    world.call(tool, **args)
    assert (world.asked, world.phone_asked) == before


def test_oura_questions_leave_the_phone_alone(world):
    world.age(10)
    before = world.phone_asked
    world.call(op="scores")
    world.ask("sleep_score")
    assert world.phone_asked == before


def test_hidden_wellness_never_syncs(world):
    world.ctx.config["hidden_categories"] = ["wellness"]
    world.age(10)
    before = world.asked
    world.call(op="series", metric="sleep_hours")
    assert world.asked == before


def test_a_slow_sync_is_named_and_finishes_in_the_background(world, monkeypatch):
    monkeypatch.setattr(fresh, "WAIT_S", 0.2)
    monkeypatch.setattr(fresh, "_overview_error", lambda *_: world.gate.wait(30) and None)  # the phone is slow too
    world.age(10)
    world.nights.append(night(TODAY, 8))
    world.gate, began = threading.Event(), time.monotonic()
    values, notes = world.ask("sleep_hours")
    assert time.monotonic() - began < 5  # the gate would hold it for 30 s
    assert values == {str(YESTERDAY): 7}
    assert "Oura: the data here is from the sync of" in notes and "still running" in notes
    assert "EVA01 Connect: the data here is from the sync of" in notes
    monkeypatch.setattr(fresh, "WAIT_S", 0)
    assert "still running" in world.ask("sleep_hours")[1]  # and no second sync is started
    world.gate.set()
    world.settle()
    assert world.statuses("oura_sync") == ["succeeded", "succeeded"]
    values, notes = world.ask("sleep_hours")
    assert values[str(TODAY)] == 8 and "Oura" not in notes


def test_a_failed_source_is_left_alone_for_a_while(world, monkeypatch):
    world.age(10)
    world.down = True
    values, notes = world.ask("sleep_hours")
    assert values == {str(YESTERDAY): 7} and "Oura: the data here is from the sync of" in notes and "A newer sync failed" in notes
    before = world.asked
    assert "A newer sync failed" in world.ask("sleep_hours")[1]
    assert world.asked == before
    world.down = False
    monkeypatch.setattr(fresh, "RETRY_S", 0)
    world.nights.append(night(TODAY, 8))
    assert world.ask("sleep_hours")[0][str(TODAY)] == 8


def test_not_sent_yet_is_not_a_failure_and_is_asked_again_soon(world):
    world.age(10)
    _, notes = world.ask("sleep_hours")
    assert f"has no night after {YESTERDAY} yet" in notes and f"the phone hasn't sent any readings after {YESTERDAY} yet" in notes
    assert "failed" not in notes
    world.settle()
    before = world.asked
    world.ask("sleep_hours")
    assert world.asked == before          # not at once
    world.nights.append(night(TODAY, 8))
    world.age(0.5)                        # but well before the three hours are over
    values, notes = world.ask("sleep_hours")
    assert values[str(TODAY)] == 8 and "Oura" not in notes


def test_a_scheduled_job_leaves_no_failed_phone_sync_behind(world):
    world.age(10)
    values, notes = world.ask("steps", session="cron-7")
    assert values == {str(YESTERDAY): 9000}
    assert "EVA01 Connect shares health data only with the main conversation" in notes
    assert world.statuses("eva01_sync") == ["succeeded"]


def test_the_main_conversation_does_not_wait_for_a_refused_job(world):
    world.age(10)
    world.ask("steps", session="cron-7")
    world.steps[str(TODAY)] = 1200
    assert world.ask("steps")[0] == {str(YESTERDAY): 9000, str(TODAY): 1200}


def test_a_sync_cut_off_half_way_keeps_the_full_day(world):
    world.age(10)
    world.cut = True
    values, notes = world.ask("steps")
    assert values == {str(YESTERDAY): 9000} and "EVA01 Connect" in notes and "failed" in notes


def test_sources_never_synced_or_left_out_stay_the_users_step(world):
    world.ctx.plugins.add(conduit.CONDUIT_PLUGIN)
    world.ctx.tool_handlers["conduit_health"] = lambda *a, **k: pytest.fail("Conduit was never synced")
    world.ctx.config["sync_sources"] = ["oura"]
    world.age(10)
    before = world.phone_asked
    world.ask("steps")
    assert world.phone_asked == before
    assert world.statuses("oura_sync") == ["succeeded", "succeeded"]


def test_the_check_never_costs_the_answer(world, monkeypatch, caplog):
    monkeypatch.setattr(fresh, "_states", lambda *_: 1 / 0)
    assert world.ask("sleep_hours")[0] == {str(YESTERDAY): 7}
    assert "could not check how old" in caplog.text
    caplog.clear()


def test_the_brief_syncs_too(world):
    world.age(10)
    assert world.call("caduceus_capture", op="brief").get("path")
    assert world.statuses("oura_sync") == ["succeeded", "succeeded"]
    assert open_samples().execute("SELECT count(*) FROM sample").fetchone()[0] and trends.METRICS


# ---------------------------------------------------------------- what the notes may claim

def test_a_sync_the_user_ran_afterwards_ends_the_failure_note(world):
    world.age(10)
    world.down = True
    assert "Oura" in world.ask("sleep_hours")[1]
    world.down = False
    world.nights.append(night(TODAY, 8))
    assert world.call("caduceus_capture", op="sync", source="oura")["status"] == "succeeded"
    values, notes = world.ask("sleep_hours")
    assert values[str(TODAY)] == 8 and "Oura" not in notes


def test_a_sync_that_outlives_its_call_and_then_fails_is_called_failed(world, monkeypatch):
    from caduceus import ops

    monkeypatch.setattr(ops, "IMPORT_WAIT_S", 0.1)
    monkeypatch.setattr(fresh, "WAIT_S", 0.5)
    world.age(10)
    world.gate, world.down = threading.Event(), True
    assert "still running" in world.ask("sleep_score")[1]
    world.gate.set()
    world.settle()
    notes = world.ask("sleep_score")[1]
    assert "A newer sync failed" in notes and "running" not in notes


def test_one_failed_phone_of_two_is_not_a_failed_app(world):
    world.phones = ["d", "e"]
    world.age(10)
    world.cut = "e"
    notes = world.ask("steps")[1]
    assert "Phone e" in notes and "A newer sync failed" not in notes


def test_a_source_that_was_not_started_is_not_running(world, monkeypatch):
    monkeypatch.setattr(fresh, "WAIT_S", 0.3)
    world.age(10)
    world.gate = threading.Event()
    assert "Oura" in world.call(op="scores")["notes"][-1]
    world.steps[str(TODAY)] = 1200
    world.gate.set()
    monkeypatch.setattr(fresh, "WAIT_S", 10)
    values, notes = world.ask("steps")
    assert values[str(TODAY)] == 1200 and "EVA01" not in notes


def test_two_questions_at_once_both_get_their_sources(world):
    world.age(10)
    world.steps[str(TODAY)] = 1200
    world.nights.append(night(TODAY, 8))
    world.gate, found = threading.Event(), {}
    asked = [threading.Thread(target=lambda m=m: found.update({m: world.ask(m)[0]})) for m in ("sleep_score", "steps")]
    for thread in asked:
        thread.start()
    world.gate.set()
    for thread in asked:
        thread.join(30)
    assert found["steps"][str(TODAY)] == 1200


def test_the_second_oura_pass_belongs_to_the_answer(world):
    world.age(10)
    world.heart = [{"timestamp": f"{TODAY}T00:05:00+00:00", "bpm": 61, "source": "awake"}]
    world.nights.append(night(TODAY, 8))
    values, notes = world.ask("heart_rate_oura")
    assert values.get(str(TODAY)) == 61 or "still running" in notes


@pytest.mark.parametrize(("start", "after", "syncs"), [("2020-01-05", 28, False), (str(TODAY - timedelta(days=40)), None, True)])
def test_compare_with_a_drug_goes_by_its_start(world, start, after, syncs):
    world.call("caduceus_capture", op="medication", drug="semaglutide", event="start", date=start, confirm=True)
    world.age(10)
    before = world.phone_asked
    world.call(op="compare", metric="steps", drug="semaglutide", **({"after_days": after} if after else {}))
    assert (world.phone_asked > before) == syncs


def test_last_night_from_the_phone_counts_as_sent(world):
    world.steps, world.sleep = {}, [{"date": str(TODAY), "asleep_min": 420, "wake_time": f"{TODAY}T00:30:00+00:00"}]
    world.age(10)
    assert "hasn't sent any" not in world.ask("steps")[1]


def test_a_phone_that_shares_nothing_did_not_fail(world):
    world.age(10)
    world.shares = False
    notes = world.ask("steps")[1]
    assert eva01._ERRORS["nothing_shared"] in notes and "failed" not in notes
    assert world.statuses("eva01_sync") == ["succeeded"]


def test_oura_stays_out_of_questions_it_cannot_answer(world):
    world.age(10)
    world.down, before = True, world.asked
    assert "Oura" not in world.ask("weight")[1] and world.asked == before
    assert fresh._OURA_SHARED == tuple(m for m in ("steps", "active_energy", "sleep_hours") if m in trends.METRICS)
    assert {m for fields in oura._DAY_FIELDS.values() for m in fields if not trends.METRICS[m][0].startswith("oura:")} | {
        "sleep_hours"} == set(fresh._OURA_SHARED)


def test_a_failure_nobody_saw_is_still_reported_by_the_next_sync(world):
    world.age(10)
    world.down = True
    world.ask("sleep_score")
    world.settle()
    world.down = False
    assert world.call("caduceus_capture", op="sync", source="oura")["previous_sync"]["status"] == "failed"


def test_oura_that_needs_a_new_login_says_so(world, monkeypatch):
    world.age(10)
    real, before = oura_auth.status, world.asked
    monkeypatch.setattr(oura_auth, "status", lambda: {**real(), "needs_reconnect": True})
    assert oura_auth.RECONNECT in world.ask("sleep_score")[1] and world.asked == before


def test_listing_the_oura_collections_does_not_sync(world):
    world.age(10)
    before = world.asked
    world.call(op="oura")
    assert world.asked == before


def test_a_late_nap_is_not_last_night(world):
    world.nights.append({**night(TODAY, 1), "type": "late_nap"})
    world.age(10)
    assert f"has no night after {YESTERDAY} yet" in world.ask("sleep_hours")[1]


def test_a_phone_that_never_sent_anything_is_named(world):
    samples = open_samples()
    samples.execute("DELETE FROM sample WHERE provider='eva01'")
    samples.commit()
    samples.close()
    world.steps = {}
    world.age(10)
    assert "the phone hasn't sent any readings yet." in world.ask("steps")[1]


def test_the_failure_of_the_first_of_two_phones_is_still_reported(world):
    world.phones = ["d", "e"]
    world.age(10)
    world.cut = "d"
    world.ask("steps")
    world.settle()
    world.cut = False
    reply = world.call("caduceus_capture", op="sync", source="eva01")
    assert "previous_sync" in json.dumps(reply)


def test_a_try_without_a_run_leaves_older_reports_alone(world, monkeypatch):
    from caduceus import ops

    world.down = True
    world.call("caduceus_capture", op="sync", source="oura")   # the user saw this failure
    world.down = False
    world.age(10)
    monkeypatch.setattr(ops, "_sync_oura", lambda *_: (_ for _ in ()).throw(ops.ToolError("no sync")))
    assert "A newer sync failed" in world.ask("sleep_score")[1]
    vault = open_vault()
    flags = [row[0] for row in vault.execute("SELECT json_extract(progress_json,'$.reported') FROM import_run WHERE status='failed'")]
    vault.close()
    assert flags == [1]


def test_a_failed_status_without_a_run_waits_too(world, monkeypatch):
    from caduceus import ops

    world.age(10)
    tries = []
    monkeypatch.setattr(ops, "_sync_oura", lambda *_: tries.append(1) or {"status": "failed"})
    for _ in range(3):
        assert "A newer sync failed" in world.ask("sleep_score")[1]
    assert len(tries) == 1


def test_an_unreadable_workout_does_not_hide_missing_steps(world, monkeypatch):
    world.age(10)
    real = world.phone
    world.ctx.tool_handlers["eva01_health"] = lambda args, **kw: (
        json.dumps({"ok": True, "workouts": [{"date": "bad"}, {"id": "w", "date": str(YESTERDAY), "type": "walk", "duration_min": 30}]})
        if args["kind"] == "workouts" else real(args, **kw))
    notes = world.ask("steps")[1]
    assert "could not read everything it sent" in notes and str(YESTERDAY) in notes and "hasn't sent" not in notes


def test_a_slow_phone_does_not_keep_oura_out_of_the_answer(world, monkeypatch):
    """Health syncs take turns, so whoever starts first decides. Oura's first requests must not cost it its turn."""
    order, real_oura, real_phone = [], world.oura, world.phone

    def slow_oura(request, *, timeout=None):
        time.sleep(0.05)
        order.append(request.full_url.split("?")[0].rsplit("/", 1)[1])
        return real_oura(request, timeout=timeout)

    def phone(args, **kw):
        order.append("phone")
        return real_phone(args, **kw)

    world.age(10)
    monkeypatch.setattr(oura, "open_request", slow_oura)
    monkeypatch.setattr(oura_auth, "open_request", slow_oura)
    world.ctx.tool_handlers["eva01_health"] = phone
    world.nights.append(night(TODAY, 8))
    assert world.ask("sleep_hours")[0][str(TODAY)] == 8
    world.settle()
    assert order.index("sleep") < order.index("phone")


def test_another_profile_does_not_wait_for_this_one(world):
    """The turns are per data folder."""
    world.age(10)
    held = threading.Event()
    jobs.submit(fresh._key("another folder", "oura"), lambda: held.wait(30), wait_s=0)
    try:
        world.steps[str(TODAY)] = 1200
        assert world.ask("steps")[0][str(TODAY)] == 1200
    finally:
        held.set()


# ---------------------------------------------------------------- the phone's own time

def ago(hours):
    """(what the bridge hands over, what the answer says)"""
    at = datetime.now(UTC) - timedelta(hours=hours)
    return at.isoformat(timespec="seconds"), f"{at.astimezone():%Y-%m-%d %H:%M}"


def test_a_phone_quiet_since_the_morning_is_named_though_the_sync_worked(world):
    """The phone sent at 08:00, the question comes at 14:00: today has a value, but an old one."""
    world.steps[str(TODAY)] = 1200
    world.sent["d"], said = ago(6)
    world.age(10)
    values, notes = world.ask("steps")
    assert values[str(TODAY)] == 1200 and world.statuses("eva01_sync") == ["succeeded", "succeeded"]
    assert f"but the phone had last sent health data at {said}." in notes
    assert "failed" not in notes and "hasn't sent" not in notes
    before = world.phone_asked
    assert said in world.ask("steps")[1] and world.phone_asked == before  # the next answer says it too, without a sync


def test_a_quiet_phone_is_asked_again_soon_and_the_note_ends(world):
    world.steps[str(TODAY)] = 1200
    world.sent["d"], _ = ago(6)
    world.age(10)
    world.ask("steps")
    world.steps[str(TODAY)], world.sent["d"] = 4000, ago(0.1)[0]
    world.age(0.5)  # well before the three hours are over
    values, notes = world.ask("steps")
    assert values[str(TODAY)] == 4000 and "last sent" not in notes


def test_a_phone_that_sent_lately_needs_no_time(world):
    world.steps[str(TODAY)] = 1200
    world.sent["d"], _ = ago(1)
    world.age(10)
    assert "last sent" not in world.ask("steps")[1]


def test_the_time_comes_with_every_other_note(world, monkeypatch):
    world.sent["d"], said = ago(30)
    world.age(10)
    notes = world.ask("steps")[1]
    assert "hasn't sent any readings after" in notes and f"The last health data from the phone came at {said}." in notes
    world.age(10)
    assert f"the phone had last sent health data at {said}" in world.ask("steps", session="cron-7")[1]
    world.age(10)
    world.cut = True
    notes = world.ask("steps")[1]
    assert f"the phone had last sent health data at {said}" in notes and "A newer sync failed" in notes


def test_one_quiet_phone_of_two_is_named_until_it_is_removed(world):
    world.steps[str(TODAY)] = 1200
    world.phones, world.sent = ["d", "e"], {"d": ago(50)[0], "e": ago(1)[0]}
    world.age(10)
    assert f"but one of the phones had last sent health data at {ago(50)[1]}" in world.ask("steps")[1]
    world.phones = ["e"]
    world.age(10)
    assert "last sent" not in world.ask("steps")[1]


def test_a_time_ahead_of_the_clock_is_not_used(world):
    world.steps[str(TODAY)] = 1200
    world.phones, world.sent = ["d", "e"], {"d": ago(-72)[0], "e": ago(6)[0]}
    world.age(10)
    assert ago(6)[1] in world.ask("steps")[1]


def test_a_sync_from_before_the_update_is_read_again_soon(world):
    world.steps[str(TODAY)] = 1200
    world.forget_the_time()
    world.sent["d"], said = ago(6)
    world.age(1)
    assert said in world.ask("steps")[1]


@pytest.mark.parametrize("args", [{"op": "tags", "metric": "steps", "tag": "sauna"}, {"op": "recovery"}, {"op": "check"},
                                  {"op": "session_plan", "tool": "caduceus_capture"}])
def test_every_answer_that_uses_the_phone_has_its_time(world, args):
    world.steps[str(TODAY)] = 1200
    world.sent["d"], said = ago(6)
    world.age(10)
    before = world.phone_asked
    assert said in " ".join(world.call(**args).get("notes", [])) and world.phone_asked > before


def test_a_source_left_out_is_not_synced_but_its_age_is_said(world):
    world.sent["d"], said = ago(6)
    assert world.call("caduceus_capture", op="sync", source="eva01")["status"] == "succeeded"
    world.ctx.config["sync_sources"] = ["oura"]
    before = world.phone_asked
    assert said in world.ask("steps")[1] and world.phone_asked == before


@pytest.mark.parametrize("value", [None, "", "yesterday", 5, "2026-12-24T08:00:00"])
def test_an_app_without_a_usable_time_gets_no_time_and_no_failure(world, value):
    world.steps[str(TODAY)] = 1200
    world.sent["d"] = value
    world.age(10)
    values, notes = world.ask("steps")
    assert values[str(TODAY)] == 1200 and "EVA01" not in notes


def test_the_time_is_only_said_where_the_phone_answers(world):
    world.sent["d"], _ = ago(30)
    world.age(10)
    assert "last sent" not in world.ask("sleep_score")[1]


def test_an_app_that_never_gives_a_time_is_not_asked_early(world):
    world.steps[str(TODAY)] = 1200
    world.nights.append(night(TODAY, 8))
    world.call("caduceus_capture", op="sync", source="eva01")
    world.forget_the_time()
    world.age(1)
    before = world.phone_asked
    world.ask("steps")
    assert world.phone_asked > before  # synced before the time was stored: once
    world.age(1)
    before = world.phone_asked
    world.ask("steps")
    assert world.phone_asked == before


def test_a_failed_source_that_is_left_out_promises_no_new_try(world):
    world.age(1)
    world.cut = True
    world.call("caduceus_capture", op="sync", source="eva01")
    world.ctx.config["sync_sources"] = ["oura"]
    notes = world.ask("steps")[1]
    assert "A newer sync failed." in notes and "tries again" not in notes


@pytest.mark.parametrize("down", [False, True])
def test_a_sync_that_is_over_at_once_still_counts(world, monkeypatch, down):
    """The job may be done before the question looks whether it runs."""
    world.age(10)
    world.nights.append(night(TODAY, 8))
    world.down = down
    submit = jobs.submit
    monkeypatch.setattr(jobs, "submit", lambda key, fn, *, wait_s=45: submit(
        key, fn, wait_s=30 if key.startswith("refresh:") else wait_s))
    notes = world.ask("sleep_score")[1]
    assert ("A newer sync failed" in notes) == down and ("Oura: the data here is from" in notes) == down


@pytest.mark.parametrize("down", [False, True])
def test_a_sync_that_ends_while_the_record_is_read_is_not_running(world, monkeypatch, down):
    monkeypatch.setattr(fresh, "WAIT_S", 0)
    world.age(10)
    world.nights.append(night(TODAY, 8))
    world.gate, world.down = threading.Event(), down
    real, reads = fresh._states, []

    def states(*args):
        found = real(*args)
        reads.append(1)
        if len(reads) == 2:  # read before the end, answered after it
            world.gate.set()
            world.settle()
        return found

    monkeypatch.setattr(fresh, "_states", states)
    notes = world.ask("sleep_score")[1]
    assert "still running" not in notes and ("A newer sync failed" in notes) == down
