"""0.9.0 EVA01 source: the edges the first tests left open (synthetic data only)."""
from __future__ import annotations

import json
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

import pytest

from caduceus import ops
from caduceus.core import db
from caduceus.health import eva01

ROOT = Path(__file__).resolve().parents[1]
SLEEP = "HKCategoryTypeIdentifierSleepAnalysis"
DEVICE = {"id": "dev-aaaa-1111", "name": "Test iPhone", "time_zone": "Asia/Jakarta"}


def _handler(devices, *, days=None, nights=None, workouts=None, empty=(), calls=None):
    def handler(args, **kwargs):
        if calls is not None:
            calls.append(args.get("kind"))
        kind = args["kind"]
        if kind == "overview":
            return json.dumps({"ok": True, "devices": devices})
        if kind in empty:
            return json.dumps({"ok": True})
        key, rows = {"daily": ("days", days), "sleep": ("nights", nights), "workouts": ("workouts", workouts)}[kind]
        start, end = args.get("start_date"), args.get("end_date")  # like the bridge: only [start, end)
        rows = [row for row in rows or [] if not isinstance(row, dict) or not isinstance(row.get("date"), str)
                or start is None or start <= row["date"] < end]
        return json.dumps({"ok": True, key: rows})
    return handler


def _sync(fake_ctx, **kwargs):
    args = {"op": "sync", "source": "eva01", **kwargs}
    return ops.dispatch(fake_ctx, "caduceus_capture", args, session_id="main-1")


@pytest.fixture
def eva01_ctx(fake_ctx):
    fake_ctx.plugins.add(eva01.EVA01_PLUGIN)
    fake_ctx.config["eva01_backfill_days"] = 7
    return fake_ctx


def _rows(sql, params=()):
    with closing(db.open_samples()) as samples:
        return [tuple(row) for row in samples.execute(sql, params)]


def test_eva01_disclosure_matches_manifest_readme_and_security():
    disclosure = ("The EVA01 sync reads health data the EVA01 Connect app already stored in this Hermes profile, "
                  "through its own tool, and sends nothing out.")
    for path in ("plugin.yaml", "README.md", "SECURITY.md"):
        assert disclosure in " ".join((ROOT / path).read_text().split())


def test_repeated_syncs_succeed_on_a_vault_with_the_pre_eva01_index(eva01_ctx):
    with closing(db.open_vault()) as vault:  # rebuild the 0.8.x index shape, as an upgraded vault has it
        vault.execute("DROP INDEX import_run_once")
        vault.execute("CREATE UNIQUE INDEX import_run_once ON import_run(source_id,parser,parser_version) "
                      "WHERE status='succeeded' AND parser NOT IN ('hae_sync', 'conduit_sync', 'oura_sync')")
        vault.commit()
    today = date.today().isoformat()
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], days=[{"date": today, "metrics": {"steps": 100}}])
    assert _sync(eva01_ctx)["status"] == "succeeded"
    assert _sync(eva01_ctx)["status"] == "succeeded"
    with closing(db.open_vault()) as vault:
        index_sql = vault.execute("SELECT sql FROM sqlite_master WHERE name='import_run_once'").fetchone()[0]
        runs = vault.execute("SELECT count(*) FROM import_run WHERE parser='eva01_sync' AND status='succeeded'").fetchone()[0]
    assert "eva01_sync" in index_sql and runs == 2


def test_resync_is_idempotent_and_updates_a_growing_day(eva01_ctx):
    today = date.today().isoformat()
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], days=[{"date": today, "metrics": {"steps": 100}}])
    assert _sync(eva01_ctx)["status"] == "succeeded"
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], days=[{"date": today, "metrics": {"steps": 250}}])
    assert _sync(eva01_ctx)["status"] == "succeeded"
    assert _rows("SELECT value FROM sample WHERE provider='eva01' AND type='HKQuantityTypeIdentifierStepCount'") == [(250.0,)]


def test_a_zero_minute_night_removes_the_stored_eva01_night(eva01_ctx):
    today = date.today().isoformat()
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], nights=[{"date": today, "asleep_min": 420}])
    assert _sync(eva01_ctx)["status"] == "succeeded"
    assert len(_rows("SELECT 1 FROM sample WHERE provider='eva01' AND type=?", (SLEEP,))) == 1
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], nights=[{"date": today, "asleep_min": 0}])
    result = _sync(eva01_ctx)
    assert result["status"] == "succeeded" and result["counts"]["samples_deleted"] == 1
    assert _rows("SELECT 1 FROM sample WHERE provider='eva01' AND type=?", (SLEEP,)) == []


