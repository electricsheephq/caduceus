"""Phone-app reading engine for day buckets, sleep nights and workouts."""
from __future__ import annotations

import json
import os
from collections import Counter, deque
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..core import sources
from ..core.contracts import ImportResult, SourceKind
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

CONTRACT = "caduceus-phone/1"
PARSER = SourceKind.PHONE_SYNC.value
_ERRORS = {
    "unauthorized": "This conversation is not authorized by the phone app.",
    "nothing_shared": "The phone app has not shared health data yet.",
    "unknown_device": "The phone app no longer recognizes this device.",
    "temporarily_unavailable": "The phone app is temporarily unavailable. Try again on the next sync.",
}
_PERCENTAGES = {"body_fat_percentage", "oxygen_saturation"}

@dataclass(frozen=True)
class PhoneAppSpec:
    """App identity and settings for the generic or EVA01 protocol."""

    parser: str
    parser_version: str
    provider: str  # Also the prefix for legacy dedupe keys.
    label: str
    name: str
    errors: Mapping[str, str]
    reply_keys: Mapping[str, str]
    kinds: Mapping[str, str]
    caps: Mapping[str, int]
    reread_days: int
    cumulative: frozenset[str]
    limit: float
    legacy: bool = True
    plugin: str = ""
    tool: str = ""

    def device_key(self, device_id):
        if self.legacy:
            return device_id
        return json.dumps((self.plugin, self.tool, device_id), separators=(",", ":"))


def phone_spec(plugin, tool, label):
    return PhoneAppSpec(
        parser=PARSER, parser_version="1", provider="phone", label=label, name=label, errors=_ERRORS,
        reply_keys={"daily": "days", "sleep": "nights", "workouts": "workouts"},
        kinds={"daily": "metrics", "sleep": "sleep", "workouts": "workouts"},
        caps={"daily": 400, "sleep": 400, "workouts": 500}, reread_days=62,
        cumulative=frozenset({"steps", "distance_walking_running", "distance_cycling", "active_energy",
                              "exercise_time", "stand_time", "flights_climbed"}),
        limit=1e9, legacy=False, plugin=plugin, tool=tool,
    )


def devices_for(spec: PhoneAppSpec, overview):
    if not spec.legacy:
        try:
            _check_overview(spec, overview)
        except _PhoneAppError:
            return []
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
    return [(device, f"{spec.label} ({labels[key]})") for key, device in by_id.items()]


def source_for(spec: PhoneAppSpec, vault, device_id, label):
    key = spec.device_key(device_id)
    return sources.virtual_source(vault, spec.parser, key, label), key


def _first_retry_start(spec, vault, device_id, source_id):
    if not device_id:
        return None
    unidentified = sources.find_virtual_source(vault, spec.parser, spec.device_key(""))
    if unidentified is None:
        return None
    row = vault.execute(
        "SELECT json_extract(counts_json,'$.since') FROM import_run WHERE source_id=? AND parser=? "
        "AND json_extract(counts_json,'$.since') IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM import_run WHERE source_id=? AND parser=? AND status='succeeded') "
        "ORDER BY id DESC LIMIT 1", (unidentified.id, spec.parser, source_id, spec.parser)).fetchone()
    return date.fromisoformat(row[0]) if row is not None else None


class _PhoneAppError(Exception):
    pass


def _check_reply(spec, reply):
    if isinstance(reply, dict) and reply.get("ok") is False:
        error = reply.get("error")
        if isinstance(error, str) and error in spec.errors:
            raise _PhoneAppError(spec.errors[error])
        if not spec.legacy:
            if isinstance(error, str) and error.startswith("invalid_"):
                raise _PhoneAppError("The phone app rejected the sync request.")
            raise _PhoneAppError("The phone app could not read health data. Try again on the next sync.")


def _check_overview(spec, reply):
    _check_reply(spec, reply)
    if not isinstance(reply, dict) or reply.get("ok") is not True:
        raise _PhoneAppError("The phone app's overview could not be read.")
    if reply.get("contract") != CONTRACT:
        raise _PhoneAppError("The phone app's overview must declare caduceus-phone/1.")
    devices = reply.get("devices")
    if not isinstance(devices, list):
        raise _PhoneAppError("The phone app's overview has no device list.")
    ids = set()
    for device in devices:
        key = device.get("id") if isinstance(device, dict) else None
        if not isinstance(key, str) or not key or key in ids:
            raise _PhoneAppError("The phone app's overview must list unique, non-empty device IDs.")
        ids.add(key)


