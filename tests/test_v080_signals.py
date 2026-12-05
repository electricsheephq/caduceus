"""SPEC-080 acceptance using only generated journal, Apple Health and Oura data."""
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
import json
import math
from pathlib import Path
import re
from time import perf_counter

import pytest

from caduceus import ops
from caduceus.core.db import SCHEMA, connect, open_samples
from caduceus.health import oura_ext, trends
from caduceus.tools import TOOLS, make_handler
from oura_v070_timing import TODAY, seed_signal_history


DAY = timedelta(days=1)
NOW = datetime.combine(TODAY, time(18), timezone.utc)
SIGNALS = ("sleep_timing", "recovery", "strain", "breathing_review", "checkin")
ASK = ("Your latest readings look a little different from your usual resting pattern. "
       "How are you feeling? Want company or a quiet minute?")
DISCLAIMER = ("For a clinician. Oura's breathing disturbance index is not events per hour. This is not an ODI, "
              "an AHI or a screening result, and normal averages cannot rule out a sleep breathing problem.")
CONFOUNDERS = "Alcohol, travel, late meals, heat or a short night can do this too."
CLOSED = re.compile(r"\b(?:illness|sick|infection|infected|fever|covid|flu|apnea|apnoea|disorder|"
                    r"disease|stressed|anxious|anxiety|burnout|ODI|AHI)\b|\b(?:diagnos|depress|overtrain)", re.I)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(ops, "datetime", FixedDatetime)


def document(db, collection, day, *, suffix="", **fields):
    ident = f"{collection}-{day}{suffix}"
    db.execute("INSERT INTO oura_document(source_id,collection,document_id,day,record_json,fetched_at) "
               "VALUES (1,?,?,?,?,?)", (collection, ident, str(day), json.dumps(fields), NOW.isoformat()))


def night(db, day, index=0, *, high=0, onset=time(23, 50), end=None, spo2=False, flat=False):
    shift = 0 if flat else (index % 7) - 3
    start = datetime.combine(day - DAY if onset.hour >= 12 else day, onset, timezone.utc)
    end = end or start + timedelta(hours=8)
    document(db, "sleep", day, type="long_sleep", bedtime_start=start.isoformat(), bedtime_end=end.isoformat(),
             lowest_heart_rate=90 if high else 55 + shift, average_hrv=15 if high >= 3 else 65 + shift,
             average_breath=23 if high >= 4 else 15 + shift / 5, total_sleep_duration=25200 + 60 * shift)
    document(db, "daily_readiness", day, temperature_deviation=2 if high >= 2 else shift / 10,
             contributors={"resting_heart_rate": 79, "previous_night": 84})
    if spo2:
        document(db, "daily_spo2", day, spo2_percentage={"average": 95 + shift / 2},
                 breathing_disturbance_index=20 + shift)


def nights(db, count, *, end=TODAY, latest=0, previous=0, **kwargs):
    for ago in range(count - 1, -1, -1):
        night(db, end - ago * DAY, ago, high=latest if ago == 0 else previous if ago == 1 else 0, **kwargs)


def apple(db, day, metric, value, *, provider="apple", offset=0):
    kind, unit = trends.type_id(metric), trends.METRICS[metric][1]
    local = datetime.combine(day, time.min, timezone(timedelta(minutes=offset)))
    instant = local.astimezone(timezone.utc).isoformat()
    db.execute("INSERT INTO sample(source_id,provider,type,source_name,unit,start_utc,end_utc,tz_offset_min,"
               "local_day,value,dedupe_key) VALUES (1,?,?, 'fixture-watch',?,?,?,?,?,?,?)",
               (provider, kind, unit, instant, instant, offset, str(day), value, f"{provider}-{kind}-{day}"))


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)
    elif isinstance(value, dict):
        yield from value
        for item in value.values():
            yield from strings(item)


def wording(result):
    assert not any(CLOSED.search(value) for value in strings(result))
    if "path" in result:
        report = Path(result["path"]).read_text(encoding="utf-8")
        generated, heading, _ = report.partition("\n## Your notes\n")
        assert not CLOSED.search(generated.replace(DISCLAIMER, "", 1) + heading)


