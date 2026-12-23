import json
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from threading import Event

import pytest

from caduceus import ops
from caduceus.core import sources
from caduceus.core.db import open_vault, write_txn
from caduceus.health import conduit, trends
from caduceus.tools import ToolError, make_handler

TODAY = date(2024, 3, 10)
DAY = TODAY.isoformat()
DEVICE = "synthetic-phone"
_FIELDS = {"daily": "days", "sleep": "nights", "workouts": "workouts"}


def _reply(**fields):
    return {"ok": True, "device": DEVICE, "last_sync": "2024-03-10T12:00:00Z", **fields}


def overview(metrics=("steps",), zone="America/Los_Angeles"):
    return _reply(devices=[{"id": DEVICE, "name": "Synthetic phone", "time_zone": zone,
                            "metrics": {name: {"grains": ["daily"]} for name in metrics}}])


def server(*, device=None, days=None, nights=None, workouts=None):
    if days is nights is workouts is None:
        days = [{"date": DAY, "steps": 1}]  # a first sync with nothing in Conduit fails
    records = {"days": days or [], "nights": nights or [], "workouts": workouts or []}

    def call(args):
        action = args["action"]
        if action == "overview":
            return device if device is not None else overview()
        field = _FIELDS[action]
        return _reply(**{field: records[field]})

    return call


@pytest.fixture
def fake_registry(fake_ctx):
    """Conduit as Hermes's public plugin API shows it: the plugin is loaded and its tool is dispatched by name."""
    def install(call=None, *, as_json=False):
        seen = []
        if call is None:
            return seen

        def conduit_health(args, **kwargs):
            assert set(kwargs) == {"session_id"}
            seen.append((dict(args), kwargs["session_id"]))
            result = call(args)
            return json.dumps(result) if as_json else result

        fake_ctx.plugins.add(conduit.CONDUIT_PLUGIN)
        fake_ctx.tool_handlers["conduit_health"] = conduit_health
        return seen

    return install


def _sync(call, samples, vault, *, days=1, today=TODAY):
    return conduit.sync_conduit(call, samples, vault, backfill_days=days, today=today)


def test_conduit_pages_oldest_first_and_batches_only_mapped_metrics(samples, vault):
    seen = []
    available = [*conduit._METRICS, "unknown_synthetic_metric"]
    respond = server(device=overview(available))

    def call(args):
        seen.append(args)
        return respond(args)

    result = _sync(call, samples, vault, days=200)
    assert result.status == "succeeded", result.warnings
    assert seen[0] == {"action": "overview"}
    starts = [TODAY - timedelta(days=199), TODAY - timedelta(days=107), TODAY - timedelta(days=15)]
    for i, start in enumerate(starts):
        end = min(start + timedelta(days=91), TODAY)
        batch = seen[1 + 5*i:6 + 5*i]
        assert [req["action"] for req in batch] == ["daily", "daily", "daily", "sleep", "workouts"]
        assert {(req["from"], req["to"]) for req in batch} == {(start.isoformat(), end.isoformat())}
        assert [len(req["metrics"]) for req in batch[:3]] == [8, 8, 6]
        assert [name for req in batch[:3] for name in req["metrics"]] == list(conduit._METRICS)
    assert len(seen) == 16
    info = sources.run_info(vault, result.run_id)
    assert info["file"] == "Conduit (Synthetic phone)"
    assert info["parser"] == "conduit_sync" and info["parser_version"] == "1"
    assert info["progress"] == {"windows_done": 15, "windows_total": 15}


