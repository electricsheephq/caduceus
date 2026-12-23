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


def _conduit(samples, vault, days, *, today=TODAY, backfill=365, asked=None):
    def call(args):
        if args["action"] == "overview":
            return {"ok": True, "devices": [PHONE]}
        if asked is not None:
            asked.append(args["from"])
        kind = {"daily": "days", "sleep": "nights", "workouts": "workouts"}[args["action"]]
        return {"ok": True, kind: [entry for entry in days if args["from"] <= entry["date"] <= args["to"]]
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
        return {"ok": True, kind: [{"date": _day(200)}, {"date": _day(0), "steps": 1, "body_mass": 95.0},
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
