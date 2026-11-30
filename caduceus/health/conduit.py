"""Sync day buckets, sleep nights and workouts from Conduit's local Hermes tool."""
from __future__ import annotations

import json
from collections import deque
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..core import sources
from ..core.contracts import ImportResult
from ..core.db import write_txn
from .apple import _key
from .hae import (_Cancelled, _EntryError, _check_cancel, _counts, _date, _number, _run_lock, _sync_start, _utc)
from .trends import recompute_rollups, type_id

PARSER = "conduit_sync"
PARSER_VERSION = "1"
MISSING = "Conduit is not installed in this Hermes profile."
_ERRORS = {
    "subagent": "Conduit shares health data only with the main conversation. Run the sync there.",
    "nothing_shared": "Conduit has no health data shared with this Hermes profile. "
                      "Turn it on in Conduit's Health settings on the phone.",
}
_METRICS = {
    "steps": ("StepCount", "count"),
    "distance_walking_running": ("DistanceWalkingRunning", "m"),
    "distance_cycling": ("DistanceCycling", "m"),
    "active_energy": ("ActiveEnergyBurned", "kcal"),
    "exercise_time": ("AppleExerciseTime", "min"),
    "stand_time": ("AppleStandTime", "min"),
    "flights_climbed": ("FlightsClimbed", "count"),
    "heart_rate": ("HeartRate", "count/min"),
    "resting_heart_rate": ("RestingHeartRate", "count/min"),
    "walking_heart_rate_average": ("WalkingHeartRateAverage", "count/min"),
    "heart_rate_variability": ("HeartRateVariabilitySDNN", "ms"),
    "oxygen_saturation": ("OxygenSaturation", "%"),
    "respiratory_rate": ("RespiratoryRate", "count/min"),
    "blood_pressure_systolic": ("BloodPressureSystolic", "mmHg"),
    "blood_pressure_diastolic": ("BloodPressureDiastolic", "mmHg"),
    "wrist_temperature": ("AppleSleepingWristTemperature", "degC"),
    "body_mass": ("BodyMass", "kg"),
    "body_fat_percentage": ("BodyFatPercentage", "%"),
    "height": ("Height", "m"),
    "vo2_max": ("VO2Max", "mL/min·kg"),
    "walking_speed": ("WalkingSpeed", "m/s"),
    "six_minute_walk_distance": ("SixMinuteWalkTestDistance", "m"),
}
_REPLY_KEYS = {"daily": "days", "sleep": "nights", "workouts": "workouts"}
_KINDS = {"daily": "metrics", "sleep": "sleep", "workouts": "workouts"}


def _registry():
    try:
        from tools.registry import registry
    except Exception:
        return None
    return registry if registry.get_entry("conduit_health") is not None else None


def conduit_available() -> bool:
    return _registry() is not None


def dispatch_conduit(args: dict, *, session_id=None) -> dict | None:
    """Call conduit_health in-process, preserving its conversation access check."""
    registry = _registry()
    if registry is None:
        return None
    try:
        reply = registry.dispatch("conduit_health", args, session_id=session_id)
        if isinstance(reply, str):
            reply = json.loads(reply)
    except Exception:
        return None  # reply text and exception details may contain health data
    return reply if isinstance(reply, dict) else None


def _device(overview):
    devices = overview.get("devices") if isinstance(overview, dict) and overview.get("ok") is True else None
    if isinstance(devices, list) and devices and isinstance(devices[0], dict):
        device = devices[0]
        if isinstance(device.get("id"), str) and device["id"]:
            return device
    return None


def source_for(vault, overview):
    device = _device(overview)
    if device is None:
        # Keep failed overview receipts even when Conduit supplies no device identity.
        return sources.virtual_source(vault, PARSER, "", "Conduit"), ""
    name = device.get("name")
    label = f"Conduit ({name})" if isinstance(name, str) and name else "Conduit"
    return sources.virtual_source(vault, PARSER, device["id"], label), device["id"]


def _first_retry_start(vault, device_id):
    """Keep the initial backfill if a failed overview did not identify its device."""
    if not device_id:
        return None  # the unidentified source's own watermark already applies
    unidentified = sources.find_virtual_source(vault, PARSER, "")
    if unidentified is None:
        return None
    row = vault.execute(
        "SELECT json_extract(counts_json,'$.since') FROM import_run WHERE source_id=? AND parser=? "
        "AND json_extract(counts_json,'$.since') IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM import_run WHERE parser=? AND status='succeeded') "
        "ORDER BY id DESC LIMIT 1", (unidentified.id, PARSER, PARSER)).fetchone()
    return date.fromisoformat(row[0]) if row is not None else None


class _ConduitError(Exception):
    pass


def _check_reply(reply):
    if isinstance(reply, dict) and reply.get("ok") is False:
        error = reply.get("error")
        if isinstance(error, str) and error in _ERRORS:
            raise _ConduitError(_ERRORS[error])


