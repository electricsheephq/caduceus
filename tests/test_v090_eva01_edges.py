"""0.9.0 EVA01 source: the edges the first tests left open (synthetic data only)."""
from __future__ import annotations

import json
from contextlib import closing
from datetime import date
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
        return json.dumps({"ok": True, key: rows or []})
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


def test_untrusted_entries_are_skipped_without_failing_the_day(eva01_ctx):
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