def test_daily_sleep_and_workout_rows_replace_on_overlap(samples, vault):
    device = overview(["steps", "body_fat_percentage", "heart_rate", "resting_heart_rate"])
    workout = {"start": "2024-03-10T09:30:00-07:00", "end": "2024-03-10T10:00:00-07:00", "value": 8,
               "unit": "km", "activity": "Synthetic walk", "source": "Synthetic watch", "laps": 4, "other": True}
    first = _sync(server(device=device, days=[{"date": DAY, "steps": 1000, "body_fat_percentage": 24,
                                              "heart_rate": {"avg": 65, "min": 50, "max": 80},
                                              "resting_heart_rate": {"min": 50}}],
                         nights=[{"night_ending": DAY, "asleep": 480, "wake_time": "2024-03-10T07:00:00-07:00"}],
                         workouts=[workout]), samples, vault)
    assert first.status == "succeeded", first.warnings
    assert first.counts["samples"] == 4 and first.counts["workouts"] == 1
    stored = {row["type"]: row for row in samples.execute("SELECT * FROM sample")}
    step = stored[trends.type_id("steps")]
    assert (step["start_utc"], step["end_utc"], step["tz_offset_min"], step["local_day"]) == (
        "2024-03-10T08:00:00Z", "2024-03-11T07:00:00Z", -480, DAY)
    assert (step["provider"], step["source_name"], step["value"]) == ("conduit", "Conduit (Synthetic phone)", 1000)
    assert stored[trends.type_id("body_fat")]["value"] == pytest.approx(0.24)
    assert stored[trends.type_id("heart_rate")]["value"] == 65
    assert trends.type_id("resting_heart_rate") not in stored
    sleep = stored[trends.type_id("sleep_hours")]
    assert (sleep["start_utc"], sleep["end_utc"], sleep["tz_offset_min"], sleep["local_day"]) == (
        "2024-03-10T06:00:00Z", "2024-03-10T14:00:00Z", -420, DAY)
    assert sleep["unit"] == "h" and sleep["value_text"] == "HKCategoryValueSleepAnalysisAsleepUnspecified"
    row = samples.execute("SELECT * FROM workout").fetchone()
    assert (row["type"], row["source_name"], row["duration"], row["duration_unit"]) == (
        "Synthetic walk", "Synthetic watch", 1800, "s")
    assert json.loads(row["statistics_json"]) == {"value": 8, "laps": 4}

    next_day = TODAY + timedelta(days=1)
    second = _sync(server(device=device, days=[{"date": DAY, "steps": 2000}],
                          nights=[{"night_ending": DAY, "asleep": 780},
                                  {"night_ending": next_day.isoformat(), "asleep": 1441},
                                  {"night_ending": next_day.isoformat(), "asleep": 0}],
                          workouts=[workout]), samples, vault, today=next_day)
    assert second.status == "succeeded", second.warnings
    assert second.source_id == first.source_id and second.counts["since"] == "2024-03-08"
    assert (second.counts["samples"], second.counts["samples_replaced"], second.counts["workouts"]) == (2, 2, 0)
    assert second.counts["entries_skipped"] == 1  # the 1441-minute night; an in-bed-only night is not an error
    new_sleep = samples.execute("SELECT * FROM sample WHERE type=?", (trends.type_id("sleep_hours"),)).fetchone()
    assert (new_sleep["id"], new_sleep["start_utc"], new_sleep["end_utc"]) == (
        sleep["id"], "2024-03-10T06:00:00Z", "2024-03-10T19:00:00Z")
    # The day came back without the body fat and heart rate that were requested, so those two are gone.
    assert second.counts["samples_deleted"] == 2
    assert {row[0] for row in samples.execute("SELECT type FROM sample")} == {
        trends.type_id("steps"), trends.type_id("sleep_hours")}
    assert samples.execute("SELECT count(*) FROM workout").fetchone()[0] == 1
    points = trends.trend(samples, "sleep_hours", bucket="day")["points"]
    assert [(point["day"], point["value"]) for point in points] == [(DAY, 13)]


def test_naive_sleep_wake_time_uses_device_zone_on_dst_day(samples, vault):
    result = _sync(server(nights=[{"night_ending": DAY, "asleep": 480, "wake_time": DAY + "T07:00:00"}]),
                   samples, vault)
    assert result.status == "succeeded" and result.counts["entries_skipped"] == 0
    row = samples.execute("SELECT start_utc,end_utc,tz_offset_min,local_day FROM sample").fetchone()
    assert tuple(row) == ("2024-03-10T06:00:00Z", "2024-03-10T14:00:00Z", -420, DAY)


def test_v044_vault_index_allows_repeated_syncs_but_keeps_file_uniqueness(samples, tmp_path):
    path = tmp_path / "v044.db"
    file = tmp_path / "synthetic.xml"
    file.write_text("<HealthData/>")
    with closing(open_vault(path)) as vault:
        with write_txn(vault):
            vault.execute("DROP INDEX import_run_once")
            vault.execute("CREATE UNIQUE INDEX import_run_once ON import_run(source_id,parser,parser_version) "
                          "WHERE status='succeeded' AND parser <> 'hae_sync'")
        src, _ = sources.store_source(vault, file, "apple_health")
        run = sources.begin_run(vault, src, "apple_health", "1")
        sources.finish_import(vault, run.id, counts={}, status="succeeded")

    with closing(open_vault(path)) as vault:
        for _ in range(2):
            assert _sync(server(), samples, vault).status == "succeeded"
        assert sources.run_info(vault, run.id)["status"] == "succeeded"
        duplicate = sources.begin_run(vault, src, "apple_health", "1")
        with pytest.raises(sqlite3.IntegrityError):
            sources.finish_import(vault, duplicate.id, counts={}, status="succeeded")


