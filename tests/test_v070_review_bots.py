"""Offline regressions for the bot findings on b4a6e72."""
from contextlib import closing
from datetime import date
import json
from pathlib import Path
import re

import pytest

from caduceus import ops
from caduceus.core.db import connect
from caduceus.health import oura_auth, oura_ext as ext
from test_v070_oura_metrics import _document
from test_v070_oura_pass import _legacy_sample, _pass, _reading, provider

ROOT = Path(__file__).resolve().parents[1]
FIRST = date(2026, 3, 5)
TODAY = date(2026, 3, 11)


def test_history_floor_recovery_advances_frontier(samples, provider):
    collection = "session"
    provider.routes[collection] = 503
    for day in (TODAY, TODAY + ext.DAY):
        assert _pass(samples, provider, day, 3650, (collection,))["collections"][collection] == "failed"
    initial = TODAY - 3649 * ext.DAY
    assert ext._state(samples, "frontier:session") == str(initial)

    provider.routes[collection] = []
    provider.requests.clear()
    recovery = TODAY + 2 * ext.DAY
    assert _pass(samples, provider, recovery, 3650, (collection,))["collections"][collection] == "ok"
    assert provider.windows(collection)[0][0] == str(recovery - 3651 * ext.DAY)
    assert ext._state(samples, "frontier:session") == str(recovery + ext.DAY)

    provider.requests.clear()
    later = recovery + ext.DAY
    _pass(samples, provider, later, 3650, (collection,))
    assert [start for start, _ in provider.windows(collection)] == [str(later - 7 * ext.DAY)]


@pytest.mark.parametrize("interruption", ["disconnected", "reverification-deadline"])
def test_interrupted_first_pass_leaves_frontier_absent_for_larger_backfill(samples, provider, monkeypatch, interruption):
    initial = {"access_token": "fixture", "expires_at": 4_000_000_000}
    saved = [initial]
    monkeypatch.setattr(oura_auth, "load_token", lambda **_: saved[0])

    def verify(_query):
        if saved[0] is not initial:
            raise ext._Deadline
        return {"id": "person-a"}

    publish = ext._publish

    def rotate_after_personal(path, collection, *args, **kwargs):
        state = publish(path, collection, *args, **kwargs)
        if collection == "personal_info":
            saved[0] = None if interruption == "disconnected" else dict(initial, access_token="replacement")
        return state

    provider.personal = verify
    older = date(2026, 2, 20)

    def readings(query):
        first = date.fromisoformat(query["start_datetime"][0])
        last = date.fromisoformat(query["end_datetime"][0])
        return [_reading(older, 60)] if first <= older < last else []

    provider.routes["heartrate"] = readings
    with monkeypatch.context() as patch:
        patch.setattr(ext, "_publish", rotate_after_personal)
        result = _pass(samples, provider, TODAY, backfill=7)
    assert result["status"] == ("deferred" if interruption == "disconnected" else "failed")
    saved_frontier = ext._state(samples, "frontier:heartrate")
    assert provider.windows("heartrate") == []
    assert samples.execute("SELECT count(*) FROM oura_ext_series").fetchone()[0] == 0

    saved[0] = dict(initial, access_token="reconnected")
    provider.personal = {"id": "person-a"}
    assert _pass(samples, provider, TODAY, backfill=30)["status"] == "ok"
    assert [tuple(row) for row in samples.execute("SELECT value,account_id FROM oura_ext_series")] == [(60, "person-a")]
    assert saved_frontier is None
    assert ext._state(samples, "frontier:heartrate") == str(TODAY + ext.DAY)


