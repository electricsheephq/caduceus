"""Sync day buckets, sleep nights and workouts from EVA01 Connect's local Hermes tool."""
from __future__ import annotations

import json
import os
from collections import Counter, deque
from contextvars import ContextVar
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..core import sources
from ..core.contracts import ImportResult
from ..core.db import write_txn
from .apple import _key
from .conduit import _METRICS, _day, _sample, _skip_entry
from .hae import (
    _Cancelled,
    _check_cancel,
    _counts,
    _date,
    _EntryError,
    _number,
    _run_lock,
    _sync_start,
    _utc,
)
from .trends import recompute_rollups, type_id

PARSER = "eva01_sync"
PARSER_VERSION = "1"
MISSING = "EVA01 Connect (eva-pocket) is not installed in this Hermes profile."
EVA01_PLUGIN = "eva-pocket"
_UNKNOWN_TOOL = "Unknown tool: eva01_health"
_CTX = ContextVar("caduceus_eva01_ctx", default=None)
_ERRORS = {
    "missing": "EVA01 Connect is loaded, but its health tool is not available in this Hermes profile.",
    "subagent": "EVA01 Connect shares health data only with the main conversation. Run the sync there.",
    "nothing_shared": "EVA01 Connect has no health data synced yet. Open EVA01 Connect on your iPhone to sync.",
}
_REPLY_KEYS = {"daily": "days", "sleep": "nights", "workouts": "workouts"}
_KINDS = {"daily": "metrics", "sleep": "sleep", "workouts": "workouts"}
# Rows the bridge returns at most per request (pocket/device_store.py); a reply at the cap may be cut short.
_CAPS = {"daily": 400, "sleep": 400, "workouts": 500}
# EVA01 Connect uploads at most its last 60 days at once (HealthCollector: min(days, 60)), so anything that reaches the
# bridge after a successful sync is dated at most 60 days before that sync's last day. Later syncs therefore read again
# from this many days before it (one day of slack each way for time zones), or eva01_backfill_days if that is shorter;
# upserts make the re-read idempotent. If the app ever uploads more than 60 days at once (the bridge accepts 90),
# raise this to match.
_REREAD_DAYS = 62
# Daily totals; every other metric is a daily summary (average).
_CUMULATIVE = frozenset({"steps", "distance_walking_running", "distance_cycling", "active_energy", "exercise_time",
                         "stand_time", "flights_climbed"})
_LIMIT = 1e9  # no real daily value comes near this; larger finite values would overflow rollup sums


def bind_context(ctx):
    return _CTX.set(ctx)


def unbind_context(bound) -> None:
    _CTX.reset(bound)


def eva01_available(ctx=None) -> bool:
    """Whether the eva-pocket plugin providing eva01_health is loaded in this profile."""
    ctx = _CTX.get() if ctx is None else ctx
    try:
        return ctx is not None and ctx.has_plugin(EVA01_PLUGIN) is True
    except Exception:
        return False


def dispatch_eva01(args: dict, *, session_id=None, ctx=None) -> dict | None:
    """Call eva01_health through Hermes's public plugin API, preserving session_id for main-chat gating."""
    ctx = _CTX.get() if ctx is None else ctx
    if ctx is None:
        return None
    try:
        reply = ctx.dispatch_tool("eva01_health", args, session_id=session_id)
        if isinstance(reply, str):
            reply = json.loads(reply)
    except Exception:
        return None
    if not isinstance(reply, dict):
        return None
    if set(reply) == {"error"} and reply["error"] == _UNKNOWN_TOOL:
        return {"ok": False, "error": "missing"}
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
    collisions = Counter(labels.values())
    taken = {name for name, count in collisions.items() if count == 1}
    for key, name in labels.items():
        if collisions[name] > 1:
            label = key
            while label in taken:
                label += f" ({key})"
            labels[key] = label
            taken.add(label)
    return [(device, f"EVA01 ({labels[key]})") for key, device in by_id.items()]


def source_for(vault, device_id, label):
    return sources.virtual_source(vault, PARSER, device_id, label), device_id


def _first_retry_start(vault, device_id, source_id):
    if not device_id:
        return None
    unidentified = sources.find_virtual_source(vault, PARSER, "")
    if unidentified is None:
        return None
    row = vault.execute(
        "SELECT json_extract(counts_json,'$.since') FROM import_run WHERE source_id=? AND parser=? "
        "AND json_extract(counts_json,'$.since') IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM import_run WHERE source_id=? AND parser=? AND status='succeeded') "
        "ORDER BY id DESC LIMIT 1", (unidentified.id, PARSER, source_id, PARSER)).fetchone()
    return date.fromisoformat(row[0]) if row is not None else None


class _Eva01Error(Exception):
    pass