def test_in_bed_only_nights_do_not_fail_the_sync(samples, vault):
    # An iPhone without a watch or ring records time in bed but no sleep; HAE treats these the same way.
    result = _sync(server(days=[{"date": DAY, "steps": 10}],
                          nights=[{"night_ending": DAY, "asleep": 0, "in_bed": 420}]), samples, vault)
    assert result.status == "succeeded", result.warnings
    assert result.counts["entries_skipped"] == 0 and "unreadable_kinds" not in result.counts
    assert samples.execute("SELECT count(*) FROM sample WHERE type=?",
                           (trends.type_id("sleep_hours"),)).fetchone()[0] == 0


def test_zero_sleep_correction_removes_sample_and_rollup(samples, vault):
    first = _sync(server(nights=[{"night_ending": DAY, "asleep": 480}]), samples, vault)
    assert first.status == "succeeded", first.warnings
    points = trends.trend(samples, "sleep_hours", bucket="day")["points"]
    assert [(point["day"], point["value"]) for point in points] == [(DAY, 8)]

    corrected = _sync(server(nights=[{"night_ending": DAY, "asleep": 0}]), samples, vault)
    assert corrected.status == "succeeded", corrected.warnings
    assert corrected.counts["entries_skipped"] == 0
    assert samples.execute("SELECT 1 FROM sample WHERE type=? AND local_day=?",
                           (trends.type_id("sleep_hours"), DAY)).fetchone() is None
    assert not trends.trend(samples, "sleep_hours", bucket="day")["points"]


def test_unknown_time_zone_falls_back_once(samples, vault):
    respond = server(device=overview(zone="Not/A/Zone"), days=[{"date": DAY, "steps": 42}])
    result = _sync(respond, samples, vault)
    assert result.status == "succeeded" and len(result.warnings) == 1 and "Used UTC" in result.warnings[0]
    assert tuple(samples.execute("SELECT start_utc,tz_offset_min FROM sample").fetchone()) == (DAY + "T00:00:00Z", 0)


def test_truncated_workout_window_retries_halves_oldest_first(samples, vault):
    dates = []
    respond = server()

    def call(args):
        if args["action"] != "workouts":
            return respond(args)
        dates.append((args["from"], args["to"]))
        return _reply(workouts=[], truncated=len(dates) == 1)

    result = _sync(call, samples, vault, days=4)
    assert result.status == "succeeded" and result.counts["windows"] == 5
    assert dates == [("2024-03-07", DAY), ("2024-03-07", "2024-03-08"), ("2024-03-09", DAY)]


@pytest.mark.parametrize("whole_run", [True, False])
def test_unreadable_run_keeps_first_start_for_retry(samples, vault, whole_run):
    respond = server()

    def call(args):
        if args["action"] == "overview" or (not whole_run and args["action"] != "sleep"):
            return respond(args)
        return {"ok": False, "error": "unavailable", "note": "synthetic private text"}

    failed = _sync(call, samples, vault, days=5)
    assert failed.status == "failed" and failed.counts["since"] == "2024-03-06"
    assert "sleep" in failed.counts["unreadable_kinds"]
    assert "synthetic private text" not in str(sources.run_info(vault, failed.run_id))
    if whole_run:
        assert "None of Conduit's replies could be read" in failed.warnings[-1]
    retried = _sync(respond, samples, vault, today=TODAY + timedelta(days=2))
    assert retried.status == "succeeded" and retried.counts["since"] == "2024-03-06"


@pytest.mark.parametrize("reply", [None, {"ok": False, "error": "unavailable"},
                                  _reply(), _reply(workouts=[], truncated=True)],
                         ids=["none", "tool-error", "missing-list", "truncated"])