def _timestamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise _EntryError("time")
    return parsed


def _last_sent(device):
    """When the phone last sent health data, by the app's own record. None if the app doesn't say."""
    try:
        return _timestamp(device["last_sync"]).isoformat(timespec="seconds")
    except (KeyError, ValueError, TypeError, OverflowError, _EntryError):
        return None


def _device_zone(device):
    if not isinstance(device.get("name"), str):
        raise _PhoneAppError("The phone app did not provide a valid device name.")
    try:
        zone = ZoneInfo(device["time_zone"])
    except (KeyError, ValueError, TypeError, ZoneInfoNotFoundError) as exc:
        raise _PhoneAppError("The phone app did not provide a valid device time zone.") from exc
    if "last_sync" in device:
        try:
            _timestamp(device["last_sync"])
        except (ValueError, TypeError, OverflowError) as exc:
            raise _PhoneAppError("The phone app's last_sync must be a timestamp with an offset.") from exc
    return zone


def _reject(counts, code):
    """A well-formed value Caduceus can't use (unit, range, no statistic): reported, never retried."""
    counts["entries_skipped"] += 1
    counts["values_rejected"] += 1
    reasons = counts["skip_reasons"]["metrics"]
    reasons[code] = reasons.get(code, 0) + 1


def _day_rows(spec, entry, names, zone, device, source_id, label, counts, delete_keys):
    day = _day(entry["date"])
    start = datetime.combine(day, time.min, zone)
    end = datetime.combine(day + timedelta(days=1), time.min, zone)
    bucket = entry.get("metrics")
    if not isinstance(bucket, dict):
        if not spec.legacy:
            raise _EntryError("metrics")
        # EVA01 also accepts the flat Conduit shape.
        bucket = entry
    for name in names:
        raw = bucket.get(name)
        suffix, unit = _METRICS[name]
        kind = "HKQuantityTypeIdentifier" + suffix
        key = [spec.provider, device, kind, entry["date"]]
        if not spec.legacy and name in bucket and raw is None:
            delete_keys.add(_key(key))
            continue
        if isinstance(raw, dict):
            declared = raw.get("unit")
            if declared != unit and (declared is not None or not spec.legacy and "unit" in raw):
                _reject(counts, "unit")
                continue
            order = ("sum", "latest") if name in spec.cumulative else ("avg", "latest")
            if spec.legacy:
                raw = next((raw[field] for field in order if raw.get(field) is not None), None)
            else:
                for field in order:
                    try:
                        raw = _number(raw.get(field))
                    except _EntryError:
                        continue
                    break
                else:
                    raw = None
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
        if not -spec.limit <= value <= spec.limit:
            _reject(counts, "range")
            continue
        if name in _PERCENTAGES:
            if not spec.legacy:
                if not 0 <= value <= 100:
                    _reject(counts, "range")
                    continue
                value /= 100
            elif value > 1:
                value /= 100  # stored as a fraction, like the Apple Health export
        yield _sample(source_id, label, kind, unit, start, end, start.utcoffset(), entry["date"],
                      key, value=value)


def _sleep_row(spec, entry, zone, device, source_id, label):
    night_str = (entry.get("night_ending") or entry.get("date")) if spec.legacy else entry.get("date")
    if not isinstance(night_str, str):
        raise _EntryError("time")
    day = _day(night_str)
    raw_asleep = entry["asleep"] if spec.legacy and "asleep" in entry else entry.get("asleep_min")
    minutes = _number(raw_asleep)
    key = [spec.provider, device, "sleep", night_str]
    if minutes == 0 and spec.legacy:
        return None, _key(key)
    if not 0 <= minutes <= 24 * 60:
        raise _EntryError("interval")
    raw_wake = entry.get("wake_time")
    if not spec.legacy and (minutes or "wake_time" in entry):
        wake = _timestamp(raw_wake)
        night = wake.date() + timedelta(days=wake.hour >= 18)
        if day != night:
            raise _EntryError("time")
    elif not raw_wake:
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
    if minutes == 0:
        return None, _key(key)
    start = wake.astimezone(timezone.utc) - timedelta(minutes=minutes)
    row = _sample(source_id, label, type_id("sleep_hours"), "h", start, wake, wake.utcoffset(), night_str,
                  key, text="HKCategoryValueSleepAnalysisAsleepUnspecified")
    return row, None


