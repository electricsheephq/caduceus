"""Daily answers say the right number in the right unit, and say when a day or a source is incomplete."""
from datetime import date, datetime
from pathlib import Path

import pytest

from caduceus import ops
from caduceus.brief import write_brief
from caduceus.core import sources
from caduceus.core.db import write_txn
from caduceus.core.policy import Policy
from caduceus.health import trends
from test_v070_oura_metrics import _document

LAST = "2026-03-10"  # the day the invented Apple export was made
BEFORE, AFTER = "2026-03-09", "2026-03-11"


def add(samples, metric, provider, value, *, day=LAST, unit=None, source=None, source_id=1, hours=None):
    """One stored reading, as the importers write it; ``hours`` is a night's (start, end) on ``day``."""
    start, end = hours or ("08:00", "09:00")
    row = (source_id, provider, trends.type_id(metric), source or provider, unit or trends.METRICS[metric][1],
           f"{day}T{start}:00Z", f"{day}T{end}:00Z", day, value,
           "HKCategoryValueSleepAnalysisAsleepUnspecified" if hours else None)
    with write_txn(samples):
        samples.execute("INSERT INTO sample(source_id,provider,type,source_name,unit,start_utc,end_utc,tz_offset_min,"
                        "local_day,value,value_text,dedupe_key) VALUES (?,?,?,?,?,?,?,0,?,?,?,?)", (*row, repr(row)))


def series(ctx, metric, **args):
    return ops.trend_tool(ctx, {"op": "series", "metric": metric, "bucket": "day", **args})


def values(samples, metric):
    trends.recompute_rollups(samples)
    return {p["day"]: (p["value"], p["sources"]) for p in trends.trend(samples, metric, bucket="day")["points"]}


@pytest.mark.parametrize(("metric", "unit", "stored", "answer"), [
    ("active_energy", "Cal", 100, 100), ("weight", "st", 11.5, 73.0283715707),
    ("lean_mass", "st", 9, 57.15263862), ("body_fat", "%", 0.221, 22.1)])
def test_units_are_converted(samples, fake_ctx, metric, unit, stored, answer):
    add(samples, metric, "apple", stored, unit=unit)
    result = series(fake_ctx, metric)
    assert result["unit"] == trends.METRICS[metric][1]
    assert [p["value"] for p in result["points"]] == [pytest.approx(answer)]


def test_a_small_calorie_is_not_a_kilocalorie(samples):
    add(samples, "active_energy", "apple", 100, unit="cal")
    assert values(samples, "active_energy") == {}


@pytest.mark.parametrize("name", ["Phone", "hae"])  # two providers may give the device the same name
def test_apples_last_day_takes_the_largest_total(samples, name):
    for day in (BEFORE, LAST):
        add(samples, "steps", "apple", 800, day=day, source=name)
        add(samples, "steps", "hae", 9000, day=day)
        add(samples, "weight", "apple", 70, day=day)
        add(samples, "weight", "hae", 90, day=day)
    assert values(samples, "steps") == {BEFORE: (800, [name]), LAST: (9000, ["hae"])}
    assert values(samples, "weight") == {BEFORE: (70, ["apple"]), LAST: (70, ["apple"])}  # averages keep the ranking


def test_apples_last_day_keeps_apple_when_it_has_more(samples):
    add(samples, "steps", "apple", 9000)
    add(samples, "steps", "hae", 3000)
    assert values(samples, "steps") == {LAST: (9000, ["apple"])}


def test_apples_last_night_takes_the_longest(samples):
    for day in (BEFORE, LAST):
        add(samples, "sleep_hours", "apple", None, day=day, hours=("00:00", "03:00"))
        add(samples, "sleep_hours", "hae", None, day=day, hours=("00:00", "08:00"))
    assert values(samples, "sleep_hours") == {BEFORE: (3, ["apple"]), LAST: (8, ["hae"])}


