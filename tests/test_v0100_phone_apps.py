"""Synthetic caduceus-phone/1 protocol and 0.9.0 vault compatibility."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
import os
import subprocess
import sys
from threading import current_thread
from time import sleep

import pytest

from conftest import FakeCtx
from test_v070_o1_parity import _archive
from caduceus import ops, registration
from caduceus.core import db, jobs
from caduceus.health import phoneapp, trends
from caduceus.tools import ToolError

DAY = date(2026, 1, 16)
DEVICE = {"id": "device-1", "name": "Tracker", "time_zone": "UTC"}
RING = "ring:ring_health:Ring"
BAND = "band:band_health:Band: Home"
LISTS = {"daily": "days", "sleep": "nights", "workouts": "workouts"}
SESSION = "synthetic-main"


class Clock(datetime):
    instant = datetime(2026, 1, 16, 1, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz)


class HostDate(date):
    @classmethod
    def today(cls):
        return Clock.instant.date()


class Bus(FakeCtx):
    """One profile with namespaced emission, a single delivery worker and first-wins tool names."""

    def __init__(self, executor, apps):
        super().__init__({"phone_apps": apps, "phone_backfill_days": 1, "eva01_backfill_days": 1})
        self.executor = executor
        self.callbacks = defaultdict(list)
        self.query_ids = []
        self.calls = []

    def subscribe(self, event, callback, *, owner="caduceus"):
        self.callbacks[event].append((owner, callback))

    def emit(self, event, payload, *, owner="caduceus"):
        assert ":" not in event
        if event == "phone_app_query":
            self.query_ids.append(payload["query_id"])
        matching = tuple(self.callbacks[f"{owner}:{event}"])
        for subscriber, callback in matching:
            self.executor.submit(self.deliver, f"{owner}:{event}", subscriber, callback, payload)
        return len(matching)

    def deliver(self, event, owner, callback, payload):
        if (owner, callback) in self.callbacks[event]:
            callback(**payload)

    def load(self, plugin, handler, *, tool=None, declare=True, delay=0, reply_id=lambda query: query):
        tool = tool or f"{plugin}_health"
        self.plugins.add(plugin)
        if tool in self.tool_handlers:  # Registration refused. A compliant app never declares it.
            return None
        self.tool_handlers[tool] = handler
        if declare:
            def answer(query_id):
                if delay:
                    sleep(delay)
                self.emit("phone_app", {"tool": tool, "contract": phoneapp.CONTRACT,
                                        "query_id": reply_id(query_id)}, owner=plugin)
            self.subscribe("caduceus:phone_app_query", answer, owner=plugin)
        return handler

    def unload(self, plugin):
        self.plugins.remove(plugin)
        self.tool_handlers.pop(f"{plugin}_health", None)
        for entries in self.callbacks.values():
            entries[:] = [(owner, fn) for owner, fn in entries if owner != plugin]

    def dispatch_tool(self, tool_name, args, **context):
        self.calls.append((tool_name, args, context.get("session_id"), current_thread().name))
        return super().dispatch_tool(tool_name, args, **context)


@pytest.fixture
def bus(monkeypatch):
    monkeypatch.setattr(Clock, "instant", datetime(2026, 1, 16, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(phoneapp, "datetime", Clock)
    monkeypatch.setattr(ops, "date", HostDate)
    monkeypatch.setattr(registration, "_DECLARATION_WAIT_S", 0.25)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="synthetic-events") as executor:
        yield lambda *apps: Bus(executor, list(apps))


def overview(*devices):
    return {"ok": True, "contract": phoneapp.CONTRACT, "devices": list(devices or [DEVICE])}


def response(kind, *rows, truncated=False):
    return {"ok": True, "truncated": truncated, LISTS[kind]: list(rows)}


def day(when=DAY, **metrics):
    return {"date": str(when), "metrics": metrics}


def night(when=DAY, minutes=420, wake=None):
    return {"date": str(when), "asleep_min": minutes, "wake_time": wake or f"{when}T07:15:00Z"}


def workout(when=DAY, **fields):
    return {"id": "workout-1", "date": str(when), "type": "running", "duration_min": 31.5, **fields}


def handler(*, rows=None, top=None, override=None, legacy=False):
    rows = {"daily": [day(steps=1)]} if rows is None else rows  # a first sync with nothing in the app fails
    def call(args, **_context):
        kind = args["kind"]
        reply = override(args) if override else None
        if reply is None:
            if kind == "overview":
                reply = top if top is not None else overview()
            else:
                entries = rows.get(kind, ())
                reply = response(kind, *(row for row in entries if args["start_date"] <= row["date"] < args["end_date"]))
                if legacy:
                    reply.pop("truncated")
        return json.dumps(reply)
    return call


def capture(ctx, **args):
    return ops.dispatch(ctx, "caduceus_capture", args, session_id=SESSION)


def sync(ctx, source="phone"):
    return capture(ctx, op="sync", source=source)


def device_result(result, label="Ring", key=DEVICE["id"]):
    return result["sources"][label]["sources"][key]


def sample_values(samples):
    return {(r["type"], r["local_day"]): r["value"] for r in samples.execute("SELECT * FROM sample")}


def test_two_apps_and_eva01_keep_distinct_rows_keys_and_results(bus, samples, vault, monkeypatch):
    ctx = bus("ring:ring_health:eva01", BAND)
    keys = []
    submit = jobs.submit

    def record(key, fn, **kw):
        keys.append(key)
        return submit(key, fn, **kw)

    monkeypatch.setattr(jobs, "submit", record)
    rows = {"daily": [day(steps=600, heart_rate=60)], "sleep": [night(minutes=360)], "workouts": [workout()]}
    ctx.load("ring", handler(rows=rows), declare=True)
    ctx.load("band", handler(rows={**rows, "daily": [day(steps=900, heart_rate=80)],
                                   "sleep": [night(minutes=480)]}))
    ctx.plugins.add("eva-pocket")
    ctx.tool_handlers["eva01_health"] = handler(rows={**rows, "daily": [day(steps=300)]}, legacy=True)
    registration.register(ctx)
    result = sync(ctx)
    assert result["status"] == "succeeded"
    assert list(result["sources"]) == ["eva01", "Band: Home"]
    assert result["sources"]["eva01"]["status"] == "succeeded"
    assert device_result(result, "Band: Home")["status"] == "succeeded"
    assert {key.removeprefix("phone-sync:") for key in keys} == {
        json.dumps(("ring", "ring_health", DEVICE["id"]), separators=(",", ":")),
        json.dumps(("band", "band_health", DEVICE["id"]), separators=(",", ":")),
    }
    rollups = {row["metric"]: row["value"] for row in samples.execute("SELECT * FROM daily_rollup")}
    assert rollups == {"steps": 900, "heart_rate": 70, "sleep_hours": 8}

    ctx.config["sync_sources"] = ["eva01", "phone"]
    result = sync(ctx, "all")
    assert result["status"] == "succeeded" and list(result["sources"]) == ["eva01", "phone"]
    assert set(result["sources"]["phone"]["sources"]) == {"eva01", "Band: Home"}
    assert {row[0] for row in samples.execute("SELECT DISTINCT provider FROM sample")} == {"phone", "eva01"}
    assert samples.execute("SELECT count(DISTINCT dedupe_key), count(DISTINCT source_id) FROM workout").fetchone()[:] == (3, 3)
    assert vault.execute("SELECT count(DISTINCT source_id) FROM import_run").fetchone()[0] == 3
    assert samples.execute("SELECT value FROM daily_rollup WHERE metric='steps'").fetchone()[0] == 300
    assert {call[2] for call in ctx.calls} == {SESSION}
    assert all(call[3].startswith("caduceus-job-") for call in ctx.calls if call[1]["kind"] != "overview")

    ctx.tool_handlers["ring_health"] = handler(top={"ok": False, "error": "unauthorized", "message": "private text"})
    result = sync(ctx)
    assert result["status"] == "failed" and result["sources"]["eva01"]["status"] == "failed"
    assert "not authorized" in device_result(result, "eva01", "")["warnings"][-1]
    assert device_result(result, "Band: Home")["status"] == "succeeded"
    assert "private text" not in json.dumps(result)


@pytest.mark.parametrize("case", ["silent", "foreign_namespace", "wrong_tool", "wrong_contract", "rejected", "unloaded",
                                  "bad_suffix"])
def test_declaration_rejects_before_any_dispatch(bus, case):
    tool = "ring_status" if case == "bad_suffix" else "ring_health"
    ctx = bus(f"ring:{tool}:Ring")
    registration.register(ctx)
    if case == "rejected":
        ctx.tool_handlers[tool] = handler()
        assert ctx.load("ring", handler()) is None
    elif case != "unloaded":
        ctx.load("ring", handler(), tool=tool, declare=case == "bad_suffix")
    if case in ("foreign_namespace", "wrong_tool", "wrong_contract"):
        owner = "band" if case == "foreign_namespace" else "ring"
        declared = "other_health" if case == "wrong_tool" else tool
        contract = "caduceus-phone/2" if case == "wrong_contract" else phoneapp.CONTRACT
        ctx.subscribe("caduceus:phone_app_query", lambda query_id: ctx.emit(
            "phone_app", {"query_id": query_id, "tool": declared, "contract": contract}, owner=owner), owner=owner)
    assert sync(ctx)["sources"]["Ring"]["status"] == "failed"
    assert ctx.calls == [] and len(ctx.query_ids) == 1


def test_sync_on_event_worker_fails_before_emitting_or_dispatching(bus, monkeypatch):
    ctx = bus(RING)
    ctx.load("ring", handler())

    def sync_on_worker():
        with monkeypatch.context() as worker_patch:
            worker_patch.setattr(current_thread(), "name", "hermes-plugin-events")
            return sync(ctx)

    result = ctx.executor.submit(sync_on_worker).result(timeout=5)
    assert result["sources"]["Ring"]["status"] == "failed"
    assert ctx.query_ids == [] and ctx.calls == []


@pytest.mark.parametrize("silent_listener", [False, True], ids=["zero-emitted", "no-answer"])
def test_missing_declaration_can_retry_with_zero_dispatch_on_failure(bus, silent_listener):
    ctx = bus(RING)
    ctx.load("ring", handler(), declare=False)
    if silent_listener:
        ctx.subscribe("caduceus:phone_app_query", lambda **_: None, owner="ring")

    result = sync(ctx)["sources"]["Ring"]
    assert result["status"] == "failed"
    assert len(ctx.query_ids) == 1 and ctx.calls == []

    ctx.unload("ring")
    ctx.load("ring", handler())
    assert sync(ctx)["status"] == "succeeded"
    assert len(set(ctx.query_ids)) == 2 and {call[0] for call in ctx.calls} == {"ring_health"}


@pytest.mark.parametrize("band_answers", [False, True])
def test_listed_app_cannot_answer_for_another_listed_app(bus, band_answers):
    ctx = bus(RING, BAND)
    ctx.load("ring", handler(), declare=False)
    ctx.load("band", handler(), declare=band_answers)
    ctx.subscribe("caduceus:phone_app_query", lambda query_id: ctx.emit(
        "phone_app", {"query_id": query_id, "tool": "band_health", "contract": phoneapp.CONTRACT}, owner="ring"),
        owner="ring")

    result = sync(ctx)
    assert result["sources"]["Ring"]["status"] == "failed"
    assert result["sources"]["Band: Home"]["status"] == ("succeeded" if band_answers else "failed")
    assert {call[0] for call in ctx.calls} == ({"band_health"} if band_answers else set())


def test_register_defers_phone_config_and_subscription_until_sync(bus, monkeypatch):
    ctx = bus(RING)
    ctx.load("ring", handler())
    config_read = ctx.get_config
    reads = []

    def get_config(key, default=None):
        reads.append(key)
        return config_read(key, default)

    monkeypatch.setattr(ctx, "get_config", get_config)
    assert registration.register(ctx) is True
    assert reads == [] and not ctx.callbacks["ring:phone_app"]
    assert sync(ctx)["status"] == "succeeded"
    assert "phone_apps" in reads and len(ctx.callbacks["ring:phone_app"]) == 1


def test_fresh_queries_profiles_reloads_and_late_answers(bus):
    early, late = bus(RING), bus(RING)
    early.load("ring", handler(), delay=0.03)
    registration.register(early)
    registration.register(late)
    late.load("ring", handler(), declare=False)
    assert not early.callbacks["ring:phone_app"]
    assert sync(early)["status"] == "succeeded"
    assert sync(late)["status"] == "failed" and late.calls == []
    assert sync(early)["status"] == "succeeded"
    assert len(early.callbacks["ring:phone_app"]) == 1
    assert len(set(early.query_ids + late.query_ids)) == 3
    assert capture(early, op="settings")["health_sources"]["phone"]["apps"] == [
        {"plugin": "ring", "tool": "ring_health", "label": "Ring", "loaded": True, "declared": True}]

    previous_query = early.query_ids[-1]
    early.calls.clear()
    early.unload("ring")
    assert sync(early)["status"] == "failed" and early.calls == []
    early.load("ring", handler(), reply_id=lambda _: previous_query)
    assert sync(early)["status"] == "failed" and early.calls == []
    early.unload("ring")
    early.load("ring", handler(), delay=0.03)
    assert sync(early)["status"] == "succeeded"
    assert len(early.callbacks["ring:phone_app"]) == 1

    late.config["phone_apps"].append(BAND)
    late.load("band", handler())
    result = sync(late)
    assert result["status"] == "failed" and result["sources"]["Band: Home"]["status"] == "succeeded"
    assert len(late.callbacks["band:phone_app"]) == 1
    assert {call[0] for call in late.calls} == {"band_health"}


@pytest.mark.parametrize("apps", [[RING, "band:band_health:Ring"], [RING, "ring:ring_health:Again"],
                                 ["eva-pocket:eva01_health:EVA01"], ["ring:ring_health"], ["ring::Name"]])
def test_invalid_config_never_dispatches(bus, apps):
    ctx = bus(*apps)
    ctx.load("ring", handler())
    ctx.load("band", handler())
    registration.register(ctx)
    with pytest.raises(ToolError, match="phone_apps|reserved"):
        sync(ctx)
    assert ctx.calls == [] and ctx.query_ids == []


def test_settings_config_only_empty_sync_and_marker_failure(bus):
    ctx = bus()
    registration.register(ctx)
    handle = ctx.tools["caduceus_capture"]["handler"]
    assert "config.yaml" in json.loads(handle({"op": "settings", "phone_apps": [RING]}))["error"]
    assert sync(ctx) == {"status": "succeeded", "sources": {}}
    assert ctx.calls == [] and ctx.query_ids == []
    ctx.config["phone_apps"] = [RING]
    ctx.load("ring", handler(top={"ok": True, "devices": [DEVICE]}))
    assert "must declare" in device_result(sync(ctx), key="")["warnings"][-1]
    assert [(tool, args, sid) for tool, args, sid, _ in ctx.calls] == [("ring_health", {"kind": "overview"}, SESSION)]


def test_auto_ignores_listed_phone_apps(bus, monkeypatch):
    ctx = bus(RING)
    ctx.load("ring", handler())
    registration.register(ctx)
    monkeypatch.setattr(ops.oura_auth, "status", lambda: {"connected": False})
    monkeypatch.setattr(ops, "_sync_hae", lambda *_: {"status": "succeeded", "kind": "hae_sync"})
    assert sync(ctx, "all") == {"status": "succeeded", "kind": "hae_sync"}
    assert ctx.calls == [] and ctx.query_ids == []


@pytest.mark.parametrize("bad", [[], {"days": []}, {"ok": 1, "truncated": False, "days": []},
                                 {"ok": True, "truncated": False}, {"ok": True, "truncated": False, "days": {}},
                                 {"ok": True, "days": [day(steps=123)]}, response("daily", day(steps=123), truncated=0),
                                 response("daily", day(steps=123), *([{}] * 400))])
def test_invalid_envelope_never_ingests(bus, samples, bad):
    ctx = bus(RING)
    ctx.load("ring", handler(override=lambda a: bad if a["kind"] == "daily" else None))
    result = device_result(sync(ctx))
    assert result["status"] == "failed" and result["counts"]["unreadable_kinds"] == ["metrics"]
    assert not sample_values(samples)


def test_truncated_parent_discarded_single_day_fails_and_complete_at_cap(bus, samples):
    ctx = bus(RING)
    ctx.config["phone_backfill_days"] = 2
    previous = DAY - timedelta(days=1)
    ctx.load("ring", handler(rows={"daily": [day(previous, steps=1)]}))
    assert sync(ctx)["status"] == "succeeded"
    next_day = DAY + timedelta(days=1)
    window_end = next_day + timedelta(days=1)

    def reply(args):
        if args["kind"] == "daily":
            width = (date.fromisoformat(args["end_date"]) - date.fromisoformat(args["start_date"])).days
            if width > 1:
                return response("daily", day(previous, steps=999), truncated=True)
            if args["start_date"] == str(next_day):
                return response("daily", day(next_day, steps=888), truncated=True)
            return response("daily", day(previous, steps=2)) if args["start_date"] == str(previous) else response("daily")
        if args["kind"] == "workouts":
            entries = [workout(next_day, id=f"workout-{i}") for i in range(500)]
            return response("workouts", *entries)
        return None

    Clock.instant += timedelta(days=1)
    ctx.tool_handlers["ring_health"] = handler(override=reply)
    ctx.calls.clear()
    result = device_result(sync(ctx))
    assert result["status"] == "failed" and result["counts"]["unreadable_kinds"] == ["metrics"]
    assert result["counts"]["windows_split"] > 0 and result["counts"]["workouts"] == 500
    assert sample_values(samples) == {(trends.type_id("steps"), str(previous)): 2}
    assert sum(args["kind"] == "workouts" for _, args, _, _ in ctx.calls) == 1
    assert any(args.get("end_date") == str(window_end) for _, args, _, _ in ctx.calls)
    ctx.tool_handlers["ring_health"] = handler(rows={"daily": [day(next_day, steps=3)]})
    result = device_result(sync(ctx))
    assert result["status"] == "succeeded" and result["counts"]["since"] == str(DAY - timedelta(days=2))


def test_explicit_deletes_require_a_well_formed_window_and_scope_workout_id_to_app(bus, samples):
    ctx = bus(RING, BAND)
    ctx.config["phone_backfill_days"] = 7
    previous = DAY - timedelta(days=1)
    ctx.load("ring", handler(rows={"daily": [day(DAY, steps=500, heart_rate=70), day(previous, steps=400)],
                                   "sleep": [night()], "workouts": [workout(), workout(previous, id="workout-2")]}))
    ctx.load("band", handler(rows={"workouts": [workout()]}))
    assert sync(ctx)["status"] == "succeeded"
    initial = sample_values(samples)
    ctx.tool_handlers["ring_health"] = handler(rows={})
    assert sync(ctx)["status"] == "succeeded" and sample_values(samples) == initial

    delete_workout = {"id": "workout-1", "date": str(previous), "deleted": True}
    delete_previous = {"id": "workout-2", "date": str(previous), "deleted": True}
    ctx.tool_handlers["ring_health"] = handler(rows={"daily": [day(DAY, steps=None), {"date": str(previous), "metrics": []}],
                                                    "workouts": [{"date": str(DAY)}, delete_previous],
                                                    "sleep": [night(minutes=0), night(previous, wake=f"{previous}T08:00:00")]})
    result = device_result(sync(ctx))
    assert result["status"] == "failed"
    assert result["counts"]["unreadable_kinds"] == ["metrics", "sleep", "workouts"]
    assert result["counts"]["skip_reasons"]["workouts"] == {"id": 1}
    assert sample_values(samples) == initial and samples.execute("SELECT count(*) FROM workout").fetchone()[0] == 3

    ctx.tool_handlers["ring_health"] = handler(rows={"daily": [day(DAY, steps=None), {"date": str(previous), "deleted": True}],
                                                    "workouts": [delete_workout], "sleep": [night(minutes=0)]})
    result = device_result(sync(ctx))
    assert result["status"] == "succeeded" and result["counts"]["samples_deleted"] == 3
    assert result["counts"]["workouts_deleted"] == 1
    assert sample_values(samples) == {(trends.type_id("heart_rate"), str(DAY)): 70}
    assert _rows(samples, "SELECT source_name FROM workout ORDER BY source_name") == [["Band: Home"], ["Ring"]]


def test_null_min_in_summary_stores_avg(bus, samples):
    ctx = bus(RING)
    ctx.load("ring", handler(rows={"daily": [day(
        heart_rate={"avg": 58, "min": None, "unit": "count/min"}, steps=10)]}))
    result = device_result(sync(ctx))
    assert result["status"] == "succeeded"
    assert result["counts"]["skip_reasons"]["metrics"] == {}
    assert sample_values(samples)[(trends.type_id("heart_rate"), str(DAY))] == 58


def test_summary_ignores_unusable_statistics_and_bare_wrong_shape_still_fails(bus, samples):
    ctx = bus(RING)
    ctx.load("ring", handler(rows={"daily": [day(
        heart_rate={"avg": "invalid", "latest": 61}, steps={"sum": float("inf"), "latest": 12},
        respiratory_rate={"avg": False, "latest": None}, exercise_time={"sum": "invalid", "latest": []})]}))
    result = device_result(sync(ctx))
    assert result["status"] == "succeeded"
    assert result["counts"]["skip_reasons"]["metrics"] == {"no_value": 2}
    assert result["counts"]["values_rejected"] == 2
    assert sample_values(samples) == {
        (trends.type_id("heart_rate"), str(DAY)): 61,
        (trends.type_id("steps"), str(DAY)): 12,
    }

    ctx.tool_handlers["ring_health"] = handler(rows={"daily": [day(steps="12")]})
    result = device_result(sync(ctx))
    assert result["status"] == "failed" and result["counts"]["unreadable_kinds"] == ["metrics"]
    assert result["counts"]["skip_reasons"]["metrics"] == {"number": 1}


def test_percentages_and_terminal_metric_rejects(bus, samples):
    ctx = bus(RING)
    ctx.load("ring", handler(rows={"daily": [day(oxygen_saturation=0.5, body_fat_percentage=101,
                                             heart_rate={"latest": 62, "avg": 59}, steps={"sum": 99, "latest": 80},
                                             distance_cycling={"sum": 4, "unit": "wrong"},
                                             heart_rate_variability={"min": 2})]}))
    result = device_result(sync(ctx))
    assert result["status"] == "succeeded"
    assert result["counts"]["skip_reasons"]["metrics"] == {"range": 1, "unit": 1, "no_value": 1}
    assert sample_values(samples) == {
        ("HKQuantityTypeIdentifierOxygenSaturation", str(DAY)): 0.005,
        (trends.type_id("heart_rate"), str(DAY)): 59,
        (trends.type_id("steps"), str(DAY)): 99,
    }
    ctx.tool_handlers["ring_health"] = handler(rows={"daily": [day(oxygen_saturation=-1, body_fat_percentage=100)]})
    assert device_result(sync(ctx))["counts"]["skip_reasons"]["metrics"] == {"range": 1}
    assert sample_values(samples)[("HKQuantityTypeIdentifierBodyFatPercentage", str(DAY))] == 1.0


@pytest.mark.parametrize("code, phrase", [("unauthorized", "not authorized"), ("nothing_shared", "has not shared"),
                                         ("unknown_device", "no longer recognizes"), ("invalid_date", "rejected"),
                                         ("temporarily_unavailable", "temporarily unavailable"), ("private-text", "could not read")])
def test_safe_error_mapping(bus, code, phrase):
    ctx = bus(RING)
    ctx.load("ring", handler(override=lambda a: {"ok": False, "error": code, "message": "private-text"}
                              if a["kind"] == "daily" else None))
    result = device_result(sync(ctx))
    assert result["status"] == "failed" and phrase in result["warnings"][-1]
    assert "private-text" not in json.dumps(result)


def test_device_time_and_named_nights_with_workout_intervals(bus, samples):
    ctx = bus(RING)
    local = DAY - timedelta(days=1)
    west = {**DEVICE, "time_zone": "Pacific/Honolulu"}
    bad = {**west, "id": "bad", "last_sync": f"{DAY}T01:00:00"}
    ctx.load("ring", handler(top=overview(west, bad), rows={
        "daily": [day(local, steps=300)],
        "sleep": [night(local, wake=f"{local - timedelta(days=1)}T18:00:00-10:00")],
        "workouts": [workout(local, start=f"{local}T23:40:00-10:00", end=f"{DAY}T00:05:00-10:00"),
                     workout(local, id="at-noon")],
    }))
    result = sync(ctx)
    assert result["status"] == "failed" and device_result(result)["status"] == "succeeded"
    assert "with an offset" in device_result(result, key="bad")["warnings"][-1]
    dated = [args for _, args, _, _ in ctx.calls if args["kind"] != "overview"]
    assert {(a["device_id"], a["start_date"], a["end_date"]) for a in dated} == {(DEVICE["id"], str(local), str(DAY))}
    assert trends.trend(samples, "sleep_hours", bucket="day")["points"] == [
        {"day": str(local), "value": 7.0, "n_days": 1, "sources": ["Ring (device-1)"]}]
    assert [tuple(row) for row in samples.execute("SELECT start_utc,duration FROM workout ORDER BY start_utc")] == [
        (f"{local}T22:00:00Z", 1890.0), (f"{DAY}T09:40:00Z", 1500.0)]


def test_travel_east_and_home_preserves_rows_and_watermark_progress(bus, samples):
    ctx = bus(RING)
    ctx.config["phone_backfill_days"] = 7
    home = {**DEVICE, "time_zone": "Europe/Berlin"}
    away = {**DEVICE, "time_zone": "Asia/Tokyo"}
    previous = DAY - timedelta(days=2)
    home_rows = {
        "workouts": [workout(previous, start=f"{previous}T20:00:00+01:00", end=f"{previous}T20:30:00+01:00")],
        "sleep": [night(previous, wake=f"{previous}T10:30:00+01:00")],
    }

    def stored_rows():
        return (_rows(samples, "SELECT * FROM sample ORDER BY id"),
                _rows(samples, "SELECT * FROM workout ORDER BY id"))

    ctx.load("ring", handler(top=overview(home), rows=home_rows))
    result = device_result(sync(ctx))
    assert result["status"] == "succeeded"
    assert result["counts"]["since"] == str(DAY - timedelta(days=6))
    initial = stored_rows()
    assert tuple(map(len, initial)) == (1, 1)

    ctx.tool_handlers["ring_health"] = handler(top=overview(away), rows=home_rows)
    for elapsed in range(1, 6):
        Clock.instant += timedelta(days=1)
        result = device_result(sync(ctx))
        assert result["status"] == "succeeded"
        assert result["counts"]["since"] == str(DAY + timedelta(days=elapsed - 8))
        assert stored_rows() == initial

    away_day = DAY + timedelta(days=4)
    all_rows = {
        "workouts": [*home_rows["workouts"], workout(
            away_day, id="away", start=f"{away_day}T01:00:00+09:00", end=f"{away_day}T01:30:00+09:00")],
        "sleep": [*home_rows["sleep"], night(away_day + timedelta(days=1), wake=f"{away_day}T19:00:00+09:00")],
    }
    ctx.tool_handlers["ring_health"] = handler(top=overview(away), rows=all_rows)
    assert device_result(sync(ctx))["status"] == "succeeded"
    before_return = stored_rows()
    assert tuple(map(len, before_return)) == (2, 2)

    Clock.instant += timedelta(days=1)
    ctx.tool_handlers["ring_health"] = handler(top=overview(home), rows=all_rows)
    result = device_result(sync(ctx))
    assert result["status"] == "succeeded"
    assert result["counts"]["since"] == str(DAY - timedelta(days=2))
    assert stored_rows() == before_return


def test_zero_duration_workout_ignores_noncontract_metadata(bus, samples):
    ctx = bus(RING)
    ctx.load("ring", handler(rows={"workouts": [workout(duration_min=0, activity={"label": "run"}, source=12)]}))
    assert device_result(sync(ctx))["status"] == "succeeded"
    assert _rows(samples, "SELECT type, source_name, duration FROM workout") == [["running", "Ring", 0.0]]


@pytest.mark.parametrize("wrong", [workout(start=f"{DAY}T15:00:00", end=f"{DAY}T16:00:00Z"),
                                   workout(start=f"{DAY}T15:00:00"), workout(id=""),
                                   workout(start=f"{DAY - timedelta(days=1)}T15:00:00Z", end=f"{DAY}T16:00:00Z")])
def test_bad_workout_entry_does_not_remove_other_rows(bus, samples, wrong):
    ctx = bus(RING)
    ctx.load("ring", handler(rows={"workouts": [wrong, workout(id="good")]}))
    result = device_result(sync(ctx))
    assert result["status"] == "failed" and result["counts"]["unreadable_kinds"] == ["workouts"]
    assert samples.execute("SELECT count(*) FROM workout").fetchone()[0] == 1


@pytest.mark.parametrize("backfill, overlap", [(1, 2), (7, 7), (62, 62), (365, 62)])
def test_reread_formula_and_3650_day_floor(bus, backfill, overlap):
    ctx = bus(RING)
    ctx.config["phone_backfill_days"] = backfill
    ctx.load("ring", handler())
    first = device_result(sync(ctx))
    assert first["status"] == "succeeded" and first["counts"]["since"] == str(DAY - timedelta(days=backfill - 1))
    Clock.instant += timedelta(days=1)
    assert device_result(sync(ctx))["counts"]["since"] == str(DAY - timedelta(days=overlap))
    Clock.instant += timedelta(days=4000)
    assert device_result(sync(ctx))["counts"]["since"] == str(Clock.instant.date() - timedelta(days=3650))
    assert all((date.fromisoformat(args["end_date"]) - date.fromisoformat(args["start_date"])).days <= 92
               for _, args, _, _ in ctx.calls if args["kind"] != "overview")


def test_retry_from_unidentified_source_stays_with_its_app(bus):
    ctx = bus(RING, BAND)
    ctx.load("ring", handler(top={"ok": False, "error": "temporarily_unavailable"}))
    ctx.load("band", handler(top={"ok": False, "error": "temporarily_unavailable"}), declare=False)
    assert device_result(sync(ctx), key="")["status"] == "failed"
    Clock.instant += timedelta(days=7)
    ctx.unload("band")
    ctx.load("band", handler())
    ctx.tool_handlers["ring_health"] = handler()
    result = sync(ctx)
    assert device_result(result)["counts"]["since"] == str(DAY)
    assert device_result(result, "Band: Home")["counts"]["since"] == str(Clock.instant.date())


_REF090 = r"""
import json
from contextlib import closing
from datetime import date
import sys

