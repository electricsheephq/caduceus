import json
import time
from contextlib import closing
from datetime import date, timedelta
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from caduceus import ops
from caduceus.core import sources
from caduceus.core.db import SCHEMA, connect, open_samples, write_txn
from caduceus.health import conduit, oura, oura_auth, trends
from caduceus.health.apple import _key
from caduceus.tools import ToolError, command, make_handler

TODAY = date(2024, 3, 10)
DAY = TODAY.isoformat()
DAY_BEFORE = (TODAY - timedelta(days=1)).isoformat()


def doc(ident, day=DAY, **fields):
    return {"id": ident, "day": day, **fields}


class CollectionClient:
    def __init__(self, *, sleep_date_field=None, **collections):
        self.calls = []
        self.collections = collections
        self.sleep_date_field = sleep_date_field

    def list(self, collection, start, end):
        self.calls.append((collection, start, end))
        reply = self.collections.get(collection, [])
        if isinstance(reply, Exception):
            raise reply
        if collection == "sleep" and self.sleep_date_field:
            return [period for period in reply if start <= period[self.sleep_date_field][:10] <= end]
        return reply


def sync(client, samples, vault, *, days=1, today=TODAY, **kwargs):
    return oura.sync_oura(client, samples, vault, backfill_days=days, today=today, **kwargs)


def values(samples, day=DAY):
    return dict(samples.execute("SELECT metric,value FROM daily_rollup WHERE day=?", (day,)))


def single_sleep(ident="one", start="2024-03-09T21:00:00-07:00", seconds=900, **fields):
    return doc(ident, bedtime_start=start, total_sleep_duration=seconds, type="long_sleep", **fields)


def test_all_collections_day_metrics_and_main_sleep_period(samples, vault):
    client = CollectionClient(
        daily_sleep=[doc("sleep-score", score=81, contributors={"synthetic": 80})],
        daily_readiness=[doc("ready", score=82, temperature_deviation=-0.3)],
        daily_activity=[doc("activity", score=83, active_calories=211, steps=5100), doc("future", day="2024-03-11", score=99)],
        daily_stress=[doc("stress", stress_high=1800, recovery_high=900, day_summary="normal")],
        daily_resilience=[doc("resilience", level="solid")],
        daily_spo2=[doc("spo2", spo2_percentage={"average": 96}, breathing_disturbance_index=None)],
        daily_cardiovascular_age=[doc("cardio", vascular_age=42)],
        vO2_max=[doc("vo2", vo2_max=37, timestamp="2024-03-10T12:00:00+05:30")],
        sleep=[single_sleep("short-long", seconds=1800, average_hrv=53),
               single_sleep("main", seconds=2400, sleep_phase_5_min="11223444", average_hrv=65,
                            lowest_heart_rate=47, average_heart_rate=51, average_breath=13),
               doc("longer-second", type="sleep", total_sleep_duration=8000, average_hrv=33,
                   bedtime_start="2024-03-09T23:00:00-07:00"),
               doc("nap", type="late_nap", total_sleep_duration=9000, average_hrv=44,
                   bedtime_start="2024-03-10T11:00:00-07:00"),
               doc("yesterday", day=DAY_BEFORE, type="sleep", average_hrv=61,
                   bedtime_start="2024-03-08T22:00:00-07:00", total_sleep_duration=2400),
               doc("shorter-yesterday", day=DAY_BEFORE, type="sleep", average_hrv=71,
                   bedtime_start="2024-03-08T21:00:00-07:00", total_sleep_duration=1200)],
        workout=[{"id": "workout", "start_day": DAY, "activity": "synthetic"}],
    )
    result = sync(client, samples, vault, days=2)
    assert result.status == "succeeded" and set(result.counts["documents"]) == set(oura.COLLECTIONS)
    stored = {row[0] for row in samples.execute("SELECT DISTINCT collection FROM oura_document")}
    assert stored == {"daily_sleep", "daily_readiness", "daily_activity", "daily_stress", "daily_resilience",
                      "daily_spo2", "daily_cardiovascular_age", "vO2_max", "sleep", "workout"}
    assert samples.execute("SELECT count(*) FROM workout").fetchone()[0] == 0
    assert samples.execute("SELECT day FROM oura_document WHERE collection='workout'").fetchone()[0] == DAY
    assert samples.execute("SELECT count(*) FROM oura_document WHERE document_id='future'").fetchone()[0] == 0
    assert values(samples) == pytest.approx({
        "night_total_sleep_duration": 40,
        "readiness_score": 82, "sleep_score": 81, "activity_score": 83, "temperature_deviation": -0.3,
        "hrv_rmssd_sleep": 65, "lowest_heart_rate_sleep": 47, "average_heart_rate_sleep": 51, "breath_rate_sleep": 13,
        "spo2_sleep": 96, "stress_high_minutes": 30, "recovery_high_minutes": 15, "resilience_level": 3,
        "cardiovascular_age": 42, "vo2max_oura": 37, "steps": 5100, "active_energy": 211, "sleep_hours": 9800 / 3600,
    })
    assert values(samples, DAY_BEFORE)["hrv_rmssd_sleep"] == 61
    timeless = samples.execute("SELECT tz_offset_min,start_utc FROM sample WHERE type='oura:readiness_score'").fetchone()
    assert tuple(timeless) == (-420, "2024-03-10T07:00:00Z")
    assert samples.execute("SELECT tz_offset_min FROM sample WHERE type='oura:vo2max'").fetchone()[0] == 330