def test_workouts_with_an_id_are_stored_once(eva01_ctx):
    today = date.today().isoformat()
    workout = {"id": "wk-9", "date": today, "type": "walking", "duration_min": 20}
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], workouts=[workout])
    assert _sync(eva01_ctx)["status"] == "succeeded"
    assert _sync(eva01_ctx)["status"] == "succeeded"
    assert _rows("SELECT count(*) FROM workout WHERE source_name='EVA01'") == [(1,)]


def test_missing_device_time_zone_falls_back_to_the_profile_zone(eva01_ctx, monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    today = date.today().isoformat()
    device = {"id": "dev-bbbb-2222", "name": "Test iPhone"}
    eva01_ctx.tool_handlers["eva01_health"] = _handler([device], days=[{"date": today, "metrics": {"steps": 10}}])
    result = _sync(eva01_ctx)
    assert result["status"] == "succeeded"
    assert any("time zone is unknown" in warning for warning in result["warnings"])
    assert _rows("SELECT DISTINCT tz_offset_min FROM sample WHERE provider='eva01'") == [(540,)]


def test_an_unreadable_kind_fails_the_run_so_the_next_sync_reads_it_again(eva01_ctx):
    today = date.today().isoformat()
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], days=[{"date": today, "metrics": {"steps": 10}}],
                                                       empty=("sleep",))
    result = _sync(eva01_ctx)
    assert result["status"] == "failed"
    assert result["counts"]["unreadable_kinds"] == ["sleep"]
    assert len(_rows("SELECT 1 FROM sample WHERE provider='eva01'")) == 1  # what was readable is kept
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], days=[{"date": today, "metrics": {"steps": 10}}],
                                                       nights=[{"date": today, "asleep_min": 400}])
    assert _sync(eva01_ctx)["status"] == "succeeded"
    assert len(_rows("SELECT 1 FROM sample WHERE provider='eva01' AND type=?", (SLEEP,))) == 1


def test_untrusted_entries_are_skipped_and_their_kind_is_read_again(eva01_ctx):
    today = date.today().isoformat()
    nights = ["not a dict", {"date": today, "asleep_min": -5}, {"date": today, "asleep_min": 5000},
              {"asleep_min": 300}]
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], days=[{"date": today, "metrics": {"steps": 10}}],
                                                       nights=nights)
    result = _sync(eva01_ctx)
    assert result["counts"]["entries_by_kind"]["sleep"] == {"parsed": 0, "skipped": 4}
    assert _rows("SELECT 1 FROM sample WHERE provider='eva01' AND type=?", (SLEEP,)) == []
    assert result["status"] == "failed"  # every sleep entry skipped: sleep counts as unreadable and is re-read


def test_two_devices_get_their_own_sources(eva01_ctx):
    today = date.today().isoformat()
    devices = [DEVICE, {"id": "dev-cccc-3333", "name": "Test iPad", "time_zone": "Asia/Jakarta"}]
    eva01_ctx.tool_handlers["eva01_health"] = _handler(devices, days=[{"date": today, "metrics": {"steps": 10}}])
    result = _sync(eva01_ctx)
    assert result["status"] == "succeeded"
    assert set(result["sources"]) == {"eva01 (Test iPhone)", "eva01 (Test iPad)"}
    assert len(_rows("SELECT DISTINCT source_id FROM sample WHERE provider='eva01'")) == 2


def test_eva01_is_synced_by_a_plain_sync_only_when_listed(eva01_ctx):
    today = date.today().isoformat()
    calls = []
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], days=[{"date": today, "metrics": {"steps": 10}}],
                                                       calls=calls)
    eva01_ctx.config["sync_sources"] = ["eva01"]
    result = ops.dispatch(eva01_ctx, "caduceus_capture", {"op": "sync"}, session_id="main-1")
    assert result["status"] == "succeeded" and calls


def _days_ago(n):
    return (date.today() - timedelta(days=n)).isoformat()


