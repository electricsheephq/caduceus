"""Read-only, policy-filtered Oura records and status."""
from datetime import date
import json
import sqlite3

from ..core.policy import Category, allowed, text_checker
from . import oura, oura_ext as ext, oura_metrics, trends

_RING_FIELDS = ("hardware_type", "firmware_version", "size", "color", "set_up_at")
_TAGS = ("enhanced_tag", "tag")
COLLECTIONS = (*oura.COLLECTIONS, *ext.SCOPES)
_INTERVAL_FIELDS = ("met", "class_5_min", "sleep_phase_5_min", "sleep_phase_30_sec",
                    "app_sleep_phase_5_min", "movement_30_sec")
_INTERVAL_ITEMS = ("heart_rate", "hrv", "heart_rate_variability", "motion_count")
_INTERVAL_METRICS = {"daily_activity": "activity_average_met_minutes",
                     "sleep": "sleep_hours, hrv_rmssd, heart_rate_oura",
                     "session": "session_minutes, session_count"}
_PAGE_BYTES = 32 * 1024


class _VisibleText:
    def __init__(self, policy):
        self.check = text_checker(policy)
        self.withheld = 0

    def _allowed(self, value):
        if not isinstance(value, str) or self.check is None:
            return True
        return self.check(value) and ("_" not in value or self.check(value.replace("_", " ")))

    def filter(self, value):
        if isinstance(value, dict):
            return {key: self.filter(item) for key, item in value.items() if self.allows(key)}
        if isinstance(value, list):
            return [self.filter(item) for item in value if self.allows(item)]
        return value if self.allows(value) else None

    def allows(self, value):
        if self._allowed(value):
            return True
        self.withheld += 1
        return False

    def result(self):
        return {"withheld": self.withheld, "withheld_note": "hidden by your privacy settings"} if self.withheld else {}

    def _all_allowed(self, value):
        if isinstance(value, dict):
            return all(self._allowed(key) and self._all_allowed(item) for key, item in value.items())
        if isinstance(value, list):
            return all(self._all_allowed(item) for item in value)
        return self._allowed(value)

    def allows_record(self, record):
        if self.check is None or self._all_allowed(record):
            return True
        self.withheld += 1
        return False


def _documents(db, collections, start, end):
    marks = ",".join("?" for _ in collections)
    rows = ext.read_rows(db,
        f"SELECT collection,day,record_json FROM oura_ext_document WHERE collection IN ({marks}) AND day<=? "
        "AND CASE collection WHEN 'rest_mode_period' THEN COALESCE(json_extract(record_json,'$.end_day'),'9999-12-31') "
        "WHEN 'enhanced_tag' THEN COALESCE(json_extract(record_json,'$.end_day'),day) ELSE day END >=? "
        "ORDER BY day,seq DESC", (*collections, str(end), str(start)))
    for collection, day, raw in rows:
        yield collection, date.fromisoformat(day), json.loads(raw)


def _end_day(doc, first):
    try:
        return max(first, date.fromisoformat(doc.get("end_day")))
    except (TypeError, ValueError):
        return first


def _tag_events(db, start, end, visible, show_comments):
    for collection, first, doc in _documents(db, _TAGS, start, end):
        last = _end_day(doc, first)
        if last < start or not visible.allows_record(doc):
            continue
        if collection == "enhanced_tag":
            fields = ("tag_type_code", "custom_name", "comment")
            times = {"start": "start_time", "end": "end_time"}
        else:
            fields = ("tags", "text")
            times = {"start": "timestamp"}
        event = {key: doc.get(key) for key in fields if collection == "tag" or key in doc}
        if not show_comments:
            event.pop(fields[-1], None)
        names = [event.get("tag_type_code"), event.get("custom_name")]
        if isinstance(event.get("tags"), list):
            names.extend(event["tags"])
        names = {name.casefold() for name in names if isinstance(name, str) and name}
        if names:
            for key, field in times.items():
                event[key] = doc[field] if oura._localized(doc, (field,)) is not None else None
            yield dict(event, collection=collection, start_day=str(first), end_day=str(last)), names, first, last


def _days(first, last):
    for index in range((last - first).days + 1):
        yield str(first + index * ext.DAY)


