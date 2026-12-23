"""Days that arrive late, were unreadable, or are sent again in part end up right, or the person is told."""
import json
import zipfile
from datetime import date, timedelta

import pytest

from caduceus.core import sources
from caduceus.core.db import write_txn
from caduceus.health import conduit, eva01, hae, phoneapp, trends

TODAY = date(2026, 3, 10)
D = "2026-03-09"
STEPS, WEIGHT, SLEEP = (trends.type_id(name) for name in ("steps", "weight", "sleep_hours"))


def _day(back):
    return str(TODAY - timedelta(days=back))


def _series(samples, metric):
    return {p["day"]: p["value"] for p in trends.trend(samples, metric, bucket="day")["points"]}


def _seed(samples, provider, kind, day, name, *, source_id=99, at="06:00:00"):
    """One stored row that the import or sync under test must leave alone."""
    with write_txn(samples):
        samples.execute(
            "INSERT INTO sample(source_id,type,source_name,unit,start_utc,end_utc,tz_offset_min,local_day,value,"
            "dedupe_key,provider) VALUES (?,?,?,'canary',?,?,0,?,1,?,?)",
            (source_id, kind, name, f"{day}T{at}Z", f"{day}T{at}Z", day, f"canary {provider} {kind} {day} {name} {at}",
             provider))


def _stored(samples):
    return {row["dedupe_key"]: dict(row) for row in samples.execute("SELECT * FROM sample")}


def _gone(before, samples):
    """What was removed since *before*, as (provider, type, day, value)."""
    after = _stored(samples)
    return sorted((row["provider"], row["type"], row["local_day"], row["value"])
                  for key, row in before.items() if key not in after)


# ---------------------------------------------------------------- Conduit and phone apps

PHONE = {"id": "phone-1", "name": "Synthetic phone", "time_zone": "UTC", "metrics": {"steps": 1, "body_mass": 1}}
RING = {"id": "ring-1", "name": "Synthetic ring", "time_zone": "UTC"}


def _conduit(samples, vault, days, *, today=TODAY, backfill=365, asked=None, **reply):
    def call(args):
        if args["action"] == "overview":
            return {"ok": True, "devices": [PHONE]}
        if asked is not None:
            asked.append(args["from"])
        kind = {"daily": "days", "sleep": "nights", "workouts": "workouts"}[args["action"]]
        return {"ok": True, **reply, kind: [entry for entry in days if args["from"] <= entry["date"] <= args["to"]]
                if kind == "days" else []}
    return conduit.sync_conduit(call, samples, vault, backfill_days=backfill, today=today)


def test_conduit_reads_days_that_reached_the_phone_late(samples, vault):
    assert _conduit(samples, vault, [{"date": _day(30), "steps": 10}]).status == "succeeded"
    late, asked = [{"date": _day(back), "steps": 100 + back} for back in (30, 20, 5, 0)], []
    result = _conduit(samples, vault, late, today=TODAY + timedelta(days=1), asked=asked)
    assert result.status == "succeeded" and min(asked) == result.counts["since"] == _day(62)
    assert _series(samples, "steps") == {_day(back): 100 + back for back in (30, 20, 5, 0)}
    assert sources.run_info(vault, result.run_id)["counts"]["since"] == _day(62)


@pytest.mark.parametrize("backfill, overlap", [(1, 2), (7, 7), (365, 62)])
def test_conduit_reread_is_no_longer_than_the_backfill(samples, vault, backfill, overlap):
    days = [{"date": _day(0), "steps": 10}]
    assert _conduit(samples, vault, days, backfill=backfill).status == "succeeded"
    assert _conduit(samples, vault, days, backfill=backfill).counts["since"] == _day(overlap)


def test_empty_first_conduit_sync_fails_and_its_days_are_read_next_time(samples, vault):
    first = _conduit(samples, vault, [], backfill=90)
    assert first.status == "failed"
    assert first.warnings == ["Conduit has no health data for these days yet. The next sync reads them again."]
    second = _conduit(samples, vault, [{"date": _day(80), "steps": 7}], backfill=90, today=TODAY + timedelta(days=5))
    assert second.status == "succeeded" and _series(samples, "steps") == {_day(80): 7}
    assert _conduit(samples, vault, [], backfill=90, today=TODAY + timedelta(days=6)).status == "succeeded"


