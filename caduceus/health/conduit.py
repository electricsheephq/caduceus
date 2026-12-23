"""Sync day buckets, sleep nights and workouts from Conduit's local Hermes tool."""
from __future__ import annotations

import json
from collections import Counter, deque
from contextvars import ContextVar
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
CONDUIT_PLUGIN = "conduit_push"  # the Conduit plugin that provides the conduit_health tool
_REREAD_DAYS = 62  # as EVA01: a phone may upload up to 60 days late, plus a day each way for time zones
_UNKNOWN_TOOL = "Unknown tool: conduit_health"  # Hermes's reply when no conduit_health tool is registered
_CTX = ContextVar("caduceus_conduit_ctx", default=None)
_ERRORS = {
    "missing": "Conduit is loaded, but its health tool is not available in this Hermes profile.",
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


def bind_context(ctx):
    """Name the plugin ctx for calls that do not pass one (the frozen 0.5.1 sync entry point)."""
    return _CTX.set(ctx)


def unbind_context(bound) -> None:
    _CTX.reset(bound)


def conduit_available(ctx=None) -> bool:
    """Whether the Conduit plugin is loaded and enabled in this Hermes profile."""
    ctx = _CTX.get() if ctx is None else ctx
    try:
        return ctx is not None and ctx.has_plugin(CONDUIT_PLUGIN) is True
    except Exception:
        return False


def dispatch_conduit(args: dict, *, session_id=None, ctx=None) -> dict | None:
    """Call conduit_health through Hermes's public plugin API (in this plugin's scope), passing the session so
    Conduit's own conversation access check still applies."""
    ctx = _CTX.get() if ctx is None else ctx
    if ctx is None:
        return None
    try:
        reply = ctx.dispatch_tool("conduit_health", args, session_id=session_id)
        if isinstance(reply, str):
            reply = json.loads(reply)
    except Exception:
        return None  # reply text and exception details may contain health data
    if not isinstance(reply, dict):
        return None
    if set(reply) == {"error"} and reply["error"] == _UNKNOWN_TOOL:
        return {"ok": False, "error": "missing"}  # the plugin is loaded, but its health tool is not registered
    return reply


def devices_for(overview):
    devices = overview.get("devices") if isinstance(overview, dict) and overview.get("ok") is True else None
    if not isinstance(devices, list):
        return []
    by_id = {device["id"]: device for device in devices if isinstance(device, dict)
             and isinstance(device.get("id"), str) and device["id"]}
    names = [device.get("name") for device in by_id.values()]
    counts = Counter(name for name in names if isinstance(name, str) and name.strip())
    labels = {}
    for device, name in zip(by_id.values(), names):
        key = device["id"]
        labels[key] = name if isinstance(name, str) and counts[name] == 1 else key[:8]
    # A short ID may itself be a device name or collide with another short ID.
    collisions = Counter(labels.values())
    taken = {name for name, count in collisions.items() if count == 1}
    for key, name in labels.items():
        if collisions[name] > 1:
            label = key
            while label in taken:
                label += f" ({key})"
            labels[key] = label
            taken.add(label)
    return [(device, f"Conduit ({labels[key]})") for key, device in by_id.items()]


def source_for(vault, device_id, label):
    return sources.virtual_source(vault, PARSER, device_id, label), device_id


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


def _sample(source_id, label, kind, unit, start, end, offset, day, key, *, value=None, text=None):
    return (source_id, kind, label, unit, _utc(start), _utc(end), int(offset.total_seconds() // 60),
            day, value, text, _key(key))


def _incomplete(sent):
    return bool(sent.get("error") or sent.get("partial"))


def _day_rows(entry, names, zone, device, source_id, label, counts, absent):
    day = _day(entry["date"])
    start = datetime.combine(day, time.min, zone)
    end = datetime.combine(day + timedelta(days=1), time.min, zone)
    for name in names:
        raw = entry.get(name)
        suffix, unit = _METRICS[name]
        kind = "HKQuantityTypeIdentifier" + suffix
        key = ["conduit", device, kind, entry["date"]]
        if raw is None:
            absent[_key(key)] = name in entry  # requested, but no value: sent as null, or left out
            continue
        if isinstance(raw, dict):
            raw = raw.get("avg")
        if raw is None:
            continue
        try:
            value = _number(raw)
        except _EntryError as exc:
            _skip_entry(counts, "metrics", exc.code)
            continue
        if name == "body_fat_percentage" and value > 1:
            value /= 100
        yield _sample(source_id, label, kind, unit, start, end, start.utcoffset(), entry["date"], key, value=value)


def _sleep_row(entry, zone, device, source_id, label):
    day = _day(entry["night_ending"])
    minutes = _number(entry["asleep"])
    key = ["conduit", device, "sleep", entry["night_ending"]]
    if minutes == 0:
        return None, _key(key)  # a valid in-bed-only night can correct an earlier sleep sample
    if not 0 < minutes <= 24 * 60:
        raise _EntryError("interval")
    raw_wake = entry.get("wake_time")
    if not raw_wake:
        wake = datetime.combine(day, time(12), zone)
    else:
        try:
            wake = datetime.fromisoformat(raw_wake)
        except ValueError:
            wake = _date(raw_wake)
        if wake.tzinfo is None:
            if len(raw_wake) <= 10:
                raise _EntryError("time")
            wake = wake.replace(tzinfo=zone)
    # Subtract elapsed time in UTC so a DST transition cannot shorten or lengthen the interval.
    start = wake.astimezone(timezone.utc) - timedelta(minutes=minutes)
    row = _sample(source_id, label, type_id("sleep_hours"), "h", start, wake, wake.utcoffset(), entry["night_ending"],
                  key, text="HKCategoryValueSleepAnalysisAsleepUnspecified")
    return row, None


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


def _ingest(samples, entries, action, names, zone, device, source_id, label, seen, counts, cancel, window):
    kind = _KINDS[action]
    tally = counts["entries_by_kind"][kind]
    rows = []
    delete_keys = set()
    for entry in entries:
        _check_cancel(cancel)
        if not isinstance(entry, dict):
            entry = {}
        try:
            if action == "daily":
                absent = {}
                day_rows = list(_day_rows(entry, names, zone, device, source_id, label, counts, absent))
                rows.extend(day_rows)
                unread = _incomplete(entry) or any(
                    isinstance(value, (dict, list)) for name, value in entry.items() if name not in _METRICS)
                if window and window[0] <= _day(entry["date"]) <= window[1] and not unread:
                    # A null says the phone has no value. A name left out says so only beside a value we did read.
                    delete_keys.update(key for key, sent in absent.items() if sent or day_rows)
                tally["parsed"] += len(day_rows)
                continue
            if action == "sleep":
                row, delete_key = _sleep_row(entry, zone, device, source_id, label)
                if delete_key is not None:
                    delete_keys.add(delete_key)
                    continue
            else:
                row = _workout_row(entry, device, source_id)
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            _skip_entry(counts, kind, exc.code if isinstance(exc, _EntryError) else "other")
            continue
        rows.append(row)
        tally["parsed"] += 1
    if action == "daily":
        delete_keys -= {row[-1] for row in rows}  # a value sent in the same reply wins
    if not rows and not delete_keys:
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
                "unit=excluded.unit, source_id=excluded.source_id, source_name=excluded.source_name", rows)
            seen.update(keys)
            counts["samples"] = len(seen)
            if delete_keys:
                deleted = samples.executemany(
                    "DELETE FROM sample WHERE provider='conduit' AND dedupe_key=?", ((key,) for key in delete_keys))
                counts["samples_deleted"] += deleted.rowcount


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


def _read_windows(call, samples, vault, run, device, label, names, zone, since, today, counts, warnings, cancel):
    requests = _requests(since, today, names)
    total, readable, unreadable, seen = len(requests), 0, set(), set()
    while requests:
        _check_cancel(cancel)
        start, end, action, batch = requests.popleft()
        args = {"action": action, "device": device, "from": start.isoformat(), "to": end.isoformat()}
        if action == "daily":
            args["metrics"] = batch
        reply = call(args)
        counts["windows"] += 1
        try:
            _check_reply(reply)
        except _ConduitError as exc:
            raise _ConduitError(f"{action} {start} to {end}: {exc}") from exc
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
            unreadable.add(action)
            warnings.append(f"{action}: skipped request window {start} to {end}")
        elif not isinstance(entries, list):
            counts["windows_empty"] += 1
            unreadable.add(action)
            warnings.append(f"{action} {start} to {end}: no data in the reply")
        else:
            readable += 1
            _ingest(samples, entries, action, batch, zone, device, run.source_id, label, seen, counts, cancel,
                    None if _incomplete(reply) else (start, end))
        sources.update_progress(vault, run.id, {"windows_done": counts["windows"], "windows_total": total})
    bad_kinds = {_KINDS[action] for action in unreadable}
    bad_kinds.update(kind for kind, tally in counts["entries_by_kind"].items() if tally["skipped"] and not tally["parsed"])
    if bad_kinds:
        counts["unreadable_kinds"] = sorted(bad_kinds)
        warnings.append("Conduit data could not be read for " + ", ".join(sorted(bad_kinds)) +
                        ". The next sync reads these days again.")
    if not readable and unreadable:
        warnings.append("None of Conduit's replies could be read. The next sync reads these days again.")
    return "failed" if bad_kinds else "succeeded"


def sync_conduit(call, samples, vault, *, backfill_days, today, preference=None, cancel=None,
                 device_id=None) -> ImportResult:
    overview = None if cancel is not None and cancel.is_set() else call({"action": "overview"})
    target = next(((device, label) for device, label in devices_for(overview)
                   if device_id is None or device["id"] == device_id), None)
    device, label = target if target is not None else ({}, "Conduit")
    device_id = device.get("id", "")
    src, _ = source_for(vault, device_id, label)
    run = sources.begin_run(vault, src, PARSER, PARSER_VERSION)
    counts = {**_counts(), "samples_deleted": 0, "windows": 0, "windows_skipped": 0, "windows_empty": 0,
              "entries_by_kind": {kind: {"parsed": 0, "skipped": 0} for kind in _KINDS.values()}}
    warnings = []
    try:
        with _run_lock(samples, vault, run.id, cancel, waiting_for="another health import or sync"):
            previous = vault.execute(
                "SELECT status,json_extract(counts_json,'$.since') FROM import_run "
                "WHERE source_id=? AND parser=? AND id<? "
                "ORDER BY id DESC LIMIT 1", (src.id, PARSER, run.id)).fetchone()
            recovering = previous is not None and previous[0] == "interrupted" and previous[1] is not None
            try:
                since = _sync_start(vault, run, PARSER, PARSER_VERSION, backfill_days, today, counts,
                                    first_retry_since=_first_retry_start(vault, device_id))
                last_success = vault.execute(
                    "SELECT json_extract(counts_json,'$.through') FROM import_run WHERE source_id=? AND parser=? "
                    "AND status='succeeded' ORDER BY id DESC LIMIT 1", (src.id, PARSER)).fetchone()
                if last_success is not None:
                    reread = date.fromisoformat(last_success[0]) - timedelta(
                        days=max(2, min(_REREAD_DAYS, backfill_days)))
                    since = max(min(since, reread), today - timedelta(days=3650))
                    counts["since"] = since.isoformat()
                    with write_txn(vault):  # an interrupted run keeps the start it actually used
                        vault.execute("UPDATE import_run SET counts_json=json_set(counts_json,'$.since',?) WHERE id=?",
                                      (counts["since"], run.id))
                _check_reply(overview)
                if not device:
                    raise _ConduitError("Conduit's overview could not be read. The next sync reads these days again.")
                try:
                    zone = ZoneInfo(device.get("time_zone"))
                except (ValueError, TypeError, ZoneInfoNotFoundError):
                    zone = timezone.utc
                    warnings.append("Conduit's device time zone is unknown. Used UTC for local day boundaries.")
                metrics = device.get("metrics")
                names = [name for name in _METRICS if isinstance(metrics, dict) and name in metrics]
                status = _read_windows(call, samples, vault, run, device_id, label, names, zone, since, today,
                                       counts, warnings, cancel)
                if status == "succeeded" and last_success is None and not any(
                        tally["parsed"] for tally in counts["entries_by_kind"].values()):
                    status = "failed"  # nothing in Conduit yet: keep these days for the next sync
                    warnings.append("Conduit has no health data for these days yet. The next sync reads them again.")
            except _Cancelled:
                raise
            except _ConduitError as exc:
                status = "failed"
                warnings.append(str(exc))
            except (InterruptedError, KeyboardInterrupt):
                status = "interrupted"
                warnings.append("Conduit sync was interrupted. The next sync reads these days again.")
            except Exception as exc:
                status = "failed"
                warnings.append(f"{type(exc).__name__}: Conduit sync failed")
            _check_cancel(cancel)
            if status == "succeeded" or counts["samples"] or counts["samples_deleted"] or counts["workouts"] or recovering:
                warnings.extend(recompute_rollups(samples, preference))
    except _Cancelled:
        status = "cancelled"
    except Exception as exc:
        status = "failed"
        warnings.append(f"{type(exc).__name__}: Conduit sync failed")
    sources.finish_import(vault, run.id, counts=counts, status=status, errors=warnings)
    return ImportResult(status, run.id, src.id, counts, warnings)