def enrich_scores(db, base, start, end, policy, show_comments):
    visible = _VisibleText(policy)
    days = {row["day"]: dict(row) for row in base["days"]}
    chosen = set()
    for collection, day, doc in _documents(db, ("sleep_time", "rest_mode_period"), start, end):
        if collection == "rest_mode_period":
            last = _end_day(doc, day) if doc.get("end_day") else end
            for label in _days(max(day, start), min(last, end)):
                days.setdefault(label, {"day": label})["rest_mode"] = True
        elif day not in chosen:
            chosen.add(day)
            label = str(day)
            fields = ("recommendation", "optimal_bedtime", "status")
            days.setdefault(label, {"day": label})["sleep_time"] = visible.filter(
                {key: doc.get(key) for key in fields})
    for event, _, first, last in _tag_events(db, start, end, visible, show_comments):
        for label in _days(max(first, start), min(last, end)):
            days.setdefault(label, {"day": label}).setdefault("tags", []).append(event)
    return {**base, "days": [days[day] for day in sorted(days)], **visible.result()}


def tags(db, start, end, *, policy, tag=None, metric=None, show_comments=False):
    visible = _VisibleText(policy)
    events, days = [], set()
    for event, names, first, last in _tag_events(db, start, end, visible, show_comments):
        if not tag or tag.casefold() in names:
            events.append(event)
            days.update(_days(max(first, start), min(last, end)))
    result = {"from": str(start), "to": str(end), "tags": events, **visible.result()}
    notes = ext.failed_notes(db, *_TAGS)
    if metric:
        legacy_ready = ext.read_rows(db, "SELECT 1 FROM sqlite_master WHERE name='daily_rollup'")
        points = (trends._points(db, metric, start, end)
                  if metric in oura_metrics.NEW_METRICS or next(iter(legacy_ready), None) else [])
        tagged = trends._window([point for point in points if point["day"] in days])
        untagged = trends._window([point for point in points if point["day"] not in days])
        left, right = tagged["mean"], untagged["mean"]
        result["comparison"] = {
            **trends._metadata(metric, points, start, end),
            "tagged": {"mean": left, "n": tagged["n_days"]},
            "untagged": {"mean": right, "n": untagged["n_days"]},
            "difference": left - right if left is not None and right is not None else None,
            "limits": "Descriptive association only.",
        }
        if metric in oura_metrics.NEW_METRICS:
            notes += oura_metrics.answer_notes(db, oura_metrics.collection_of(metric), start, end)
    return {**result, "notes": notes} if notes else result


def _record_versions(db, kind, key):
    rows = ext.read_rows(db, "SELECT record_json FROM oura_ext_conflict WHERE kind=? AND key=? ORDER BY seq", (kind, key))
    for raw, in rows:
        yield dict(json.loads(raw), conflict_version=True)


def _series_record(collection, data):
    instant = ext.EPOCH + data["ts_us"] * ext.MICROSECOND
    _, field = ext.SERIES[collection]
    record = {"timestamp": oura._utc(instant), field: data["value"]}
    text = data["value_text"]
    if collection == "heartrate":
        record["source"] = text
    else:
        record.update(charging=text == "charging", in_charger=text == "in_charger")
    if data.get("conflict_version"):
        record["conflict_version"] = True
    return record


def _series_records(db, collection, start, end):
    sql, args = "SELECT dedupe_key,ts_us,value,value_text FROM oura_ext_series WHERE collection=?", [collection]
    if start:
        sql += " AND ts_us>=?"
        args.extend(oura_metrics.day_boundaries(db, (start,)))
    if end and end < date.max:
        sql += " AND ts_us<?"
        args.extend(oura_metrics.day_boundaries(db, (end + ext.DAY,)))
    sql += " ORDER BY ts_us / 1000000, (ts_us % 1000000 = 0), ts_us, first_seq"
    for key, instant, value, text in ext.read_rows(db, sql, args):
        yield _series_record(collection, {"ts_us": instant, "value": value, "value_text": text})
        for conflict in _record_versions(db, "series", key):
            yield _series_record(collection, conflict)


def _record_rows(db, collection, start, end):
    if collection in ext.SERIES:
        yield from _series_records(db, collection, start, end)
        return
    if collection not in oura.COLLECTIONS:
        yield from _extension_records(db, collection, start, end)
        return
    sql = "SELECT record_json,day,fetched_at FROM oura_document WHERE collection=? AND category='wellness'"
    args = [collection]
    if start:
        sql += " AND (day IS NULL OR day>=?)"
        args.append(str(start))
    if end:
        sql += " AND (day IS NULL OR day<=?)"
        args.append(str(end))
    reads = oura_metrics.workout_reads(db) if collection == "workout" else {}
    for raw, day, fetched_at in ext.read_rows(db, sql + " ORDER BY day,fetched_at DESC,id DESC", args):
        if not oura_metrics.left_oura(reads, day, fetched_at):
            yield json.loads(raw)


