"""Public Oura collection, conflict, privacy, and pagination checks."""
from datetime import date

from caduceus import ops
from caduceus.health import oura, oura_auth, oura_ext as ext
from test_v070_oura_metrics import _document, _extra
from test_v070_oura_pass import _legacy_sample, _pass, _reading, provider

MARCH = date(2026, 3, 5)


def _records(ctx, collection, **args):
    return ops.trend_tool(ctx, {"op": "oura", "collection": collection, **args})


def test_tag_metric_compare_excludes_hidden_event(samples, fake_ctx):
    fake_ctx.config["privacy_level"] = "standard"
    for index, value in enumerate((60, 80)):
        day = MARCH + index * ext.DAY
        _document(samples, "workout", f"workout-{index}", day, calories=value)
    _extra(samples, "enhanced_tag", "visible", MARCH, 1, custom_name="Exercise", comment="synthetic comment")
    _extra(samples, "enhanced_tag", "hidden", MARCH + ext.DAY, 2, custom_name="Exercise", comment="ovarian cancer")
    args = {"op": "tags", "from": str(MARCH), "to": str(MARCH + ext.DAY),
            "tag": "exercise", "metric": "workout_calories"}
    result = ops.trend_tool(fake_ctx, args)
    assert len(result["tags"]) == result["withheld"] == 1
    assert "comment" not in result["tags"][0]
    assert result["comparison"]["tagged"] == {"mean": 60, "n": 1}
    assert result["comparison"]["untagged"] == {"mean": 80, "n": 1}
    assert result["comparison"]["difference"] == -20
    assert ops.trend_tool(fake_ctx, dict(args, show_comments=True))["tags"][0]["comment"] == "synthetic comment"


def test_collection_listing_and_oversized_record_continuation(samples, fake_ctx):
    collections = ops.trend_tool(fake_ctx, {"op": "oura"})["collections"]
    assert len(set(collections)) == 19
    assert {"workout", "heartrate", "personal_info"} <= set(collections)
    _extra(samples, "session", "huge", MARCH, 2, synthetic_note="X" * 32768)
    _extra(samples, "session", "good", MARCH, 1, heart_rate={"items": [60], "interval": 300})
    first = _records(fake_ctx, "session", limit=1)
    assert first["oversized_records"] == 1
    assert first["records"] == [] and first["next_offset"] == 1
    last = _records(fake_ctx, "session", limit=1, offset=first["next_offset"])
    assert last["records"][0]["id"] == "good" and last["next_offset"] is None
    assert last["records"][0]["heart_rate"] == {"interval": 300}


def test_ax10_fractional_timestamp_sorts_before_whole_second(samples, fake_ctx):
    samples.execute("DELETE FROM oura_ext_state WHERE key='migration:v060_copy'")
    _legacy_sample(samples, "whole", "2026-03-05T12:00:00Z", 50)
    _legacy_sample(samples, "fractional", "2026-03-05T12:00:00.500000Z", 60)
    ext.copy_v060(samples)
    first = _records(fake_ctx, "heartrate", limit=1, **{"from": str(MARCH), "to": str(MARCH)})
    assert first["records"][0]["timestamp"] == "2026-03-05T12:00:00.500000Z"
    assert first["next_offset"] == 1
    second = _records(fake_ctx, "heartrate", limit=1, offset=first["next_offset"])
    assert second["records"][0]["timestamp"] == "2026-03-05T12:00:00Z"
    assert second["next_offset"] is None


def test_ax14_migrated_conflict_versions_are_adjacent_and_resolve(samples, fake_ctx, provider):
    samples.execute("DELETE FROM oura_ext_state WHERE key='migration:v060_copy'")
    _legacy_sample(samples, "legacy", "2026-03-05T12:00:00Z", 60)
    _document(samples, "session", "session-a", MARCH, mood="old")
    samples.execute("UPDATE oura_document SET record_json=? WHERE collection='session'",
                    (oura._json({"id": "session-a", "day": str(MARCH), "mood": "old"}),))
    # Use 0.6.0's source key so the fetched record updates the migrated identity.
    from caduceus.health.apple import _key
    samples.execute("UPDATE sample SET dedupe_key=? WHERE dedupe_key='legacy'",
                    (_key(["oura", "oura:heart_rate", "2026-03-05T12:00:00Z"]),))
    ext.copy_v060(samples)
    provider.routes["heartrate"] = [dict(_reading(MARCH, 75), source="awake")]
    provider.routes["session"] = [{"id": "session-a", "day": str(MARCH), "mood": "new"}]
    scopes = ("heartrate", "session")
    first = _pass(samples, provider, MARCH, scopes=scopes)
    assert (first["kept_conflicts"], first["conflict_deferred"]) == (2, 2)
    for collection, field, expected in (("session", "mood", ["old", "new"]), ("heartrate", "bpm", [60, 75])):
        records = _records(fake_ctx, collection)["records"]
        assert [row[field] for row in records] == expected
        assert [row.get("conflict_version", False) for row in records] == [False, True]
    same = _pass(samples, provider, MARCH, scopes=scopes)
    assert same["kept_conflicts"] == 0 and same["conflict_deferred"] == 2
    provider.routes["heartrate"] = [dict(_reading(MARCH, 60), source="awake")]
    provider.routes["session"] = [dict(_records(fake_ctx, "session")["records"][0])]
    resolved = _pass(samples, provider, MARCH, scopes=scopes)
    assert resolved["conflict_deferred"] == 0
    assert samples.execute("SELECT count(*) FROM oura_ext_conflict").fetchone()[0] == 0
    assert len(_records(fake_ctx, "heartrate")["records"]) == len(_records(fake_ctx, "session")["records"]) == 1


def test_ax11_unknown_scopes_and_ax12_future_padding(samples, fake_ctx, provider):
    future = MARCH + ext.DAY
    provider.routes["sleep_time"] = [{"id": "tomorrow", "day": str(future), "recommendation": "earlier"}]
    first = _pass(samples, provider, MARCH, scopes=())
    assert first["collections"]["sleep_time"] == "ok"
    assert {name for name, _ in provider.requests} == set(ext.SCOPES)
    assert _records(fake_ctx, "sleep_time")["records"] == []
    result = _pass(samples, provider, future, scopes=())
    assert result["collections"]["sleep_time"] == "ok"
    assert _records(fake_ctx, "sleep_time")["records"][0]["id"] == "tomorrow"
    assert "email" not in _records(fake_ctx, "personal_info")["records"][0]


def test_extension_401_never_refreshes(samples, provider, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("an extension request invoked the refresh-capable provider")

    monkeypatch.setattr(oura_auth, "access_token", forbidden)
    provider.routes["heartrate"] = 401
    result = _pass(samples, provider, MARCH)
    assert result["collections"]["heartrate"] == "failed"
    assert len(provider.windows("heartrate")) == 1
    assert "personal_info" in {name for name, _ in provider.requests}