sys.path.insert(0, sys.argv[1])
from caduceus.core import db
from caduceus.health import eva01, trends

mode, day = sys.argv[2:]
with closing(db.open_vault()) as vault, closing(db.open_samples()) as samples:
    if mode == 'seed':
        replies = {
            'overview': {'devices': [{'id': 'device-1', 'name': 'Tracker', 'time_zone': 'UTC'}]},
            'daily': {'days': [{'date': day, 'metrics': {'steps': 100, 'heart_rate': 64}}]},
            'sleep': {'nights': [{'date': day, 'asleep_min': 480, 'wake_time': day + 'T08:00:00Z'}]},
            'workouts': {'workouts': [{'id': 'workout-1', 'date': day, 'duration_min': 21, 'type': 'walking'}]},
        }
        result = eva01.sync_eva01(lambda args: {'ok': True, **replies[args['kind']]}, samples, vault,
                                   backfill_days=1, today=date.fromisoformat(day))
        assert result.status == 'succeeded', result
    else:
        trends.recompute_rollups(samples, trends.parse_preference([])[0])
    print(json.dumps({
        'phone': [list(row) for row in samples.execute('SELECT * FROM sample WHERE provider=\'phone\' ORDER BY id')],
        'workouts': [list(row) for row in samples.execute('SELECT * FROM workout ORDER BY id')],
        'sources': [list(row) for row in vault.execute('SELECT * FROM source_artifact ORDER BY id')],
        'runs': [list(row) for row in vault.execute('SELECT * FROM import_run ORDER BY id')],
        'rollups': [list(row) for row in samples.execute('SELECT metric,day,value,n,source_name FROM daily_rollup ORDER BY metric,day')],
        'index': vault.execute("SELECT sql FROM sqlite_master WHERE name='import_run_once'").fetchone()[0],
    }))