def test_every_window_call_carries_the_main_session_id(eva01_ctx):
    seen = []

    def handler(args, **kwargs):
        seen.append((args["kind"], kwargs.get("session_id")))
        return _handler([DEVICE], days=[{"date": _days_ago(0), "metrics": {"steps": 10}}])(args)

    eva01_ctx.tool_handlers["eva01_health"] = handler
    assert _sync(eva01_ctx)["status"] == "succeeded"
    assert {kind for kind, _ in seen} == {"overview", "daily", "sleep", "workouts"}
    assert {session for _, session in seen} == {"main-1"}


def test_a_main_conversation_refusal_writes_nothing(eva01_ctx):
    eva01_ctx.tool_handlers["eva01_health"] = lambda args, **kw: json.dumps({"ok": False, "error": "subagent"})
    result = ops.dispatch(eva01_ctx, "caduceus_capture", {"op": "sync", "source": "eva01"}, session_id="cron-1")
    assert result["status"] == "failed" and eva01._ERRORS["subagent"] in result["warnings"][-1]
    assert _rows("SELECT count(*) FROM sample") == [(0,)] and _rows("SELECT count(*) FROM workout") == [(0,)]


def test_real_app_shapes_pick_the_right_statistic_and_check_units(eva01_ctx):
    metrics = {"steps": {"sum": 5000, "unit": "count"},
               "active_energy": {"sum": 640.5, "avg": 3.1, "unit": "kcal"},
               "resting_heart_rate": {"avg": 55, "min": 50, "max": 60, "unit": "count/min"},
               "oxygen_saturation": {"avg": 97, "unit": "%"},
               "body_mass": {"avg": 154, "unit": "lb"},
               "height": {"avg": 1e300, "unit": "m"}}
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], days=[{"date": _days_ago(0), "metrics": metrics}])
    result = _sync(eva01_ctx)
    values = dict(_rows("SELECT type, value FROM sample WHERE provider='eva01'"))
    assert values["HKQuantityTypeIdentifierStepCount"] == 5000
    assert values["HKQuantityTypeIdentifierActiveEnergyBurned"] == 640.5
    assert values["HKQuantityTypeIdentifierRestingHeartRate"] == 55
    assert values["HKQuantityTypeIdentifierOxygenSaturation"] == pytest.approx(0.97)
    assert "HKQuantityTypeIdentifierBodyMass" not in values and "HKQuantityTypeIdentifierHeight" not in values
    assert result["counts"]["skip_reasons"]["metrics"] == {"unit": 1, "range": 1}


def test_a_utc_wake_time_is_stored_with_the_phone_offset(eva01_ctx):
    today = _days_ago(0)
    nights = [{"date": today, "asleep_min": 420, "wake_time": f"{today}T00:00:00Z"}]
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], nights=nights)
    assert _sync(eva01_ctx)["status"] == "succeeded"
    assert _rows("SELECT tz_offset_min, end_utc FROM sample WHERE provider='eva01' AND type=?", (SLEEP,)) == [
        (420, f"{today}T00:00:00Z")]


def test_a_workout_keeps_one_row_through_zone_and_duration_changes(eva01_ctx):
    workout = {"id": "wk-1", "date": _days_ago(1), "type": "walking", "duration_min": 20}
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], workouts=[workout])
    assert _sync(eva01_ctx)["status"] == "succeeded"
    moved = {**DEVICE, "time_zone": "Asia/Tokyo"}
    eva01_ctx.tool_handlers["eva01_health"] = _handler([moved], workouts=[{**workout, "duration_min": 35}])
    assert _sync(eva01_ctx)["status"] == "succeeded"
    assert _rows("SELECT duration FROM workout WHERE source_name='EVA01'") == [(2100.0,)]


def test_late_days_inside_the_reread_window_are_read_on_the_next_sync(eva01_ctx):
    eva01_ctx.config["eva01_backfill_days"] = 30
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], days=[{"date": _days_ago(0), "metrics": {"steps": 1}}])
    assert _sync(eva01_ctx)["status"] == "succeeded"
    late = [{"date": _days_ago(9), "metrics": {"steps": 2}}, {"date": _days_ago(0), "metrics": {"steps": 3}}]
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], days=late)
    assert _sync(eva01_ctx)["status"] == "succeeded"
    assert _rows("SELECT local_day FROM sample WHERE provider='eva01' AND value=2") == [(_days_ago(9),)]


