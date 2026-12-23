"""After a newer Apple Health export, each day answers with what the newest export that has data for it says."""
import threading
from datetime import datetime, timedelta

import pytest

from caduceus import ops
from caduceus.core import sources
from caduceus.health import apple, signals, trends

TYPES = {"weight": ("BodyMass", "kg"), "steps": ("StepCount", "count"), "active_energy": ("ActiveEnergyBurned", "kcal"),
         "resting_heart_rate": ("RestingHeartRate", "count/min"), "systolic": ("BloodPressureSystolic", "mmHg")}
D1, D2, D3 = "2026-03-01", "2026-03-02", "2026-03-03"
JUNE, JULY, AUGUST = "2026-06-01 09:00:00 +0000", "2026-07-01 09:00:00 +0000", "2026-08-01 09:00:00 +0000"


def rec(metric, day, value, *, unit=None, at="08:00", source="Watch", zone="+0000"):
    kind, usual = TYPES[metric]
    stamp = f"{day} {at}:00 {zone}"
    return (f'<Record type="HKQuantityTypeIdentifier{kind}" sourceName="{source}" unit="{unit or usual}" value="{value}" '
            f'startDate="{stamp}" endDate="{stamp}"/>')


def asleep(start, end, stage="AsleepCore", source="Watch"):
    return (f'<Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="{source}" '
            f'value="HKCategoryValueSleepAnalysis{stage}" startDate="{start}:00 +0000" endDate="{end}:00 +0000"/>')


@pytest.fixture
def load(samples, vault, tmp_path):
    """Import one export: its date (None writes none) and its records. ``cut`` leaves out the end of the file."""
    def run(exported, *records, cut=False, **options):
        date = f'<ExportDate value="{exported}"/>' if exported else ""
        path = tmp_path / f"export{len(list(tmp_path.glob('export*')))}.xml"
        path.write_text(f"<HealthData>{date}\n" + "\n".join(records) + ("" if cut else "\n</HealthData>"), encoding="utf-8")
        return apple.import_apple_health(samples, vault, sources.store_source(vault, path, "apple_health")[0], **options)
    return run


@pytest.fixture
def days(samples):
    def read(metric):
        trends.recompute_rollups(samples)  # as the next sync would
        return {p["day"]: round(p["value"], 3) for p in trends.trend(samples, metric, bucket="day")["points"]}
    return read


def test_corrected_reading_replaces_the_old_one(load, days, samples):
    load(JUNE, rec("weight", D1, 7.4), rec("weight", D2, 70))
    load(JULY, rec("weight", D1, 74), rec("weight", D2, 70))
    assert days("weight") == {D1: 74, D2: 70}
    assert samples.execute("SELECT count(*) FROM sample").fetchone()[0] == 3  # the old reading is still stored


def test_deleted_reading_no_longer_counts(load, days):
    load(JUNE, rec("weight", D1, 7.4), rec("weight", D1, 74, at="09:00"))
    load(JULY, rec("weight", D1, 74, at="09:00"))
    assert days("weight") == {D1: 74}


def test_unit_switch_does_not_double_the_day(load, days):
    load(JUNE, rec("active_energy", D1, 100), rec("active_energy", D1, 50, at="10:00"))
    load(JULY, rec("active_energy", D1, 418.4, unit="kJ"), rec("active_energy", D1, 209.2, unit="kJ", at="10:00"))
    assert days("active_energy") == {D1: 150}


def test_a_day_only_the_old_export_has_stays(load, days):
    load(JUNE, rec("steps", D1, 100), rec("steps", D2, 200), rec("weight", D2, 70))
    load(JULY, rec("steps", D2, 250), rec("steps", D3, 300))
    assert days("steps") == {D1: 100, D2: 250, D3: 300}
    assert days("weight") == {D2: 70}  # each type for itself


@pytest.mark.parametrize("dated", [True, False])  # without an export date, the latest reading tells
def test_older_export_imported_later_changes_nothing(load, days, dated):
    new = [rec("steps", D1, 111), rec("steps", D2, 222), rec("weight", D3, 70)]
    old = [rec("steps", D1, 999), rec("steps", D2, 222), rec("weight", "2026-02-01", 71)]
    load(JULY if dated else None, *new)
    load(JUNE if dated else None, *old)
    assert days("steps") == {D1: 111, D2: 222}
    assert days("weight") == {"2026-02-01": 71, D3: 70}  # a day only the older one has is added


def test_a_reading_dated_in_the_future_does_not_make_an_undated_export_newest(load, days):
    load(None, rec("steps", D1, 999), rec("steps", "2099-01-01", 1))
    load(None, rec("steps", D1, 111), rec("steps", D2, 222))
    assert days("steps")[D1] == 111


