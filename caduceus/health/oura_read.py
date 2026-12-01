"""Policy-filtered views of locally stored Oura records."""
from __future__ import annotations

import json
from datetime import date, timedelta

from ..core.policy import text_checker
from .oura import COLLECTIONS, _SERIES, _SCORE_FIELDS, _localized
from .oura_metrics import DAILY_DOCUMENT_ORDER
from .trends import type_id

_TAGS = ("enhanced_tag", "tag")
_PRIVATE_RECORDS = (*_TAGS, "session", "workout")
_RING_FIELDS = ("hardware_type", "firmware_version", "size", "color", "set_up_at")
_INTERVAL_FIELDS = ("met", "class_5_min", "sleep_phase_5_min", "sleep_phase_30_sec",
                    "app_sleep_phase_5_min", "movement_30_sec")
_INTERVAL_ITEMS = ("heart_rate", "hrv", "heart_rate_variability", "motion_count")
_INTERVAL_METRICS = {
    "daily_activity": "activity_average_met_minutes",
    "sleep": "sleep_hours, hrv_rmssd, heart_rate_oura",
    "session": "session_minutes, session_count",
}
_PAGE_BYTES = 32 * 1024


class _VisibleText:
    def __init__(self, policy):
        self.check = text_checker(policy)
        self.withheld = 0

    def filter(self, value):
        if isinstance(value, dict):
            return {key: self.filter(item) for key, item in value.items() if self.allows(key)}
        if isinstance(value, list):
            return [self.filter(item) for item in value if self.allows(item)]
        return value if self.allows(value) else None

    def _text_allowed(self, value):
        if not isinstance(value, str) or self.check is None:
            return True
        # Oura encodes multiword tag and activity names with underscores.
        return self.check(value) and ("_" not in value or self.check(value.replace("_", " ")))

    def allows(self, value):
        if self._text_allowed(value):
            return True
        self.withheld += 1
        return False

    def _all_allowed(self, value):
        if isinstance(value, dict):
            return all(self._text_allowed(key) and self._all_allowed(item) for key, item in value.items())
        if isinstance(value, list):
            return all(self._all_allowed(item) for item in value)
        return self._text_allowed(value)

    def allows_record(self, record):
        if self.check is None or self._all_allowed(record):
            return True
        self.withheld += 1
        return False

    def result(self):
        if self.withheld:
            return {"withheld": self.withheld, "withheld_note": "hidden by your privacy settings"}
        return {}


def _documents(samples, collections, start=None, end=None, *, limit=-1, offset=0):
    sql = ("SELECT collection,day,record_json FROM oura_document WHERE category='wellness' "
           f"AND collection IN ({','.join('?' for _ in collections)})")
    args = list(collections)
    # A range covers documents already in effect when the range began, too.
    if start is not None:
        sql += (" AND (day IS NULL OR (CASE WHEN collection='rest_mode_period' THEN "
                "COALESCE(json_extract(record_json,'$.end_day'),'9999-12-31') "
                "WHEN collection='enhanced_tag' THEN COALESCE(json_extract(record_json,'$.end_day'),day) "
                "ELSE day END)>=?)")
        args.append(start.isoformat())
    if end is not None:
        sql += " AND (day IS NULL OR day<=?)"
        args.append(end.isoformat())
    rows = samples.execute(sql + f" ORDER BY day, {DAILY_DOCUMENT_ORDER} LIMIT ? OFFSET ?", (*args, limit, offset))
    for collection, day, raw in rows:
        yield collection, day, json.loads(raw)


def _redact_comments(record, collection, show_comments):
    if not show_comments:
        record.pop("comment" if collection == "enhanced_tag" else "text", None)


def _record_rows(samples, collection, start, end, limit, offset):
    if collection in _SERIES:
        metric, field = _SERIES[collection]
        rows = samples.execute(
            "SELECT start_utc,value,value_text FROM sample "
            "WHERE type=? AND provider='oura' AND category='wellness' AND local_day BETWEEN ? AND ? "
            "ORDER BY start_utc,id LIMIT ? OFFSET ?",
            (type_id(metric), (start or date.min).isoformat(), (end or date.max).isoformat(), limit, offset))
        for timestamp, value, text in rows:
            doc = {"timestamp": timestamp, field: value}
            if collection == "heartrate":
                doc["source"] = text
            else:
                doc.update(charging=text == "charging", in_charger=text == "in_charger")
            yield doc
    else:
        for _, _, doc in _documents(samples, (collection,), start, end, limit=limit, offset=offset):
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
    if collection in _PRIVATE_RECORDS:
        if not visible.allows_record(doc):
            return None
        if collection in _TAGS:
            _redact_comments(doc, collection, show_comments)
        return doc
    return visible.filter(doc)