def test_one_unreadable_window_fails_even_when_same_kind_was_read(samples, vault, reply):
    start = (TODAY - timedelta(days=92)).isoformat()
    respond = server(days=[{"date": start, "steps": 4000}])

    def call(args):
        if args["action"] == "workouts" and args["from"] == DAY:
            return reply
        return respond(args)

    failed = _sync(call, samples, vault, days=93)
    assert failed.status == "failed" and failed.counts["since"] == start
    assert failed.counts["unreadable_kinds"] == ["workouts"]
    assert any("workouts" in warning and f"{DAY} to {DAY}" in warning for warning in failed.warnings)
    assert samples.execute("SELECT value FROM sample").fetchone()[0] == 4000
    assert samples.execute("SELECT value FROM daily_rollup").fetchone()[0] == 4000
    retried = _sync(respond, samples, vault, today=TODAY + timedelta(days=2))
    assert retried.status == "succeeded" and retried.counts["since"] == start
    assert retried.counts["samples_replaced"] == 1


@pytest.mark.parametrize("status, error", [("failed", RuntimeError), ("interrupted", InterruptedError),
                                          ("cancelled", None)])
def test_rollups_refresh_after_partial_failure_or_interruption_but_not_cancel(samples, vault, status, error):
    cancel = Event()
    respond = server(days=[{"date": DAY, "steps": 3000}])

    def call(args):
        if args["action"] == "sleep":
            if error:
                raise error("synthetic interruption")
            cancel.set()
        return respond(args)

    result = conduit.sync_conduit(call, samples, vault, backfill_days=1, today=TODAY, cancel=cancel)
    assert result.status == status
    assert samples.execute("SELECT value FROM sample").fetchone()[0] == 3000
    points = trends.trend(samples, "steps", bucket="day")["points"]
    assert [point["value"] for point in points] == ([] if status == "cancelled" else [3000])


def test_retry_rebuilds_rollups_from_an_interrupted_run_even_if_new_calls_fail(samples, vault):
    cancel = Event()
    respond = server(days=[{"date": DAY, "steps": 3000}])

    def stop_after_daily(args):
        if args["action"] == "sleep":
            cancel.set()
        return respond(args)

    stopped = conduit.sync_conduit(stop_after_daily, samples, vault, backfill_days=1, today=TODAY, cancel=cancel)
    with write_txn(vault):
        vault.execute("UPDATE import_run SET status='running',finished_at=NULL,errors_json='[]',counts_json=? "
                      "WHERE id=?", (json.dumps({"since": DAY, "through": DAY}), stopped.run_id))
    assert samples.execute("SELECT count(*) FROM daily_rollup").fetchone()[0] == 0

    denied = _sync(lambda args: overview() if args["action"] == "overview" else
                   {"ok": False, "error": "subagent"}, samples, vault)
    assert denied.status == "failed" and denied.counts["samples"] == 0
    assert sources.run_info(vault, stopped.run_id)["status"] == "interrupted"
    assert samples.execute("SELECT value FROM daily_rollup").fetchone()[0] == 3000


def test_unreadable_overview_preserves_first_backfill_until_device_is_known(samples, vault):
    first = _sync(lambda _: None, samples, vault, days=5)
    assert first.status == "failed" and first.counts["since"] == "2024-03-06"
    retry = _sync(server(), samples, vault, today=TODAY + timedelta(days=2))
    assert retry.status == "succeeded" and retry.counts["since"] == "2024-03-06"
    assert retry.source_id != first.source_id
    later = _sync(server(), samples, vault, today=TODAY + timedelta(days=3))
    assert later.status == "succeeded" and later.counts["since"] == DAY


@pytest.mark.parametrize("error, message", list(conduit._ERRORS.items()))
def test_access_errors_end_run_without_reading_windows(samples, vault, error, message):
    def call(args):
        assert args == {"action": "overview"}
        return {"ok": False, "error": error, "note": "synthetic private text"}

    result = _sync(call, samples, vault)
    assert result.status == "failed" and result.warnings == [message]
    assert sources.run_info(vault, result.run_id)["counts"]["since"] == DAY


def test_auto_sync_forwards_session_and_keeps_single_source_shape(fake_ctx, fake_registry, vault, monkeypatch):
    respond = server()
    seen = fake_registry(respond, as_json=True)
    dispatches = []
    submit = ops.jobs.submit

    def track(key, fn, **kwargs):
        dispatches.append(key)
        return submit(key, fn, **kwargs)

    monkeypatch.setattr(ops.jobs, "submit", track)
    fake_ctx.config["conduit_backfill_days"] = 1
    handle = make_handler("caduceus_capture", fake_ctx)
    session = "synthetic/session+123"
    result = json.loads(handle({"op": "sync"}, session_id=session, task_id="ignored"))
    assert result["status"] == "succeeded" and result["kind"] == "conduit_sync"
    assert set(result) == {"file", "kind", "source_id", "status", "run_id", "counts", "warnings"}
    assert result["counts"]["since"] == result["counts"]["through"]
    assert dispatches == ["conduit-sync:" + DEVICE]
    assert [args["action"] for args, _ in seen] == ["overview", "daily", "sleep", "workouts"]
    assert all(sid is session for _, sid in seen)
    info = sources.run_info(vault, result["run_id"])
    assert info["progress"]["reported"] == 1