def test_reissued_document_replaces_same_day_and_resync_updates_raw_json(samples, vault):
    profile, scopes = [{"id": "account-a"}], ["daily", "personal"]
    first = sync(CollectionClient(personal_info=profile,
                                  daily_activity=[doc("old", score=80, steps=5100, active_calories=211)]),
                 samples, vault, scopes=scopes)
    second = sync(CollectionClient(personal_info=profile, daily_activity=[doc("new", score=81, steps=5300)]),
                  samples, vault, scopes=scopes)
    third = sync(CollectionClient(personal_info=profile, daily_activity=[doc("new", score=82, steps=5400)]),
                 samples, vault, scopes=scopes)
    assert first.status == second.status == third.status == "succeeded"
    docs = samples.execute("SELECT document_id,record_json FROM oura_document WHERE collection='daily_activity' "
                           "ORDER BY id").fetchall()
    assert [(row[0], json.loads(row[1])["score"]) for row in docs] == [("old", 80), ("new", 82)]
    assert values(samples) == {"activity_score": 82, "steps": 5400}
    existing = samples.execute("SELECT dedupe_key,tz_offset_min FROM sample WHERE type=?", (trends.type_id("steps"),)).fetchone()
    assert tuple(existing) == (_key(["oura", trends.type_id("steps"), DAY]), 0)
    assert second.counts["samples_replaced"] == 3


def test_sleep_phases_and_fallback_follow_complete_replies(samples, vault):
    initial = single_sleep(seconds=2400, sleep_phase_5_min="11223444")
    profile, scopes = {"id": "account-a"}, ["daily", "personal"]
    assert sync(CollectionClient(personal_info=[profile], sleep=[initial]), samples, vault, scopes=scopes).status == "succeeded"
    query = ("SELECT start_utc,end_utc,value_text,local_day,dedupe_key FROM sample WHERE provider='oura' "
             "AND type='HKCategoryTypeIdentifierSleepAnalysis' ORDER BY start_utc")
    old = [tuple(row) for row in samples.execute(query)]
    assert [(start, end, stage.removeprefix("HKCategoryValueSleepAnalysis")) for start, end, stage, _, _ in old] == [
        ("2024-03-10T04:00:00Z", "2024-03-10T04:10:00Z", "AsleepDeep"),
        ("2024-03-10T04:10:00Z", "2024-03-10T04:20:00Z", "AsleepCore"),
        ("2024-03-10T04:20:00Z", "2024-03-10T04:25:00Z", "AsleepREM"),
    ]
    assert all(day == DAY and key == _key(["oura", "sleep", start, end, stage]) for start, end, stage, day, key in old)
    with write_txn(samples):
        samples.execute("INSERT INTO sample(source_id,provider,type,source_name,unit,start_utc,end_utc,tz_offset_min,"
                        "local_day,value_text,dedupe_key) SELECT source_id,'apple',type,'Apple',unit,start_utc,end_utc,"
                        "tz_offset_min,local_day,value_text,'synthetic-apple' FROM sample LIMIT 1")
    replacement = single_sleep(start="2024-03-09T22:00:00-07:00", seconds=1800)

    def partial(request, **kwargs):
        url = urlsplit(request.full_url)
        if url.path.endswith("/personal_info"):
            return BytesIO(json.dumps(profile).encode())
        if url.path.endswith("/sleep"):
            if "next_token" in parse_qs(url.query):
                raise HTTPError(request.full_url, 503, "ignored", {}, BytesIO())
            return BytesIO(json.dumps({"data": [replacement], "next_token": "n-1"}).encode())
        return BytesIO(b'{"data": []}')

    client = oura.OuraClient(lambda: "at-1", opener=partial, sleep=lambda _: None)
    assert sync(client, samples, vault, scopes=scopes).counts["windows_failed"] == 1
    assert [tuple(row) for row in samples.execute(query)] == old
    raw = samples.execute("SELECT record_json FROM oura_document WHERE collection='sleep'").fetchone()[0]
    assert json.loads(raw) == initial
    assert sync(CollectionClient(personal_info=[profile], sleep=[replacement]), samples, vault,
                scopes=scopes).status == "succeeded"
    new = [tuple(row) for row in samples.execute(query)]
    assert len(new) == 1 and new[0][:4] == ("2024-03-10T05:00:00Z", "2024-03-10T05:30:00Z",
                                            "HKCategoryValueSleepAnalysisAsleepUnspecified", DAY)
    assert values(samples)["sleep_hours"] == 0.5
    assert sync(CollectionClient(personal_info=[profile]), samples, vault, scopes=scopes).status == "succeeded"
    assert list(samples.execute(query)) == []
    assert json.loads(samples.execute(
        "SELECT record_json FROM oura_document WHERE collection='sleep'").fetchone()[0]) == replacement
    assert samples.execute("SELECT count(*) FROM sample WHERE provider='apple'").fetchone()[0] == 1