@pytest.mark.parametrize("dates", [(JULY, JULY), ("2099-01-01 09:00:00 +0000", "2098-01-01 09:00:00 +0000")])
def test_equal_and_future_export_dates_leave_it_to_the_import_order(load, days, dates):
    both = rec("steps", D2, 222)
    load(dates[0], rec("steps", D1, 999), both)
    load(dates[1], rec("steps", D1, 111), both)
    assert days("steps") == {D1: 111, D2: 222}


def test_same_export_twice(load, days):
    records = [rec("steps", D1, 100), rec("weight", D1, 70)]
    load(JUNE, *records)
    load(JUNE, *records, "<!-- zipped again -->")
    assert load(JUNE, *records).status == "skipped"
    assert days("steps") == {D1: 100} and days("weight") == {D1: 70}


@pytest.mark.parametrize("order", [(0, 1, 2), (2, 1, 0), (1, 2, 0), (0, 2, 1)])
def test_three_exports_in_any_order(load, days, order):
    back = rec("weight", D1, 74)  # seen by the first and the third export, not by the second
    exports = [(JUNE, back, rec("steps", D1, 10)), (JULY, rec("weight", D1, 7.4), rec("steps", D2, 20)),
               (AUGUST, back, rec("weight", D2, 73))]
    for number in order:
        load(*exports[number])
    assert days("weight") == {D1: 74, D2: 73}
    assert days("steps") == {D1: 10, D2: 20}


@pytest.mark.parametrize("home_first", [True, False])
def test_an_export_made_in_another_zone_moves_its_readings_together(load, days, home_first):
    home = JUNE, rec("steps", D1, 100, at="23:00"), rec("steps", D2, 200, at="12:00")
    away = JULY, rec("steps", D2, 100, at="08:00", zone="+0900"), rec("steps", D2, 200, at="21:00", zone="+0900")
    for export in (home, away) if home_first else (away, home):
        load(*export)
    assert days("steps") == {D2: 300}


def test_nights_follow_the_newest_export(load, days):
    load(JUNE, asleep(f"{D1} 22:00", f"{D1} 23:30"), asleep(f"{D1} 23:30", f"{D2} 06:00"),
         asleep(f"{D2} 22:00", f"{D3} 05:00", source="Old Watch"), asleep("2026-03-03 23:00", "2026-03-04 05:00"))
    load(JULY, asleep(f"{D1} 23:30", f"{D2} 06:30"), asleep(f"{D2} 22:00", f"{D3} 06:00", "InBed"))
    assert days("sleep_hours") == {D2: 7, "2026-03-04": 6}  # the second night holds no sleep any more


def test_the_last_day_rule_uses_the_readings_that_count(load, days, samples):
    load(JUNE, rec("steps", D1, 100), rec("steps", D2, 9000))
    load(JULY, rec("steps", D1, 100), rec("steps", D2, 200))
    for day in (D1, D2):
        samples.execute("INSERT INTO sample(source_id,provider,type,source_name,unit,start_utc,end_utc,tz_offset_min,local_day,"
                        "value,dedupe_key) VALUES (99,'hae','HKQuantityTypeIdentifierStepCount','App','count',?,?,0,?,500,?)",
                        (day, day, day, "hae" + day))
    assert days("steps") == {D1: 100, D2: 500}


def _stop_after_the_first_batch(monkeypatch, how):
    monkeypatch.setattr(apple, "BATCH", 2)
    if how == "crash":
        monkeypatch.setattr(sources, "update_progress", lambda *a: (_ for _ in ()).throw(RuntimeError("synthetic crash")))
        return {}
    cancel = threading.Event()
    real = sources.update_progress
    monkeypatch.setattr(sources, "update_progress", lambda *a: (real(*a), cancel.set()))
    return {"cancel": cancel}


@pytest.mark.parametrize("how", ["cancel", "crash", "cut"])
def test_half_a_newer_export_changes_no_day_the_old_one_has(load, days, monkeypatch, how):
    old = [rec("steps", D1, 100), rec("steps", D1, 50, at="09:00"), rec("steps", D2, 200)]
    new = [rec("steps", D1, 100), rec("steps", D1, 70, at="09:00"), *(rec("steps", D2, 1, at=f"10:{n:02}") for n in range(60))]
    padding = [rec("weight", D3, 70, at=f"{n // 60 % 24:02}:{n % 60:02}") for n in range(1000)]
    load(JUNE, *old)
    with monkeypatch.context() as patch:
        options = {} if how == "cut" else _stop_after_the_first_batch(patch, how)
        assert load(JULY, *new, *padding, cut=how == "cut", **options).status == ("cancelled" if how == "cancel" else "failed")
    assert days("steps") == {D1: 150, D2: 200}
    assert load(JULY, *new, *padding).status == "succeeded"  # the rest arrives
    assert days("steps") == {D1: 170, D2: 60}


