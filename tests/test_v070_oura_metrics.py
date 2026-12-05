"""Public view proofs. New-surface comparisons are red on v0.5.1 (4.7)."""
import json
import os
from datetime import date, datetime, timedelta, timezone

import pytest

from caduceus import ops
from caduceus.health import oura, trends

DAY = timedelta(days=1)
MARCH = date(2026, 3, 5)


def _document(samples, collection, ident, day, **fields):
    document = {"id": ident, "day": str(day), **fields}
    samples.execute(
        "INSERT INTO oura_document(source_id,collection,document_id,day,record_json,fetched_at) VALUES (1,?,?,?,?,?) "
        "ON CONFLICT(collection,document_id) DO UPDATE SET day=excluded.day,record_json=excluded.record_json",
        (collection, ident, str(day), json.dumps(document), "2026-03-06T00:00:00+00:00"),
    )


def _extra(samples, collection, ident, day, seq, **fields):
    raw = json.dumps({"id": ident, "day": str(day), **fields})
    samples.execute("INSERT INTO oura_ext_document VALUES (?,?,?,?,?,?,NULL,NULL,NULL)",
                    (collection, ident, str(day), raw, f"fixture-{seq}", seq))


def _series(samples, *points):
    return samples.executemany("INSERT INTO oura_ext_series VALUES (?,'heartrate',?,?,NULL,?,NULL,NULL,NULL,?)",
                               [(f"fixture-{i}", moment, value, i, i) for i, (moment, value) in enumerate(points, 1)])


def _trend(ctx, metric, **kwargs):
    return ops.trend_tool(ctx, {"op": "series", "metric": metric, "bucket": "day", **kwargs})


def test_scores_preserve_legacy_sensitive_contributor_when_tag_is_withheld(samples, fake_ctx):
    fake_ctx.config["privacy_level"] = "standard"
    _document(samples, "daily_readiness", "readiness", MARCH, score=75, contributors={"ovarian_cancer": 1})
    _extra(samples, "enhanced_tag", "tag", MARCH, 1, custom_name="ovarian_cancer")
    _extra(samples, "tag", "tag-only", MARCH + DAY, 2, tags=["ovarian_cancer"])
    output = ops.trend_tool(fake_ctx, {"op": "scores", "from": str(MARCH), "to": str(MARCH + DAY)})
    assert output["days"] == [{"day": str(MARCH), "daily_readiness": {
        "score": 75, "contributors": {"ovarian_cancer": 1}
    }}]
    assert output["withheld"] == 2


def test_sleep_time_winner_is_independent_of_physical_row_order(samples, fake_ctx, monkeypatch):
    if os.environ.get("CADUCEUS_V070_MUTATION") == "rowid":
        from caduceus.health import oura_views

        def physical_order(db, collections, _start, _end):
            for collection, day, raw in db.execute(
                    "SELECT collection,day,record_json FROM oura_ext_document ORDER BY rowid"):
                if collection in collections:
                    yield collection, date.fromisoformat(day), json.loads(raw)

        monkeypatch.setattr(oura_views, "_documents", physical_order)
    _extra(samples, "sleep_time", "b", MARCH, 2, recommendation="later")
    _extra(samples, "sleep_time", "a", MARCH, 1, recommendation="earlier")
    args = {"op": "scores", "from": str(MARCH), "to": str(MARCH)}
    first = ops.trend_tool(fake_ctx, args)
    assert first["days"][0]["sleep_time"]["recommendation"] == "later"
    rows = samples.execute("SELECT * FROM oura_ext_document ORDER BY rowid DESC").fetchall()
    samples.execute("DELETE FROM oura_ext_document")
    samples.executemany("INSERT INTO oura_ext_document VALUES (?,?,?,?,?,?,?,?,?)", rows)
    assert ops.trend_tool(fake_ctx, args) == first


def test_workout_move_keeps_omitted_sibling(samples, fake_ctx):
    for ident, minutes in (("move", 30), ("kept", 10)):
        _document(samples, "workout", ident, MARCH, start_datetime=f"{MARCH}T08:00:00Z",
                  end_datetime=f"{MARCH}T08:{minutes:02d}:00Z")
    moved = MARCH + 3 * DAY
    _document(samples, "workout", "move", moved, start_datetime=f"{moved}T08:00:00Z",
              end_datetime=f"{moved}T08:30:00Z")
    result = _trend(fake_ctx, "workout_minutes")
    assert [(row["day"], row["value"]) for row in result["points"]] == [(str(MARCH), 10), (str(moved), 30)]
    assert samples.execute("SELECT count(*) FROM oura_document WHERE collection='workout'").fetchone()[0] == 2