def _device_server(first_name="Synthetic phone", second_name="Synthetic watch"):
    second_id = "other-device"
    first, = overview()["devices"]
    devices = [{**first, "name": first_name}, {**first, "id": second_id, "name": second_name}]
    device_steps = {DEVICE: 8000, second_id: 7900}

    def call(args):
        action = args["action"]
        if action == "overview":
            return _reply(devices=devices)
        # The device that synced last can change between calls. This one wins if the request omits the ID.
        requested = args.get("device", second_id)
        entries = [{"date": args["to"], "steps": device_steps[requested]}] if action == "daily" else []
        return _reply(device=requested, **{_FIELDS[action]: entries})

    return call


def test_every_data_request_pins_device_even_if_another_synced_last(samples, vault):
    respond = _device_server()
    assert respond({"action": "daily", "to": DAY})["days"][0]["steps"] == 7900
    calls = []

    def call(args):
        calls.append(args)
        return respond(args)

    result = _sync(call, samples, vault)
    assert result.status == "succeeded"
    assert [(r["action"], r.get("device")) for r in calls] == [
        ("overview", None), ("daily", DEVICE), ("sleep", DEVICE), ("workouts", DEVICE)]
    assert samples.execute("SELECT value FROM sample").fetchone()[0] == 8000


@pytest.mark.parametrize("names, labels", [
    (("Synthetic phone", "Synthetic watch"), ("Synthetic phone", "Synthetic watch")),
    (("Same name", "Same name"), (DEVICE[:8], "other-device"[:8])),
    ((None, "Synthetic watch"), (DEVICE[:8], "Synthetic watch")),
])
def test_syncs_all_devices_and_uses_largest_steps_source(fake_ctx, fake_registry, samples, monkeypatch, names, labels):
    seen = fake_registry(_device_server(*names))
    fake_ctx.config["conduit_backfill_days"] = 1
    keys = []
    submit = ops.jobs.submit

    def track(key, fn, **kwargs):
        keys.append(key)
        return submit(key, fn, **kwargs)

    monkeypatch.setattr(ops.jobs, "submit", track)
    result = ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync", "source": "conduit"})
    assert result["status"] == "succeeded"
    assert list(result["sources"]) == [f"conduit ({label})" for label in labels]
    assert len({item["source_id"] for item in result["sources"].values()}) == 2
    assert keys == [f"conduit-sync:{DEVICE}", "conduit-sync:other-device"]
    assert sum(args["action"] == "overview" for args, _ in seen) == 1
    assert {tuple(row) for row in samples.execute("SELECT source_name,value FROM sample")} == {
        (f"Conduit ({labels[0]})", 8000), (f"Conduit ({labels[1]})", 7900)}
    assert samples.execute("SELECT value FROM daily_rollup WHERE metric='steps'").fetchone()[0] == 8000

    # A prior sync may have stored the same display name for two distinct devices.
    with write_txn(samples):
        samples.execute("UPDATE sample SET source_name='Conduit'")
    trends.recompute_rollups(samples)
    assert samples.execute("SELECT value FROM daily_rollup WHERE metric='steps'").fetchone()[0] == 8000


def test_missing_conduit_does_not_start_run_and_auto_falls_back(fake_ctx, fake_registry, vault):
    seen = fake_registry()
    with pytest.raises(ToolError, match="Conduit is not installed in this Hermes profile"):
        ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync", "source": "conduit"})
    assert not seen and sources.recent_runs(vault) == []
    missing_mcp = ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync"})
    assert missing_mcp["status"] == "failed" and "cannot give plugins MCP access" in missing_mcp["error"]

    fake_ctx.call_mcp = lambda *a, **kw: {"data": {"metrics": [], "workouts": []}}
    fake_ctx.config["hae_backfill_days"] = 1
    result = ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync"})
    assert result["status"] == "succeeded" and result["kind"] == "hae_sync"
    assert result["file"] == "Health Auto Export (MCP server health-auto-export)"
    assert set(result) == {"file", "kind", "source_id", "status", "run_id", "counts", "warnings"}