def call(ctx, op, **args):
    result = ops.trend_tool(ctx, {"op": op, **args})
    wording(result)
    return result


def contributor(result, signal, source="oura"):
    return next(row for row in result["contributors"] if row["signal"] == signal and row["source"] == source)


def test_z_excludes_observed_point_and_logs_hrv(samples, fake_ctx):
    baseline = [math.exp(i) for i in range(1, 8)]
    for ago, value in enumerate(baseline, 1):
        document(samples, "sleep", TODAY - ago * DAY, type="long_sleep", average_hrv=value,
                 bedtime_end=datetime.combine(TODAY - ago * DAY, time(7), timezone.utc).isoformat())
    document(samples, "sleep", TODAY, type="long_sleep", average_hrv=math.exp(10),
             bedtime_end=NOW.isoformat())
    scored = contributor(call(fake_ctx, "strain"), "hrv_rmssd")
    assert scored["value"] == pytest.approx(10, abs=1e-9)
    assert scored["baseline_median"] == pytest.approx(4, abs=1e-9)
    assert scored["z"] == pytest.approx((10 - 4) / (1.4826 * 2), abs=1e-9)


@pytest.mark.parametrize("count", [7, 9], ids=["six-prior", "zero-mad"])
def test_z_unscored(samples, fake_ctx, count):
    nights(samples, count, latest=2, flat=True)
    result = contributor(call(fake_ctx, "strain"), "resting_heart_rate")
    assert result["z"] is None
    if count == 7:
        assert {k: result[k] for k in ("status", "have", "need")} == {
            "status": "not_enough_data", "have": 6, "need": 7}
    else:
        assert result["baseline_median"] == 55
    assert result["beyond"] is False


@pytest.mark.parametrize(("count", "tier"), [(7, "provisional"), (13, "provisional"), (14, "full"), (28, "full")])
def test_tiers(samples, fake_ctx, count, tier):
    nights(samples, count + 1, latest=2)
    result = contributor(call(fake_ctx, "strain"), "resting_heart_rate")
    assert result["baseline"] == tier
    assert result["z"] > 2
    assert result["beyond"] is (tier == "full")


def test_long_apple_history_is_ready_even_with_sparse_recent_days(samples, fake_ctx):
    for ago in range(423):
        if 0 < ago < 24:
            continue
        apple(samples, TODAY - ago * DAY, "resting_heart_rate", 60 + ago % 9)
    nights(samples, 3)
    result = call(fake_ctx, "recovery")
    history = contributor(result, "resting_heart_rate", "apple")
    assert history["baseline"] == "full" and history["have"] == 28
    assert history["value"] == 60 and history["baseline_median"] == 64
    oura = contributor(result, "resting_heart_rate")
    assert (oura["status"], oura["have"], oura["need"]) == ("not_enough_data", 0, 7)


def test_sources_and_readiness_stay_separate(samples, fake_ctx):
    nights(samples, 25)
    for ago in range(25):
        apple(samples, TODAY - ago * DAY, "hrv", 25 + ago % 8, provider="conduit")
    result = call(fake_ctx, "recovery")
    assert result["readiness_contributors"] == {"resting_heart_rate": 79, "previous_night": 84}
    for group in [result, *result["days"]]:
        observed = {(row["signal"], row["source"]) for row in group["contributors"] if row["signal"].startswith("hrv")}
        assert observed == {("hrv_rmssd", "oura"), ("hrv_sdnn", "apple")}
    assert contributor(result, "hrv_rmssd")["value"] > contributor(result, "hrv_sdnn", "apple")["value"]


def test_stress_seconds_are_context_minutes_only(samples, fake_ctx):
    fake_ctx.config["checkin_signal"] = True
    nights(samples, 20)
    document(samples, "daily_stress", TODAY, stress_high=5400, recovery_high=3333)
    result = call(fake_ctx, "checkin")
    assert result["context"] == {"source": "oura", "stress_high_minutes": 90.0, "recovery_high_minutes": 55.5}
    assert result["flag"] is False