def _workout_row(spec, entry, zone, device, source_id):
    parse_time = _date if spec.legacy else _timestamp
    if "start" in entry and "end" in entry:
        start, end = parse_time(entry["start"]), parse_time(entry["end"])
    elif isinstance(entry.get("date"), str) and "duration_min" in entry:
        day = _day(entry["date"])
        dur = _number(entry["duration_min"])
        if dur < 0 or (spec.legacy and dur == 0):
            raise _EntryError("interval")
        start = datetime.combine(day, time(12), zone)
        end = (start if spec.legacy else start.astimezone(timezone.utc)) + timedelta(minutes=dur)
    else:
        raise _EntryError("time")
    if end < start:
        raise _EntryError("interval")
    activity, source = entry.get("activity"), entry.get("source")
    if not spec.legacy:
        # These legacy fields are optional metadata outside the generic workout contract.
        activity = activity if isinstance(activity, str) else None
        source = source if isinstance(source, str) else None
    name = activity or entry.get("type") or "workout"
    source = source or spec.label
    if not isinstance(name, str) or not isinstance(source, str):
        raise _EntryError("source")
    stats = {key: _number(value) for key, value in entry.items() if type(value) in (int, float)}
    first, last = _utc(start), _utc(end)
    entry_id = entry.get("id")
    if isinstance(entry_id, str) and entry_id:
        key_parts = [spec.provider, "workout", device, entry_id]  # the bridge replaces a workout by device and id
    else:
        key_parts = [spec.provider, "workout", device, name, first, last]
    return (source_id, name, source, first, last, (end - start).total_seconds(), "s",
            json.dumps(stats, sort_keys=True), _key(key_parts))


def _validate_entry(entry, action, start, end, entry_ids):
    day = _day(entry["date"])
    if not start <= day <= end:
        raise _EntryError("window")
    key = day
    if action == "workouts":
        key = entry.get("id")
        if not isinstance(key, str) or not key:
            raise _EntryError("id")
        times = {field: _timestamp(entry[field]) for field in ("start", "end") if field in entry}
        if "start" in times and times["start"].date() != day:
            raise _EntryError("time")
        if "duration_min" in entry:
            _number(entry["duration_min"])
    if key in entry_ids:
        raise _EntryError("duplicate")
    entry_ids.add(key)
    if action != "sleep" and "deleted" in entry and type(entry["deleted"]) is not bool:
        raise _EntryError("deleted")


def _ingest(spec, samples, entries, action, names, zone, device, source_id, label, seen, counts, cancel,
            start, end):
    """Store one window's entries; return how many entries were parsed and skipped in it."""
    kind = spec.kinds[action]
    tally = counts["entries_by_kind"][kind]
    parsed_before, skipped_before, rejected_before = tally["parsed"], tally["skipped"], counts["values_rejected"]
    rows = []
    delete_keys = set()
    workout_deletes = set()
    entry_ids = set()
    for entry in entries:
        _check_cancel(cancel)
        if not isinstance(entry, dict):
            entry = {}
        try:
            if not spec.legacy:
                _validate_entry(entry, action, start, end, entry_ids)
                if action != "sleep" and entry.get("deleted") is True:
                    if action == "daily":
                        delete_keys.update(_key([spec.provider, device, "HKQuantityTypeIdentifier" + suffix,
                                                 entry["date"]]) for suffix, _ in _METRICS.values())
                    else:
                        workout_deletes.add(_key([spec.provider, "workout", device, entry["id"]]))
                    tally["parsed"] += 1
                    continue
            before_deletes = len(delete_keys)
            if action == "daily":
                day_rows = list(_day_rows(spec, entry, names, zone, device, source_id, label, counts, delete_keys))
                rows.extend(day_rows)
                tally["parsed"] += len(day_rows) + len(delete_keys) - before_deletes
                continue
            if action == "sleep":
                row, delete_key = _sleep_row(spec, entry, zone, device, source_id, label)
                if delete_key is not None:
                    delete_keys.add(delete_key)
                    tally["parsed"] += 1  # a cleared night is a handled entry
                    continue
            else:
                row = _workout_row(spec, entry, zone, device, source_id)
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            _skip_entry(counts, kind, exc.code if isinstance(exc, _EntryError) else "other")
            continue
        rows.append(row)
        tally["parsed"] += 1

    def window():
        return (tally["parsed"] - parsed_before + counts["values_rejected"] - rejected_before,
                tally["skipped"] - skipped_before)

    # A terminal value reject is handled. Only structural skips suppress deletes.
    if not spec.legacy and window()[1]:
        delete_keys.clear()
        workout_deletes.clear()
    if not rows and not delete_keys and not workout_deletes:
        return window()
    _check_cancel(cancel)
    with write_txn(samples):
        if action == "workouts":
            if workout_deletes:
                deleted = samples.executemany("DELETE FROM workout WHERE source_id=? AND dedupe_key=?",
                                              ((source_id, key) for key in workout_deletes))
                counts["workouts_deleted"] += deleted.rowcount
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
                "value,value_text,dedupe_key,provider) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(dedupe_key) DO UPDATE SET value=excluded.value, value_text=excluded.value_text, "
                "start_utc=excluded.start_utc, end_utc=excluded.end_utc, tz_offset_min=excluded.tz_offset_min, "
                "unit=excluded.unit, source_id=excluded.source_id, source_name=excluded.source_name",
                ((*row, spec.provider) for row in rows))
            seen.update(keys)
            counts["samples"] = len(seen)
            if delete_keys:
                deleted = samples.executemany(
                    "DELETE FROM sample WHERE provider=? AND dedupe_key=?",
                    ((spec.provider, key) for key in delete_keys))
                counts["samples_deleted"] += deleted.rowcount
    return window()