def _check_reply(reply):
    if isinstance(reply, dict) and reply.get("ok") is False:
        error = reply.get("error")
        if isinstance(error, str) and error in _ERRORS:
            raise _Eva01Error(_ERRORS[error])


def _reject(counts, code):
    """A well-formed value Caduceus can't use (unit, range, no statistic): reported, never retried."""
    counts["entries_skipped"] += 1
    counts["values_rejected"] += 1
    reasons = counts["skip_reasons"]["metrics"]
    reasons[code] = reasons.get(code, 0) + 1


def _day_rows(entry, names, zone, device, source_id, label, counts):
    day = _day(entry["date"])
    start = datetime.combine(day, time.min, zone)
    end = datetime.combine(day + timedelta(days=1), time.min, zone)
    # Accept both EVA01 nested {"date": ..., "metrics": {...}} and flat Conduit dict shape.
    bucket = entry.get("metrics") if isinstance(entry.get("metrics"), dict) else entry
    for name in names:
        raw = bucket.get(name)
        suffix, unit = _METRICS[name]
        if isinstance(raw, dict):
            declared = raw.get("unit")
            if declared is not None and declared != unit:
                _reject(counts, "unit")
                continue
            order = ("sum", "latest") if name in _CUMULATIVE else ("avg", "latest")
            raw = next((raw[key] for key in order if raw.get(key) is not None), None)
            if raw is None:
                _reject(counts, "no_value")
                continue
        if raw is None:
            continue
        try:
            value = _number(raw)
        except _EntryError as exc:
            _skip_entry(counts, "metrics", exc.code)
            continue
        if not -_LIMIT <= value <= _LIMIT:
            _reject(counts, "range")
            continue
        if name in ("body_fat_percentage", "oxygen_saturation") and value > 1:
            value /= 100  # stored as a fraction, like the Apple Health export
        kind = "HKQuantityTypeIdentifier" + suffix
        yield _sample(source_id, label, kind, unit, start, end, start.utcoffset(), entry["date"],
                      ["eva01", device, kind, entry["date"]], value=value)


def _sleep_row(entry, zone, device, source_id, label):
    night_str = entry.get("night_ending") or entry.get("date")
    if not isinstance(night_str, str):
        raise _EntryError("time")
    day = _day(night_str)
    raw_asleep = entry["asleep"] if "asleep" in entry else entry.get("asleep_min")
    minutes = _number(raw_asleep)
    key = ["eva01", device, "sleep", night_str]
    if minutes == 0:
        return None, _key(key)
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
        wake = wake.astimezone(zone)  # the app sends UTC; store the phone's own offset
    start = wake.astimezone(timezone.utc) - timedelta(minutes=minutes)
    row = _sample(source_id, label, type_id("sleep_hours"), "h", start, wake, wake.utcoffset(), night_str,
                  key, text="HKCategoryValueSleepAnalysisAsleepUnspecified")
    return row, None


def _workout_row(entry, zone, device, source_id):
    if "start" in entry and "end" in entry:
        start, end = _date(entry["start"]), _date(entry["end"])
    elif isinstance(entry.get("date"), str) and "duration_min" in entry:
        day = _day(entry["date"])
        dur = _number(entry["duration_min"])
        if dur <= 0:
            raise _EntryError("interval")
        start = datetime.combine(day, time(12), zone)
        end = start + timedelta(minutes=dur)
    else:
        raise _EntryError("time")
    if end < start:
        raise _EntryError("interval")
    name = entry.get("activity") or entry.get("type") or "workout"
    source = entry.get("source") or "EVA01"
    if not isinstance(name, str) or not isinstance(source, str):
        raise _EntryError("source")
    stats = {key: _number(value) for key, value in entry.items() if type(value) in (int, float)}
    first, last = _utc(start), _utc(end)
    entry_id = entry.get("id")
    if isinstance(entry_id, str) and entry_id:
        key_parts = ["eva01", "workout", device, entry_id]  # the bridge replaces a workout by device and id
    else:
        key_parts = ["eva01", "workout", device, name, first, last]
    return (source_id, name, source, first, last, (end - start).total_seconds(), "s",
            json.dumps(stats, sort_keys=True), _key(key_parts))