@pytest.mark.parametrize(("count", "latest", "previous", "unusual"), [
    (22, 2, 0, False), (22, 1, 1, False), (22, 2, 2, True), (12, 2, 2, False),
])
def test_strain_needs_two_full_tier_exceptions_on_each_night(samples, fake_ctx, count, latest, previous, unusual):
    nights(samples, count, latest=latest, previous=previous)
    result = call(fake_ctx, "strain")
    assert result["unusual"] is unusual
    assert result["note"] == CONFOUNDERS


def test_strain_does_not_skip_missing_night_or_count_in_progress(samples, fake_ctx):
    nights(samples, 22, end=TODAY - 3 * DAY, latest=2)
    night(samples, TODAY - DAY, high=2)
    night(samples, TODAY, high=2, end=NOW + DAY)
    result = call(fake_ctx, "strain")
    assert result["night"] == str(TODAY - DAY)
    assert result["unusual"] is False


@pytest.mark.parametrize("case", ["off", "stale", "flag-and-repeat"])
def test_checkin_is_opt_in_fresh_and_keyed_by_night(samples, fake_ctx, case):
    if case == "off":
        assert call(fake_ctx, "checkin") == {"enabled": False}
        return
    fake_ctx.config["checkin_signal"] = True
    if case == "stale":
        nights(samples, 19, end=TODAY - 2 * DAY, latest=2)
        night(samples, TODAY - DAY, high=2, end=NOW - timedelta(hours=30))
        assert call(fake_ctx, "checkin") == {"flag": False, "reason": "no fresh night"}
        return
    nights(samples, 20, latest=2, previous=2)
    result = call(fake_ctx, "checkin")
    assert result["flag"] is True and result["ask"] == ASK and result["night"] == str(TODAY)
    assert result["observed_at"] == datetime.combine(TODAY, time(7, 50), timezone.utc).isoformat()
    assert result == call(fake_ctx, "checkin")


def test_circular_sleep_timing_across_midnight_and_free_days(samples, fake_ctx):
    for ago in range(10):
        day = TODAY - ago * DAY
        night(samples, day, ago, onset=time(0, 10) if ago % 2 else time(23, 50))
    document(samples, "sleep", TODAY, suffix="-short", type="sleep", total_sleep_duration=600)
    expected = math.sqrt(-2 * math.log(math.cos(2 * math.pi * 10 / 1440))) * 1440 / (2 * math.pi)
    result = call(fake_ctx, "sleep_timing", free_days=["Saturday", "Sunday"])
    assert result["night_count"] == 10
    for metric in ("onset", "offset", "midpoint"):
        assert result["circular_sd_minutes"][metric] == pytest.approx(expected, abs=1e-9)
    assert result["nights"][-1]["onset"] == "23:50:00" and result["nights"][-1]["midpoint"] == "03:50:00"
    assert result["free_day_difference"]["signed_minutes"] == pytest.approx(0, abs=1e-9)
    assert result["free_day_difference"]["absolute_minutes"] == abs(result["free_day_difference"]["signed_minutes"])
    assert call(fake_ctx, "sleep_timing", free_days=[])["free_day_difference"]["status"] == "not_enough_data"
    assert call(fake_ctx, "sleep_timing", days=6)["circular_sd_minutes"] == {
        "status": "not_enough_data", "have": 6, "need": 7}


def test_sri_uses_only_complete_24h_day_pairs(samples, fake_ctx):
    from caduceus.health.signals import sleep_regularity_index

    day = [0] * 16 + [1] * 8
    inverted = [1 - item for item in day]
    assert sleep_regularity_index([day] * 6, epoch_seconds=3600)["value"] == 100
    assert sleep_regularity_index([day, inverted] * 3, epoch_seconds=3600)["value"] == -100
    assert sleep_regularity_index([day] * 5, epoch_seconds=3600)["status"] == "not_enough_data"
    assert sleep_regularity_index([day] * 5 + [day[:-1]], epoch_seconds=3600)["status"] == "not_enough_data"
    nights(samples, 10)
    assert call(fake_ctx, "sleep_timing")["sri"] == {
        "status": "unavailable", "reason": "needs 24-hour sleep/wake coverage"}