def _extension_records(db, collection, start, end):
    rows = ext.read_rows(db, """
        SELECT d.record_json,d.day,0 AS version,d.day AS main_day,d.seq AS main_seq,d.rowid AS main_id,0 AS version_seq
        FROM oura_ext_document d WHERE d.collection=?
        UNION ALL
        SELECT c.record_json,NULL,1,d.day,d.seq,d.rowid,c.seq
        FROM oura_ext_document d JOIN oura_ext_conflict c
            ON c.kind='document' AND c.key=d.collection||'/'||d.document_id
        WHERE d.collection=?
        ORDER BY main_day,main_seq DESC,main_id,version,version_seq
        """, (collection, collection))
    for raw, stored_day, version, *_ in rows:
        doc = json.loads(raw)
        first = oura._day(doc) if version else date.fromisoformat(stored_day) if stored_day else None
        if first is not None:
            last = (doc.get("end_day") or str(date.max)) if collection == "rest_mode_period" else (
                doc.get("end_day") or str(first) if collection == "enhanced_tag" else str(first))
            if (start and str(last) < str(start)) or (end and first > end):
                continue
        if version:
            doc["conflict_version"] = True
        yield doc


def _public_record(doc, collection, visible, show_comments):
    for field in _INTERVAL_FIELDS:
        doc.pop(field, None)
    for field in _INTERVAL_ITEMS:
        series = doc.get(field)
        if isinstance(series, dict) and isinstance(series.get("items"), list):
            series.pop("items")
    if collection == "personal_info":
        doc.pop("email", None)
    if collection in (*_TAGS, "session", "workout"):
        if not visible.allows_record(doc):
            return None
        if collection in _TAGS and not show_comments:
            doc.pop("comment" if collection == "enhanced_tag" else "text", None)
        return doc
    return visible.filter(doc)


def records(db, collection, *, policy, start=None, end=None, show_comments=False, limit=20, offset=0):
    if collection not in COLLECTIONS:
        raise ValueError("Give an Oura collection name from op=oura.")
    visible = _VisibleText(policy)
    page = {"collection": collection, "records": [], "next_offset": None}
    if notes := oura_metrics.answer_notes(db, collection, start, end, shown=visible._all_allowed):
        page["notes"] = notes
    if collection in _INTERVAL_METRICS:
        page["intervals_note"] = f"Raw intervals omitted. Related op=series metrics: {_INTERVAL_METRICS[collection]}."
    for index, doc in enumerate(_record_rows(db, collection, start, end)):
        if index < offset:
            continue
        if index == offset + limit:
            page["next_offset"] = index
            break
        before = visible.withheld
        record = _public_record(doc, collection, visible, show_comments)
        candidates = page["records"] if record is None else [*page["records"], record]
        preview = {**page, "records": candidates, "next_offset": max(offset + limit, 1000), **visible.result()}
        if len(json.dumps(preview, ensure_ascii=False).encode()) <= _PAGE_BYTES:
            page["records"] = candidates
            continue
        visible.withheld = before
        if page["records"]:
            page["next_offset"] = index
            break
        page["oversized_records"] = page.get("oversized_records", 0) + 1
    return {**page, **visible.result()}


def status(policy):
    try:
        with ext.read_samples() as db:
            if db is None:
                return {}
            last = ext._state(db, "last_pass")
            result = {"last_pass": json.loads(last) if last else None,
                      "account_recorded": ext._state(db, "account_id") is not None,
                      "held_counts": {name: len(ext._held(db, name)) for name in ext.SCOPES}}
            if ext._state(db, "migration:v060_error"):
                result["migration_error"] = True
            if allowed(policy, Category.WELLNESS):
                visible = _VisibleText(policy)
                rings = (json.loads(row[0]) for row in db.execute(
                    "SELECT record_json FROM oura_ext_document WHERE collection='ring_configuration' ORDER BY seq DESC"))
                result["rings"] = [visible.filter({key: ring.get(key) for key in _RING_FIELDS}) for ring in rings]
                result.update(visible.result())
            elif last:
                result["last_pass"].pop("first_unfinished", None)
            return result
    except (sqlite3.Error, OSError, ValueError):
        return {}


def status_line(extension):
    last = extension.get("last_pass")
    if last is None:
        return "\nOura extension: no pass recorded."
    return (f"\nOura extension: {last['status']}; {last['kept_conflicts']} conflicts kept, "
            f"{last['unverified_deferred']} unverified windows deferred, "
            f"{last['conflict_deferred']} verified conflict windows deferred.")