@pytest.mark.parametrize("op,metric", [
    ("series", "heart_rate_oura"),
    ("series", "session_count"),
    ("compare", "session_count"),
])
def test_first_extended_trend_copies_060(data_dir, fake_ctx, op, metric):
    # These are the 0.6.0 source tables used by the copy. No extension tables exist yet.
    with closing(connect(data_dir / "samples.db")) as legacy:
        for name in ("20_samples.sql", "21_oura.sql"):
            legacy.executescript((ROOT / "caduceus/core/schema/samples" / name).read_text())
        _legacy_sample(legacy, "legacy-hr", "2026-03-01T12:00:00Z", 61)
        _document(legacy, "session", "legacy-session", FIRST)

    args = {"op": op, "metric": metric, "bucket": "day", "pivot": str(FIRST)}
    result = ops.trend_tool(fake_ctx, args)
    if op == "series":
        expected = [("2026-03-01", 61)] if metric == "heart_rate_oura" else [(str(FIRST), 1)]
        assert [(point["day"], point["value"]) for point in result["points"]] == expected
        sessions = ops.trend_tool(fake_ctx, dict(args, metric="session_count"))
        assert [(point["day"], point["value"]) for point in sessions["points"]] == [(str(FIRST), 1)]
    else:
        assert (result["after"]["n_days"], result["after"]["first_value"]) == (1, 1)


def test_manifest_scope_default_matches_auth():
    manifest = (ROOT / "plugin.yaml").read_text()
    line = re.search(r"^  oura_scopes:\n    type: list\n    default: \[([^\]]+)\]", manifest, re.MULTILINE)
    assert line is not None
    assert [scope.strip() for scope in line[1].split(",")] == list(oura_auth.DEFAULTS["oura_scopes"])


def test_settings_hide_unfinished_record_dates(samples, fake_ctx):
    last_pass = {"date": "2026-03-11T00:00:00+00:00", "status": "failed", "kept_conflicts": 1,
                 "first_unfinished": {"heartrate": str(FIRST)}}
    ext._set(samples, "last_pass", json.dumps(last_pass))
    fake_ctx.set_config("privacy_level", "standard")
    settings = ops.capture_tool(fake_ctx, {"op": "settings"})["health_sources"]["oura"]
    assert settings["extension"]["last_pass"] == last_pass

    fake_ctx.set_config("hidden_categories", ["wellness"])
    hidden = ops.capture_tool(fake_ctx, {"op": "settings"})["health_sources"]["oura"]
    assert str(FIRST) not in json.dumps(hidden)
    assert hidden["extension"]["last_pass"] == {key: value for key, value in last_pass.items()
                                                if key != "first_unfinished"}
    assert hidden["connected"] == settings["connected"]
    assert hidden["extension"]["held_counts"] == settings["extension"]["held_counts"]


@pytest.mark.parametrize("unusable", ["near-expiry", "disconnected"])
def test_mid_window_deferral_retries_discarded_correction(samples, provider, monkeypatch, unusable):
    stored = {"access_token": "fixture", "expires_at": 4_000_000_000}
    saved = [stored]
    monkeypatch.setattr(oura_auth, "load_token", lambda **_: saved[0])
    provider.routes["heartrate"] = [_reading(FIRST, 60)]
    _pass(samples, provider, TODAY - ext.DAY, backfill=6)
    assert ext._state(samples, "frontier:heartrate") == str(TODAY)

    def interrupt(query):
        saved[0] = dict(stored, expires_at=ext.time.time() + 200) if unusable == "near-expiry" else None
        return reply(query)

    def reply(query):
        start = date.fromisoformat(query["start_datetime"][0][:10])
        return [_reading(FIRST, 73)] if start <= FIRST else []

    provider.routes["heartrate"] = interrupt
    result = _pass(samples, provider, TODAY)
    assert result["status"] == "deferred"
    assert samples.execute("SELECT value FROM oura_ext_series").fetchone()[0] == 60

    saved[0] = stored
    provider.routes["heartrate"] = reply
    provider.requests.clear()
    assert _pass(samples, provider, TODAY + 2 * ext.DAY)["status"] == "ok"
    assert any(date.fromisoformat(start[:10]) <= FIRST for start, _ in provider.windows("heartrate"))
    assert samples.execute("SELECT value FROM oura_ext_series").fetchone()[0] == 73
