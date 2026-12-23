"""Health Auto Export JSON and MCP sync share one local, counts-only importer."""
from __future__ import annotations

import json
import math
import re
import threading
import time
import zipfile
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import PurePosixPath

from ..core import sources
from ..core.contracts import ImportResult
from ..core.db import write_txn
from .apple import _key
from .trends import METRICS, recompute_rollups, sleep_morning, type_id

try:
    import fcntl
except ImportError:  # Windows: the process-local lock still serializes runs.
    fcntl = None

_RUN_LOCKS = {}
_RUN_LOCKS_GUARD = threading.Lock()

PARSER_VERSION = "3"
BATCH = 10_000
MAX_JSON = 512 << 20
MAX_TOTAL = 16 << 30
GAP_TRIES = 3
MAPPING = {
    "body_mass": "BodyMass", "weight_body_mass": "BodyMass",
    "body_mass_index": "BodyMassIndex", "body_fat_percentage": "BodyFatPercentage",
    "lean_body_mass": "LeanBodyMass", "waist_circumference": "WaistCircumference",
    "protein": "DietaryProtein", "step_count": "StepCount", "active_energy": "ActiveEnergyBurned",
    "resting_heart_rate": "RestingHeartRate", "heart_rate": "HeartRate",
    "heart_rate_variability": "HeartRateVariabilitySDNN", "vo2_max": "VO2Max",
    "blood_glucose": "BloodGlucose", "blood_pressure": "BloodPressure", "sleep_analysis": "SleepAnalysis",
}
UNITS = {unit: unit for unit in (
    "count/min", "mL/min·kg", "kcal", "kJ", "kg", "lb", "g", "mg", "cm", "in", "m", "mm",
    "mg/dL", "mmol/L", "mmHg", "ms", "%", "count")}
UNITS.update({"bpm": "count/min", "beats/min": "count/min", "lbs": "lb", "Cal": "kcal",
              "mg/dl": "mg/dL", "mmol/l": "mmol/L"})
UNITS.update({u: "mL/min·kg" for u in (
    "ml/(kg·min)", "mL/(kg·min)", "ml/kg/min", "mL/kg·min", "ml/(kg*min)")})
SLEEP = {name: "HKCategoryValueSleepAnalysis" + suffix for name, suffix in {
    "Core": "AsleepCore", "Deep": "AsleepDeep", "REM": "AsleepREM", "Asleep": "AsleepUnspecified",
    "Unspecified": "AsleepUnspecified", "In Bed": "InBed", "Awake": "Awake"}.items()}
_SLEEP = type_id("sleep_hours")
_TOTALS = {type_id(name) for name, spec in METRICS.items() if spec[2] == "max_source_sum"} - {_SLEEP}
IGNORED_ARRAYS = ("stateOfMind", "medications", "symptoms", "cycleTracking", "ecg", "heartRateNotifications")
SKIP_REASONS = {
    "time": "times not recognised", "source": "source not recognised", "number": "values not numbers",
    "missing": "fields missing", "interval": "end before start", "other": "unexpected format",
}


class _EntryError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class _Cancelled(Exception):
    pass


class _ServerError(Exception):
    pass


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise _Cancelled


@contextmanager
def _run_lock(samples, vault, run_id, cancel, *, waiting_for="another Health Auto Export run"):
    """Serialize a whole health sync per samples file, including rollup recomputation."""
    path = next(row[2] for row in samples.execute("PRAGMA database_list") if row[1] == "main")
    with _RUN_LOCKS_GUARD:
        lock = _RUN_LOCKS.setdefault(path or id(samples), threading.Lock())
    waiting = False

    def wait():
        nonlocal waiting
        _check_cancel(cancel)
        if not waiting:
            sources.update_progress(vault, run_id, {"waiting": waiting_for})
            waiting = True
        if cancel is not None:
            cancel.wait(0.25)
        else:
            time.sleep(0.25)
        _check_cancel(cancel)

    _check_cancel(cancel)
    while not lock.acquire(blocking=False):
        wait()
    try:
        _check_cancel(cancel)
        if path and fcntl is not None:
            with open(path + "-hae-lock", "a+b") as file:
                while True:
                    try:
                        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        wait()
                try:
                    _check_cancel(cancel)
                    yield
                finally:
                    fcntl.flock(file, fcntl.LOCK_UN)
        else:
            yield
    finally:
        lock.release()


def _date(text):
    try:
        if isinstance(text, str) and len(text) > 64:  # real times are about 30 characters; bounds the regex below
            raise ValueError("time text too long")
        match = re.fullmatch(
            r"(\d{4}-\d{2}-\d{2})\s+(\d{1,2}):(\d{2}):(\d{2})([.,]\d+)?\s*(.*?)\s+([+-]\d{2}:?\d{2})",
            text) if isinstance(text, str) else None
        if match:
            day, hour, minute, second, fraction, mark, offset = match.groups()
            if mark:
                meridiem = re.fullmatch(r"([AaPp])\.?\s*[Mm]\.?", mark)
                if fraction or meridiem is None or not 1 <= int(hour) <= 12:
                    raise ValueError("invalid 12-hour time")
                hour = str(int(hour) % 12 + (12 if meridiem[1].lower() == "p" else 0))
            if not fraction:  # a 24-hour time with a fraction goes to the fallback parsers unchanged, as in 0.3.1
                text = f"{day} {int(hour):02d}:{minute}:{second} {offset}"
        try:
            value = datetime.strptime(text, "%Y-%m-%d %H:%M:%S %z")
        except (TypeError, ValueError):
            value = datetime.fromisoformat(text)
        if value.utcoffset() is None:
            raise ValueError("date requires an offset")
    except (TypeError, ValueError, OverflowError) as exc:
        raise _EntryError("time") from exc
    return value