def test_a_first_sync_with_nothing_on_the_bridge_reads_the_same_days_next_time(eva01_ctx):
    eva01_ctx.config["eva01_backfill_days"] = 60
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE])
    first = _sync(eva01_ctx)
    assert first["status"] == "failed" and "no health data for these days yet" in first["warnings"][-1]
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], days=[{"date": _days_ago(40), "metrics": {"steps": 7}}])
    assert _sync(eva01_ctx)["status"] == "succeeded"
    assert _rows("SELECT local_day FROM sample WHERE provider='eva01'") == [(_days_ago(40),)]


def test_a_reply_at_the_bridge_cap_is_split_until_every_day_is_read(eva01_ctx, monkeypatch):
    monkeypatch.setattr(eva01, "_CAPS", {"daily": 400, "sleep": 400, "workouts": 3})
    eva01_ctx.config["eva01_backfill_days"] = 10

    def handler(args, **kwargs):
        if args["kind"] == "overview":
            return json.dumps({"ok": True, "devices": [DEVICE]})
        if args["kind"] != "workouts":
            return json.dumps({"ok": True, _REPLY[args["kind"]]: []})
        start, end = date.fromisoformat(args["start_date"]), date.fromisoformat(args["end_date"])
        days = [start + timedelta(days=n) for n in range((end - start).days)]
        rows = [{"id": f"wk-{day}", "date": day.isoformat(), "type": "walking", "duration_min": 10} for day in days]
        return json.dumps({"ok": True, "workouts": rows[:3]})  # the bridge cuts a long reply short

    eva01_ctx.tool_handlers["eva01_health"] = handler
    result = _sync(eva01_ctx)
    assert result["status"] == "succeeded" and result["counts"]["windows_split"] > 0
    with closing(db.open_vault()) as vault:
        progress = json.loads(vault.execute(
            "SELECT progress_json FROM import_run WHERE parser='eva01_sync' ORDER BY id DESC LIMIT 1").fetchone()[0])
    assert progress["windows_done"] == progress["windows_total"]
    assert _rows("SELECT count(*) FROM workout WHERE source_name='EVA01'") == [(10,)]


_REPLY = {"daily": "days", "sleep": "nights"}


def test_a_window_whose_entries_are_all_malformed_fails_the_run(eva01_ctx):
    eva01_ctx.config["eva01_backfill_days"] = 200
    sleep_calls = []

    def handler(args, **kwargs):
        if args["kind"] == "sleep":
            sleep_calls.append(args["start_date"])
            if len(sleep_calls) == 1:  # the oldest window: nothing in it can be read
                return json.dumps({"ok": True, "nights": [{"date": args["start_date"], "asleep_min": "bad"}]})
            return json.dumps({"ok": True, "nights": [{"date": _days_ago(0), "asleep_min": 300}]})
        return _handler([DEVICE])(args)

    eva01_ctx.tool_handlers["eva01_health"] = handler
    result = _sync(eva01_ctx)
    assert len(sleep_calls) >= 2
    assert result["status"] == "failed" and result["counts"]["unreadable_kinds"] == ["sleep"]


def test_the_default_auto_sync_never_calls_eva01(eva01_ctx):
    calls = []
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], calls=calls)
    ops.dispatch(eva01_ctx, "caduceus_capture", {"op": "sync"}, session_id="main-1")
    assert calls == []


class _Day(date):
    current = date.today()

    @classmethod
    def today(cls):
        return cls.current


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(ops, "date", _Day)
    _Day.current = date.today()
    return _Day


def _recording(starts, devices=(DEVICE,), **rows):
    inner = _handler(list(devices), **rows)

    def handler(args, **kwargs):
        if args["kind"] == "daily":
            starts.append((args["device_id"], args["start_date"]))
        return inner(args)

    return handler


def _steps(day, value=1):
    return [{"date": day.isoformat(), "metrics": {"steps": value}}]