def test_while_a_newer_export_is_read_every_answer_is_the_old_one(load, days, samples, monkeypatch):
    load(JUNE, rec("steps", D1, 100), rec("steps", D1, 50, at="09:00"))
    seen, real = [], sources.update_progress
    monkeypatch.setattr(apple, "BATCH", 1)
    monkeypatch.setattr(sources, "update_progress", lambda *a: (real(*a), seen.append(days("steps")[D1])))
    load(JULY, rec("steps", D1, 100), rec("steps", D1, 70, at="09:00"), rec("steps", D1, 5, at="10:00"))
    assert seen == [150, 150, 150] and days("steps") == {D1: 175}


def test_an_older_export_read_after_half_a_newer_one(load, days, monkeypatch):
    new = JULY, rec("steps", D1, 100), rec("steps", D1, 70, at="09:00"), rec("steps", D2, 5)
    with monkeypatch.context() as patch:
        assert load(*new, **_stop_after_the_first_batch(patch, "crash")).status == "failed"
    load(JUNE, rec("steps", D1, 100), rec("steps", D1, 50, at="09:00"))
    assert days("steps") == {D1: 150}
    load(*new)
    assert days("steps") == {D1: 170, D2: 5}


@pytest.mark.parametrize("mixed", [False, True])
def test_a_vault_from_before_this_change(load, days, samples, mixed):
    """Its rows don't say which export saw them last: they count together until a newer export has the day."""
    load(JUNE, rec("steps", D1, 100), rec("steps", D2, 200))
    if mixed:
        load(JULY, rec("steps", D1, 100), rec("steps", D1, 11, at="09:00"))
        samples.execute("UPDATE sample SET source_id=1 WHERE value=100")
    samples.execute("DELETE FROM oura_ext_state WHERE key GLOB 'apple_export:*'")
    before = {D1: 111 if mixed else 100, D2: 200}
    assert days("steps") == before
    load("2026-01-01 09:00:00 +0000", rec("steps", D1, 999))  # older than all of them
    assert days("steps") == before
    load(AUGUST, rec("steps", D1, 120))
    assert days("steps") == {D1: 120, D2: 200}


def test_recovery_scores_and_notes_use_the_readings_that_count(load, samples, fake_ctx):
    load(JUNE, rec("resting_heart_rate", D1, 90), rec("systolic", D1, 16, unit="kPa"))
    load(JULY, rec("resting_heart_rate", D1, 60), rec("systolic", D1, 120))
    end = datetime.fromisoformat(D1).date() + timedelta(days=1)
    series = signals._apple_series(samples, end, trends.DEFAULT_PREFERENCE)["resting_heart_rate"]
    assert list(series.values()) == [60]
    answer = ops.trend_tool(fake_ctx, {"op": "series", "metric": "systolic", "bucket": "day"})
    assert [p["value"] for p in answer["points"]] == [120]
    assert not any("left out" in note for note in answer.get("notes", ()))


def test_a_newer_reading_in_an_unknown_unit_is_left_out_not_replaced_by_the_old_one(load, days, fake_ctx):
    load(JUNE, rec("systolic", D1, 120))
    load(JULY, rec("systolic", D1, 16, unit="kPa"), rec("systolic", D2, 118))
    assert days("systolic") == {D2: 118}
    notes = ops.trend_tool(fake_ctx, {"op": "series", "metric": "systolic", "bucket": "day"})["notes"]
    assert any(note.startswith("1 systolic reading left out") for note in notes)


def test_half_a_newer_export_on_a_vault_from_before_this_change(load, days, samples, monkeypatch):
    load(JUNE, rec("steps", D1, 100), rec("steps", D1, 50, at="09:00"))
    samples.execute("DELETE FROM oura_ext_state WHERE key GLOB 'apple_export:*'")
    new = JULY, rec("steps", D1, 100), rec("steps", D1, 70, at="09:00"), rec("steps", D1, 5, at="10:00")
    with monkeypatch.context() as patch:
        assert load(*new, **_stop_after_the_first_batch(patch, "crash")).status == "failed"
    assert days("steps") == {D1: 150}
    load(*new)
    assert days("steps") == {D1: 175}