def report(ctx, **args):
    result = call(ctx, "breathing_review", **args)
    path = Path(result["path"])
    assert result["file_url"] == path.as_uri()
    return result, path.read_text(encoding="utf-8")


def journal(db, day, body, category="wellness"):
    db.execute("INSERT INTO journal(ts,text,category,created_at) VALUES (?,?,?,?)",
               (str(day), body, category, NOW.isoformat()))


def test_breathing_report_threshold_and_policy(samples, vault, fake_ctx):
    nights(samples, 10, spo2=True)
    journal(vault, TODAY, "Anxiety came up overnight.", "mental_health")
    journal(vault, TODAY - DAY, "Anxiety came up again.")
    fake_ctx.config["hidden_categories"] = ["mental_health"]
    result, body = report(fake_ctx)
    assert result["night_count"] == 10
    assert DISCLAIMER in body and "Anxiety came up" not in body
    assert "SpO2 average" in body and "Breathing disturbance index" in body and "Respiratory rate" in body
    assert "per day" in body
    _, short = report(fake_ctx, days=6)
    assert "6 of 7" in short and "per day" not in short


def test_amendment_visible_wording_is_quoted_verbatim(samples, vault, fake_ctx):
    nights(samples, 7, spo2=True)
    entry = "I felt sick after dinner.\nHere are my **own words**."
    journal(vault, TODAY, entry)
    _, body = report(fake_ctx)
    _, heading, quoted = body.partition("\n## Your notes\n")
    assert heading and entry in quoted and str(TODAY) in quoted


def test_wording_over_every_operation(samples, vault, fake_ctx):
    nights(samples, 21, latest=2, previous=2, spo2=True)
    journal(vault, TODAY, "I felt sick after dinner.")
    fake_ctx.config["checkin_signal"] = True
    for op in SIGNALS:
        result = call(fake_ctx, op)
        assert isinstance(result["note"], str)
        for row in result["contributors"]:
            assert {"signal", "source", "value", "unit", "baseline_median", "z", "direction"} <= row.keys()


@pytest.mark.parametrize("op", SIGNALS)
def test_wellness_hidden_before_readiness(op, data_dir, fake_ctx, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("the hidden operation opened health data")

    monkeypatch.setattr(ops, "_oura_samples_ready", forbidden)
    fake_ctx.config["hidden_categories"] = ["wellness"]
    assert call(fake_ctx, op) == ops._withheld(1)
    assert not list(data_dir.iterdir())


def storage(root, *, include_rows=False):
    result = {}
    for db_file in sorted(root.glob("*.db")):
        with oura_ext.read_samples(db_file) as db:
            for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
                result[db_file.name, name] = ([tuple(row) for row in db.execute(f'SELECT * FROM "{name}" ORDER BY rowid')]
                                              if include_rows else db.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0])
    return result


def test_prepared_operations_only_write_the_report(data_dir, fake_ctx):
    with closing(open_samples()) as db:
        nights(db, 20, spo2=True)
        assert oura_ext.copy_checked(db)
    ops.capture_tool(fake_ctx, {"op": "journal", "text": "Synthetic note", "date": str(TODAY)})
    fake_ctx.config["checkin_signal"] = True
    files = set(data_dir.rglob("*"))
    counts = storage(data_dir)
    assert files == set(data_dir.rglob("*"))
    for op in SIGNALS:
        result = call(fake_ctx, op)
        after = set(data_dir.rglob("*"))
        assert storage(data_dir) == counts
        assert after == set(data_dir.rglob("*"))
        if op == "breathing_review":
            assert {path for path in after - files if path.is_file()} == {Path(result["path"])}
            assert files <= after
            files = after
        assert files == after