def test_a_source_ranked_above_apple_keeps_apples_last_day(samples):
    add(samples, "sleep_hours", "oura", None, hours=("00:00", "06:30"))
    add(samples, "sleep_hours", "apple", None, hours=("00:00", "07:30"))
    for provider, steps in (("conduit", 6000), ("apple", 800), ("hae", 9500)):
        add(samples, "steps", provider, steps)
    assert values(samples, "sleep_hours") == {LAST: (6.5, ["oura"])}
    preference, _ = trends.parse_preference(["steps:conduit,apple,hae"])
    trends.recompute_rollups(samples, preference)
    assert trends.trend(samples, "steps", bucket="day")["points"][0]["value"] == 6000


def test_the_ranking_breaks_a_tie_on_apples_last_day(samples):
    for provider, name in (("apple", "Watch"), ("eva01", "Band")):
        add(samples, "steps", provider, 5000, source=name)
        add(samples, "sleep_hours", provider, None, source=name, hours=("00:00", "07:00"))
    assert values(samples, "steps") == {LAST: (5000, ["Watch"])}
    assert values(samples, "sleep_hours") == {LAST: (7, ["Watch"])}


@pytest.mark.parametrize("metric", ["steps", "sleep_hours"])
def test_only_a_newer_apple_export_changes_a_past_day(samples, metric):
    def put(provider, day, amount):
        night = {"hours": ("00:00", f"0{amount}:00")} if metric == "sleep_hours" else {}
        add(samples, metric, provider, None if night else amount, day=day, **night)

    put("apple", LAST, 3)
    put("hae", LAST, 8)
    first = values(samples, metric)[LAST]
    put("hae", AFTER, 7)
    put("oura", AFTER, 6)
    assert values(samples, metric)[LAST] == first == (8, ["hae"])
    put("apple", AFTER, 5)
    assert values(samples, metric)[LAST] == (3, ["apple"])


def test_the_first_open_rebuilds_older_rollups_once(samples, fake_ctx):
    add(samples, "body_fat", "apple", 0.221)
    trends.recompute_rollups(samples)
    old = trends._version().replace(trends.CALC_VERSION, "trend/3")
    with write_txn(samples):
        samples.execute("UPDATE daily_rollup SET value=0.221, calc_version=?", (old,))
        samples.execute("PRAGMA user_version = 3")
    assert series(fake_ctx, "body_fat")["points"][0]["value"] == pytest.approx(22.1)
    assert not trends.rollups_stale(samples)


# ---- what the answer says about itself: source_policy and notes

TODAY = date(2026, 3, 10)


def set_clock(monkeypatch, hour):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 3, 10, hour, tzinfo=tz)

    monkeypatch.setattr(ops, "datetime", Clock)


@pytest.fixture
def today(monkeypatch):
    class Day(date):
        @classmethod
        def today(cls):
            return TODAY

    set_clock(monkeypatch, 9)
    monkeypatch.setattr(ops, "date", Day)
    monkeypatch.setattr(trends, "date", Day)
    return TODAY


def sync_run(vault, status="succeeded", *, device="d1", counts=None, day="2026-03-09"):
    """A finished EVA01 sync, and its source id."""
    src = sources.virtual_source(vault, "eva01_sync", device, f"EVA01 ({device})" if device else "EVA01")
    run = sources.begin_run(vault, src, "eva01_sync", "1")
    sources.finish_import(vault, run.id, counts=counts or {}, status=status)
    with write_txn(vault):
        vault.execute("UPDATE import_run SET finished_at=? WHERE id=?", (day + "T10:00:00Z", run.id))
    return src.id


def rolled(samples):
    trends.recompute_rollups(samples)


@pytest.mark.parametrize(("metric", "words"), [
    ("weight", "average"), ("steps", "largest device total"), ("sleep_hours", "longest night")])
def test_source_policy_names_the_ranking(metric, words):
    policy = trends._metadata(metric, [])["source_policy"]
    assert policy.startswith("highest-ranked source with data each day") and words in policy
    assert ("Apple Health on the last day of its data" in policy) == (metric != "weight")


def test_a_finished_well_understood_answer_has_no_notes(samples, vault, fake_ctx, today):
    add(samples, "steps", "eva01", 5000, day=BEFORE, source_id=sync_run(vault))
    rolled(samples)
    assert "notes" not in series(fake_ctx, "steps")