@pytest.mark.parametrize("sleep_date_field", ["day", "bedtime_start"])
def test_afternoon_nap_survives_sleep_window_overlap(samples, vault, sleep_date_field):
    nap = doc("nap", day="2024-03-07", type="sleep", bedtime_start="2024-03-07T14:00:00-07:00",
              total_sleep_duration=1800)
    client = CollectionClient(sleep=[nap], sleep_date_field=sleep_date_field)
    night = "2024-03-08"
    expected = [("2024-03-07T21:00:00Z", "2024-03-07T21:30:00Z", night)]
    for attempt in range(3):
        result = sync(client, samples, vault, days=4)
        assert result.status == "succeeded"
        assert result.counts["since"] == ("2024-03-06" if attempt == 0 else night)
        rows = samples.execute("SELECT start_utc,end_utc,local_day FROM sample WHERE provider='oura' AND type=?",
                               (trends.type_id("sleep_hours"),))
        assert [tuple(row) for row in rows] == expected
        assert values(samples, night)["sleep_hours"] == 0.5


def test_date_windows_and_failed_collections_without_cursors(samples, vault):
    failed = CollectionClient(**{name: oura.OuraError("private reply") for name in oura.COLLECTIONS})
    failure = sync(failed, samples, vault, days=93)
    assert failure.status == "failed" and failure.counts["windows_failed"] == 60
    assert "private reply" not in " ".join(failure.warnings)
    since = TODAY - timedelta(days=93)
    middle = since + timedelta(days=90)
    through = (TODAY + timedelta(days=1)).isoformat()
    assert [call for call in failed.calls if call[0] == "sleep"] == [
        ("sleep", (since - timedelta(days=1)).isoformat(), middle.isoformat()),
        ("sleep", (middle - timedelta(days=1)).isoformat(), through),
    ]
    assert [call for call in failed.calls if call[0] == "daily_sleep"] == [
        ("daily_sleep", since.isoformat(), middle.isoformat()),
        ("daily_sleep", middle.isoformat(), through),
    ]
    client = CollectionClient()
    first = sync(client, samples, vault, today=TODAY + timedelta(days=1))
    assert first.status == "succeeded" and first.counts["since"] == DAY
    assert sources.run_info(vault, first.run_id)["progress"] == {"windows_done": 19, "windows_total": 19}
    next_run = sync(CollectionClient(), samples, vault, today=TODAY + timedelta(days=2))
    assert next_run.status == "succeeded" and next_run.counts["since"] == DAY_BEFORE


def test_missing_connection_still_fails_at_once(samples, vault):
    error = oura_auth.OuraReconnect(oura_auth.RECONNECT)
    client = CollectionClient(personal_info=error)
    result = sync(client, samples, vault)
    assert result.status == "failed" and len(client.calls) == 1
    assert result.warnings == [oura._ACCOUNT_UNKNOWN, str(error)]


