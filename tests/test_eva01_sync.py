"""Tests for Caduceus Slice 2: source=eva01 health adapter and Conduit parity."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

import pytest

from caduceus import ops
from caduceus.core import db
from caduceus.health import conduit, eva01, trends
from caduceus.tools import ToolError


def test_eva01_dispatch_preserves_session_and_handles_failures(fake_ctx):
    seen = {}

    def handler(args, **kwargs):
        seen["args"] = args
        seen["session_id"] = kwargs.get("session_id")
        return json.dumps({"ok": True, "devices": []})

    fake_ctx.tool_handlers["eva01_health"] = handler
    assert eva01.dispatch_eva01({"kind": "overview"}, session_id="main-5136", ctx=fake_ctx) == {"ok": True, "devices": []}
    assert seen == {"args": {"kind": "overview"}, "session_id": "main-5136"}

    def boom(args, **kwargs):
        raise RuntimeError("sensitive health text")

    fake_ctx.tool_handlers["eva01_health"] = boom
    assert eva01.dispatch_eva01({"kind": "overview"}, ctx=fake_ctx) is None
    fake_ctx.tool_handlers["eva01_health"] = lambda args, **kw: "not json"
    assert eva01.dispatch_eva01({"kind": "overview"}, ctx=fake_ctx) is None


def test_eva01_not_loaded_and_subagent_blocked(fake_ctx):
    calls = []
    fake_ctx.tool_handlers["eva01_health"] = lambda args, **kw: calls.append(args)
    with pytest.raises(ToolError, match=re.escape(eva01.MISSING)):
        ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync", "source": "eva01"})
    assert calls == []

    # Plugin loaded, tool missing -> mapped to missing
    fake_ctx.plugins.add(eva01.EVA01_PLUGIN)
    del fake_ctx.tool_handlers["eva01_health"]
    assert eva01.dispatch_eva01({"kind": "overview"}, ctx=fake_ctx) == {"ok": False, "error": "missing"}
    explicit = ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync", "source": "eva01"})
    assert explicit["status"] == "failed" and eva01._ERRORS["missing"] in explicit["warnings"][-1]

    # Subagent rejection -> failed, zero data written
    fake_ctx.tool_handlers["eva01_health"] = lambda args, **kw: json.dumps({"ok": False, "error": "subagent"})
    sub = ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync", "source": "eva01"}, session_id="sub-1")
    assert sub["status"] == "failed"
    assert eva01._ERRORS["subagent"] in sub["warnings"][-1]


def test_eva01_sync_and_conduit_side_by_side_parity(fake_ctx):
    fake_ctx.plugins.add(conduit.CONDUIT_PLUGIN)
    fake_ctx.plugins.add(eva01.EVA01_PLUGIN)
    day = datetime.now(timezone.utc).date().isoformat()
    dev_id = "4953ce7b-1111-4222-8333-444444444444"

    # Same underlying health day, sleep night, and workout served through BOTH Conduit and EVA01 schemas!
    def conduit_handler(args, **kwargs):
        action = args["action"]
        if action == "overview":
            return json.dumps({
                "ok": True,
                "devices": [{
                    "id": dev_id,
                    "name": "Andrew's iPhone",
                    "time_zone": "Asia/Bangkok",
                    "metrics": {"steps": 1, "resting_heart_rate": 1, "heart_rate_variability": 1},
                }],
            })
        if action == "daily":
            return json.dumps({
                "ok": True,
                "days": [{
                    "date": day,
                    "steps": 9876,
                    "resting_heart_rate": {"avg": 54.5},
                    "heart_rate_variability": {"avg": 63.0},
                }],
            })
        if action == "sleep":
            return json.dumps({
                "ok": True,
                "nights": [{"night_ending": day, "asleep": 450}],
            })
        return json.dumps({
            "ok": True,
            "workouts": [{"activity": "running", "start": f"{day}T05:00:00+07:00", "end": f"{day}T05:30:00+07:00"}],
        })

    def eva01_handler(args, **kwargs):
        kind = args["kind"]
        if kind == "overview":
            return json.dumps({
                "ok": True,
                "devices": [{"id": dev_id, "name": "Andrew's iPhone", "time_zone": "Asia/Bangkok", "days": 1, "nights": 1, "workouts": 1}],
            })
        if kind == "daily":
            return json.dumps({
                "ok": True,
                "days": [{
                    "date": day,
                    "metrics": {
                        "steps": 9876,
                        "resting_heart_rate": {"avg": 54.5, "unit": "count/min"},
                        "heart_rate_variability": {"avg": 63.0, "unit": "ms"},
                    },
                }],
            })
        if kind == "sleep":
            return json.dumps({
                "ok": True,
                "nights": [{"date": day, "asleep_min": 450}],
            })
        return json.dumps({
            "ok": True,
            "workouts": [{"id": "wk-1", "date": day, "type": "running", "duration_min": 30}],
        })

    fake_ctx.tool_handlers["conduit_health"] = conduit_handler
    fake_ctx.tool_handlers["eva01_health"] = eva01_handler
    fake_ctx.config["conduit_backfill_days"] = 7
    fake_ctx.config["eva01_backfill_days"] = 7

    res_conduit = ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync", "source": "conduit"}, session_id="main-5136")
    res_eva01 = ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync", "source": "eva01"}, session_id="main-5136")
    assert res_conduit["status"] == "succeeded"
    assert res_eva01["status"] == "succeeded"

    with db.open_samples() as samples:
        c_rows = sorted(tuple(r) for r in samples.execute(
            "SELECT type, unit, local_day, value, value_text FROM sample WHERE provider='conduit'"
        ).fetchall())
        e_rows = sorted(tuple(r) for r in samples.execute(
            "SELECT type, unit, local_day, value, value_text FROM sample WHERE provider='eva01'"
        ).fetchall())
        assert len(e_rows) == 4  # 3 metrics + 1 sleep
        assert e_rows == c_rows  # exact normalized parity!

        w_rows = [tuple(r) for r in samples.execute("SELECT type, duration, source_name FROM workout ORDER BY source_name").fetchall()]
        assert ("running", 1800.0, "Conduit") in w_rows
        assert ("running", 1800.0, "EVA01") in w_rows

    # Settings exposes health_sources.eva01.available and source_preference accepts eva01
    settings = ops.dispatch(fake_ctx, "caduceus_capture", {"op": "settings"})
    assert settings["health_sources"]["eva01"]["available"] is True
    pref, warns = trends.parse_preference(["steps:eva01,conduit,apple,hae", "sleep_hours:oura,eva01,conduit"])
    assert warns == []
    assert pref["steps"][0] == "eva01"