def test_unknown_units_are_counted_and_named(samples, fake_ctx, today):
    for n in range(3):
        add(samples, "weight", "apple", 2000 + n, day=BEFORE, unit="oz")
    add(samples, "weight", "apple", 70, day=BEFORE, unit="stone-ish")
    rolled(samples)
    result = series(fake_ctx, "weight")
    assert result["points"] == []
    assert result["notes"] == ["3 weight readings left out: Caduceus cannot convert the unit oz.",
                               "1 weight reading left out: Caduceus cannot convert the unit stone-ish."]
    assert "notes" not in series(fake_ctx, "weight", start=LAST)  # nothing was left out of that window
    assert "3 weight" in ops.trend_tool(fake_ctx, {"op": "compare", "metric": "weight", "pivot": BEFORE})["notes"][0]


def test_sleep_needs_no_unit(samples, fake_ctx, today):
    add(samples, "sleep_hours", "hae", 1, day=BEFORE, unit="none", hours=("00:00", "07:00"))
    rolled(samples)
    result = series(fake_ctx, "sleep_hours")
    assert result["points"][0]["value"] == 7 and "notes" not in result


def test_today_is_named_as_unfinished(samples, fake_ctx, today):
    for day in ("2026-03-08", BEFORE, LAST):
        add(samples, "steps", "hae", 5000, day=day)
    rolled(samples)
    said = [f"{LAST} is not over: its values are unfinished and can still change."]
    assert series(fake_ctx, "steps")["notes"] == said
    assert ops.trend_tool(fake_ctx, {"op": "compare", "metric": "steps", "pivot": BEFORE})["notes"] == said
    checked = ops.trend_tool(fake_ctx, {"op": "check"})["notes"]
    assert checked[:-1] == said and checked[-1].startswith("The recent steps average counts today as a full day")
    assert "notes" not in series(fake_ctx, "steps", end=BEFORE)


def test_the_check_says_nothing_about_todays_steps_without_an_average(samples, fake_ctx, today):
    for day in ("2026-03-08", BEFORE):
        add(samples, "steps", "hae", 5000, day=day)
    rolled(samples)
    assert not any("steps average" in note for note in ops.trend_tool(fake_ctx, {"op": "check"}).get("notes", ()))


def test_days_after_today_are_named(samples, fake_ctx, today):
    add(samples, "weight", "apple", 75, day=AFTER)  # it may already be tomorrow where the user is
    add(samples, "weight", "apple", 75, day="2036-01-01")
    add(samples, "weight", "apple", 75, day="2036-01-02")
    add(samples, "sleep_hours", "hae", None, day=LAST, hours=("13:00", "14:00"))  # a nap: tomorrow's night
    rolled(samples)
    assert series(fake_ctx, "weight")["notes"] == [
        f"{AFTER} is not over: its values are unfinished and can still change.",
        "2 days are dated after today, from 2036-01-01: the date in the source is probably wrong."]
    assert series(fake_ctx, "sleep_hours")["notes"] == [
        f"{AFTER} is not over: its values are unfinished and can still change."]


@pytest.mark.parametrize(("status", "counts", "said"), [
    ("failed", {"since": "2026-03-07"}, "failed: days from 2026-03-07 may be missing or out of date."),
    ("interrupted", {}, "did not finish: days may be missing or out of date."),
    ("succeeded", {"since": "2026-03-07", "windows_empty": 1},
     "could not read everything: days from 2026-03-07 may be missing or out of date."),
    ("succeeded", {"since": "2026-03-07", "skip_reasons": {"metrics": {"date": 2}}},
     "could not read everything: days from 2026-03-07 may be missing or out of date."),
    ("succeeded", {"since": "2026-03-07", "skip_reasons": {"workouts": {"date": 2}}}, None)])