def test_a_day_uploaded_late_after_a_gap_is_still_read(eva01_ctx, clock):
    eva01_ctx.config["eva01_backfill_days"] = 365
    t0 = clock.current
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], days=_steps(t0))
    assert _sync(eva01_ctx)["status"] == "succeeded"
    clock.current = t0 + timedelta(days=5)  # no sync for five days; then the phone uploads its last 60 days
    late = t0 - timedelta(days=55)
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], days=_steps(late, 2))
    assert _sync(eva01_ctx)["status"] == "succeeded"
    assert _rows("SELECT local_day FROM sample WHERE provider='eva01' AND value=2") == [(late.isoformat(),)]


def test_a_retry_after_a_failed_day_starts_where_the_failed_sync_did(eva01_ctx, clock):
    eva01_ctx.config["eva01_backfill_days"] = 365
    t0 = clock.current
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], days=_steps(t0))
    assert _sync(eva01_ctx)["status"] == "succeeded"
    starts = []
    clock.current = t0 + timedelta(days=1)
    bad = [{"date": clock.current.isoformat(), "asleep_min": "bad"}]
    eva01_ctx.tool_handlers["eva01_health"] = _recording(starts, nights=bad)
    assert _sync(eva01_ctx)["status"] == "failed"
    clock.current = t0 + timedelta(days=2)
    eva01_ctx.tool_handlers["eva01_health"] = _recording(starts)
    assert _sync(eva01_ctx)["status"] == "succeeded"
    assert starts[0] == starts[1] == (DEVICE["id"], (t0 - timedelta(days=62)).isoformat())


def test_values_caduceus_cannot_use_are_reported_and_never_retried(eva01_ctx, clock):
    eva01_ctx.config["eva01_backfill_days"] = 365
    t0 = clock.current
    starts = []
    odd = [{"date": t0.isoformat(), "metrics": {"body_mass": {"avg": 154, "unit": "lb"}, "steps": {"count": 3}}}]
    eva01_ctx.tool_handlers["eva01_health"] = _recording(starts, days=odd)
    first = _sync(eva01_ctx)
    assert first["status"] == "succeeded"
    assert first["counts"]["skip_reasons"]["metrics"] == {"unit": 1, "no_value": 1}
    clock.current = t0 + timedelta(days=1)
    assert _sync(eva01_ctx)["status"] == "succeeded"
    assert starts[-1][1] == (t0 - timedelta(days=62)).isoformat()  # not the 365-day first-sync range again


def test_a_cleared_night_next_to_a_malformed_one_succeeds(eva01_ctx):
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], nights=[{"date": _days_ago(1), "asleep_min": 400}])
    assert _sync(eva01_ctx)["status"] == "succeeded"
    nights = [{"date": _days_ago(1), "asleep_min": 0}, {"date": _days_ago(2), "asleep_min": "bad"}]
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], nights=nights)
    result = _sync(eva01_ctx)
    assert result["status"] == "succeeded" and result["counts"]["samples_deleted"] == 1


def test_each_device_keeps_the_start_of_an_earlier_unidentified_failure(eva01_ctx, clock):
    eva01_ctx.config["eva01_backfill_days"] = 365
    t0 = clock.current
    eva01_ctx.tool_handlers["eva01_health"] = _handler([])  # no device reported yet: the sync fails
    assert _sync(eva01_ctx)["status"] == "failed"
    clock.current = t0 + timedelta(days=3)
    other = {**DEVICE, "id": "dev-bbbb-2222", "name": "Test iPad"}
    starts = []
    eva01_ctx.tool_handlers["eva01_health"] = _recording(starts, devices=(DEVICE, other), days=_steps(clock.current))
    _sync(eva01_ctx)
    first = (t0 - timedelta(days=364)).isoformat()
    assert {device: min(day for d, day in starts if d == device) for device, _ in starts} == {
        DEVICE["id"]: first, other["id"]: first}


def test_a_rejected_value_next_to_a_malformed_one_does_not_fail_the_window(eva01_ctx):
    days = [{"date": _days_ago(1), "metrics": {"body_mass": {"avg": 154, "unit": "lb"}}},
            {"date": _days_ago(0), "metrics": {"steps": "many"}}]
    eva01_ctx.tool_handlers["eva01_health"] = _handler([DEVICE], days=days)
    result = _sync(eva01_ctx)
    assert result["status"] == "succeeded"
    assert result["counts"]["values_rejected"] == 1 and result["counts"]["skip_reasons"]["metrics"]["unit"] == 1
    assert "unreadable_kinds" not in result["counts"]