"""


def _reference(tree, mode):
    output = subprocess.check_output([sys.executable, "-IB", "-c", _REF090, str(tree), mode, str(DAY)],
                                     env=os.environ.copy(), timeout=20)
    return json.loads(output)


def _rows(conn, query, params=()):
    return [list(row) for row in conn.execute(query, params)]


def test_upgrade_and_rollback_preserve_populated_vault(bus, tmp_path):
    ref = _archive(tmp_path, "v0.9.0", "ref090")
    prior = _reference(ref, "seed")
    assert prior["sources"] and prior["runs"] and prior["workouts"]
    assert "phone_sync" not in prior["index"]
    with closing(db.open_vault()) as vault, closing(db.open_samples()) as samples:
        eva_rows = _rows(samples, "SELECT * FROM sample WHERE provider='eva01' ORDER BY id")
        assert len(eva_rows) == 3
        migrated = _rows(vault, "SELECT sql FROM sqlite_master WHERE name='import_run_once'")[0][0]
        version = vault.execute("PRAGMA schema_version").fetchone()[0]
        assert "'phone_sync'" in migrated
        preference, _ = trends.parse_preference([])
        assert trends.rollups_stale(samples, preference)
        assert trends.rebuild_rollups(samples, preference)
        assert not trends.rollups_stale(samples, preference)
        assert not trends.rebuild_rollups(samples, preference)

    ctx = bus(RING)
    ctx.load("ring", handler(rows={"daily": [day(steps=500)], "workouts": [workout()],
                                   "sleep": [night(minutes=60, wake=f"{DAY}T17:00:00Z")]}))
    assert sync(ctx)["status"] == "succeeded"
    assert sync(ctx)["status"] == "succeeded"  # index allows multiple successful runs of the same parser version
    with closing(db.open_vault()) as vault, closing(db.open_samples()) as samples:
        assert vault.execute("PRAGMA schema_version").fetchone()[0] == version
        assert _rows(vault, "SELECT * FROM source_artifact WHERE kind='eva01_sync'") == prior["sources"]
        assert _rows(vault, "SELECT * FROM import_run WHERE parser='eva01_sync'") == prior["runs"]
        assert _rows(samples, "SELECT * FROM sample WHERE provider='eva01' ORDER BY id") == eva_rows
        assert _rows(samples, "SELECT * FROM workout WHERE source_id=?", (prior["sources"][0][0],)) == prior["workouts"]
        upgraded = {
            "phone": _rows(samples, "SELECT * FROM sample WHERE provider='phone' ORDER BY id"),
            "workouts": _rows(samples, "SELECT * FROM workout ORDER BY id"),
            "sources": _rows(vault, "SELECT * FROM source_artifact ORDER BY id"),
            "runs": _rows(vault, "SELECT * FROM import_run ORDER BY id"),
            "rollups": _rows(samples, "SELECT metric,day,value,n,source_name FROM daily_rollup ORDER BY metric,day"),
            "index": migrated,
        }
    assert len(upgraded["phone"]) == 2
    assert upgraded["rollups"] == prior["rollups"]  # EVA01 wins with the 0.10.0 preference.
    rolled_back = _reference(ref, "rollback")
    for key in ("phone", "workouts", "sources", "runs", "index"):
        assert rolled_back[key] == upgraded[key]
    # 0.9.0 treats phone as an unrecognized Apple-style provider, using Apple's rank and noon boundary.
    assert [(metric, when, value) for metric, when, value, *_ in rolled_back["rollups"]] == [
        ("heart_rate", str(DAY), 64.0), ("sleep_hours", str(DAY), 8.0),
        ("sleep_hours", str(DAY + timedelta(days=1)), 1.0), ("steps", str(DAY), 500.0),
    ]


def test_phone_disclosure_matches_manifest_readme_and_security():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    disclosure = ("The phone app sync reads health data that the apps you list in phone_apps already stored in this Hermes "
                  "profile, through each app's own tool, and sends nothing out.")
    for path in ("plugin.yaml", "README.md", "SECURITY.md"):
        assert disclosure in " ".join((root / path).read_text().split())