def test_the_last_sync_of_a_used_source(samples, vault, fake_ctx, today, status, counts, said):
    sync_run(vault)
    add(samples, "steps", "eva01", 5000, day="2026-03-01", source_id=sync_run(vault, status, counts=counts))
    rolled(samples)
    expected = [f"The last sync of EVA01 (d1) (2026-03-09) {said}"] if said else None
    assert series(fake_ctx, "steps").get("notes") == expected
    # An empty recent window is where a failed sync matters most; a window it did not cover is unaffected.
    assert series(fake_ctx, "steps", start="2026-03-05").get("notes") == expected
    if "since" in counts:
        assert "notes" not in series(fake_ctx, "steps", end="2026-03-06")
    sync_run(vault)
    assert "notes" not in series(fake_ctx, "steps")


def test_a_sync_that_failed_before_it_knew_its_device(samples, vault, fake_ctx, today):
    add(samples, "steps", "eva01", 5000, day=BEFORE, source_id=sync_run(vault))
    add(samples, "weight", "apple", 70, day=BEFORE, source_id=999)
    sync_run(vault, "failed", device="")
    rolled(samples)
    assert series(fake_ctx, "steps")["notes"] == [
        "The last sync of EVA01 (2026-03-09) failed: days may be missing or out of date."]
    assert "notes" not in series(fake_ctx, "weight")  # Apple Health alone answered


def test_an_oura_only_metric_names_a_failed_oura_sync(samples, vault, today):
    src = sources.virtual_source(vault, "oura_sync", "oura", "Oura Ring (Oura API)")
    run = sources.begin_run(vault, src, "oura_sync", "1")
    sources.finish_import(vault, run.id, counts={"windows_failed": 1}, status="failed")
    assert ops.answer_notes(vault, samples, {"sleep_efficiency": []}, None, None, TODAY) == []  # it never answered
    _document(samples, "daily_sleep", "a", BEFORE, contributors={"efficiency": 90})
    points = trends._points(samples, "sleep_efficiency")
    assert points
    notes = ops.answer_notes(vault, samples, {"sleep_efficiency": points}, None, None, TODAY)
    assert len(notes) == 1 and notes[0].startswith("The last sync of Oura Ring (Oura API)")


def test_the_brief_names_the_sources_it_used(samples, vault, tmp_path):
    add(samples, "steps", "oura", 5000, day=BEFORE, source="Oura")
    add(samples, "steps", "oura", 100, day=LAST, source="Oura")
    add(samples, "weight", "hae", 2000, day=BEFORE, unit="oz")
    rolled(samples)
    page = write_brief(vault, samples, tmp_path, policy=Policy(), today=TODAY).read_text(encoding="utf-8")
    assert "Source: Oura (highest-ranked source" in page and "Apple Health trends" not in page
    assert "Trends from Apple Health" not in page and "Source: Apple" not in page
    assert f"{LAST} is not over" in page and "1 weight reading left out" in page and "unit oz" in page


@pytest.mark.parametrize(("metric", "amount"), [("steps", {"value": 800}), ("sleep_hours", {"value": None, "hours": ("00:00", "03:00")})])
def test_apples_unfinished_last_day_is_named(samples, fake_ctx, today, metric, amount):
    for day in ("2026-03-08", BEFORE):
        add(samples, metric, "apple", day=day, **amount)
    rolled(samples)
    said = [f"Apple Health data for {metric} ends on {BEFORE}: the export may stop during that day."]
    assert series(fake_ctx, metric)["notes"] == said
    assert "notes" not in series(fake_ctx, metric, end="2026-03-08")
    add(samples, metric, "hae", day=BEFORE, **({"value": 9000} if metric == "steps" else {"value": None, "hours": ("00:00", "08:00")}))
    rolled(samples)
    assert "notes" not in series(fake_ctx, metric)  # another source answered that day


def test_a_future_apple_day_is_not_called_an_unfinished_export(samples, fake_ctx, today):
    add(samples, "steps", "apple", 5, day="2036-01-01")
    rolled(samples)
    assert series(fake_ctx, "steps")["notes"] == [
        "1 day is dated after today, from 2036-01-01: the date in the source is probably wrong."]