def _day(text):
    day = date.fromisoformat(text)
    if day.isoformat() != text:
        raise _EntryError("time")
    return day


def _sample(source_id, kind, unit, start, end, offset, day, key, *, value=None, text=None):
    return (source_id, kind, "Conduit", unit, _utc(start), _utc(end), int(offset.total_seconds() // 60),
            day, value, text, _key(key))


def _day_rows(entry, names, zone, device, source_id, counts):
    day = _day(entry["date"])
    start = datetime.combine(day, time.min, zone)
    end = datetime.combine(day + timedelta(days=1), time.min, zone)
    for name in names:
        raw = entry.get(name)
        if isinstance(raw, dict):
            raw = raw.get("avg")
        if raw is None:
            continue
        try:
            value = _number(raw)
        except _EntryError as exc:
            _skip_entry(counts, "metrics", exc.code)
            continue
        suffix, unit = _METRICS[name]
        if name == "body_fat_percentage" and value > 1:
            value /= 100
        kind = "HKQuantityTypeIdentifier" + suffix
        yield _sample(source_id, kind, unit, start, end, start.utcoffset(), entry["date"],
                      ["conduit", device, kind, entry["date"]], value=value)


def _sleep_row(entry, zone, device, source_id):
    day = _day(entry["night_ending"])
    minutes = _number(entry["asleep"])
    if minutes == 0:
        return None  # an in-bed-only night (iPhone without a watch or ring) is valid but holds no sleep
    if not 0 < minutes <= 24 * 60:
        raise _EntryError("interval")
    wake = _date(entry["wake_time"]) if entry.get("wake_time") else datetime.combine(day, time(12), zone)
    # Subtract elapsed time in UTC so a DST transition cannot shorten or lengthen the interval.
    start = wake.astimezone(timezone.utc) - timedelta(minutes=minutes)
    return _sample(source_id, type_id("sleep_hours"), "h", start, wake, wake.utcoffset(), entry["night_ending"],
                   ["conduit", device, "sleep", entry["night_ending"]],
                   text="HKCategoryValueSleepAnalysisAsleepUnspecified")


def _workout_row(entry, device, source_id):
    start, end = _date(entry["start"]), _date(entry["end"])
    if end < start:
        raise _EntryError("interval")
    name, source = entry.get("activity") or "workout", entry.get("source") or "Conduit"
    if not isinstance(name, str) or not isinstance(source, str):
        raise _EntryError("source")
    stats = {key: _number(value) for key, value in entry.items() if type(value) in (int, float)}
    first, last = _utc(start), _utc(end)
    return (source_id, name, source, first, last, (end - start).total_seconds(), "s",
            json.dumps(stats, sort_keys=True), _key(["conduit", "workout", device, name, first, last]))


def _ingest(samples, entries, action, names, zone, device, source_id, seen, counts, cancel):
    kind = _KINDS[action]
    tally = counts["entries_by_kind"][kind]
    rows = []
    for entry in entries:
        _check_cancel(cancel)
        if not isinstance(entry, dict):
            entry = {}
        try:
            if action == "daily":
                day_rows = list(_day_rows(entry, names, zone, device, source_id, counts))
                rows.extend(day_rows)
                tally["parsed"] += len(day_rows)
                continue
            row = (_sleep_row(entry, zone, device, source_id) if action == "sleep"
                   else _workout_row(entry, device, source_id))
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            _skip_entry(counts, kind, exc.code if isinstance(exc, _EntryError) else "other")
            continue
        if row is None:
            continue
        rows.append(row)
        tally["parsed"] += 1
    if not rows:
        return
    _check_cancel(cancel)
    with write_txn(samples):
        if action == "workouts":
            before = samples.total_changes
            samples.executemany(
                "INSERT OR IGNORE INTO workout(source_id,type,source_name,start_utc,end_utc,duration,"
                "duration_unit,statistics_json,dedupe_key) VALUES (?,?,?,?,?,?,?,?,?)", rows)
            counts["workouts"] += samples.total_changes - before
        else:
            keys = {row[-1] for row in rows} - seen
            counts["samples_replaced"] += sum(
                samples.execute("SELECT 1 FROM sample WHERE dedupe_key=?", (key,)).fetchone() is not None
                for key in keys)
            samples.executemany(
                "INSERT INTO sample(source_id,type,source_name,unit,start_utc,end_utc,tz_offset_min,local_day,"
                "value,value_text,dedupe_key,provider) VALUES (?,?,?,?,?,?,?,?,?,?,?,'conduit') "
                "ON CONFLICT(dedupe_key) DO UPDATE SET value=excluded.value, value_text=excluded.value_text, "
                "start_utc=excluded.start_utc, end_utc=excluded.end_utc, tz_offset_min=excluded.tz_offset_min, "
                "unit=excluded.unit, source_id=excluded.source_id", rows)
            seen.update(keys)
            counts["samples"] = len(seen)


def _skip_entry(counts, kind, code):
    counts["entries_skipped"] += 1
    counts["entries_by_kind"][kind]["skipped"] += 1
    reasons = counts["skip_reasons"][kind]
    reasons[code] = reasons.get(code, 0) + 1


def _requests(since, through, names):
    batches = [names[i:i + 8] for i in range(0, len(names), 8)]
    requests = deque()
    while since <= through:
        end = min(through, since + timedelta(days=91))
        requests.extend((since, end, "daily", batch) for batch in batches)
        requests.extend((since, end, action, []) for action in ("sleep", "workouts"))
        since = end + timedelta(days=1)
    return requests


def _read_windows(call, samples, vault, run, device, names, zone, since, today, counts, warnings, cancel):
    requests = _requests(since, today, names)
    total, readable, unreadable, seen = len(requests), set(), set(), set()
    while requests:
        _check_cancel(cancel)
        start, end, action, batch = requests.popleft()
        args = {"action": action, "from": start.isoformat(), "to": end.isoformat()}
        if action == "daily":
            args["metrics"] = batch
        reply = call(args)
        counts["windows"] += 1
        _check_reply(reply)
        ok = isinstance(reply, dict) and reply.get("ok") is True
        entries = reply.get(_REPLY_KEYS[action]) if ok else None
        truncated = ok and reply.get("truncated") is True
        if truncated and action == "workouts" and start < end:
            middle = start + (end - start) // 2
            requests.appendleft((middle + timedelta(days=1), end, action, batch))
            requests.appendleft((start, middle, action, batch))
            total += 2
        elif truncated:
            counts["windows_skipped"] += 1
            warnings.append(f"{action}: skipped request window {start} to {end}")
        elif not isinstance(entries, list):
            counts["windows_empty"] += 1
            unreadable.add(action)
            warnings.append(f"{action} {start} to {end}: no data in the reply")
        else:
            readable.add(action)
            _ingest(samples, entries, action, batch, zone, device, run.source_id, seen, counts, cancel)
        sources.update_progress(vault, run.id, {"windows_done": counts["windows"], "windows_total": total})
    bad_kinds = {_KINDS[action] for action in unreadable - readable}
    bad_kinds.update(kind for kind, tally in counts["entries_by_kind"].items() if tally["skipped"] and not tally["parsed"])
    if bad_kinds:
        counts["unreadable_kinds"] = sorted(bad_kinds)
        warnings.append("Conduit data could not be read for " + ", ".join(sorted(bad_kinds)) +
                        ". The next sync reads these days again.")
    if not readable and unreadable:
        warnings.append("None of Conduit's replies could be read. The next sync reads these days again.")
    return "failed" if bad_kinds or counts["windows_skipped"] else "succeeded"


def sync_conduit(call, samples, vault, *, backfill_days, today, preference=None, cancel=None) -> ImportResult:
    overview = None if cancel is not None and cancel.is_set() else call({"action": "overview"})
    src, device_id = source_for(vault, overview)
    run = sources.begin_run(vault, src, PARSER, PARSER_VERSION)
    counts = {**_counts(), "windows": 0, "windows_skipped": 0, "windows_empty": 0,
              "entries_by_kind": {kind: {"parsed": 0, "skipped": 0} for kind in _KINDS.values()}}
    warnings = []
    try:
        with _run_lock(samples, vault, run.id, cancel, waiting_for="another health import or sync"):
            since = _sync_start(vault, run, PARSER, PARSER_VERSION, backfill_days, today, counts,
                                first_retry_since=_first_retry_start(vault, device_id))
            _check_reply(overview)
            device = _device(overview)
            if device is None:
                raise _ConduitError("Conduit's overview could not be read. The next sync reads these days again.")
            try:
                zone = ZoneInfo(device.get("time_zone"))
            except (ValueError, TypeError, ZoneInfoNotFoundError):
                zone = timezone.utc
                warnings.append("Conduit's device time zone is unknown. Used UTC for local day boundaries.")
            metrics = device.get("metrics")
            names = [name for name in _METRICS if isinstance(metrics, dict) and name in metrics]
            status = _read_windows(call, samples, vault, run, device_id, names, zone, since, today, counts, warnings,
                                   cancel)
            _check_cancel(cancel)
            warnings.extend(recompute_rollups(samples, preference))
    except _Cancelled:
        status = "cancelled"
    except _ConduitError as exc:
        status = "failed"
        warnings.append(str(exc))
    except Exception as exc:
        status = "failed"
        warnings.append(f"{type(exc).__name__}: Conduit sync failed")
    sources.finish_import(vault, run.id, counts=counts, status=status, errors=warnings)
    return ImportResult(status, run.id, src.id, counts, warnings)
