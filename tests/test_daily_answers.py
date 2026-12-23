"""Daily answers say the right number in the right unit, and say when a day or a source is incomplete."""
from datetime import date

import pytest

from caduceus import ops
from caduceus.core.db import write_txn
from caduceus.health import trends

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