def test_an_average_does_not_name_apples_last_day(samples, fake_ctx, today):
    add(samples, "weight", "apple", 70, day=BEFORE)
    rolled(samples)
    assert "notes" not in series(fake_ctx, "weight")


def test_last_night_is_over_after_noon(samples, fake_ctx, today, monkeypatch):
    add(samples, "sleep_hours", "hae", None, day=LAST, hours=("00:00", "07:00"))
    add(samples, "steps", "hae", 5000, day=LAST)
    rolled(samples)
    assert "is not over" in series(fake_ctx, "sleep_hours")["notes"][0]
    set_clock(monkeypatch, 12)
    assert "notes" not in series(fake_ctx, "sleep_hours")
    assert "is not over" in series(fake_ctx, "steps")["notes"][0]


def test_a_failed_source_is_named_when_another_one_answers_instead(samples, vault, fake_ctx, today):
    failed = sync_run(vault, "failed", counts={"since": "2026-03-05"})
    add(samples, "steps", "eva01", 9000, day="2026-02-20", source_id=failed)
    add(samples, "steps", "oura", 3000, day=BEFORE, source_id=999)
    rolled(samples)
    for window in ({}, {"start": "2026-03-04"}):
        assert series(fake_ctx, "steps", **window)["notes"][0].startswith("The last sync of EVA01 (d1)")


def test_a_replaced_phone_is_not_named(samples, vault, fake_ctx, today):
    # The new phone has the old one's name, so only the days tell them apart.
    old = sync_run(vault, "failed", device="old", counts={"since": "2025-11-30"})
    add(samples, "steps", "eva01", 6000, day="2025-12-01", source_id=old)
    add(samples, "steps", "eva01", 6000, day=BEFORE, source_id=sync_run(vault, device="new"))
    rolled(samples)
    assert "notes" not in series(fake_ctx, "steps")
    assert "notes" not in series(fake_ctx, "steps", start="2026-03-01")


def test_a_name_shared_with_an_apple_import_blames_no_sync(samples, vault, fake_ctx, today):
    failed = sync_run(vault, "failed", counts={"since": "2026-03-01"})
    add(samples, "heart_rate", "apple", 60, day="2026-03-08", source="Band", source_id=999)
    add(samples, "heart_rate", "eva01", 61, day="2026-03-07", source="Band", source_id=failed)
    add(samples, "heart_rate", "apple", 60, day="2026-03-07", source="Band", source_id=999)
    rolled(samples)
    assert "notes" not in series(fake_ctx, "heart_rate")
    add(samples, "heart_rate", "eva01", 61, day=BEFORE, source="Band", source_id=failed)  # past Apple's last day
    rolled(samples)
    assert series(fake_ctx, "heart_rate")["notes"][0].startswith("The last sync of EVA01 (d1)")


@pytest.mark.parametrize(("kinds", "skipped", "parser", "said"), [
    (["workouts"], {}, "eva01_sync", None), (["sleep", "workouts"], {}, "eva01_sync", None),
    (["metrics"], {}, "eva01_sync", "failed"), (["workouts"], {"date": 1}, "eva01_sync", "could not read everything"),
    (["workouts"], {}, "hae_sync", "failed")])  # a Health Auto Export window does not say which kind it was
def test_a_sync_that_failed_on_other_kinds(samples, vault, fake_ctx, today, kinds, skipped, parser, said):
    counts = {"since": "2026-03-07", "windows_empty": 1, "unreadable_kinds": kinds, "skip_reasons": {"metrics": skipped}}
    source = sync_run(vault, "failed", counts=counts)
    with write_txn(vault):
        vault.execute("UPDATE import_run SET parser=?", (parser,))
    add(samples, "steps", "eva01", 5000, day=BEFORE, source_id=source)
    rolled(samples)
    notes = series(fake_ctx, "steps").get("notes")
    assert notes is None if said is None else said + ": days from 2026-03-07" in notes[0]


def test_the_guide_lets_a_task_stay_silent():
    guide = Path(__file__).resolve().parents[1] / "skills/caduceus-guide/SKILL.md"
    assert "unless the task says to stay silent" in guide.read_text(encoding="utf-8")