def test_scores_latest_docs_and_wellness_privacy(samples, vault, fake_ctx):
    client = CollectionClient(daily_readiness=[doc("r", score=82, contributors={"synthetic": 91})],
                              daily_sleep=[doc("s1", score=81), doc("s2", score=92)],
                              daily_activity=[doc("a", score=83)], daily_resilience=[doc("z", level="solid")],
                              daily_stress=[doc("st", day_summary="normal")])
    assert sync(client, samples, vault).status == "succeeded"
    args = {"op": "scores", "from": DAY, "to": DAY}
    handler = make_handler("caduceus_trend", fake_ctx)
    result = json.loads(handler(args))
    assert result == {"from": DAY, "to": DAY, "days": [{
        "day": DAY, "daily_readiness": {"score": 82, "contributors": {"synthetic": 91}},
        "daily_sleep": {"score": 92, "contributors": None}, "daily_activity": {"score": 83, "contributors": None},
        "daily_resilience": {"level": "solid", "contributors": None},
        "daily_stress": {"day_summary": "normal", "contributors": None},
    }]}
    assert "31 days" in json.loads(handler({**args, "from": "2024-01-01"}))["error"]
    fake_ctx.config["hidden_categories"] = ["wellness"]
    assert json.loads(handler(args)) == {"withheld": 1, "withheld_note": "hidden by your privacy settings"}


def test_default_and_override_for_oura_overlap(samples, vault, fake_ctx):
    assert sync(CollectionClient(daily_activity=[doc("a", steps=1200)], sleep=[single_sleep()]), samples, vault).status == "succeeded"
    with write_txn(samples):
        for provider, value in (("apple", 1000), ("conduit", 1500), ("hae", 1700)):
            samples.execute("INSERT INTO sample(source_id,provider,type,source_name,unit,start_utc,end_utc,tz_offset_min,"
                            "local_day,value,dedupe_key) VALUES (1,?,?,?,'count',?,?,0,?,?,?)",
                            (provider, trends.type_id("steps"), provider, DAY, DAY, DAY, value, provider))
    trends.recompute_rollups(samples)
    assert values(samples)["steps"] == 1000
    fake_ctx.config["source_preference"] = ["steps:oura,apple,conduit,hae"]
    result = ops.trend_tool(fake_ctx, {"op": "series", "metric": "steps", "bucket": "day"})
    assert result["points"][0]["value"] == 1200
    assert not trends.rollups_stale(samples, ops._preference(fake_ctx)[0])


def test_oura_schema_is_additive_on_new_and_v044_samples_db(samples, tmp_path):
    path = tmp_path / "v044-samples.db"
    with closing(connect(path)) as old:
        old.executescript((SCHEMA / "samples" / "20_samples.sql").read_text(encoding="utf-8"))
        with write_txn(old):
            old.execute("INSERT INTO activity_summary(source_id,day,record_json,dedupe_key) VALUES (1,?,'{}','synthetic')", (DAY,))
            old.execute("PRAGMA user_version=2")
        assert old.execute("SELECT name FROM sqlite_master WHERE name='oura_document'").fetchone() is None
    with closing(open_samples(path)) as migrated:
        assert migrated.execute("PRAGMA user_version").fetchone()[0] == 2
        assert migrated.execute("SELECT day FROM activity_summary").fetchone()[0] == DAY
        for conn in (migrated, samples):
            assert conn.execute("SELECT count(*) FROM oura_document").fetchone()[0] == 0
            assert conn.execute("SELECT name FROM sqlite_master WHERE name='oura_document_day'").fetchone()[0]


def store_token(**kwargs):
    oura_auth.save_token({"access_token": "at-1", "refresh_token": "rt-1", "scope": "daily",
                          "expires_at": int(time.time()) + 3600, **kwargs})


def test_sync_skips_collections_without_granted_scope(fake_ctx, monkeypatch):
    store_token(scope="daily heartrate workout spo2 heart_health")
    fake_ctx.config["oura_backfill_days"] = 93
    restricted = ("daily_stress", "daily_resilience", "enhanced_tag", "tag", "session",
                  "ring_battery_level", "ring_configuration", "personal_info")
    client = CollectionClient(**{name: oura.OuraForbidden() for name in restricted})
    monkeypatch.setattr(oura, "OuraClient", lambda provider: client)
    handler = make_handler("caduceus_capture", fake_ctx)
    result = json.loads(handler({"op": "sync", "source": "oura"}))
    assert result["status"] == "succeeded"
    expected = [name for name in oura.COLLECTIONS if name not in restricted
                for _ in range(14 if name == "heartrate" else 2)]
    assert [collection for collection, _, _ in client.calls] == expected
    assert result["counts"]["windows"] == len(expected)
    assert result["warnings"] == [
        f"Oura collections {', '.join(restricted)} were not approved on Oura's consent page; "
        "run /caduceus oura connect again to approve it.",
        oura._ACCOUNT_UNKNOWN,
    ]