def _ingest(samples, entries, action, names, zone, device, source_id, label, seen, counts, cancel):
    """Store one window's entries; return how many entries were parsed and skipped in it."""
    kind = _KINDS[action]
    tally = counts["entries_by_kind"][kind]
    parsed_before, skipped_before, rejected_before = tally["parsed"], tally["skipped"], counts["values_rejected"]
    rows = []
    delete_keys = set()
    for entry in entries:
        _check_cancel(cancel)
        if not isinstance(entry, dict):
            entry = {}
        try:
            if action == "daily":
                day_rows = list(_day_rows(entry, names, zone, device, source_id, label, counts))
                rows.extend(day_rows)
                tally["parsed"] += len(day_rows)
                continue
            if action == "sleep":
                row, delete_key = _sleep_row(entry, zone, device, source_id, label)
                if delete_key is not None:
                    delete_keys.add(delete_key)
                    tally["parsed"] += 1  # a cleared night is a handled entry
                    continue
            else:
                row = _workout_row(entry, zone, device, source_id)
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            _skip_entry(counts, kind, exc.code if isinstance(exc, _EntryError) else "other")
            continue
        rows.append(row)
        tally["parsed"] += 1
    # A rejected value was read and handled: only a window of nothing but structural skips is unreadable.
    window = (tally["parsed"] - parsed_before + counts["values_rejected"] - rejected_before,
              tally["skipped"] - skipped_before)
    if not rows and not delete_keys:
        return window
    _check_cancel(cancel)
    with write_txn(samples):
        if action == "workouts":
            counts["workouts"] += sum(
                samples.execute("SELECT 1 FROM workout WHERE dedupe_key=?", (row[-1],)).fetchone() is None
                for row in {row[-1]: row for row in rows}.values())
            samples.executemany(
                "INSERT INTO workout(source_id,type,source_name,start_utc,end_utc,duration,"
                "duration_unit,statistics_json,dedupe_key) VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(dedupe_key) DO UPDATE SET source_id=excluded.source_id, type=excluded.type, "
                "source_name=excluded.source_name, start_utc=excluded.start_utc, end_utc=excluded.end_utc, "
                "duration=excluded.duration, duration_unit=excluded.duration_unit, "
                "statistics_json=excluded.statistics_json", rows)
        else:
            keys = {row[-1] for row in rows} - seen
            counts["samples_replaced"] += sum(
                samples.execute("SELECT 1 FROM sample WHERE dedupe_key=?", (key,)).fetchone() is not None
                for key in keys)
            samples.executemany(
                "INSERT INTO sample(source_id,type,source_name,unit,start_utc,end_utc,tz_offset_min,local_day,"
                "value,value_text,dedupe_key,provider) VALUES (?,?,?,?,?,?,?,?,?,?,?,'eva01') "
                "ON CONFLICT(dedupe_key) DO UPDATE SET value=excluded.value, value_text=excluded.value_text, "
                "start_utc=excluded.start_utc, end_utc=excluded.end_utc, tz_offset_min=excluded.tz_offset_min, "
                "unit=excluded.unit, source_id=excluded.source_id, source_name=excluded.source_name", rows)
            seen.update(keys)
            counts["samples"] = len(seen)
            if delete_keys:
                deleted = samples.executemany(
                    "DELETE FROM sample WHERE provider='eva01' AND dedupe_key=?", ((key,) for key in delete_keys))
                counts["samples_deleted"] += deleted.rowcount
    return window


def _requests(since, through):
    requests = deque()
    while since <= through:
        end = min(through, since + timedelta(days=91))
        for action in ("daily", "sleep", "workouts"):
            requests.append((since, end, action))
        since = end + timedelta(days=1)
    return requests


def _read_windows(call, samples, vault, run, device, label, names, zone, since, today, counts, warnings, cancel):
    requests = _requests(since, today)
    total, readable, unreadable, seen = len(requests), 0, set(), set()
    while requests:
        _check_cancel(cancel)
        start, end, action = requests.popleft()
        args = {
            "kind": action,
            "device_id": device,
            "start_date": start.isoformat(),
            "end_date": (end + timedelta(days=1)).isoformat(),
        }
        reply = call(args)
        counts["windows"] += 1
        try:
            _check_reply(reply)
        except _Eva01Error as exc:
            raise _Eva01Error(f"{action} {start} to {end}: {exc}") from exc
        ok = isinstance(reply, dict) and reply.get("ok") is True
        entries = reply.get(_REPLY_KEYS[action]) if ok else None
        if not isinstance(entries, list):
            counts["windows_empty"] += 1
            unreadable.add(action)
            warnings.append(f"{action} {start} to {end}: no data in the reply")
        elif len(entries) >= _CAPS[action] and start < end:
            middle = start + (end - start) // 2  # the bridge may have cut this reply short: read each half
            requests.appendleft((middle + timedelta(days=1), end, action))
            requests.appendleft((start, middle, action))
            total += 2  # the capped request already counts as done; its two halves are new requests
            counts["windows_split"] += 1
        else:
            readable += 1
            counts["entries_read"] += len(entries)
            parsed, skipped = _ingest(samples, entries, action, names, zone, device, run.source_id, label, seen,
                                      counts, cancel)
            if skipped and not parsed or len(entries) >= _CAPS[action]:
                unreadable.add(action)
        sources.update_progress(vault, run.id, {"windows_done": counts["windows"], "windows_total": total})
    bad_kinds = {_KINDS[action] for action in unreadable}
    if bad_kinds:
        counts["unreadable_kinds"] = sorted(bad_kinds)
        warnings.append("EVA01 data could not be read for " + ", ".join(sorted(bad_kinds)) +
                        ". The next sync reads these days again.")
    if not readable and unreadable:
        warnings.append("None of EVA01's replies could be read. The next sync reads these days again.")
    return "failed" if bad_kinds else "succeeded"