def test_amendment_first_operation_only_performs_existing_copy(data_dir, tmp_path, fake_ctx):
    expected_root = tmp_path / "reference"
    expected_root.mkdir()
    for root in (data_dir, expected_root):
        with closing(connect(root / "samples.db")) as db:
            for filename in ("20_samples.sql", "21_oura.sql"):
                db.executescript((SCHEMA / "samples" / filename).read_text(encoding="utf-8"))
            document(db, "session", TODAY, start_datetime=NOW.isoformat())
            nights(db, 8)
            assert not oura_ext.copy_checked(db)
    with closing(open_samples(expected_root / "samples.db")) as db:
        assert oura_ext.copy_checked(db)
    call(fake_ctx, "sleep_timing")
    assert sorted(p.name for p in data_dir.iterdir()) == ["samples.db"]
    assert storage(data_dir, include_rows=True) == storage(expected_root, include_rows=True)


def test_a7_each_warm_tool_is_under_one_second(data_dir, fake_ctx, record_property):
    fake_ctx.config["checkin_signal"] = True
    with closing(open_samples()) as db:
        seed_signal_history(db)
    tool = make_handler("caduceus_trend", fake_ctx)
    for op in SIGNALS:
        args = {"op": op, **({"days": 91} if op == "recovery" else {})}
        assert "error" not in json.loads(tool(args))
        start = perf_counter()
        received = tool(args)
        elapsed = perf_counter() - start
        result = json.loads(received)
        assert "error" not in result
        if op == "recovery":
            assert len(result["days"]) == 90
        record_property(f"a7_{op}_seconds", elapsed)
        print(f"A7 {op}: {elapsed:.6f} s warm")
        assert elapsed < 1


def test_trend_schema_lists_the_ops_without_registering_more_tools():
    assert len(TOOLS) == 4
    trend = next(tool for tool in TOOLS if tool["name"] == "caduceus_trend")
    available = trend["parameters"]["properties"]["op"]["enum"]
    assert all(op in available and op in trend["description"] for op in SIGNALS)


def test_a2_f1_readiness_withholds_nonnumeric_values(samples, fake_ctx):
    nights(samples, 8, end=TODAY - DAY)
    night(samples, TODAY)
    samples.execute("UPDATE oura_document SET record_json=? WHERE collection='daily_readiness' AND day=?",
                    (json.dumps({"contributors": {"resting_heart_rate": 83, "sleep_balance": 1.5,
                                                  "body_temperature": "Anxiety came up overnight.",
                                                  "hrv_balance": {"x": 1}, "previous_night": True,
                                                  "recovery_index": None}}), str(TODAY)))
    fake_ctx.config["hidden_categories"] = ["mental_health"]
    result = ops.trend_tool(fake_ctx, {"op": "recovery"})
    assert result["readiness_contributors"] == {"resting_heart_rate": 83, "sleep_balance": 1.5}
    assert result["withheld"] == 4
    wording(result)


def test_a2_f2_recovery_caps_days_at_90(samples, fake_ctx):
    nights(samples, 100)
    result = call(fake_ctx, "recovery", days=91)
    assert len(result["days"]) == 90
    assert result == call(fake_ctx, "recovery", days=90)


def test_a2_f3_recovery_baseline_precedes_entire_scored_week(samples, fake_ctx):
    for ago in range(13, -1, -1):
        logged = ago - 6 if ago >= 7 else 10
        document(samples, "sleep", TODAY - ago * DAY, type="long_sleep", average_hrv=math.exp(logged))
    result = contributor(call(fake_ctx, "recovery", days=1), "hrv_rmssd")
    assert result["value"] == pytest.approx(10, abs=1e-9)
    assert result["have"] == 7 and result["baseline"] == "provisional"
    assert result["baseline_median"] == pytest.approx(4, abs=1e-9)
    assert result["z"] == pytest.approx((10 - 4) / (1.4826 * 2), abs=1e-9)