def test_hrv_source_and_deleted_night(samples, vault, fake_ctx):
    class Client:
        document = {"id": "night", "day": str(MARCH), "type": "long_sleep",
                    "bedtime_start": f"{MARCH}T01:00:00Z", "total_sleep_duration": 3600, "average_hrv": 61,
                    "hrv": {"timestamp": f"{MARCH}T01:00:00Z", "interval": 300, "items": [40, 80]}}

        def list(self, collection, *_):
            return [self.document] if collection == "sleep" else []

    client = Client()
    oura.sync_oura(client, samples, vault, today=MARCH, backfill_days=1)
    assert _trend(fake_ctx, "hrv_rmssd_sleep")["points"][0]["value"] == 61
    assert _trend(fake_ctx, "hrv_rmssd")["points"][0]["value"] == 60
    client.document["hrv"].pop("interval")
    oura.sync_oura(client, samples, vault, today=MARCH, backfill_days=1)
    assert _trend(fake_ctx, "hrv_rmssd")["points"] == []
    assert _trend(fake_ctx, "hrv_rmssd_sleep")["points"][0]["value"] == 61
    client.document["type"] = "deleted"
    oura.sync_oura(client, samples, vault, today=MARCH, backfill_days=1)
    assert _trend(fake_ctx, "hrv_rmssd")["points"] == []
    assert _trend(fake_ctx, "night_total_sleep_duration")["points"] == []
    assert _trend(fake_ctx, "hrv_rmssd_sleep")["points"][0]["value"] == 61


@pytest.mark.parametrize("old,new,skip", [("-11:00", "+14:00", True), ("+14:00", "-11:00", False),
                                         ("-05:00", "-04:00", False)])
def test_series_microsecond_boundaries(samples, fake_ctx, old, new, skip, monkeypatch):
    from caduceus.health import oura_metrics
    from caduceus.health.oura_ext import timestamp_us

    second = MARCH + DAY
    _document(samples, "sleep", "night-1", MARCH, type="long_sleep", bedtime_start=f"{MARCH}T12:00:00{old}")
    _document(samples, "sleep", "night-2", second, type="long_sleep", bedtime_start=f"{second}T12:00:00{new}")
    days = [MARCH + i * DAY for i in range(-1, 4)]
    raw = [timestamp_us(datetime.fromisoformat(f"{day}T00:00:00{old if day < second else new}"))
           for day in days]
    boundaries = [max(value, previous) for value, previous in zip(raw, raw[:1] + raw)]
    if os.environ.get("CADUCEUS_V070_MUTATION") == "boundaries":
        monkeypatch.setattr(oura_metrics, "day_boundaries", lambda _db, requested: [
            timestamp_us(datetime.fromisoformat(f"{day}T00:00:00{old if day < second else new}"))
            for day in requested
        ])
    observed = oura_metrics.day_boundaries(samples, days)
    assert observed == boundaries
    assert observed == sorted(observed)
    assert (observed[1] == observed[2]) is skip
    assert oura_metrics.day_boundaries(samples, days[1:4]) == observed[1:4]
    _series(samples, (observed[2] - 1, 60), (observed[2], 90))
    result = _trend(fake_ctx, "heart_rate_oura", start=str(days[0]), end=str(days[-1]))
    assert [row["value"] for row in result["points"]] == [60, 90]
    assert result["points"][-1] == {"day": str(second), "value": 90, "n_days": 1, "sources": ["Oura"],
                                    "min": 90, "max": 90}
    individually = [_trend(fake_ctx, "heart_rate_oura", start=str(day), end=str(day))["points"]
                    for day in days]
    assert [row for group in individually for row in group] == result["points"]


def test_public_metrics_compare_and_scores_leave_raw_and_state_unchanged(samples, fake_ctx, monkeypatch):
    from caduceus.health import oura_metrics
    from caduceus.health.oura_ext import _set, timestamp_us

    last = MARCH + 40 * DAY
    _series(samples, (timestamp_us(datetime.combine(MARCH, datetime.min.time(), timezone.utc)), 60),
            (timestamp_us(datetime.combine(last, datetime.min.time(), timezone.utc)), 80))
    trends.recompute_rollups(samples)
    before = list(samples.iterdump())
    if os.environ.get("CADUCEUS_V070_MUTATION") == "read_write":
        points = oura_metrics.points

        def write_on_read(db, *args):
            _set(db, "mutated_read", "1")
            return points(db, *args)

        monkeypatch.setattr(oura_metrics, "points", write_on_read)
    metrics = ops.trend_tool(fake_ctx, {"op": "metrics"})["metrics"]
    assert "heart_rate_oura" in {item["metric"] for item in metrics}
    compare = ops.trend_tool(fake_ctx, {"op": "compare", "metric": "heart_rate_oura", "pivot": str(MARCH)})
    assert compare["after"]["n_days"] == 2
    assert compare["after"]["last"]["value"] == 80
    assert compare["data_range"] == {"first_day": str(MARCH), "last_day": str(last)}
    ops.trend_tool(fake_ctx, {"op": "scores", "from": str(MARCH), "to": str(last - 20 * DAY)})
    assert list(samples.iterdump()) == before


def test_settings_and_status_do_not_create_samples(fake_ctx, data_dir):
    settings = ops.capture_tool(fake_ctx, {"op": "settings"})["health_sources"]["oura"]
    assert settings.get("extension") == {}
    assert "Oura extension:" in ops.command(fake_ctx, "oura status")
    assert not (data_dir / "samples.db").exists()