def _requests(since, through):
    requests = deque()
    while since <= through:
        end = min(through, since + timedelta(days=91))
        for action in ("daily", "sleep", "workouts"):
            requests.append((since, end, action))
        since = end + timedelta(days=1)
    return requests


def _read_windows(spec, call, samples, vault, run, device, label, names, zone, since, today, counts, warnings, cancel):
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
            _check_reply(spec, reply)
        except _PhoneAppError as exc:
            raise _PhoneAppError(f"{action} {start} to {end}: {exc}") from exc
        ok = isinstance(reply, dict) and reply.get("ok") is True
        entries = reply.get(spec.reply_keys[action]) if ok else None
        invalid = not isinstance(entries, list)
        if not spec.legacy and not invalid:
            invalid = type(reply.get("truncated")) is not bool or len(entries) > spec.caps[action]
        truncated = not invalid and (len(entries) >= spec.caps[action] if spec.legacy else reply["truncated"])
        if invalid:
            counts["windows_empty"] += 1
            unreadable.add(action)
            warnings.append(f"{action} {start} to {end}: no data in the reply")
        elif not spec.legacy and truncated and start == end:
            unreadable.add(action)
            warnings.append(f"{action} {start}: the phone app truncated a single day.")
        elif truncated and start < end:
            middle = start + (end - start) // 2  # discard the parent and read each half
            requests.appendleft((middle + timedelta(days=1), end, action))
            requests.appendleft((start, middle, action))
            total += 2  # the capped request already counts as done; its two halves are new requests
            counts["windows_split"] += 1
        else:
            readable += 1
            counts["entries_read"] += len(entries)
            parsed, skipped = _ingest(spec, samples, entries, action, names, zone, spec.device_key(device),
                                       run.source_id, label, seen, counts, cancel, start, end)
            if (skipped and (not parsed or not spec.legacy)) or (spec.legacy and truncated):
                unreadable.add(action)
        sources.update_progress(vault, run.id, {"windows_done": counts["windows"], "windows_total": total})
    bad_kinds = {spec.kinds[action] for action in unreadable}
    if bad_kinds:
        counts["unreadable_kinds"] = sorted(bad_kinds)
        warnings.append(f"{spec.label} data could not be read for " + ", ".join(sorted(bad_kinds)) +
                        ". The next sync reads these days again.")
    if not readable and unreadable:
        warnings.append(f"None of {spec.label}'s replies could be read. The next sync reads these days again.")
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


