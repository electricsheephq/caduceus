"""``refresh_after_hours``: a question about recent days syncs first, and says what it could not include."""
import json
import threading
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
        self.down, self.gate, self.cut = False, None, False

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
        return io.BytesIO(json.dumps({"data": rows, "next_token": None}).encode())

    def phone(self, args, session_id=None, **_kw):
        self.phone_asked += 1
        if session_id != "main":
            return json.dumps({"ok": False, "error": "subagent"})
        if args["kind"] == "overview":
            return json.dumps({"ok": True, "devices": [{"id": "d", "name": "Phone", "time_zone": "UTC"}]})
        if self.cut:
            return "cut off"
        days = [{"date": day, "steps": n} for day, n in self.steps.items()] if args["kind"] == "daily" else []
        return json.dumps({"ok": True, {"daily": "days", "sleep": "nights", "workouts": "workouts"}[args["kind"]]: days})

    def call(self, tool="caduceus_trend", session="main", **args):
        reply = json.loads(tools.make_handler(tool, self.ctx)(args, session_id=session))
        assert "internal error" not in str(reply.get("error"))
        return reply

    def ask(self, metric, session="main", **args):
        reply = self.call(op="series", metric=metric, bucket="day", session=session, **args)
        return {p["day"]: p["value"] for p in reply.get("points", [])}, " ".join(reply.get("notes", []))

    def settle(self):
        for key in ("refresh", "oura-sync", "oura-ext", "eva01-sync:d"):
            assert jobs.join(key, 30)

    def age(self, hours, parser="%"):
        self.settle()
        at = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
        vault = open_vault()
        vault.execute("UPDATE import_run SET started_at=?,finished_at=? WHERE parser LIKE ?", (at, at, parser))
        vault.commit()
        vault.close()
        fresh._tried.clear()

    def statuses(self, parser):
        vault = open_vault()
        try:
            return [row[0] for row in vault.execute("SELECT status FROM import_run WHERE parser=? ORDER BY id", (parser,))]
        finally:
            vault.close()


@pytest.fixture
def world(fake_ctx, monkeypatch):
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
    fresh._tried.clear()
    fresh._began.clear()
    yield world
    if world.gate:
        world.gate.set()
    world.settle()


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
    world.age(10)
    world.nights.append(night(TODAY, 8))
    world.gate = threading.Event()
    values, notes = world.ask("sleep_hours")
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
    assert f"has no night after {YESTERDAY} yet" in notes and f"the phone hasn't sent anything after {YESTERDAY} yet" in notes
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
    assert "EVA01 Connect can be read only from the main conversation" in notes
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


def test_the_check_never_costs_the_answer(world, monkeypatch):
    monkeypatch.setattr(fresh, "_good", lambda _names: 1 / 0)
    assert world.ask("sleep_hours")[0] == {str(YESTERDAY): 7}


def test_the_brief_syncs_too(world):
    world.age(10)
    assert world.call("caduceus_capture", op="brief").get("path")
    assert world.statuses("oura_sync") == ["succeeded", "succeeded"]
    assert open_samples().execute("SELECT count(*) FROM sample").fetchone()[0] and trends.METRICS