def _profile_timezone():
    tz_env = os.environ.get("TZ", "").strip()
    if tz_env:
        try:
            return ZoneInfo(tz_env)
        except (ValueError, ZoneInfoNotFoundError):
            pass
    target = os.path.realpath("/etc/localtime")  # e.g. .../zoneinfo/Area/City: keeps DST rules for a backfill
    if "/zoneinfo/" in target:
        try:
            return ZoneInfo(target.split("/zoneinfo/", 1)[1])
        except (ValueError, ZoneInfoNotFoundError):
            pass
    local_tz = datetime.now().astimezone().tzinfo
    return local_tz if local_tz is not None else timezone.utc


def sync_eva01(call, samples, vault, *, backfill_days, today, preference=None, cancel=None,
               device_id=None) -> ImportResult:
    overview = None if cancel is not None and cancel.is_set() else call({"kind": "overview"})
    target = next(((device, label) for device, label in devices_for(overview)
                   if device_id is None or device["id"] == device_id), None)
    device, label = target if target is not None else ({}, "EVA01")
    device_id = device.get("id", "")
    src, _ = source_for(vault, device_id, label)
    run = sources.begin_run(vault, src, PARSER, PARSER_VERSION)
    counts = {**_counts(), "samples_deleted": 0, "windows": 0, "windows_skipped": 0, "windows_empty": 0,
              "windows_split": 0, "entries_read": 0, "values_rejected": 0,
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
                                    first_retry_since=_first_retry_start(vault, device_id, src.id))
                last_success = vault.execute(
                    "SELECT json_extract(counts_json,'$.through') FROM import_run WHERE source_id=? AND parser=? "
                    "AND status='succeeded' AND id<? ORDER BY id DESC LIMIT 1", (src.id, PARSER, run.id)).fetchone()
                synced_before = last_success is not None
                if synced_before and last_success[0]:
                    # Anchored on the last success, not on today: the same start after a failed or skipped day.
                    reread = date.fromisoformat(last_success[0]) - timedelta(days=min(_REREAD_DAYS, backfill_days))
                    since = max(min(since, reread), today - timedelta(days=3650))
                counts["since"] = since.isoformat()
                with write_txn(vault):  # an interrupted run keeps the start it actually used
                    vault.execute("UPDATE import_run SET counts_json=json_set(counts_json,'$.since',?) WHERE id=?",
                                  (counts["since"], run.id))
                _check_reply(overview)
                if not device:
                    raise _Eva01Error("EVA01's overview could not be read. The next sync reads these days again.")
                try:
                    tz_name = device.get("time_zone")
                    if not isinstance(tz_name, str) or not tz_name:
                        raise TypeError("missing timezone")
                    zone = ZoneInfo(tz_name)
                except (ValueError, TypeError, ZoneInfoNotFoundError):
                    zone = _profile_timezone()
                    warnings.append("EVA01's device time zone is unknown. Used profile local time zone for day boundaries.")
                names = list(_METRICS)
                status = _read_windows(call, samples, vault, run, device_id, label, names, zone, since, today,
                                       counts, warnings, cancel)
                if status == "succeeded" and not synced_before and not counts["entries_read"]:
                    status = "failed"  # nothing on the bridge yet: keep these days for the next sync
                    warnings.append("EVA01 Connect has no health data for these days yet. The next sync reads them "
                                    "again.")
            except _Cancelled:
                raise
            except _Eva01Error as exc:
                status = "failed"
                warnings.append(str(exc))
            except (InterruptedError, KeyboardInterrupt):
                status = "interrupted"
                warnings.append("EVA01 sync was interrupted. The next sync reads these days again.")
            except Exception as exc:
                status = "failed"
                warnings.append(f"{type(exc).__name__}: EVA01 sync failed")
            _check_cancel(cancel)
            if status == "succeeded" or counts["samples"] or counts["samples_deleted"] or counts["workouts"] or recovering:
                warnings.extend(recompute_rollups(samples, preference))
    except _Cancelled:
        status = "cancelled"
    except Exception as exc:
        status = "failed"
        warnings.append(f"{type(exc).__name__}: EVA01 sync failed")
    sources.finish_import(vault, run.id, counts=counts, status=status, errors=warnings)
    return ImportResult(status, run.id, src.id, counts, warnings)