@pytest.mark.parametrize("reply", [_reply(devices=[]), {"ok": False, "error": "nothing_shared"}, None])
def test_auto_requires_shared_data_and_explicit_conduit_reports_error(fake_ctx, fake_registry, reply):
    seen = fake_registry(lambda args: reply)
    fake_ctx.call_mcp = lambda *a, **kw: {"data": {"metrics": [], "workouts": []}}
    fake_ctx.config.update(sync_sources=["auto", "auto"], conduit_backfill_days=1, hae_backfill_days=1)
    result = ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync"})
    assert result["status"] == "succeeded" and result["kind"] == "hae_sync"
    assert [args["action"] for args, _ in seen] == ["overview"]
    explicit = ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync", "source": "conduit"})
    assert explicit["status"] == "failed" and explicit["kind"] == "conduit_sync"
    message = conduit._ERRORS["nothing_shared"] if reply and not reply["ok"] else "overview could not be read"
    assert message in explicit["warnings"][-1]
    assert [args["action"] for args, _ in seen] == ["overview", "overview"]


@pytest.mark.parametrize("configured, warnings", [
    ([], []),
    (["private typo", {"unexpected": "synthetic"}],  # oura is a real source since Unit B
     ["Unknown health source in sync_sources: unknown", "Unknown health source in sync_sources: unknown"]),
])
def test_no_runnable_source_fails_and_hides_unknown_config(fake_ctx, fake_registry, configured, warnings):
    seen = fake_registry(server())
    fake_ctx.config["sync_sources"] = configured
    result = ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync"})
    assert result == {"status": "failed", "error": "No health source to sync. Check sync_sources in the Caduceus config.",
                      "warnings": warnings}
    assert not seen


def test_sync_all_keeps_working_sources_and_distinct_provenance(fake_ctx, fake_registry):
    fake_registry(server())
    fake_ctx.config.update(sync_sources=["conduit", "hae"], conduit_backfill_days=1,
                           hae_mcp_server=DEVICE, hae_backfill_days=1,
                           source_preference=["steps:synthetic_unknown,hae,apple", "unknown:hae"])
    result = ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync", "source": "all"})
    assert result["status"] == "failed"
    assert result["sources"]["conduit"]["status"] == "succeeded"
    assert result["sources"]["hae"]["status"] == "failed"
    assert result["warnings"] == [trends.PREFERENCE_WARNING]

    fake_ctx.call_mcp = lambda *a, **kw: {"data": {"metrics": [], "workouts": []}}
    result = ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync"})
    assert result["status"] == "succeeded" and list(result["sources"]) == ["conduit", "hae"]
    assert result["sources"]["conduit"]["source_id"] != result["sources"]["hae"]["source_id"]


@pytest.mark.parametrize("hae_status, conduit_status, expected", [("busy", "succeeded", "busy"),
    ("running", "succeeded", "running"), ("failed", "running", "failed"), ("succeeded", "succeeded", "succeeded")])
def test_multi_source_worst_status_and_previous_sync(fake_ctx, monkeypatch, hae_status, conduit_status, expected):
    fake_ctx.config["sync_sources"] = ["hae", "conduit"]
    previous = {"status": "failed", "error": "synthetic failure", "import_run_id": 1}
    monkeypatch.setattr(ops, "_sync_hae", lambda *args: {"status": hae_status, "previous_sync": previous})
    monkeypatch.setattr(ops, "_sync_conduit", lambda *args: {"conduit": {"status": conduit_status}})
    out = ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync"})
    assert out == {"status": expected, "previous_sync": previous,
                   "sources": {"hae": {"status": hae_status, "previous_sync": previous},
                               "conduit": {"status": conduit_status}}}


def test_settings_include_configured_health_sources(fake_ctx, fake_registry):
    fake_registry(server())
    fake_ctx.config.update(hae_mcp_server="synthetic", source_preference=["steps:conduit,apple,hae"])
    health = json.loads(make_handler("caduceus_capture", fake_ctx)({"op": "settings"}))["health_sources"]
    assert set(health) == {"conduit", "eva01", "phone", "oura", "hae", "source_preference", "sync_sources"}
    assert health["conduit"] == {"available": True} and health["hae"] == {"server": "synthetic"}
    assert health["sync_sources"] == ["auto"]
    assert health["source_preference"]["steps"] == ["conduit", "apple", "hae", "eva01", "phone", "oura"]