def _utc(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _number(value):
    try:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("finite number required")
        return float(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise _EntryError("number") from exc


def _source(entry):
    value = entry.get("source", "Health Auto Export")
    if isinstance(value, dict):
        value = value.get("name")
        if not isinstance(value, str) or not value:
            raise _EntryError("source")
    if not isinstance(value, str):
        raise _EntryError("source")
    return value


def _sample(kind, entry, source_id, unit, value=None, text=None, *, start=None, end=None):
    when = entry["date"] if "date" in entry else entry["start"]
    start = start if start is not None else _date(entry.get("start", when))
    end = end if end is not None else _date(entry.get("end", when))
    if end < start:
        raise _EntryError("interval")
    source = _source(entry)
    is_sleep = kind == "SleepAnalysis"
    kind = ("HKCategoryTypeIdentifier" if is_sleep else "HKQuantityTypeIdentifier") + kind
    local = end if is_sleep else start
    first, last = _utc(start), _utc(end)
    day = sleep_morning(start.astimezone(end.tzinfo)) if is_sleep else local.date()
    identity = ["hae", kind, source, first, last]
    if is_sleep:
        identity.append(text)
    return (source_id, kind, source, unit, first, last, int(local.utcoffset().total_seconds() // 60),
            day.isoformat(), value, text, _key(identity), "wellness")


def _sleep_bucket_start(entry, hours):
    """Keep a day bucket's whole duration in the night ending at its day's noon."""
    noon = _date(entry["start"]).replace(hour=12, minute=0, second=0, microsecond=0)
    return noon - timedelta(hours=hours)


def _metric_rows(name, metric, entry, source_id):
    if not isinstance(entry, dict):
        raise ValueError("entry must be an object")
    # Files supply date; MCP day buckets supply start. Both require an offset.
    _date(entry["date"] if "date" in entry else entry["start"])
    unit = metric.get("units")
    if unit is not None and not isinstance(unit, str):
        raise ValueError("unit must be text")
    unit = UNITS.get(unit, unit)
    if name == "sleep_analysis":
        if "value" in entry:
            text = SLEEP[entry["value"]]
            start = _date(entry.get("start", entry.get("startDate")))
            end = _date(entry.get("end", entry.get("endDate")))
        else:
            values = {k: _number(entry.get(k, 0))
                      for k in ("totalSleep", "asleep", "core", "deep", "rem", "inBed")}
            hours = values["totalSleep"] or sum(values[k] for k in ("asleep", "core", "deep", "rem"))
            if (not ("totalSleep" in entry or "asleep" in entry)
                    or any(value < 0 for value in values.values()) or hours > 24):
                raise ValueError("invalid sleep duration")
            if hours == 0:
                return []  # valid iPhone-only in-bed buckets are read, but contain no sleep
            sleep_end = entry.get("sleepEnd") or entry.get("inBedEnd")
            if sleep_end:
                end = _date(sleep_end)
                noon = end.replace(hour=12, minute=0, second=0, microsecond=0)
                if end > noon or end - timedelta(hours=hours) < noon - timedelta(days=1):
                    end = noon  # rollups cut nights at noon: keep the total whole on the day it ends, as syncs do
                start = end - timedelta(hours=hours)
            else:
                start = _sleep_bucket_start(entry, hours)
                end = start + timedelta(hours=hours)
            text = SLEEP["Asleep"]
        return [_sample("SleepAnalysis", entry, source_id, "h", text=text, start=start, end=end)]
    if name == "blood_pressure":
        return [_sample("BloodPressure" + side.title(), entry, source_id, unit, _number(entry[side]))
                for side in ("systolic", "diastolic")]
    value_key = "qty"
    if name == "heart_rate":
        value_key = "avg" if "avg" in entry else "Avg" if "Avg" in entry else "qty"
    value = _number(entry[value_key])
    if name == "body_fat_percentage":
        value = value / 100 if value > 1 else value
        unit = "%"
    elif name == "body_mass_index":
        unit = "count"
    return [_sample(MAPPING[name], entry, source_id, unit, value)]


def _workout(entry, source_id):
    name = entry["name"]
    if not isinstance(name, str) or not name or len(name) > 100:
        raise ValueError("invalid workout name")
    start, end = _date(entry["start"]), _date(entry["end"])
    if end < start:
        raise _EntryError("interval")
    duration = entry.get("duration")
    if isinstance(duration, (int, float)):
        duration = _number(duration)
    else:
        duration = (end - start).total_seconds()
    stats = {}
    for key, value in entry.items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            stats[key] = _number(value)
        elif isinstance(value, dict) and set(value) == {"qty", "units"} and isinstance(value["units"], str):
            stats[key] = {"qty": _number(value["qty"]), "units": value["units"]}
    first, last = _utc(start), _utc(end)
    return (source_id, name, _source(entry), first, last, duration, "s", json.dumps(stats, sort_keys=True),
            _key(["hae", "workout", name, first, last]))


def _counts():
    return {"samples": 0, "samples_replaced": 0, "workouts": 0, "entries_skipped": 0, "metrics_ignored": {},
            "skip_reasons": {kind: {} for kind in ("metrics", "sleep", "workouts")}}


def ingest_payload(samples, data: dict, source_id, *, run_state, counts, warnings, cancel=None):
    """Write at most 10,000 rows per transaction; clear each HAE metric-day once per run."""
    if not isinstance(data, dict):
        raise ValueError("payload must be an object")
    cleared = run_state.setdefault("cleared", set())
    sample_keys = run_state.setdefault("sample_keys", {})
    sleep_sources_cleared = run_state.setdefault("sleep_sources_cleared", set())
    sleep_clear_from = run_state.get("sleep_clear_from")
    sleep_keep = run_state.get("sleep_keep", set())
    # Files only: rows a part-day may replace, and where newer stored data starts (see _plan_part_days).
    part_days, stops = run_state.get("part_days", {}), run_state.get("stops", {})
    # Zips only: how late this file goes per (type, day). An entry two files give comes from the one that goes later.
    ends = run_state.get("ends", {})
    pending, workouts = [], []

    def count_entry(kind, outcome):
        if "sync_entries" in run_state:
            run_state["sync_entries"][kind][outcome] += 1

    def count_skip(kind, exc):
        code = exc.code if isinstance(exc, _EntryError) else "missing" if isinstance(exc, KeyError) else "other"
        reasons = counts.setdefault("skip_reasons", {}).setdefault(kind, {})
        reasons[code] = reasons.get(code, 0) + 1
        count_entry(kind, "skipped")

    def flush():
        _check_cancel(cancel)
        pairs = {(r[1], r[7]) for r in pending} - cleared
        pairs = {(kind, day) for kind, day in pairs
                 if kind != "HKCategoryTypeIdentifierSleepAnalysis" or
                 (day not in sleep_keep and (sleep_clear_from is None or day >= sleep_clear_from.isoformat()))}
        sleep_sources = {(r[7], r[2]) for r in pending
                         if r[1] == "HKCategoryTypeIdentifierSleepAnalysis" and r[7] in sleep_keep
                         and r[2] in run_state.get("sleep_summaries", {}).get(r[7], set())} - sleep_sources_cleared
        replaced = 0
        with write_txn(samples):
            samples.execute("CREATE INDEX IF NOT EXISTS sample_hae_type_day ON sample(provider,type,local_day)")
            for kind, day in sorted(pairs):
                if (kind, day) in part_days:
                    replaced += samples.executemany(
                        "DELETE FROM sample WHERE provider='hae' AND type=? AND local_day=? AND id=?",
                        [(kind, day, row_id) for row_id in part_days[kind, day]]).rowcount
                    continue
                replaced += samples.execute("DELETE FROM sample WHERE provider='hae' AND type=? AND local_day=?",
                                            (kind, day)).rowcount
            for day, source in sorted(sleep_sources):
                replaced += samples.execute(
                    "DELETE FROM sample WHERE provider='hae' AND type='HKCategoryTypeIdentifierSleepAnalysis' "
                    "AND local_day=? AND source_name=?", (day, source)).rowcount
            samples.executemany(
                "INSERT INTO sample(source_id,type,source_name,unit,start_utc,end_utc,tz_offset_min,local_day,"
                "value,value_text,dedupe_key,category,provider) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'hae') "
                "ON CONFLICT(dedupe_key) DO UPDATE SET value=excluded.value,value_text=excluded.value_text,"
                "unit=excluded.unit,source_id=excluded.source_id,tz_offset_min=excluded.tz_offset_min,"
                "local_day=excluded.local_day,category=excluded.category", pending)
            before = samples.total_changes
            samples.executemany(
                "INSERT OR IGNORE INTO workout(source_id,type,source_name,start_utc,end_utc,duration,"
                "duration_unit,statistics_json,dedupe_key) VALUES (?,?,?,?,?,?,?,?,?)", workouts)
            added_workouts = samples.total_changes - before
        cleared.update(pairs)
        sleep_sources_cleared.update(sleep_sources)
        counts["samples_replaced"] += replaced
        sample_keys.update((row[10], ends.get((row[1], row[7]), "")) for row in pending)
        counts["samples"] = len(sample_keys)
        counts["workouts"] += added_workouts
        pending.clear()
        workouts.clear()

    for metric in data.get("metrics", []):
        _check_cancel(cancel)
        if not isinstance(metric, dict) or not isinstance(metric.get("name"), str):
            counts["entries_skipped"] += 1
            count_skip(run_state.get("sync_kind", "metrics"), ValueError())
            continue
        name = metric["name"]
        if name not in MAPPING:
            ignored = counts["metrics_ignored"]
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name) or (
                    name not in ignored and len(ignored) - ("other" in ignored) >= 50):
                name = "other"
            ignored[name] = ignored.get(name, 0) + 1
            continue
        skipped = 0
        kind = "sleep" if name == "sleep_analysis" else "metrics"
        for entry in metric.get("data", []):
            _check_cancel(cancel)
            try:
                rows = _metric_rows(name, metric, entry, source_id)
            except (KeyError, ValueError, TypeError, OverflowError) as exc:
                skipped += 1
                count_skip(kind, exc)
                continue
            count_entry(kind, "parsed")
            rows = [row for row in rows if row[4] < stops.get((row[1], row[7]), "~")
                    and ends.get((row[1], row[7]), "") >= sample_keys.get(row[10], "")]
            if not rows:
                continue
            if (name == "sleep_analysis" and "value" in entry
                    and rows[0][2] in run_state.get("sleep_summaries", {}).get(rows[0][7], set())):
                counts["sleep_segments_omitted"] = counts.get("sleep_segments_omitted", 0) + 1
                continue
            if len(pending) + len(rows) > BATCH:
                flush()
            pending.extend(rows)
            if len(pending) >= BATCH:
                flush()
        counts["entries_skipped"] += skipped
        if skipped:
            warnings.append(f"{name}: skipped {skipped} malformed entries")
    for entry in data.get("workouts", []):
        _check_cancel(cancel)
        try:
            row = _workout(entry, source_id)
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            counts["entries_skipped"] += 1
            count_skip("workouts", exc)
            continue
        count_entry("workouts", "parsed")
        if len(pending) + len(workouts) >= BATCH:
            flush()
        workouts.append(row)
    for name in IGNORED_ARRAYS:
        if isinstance(data.get(name), list):
            ignored = counts.setdefault("ignored_arrays", {})
            ignored[name] = ignored.get(name, 0) + len(data[name])
    flush()


def _safe_members(archive):
    total, members = 0, []
    for item in archive.infolist():
        path = PurePosixPath(item.filename)
        if path.is_absolute() or ".." in path.parts or "\\" in item.filename or ":" in item.filename or item.is_dir():
            continue
        if path.suffix.lower() != ".json":
            continue
        if item.file_size > MAX_JSON or item.file_size > max(1, item.compress_size) * 200:
            raise ValueError("zip member exceeds inflate limit")
        total += item.file_size
        if total > MAX_TOTAL:
            raise ValueError("zip exceeds total inflate limit")
        members.append(item)
    if not members:
        raise ValueError("zip has no JSON files")
    return members


def _read_json(stream):
    raw = stream.read(MAX_JSON + 1)
    if len(raw) > MAX_JSON:
        raise ValueError("JSON exceeds size limit")
    payload = json.loads(raw)
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        raise ValueError("missing data object")
    return payload["data"]


def _sleep_nights(data, *, cancel=None):
    """Collect valid segment and summary nights before any file rows are ingested."""
    segments, summaries = {}, {}
    for metric in data.get("metrics", []):
        if not isinstance(metric, dict) or metric.get("name") != "sleep_analysis":
            continue
        for entry in metric.get("data", []):
            _check_cancel(cancel)
            try:
                rows = _metric_rows("sleep_analysis", metric, entry, None)
            except (KeyError, ValueError, TypeError, OverflowError):
                continue
            if not rows:
                continue
            row = rows[0]
            (segments if "value" in entry else summaries).setdefault(row[7], set()).add(row[2])
    return segments, summaries


def _sleep_state(segments, summaries, warnings):
    edges = {min(segments), max(segments)} if segments else set()
    mixed = sorted(day for day, names in segments.items() if names & summaries.get(day, set()))
    if mixed:
        warnings.append("Sleep summaries used instead of same-source segments for nights: " + ", ".join(mixed))
    return {"sleep_keep": {day for day in edges if not segments[day] <= summaries.get(day, set())},
            "sleep_summaries": summaries}


def _scan_days(data, *, cancel=None):
    """Per type in one file: the coarsest times all its entries share (see _grain) and the figures of each day."""
    found = {}
    for metric in data.get("metrics", []):
        if not isinstance(metric, dict) or not isinstance(metric.get("name"), str) or metric["name"] not in MAPPING:
            continue
        for entry in metric.get("data", []):
            _check_cancel(cancel)
            try:
                rows = _metric_rows(metric["name"], metric, entry, None)
            except (KeyError, ValueError, TypeError, OverflowError):
                continue
            for row in rows:
                item = found.setdefault(row[1], {"grain": 0 if row[1] == _SLEEP else 2, "days": {}})
                item["grain"] = item["grain"] and min(item["grain"], _grain(row))
                _add(item["days"], row)
    return found


def _grain(row):
    """2 for a time at local midnight (a day's figure), 1 on the local hour (an hour's), 0 for a reading."""
    local = datetime.fromisoformat(row[4]) + timedelta(minutes=row[6])
    return 0 if local.minute or local.second else 1 if local.hour else 2


def _on_the_hour(time, offset):
    past = datetime.fromisoformat(time) + timedelta(minutes=offset) if time else None
    return _utc(past - timedelta(minutes=offset + past.minute, seconds=past.second)) if past else time


def _add(days, row):
    """Add one row to its day: first and last start, latest end, and per source the total and the last entry's figure."""
    day = days.setdefault(row[7], {"first": "~", "last": "", "end": "", "total": {}, "closing": {}})
    amount = (row[8] or 0) * {"kJ": 1 / 4.184, "mg": 0.001}.get(row[3], 1)
    if row[1] == _SLEEP:
        amount = (datetime.fromisoformat(row[5]) - datetime.fromisoformat(row[4])).total_seconds() / 3600
    if row[4] > day["last"]:
        day["last"], day["closing"] = row[4], {}
    for figures in (day["total"], day["closing"])[:1 + (row[4] == day["last"])]:
        figures[row[2]] = figures.get(row[2], 0) + amount
    day["first"], day["end"] = min(day["first"], row[4]), max(day["end"], row[5])


def _most(figures):
    """The largest source's figure, as the daily rollup counts it."""
    return round(max(figures.values(), default=0), 3)


def _span(sources, day):
    """From when to when these sources' days cover *day*: all of it on a side where they go on."""
    first_day, first = min((day, days[day]["first"]) for days in sources for day in (min(days),))
    last_day, last = max((day, days[day]["last"]) for days in sources for day in (max(days),))
    return "" if first_day < day else first, "~" if last_day > day else last


def _plan_part_days(samples, files, state, warnings):
    """Decide what the first and last day of each type in a file may replace, before anything is written.

    A file can start or stop part-way through those two days, so it replaces only stored rows inside its own span. If
    the stored data goes later than the file, or has a larger total where the file ends, the file is taken for the older
    one and its overlapping entries are left out. The days in between are replaced whole, as before.
    Returns, per file, the time from which its entries for a (type, day) are left out."""
    whole = {(kind, day) for file in files for kind, item in file.items() for day in item["days"]
             if min(item["days"]) < day < max(item["days"]) or item["grain"] == 2 and day < max(
                 max(other["days"]) for name, other in file.items() if name != _SLEEP)}  # a day's total the file went past
    part_days, stops, kept = state.setdefault("part_days", {}), [{} for _ in files], set()
    edges = [(file, stop, kind, item, day) for file, stop in zip(files, stops) for kind, item in file.items()
             for day in {min(item["days"]), max(item["days"])} if (kind, day) not in whole]
    with write_txn(samples):  # before the first import there is no index, and every lookup would scan the whole table
        samples.execute("CREATE INDEX IF NOT EXISTS sample_hae_type_day ON sample(provider,type,local_day)")
    for file, stop, kind, item, day in edges:
        # The fields of _sample in order, with the row id in place of the key.
        near = [tuple(row) for row in samples.execute(
            "SELECT source_id,type,source_name,unit,start_utc,end_utc,tz_offset_min,local_day,value,value_text,id "
            "FROM sample WHERE provider='hae' AND type=? AND local_day BETWEEN date(?,'-1 day') AND date(?,'+1 day')",
            (kind, day, day)) if row["value_text"] not in (SLEEP["In Bed"], SLEEP["Awake"])]
        mine, stored, sources = item["days"][day], {}, {}
        for row in near:
            _add(stored, row)
            _add(sources.setdefault(row[0], {}), row)
        if day not in stored:
            continue
        if kind == _SLEEP:  # edge nights of stages only ever add; a last night's summary would replace
            if (day == max(item["days"]) and mine["total"].keys() <= state["sleep_summaries"].get(day, set())
                    and _most(stored[day]["total"]) > _most(mine["total"]) and stored[day]["end"] > mine["end"]):
                stop[kind, day] = ""
                kept.add((kind, day))
            continue
        gone = part_days.setdefault((kind, day), set())
        # Entries of any type given reading by reading show what the file covers; its last one of this type may be partial.
        first, last = _span([other["days"] for name, other in file.items() if name != _SLEEP and other["grain"] < 2]
                            or [item["days"]], day)
        for source_id, days in sources.items():
            if day not in days:
                continue
            theirs = [row for row in near if row[0] == source_id and row[7] == day]
            (begin, end), start = _span([days], day), first
            if (item["grain"] > 0) != all(map(_grain, theirs)):  # an hour's total counts the readings after its time
                begin, start = _on_the_hour(begin, theirs[0][6]), _on_the_hour(first, theirs[0][6])
            if item["grain"] == 2 or all(_grain(row) == 2 for row in near if row[0] == source_id):
                begin, inside = "", theirs  # one side is a total for the whole day
                newer = _most(stored[day]["total"]) > _most(mine["total"]) if kind in _TOTALS else end == "~"
            elif end < start or begin > last:
                continue  # separate pieces of the day add up
            else:
                inside = [row for row in theirs if start <= row[4] <= last]
                newer = end > last or kind in _TOTALS and end == mine["last"] == last and (
                    _most(days[day]["closing"]) > _most(mine["closing"]))
            if newer:
                stop[kind, day] = min(begin, stop.get((kind, day), begin))
                kept.add((kind, day))
            else:
                gone.update(row[10] for row in inside)
    for kind in sorted({kind for kind, _ in kept}):
        days = sorted(day for name, day in kept if name == kind)
        warnings.append(f"{kind.rsplit('Identifier', 1)[-1]}: kept the stored data for {len(days)} day(s), {days[0]} to "
                        f"{days[-1]}, because it goes later or adds up to more than this file. If this file is the newer "
                        "one, export up to today and import that.")
    return stops


def import_hae(samples, vault, src, *, preference=None, cancel=None) -> ImportResult:
    run = sources.begin_import(vault, src, "hae_json", PARSER_VERSION)
    if run is None:
        return ImportResult("skipped", source_id=src.id)
    counts, warnings, state, status = _counts(), [], {}, "succeeded"
    try:
        with _run_lock(samples, vault, run.id, cancel):
            _check_cancel(cancel)
            stored = sources.source_file(vault, src)
            if zipfile.is_zipfile(stored):
                with zipfile.ZipFile(stored) as archive:
                    members = _safe_members(archive)
                    segments, summaries, files = {}, {}, []
                    # Scan every member before ingesting: zip order need not be date order.
                    for member in members:
                        _check_cancel(cancel)
                        with archive.open(member) as stream:
                            data = _read_json(stream)
                        member_segments, member_summaries = _sleep_nights(data, cancel=cancel)
                        files.append(_scan_days(data, cancel=cancel))
                        for target, member_nights in ((segments, member_segments), (summaries, member_summaries)):
                            for day, names in member_nights.items():
                                target.setdefault(day, set()).update(names)
                    state.update(_sleep_state(segments, summaries, warnings))
                    stops = _plan_part_days(samples, files, state, warnings)
                    for member, file, stop in zip(members, files, stops):
                        _check_cancel(cancel)
                        with archive.open(member) as stream:
                            data = _read_json(stream)
                        state.update(stops=stop, ends={(kind, day): figures["last"] for kind, item in file.items()
                                                       for day, figures in item["days"].items()})
                        ingest_payload(samples, data, src.id, run_state=state, counts=counts, warnings=warnings, cancel=cancel)
                        sources.update_progress(vault, run.id, counts)
            else:
                if stored.stat().st_size > MAX_JSON:
                    raise ValueError("JSON exceeds size limit")
                with stored.open("rb") as stream:
                    data = _read_json(stream)
                segments, summaries = _sleep_nights(data, cancel=cancel)
                state.update(_sleep_state(segments, summaries, warnings))
                state["stops"], = _plan_part_days(samples, [_scan_days(data, cancel=cancel)], state, warnings)
                ingest_payload(samples, data, src.id, run_state=state, counts=counts, warnings=warnings, cancel=cancel)
            _check_cancel(cancel)
            warnings.extend(recompute_rollups(samples, preference))
    except _Cancelled:
        status = "cancelled"
    except Exception as exc:
        status = "failed"
        warnings.append(f"{type(exc).__name__}: Health Auto Export import failed")
    sources.finish_import(vault, run.id, counts=counts, status=status, errors=warnings)
    return ImportResult(status, run.id, src.id, counts, warnings)


def _unwrap(envelope):
    """Accept Hermes text, JSON-RPC content and structured envelopes without logging input."""
    if not isinstance(envelope, dict) or envelope.get("truncated"):
        return None

    def unwrap(value, depth=0):
        if depth > 8:
            return None
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (ValueError, RecursionError):
                return None
        if not isinstance(value, dict):
            return None
        if isinstance(value.get("data"), dict):
            return value["data"]
        if isinstance(value.get("metrics"), list) or isinstance(value.get("workouts"), list):
            return value
        for key in ("structuredContent", "result"):
            found = unwrap(value.get(key), depth + 1)
            if found is not None:
                return found
        content = value.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    return unwrap(block.get("text"), depth + 1)
        return None

    return unwrap(envelope)


def _sync_start(vault, run, parser, version, backfill_days, through, counts, *, first_retry_since=None, reread_days=2):
    """Record a retryable start before fetching any data windows."""
    previous = vault.execute(
        "SELECT counts_json,parser_version FROM import_run WHERE source_id=? AND parser=? AND status='succeeded' "
        "ORDER BY id DESC LIMIT 1", (run.source_id, parser)).fetchone()
    since = through - timedelta(days=backfill_days - 1)
    if previous:
        since = date.fromisoformat(json.loads(previous[0])["through"]) - timedelta(days=reread_days)
        if previous[1] != version:
            earliest = vault.execute(
                "SELECT min(json_extract(counts_json,'$.since')) FROM import_run WHERE source_id=? AND parser=?",
                (run.source_id, parser)).fetchone()[0]
            if earliest is not None:
                since = min(since, date.fromisoformat(earliest))
            counts["reread"] = True
        since = max(since, through - timedelta(days=3650))
    else:
        earlier = vault.execute(
            "SELECT counts_json FROM import_run WHERE source_id=? AND parser=? AND id<? "
            "AND json_extract(counts_json,'$.since') IS NOT NULL ORDER BY id DESC LIMIT 1",
            (run.source_id, parser, run.id)).fetchone()
        if earlier:
            since = max(min(since, date.fromisoformat(json.loads(earlier[0])["since"])),
                        through - timedelta(days=3650))
        if first_retry_since is not None:
            since = max(min(since, first_retry_since), through - timedelta(days=3650))
    dates = {"since": since.isoformat(), "through": through.isoformat()}
    counts.update(dates)
    with write_txn(vault):
        vault.execute("UPDATE import_run SET counts_json=? WHERE id=?", (json.dumps(dates, sort_keys=True), run.id))
    return since


def _gaps(vault, source_id):
    """Request windows that earlier syncs could not read, as [kind, first day, last day, times asked again]."""
    row = vault.execute("SELECT json_extract(counts_json,'$.gaps') FROM import_run WHERE source_id=? AND "
                        "parser='hae_sync' AND status='succeeded' ORDER BY id DESC LIMIT 1", (source_id,)).fetchone()
    return [(kind, date.fromisoformat(first), date.fromisoformat(last), tries)
            for kind, first, last, tries in json.loads(row[0] or "[]")] if row else []


def _remember_gaps(counts, warnings, gaps, unread, readable, *, silent):
    """Keep unread windows for the next sync; after GAP_TRIES more tries, say so once and let them go. If that kind gave no
    readable reply at all, its windows wait at GAP_TRIES, not asked for, until it gives one."""
    waiting, tried, found = {kind for kind, *_, tries in gaps if tries == GAP_TRIES}, {}, []
    for start, end, kind in unread + [(first, last, kind) for kind, first, last, _ in gaps if kind in waiting]:
        tried[kind, start, end] = 0 if kind in waiting else max(
            (tries + (not silent) for name, first, last, tries in gaps if name == kind and first <= start and end <= last), default=0)
    waits = (waiting | {window[0] for window, tries in tried.items() if tries >= GAP_TRIES}) - readable
    for (kind, start, end), tries in sorted(tried.items()):
        tries = GAP_TRIES if kind in waits else tries
        if found and found[-1][::3] == [kind, tries] and start <= found[-1][2] + timedelta(days=1):
            found[-1][2] = max(end, found[-1][2])
        else:
            found.append([kind, start, end, tries])
    counts["gaps"] = [[kind, str(first), str(last), tries] for kind, first, last, tries in found
                      if tries < GAP_TRIES or kind in waits]
    if dropped := [f"{kind} {first} to {last}" for kind, first, last, tries in found
                   if tries >= GAP_TRIES and kind not in waiting]:
        warnings.append("Health Auto Export never gave a readable reply for these days, so later syncs no longer ask "
                        "for them: " + "; ".join(dropped))


def sync_hae(call, samples, vault, *, server, backfill_days, today, preference=None, cancel=None,
             local_offset=None) -> ImportResult:
    """Sync phone-local day buckets; local_offset is retained but unused by requests."""
    src = sources.virtual_source(vault, "hae_sync", server, f"Health Auto Export (MCP server {server})")
    run = sources.begin_run(vault, src, "hae_sync", PARSER_VERSION)
    counts = {**_counts(), "windows": 0, "windows_skipped": 0, "windows_empty": 0}
    counts["entries_by_kind"] = {kind: {"parsed": 0, "skipped": 0} for kind in ("metrics", "sleep", "workouts")}
    warnings, status, denied = [], "succeeded", False
    readable_replies = 0
    try:
        with _run_lock(samples, vault, run.id, cancel):
            through = today
            since = _sync_start(vault, run, "hae_sync", PARSER_VERSION, backfill_days, through, counts)
            state = {"sleep_clear_from": since, "sync_entries": counts["entries_by_kind"]}
            quantities = ",".join(n for n in MAPPING if n not in ("body_mass", "sleep_analysis"))
            windows = []
            sizes = {"quantity": 14, "sleep": 7, "workouts": 31}
            starts = {kind: since - timedelta(days=kind == "sleep") for kind in sizes}
            gaps, unread, read = _gaps(vault, src.id), [], []
            for kind, start, stop, old in [(kind, start, through, False) for kind, start in starts.items()] + [
                    (kind, max(first, through - timedelta(days=3650)), min(last, since - timedelta(days=1)), True)
                    for kind, first, last, tries in gaps if tries < GAP_TRIES]:
                while start <= stop:
                    end = min(stop, start + timedelta(days=sizes[kind] - 1))
                    windows.append((start, end, kind, old))
                    start = end + timedelta(days=1)
            windows.sort(key=lambda w: (w[0], w[1], w[2]))
            done, total = 0, len(windows)
            while windows:
                _check_cancel(cancel)
                start, end, kind, old = windows.pop(0)
                # A night starts the evening before. So sleep is asked from one day earlier, and stages of the night dated
                # on that day may be only its second half. A gap leaves that night out, replaces the nights dated inside
                # it, and only adds to the night after it, whose morning was read separately.
                again = kind == "sleep" and old
                before, after = ((start if again else since) - timedelta(days=1)).isoformat(), (end + timedelta(days=1)).isoformat()
                state.update(sleep_clear_from=start if again else since, sleep_keep={after if again else before},
                             stops={(_SLEEP, before): ""} if again else {})
                args = {"start": before if again else start.isoformat(), "end": after}
                if kind == "workouts":
                    tool = "get_workouts"
                    args.update(includeMetadata=False, includeRoutes=False)
                else:
                    tool = "get_health_metrics"
                    args.update(metrics="sleep_analysis" if kind == "sleep" else quantities,
                                interval="days", aggregate=kind != "sleep")
                envelope = call(tool, args)
                counts["windows"] += 1
                if isinstance(envelope, dict) and envelope.get("ok") is False:
                    raise _ServerError("Health Auto Export did not answer the request. "
                                       "Check that the app is open and its MCP server is running.")
                data = _unwrap(envelope)
                truncated = isinstance(envelope, dict) and envelope.get("truncated")
                if truncated and start < end:
                    middle = start + timedelta(days=(end - start).days // 2)
                    windows.extend(((start, middle, kind, old), (middle + timedelta(days=1), end, kind, old)))
                    windows.sort(key=lambda w: (w[0], w[1], w[2]))
                    total += 2
                elif truncated:
                    counts["windows_skipped"] += 1
                    warnings.append(f"{kind}: skipped request window {start}")
                elif data is None:
                    counts["windows_empty"] += 1
                    unread.append((start, end, kind))
                    warnings.append(f"{kind} {start} to {end}: no data in the reply")
                else:
                    readable_replies += 1
                    read.append((start, end, kind))
                    state["sync_kind"] = "metrics" if kind == "quantity" else kind
                    # The day before `since`: a night's summary replaces that source's night, stages only add to it.
                    state["sleep_summaries"] = {} if again else {before: _sleep_nights(data)[1].get(before, set())}
                    ingest_payload(samples, data, src.id, run_state=state, counts=counts, warnings=warnings, cancel=cancel)
                done += 1
                sources.update_progress(vault, run.id, {"windows_done": done, "windows_total": total})
            _check_cancel(cancel)
            warnings.extend(recompute_rollups(samples, preference))
            unreadable = [kind for kind, tally in counts["entries_by_kind"].items()
                          if tally["skipped"] > 0 and tally["parsed"] == 0]
            if unreadable:
                status = "failed"
                counts["unreadable_kinds"] = unreadable
                labels = {"metrics": "health metric", "sleep": "sleep", "workouts": "workout"}
                for kind in unreadable:
                    reasons = counts["skip_reasons"][kind]
                    main_reason = max(SKIP_REASONS, key=lambda code: reasons.get(code, 0))
                    warnings.append(f"Health Auto Export sent {labels[kind]} data that Caduceus cannot read "
                                    f"({SKIP_REASONS[main_reason]}), "
                                    "so none was imported. The next sync reads these days again.")
            if counts["windows_skipped"]:
                status = "failed"
                warnings.append(f"Health Auto Export replies for {counts['windows_skipped']} one-day requests "
                                "were too large to read; the next sync reads those days again.")
            if counts["windows_empty"] > 0 and readable_replies == 0:
                status = "failed"
                warnings.append("None of Health Auto Export's replies could be read, so nothing was imported. "
                                "The next sync reads these days again.")
            if status == "succeeded":
                # Not one entry in any reply says nothing about these days: ask for all of them again, however often.
                silent = not counts["metrics_ignored"] and not any(
                    sum(tally.values()) for tally in counts["entries_by_kind"].values())
                _remember_gaps(counts, warnings, gaps, unread + read if silent else unread,
                               {kind for *_, kind in read}, silent=silent)
    except _Cancelled:
        status = "cancelled"
    except PermissionError:
        status = "failed"
        denied = True
        warnings.append(f"Caduceus is not allowed to read the MCP server '{server}'. To allow it, add '{server}' "
                        "to plugins.entries.caduceus.mcp_allowlist in config.yaml, then run op=sync again.")
    except _ServerError as exc:
        status = "failed"
        warnings.append(str(exc))
    except Exception as exc:
        status = "failed"
        warnings.append(type(exc).__name__)
    sources.finish_import(vault, run.id, counts=counts, status=status, errors=warnings)
    if denied and counts["samples"] == 0 and counts["workouts"] == 0:
        # Denial leaves an unused vault empty. Other failures keep a receipt for the next sync.
        # This path creates no audit/search rows. Keep provenance if another run uses it.
        with write_txn(vault):
            other_run = vault.execute("SELECT 1 FROM import_run WHERE source_id=? AND id<>?",
                                      (src.id, run.id)).fetchone()
            if other_run is None:
                vault.execute("DELETE FROM import_run WHERE id=?", (run.id,))
                vault.execute("DELETE FROM source_artifact WHERE id=?", (src.id,))
    return ImportResult(status, run.id, src.id, counts, warnings)
