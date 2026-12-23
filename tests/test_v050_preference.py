import hashlib
import json

from caduceus import ops
from caduceus.core import jobs
from caduceus.core.db import write_txn
from caduceus.health import trends


def _sample(samples, metric, provider, source, *, value=None, start="00:00:00", day="2024-03-10"):
    kind = trends.type_id(metric)
    unit = trends.METRICS[metric][1]
    stage = "HKCategoryValueSleepAnalysisAsleepUnspecified" if metric == "sleep_hours" else None
    samples.execute(
        "INSERT INTO sample(source_id,provider,type,source_name,unit,start_utc,end_utc,tz_offset_min,local_day,"
        "value,value_text,dedupe_key) VALUES(1,?,?,?,?,?,?,0,?,?,?,?)",
        (provider, kind, source, unit, f"{day}T{start}Z", f"{day}T08:00:00Z", day, value, stage,
         f"{provider}/{metric}/{source}/{day}/{start}"))


def _next_apple_day(samples):
    """The ranking decides every day but Apple's last one, so give Apple a later day."""
    for metric, value in (("steps", 1), ("sleep_hours", None)):
        _sample(samples, metric, "apple", "Apple", value=value, day="2024-03-11")


def _point(samples, metric):
    return trends.trend(samples, metric, bucket="day")["points"][0]


def test_provider_defaults_and_override_through_trend_refresh(samples, fake_ctx):
    with write_txn(samples):
        for provider, value in (("apple", 4000), ("conduit", 5000), ("hae", 6000)):
            _sample(samples, "steps", provider, provider, value=value)
        _sample(samples, "sleep_hours", "apple", "Apple", start="00:00:00")
        _sample(samples, "sleep_hours", "oura", "Synthetic future provider", start="01:00:00")
        _next_apple_day(samples)
    trends.recompute_rollups(samples)
    assert _point(samples, "steps")["value"] == 4000
    assert _point(samples, "sleep_hours")["value"] == 7
    fake_ctx.config["source_preference"] = ["steps:conduit,apple,hae", "sleep_hours:apple,oura,conduit,hae"]
    preference, warnings = ops._preference(fake_ctx)
    assert not warnings and trends.rollups_stale(samples, preference)
    assert samples.execute("PRAGMA user_version").fetchone()[0] == trends.ROLLUP_MARK

    # The public trend path invokes ops._refresh_rollups with the current config.
    result = ops.trend_tool(fake_ctx, {"op": "series", "metric": "steps", "bucket": "day"})
    assert result["points"][0]["value"] == 5000
    assert _point(samples, "sleep_hours")["value"] == 8
    assert not trends.rollups_stale(samples, preference)
    assert trends.rollups_stale(samples)
    canonical = json.dumps(preference, sort_keys=True, separators=(",", ":"))
    fingerprint = hashlib.sha256(canonical.encode()).hexdigest()[:12]
    assert {r[0] for r in samples.execute("SELECT calc_version FROM daily_rollup")} == {f"trend/4+{fingerprint}"}
    assert trends.rebuild_rollups(samples, preference) is False


def test_unlisted_providers_rank_with_apple_and_keep_existing_source_rules(samples):
    with write_txn(samples):
        _sample(samples, "steps", "apple", "Same source", value=20)
        _sample(samples, "steps", "other", "Same source", value=30)
        _sample(samples, "steps", "other", "Other source", value=40)
        _sample(samples, "steps", "hae", "HAE", value=90)
        _sample(samples, "weight", "apple", "Apple", value=60)
        _sample(samples, "weight", "other", "Other", value=70)
        _sample(samples, "weight", "hae", "HAE", value=80)
        _sample(samples, "sleep_hours", "apple", "Apple", start="02:00:00")
        _sample(samples, "sleep_hours", "other", "Other", start="01:00:00")
        _sample(samples, "sleep_hours", "hae", "HAE", start="00:00:00")
        _next_apple_day(samples)
    trends.recompute_rollups(samples)
    assert (_point(samples, "steps")["value"], _point(samples, "steps")["sources"]) == (50, ["Same source"])
    assert (_point(samples, "weight")["value"], _point(samples, "weight")["sources"]) == (65, ["Apple", "Other"])
    assert (_point(samples, "sleep_hours")["value"], _point(samples, "sleep_hours")["sources"]) == (7, ["Other"])


def test_parse_preference_ignores_unknown_entries_and_warns_once():
    preference, warnings = trends.parse_preference(["steps:bogus,conduit,apple", "bogus:hae", "weight:bogus"])
    assert preference["steps"] == ("conduit", "apple", "eva01", "phone", "hae", "oura")
    assert preference["weight"] == trends.DEFAULT_PREFERENCE["weight"]
    assert warnings == [trends.PREFERENCE_WARNING] and "bogus" not in warnings[0]


def test_partial_preference_keeps_apple_and_hae_from_tying(samples):
    preference, warnings = trends.parse_preference(["steps:conduit", "sleep_hours:hae,apple"])
    assert not warnings
    assert preference["steps"] == ("conduit", "apple", "eva01", "phone", "hae", "oura")
    assert preference["sleep_hours"] == ("hae", "apple", "oura", "conduit", "eva01", "phone")
    with write_txn(samples):
        _sample(samples, "steps", "apple", "Watch", value=5000)
        _sample(samples, "steps", "hae", "Watch", value=5000)
    trends.recompute_rollups(samples, preference)
    assert _point(samples, "steps")["value"] == 5000


def test_demo_health_import_uses_configured_preference(samples, fake_ctx, monkeypatch):
    monkeypatch.setattr(ops, "DEMO_MARKERS", 30)
    fake_ctx.config["source_preference"] = ["steps:conduit"]
    submit = jobs.submit

    def finish_import(key, fn, *, wait_s):
        result = submit(key, fn, wait_s=wait_s)
        assert jobs.join(key, timeout=20)
        return result

    monkeypatch.setattr(jobs, "submit", finish_import)
    assert ops.command(fake_ctx, "demo").startswith("Loading the demo persona")
    preference, _ = ops._preference(fake_ctx)
    assert samples.execute("SELECT 1 FROM daily_rollup LIMIT 1").fetchone()
    assert not trends.rollups_stale(samples, preference)
    assert trends.rollups_stale(samples)