def test_conduit_metric_gone_from_a_returned_day_removes_only_that_value(samples, vault):
    full = [{"date": _day(back), "steps": 5000, "body_mass": 95.0} for back in (0, 1, 2, 3)]
    assert _conduit(samples, vault, full).status == "succeeded"
    for provider in ("apple", "hae", "eva01", "phone", "oura", "conduit"):  # the last one stands for another device
        _seed(samples, provider, WEIGHT, _day(0), "Someone else")
    before = _stored(samples)
    result = _conduit(samples, vault, [
        {"date": _day(0), "steps": 5000},                           # weight deleted on the phone
        {"date": _day(1), "steps": 5000, "body_mass": "unreadable"},  # sent, but not a number
        {"date": _day(2), "steps": 5000, "body_mass": {"min": 90}},   # sent without its average
    ])                                                              # and day 3 is not returned at all
    assert result.status == "succeeded" and result.counts["samples_deleted"] == 1
    assert _gone(before, samples) == [("conduit", WEIGHT, _day(0), 95.0)]


def test_conduit_day_outside_the_request_or_sent_twice_removes_nothing(samples, vault):
    days = [{"date": _day(back), "steps": 5000, "body_mass": 95.0} for back in (0, 200)]
    assert _conduit(samples, vault, days).status == "succeeded"

    def call(args):
        if args["action"] == "overview":
            return {"ok": True, "devices": [PHONE]}
        kind = {"daily": "days", "sleep": "nights", "workouts": "workouts"}[args["action"]]
        return {"ok": True, kind: [{"date": _day(200), "steps": None}, {"date": _day(0), "steps": 1, "body_mass": 95.0},
                                   {"date": _day(0), "steps": 1}] if kind == "days" else []}
    result = conduit.sync_conduit(call, samples, vault, backfill_days=365, today=TODAY)
    assert result.status == "succeeded" and result.counts["samples_deleted"] == 0
    assert _series(samples, "weight") == {_day(200): 95.0, _day(0): 95.0}


@pytest.mark.parametrize("spec", [phoneapp.phone_spec("ring", "ring_health", "Ring"), eva01._spec()],
                         ids=["phone", "eva01"])