def test_scheduled_sync_reports_unreadable_client_secret(fake_ctx, monkeypatch):
    fake_ctx.config.update(oura_client_id="app-1", sync_sources=["oura"])
    store_token(expires_at=0, scope=" ".join(oura_auth.DEFAULTS["oura_scopes"]))
    monkeypatch.setattr(oura_auth.sys, "platform", "darwin")
    calls = []

    def locked_keychain(argv, **kwargs):
        calls.append(argv[3])
        raise OSError("synthetic Keychain failure")

    access = oura_auth.access_token
    monkeypatch.setattr(oura_auth, "access_token", lambda ctx, **kw: access(ctx, runner=locked_keychain, **kw))
    handler = make_handler("caduceus_capture", fake_ctx)
    result = json.loads(handler({"op": "sync"}))
    assert result["status"] == "failed"
    assert calls == ["OURA_CLIENT_SECRET"]
    assert result["warnings"] == [
        oura._ACCOUNT_UNKNOWN,
        "The Oura client secret could not be read (OURA_CLIENT_SECRET or the macOS Keychain)",
    ]


def test_ops_auto_adds_oura_and_keeps_shapes_and_distinct_job_key(fake_ctx, monkeypatch, vault):
    fake_ctx.config["oura_backfill_days"] = 1
    overview = {"ok": True, "devices": [{"id": "synthetic-phone"}]}
    conduit_result = {"status": "running", "kind": "conduit_sync"}

    def dispatch_conduit(args, *, session_id=None):
        assert args == {"action": "overview"}
        return overview

    def sync_conduit(ctx, preference, session_id, cached_overview):
        assert cached_overview is overview
        return {"conduit": conduit_result.copy()}

    monkeypatch.setattr(conduit, "conduit_available", lambda: True)
    monkeypatch.setattr(conduit, "dispatch_conduit", dispatch_conduit)
    monkeypatch.setattr(ops, "_sync_conduit", sync_conduit)
    monkeypatch.setattr(oura, "OuraClient", lambda provider: CollectionClient())
    keys = []
    submit = ops.jobs.submit

    def submit_job(key, *args, **kwargs):
        keys.append(key)
        return submit(key, *args, **kwargs)

    monkeypatch.setattr(ops.jobs, "submit", submit_job)
    handler = make_handler("caduceus_capture", fake_ctx)
    assert json.loads(handler({"op": "sync"})) == conduit_result
    store_token()
    multi = json.loads(handler({"op": "sync"}))
    assert multi["status"] == "running" and list(multi["sources"]) == ["conduit", "oura"]
    assert multi["sources"]["conduit"] == conduit_result
    one = json.loads(handler({"op": "sync", "source": "oura"}))
    assert one["status"] == "succeeded" and one["kind"] == "oura_sync" and one["file"] == "Oura Ring (Oura API)"
    assert keys == ["oura-sync", "oura-sync"]
    assert multi["sources"]["oura"]["source_id"] == one["source_id"]
    health = json.loads(handler({"op": "settings"}))["health_sources"]
    assert health["oura"]["last_sync"]["status"] == "succeeded"
    status = command(fake_ctx, "oura status")
    assert "daily" in status and "expires" in status and "Last sync succeeded" in status
    for private in ("at-1", "rt-1"):
        assert private not in json.dumps(health) + status


def test_sync_errors_for_explicit_oura_and_aggregate_when_configured(fake_ctx):
    with pytest.raises(ToolError, match="Oura is not connected"):
        ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync", "source": "oura"})
    store_token(needs_reconnect=True)
    with pytest.raises(ToolError, match="connected again"):
        ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync", "source": "oura"})
    fake_ctx.config["sync_sources"] = ["oura"]
    assert ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync"}) == {
        "status": "failed", "error": oura_auth.RECONNECT,
    }


def test_disconnect_and_erase_remove_oauth_files(fake_ctx, data_dir):
    store_token()
    folder = data_dir / "oura"
    (folder / "token.lock").touch()
    assert "Oura account" in command(fake_ctx, "oura disconnect")
    assert not list(folder.iterdir())
    store_token()
    assert "removes your Oura connection" in command(fake_ctx, "erase")
    assert "Erased the Caduceus vault" in command(fake_ctx, "erase confirm")
    assert not (folder / "token.json").exists() and not folder.exists()