def test_a2_f4_short_winners_never_enter_night_signals(samples, fake_ctx):
    nights(samples, 23, end=TODAY - 2 * DAY)
    for day in (TODAY - DAY, TODAY):
        start = datetime.combine(day, time(7), timezone.utc)
        document(samples, "sleep", day, type="sleep", total_sleep_duration=3000, lowest_heart_rate=90, average_hrv=15,
                 bedtime_start=start.isoformat(), bedtime_end=(start + timedelta(minutes=50)).isoformat())
    fake_ctx.config["checkin_signal"] = True
    assert call(fake_ctx, "checkin") == {"flag": False, "reason": "no fresh night"}
    assert call(fake_ctx, "strain")["night"] == str(TODAY - 2 * DAY)
    assert not call(fake_ctx, "recovery", days=2)["days"]
    assert call(fake_ctx, "sleep_timing", days=2)["night_count"] == 0
    document(samples, "sleep", TODAY, suffix="-three-hours", type="sleep", total_sleep_duration=10800,
             bedtime_start=datetime.combine(TODAY, time(2), timezone.utc).isoformat(),
             bedtime_end=datetime.combine(TODAY, time(5), timezone.utc).isoformat())
    assert call(fake_ctx, "sleep_timing", days=2)["night_count"] == 1


def _local_night(db, day, start, end, *, high=False):
    document(db, "sleep", day, type="long_sleep", total_sleep_duration=25200, lowest_heart_rate=90 if high else 55,
             average_hrv=15 if high else 65, bedtime_start=start, bedtime_end=end)
    document(db, "daily_readiness", day, temperature_deviation=2 if high else 0)


def test_a2_f5_date_line_follows_end_instant(samples, fake_ctx):
    today, yesterday = str(TODAY), str(TODAY - DAY)
    _local_night(samples, TODAY, f"{yesterday}T23:00:00+13:00", f"{today}T06:00:00+13:00")
    _local_night(samples, TODAY - DAY, f"{yesterday}T08:00:00-10:00", f"{yesterday}T16:00:00-10:00")
    fake_ctx.config["checkin_signal"] = True
    result = call(fake_ctx, "checkin")
    assert result["night"] == yesterday
    assert result["observed_at"] == f"{yesterday}T16:00:00-10:00"
    assert call(fake_ctx, "strain")["previous"]["night"] == today


def test_a2_f5_non_utc_previous_night_can_cross_local_date_gap(samples, fake_ctx):
    nights(samples, 20, end=TODAY - 3 * DAY)
    today, yesterday, earlier = (str(TODAY - ago * DAY) for ago in range(3))
    _local_night(samples, TODAY - 2 * DAY, f"{earlier}T12:00:00-10:00", f"{earlier}T20:00:00-10:00", high=True)
    _local_night(samples, TODAY, f"{yesterday}T23:00:00+09:00", f"{today}T08:00:00+09:00", high=True)
    result = call(fake_ctx, "strain")
    assert result["previous"]["night"] == earlier
    assert result["unusual"] is True


def test_a2_f6_mad_floor_avoids_quantized_heart_rate_spike(samples, fake_ctx):
    for ago in range(29):
        day = TODAY - ago * DAY
        document(samples, "sleep", day, type="long_sleep", lowest_heart_rate=57 if not ago else 55 + ago % 2,
                 bedtime_end=datetime.combine(day, time(7), timezone.utc).isoformat())
    row = contributor(call(fake_ctx, "strain"), "resting_heart_rate")
    assert row["baseline"] == "full"
    assert row["z"] == pytest.approx(1.5 / 1.4826)
    assert row["beyond"] is False


def test_a2_f7_dst_midpoint_uses_local_clock_endpoints(samples, fake_ctx):
    spring_forward = TODAY.replace(day=8)
    _local_night(samples, spring_forward, f"{spring_forward - DAY}T23:00:00-05:00", f"{spring_forward}T09:00:00-04:00")
    result = call(fake_ctx, "sleep_timing")
    assert result["nights"][0]["midpoint"] == "04:00:00"


def test_a2_f8_apple_recovery_uses_configured_provider_order(samples, fake_ctx):
    apple(samples, TODAY, "resting_heart_rate", 60)
    apple(samples, TODAY, "resting_heart_rate", 90, provider="conduit")
    fake_ctx.config["source_preference"] = ["resting_heart_rate:conduit,apple"]
    assert contributor(call(fake_ctx, "recovery"), "resting_heart_rate", "apple")["value"] == 90