def test_empty_first_phone_app_sync_fails_and_its_days_are_read_next_time(samples, vault, monkeypatch, spec):
    today = [TODAY]

    class Clock(phoneapp.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.combine(today[0], phoneapp.time(12), tz)
    monkeypatch.setattr(phoneapp, "datetime", Clock)

    def sync(days):
        def call(args):
            if args["kind"] == "overview":
                return {"ok": True, "contract": phoneapp.CONTRACT, "devices": [RING]}
            field = spec.reply_keys[args["kind"]]
            return {"ok": True, "truncated": False, field: [
                e for e in days if args["start_date"] <= e["date"] < args["end_date"]] if field == "days" else []}
        return phoneapp.sync(spec, call, samples, vault, backfill_days=90, today=today[0])

    first = sync([])
    assert first.status == "failed"
    assert first.warnings == [f"{spec.name} has no health data for these days yet. The next sync reads them again."]
    today[0] += timedelta(days=5)
    assert sync([{"date": _day(80), "metrics": {"steps": 7}}]).status == "succeeded"
    assert _series(samples, "steps") == {_day(80): 7}


# ---------------------------------------------------------------- Health Auto Export files

def _entry(at, qty, day=D, source="Watch"):
    return {"date": f"{day} {at}:00 +0100", "qty": qty, "source": source}


def _night(end, hours, day=D, source="Watch"):
    return {"date": f"{day} 00:00:00 +0100", "sleepEnd": f"{day} {end}:00 +0100", "totalSleep": hours, "source": source}


def _file(*entries, name="step_count", units="count"):
    return {"data": {"metrics": [{"name": name, "units": units, "data": list(entries)}]}}


def _import(samples, vault, tmp_path, *members, status="succeeded"):
    """Import one JSON file, or a zip when several members are given."""
    path = tmp_path / f"export-{len(list(tmp_path.iterdir()))}"
    if len(members) == 1:
        path.write_text(json.dumps(members[0]))
    else:
        with zipfile.ZipFile(path, "w") as archive:
            for number, member in enumerate(members):
                archive.writestr(f"{number}.json", json.dumps(member))
    result = hae.import_hae(samples, vault, sources.store_source(vault, path, "hae")[0])
    assert result.status == status, result
    return result


@pytest.mark.parametrize("end, hours", [("07:00", 8), ("13:00", 8), ("14:25", 1.4), ("10:00", 23)])
def test_night_summary_is_kept_whole_on_the_day_it_ends(samples, vault, tmp_path, end, hours):
    _import(samples, vault, tmp_path, _file(_night(end, hours), name="sleep_analysis"))
    assert _series(samples, "sleep_hours") == {D: pytest.approx(min(hours, 20))}  # the documented 20 h clip


def test_sleep_stages_keep_the_noon_rule(samples, vault, tmp_path):
    _import(samples, vault, tmp_path, _file(
        {"date": f"{D} 05:00:00 +0100", "start": f"{D} 05:00:00 +0100", "end": f"{D} 13:00:00 +0100", "value": "Core",
         "source": "Watch"}, name="sleep_analysis"))
    assert _series(samples, "sleep_hours") == {D: 7, _day(0): 1}


KEPT = ("StepCount: kept the stored data for 1 day(s), {0} to {0}, because it goes later or adds up to more than this "
        "file. If this file is the newer one, export up to today and import that.")
FULL_DAY = [_entry(f"{hour:02}:00", 100) for hour in range(8, 21)]  # 1300 steps, hour by hour until 20:00


def test_pieces_of_a_day_add_up_in_any_order(samples, vault, tmp_path):
    pieces = [_file(_entry("08:00", 3000)), _file(_entry("18:00", 6000)), _file(_entry("12:00", 500))]
    for piece, total in zip(pieces, (3000, 9000, 9500)):
        result = _import(samples, vault, tmp_path, piece)
        assert result.counts["samples_replaced"] == 0 and result.warnings == []
        assert _series(samples, "steps") == {D: total}


def test_a_file_replaces_only_its_own_span_of_its_edge_days(samples, vault, tmp_path):
    stored = [_entry(at, 100, day) for day in (_day(3), _day(2), D) for at in ("08:00", "12:30", "18:00")]
    _import(samples, vault, tmp_path, _file(*stored))
    for provider in ("apple", "conduit", "eva01", "phone", "oura"):
        _seed(samples, provider, STEPS, _day(2), "Watch", at="12:00:00")
    _seed(samples, "hae", WEIGHT, _day(2), "Watch", at="12:00:00")
    _seed(samples, "hae", STEPS, _day(4), "Watch")
    before = _stored(samples)
    # From 12:00 on the first day until 19:00 on the last; the day in between is replaced whole.
    result = _import(samples, vault, tmp_path, _file(
        _entry("12:00", 1, _day(3)), _entry("12:00", 2, _day(2)), _entry("19:00", 3, D)))
    assert _gone(before, samples) == sorted(
        ("hae", STEPS, day, 100.0) for day, count in ((_day(3), 2), (_day(2), 3), (D, 3)) for _ in range(count))
    assert result.counts["samples_replaced"] == 8 and result.warnings == []


def _two(weights, pulse):
    data = _file(*weights, name="weight_body_mass", units="kg")
    data["data"]["metrics"] += _file(*pulse, name="heart_rate", units="bpm")["data"]["metrics"]
    return data


def test_a_reading_deleted_on_the_phone_goes_when_the_file_covers_its_time(samples, vault, tmp_path):
    _import(samples, vault, tmp_path, _two([_entry("07:10", 7.5), _entry("21:30", 7.6)], [_entry("03:30", 50)]))
    before = _stored(samples)
    # The first typo falls inside the new file, whose pulse starts at 03:30; the second is later than all of it.
    result = _import(samples, vault, tmp_path, _two([_entry("14:57", 78)], [_entry("03:30", 50), _entry("20:00", 60)]))
    assert _gone(before, samples) == [] and len(result.warnings) == 1  # stored weight goes later: told, not replaced
    result = _import(samples, vault, tmp_path, _two([_entry("14:57", 78)], [_entry("03:30", 50), _entry("22:00", 60)]))
    assert _gone(before, samples) == [("hae", WEIGHT, D, 7.5), ("hae", WEIGHT, D, 7.6)] and result.warnings == []
    assert _series(samples, "weight") == {D: 78}


def test_the_same_piece_again_changes_nothing(samples, vault, tmp_path):
    _import(samples, vault, tmp_path, _file(_entry("08:00", 3000)))
    evening = _file(_entry("18:00", 6000), _entry("19:00", 10))
    _import(samples, vault, tmp_path, evening)
    before = _stored(samples)
    evening["synthetic"] = "the same entries in another file"
    _import(samples, vault, tmp_path, evening)
    assert _series(samples, "steps") == {D: 9010} and _stored(samples).keys() == before.keys()


@pytest.mark.parametrize("newer, older", [
    pytest.param([_entry("00:00", 9000)], [_entry("00:00", 3000)], id="day-totals"),
    pytest.param(FULL_DAY, FULL_DAY[:4] + [_entry("12:00", 40)], id="hours"),
    pytest.param(FULL_DAY, FULL_DAY[:-1] + [_entry("20:00", 40)], id="same-last-hour"),
    pytest.param(FULL_DAY, [_entry("08:30", 50), _entry("09:10", 70)], id="readings-inside-stored-hours"),
    pytest.param(FULL_DAY, [_entry("00:00", 700)], id="older-day-total-after-hours"),
    pytest.param([_entry("00:00", 9000)], [_entry("08:00", 700), _entry("09:00", 700)], id="hours-after-day-total"),
])
def test_older_file_never_replaces_the_newer_last_day(samples, vault, tmp_path, newer, older):
    complete = [_entry("00:00" if len(newer) == 1 else "12:00", 500, _day(2))]
    _import(samples, vault, tmp_path, _file(*complete, *newer))
    before = _stored(samples)
    expected = _series(samples, "steps")
    result = _import(samples, vault, tmp_path, _file(*complete, *older))
    assert _series(samples, "steps") == expected
    assert _gone(before, samples) == []
    assert result.warnings == [KEPT.format(D)]


PULSE = {"name": "heart_rate", "units": "bpm", "data": [_entry("09:00", 60, "2026-03-10")]}


@pytest.mark.parametrize("first,second,steps", [
    pytest.param(FULL_DAY, FULL_DAY[:4] + [_entry("12:00", 40)], 1300, id="goes-later-first"),
    pytest.param(FULL_DAY[:4] + [_entry("12:00", 40)], FULL_DAY, 1300, id="goes-later-second"),
    pytest.param([_entry("00:00", 3000)], [_entry("00:00", 9000)], 9000, id="tie-corrected-up"),
    pytest.param([_entry("00:00", 9000)], [_entry("00:00", 3000)], 3000, id="tie-corrected-down"),
])
def test_in_one_zip_the_readings_that_go_later_win_and_then_the_later_file(samples, vault, tmp_path, first, second, steps):
    first = _file(*first)
    first["data"]["metrics"].append(PULSE)  # another type that goes on for a day says nothing about these steps
    _import(samples, vault, tmp_path, first, _file(*second))
    assert _series(samples, "steps") == {D: steps}


def test_in_one_zip_each_entry_comes_from_the_latest_file_that_has_it(samples, vault, tmp_path):
    pieces = [_file(_entry("09:00", 40)), _file(_entry("20:00", 500)), _file(_entry("09:00", 400), _entry("10:00", 1))]
    _import(samples, vault, tmp_path, *pieces)
    assert _series(samples, "steps") == {D: 901}


def test_older_daily_average_does_not_replace_a_day_the_newer_file_went_past(samples, vault, tmp_path):
    def weights(*entries):
        return _file(*entries, name="weight_body_mass", units="kg")
    _import(samples, vault, tmp_path, weights(_entry("00:00", 80, _day(2)), _entry("00:00", 79), _entry("00:00", 78, _day(0))))
    result = _import(samples, vault, tmp_path, weights(_entry("00:00", 82, _day(2)), _entry("00:00", 85)))
    assert _series(samples, "weight") == {_day(2): 82, D: 79, _day(0): 78} and len(result.warnings) == 1
    # A later file with the same days corrects them.
    _import(samples, vault, tmp_path, weights(_entry("00:00", 77), _entry("00:00", 76, _day(0))))
    assert _series(samples, "weight") == {_day(2): 82, D: 77, _day(0): 76}


def test_older_units_compare_as_the_same_total(samples, vault, tmp_path):
    def energy(qty, units):
        return _file(_entry("00:00", qty), name="active_energy", units=units)
    _import(samples, vault, tmp_path, energy(900, "kcal"))
    assert len(_import(samples, vault, tmp_path, energy(418.4, "kJ")).warnings) == 1
    assert _series(samples, "active_energy") == {D: 900}
    _import(samples, vault, tmp_path, energy(4184, "kJ"))
    assert _series(samples, "active_energy") == {D: 1000}


def test_older_summary_of_a_night_still_going_on_is_left_out(samples, vault, tmp_path):
    def nights(*entries):
        return _file(*entries, name="sleep_analysis")
    _import(samples, vault, tmp_path, nights(_night("07:00", 7.5, _day(2)), _night("07:00", 8)))
    before = _stored(samples)
    result = _import(samples, vault, tmp_path, nights(_night("07:00", 7.5, _day(2)), _night("03:00", 4)))
    assert _series(samples, "sleep_hours") == {_day(2): 7.5, D: 8} and before.keys() == _stored(samples).keys()
    assert len(result.warnings) == 1 and result.warnings[0].startswith("SleepAnalysis: kept the stored data")
    # A correction that ends at the same time still replaces the night.
    _import(samples, vault, tmp_path, nights(_night("07:00", 6)))
    assert _series(samples, "sleep_hours") == {_day(2): 7.5, D: 6}


def test_zip_of_single_days_keeps_the_evening_half_of_a_longer_stored_night(samples, vault, tmp_path):
    def stage(day, start, end):
        return {"date": f"{day} {start}:00 +0100", "start": f"{day} {start}:00 +0100", "end": f"{day} {end}:00 +0100",
                "value": "Core", "source": "Watch"}

    def stages(*entries):
        return _file(*entries, name="sleep_analysis")
    days = [_day(back) for back in (4, 3, 2, 1)]
    _import(samples, vault, tmp_path, stages(*(stage(day, *part) for day in days
                                               for part in (("00:00", "08:00"), ("22:00", "23:59")))))
    # Corrected: up an hour earlier. Each member holds one day, so its morning and that evening.
    _import(samples, vault, tmp_path, *(stages(stage(day, "00:00", "07:00"), stage(day, "22:00", "23:59"))
                                        for day in days))
    assert [_series(samples, "sleep_hours")[day] for day in days[1:3]] == [pytest.approx(7 + 119 / 60)] * 2


def test_a_sync_still_replaces_whole_days(samples):
    """The part-day rules are for files; a sync's reply always holds whole days."""
    def ingest(*entries):
        counts = hae._counts()
        hae.ingest_payload(samples, _file(*entries)["data"], 1, run_state={}, counts=counts, warnings=[])
        return counts["samples_replaced"]
    ingest(*FULL_DAY)
    assert ingest(_entry("00:00", 700)) == len(FULL_DAY)
    assert [row["value"] for row in _stored(samples).values()] == [700]


# ---------------------------------------------------------------- Health Auto Export syncs

STEP_DAYS = {_day(back): 5000 + back for back in range(40)}


def _hae_sync(samples, vault, *, today=TODAY, backfill=30, unreadable=lambda kind, start: False, steps=STEP_DAYS,
              night=None, asked=None, sleep=(), most=None):
    def call(tool, args):
        kind = "workouts" if tool == "get_workouts" else "sleep" if args["metrics"] == "sleep_analysis" else "quantity"
        if asked is not None:
            asked.append((kind, args["start"]))
        if unreadable(kind, args["start"]):
            return {"ok": True, "result": "timed out"}
        days = [day for day in steps if args["start"] <= day < args["end"]]
        metrics = []
        if kind == "quantity":
            metrics = _file(*({"start": f"{d} 12:00:00 AM +0100", "end": f"{d} 11:59:59 PM +0100", "qty": steps[d]}
                              for d in days))["data"]["metrics"]
        elif kind == "sleep" and sleep:
            if most and (date.fromisoformat(args["end"]) - date.fromisoformat(args["start"])).days > most:
                return {"ok": True, "truncated": True, "result": "{"}
            metrics = _file(*(entry for entry in sleep if args["start"] <= (entry.get("start") or entry["date"])[:10] < args["end"]),
                            name="sleep_analysis")["data"]["metrics"]
        elif kind == "sleep" and night:
            metrics = _file(*(_night("07:00", night, d) for d in days), name="sleep_analysis")["data"]["metrics"]
        return {"ok": True, "result": {"data": {"metrics": metrics}}}
    return hae.sync_hae(call, samples, vault, server="synthetic", backfill_days=backfill, today=today)


def test_unreadable_window_of_a_first_sync_is_asked_again(samples, vault):
    first = _hae_sync(samples, vault, unreadable=lambda kind, start: kind == "quantity" and start == _day(29))
    assert first.status == "succeeded" and first.counts["gaps"] == [["quantity", _day(29), _day(16), 0]]
    assert len(_series(samples, "steps")) == 16
    asked = []
    second = _hae_sync(samples, vault, today=TODAY + timedelta(days=1), asked=asked)
    assert ("quantity", _day(29)) in asked and second.counts["since"] == _day(2) and second.counts["gaps"] == []
    assert _series(samples, "steps") == {_day(back): 5000 + back for back in range(30)}
    asked.clear()
    _hae_sync(samples, vault, today=TODAY + timedelta(days=2), asked=asked)
    assert ("quantity", _day(29)) not in asked


def test_unreadable_window_is_given_up_after_three_more_tries_with_one_warning(samples, vault):
    def bad(kind, start):
        return kind == "sleep" and start < _day(20)
    results, asked = [], []
    for number in range(6):
        asked.append([])
        results.append(_hae_sync(samples, vault, today=TODAY + timedelta(days=number), unreadable=bad, asked=asked[-1],
                                 steps={_day(back): 5000 for back in range(-6, 30)}))
    assert [any(bad(*window) for window in windows) for windows in asked] == [True] * 4 + [False] * 2
    assert [[tries for *_, tries in result.counts["gaps"]] for result in results] == [[0], [1], [2], [], [], []]
    told = [[w for w in result.warnings if "no longer ask" in w] for result in results]
    assert [len(warnings) for warnings in told] == [0, 0, 0, 1, 0, 0]
    assert told[3][0].endswith(f"no longer ask for them: sleep {_day(30)} to {_day(17)}")


def test_a_failed_sync_in_between_keeps_the_gap(samples, vault):
    _hae_sync(samples, vault, unreadable=lambda kind, start: kind == "quantity" and start == _day(29))
    assert _hae_sync(samples, vault, today=TODAY + timedelta(days=1), unreadable=lambda *_: True).status == "failed"
    assert _hae_sync(samples, vault, today=TODAY + timedelta(days=2)).status == "succeeded"
    assert _day(29) in _series(samples, "steps")


def test_sync_with_only_empty_replies_does_not_count_its_days_as_read(samples, vault):
    for number in range(6):  # longer than the tries for an unreadable reply
        assert _hae_sync(samples, vault, today=TODAY + timedelta(days=number), steps={}).status == "succeeded"
    result = _hae_sync(samples, vault, today=TODAY + timedelta(days=6))
    assert result.counts["gaps"] == [] and _series(samples, "steps") == {
        _day(back): 5000 + back for back in range(30)}


def test_reading_a_gap_again_replaces_only_its_own_days(samples, vault):
    _hae_sync(samples, vault, night=8, unreadable=lambda kind, start: kind == "quantity" and start == _day(29))
    _seed(samples, "hae", STEPS, _day(20), "An imported file")
    _seed(samples, "hae", STEPS, _day(35), "An imported file")
    _seed(samples, "hae", WEIGHT, _day(20), "An imported file")
    _seed(samples, "apple", STEPS, _day(20), "Watch")
    before = _stored(samples)
    _hae_sync(samples, vault, today=TODAY + timedelta(days=1), night=8)
    assert _gone(before, samples) == [("hae", STEPS, _day(20), 1.0)]  # the day the sync returned, replaced whole


# ---------------------------------------------------------------- review round 1

def test_scanning_a_file_keeps_figures_not_rows():
    entries = [_entry(f"{minute // 60:02}:{minute % 60:02}", 1) for minute in range(1440)]
    assert len(repr(hae._scan_days(_file(*entries)["data"]))) < 1000


def _bucket(day, hours):
    return {"start": f"{day} 12:00:00 AM +0100", "end": f"{day} 11:59:59 PM +0100", "totalSleep": hours, "source": "Watch"}


def _stage(start, end):
    return {"start": f"{start}:00 +0100", "end": f"{end}:00 +0100", "value": "Core", "source": "Watch"}


def test_nights_of_a_gap_replace_the_stored_ones(samples, vault, tmp_path):
    _import(samples, vault, tmp_path, _file(*(_night("07:00", 8, _day(back)) for back in range(28, 0, -1)), name="sleep_analysis"))
    buckets = [_bucket(_day(back), 8) for back in range(31)]
    _hae_sync(samples, vault, sleep=buckets, unreadable=lambda kind, start: (kind, start) == ("sleep", _day(23)))
    assert set(_series(samples, "sleep_hours").values()) == {8}
    _hae_sync(samples, vault, sleep=buckets, today=TODAY + timedelta(days=1))
    assert set(_series(samples, "sleep_hours").values()) == {8}


def test_nights_at_both_ends_of_a_gap_keep_their_other_half(samples, vault):
    stages = [stage for back in range(31) for stage in (
        _stage(f"{_day(back + 1)} 23:00", f"{_day(back + 1)} 23:59"), _stage(f"{_day(back)} 00:01", f"{_day(back)} 07:00"))]
    _hae_sync(samples, vault, sleep=stages, unreadable=lambda kind, start: (kind, start) == ("sleep", _day(23)))
    assert len({day for day, hours in _series(samples, "sleep_hours").items() if hours < 7.9}) == 3  # both ends and night 1
    before = _stored(samples)
    _hae_sync(samples, vault, sleep=stages, today=TODAY + timedelta(days=1))
    short = [day for day, hours in _series(samples, "sleep_hours").items() if hours < 7.9]
    assert short == [_day(30)] and not _gone(before, samples)


STAGES = [stage for back in range(31) for stage in (
    _stage(f"{_day(back + 1)} 23:00", f"{_day(back + 1)} 23:59"), _stage(f"{_day(back)} 00:01", f"{_day(back)} 07:00"))]


def test_the_night_before_a_sync_keeps_its_imported_hours(samples, vault, tmp_path):
    """A sync asks for sleep from one day earlier; what it gets for that day is not added to the stored night."""
    buckets = [_bucket(_day(back), 8) for back in range(31)]
    _hae_sync(samples, vault, today=TODAY - timedelta(days=1), sleep=buckets)
    _import(samples, vault, tmp_path, _file(*(_night("07:00", 8, _day(back)) for back in range(8, 0, -1)), name="sleep_analysis"))
    _hae_sync(samples, vault, sleep=buckets)
    assert set(_series(samples, "sleep_hours").values()) == {8}


def test_a_sync_whose_sleep_only_fits_day_by_day_succeeds(samples, vault):
    for number in range(2):
        assert _hae_sync(samples, vault, today=TODAY + timedelta(days=number), sleep=STAGES, most=1).status == "succeeded"
    assert {day for day, hours in _series(samples, "sleep_hours").items() if hours < 7.9} == {_day(30)}  # night 1 is half


@pytest.mark.parametrize("first", [None, 5, 9])
@pytest.mark.parametrize("shape", [_bucket, lambda day, hours: _night("07:00", hours, day)])
def test_a_night_that_comes_or_changes_three_days_late_is_taken_over(samples, vault, first, shape):
    nights = {_day(back): 8 for back in range(31)}
    late = _day(3)  # the day before the second sync's first day
    before = [shape(day, first if day == late else hours) for day, hours in nights.items() if first or day != late]
    _hae_sync(samples, vault, sleep=before)
    _hae_sync(samples, vault, sleep=[shape(day, hours) for day, hours in nights.items()], today=TODAY + timedelta(days=1))
    assert _series(samples, "sleep_hours")[late] == 8


def test_nights_corrected_after_an_empty_sync_are_all_taken_over(samples, vault):
    buckets = [_bucket(_day(back), 8) for back in range(31)]
    _hae_sync(samples, vault, sleep=buckets)
    _hae_sync(samples, vault, steps={}, today=TODAY + timedelta(days=1))
    _hae_sync(samples, vault, sleep=[_bucket(entry["start"][:10], 6) for entry in buckets], today=TODAY + timedelta(days=2))
    assert {day for day, hours in _series(samples, "sleep_hours").items() if hours != 6} == {_day(back) for back in range(4, 31)}


HOURLY = [_entry("08:00", 900), _entry("12:00", 500), _entry("18:00", 600)]
MINUTES = [_entry("08:20", 400), _entry("08:40", 500), _entry("12:10", 500), _entry("18:05", 600)]


@pytest.mark.parametrize("offset", ["+0100", "+0530"])
@pytest.mark.parametrize("stored,file", [(HOURLY, MINUTES), (MINUTES, HOURLY)])
def test_an_hour_total_and_the_readings_in_that_hour_count_once(samples, vault, tmp_path, stored, file, offset):
    for entries in (stored, file):
        _import(samples, vault, tmp_path, _file(*({**entry, "date": entry["date"].replace("+0100", offset)} for entry in entries)))
    assert _series(samples, "steps") == {D: 2000}


def _protein(day, at, qty, *steps):
    return {"data": {"metrics": [
        {"name": "protein", "units": "g", "data": [_entry(at, qty, day)]},
        {"name": "step_count", "units": "count", "data": list(steps)}]}}


@pytest.mark.parametrize("day,at,first,second", [
    (D, "13:00", [_entry("09:00", 500), _entry("14:00", 500)], [_entry("09:00", 500), _entry("18:00", 500)]),
    (D, "00:00", [_entry("00:00", 5000)], [_entry("00:00", 6000), _entry("00:00", 500, _day(0))]),
])
def test_a_corrected_entry_counts_when_the_file_goes_on_after_it(samples, vault, tmp_path, day, at, first, second):
    _import(samples, vault, tmp_path, _protein(day, at, 300, *first))
    assert not _import(samples, vault, tmp_path, _protein(day, at, 30, *second)).warnings
    assert _series(samples, "protein") == {D: 30}


def test_a_kind_that_never_answers_readably_is_told_once_and_asked_again_when_it_does(samples, vault):
    results, asked = [], []
    for number in range(9):
        asked.append([])
        results.append(_hae_sync(samples, vault, today=TODAY + timedelta(days=number), asked=asked[-1],
                                 steps={_day(back): 5000 for back in range(-9, 30)},
                                 unreadable=lambda kind, start: kind == "workouts" and number < 7))
    calls = [sum(kind == "workouts" for kind, _ in windows) for windows in asked]
    assert calls[4:8] == [1] * 4 and calls[8] > 1  # only the newest days, until a reply can be read
    assert [sum("no longer ask" in w for w in result.warnings) for result in results] == [0, 0, 0, 1, 0, 0, 0, 0, 0]
    assert min(start for kind, start in asked[8] if kind == "workouts") == _day(29)
    assert results[8].counts["gaps"] == []


@pytest.mark.parametrize("day,reply,gone", [
    ({}, {}, []),
    ({"steps": 1, "error": "try again later"}, {}, []),
    ({"steps": None, "partial": True}, {}, []),
    ({"steps": 1}, {"partial": True}, []),
    ({"steps": 1}, {"error": "try again later"}, []),
    ({"metrics": {"steps": 1, "body_mass": 95.0}}, {}, []),
    ({"steps": 1, "metrics": [{"name": "body_mass", "value": 95.0}]}, {}, []),
    ({"steps": 1, "error": None, "partial": False}, {}, [WEIGHT]),
    ({"steps": 1}, {}, [WEIGHT]),
    ({"body_mass": None}, {}, [WEIGHT]),
    ({"steps": None, "body_mass": None}, {}, [WEIGHT, STEPS]),
])
def test_conduit_removes_a_value_only_when_the_day_was_sent_in_full(samples, vault, day, reply, gone):
    assert _conduit(samples, vault, [{"date": D, "steps": 5000, "body_mass": 95.0}]).status == "succeeded"
    before = _stored(samples)
    result = _conduit(samples, vault, [{"date": D, **day}], **reply)
    assert sorted(row[1] for row in _gone(before, samples)) == sorted(gone)
    assert result.counts["samples_deleted"] == len(gone)


def test_first_conduit_sync_that_lists_days_without_values_fails(samples, vault):
    result = _conduit(samples, vault, [{"date": _day(back)} for back in range(30)] + [{"date": _day(40), "steps": None}])
    assert result.status == "failed"
    assert result.warnings == ["Conduit has no health data for these days yet. The next sync reads them again."]