def records(samples, collection, *, policy, start=None, end=None, show_comments=False, limit=20, offset=0):
    if collection not in COLLECTIONS:
        raise ValueError("Give an Oura collection name from op=oura.")
    visible = _VisibleText(policy)
    page = {"collection": collection, "records": [], "next_offset": None}
    if collection in _INTERVAL_METRICS:
        page["intervals_note"] = f"Raw intervals omitted. Related op=series metrics: {_INTERVAL_METRICS[collection]}."
    # Reserve room for the longest possible next_offset, including JSON null.
    stop = offset + limit
    for index, doc in enumerate(_record_rows(samples, collection, start, end, limit + 1, offset), offset):
        if index == stop:
            page["next_offset"] = index
            break
        before = visible.withheld
        record = _public_record(doc, collection, visible, show_comments)
        page_records = page["records"] if record is None else [*page["records"], record]
        candidate = {**page, "records": page_records, "next_offset": max(stop, 1000), **visible.result()}
        if len(json.dumps(candidate, ensure_ascii=False, default=str).encode("utf-8")) <= _PAGE_BYTES:
            page["records"] = page_records
            continue
        visible.withheld = before
        if page["records"]:
            page["next_offset"] = index
            break
        # A record too large for an empty page must not trap the continuation.
        page["oversized_records"] = page.get("oversized_records", 0) + 1
    return {**page, **visible.result()}


def _end_day(doc, day):
    end = doc.get("end_day")
    try:
        return max(day, date.fromisoformat(end)) if isinstance(end, str) else day
    except ValueError:
        return day


def _tag_events(samples, start, end, visible, show_comments):
    for collection, day, doc in _documents(samples, _TAGS, start, end):
        if day is None:
            continue
        first = date.fromisoformat(day)
        last = _end_day(doc, first)
        if last < start:
            continue
        if not visible.allows_record(doc):
            continue
        if collection == "enhanced_tag":
            record = {key: doc[key] for key in ("tag_type_code", "custom_name", "comment") if key in doc}
            times = {"start": "start_time", "end": "end_time"}
        else:
            record = {"tags": doc.get("tags"), "text": doc.get("text")}
            times = {"start": "timestamp"}
        _redact_comments(record, collection, show_comments)
        names = [record.get("tag_type_code"), record.get("custom_name")]
        if isinstance(record.get("tags"), list):
            names.extend(record["tags"])
        names = {name.casefold() for name in names if isinstance(name, str) and name}
        if not names:
            continue
        for key, field in times.items():
            moment = _localized(doc, (field,))
            record[key] = doc[field] if moment is not None else None
        record.update(collection=collection, start_day=day, end_day=last.isoformat())
        yield record, names, first, last


def tags(samples, start, end, *, policy, tag=None, show_comments=False):
    visible = _VisibleText(policy)
    events, days = [], set()
    for event, names, first, last in _tag_events(samples, start, end, visible, show_comments):
        if tag and tag.casefold() not in names:
            continue
        events.append(event)
        first = max(first, start)
        days.update((first + timedelta(days=i)).isoformat() for i in range((min(end, last) - first).days + 1))
    return {"from": start.isoformat(), "to": end.isoformat(), "tags": events, **visible.result()}, days


def scores(samples, start, end, *, policy, show_comments=False):
    """The latest scores and sleep guidance per day, with applicable tag and rest periods."""
    days, visible = {}, _VisibleText(policy)
    for collection, day, doc in _documents(samples, (*_SCORE_FIELDS, "sleep_time", "rest_mode_period"), start, end):
        if day is None:
            continue
        if collection == "rest_mode_period":
            first = max(start, date.fromisoformat(day))
            last = min(end, _end_day(doc, first)) if doc.get("end_day") else end
            for i in range((last - first).days + 1):
                key = (first + timedelta(days=i)).isoformat()
                days.setdefault(key, {"day": key})["rest_mode"] = True
            continue
        daily = days.setdefault(day, {"day": day})
        if collection in daily:
            continue
        if collection == "sleep_time":
            fields = ("recommendation", "optimal_bedtime", "status")
            daily[collection] = visible.filter({key: doc.get(key) for key in fields})
        else:
            field = _SCORE_FIELDS[collection]
            value, contributors = doc.get(field), doc.get("contributors")
            daily[collection] = visible.filter({
                field: value if type(value) in (int, float, str) else None,
                "contributors": contributors if isinstance(contributors, dict) else None,
            })
    for event, _, first, last in _tag_events(samples, start, end, visible, show_comments):
        first = max(first, start)
        for i in range((min(end, last) - first).days + 1):
            day = (first + timedelta(days=i)).isoformat()
            days.setdefault(day, {"day": day}).setdefault("tags", []).append(event)
    return {"from": start.isoformat(), "to": end.isoformat(), "days": [days[day] for day in sorted(days)],
            **visible.result()}


def ring_status(samples, policy):
    visible = _VisibleText(policy)
    rings = [visible.filter({key: doc.get(key) for key in _RING_FIELDS})
             for _, _, doc in _documents(samples, ("ring_configuration",))]
    return {"rings": rings, **visible.result()}