@pytest.mark.parametrize("op", SIGNALS)
def test_a3_f17_every_signal_reports_unreadable_samples(data_dir, fake_ctx, op):
    with closing(open_samples()) as db:
        nights(db, 20, latest=2, previous=2)
    (data_dir / "samples.db-wal").touch()
    fake_ctx.config["checkin_signal"] = True
    assert call(fake_ctx, op) == {"status": "unavailable", "reason": "data unavailable"}
    assert not (data_dir / "reports").exists()


def test_a2_f9_existing_unreadable_journal_is_named(data_dir, fake_ctx):
    ops.capture_tool(fake_ctx, {"op": "journal", "text": "Fixture note", "date": str(TODAY)})
    (data_dir / "vault.db-wal").touch()
    _, body = report(fake_ctx)
    assert "Your notes: could not be read" in body
    assert "Fixture note" not in body


def test_a2_f10_breathing_keeps_oxygen_only_days(samples, fake_ctx):
    for ago in range(7):
        document(samples, "daily_spo2", TODAY - ago * DAY, spo2_percentage={"average": 95 + ago / 2},
                 breathing_disturbance_index=20 + ago)
    result, body = report(fake_ctx)
    assert result["night_count"] == 7
    assert f"| {TODAY} | 95 | 20 |  |" in body
    assert {row["signal"] for row in result["contributors"]} == {"spo2_average", "breathing_disturbance_index"}


def test_a2_f11_apple_only_window_uses_stored_local_day(samples, fake_ctx):
    apple(samples, TODAY, "resting_heart_rate", 60, offset=540)
    apple(samples, TODAY + DAY, "resting_heart_rate", 88, offset=540)
    result = call(fake_ctx, "recovery", days=1)
    assert [row["day"] for row in result["days"]] == [str(TODAY + DAY)]
    row = contributor(result, "resting_heart_rate", "apple")
    assert row["day"] == str(TODAY + DAY)


def test_a2_f12_readiness_uses_its_own_latest_day(samples, fake_ctx):
    nights(samples, 8, end=TODAY - DAY)
    document(samples, "daily_readiness", TODAY, contributors={"resting_heart_rate": 91})
    assert call(fake_ctx, "recovery")["readiness_contributors"] == {"resting_heart_rate": 91}


def test_a2_f13_hidden_journal_notes_are_counted_once(vault, fake_ctx):
    journal(vault, TODAY, "Hidden anxiety note.", "mental_health")
    journal(vault, TODAY - DAY, "Another anxiety note.")
    journal(vault, TODAY, "Visible note.")
    journal(vault, TODAY - 30 * DAY, "Out of range anxiety note.")
    fake_ctx.config["hidden_categories"] = ["mental_health"]
    result, body = report(fake_ctx)
    assert result["withheld"] == 2
    assert "Visible note." in body and "anxiety note" not in body


def test_a2_nit_checkin_setting_is_declared_bool(fake_ctx):
    manifest = (Path(__file__).resolve().parents[1] / "plugin.yaml").read_text(encoding="utf-8")
    setting = re.search(r"^  checkin_signal:\n((?:^    .*\n)+)", manifest, re.M)
    assert setting and "    type: bool" in setting[1].splitlines()
    fake_ctx.config["checkin_signal"] = "true"
    assert call(fake_ctx, "checkin") == {"enabled": False}


def test_a3_f14_readiness_keys_are_allowlisted(samples, fake_ctx):
    key = "Anxiety came up overnight"
    documented = dict.fromkeys(("activity_balance", "body_temperature", "hrv_balance", "previous_day_activity",
                                "previous_night", "recovery_index", "resting_heart_rate", "sleep_balance",
                                "sleep_regularity"), 80)
    document(samples, "daily_readiness", TODAY, contributors={**documented, key: 3})
    fake_ctx.config["hidden_categories"] = ["mental_health"]
    result = ops.trend_tool(fake_ctx, {"op": "recovery"})
    assert key not in json.dumps(result)
    assert result["readiness_contributors"] == documented
    assert result["withheld"] == 1