def sync(spec: PhoneAppSpec, call, samples, vault, *, backfill_days, today, preference=None, cancel=None,
         device_id=None) -> ImportResult:
    overview = None if cancel is not None and cancel.is_set() else call({"kind": "overview"})
    target = next(((device, label) for device, label in devices_for(spec, overview)
                   if device_id is None or device["id"] == device_id), None)
    device, label = target if target is not None else ({}, spec.label)
    device_id = device.get("id", "")
    src, _ = source_for(spec, vault, device_id, label)
    run = sources.begin_run(vault, src, spec.parser, spec.parser_version)
    counts = {**_counts(), "samples_deleted": 0, "windows": 0, "windows_skipped": 0, "windows_empty": 0,
              "windows_split": 0, "entries_read": 0, "values_rejected": 0,
              "entries_by_kind": {kind: {"parsed": 0, "skipped": 0} for kind in spec.kinds.values()}}
    if not spec.legacy:
        counts["workouts_deleted"] = 0
    if sent := _last_sent(device):
        counts["phone_last_sent"] = sent
    warnings = []
    try:
        with _run_lock(samples, vault, run.id, cancel, waiting_for="another health import or sync"):
            previous = vault.execute(
                "SELECT status,json_extract(counts_json,'$.since') FROM import_run "
                "WHERE source_id=? AND parser=? AND id<? "
                "ORDER BY id DESC LIMIT 1", (src.id, spec.parser, run.id)).fetchone()
            recovering = previous is not None and previous[0] == "interrupted" and previous[1] is not None
            try:
                zone = None
                device_error = None
                if not spec.legacy and device:
                    try:
                        zone = _device_zone(device)
                        today = datetime.now(zone).date()
                    except _PhoneAppError as exc:
                        device_error = exc
                since = _sync_start(vault, run, spec.parser, spec.parser_version, backfill_days, today, counts,
                                    first_retry_since=_first_retry_start(spec, vault, device_id, src.id))
                last_success = vault.execute(
                    "SELECT json_extract(counts_json,'$.through') FROM import_run WHERE source_id=? AND parser=? "
                    "AND status='succeeded' AND id<? ORDER BY id DESC LIMIT 1", (src.id, spec.parser, run.id)).fetchone()
                synced_before = last_success is not None
                if synced_before and last_success[0]:
                    # Anchored on the last success, not on today: the same start after a failed or skipped day.
                    overlap = min(spec.reread_days, backfill_days)
                    if not spec.legacy:
                        overlap = max(2, overlap)
                    reread = date.fromisoformat(last_success[0]) - timedelta(days=overlap)
                    since = max(min(since, reread), today - timedelta(days=3650))
                counts["since"] = since.isoformat()
                with write_txn(vault):  # an interrupted run keeps the start it actually used
                    vault.execute("UPDATE import_run SET counts_json=json_set(counts_json,'$.since',?) WHERE id=?",
                                  (counts["since"], run.id))
                if spec.legacy:
                    _check_reply(spec, overview)
                else:
                    _check_overview(spec, overview)
                    if device_error is not None:
                        raise device_error
                if not device:
                    raise _PhoneAppError(f"{spec.label}'s overview could not be read. The next sync reads these days again.")
                if spec.legacy:
                    try:
                        tz_name = device.get("time_zone")
                        if not isinstance(tz_name, str) or not tz_name:
                            raise TypeError("missing timezone")
                        zone = ZoneInfo(tz_name)
                    except (ValueError, TypeError, ZoneInfoNotFoundError):
                        zone = _profile_timezone()
                        warnings.append(f"{spec.label}'s device time zone is unknown. Used profile local time zone for day boundaries.")
                names = list(_METRICS)
                status = _read_windows(spec, call, samples, vault, run, device_id, label, names, zone, since, today,
                                       counts, warnings, cancel)
                if status == "succeeded" and not synced_before and not counts["entries_read"]:
                    status = "failed"  # nothing on the bridge yet: keep these days for the next sync
                    warnings.append(f"{spec.name} has no health data for these days yet. The next sync reads them "
                                    "again.")
            except _Cancelled:
                raise
            except _PhoneAppError as exc:
                status = "failed"
                warnings.append(str(exc))
            except (InterruptedError, KeyboardInterrupt):
                status = "interrupted"
                warnings.append(f"{spec.label} sync was interrupted. The next sync reads these days again.")
            except Exception as exc:
                status = "failed"
                warnings.append(f"{type(exc).__name__}: {spec.label} sync failed")
            _check_cancel(cancel)
            if (status == "succeeded" or counts["samples"] or counts["samples_deleted"] or counts["workouts"] or
                    counts.get("workouts_deleted") or recovering):
                warnings.extend(recompute_rollups(samples, preference))
    except _Cancelled:
        status = "cancelled"
    except Exception as exc:
        status = "failed"
        warnings.append(f"{type(exc).__name__}: {spec.label} sync failed")
    sources.finish_import(vault, run.id, counts=counts, status=status, errors=warnings)
    return ImportResult(status, run.id, src.id, counts, warnings)