@pytest.mark.parametrize(("onset", "wake", "midpoint"), [
    ("22:00:00", "10:00:00", "04:00:00"),
    ("20:00:00", "09:00:00", "02:30:00"),
])
def test_a3_f15_midpoint_follows_recorded_interval(samples, fake_ctx, onset, wake, midpoint):
    _local_night(samples, TODAY, f"{TODAY - DAY}T{onset}+00:00", f"{TODAY}T{wake}+00:00")
    assert call(fake_ctx, "sleep_timing")["nights"][0]["midpoint"] == midpoint


def test_a3_f15_half_day_delta_keeps_direction():
    from caduceus.health.signals import _clock_delta

    assert (_clock_delta(720), _clock_delta(-720)) == (720, -720)


@pytest.mark.parametrize(("oura_tail", "limit"), [(0, 0.050), (10_000, 0.200)], ids=["apple-tail", "oura-tail"])
def test_a3b_f16_local_day_stops_at_latest_stored_apple_sample(record_property, oura_tail, limit):
    from caduceus.health.signals import _local_day

    def history(db, count, provider):
        db.execute("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<?) "
                   "INSERT INTO sample(source_id,provider,type,source_name,start_utc,end_utc,tz_offset_min,local_day,"
                   "dedupe_key) SELECT 1,?,'fixture','fixture-watch','2000-01-01T00:00:00Z',"
                   "'2000-01-01T00:00:00Z',0,'2000-01-01',? || i FROM n", (count, provider, provider))

    with closing(open_samples(":memory:")) as db:
        # A later timestamp at a lower ID must lose to a more recently stored reading.
        apple(db, TODAY, "resting_heart_rate", 60)
        db.execute("UPDATE sample SET start_utc=?", (str(TODAY) + "T17:00:00Z",))
        history(db, 2_000_000 - oura_tail - 3, "apple")
        apple(db, TODAY + DAY, "resting_heart_rate", 88, offset=540)
        apple(db, TODAY + 2 * DAY, "resting_heart_rate", 72, offset=0)
        if oura_tail:
            history(db, oura_tail, "oura")
        assert db.execute("SELECT count(*) FROM sample").fetchone()[0] == 2_000_000
        db.execute("PRAGMA query_only=ON")
        queries = []
        db.set_trace_callback(queries.append)
        start = perf_counter()
        local_day = _local_day(db, NOW)
        elapsed = perf_counter() - start
        db.set_trace_callback(None)
        assert local_day == TODAY + DAY
        lookup = next(query for query in queries if query.startswith("SELECT tz_offset_min FROM sample"))
        plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + lookup)]
        record_property(f"apple_clock_lookup_oura_tail_{oura_tail}_seconds", elapsed)
        print(f"F16 Apple clock (2M rows, Oura tail {oura_tail}): {elapsed:.6f} s")
        assert elapsed < limit
        assert "ORDER BY id DESC LIMIT 1" in lookup
        assert not any("TEMP B-TREE" in step for step in plan)
        assert "sample_apple_clock" not in {row[1] for row in db.execute("PRAGMA index_list(sample)")}


def test_a3b_f16_oura_offset_skips_apple_fallback(samples):
    from caduceus.health.signals import _local_day

    apple(samples, TODAY + DAY, "resting_heart_rate", 88, offset=540)
    _local_night(samples, TODAY, f"{TODAY - DAY}T23:00:00+00:00", f"{TODAY}T07:00:00+00:00")
    queries = []
    samples.set_trace_callback(queries.append)
    try:
        assert _local_day(samples, NOW) == TODAY
    finally:
        samples.set_trace_callback(None)
    assert not any(query.startswith("SELECT tz_offset_min FROM sample") for query in queries)


@pytest.mark.parametrize("fields", [{}, {"contributors": None}], ids=["absent", "null"])
def test_a3_f18_missing_readiness_contributors_are_not_withheld(samples, fake_ctx, fields):
    document(samples, "daily_readiness", TODAY, **fields)
    result = call(fake_ctx, "recovery")
    assert result["readiness_contributors"] == {}
    assert result.get("withheld", 0) == 0
