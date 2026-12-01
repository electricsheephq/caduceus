"""Oura API v2 collections and their projections into the local health vault."""
from __future__ import annotations

import json
import time
from datetime import date, datetime, time as clock_time, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from itertools import groupby, islice
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request

from .. import __version__
from ..core import sources
from ..core.contracts import ImportResult
from ..core.db import write_txn
from .apple import _key
from .hae import _Cancelled, _EntryError, _check_cancel, _date, _number, _run_lock, _utc
from .oura_auth import OuraCredentialsError, OuraReconnect, open_request
from .oura_metrics import DAILY_DOCUMENT_ORDER, DAY_METRICS, NEW_METRICS, OTHER_METRICS
from .trends import METRICS, _rollup_rows, recompute_rollups, sleep_morning, type_id

PARSER = "oura_sync"
PARSER_VERSION = "2"
BASE_URL = "https://api.ouraring.com/v2/usercollection/"
USER_AGENT = f"Caduceus/{__version__} (+https://github.com/electricsheephq/caduceus)"
MAX_DOCUMENT = 256 * 1024
MAX_PAGE = 32 * 1024 * 1024
MAX_PAGES = 50
_LEGACY_SCOPES = {
    "sleep": "daily",
    "daily_sleep": "daily",
    "daily_readiness": "daily",
    "daily_activity": "daily",
    "daily_stress": "stress",
    "daily_resilience": "stress",
    "daily_spo2": "spo2",
    "daily_cardiovascular_age": "heart_health",
    "vO2_max": "heart_health",
    "workout": "workout",
}
_COLLECTION_SCOPES = {
    **_LEGACY_SCOPES,
    "heartrate": "heartrate",
    "enhanced_tag": "tag",
    "tag": "tag",
    "session": "session",
    "rest_mode_period": "daily",
    "ring_battery_level": "ring_configuration",
    "ring_configuration": "ring_configuration",
    "sleep_time": "daily",
    "personal_info": "personal",
}
COLLECTIONS = tuple(_COLLECTION_SCOPES)
_UNDATED = frozenset(("personal_info", "ring_configuration"))
_EVENT_COLLECTIONS = frozenset(("enhanced_tag", "tag", "session", "workout"))
_EVENT_REQUEST_PADDING = timedelta(days=1)
_SERIES = {"heartrate": ("heart_rate_oura", "bpm"), "ring_battery_level": ("ring_battery", "level")}
_OVERLAP = timedelta(days=2)
_REDERIVED = "migration:oura_day_metrics_v060"
_CURSORS_SEEDED = "migration:oura_cursors_v060"
_CURSOR_HOLD_PREFIX = "oura_cursor_held:"
_PENDING_PREFIX = "oura_pending_rollup:"
_ACCOUNT_KEY = "oura_account_id"
_ACCOUNT_UNKNOWN = "The Oura account could not be verified."
_ACCOUNT_HELD = (
    "Your Oura trends were kept as they were, because the account could not be verified. They update after a "
    "verified sync: reconnect with /caduceus oura connect and approve personal info."
)
_ACCOUNT_MISMATCH = (
    "This Oura account is not the one the stored data came from; Caduceus kept all stored Oura data. "
    "Run /caduceus erase to start over."
)
_UPSERT_SAMPLE = (
    "INSERT INTO sample(source_id,type,source_name,unit,start_utc,end_utc,tz_offset_min,local_day,"
    "value,value_text,dedupe_key,provider) VALUES (?,?,'Oura',?,?,?,?,?,?,?,?,'oura') "
    "ON CONFLICT(dedupe_key) DO UPDATE SET source_id=excluded.source_id, unit=excluded.unit, "
    "start_utc=excluded.start_utc, end_utc=excluded.end_utc, tz_offset_min=excluded.tz_offset_min, local_day=excluded.local_day, "
    "value=excluded.value, value_text=excluded.value_text"
)
_SCORE_FIELDS = {
    "daily_readiness": "score", "daily_sleep": "score", "daily_activity": "score",
    "daily_resilience": "level", "daily_stress": "day_summary",
}
_SLEEP_TYPES = {"long_sleep": 1, "sleep": 0}
_STAGES = {"1": "AsleepDeep", "2": "AsleepCore", "3": "AsleepREM"}
_LEVELS = {name: rank for rank, name in enumerate(("limited", "adequate", "solid", "strong", "exceptional"), 1)}
_DAY_FIELDS = {
    "daily_readiness": {"readiness_score": "score", "temperature_deviation": "temperature_deviation"},
    "daily_sleep": {"sleep_score": "score"},
    "daily_activity": {"activity_score": "score", "steps": "steps", "active_energy": "active_calories"},
    "daily_stress": {"stress_high_minutes": "stress_high", "recovery_high_minutes": "recovery_high"},
    "daily_resilience": {"resilience_level": "level"},
    "daily_spo2": {"spo2_sleep": "spo2_percentage", "breathing_disturbance_index": "breathing_disturbance_index"},
    "daily_cardiovascular_age": {"cardiovascular_age": "vascular_age"},
    "vO2_max": {"vo2max_oura": "vo2_max"},
    "sleep": {"hrv_rmssd_sleep": "average_hrv", "lowest_heart_rate_sleep": "lowest_heart_rate",
              "average_heart_rate_sleep": "average_heart_rate", "breath_rate_sleep": "average_breath"},
}


class OuraError(Exception):
    pass


class OuraForbidden(OuraError):
    def __init__(self):
        super().__init__("Oura refused access. The Oura API needs an active Oura membership, and the scopes you approved.")


class OuraUnauthorized(OuraReconnect):
    def __init__(self):
        super().__init__("Oura did not accept the refreshed connection. Run /caduceus oura connect.")


def _retry_after(value, fallback):
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            seconds = fallback
    return min(60, max(0, seconds))


class OuraClient:
    """Reuse the active token and allow one 401-triggered refresh per sync."""

    def __init__(self, token_provider, *, opener=None, sleep=time.sleep):
        self.token_provider = token_provider
        self.opener = opener or open_request
        self.sleep = sleep
        self.skipped_documents = 0
        self.begin_sync()

    def begin_sync(self):
        self._access = None
        self._refreshed = False

    def _page(self, url, *, singleton):
        throttled, retries = 0, 0
        while True:
            try:
                request = Request(url, headers={"Authorization": "Bearer " + self._access, "Accept": "application/json",
                                                "User-Agent": USER_AGENT})
                with self.opener(request, timeout=30) as response:
                    body = response.read(MAX_PAGE + 1)
                if len(body) > MAX_PAGE:
                    raise OuraError("Oura returned a page that was too large to read.")
                page = json.loads(body)
                if not isinstance(page, dict) or (not singleton and not isinstance(page.get("data"), list)):
                    raise OuraError("Oura returned an unreadable collection page.")
                return page
            except HTTPError as exc:
                with exc:
                    status = exc.code
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                if status == 401:
                    if self._refreshed:
                        raise OuraUnauthorized() from None
                    self._access = self.token_provider(rejected=self._access)
                    self._refreshed = True
                elif status == 403:
                    raise OuraForbidden() from None
                elif status == 429 and throttled < 2:
                    throttled += 1
                    self.sleep(_retry_after(retry_after, 1))
                elif 500 <= status < 600 and retries < 2:
                    self.sleep(_retry_after(retry_after, (2, 6)[retries]))
                    retries += 1
                else:
                    raise OuraError(f"The Oura API request failed (HTTP {status}).") from None
            except (OSError, HTTPException, ValueError, RecursionError):
                raise OuraError("The Oura API request could not be read.") from None

    def list(self, collection, start_date, end_date):
        if collection not in COLLECTIONS:
            raise OuraError("Unsupported Oura collection.")
        if self._access is None:
            self._access = self.token_provider()
        if collection in _UNDATED:
            query = {}
        else:
            suffix = "datetime" if collection in _SERIES else "date"
            query = {f"start_{suffix}": str(start_date), f"end_{suffix}": str(end_date)}
        singleton = collection == "personal_info"
        documents = []
        for _ in range(MAX_PAGES):
            url = BASE_URL + collection + ("?" + urlencode(query) if query else "")
            page = self._page(url, singleton=singleton)
            records = [_without_email(page)] if singleton else page["data"]
            for doc in records:
                try:
                    size = len(_json(doc).encode())
                except (ValueError, RecursionError):
                    size = None
                if size is None or size > MAX_DOCUMENT:
                    self.skipped_documents += 1
                else:
                    documents.append(doc)
            cursor = None if singleton else page.get("next_token")
            if cursor is None or cursor == "":
                return documents
            if not isinstance(cursor, str):
                raise OuraError("Oura returned an unreadable page cursor.")
            query["next_token"] = cursor
        raise OuraError("Oura returned more than 50 pages for a collection request.")


def _without_email(doc):
    return {key: value for key, value in doc.items() if key != "email"}


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _day(doc):
    raw = doc.get("day") or doc.get("start_day")
    if not isinstance(raw, str):
        return None
    try:
        day = date.fromisoformat(raw)
        return day if day.isoformat() == raw else None
    except ValueError:
        return None


def _localized(doc, fields=("bedtime_start", "timestamp", "start_datetime", "bedtime_end", "end_datetime")):
    for field in fields:
        value = doc.get(field)
        if value is not None:
            try:
                return _date(value)
            except _EntryError:
                pass
    return None


def _sleep_observation(day, doc):
    if day is None or doc.get("type") == "deleted" or (moment := _localized(doc)) is None:
        return None
    bedtime = doc.get("bedtime_start")
    # Match the legacy SQL ordering of NULL, numeric and text JSON scalars.
    if bedtime is None:
        ordered_bedtime = (0, 0)
    elif isinstance(bedtime, (int, float)):
        ordered_bedtime = (1, bedtime)
    else:
        ordered_bedtime = (2, bedtime if isinstance(bedtime, str) else _json(bedtime))
    return (day, ordered_bedtime), moment.utcoffset()


def _stored_sleep_observation(samples, shadowed=()):
    for ident, day, raw in samples.execute(
        "SELECT document_id,day,record_json FROM oura_document WHERE collection='sleep' AND day IS NOT NULL "
        f"ORDER BY day DESC, json_extract(record_json,'$.bedtime_start') DESC, {DAILY_DOCUMENT_ORDER}"
    ):
        if ident not in shadowed and (night := _sleep_observation(day, json.loads(raw))) is not None:
            return night
    return None


def _recent_sleep_offset(samples):
    stored = _stored_sleep_observation(samples)
    return stored[1] if stored is not None else timedelta()


def _sleep_bounds_offset(samples, observed):
    """Choose bounds from the stored nights with eligible replies superimposed by document ID."""
    stored = _stored_sleep_observation(samples, observed)
    best = (*stored[0], -1) if stored is not None else None
    offset = stored[1] if stored is not None else timedelta()
    for ident in sorted(observed):
        order, night = observed[ident]
        if night is not None:
            key = *night[0], order
            if best is None or key > best:
                best, offset = key, night[1]
    return offset


def _sample(source_id, metric, day, start, end, offset, *, value=None, stage=None):
    kind = type_id(metric)
    first, last = _utc(start), _utc(end)
    key = ["oura", kind, day] if stage is None else ["oura", "sleep", first, last, stage]
    return (source_id, kind, METRICS[metric][1], first, last, int(offset.total_seconds() // 60),
            day, value, stage, _key(key))


def _numeric(raw):
    try:
        return _number(raw)
    except _EntryError:
        return None


def _daily_sample(source_id, metric, day, offset, value):
    start = datetime.combine(day, clock_time.min, timezone(offset))
    return _sample(source_id, metric, day.isoformat(), start, start + timedelta(days=1), offset, value=value)


def _point_sample(source_id, metric, moment, offset, day, value, *, key_time, text=None):
    kind, unit, _ = METRICS[metric]
    utc = _utc(moment)
    return (source_id, kind, unit, utc, utc, int(offset.total_seconds() // 60), day.isoformat(),
            value, text, _key(["oura", kind, key_time]))


def _hrv_samples(doc, day, source_id):
    series = doc.get("hrv")
    if not isinstance(series, dict) or not isinstance(series.get("items"), list):
        return
    start = _localized(series, ("timestamp",))
    interval = _numeric(series.get("interval"))
    if start is None or interval is None or interval <= 0:
        return
    for i, raw in enumerate(series["items"]):
        value = _numeric(raw)
        if value is not None:
            try:
                moment = start + timedelta(seconds=i * interval)
                yield _point_sample(source_id, "hrv_rmssd", moment, start.utcoffset(), day, value,
                                    key_time=_utc(moment))
            except OverflowError:
                return


def _day_samples(collection, doc, day, source_id, fallback, *, new_only=False):
    moment = _localized(doc)
    offset = moment.utcoffset() if moment is not None else fallback
    if not new_only:
        for metric, field in _DAY_FIELDS.get(collection, {}).items():
            raw = doc.get(field)
            if metric == "spo2_sleep":
                raw = raw.get("average") if isinstance(raw, dict) else None
            elif metric == "resilience_level":
                raw = _LEVELS.get(raw) if isinstance(raw, str) else None
            value = _numeric(raw)
            if value is not None and metric in ("stress_high_minutes", "recovery_high_minutes"):
                value /= 60
            yield _daily_sample(source_id, metric, day, offset, value)
    for metric, unit, path in DAY_METRICS.get(collection, ()):
        parent, dot, field = path.partition(".")
        raw = doc.get(parent)
        if dot:
            raw = raw.get(field) if isinstance(raw, dict) else None
        value = _numeric(raw)
        if value is not None and unit == "min":
            value /= 60
        yield _daily_sample(source_id, metric, day, offset, value)
    if collection == "sleep":
        yield from _hrv_samples(doc, day, source_id)


def _period_type(doc):
    raw = doc.get("type")
    return _SLEEP_TYPES.get(raw) if isinstance(raw, str) else None


def _period_rank(doc):
    duration = _numeric(doc.get("total_sleep_duration"))
    if duration is None:
        duration = _numeric(doc.get("time_in_bed"))
    if duration is None:
        start = _localized(doc, ("bedtime_start",))
        end = _localized(doc, ("bedtime_end",))
        duration = (end - start).total_seconds() if start and end else 0
    return _period_type(doc), duration


def _sleep_ranges(doc):
    start = _localized(doc, ("bedtime_start",))
    if start is None:
        return
    phases = doc.get("sleep_phase_5_min")
    if isinstance(phases, str) and phases:
        elapsed = 0
        for phase, group in groupby(phases):
            end = elapsed + 300 * sum(1 for _ in group)
            if phase in _STAGES:
                yield start + timedelta(seconds=elapsed), start + timedelta(seconds=end), _STAGES[phase]
            elapsed = end
    else:
        seconds = _numeric(doc.get("total_sleep_duration"))
        if seconds is not None and 0 < seconds <= 86400:
            yield start, start + timedelta(seconds=seconds), "AsleepUnspecified"


def _sleep_intervals(doc, first, last):
    for start, end, stage in _sleep_ranges(doc):
        while start < end:
            day = sleep_morning(start)
            stop = min(end, datetime.combine(day, clock_time(12), start.tzinfo))
            if first <= day <= last:
                yield day, start, stop, stage
            start = stop


def _sleep_samples(doc, source_id, first, last, *, mornings=None):
    for day, start, stop, stage in _sleep_intervals(doc, first, last):
        if mornings is None or day in mornings:
            yield _sample(source_id, "sleep_hours", day.isoformat(), start, stop, start.utcoffset(),
                          stage="HKCategoryValueSleepAnalysis" + stage)


def _main_day_documents(collection, entries):
    chosen = {}
    for day, doc, source_id in entries:
        if collection == "sleep":
            if _period_type(doc) is None:
                continue
            if day in chosen and _period_rank(doc) <= _period_rank(chosen[day][0]):
                continue
        chosen[day] = (doc, source_id)
    return chosen


def _event_totals(collection, events, day, source_id, fallback):
    totals, offset = {}, fallback

    def add(metric, value):
        if value is not None:
            totals[metric] = totals.get(metric, 0) + value

    for doc in events:
        start = _localized(doc, ("start_datetime",))
        end = _localized(doc, ("end_datetime",))
        if start is not None:
            offset = start.utcoffset()
        if start is not None and end is not None and end >= start:
            add(collection + "_minutes", (end - start).total_seconds() / 60)
        if collection == "session":
            add("session_count", 1)
        else:
            add("workout_calories", _numeric(doc.get("calories")))
            add("workout_distance", _numeric(doc.get("distance")))
    for metric, _, _ in OTHER_METRICS[collection]:
        yield _daily_sample(source_id, metric, day, offset, totals.get(metric))


def _clear_window(samples, kinds, first, last, counts):
    counts["samples_replaced"] += samples.execute(
        f"DELETE FROM sample WHERE provider='oura' AND type IN ({','.join('?' for _ in kinds)}) "
        "AND local_day BETWEEN ? AND ?", (*kinds, first.isoformat(), last.isoformat())).rowcount


def _daily_kinds(collection):
    return (tuple(type_id(metric) for metric in _DAY_FIELDS[collection]) +
            tuple(type_id(metric) for metric, _, _ in DAY_METRICS.get(collection, ())))


def _daily_winner(samples, collection, day):
    return samples.execute(
        "SELECT d.document_id,d.record_json,d.source_id,o.offset_min FROM oura_document d "
        "LEFT JOIN oura_observation o USING(collection,document_id) WHERE d.collection=? AND d.day=? "
        f"ORDER BY {DAILY_DOCUMENT_ORDER} LIMIT 1", (collection, day.isoformat())).fetchone()


def _rebuild_daily(samples, collection, days, offset, counts, cancel):
    """Rebuild affected days using the winner's recorded offset when available."""
    kinds = _daily_kinds(collection)
    for day in sorted(days):
        _check_cancel(cancel)
        winner = _daily_winner(samples, collection, day)
        _clear_window(samples, kinds, day, day, counts)
        if winner is not None:
            _, raw, source_id, minutes = winner
            fallback = offset if minutes is None else timedelta(minutes=minutes)
            _store_samples(samples, _day_samples(collection, json.loads(raw), day, source_id, fallback), counts)


def _replace_window_samples(samples, collection, documents, source_id, first, last, offset, counts, cancel, moved=()):
    event_totals = collection in ("session", "workout")
    if event_totals:
        kinds = tuple(kind for _, kind, _ in OTHER_METRICS[collection])
    elif collection in _DAY_FIELDS:
        kinds = _daily_kinds(collection)
    else:
        return
    sleep = collection == "sleep"
    if sleep:
        kinds += (type_id("sleep_hours"), type_id("hrv_rmssd"))
        offset = _recent_sleep_offset(samples)
    if not (sleep or event_totals):
        # Only a returned record or a departing winner can change the stored projection.
        days = set(moved) | {day for day, _ in documents if day is not None}
        _rebuild_daily(samples, collection, days, offset, counts, cancel)
        return
    # The night and event totals follow the whole reply, so a reissued night or deleted event drops out.
    _clear_window(samples, kinds, first, last, counts)

    if sleep:
        # A period returned for the previous day can reach the first noon-to-noon night.
        for _, doc in documents:
            _check_cancel(cancel)
            if _period_type(doc) is not None:
                _store_samples(samples, _sleep_samples(doc, source_id, first, last), counts)
    in_window = ((day, doc, source_id) for day, doc in documents if day is not None and first <= day <= last)
    if event_totals:
        events = {day: [] for day in moved}
        for day, doc in documents:
            if day is not None and (first <= day <= last or day in events):
                events.setdefault(day, []).append(doc)
        for day, day_docs in events.items():
            _check_cancel(cancel)
            if not first <= day <= last:
                _clear_window(samples, kinds, day, day, counts)
            if day_docs:
                _store_samples(samples, _event_totals(collection, day_docs, day, source_id, offset), counts)
    else:
        for day, (doc, doc_source_id) in _main_day_documents(collection, in_window).items():
            _check_cancel(cancel)
            _store_samples(samples, _day_samples(collection, doc, day, doc_source_id, offset), counts)


def _project_inserted(samples, collection, inserted, reply, source_id, first, last, offset, counts, cancel):
    """Rebuild days affected by new sleep or event IDs from this reply's accepted versions."""
    if collection in ("session", "workout"):
        kinds = tuple(kind for _, kind, _ in OTHER_METRICS[collection])
        events = {day: [] for day, _ in inserted if day is not None}
        for day, doc, _ in reply:
            if day in events:
                events[day].append(doc)
        for day, docs in events.items():
            _check_cancel(cancel)
            _clear_window(samples, kinds, day, day, counts)
            _store_samples(samples, _event_totals(collection, docs, day, source_id, offset), counts)
        return

    nights, mornings = set(), set()
    for day, doc in inserted:
        _check_cancel(cancel)
        if _period_type(doc) is None:
            continue
        if day is not None and first <= day <= last:
            nights.add(day)
        mornings.update(day for day, *_ in _sleep_intervals(doc, first, last))
    for morning in sorted(mornings):
        _check_cancel(cancel)
        _clear_window(samples, (type_id("sleep_hours"),), morning, morning, counts)
    if mornings:
        for _, doc, origin in reply:
            _check_cancel(cancel)
            if _period_type(doc) is not None:
                _store_samples(samples, _sleep_samples(doc, origin, first, last, mornings=mornings), counts)
    kinds = _daily_kinds("sleep") + (type_id("hrv_rmssd"),)
    offset = _recent_sleep_offset(samples)
    winners = _main_day_documents("sleep", (entry for entry in reply if entry[0] in nights))
    for day, (doc, origin) in winners.items():
        _check_cancel(cancel)
        _clear_window(samples, kinds, day, day, counts)
        _store_samples(samples, _day_samples("sleep", doc, day, origin, offset), counts)


def _store_collection(samples, collection, docs, src, first, last, today, counts, cancel, offset, *, complete):
    if collection in _SERIES:
        _store_series(samples, collection, docs, src.id, first, last, offset, counts, cancel)
        return
    documents = {}
    skipped = counts["documents_skipped"]
    for doc in docs:
        _check_cancel(cancel)
        day = _day(doc) if isinstance(doc, dict) else None
        if day is not None and day > today:
            continue
        ident = doc.get("id") if isinstance(doc, dict) else None
        if not isinstance(ident, str) or not ident.strip():
            counts["documents_skipped"] += 1
            continue
        documents[ident] = (day, _without_email(doc) if collection == "personal_info" else doc)
    complete = complete and counts["documents_skipped"] == skipped
    daily = collection in _DAY_FIELDS and collection != "sleep"
    partial_reply = not complete and collection in ("sleep", "session", "workout")
    with write_txn(samples):
        stored = {}
        event_totals = collection in ("session", "workout")
        if daily or event_totals or partial_reply:
            stored = {row[0]: row[1:] for row in _stored_rows(samples, collection, list(documents),
                                                             with_records=partial_reply)}
        moved = set()
        if complete:
            for ident, (old,) in stored.items():
                new = documents[ident][0]
                if old is not None and old != (new.isoformat() if new else None):
                    try:
                        old_day = date.fromisoformat(old)
                    except ValueError:
                        continue
                    if event_totals:
                        if first - _EVENT_REQUEST_PADDING <= old_day <= last + _EVENT_REQUEST_PADDING:
                            moved.add(old_day)
                            if new is not None:
                                moved.add(new)
                    elif _daily_winner(samples, collection, old_day)[0] == ident:
                        moved.add(old_day)
        inserted = {ident: entry for ident, entry in documents.items() if ident not in stored}
        fetched = _fetch_time(samples, collection)
        conflict = ("DO UPDATE SET source_id=excluded.source_id, day=excluded.day, "
                    "record_json=excluded.record_json, fetched_at=excluded.fetched_at") if complete else "DO NOTHING"
        samples.executemany(
            "INSERT INTO oura_document(source_id,collection,document_id,day,record_json,fetched_at) VALUES (?,?,?,?,?,?) "
            f"ON CONFLICT(collection,document_id) {conflict}",
            ((src.id, collection, ident, day.isoformat() if day else None, _json(doc), fetched)
             for ident, (day, doc) in documents.items()))
        if daily:
            observed = documents if complete else inserted
            samples.executemany(
                "INSERT INTO oura_observation(collection,document_id,offset_min) VALUES (?,?,?) "
                "ON CONFLICT(collection,document_id) DO UPDATE SET offset_min=excluded.offset_min",
                ((collection, ident, int(offset.total_seconds() // 60)) for ident in observed))
        _check_cancel(cancel)
        if complete:
            _replace_window_samples(samples, collection, documents.values(), src.id, first, last, offset, counts, cancel,
                                    moved=moved)
        elif daily or partial_reply:
            if inserted and daily:
                days = {day for day, _ in inserted.values() if day is not None}
                _rebuild_daily(samples, collection, days, offset, counts, cancel)
            elif inserted:
                reply = {ident: (day, doc, src.id) for ident, (day, doc) in documents.items()}
                for ident, (day, raw, origin) in stored.items():
                    reply[ident] = (date.fromisoformat(day) if day else None, json.loads(raw), origin)
                _project_inserted(samples, collection, inserted.values(), reply.values(), src.id, first, last,
                                  offset, counts, cancel)
    counts["documents"][collection] += len(documents)
    if collection == "sleep":
        return {ident: _sleep_observation(day.isoformat() if day is not None else None, doc)
                for ident, (day, doc) in documents.items()}


def _stored_rows(samples, collection, idents, *, with_records):
    fields = "document_id,day,record_json,source_id" if with_records else "document_id,day"
    for i in range(0, len(idents), 500):
        chunk = idents[i:i + 500]
        yield from samples.execute(
            f"SELECT {fields} FROM oura_document WHERE collection=? AND document_id IN ({','.join('?' for _ in chunk)})",
            (collection, *chunk))


def _fetch_time(samples, collection):
    """Now, or just after the collection's newest stored read, so the latest read always sorts last."""
    now = datetime.now(timezone.utc)
    newest = samples.execute("SELECT max(fetched_at) FROM oura_document WHERE collection=?", (collection,)).fetchone()[0]
    try:
        newest = datetime.fromisoformat(newest) if newest else None
    except ValueError:
        newest = None
    if newest is not None and newest.tzinfo is not None and newest >= now:
        now = newest + timedelta(microseconds=1)
    return now.isoformat()


def _store_series(samples, collection, docs, source_id, first, last, offset, counts, cancel):
    metric, field = _SERIES[collection]
    zone = timezone(offset)

    def entries():
        for doc in docs:
            if not isinstance(doc, dict):
                counts["documents_skipped"] += 1
                continue
            moment = _localized(doc, ("timestamp",))
            value = _numeric(doc.get(field))
            if moment is None or value is None:
                counts["documents_skipped"] += 1
                continue
            local = moment.astimezone(zone)
            if first <= local.date() <= last:
                if collection == "heartrate":
                    source = doc.get("source")
                    text = source if isinstance(source, str) else None
                elif doc.get("charging") is True:
                    text = "charging"
                elif doc.get("in_charger") is True:
                    text = "in_charger"
                else:
                    text = ""
                yield _point_sample(source_id, metric, moment, offset, local.date(), value,
                                    key_time=doc["timestamp"], text=text)

    with write_txn(samples):
        pending = iter(entries())
        while batch := list(islice(pending, 250)):
            _check_cancel(cancel)
            keys = {row[-1] for row in batch}
            exists = samples.execute(
                f"SELECT count(*) FROM sample WHERE dedupe_key IN ({','.join('?' for _ in keys)})", tuple(keys))
            counts["samples_replaced"] += exists.fetchone()[0] + len(batch) - len(keys)
            samples.executemany(_UPSERT_SAMPLE, batch)
            counts["samples"] += len(batch)


def _store_samples(samples, rows, counts):
    for row in rows:
        *_, value, text, key = row
        if value is None and text is None:
            counts["samples_replaced"] += samples.execute("DELETE FROM sample WHERE dedupe_key=?", (key,)).rowcount
            continue
        if samples.execute("SELECT 1 FROM sample WHERE dedupe_key=?", (key,)).fetchone():
            counts["samples_replaced"] += 1
        samples.execute(_UPSERT_SAMPLE, row)
        counts["samples"] += 1


def _marked(samples, key):
    return samples.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone() is not None


def _mark(samples, key):
    samples.execute("INSERT INTO settings(key,value_json,updated_at) VALUES (?,'true',?)",
                    (key, datetime.now(timezone.utc).isoformat()))


def _publish_pending(samples, preference, eligible):
    if not eligible:
        return []
    with write_txn(samples):
        pending = {key.removeprefix(_PENDING_PREFIX): key for (key,) in samples.execute(
            "SELECT key FROM settings WHERE key GLOB ?", (_PENDING_PREFIX + "*",))}
        ready = pending.keys() & eligible
        if not ready:
            return []
        deferred = pending.keys() - ready
        if deferred:
            keep = {metric for collection in deferred for metric in _DAY_FIELDS.get(collection, ())}
            keep.update(metric for collection in deferred
                        for metric, *_ in (*DAY_METRICS.get(collection, ()), *OTHER_METRICS.get(collection, ())))
            if "sleep" in deferred:
                keep.add("sleep_hours")
            warnings = recompute_rollups(samples, preference, keep=keep)
        else:
            warnings = recompute_rollups(samples, preference)
        samples.executemany("DELETE FROM settings WHERE key=?", ((pending[name],) for name in sorted(ready)))
    return warnings


def rederive(samples):
    """Project new metrics from 0.5.x documents once, without changing the existing rollups."""
    if _marked(samples, _REDERIVED):
        return
    with write_txn(samples):
        if _marked(samples, _REDERIVED):
            return
        fallback = _recent_sleep_offset(samples)
        counts = {"samples": 0, "samples_replaced": 0}
        for collection in (*DAY_METRICS, "workout", "session"):
            rows = samples.execute(
                "SELECT day,record_json,source_id FROM oura_document WHERE collection=? AND day IS NOT NULL "
                "ORDER BY day, fetched_at, document_id DESC", (collection,))
            for day, group in groupby(rows, key=lambda row: row[0]):
                when = date.fromisoformat(day)
                entries = [(when, json.loads(raw), src) for _, raw, src in group]
                if collection in ("workout", "session"):
                    events = (doc for _, doc, _ in entries)
                    _store_samples(samples, _event_totals(collection, events, when, entries[-1][2], fallback), counts)
                    continue
                chosen = _main_day_documents(collection, entries)
                for doc, src in chosen.values():
                    _store_samples(samples, _day_samples(collection, doc, when, src, fallback, new_only=True), counts)
        rows = _rollup_rows(samples)[0] if counts["samples"] else ()
        samples.executemany(
            "INSERT INTO daily_rollup(metric,day,value,n,source_name,calc_version) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(metric,day) DO UPDATE SET value=excluded.value,n=excluded.n,"
            "source_name=excluded.source_name,calc_version=excluded.calc_version",
            (row for row in rows if row[0] in NEW_METRICS))
        _mark(samples, _REDERIVED)


def source_for(vault):
    return sources.virtual_source(vault, PARSER, "oura", "Oura Ring (Oura API)")


def _account_established(samples):
    """True when the vault holds data tied to a known Oura account: a recorded id or a saved profile."""
    if samples.execute("SELECT 1 FROM settings WHERE key=?", (_ACCOUNT_KEY,)).fetchone():
        return True
    return any(ident.strip() for (ident,) in samples.execute(
        "SELECT document_id FROM oura_document WHERE collection='personal_info'"))


def _account_warning(samples, docs):
    current = docs[0].get("id") if len(docs) == 1 and isinstance(docs[0], dict) else None
    if not isinstance(current, str) or not current.strip():
        return _ACCOUNT_UNKNOWN
    row = samples.execute("SELECT value_json FROM settings WHERE key=?", (_ACCOUNT_KEY,)).fetchone()
    if row is not None:
        recorded = json.loads(row[0])
    else:
        # A vault upgraded from 0.6.0 may already have a saved profile.
        # A blank saved id is not account evidence.
        profiles = [ident for (ident,) in samples.execute(
            "SELECT document_id FROM oura_document WHERE collection='personal_info'") if ident.strip()]
        if len(profiles) > 1:
            return _ACCOUNT_UNKNOWN
        recorded = profiles[0] if profiles else current
        if current != recorded:
            return _ACCOUNT_MISMATCH
        with write_txn(samples):
            samples.execute("INSERT INTO settings(key,value_json,updated_at) VALUES (?,?,?)",
                            (_ACCOUNT_KEY, _json(recorded), datetime.now(timezone.utc).isoformat()))
    return None if current == recorded else _ACCOUNT_MISMATCH


def _set_cursor(samples, collection, day):
    samples.execute(
        "INSERT INTO oura_cursor(collection,next_day,updated_at) VALUES (?,?,?) "
        "ON CONFLICT(collection) DO UPDATE SET next_day=excluded.next_day, updated_at=excluded.updated_at",
        (collection, day.isoformat(), datetime.now(timezone.utc).isoformat()))


def _legacy_cursor_starts(samples, vault, source_id):
    if _marked(samples, _CURSORS_SEEDED):
        return None
    legacy = vault.execute(
        "SELECT json_extract(counts_json,'$.through') FROM import_run WHERE source_id=? AND parser=? "
        "AND parser_version='1' AND status='succeeded' ORDER BY id DESC LIMIT 1", (source_id, PARSER)).fetchone()
    if not legacy or not legacy[0]:
        return {}
    start = date.fromisoformat(legacy[0]) - _OVERLAP
    return {name: start for (name,) in samples.execute("SELECT DISTINCT collection FROM oura_document")
            if name in _LEGACY_SCOPES}


def _windows(collection, since, today):
    if collection in _UNDATED:
        yield None, None
        return
    days = 7 if collection in _SERIES else 90
    while since <= today:
        end = min(today, since + timedelta(days=days - 1))
        yield since, end
        since = end + timedelta(days=1)


def _request_bounds(collection, first, last, offset):
    if collection in _UNDATED:
        return None, None
    stop = last + timedelta(days=1)
    if collection in _SERIES:
        zone = timezone(offset)
        return tuple(_utc(datetime.combine(day, clock_time.min, zone)) for day in (first, stop))
    if collection in _EVENT_COLLECTIONS:
        # One spare day on each side: Oura may filter events by a date other than the stored day.
        return (first - _EVENT_REQUEST_PADDING).isoformat(), (stop + _EVENT_REQUEST_PADDING).isoformat()
    start = first - timedelta(days=1) if collection == "sleep" else first
    return start.isoformat(), stop.isoformat()


def _sync_windows(client, collections, samples, vault, run, src, backfill_days, today, counts, warnings, cancel,
                  skipped_by_collection, advances, publishable):
    """Return False if the account check stops the sync before any samples writes."""
    cursors, held = {}, set()
    has_profile = "personal_info" in collections
    total = 0
    legacy_starts = None

    def planned_windows():
        nonlocal total, legacy_starts
        if has_profile:
            yield "personal_info", [(None, None)]
        # A mismatched profile must stop the run before seeding or moving cursors.
        legacy_starts = _legacy_cursor_starts(samples, vault, src.id)
        floor = today - timedelta(days=3650)
        cursors.update((name, date.fromisoformat(day)) for name, day in
                       samples.execute("SELECT collection,next_day FROM oura_cursor"))
        dated = [name for name in collections if name not in _UNDATED]
        held.update(name for name in dated if _marked(samples, _CURSOR_HOLD_PREFIX + name))
        starts = dict.fromkeys(dated, today - timedelta(days=backfill_days))
        for name in dated:
            start = cursors.get(name, (legacy_starts or {}).get(name))
            if start is not None:
                starts[name] = start if name in held else max(floor, start)
        counts.update(since=min(starts.values(), default=today).isoformat(), through=today.isoformat())
        windows = {name: list(_windows(name, starts.get(name), today)) for name in collections
                   if name != "personal_info"}
        total = sum(map(len, windows.values())) + int(has_profile)
        if has_profile:
            sources.update_progress(vault, run.id, {"windows_done": counts["windows"], "windows_total": total})
        yield from windows.items()

    def remember_boundary(collection, start, incomplete):
        if collection not in cursors:
            _set_cursor(samples, collection, start)
            cursors[collection] = start
        if incomplete and collection not in held:
            _mark(samples, _CURSOR_HOLD_PREFIX + collection)
            held.add(collection)

    denied = []
    attempted = 0
    offset = _recent_sleep_offset(samples)
    daily_offset = offset
    observed_sleep = {}
    account_warning = _ACCOUNT_UNKNOWN
    profile_refreshed = False
    hold_warned = False

    def account_holds_read():
        return ((account_warning is not None or getattr(client, "_refreshed", False) != profile_refreshed)
                and _account_established(samples))

    if not has_profile:
        warnings.append(account_warning)
    for collection, ranges in planned_windows():
        attempted += bool(ranges)
        failed = False
        held_read = False
        for first, last in ranges:
            _check_cancel(cancel)
            skipped = getattr(client, "skipped_documents", 0)
            skipped_before = counts["documents_skipped"]
            try:
                docs = client.list(collection, *_request_bounds(collection, first, last, offset))
            except (OuraUnauthorized, OuraError) as exc:
                if (first is not None and getattr(client, "skipped_documents", 0) > skipped
                        and not account_holds_read()):
                    # A later page can fail after an earlier page skipped a record.
                    _check_cancel(cancel)
                    with write_txn(samples):
                        remember_boundary(collection, ranges[0][0], incomplete=True)
                if isinstance(exc, (OuraUnauthorized, OuraForbidden)):
                    denied.append(exc)
                    counts["collections_skipped"][collection] = "not allowed by Oura"
                    warnings.append(f"Oura {collection} not allowed by Oura; reconnect to approve it.")
                    break
                failed = True
                counts["windows_failed"] += 1
                window = f" {first} to {last}" if first is not None else ""
                warnings.append(f"Oura {collection}{window}: the request could not be read.")
            else:
                _check_cancel(cancel)
                client_skipped = getattr(client, "skipped_documents", 0) - skipped
                refreshed = getattr(client, "_refreshed", False)
                if collection == "personal_info" and not client_skipped:
                    account_warning = _account_warning(samples, docs)
                    if account_warning == _ACCOUNT_MISMATCH:
                        return False
                    profile_refreshed = refreshed
                elif account_warning is None and refreshed != profile_refreshed:
                    # A reconnect can replace the credential on a 401. The old check no longer covers this reply.
                    account_warning = _ACCOUNT_UNKNOWN
                    warnings.append(account_warning)
                # Keep unverified replies out of the stored pool once the vault is tied to an account.
                hold = account_holds_read()
                held_read |= hold
                if hold and not hold_warned:
                    warnings.append(_ACCOUNT_HELD)
                    hold_warned = True
                sample_counts = counts["samples"], counts["samples_replaced"]
                try:
                    if not hold:
                        with write_txn(samples):
                            document_offset = offset if collection in _SERIES or collection == "sleep" else daily_offset
                            observed = _store_collection(samples, collection, docs, src, first, last, today, counts,
                                                         cancel, document_offset, complete=not client_skipped)
                            if first is not None:
                                # Commit the initial retry boundary with the first stored window.
                                incomplete = bool(client_skipped) or counts["documents_skipped"] > skipped_before
                                remember_boundary(collection, ranges[0][0], incomplete)
                            changed = sample_counts != (counts["samples"], counts["samples_replaced"])
                            if changed and not _marked(samples, _PENDING_PREFIX + collection):
                                _mark(samples, _PENDING_PREFIX + collection)
                        if observed:
                            # Window order remains monotonic even if a partial read stores no records or the clock moves.
                            observed_sleep.update((ident, (counts["windows"], night))
                                                  for ident, night in observed.items())
                        publishable.add(collection)
                except BaseException:
                    # A rolled back window must not count as a committed sample change.
                    counts["samples"], counts["samples_replaced"] = sample_counts
                    raise
            finally:
                counts["documents_skipped"] += getattr(client, "skipped_documents", 0) - skipped
                window_skipped = counts["documents_skipped"] - skipped_before
                if window_skipped:
                    skipped_by_collection[collection] = skipped_by_collection.get(collection, 0) + window_skipped
                if collection == "personal_info" and account_warning:
                    warnings.append(account_warning)
                counts["windows"] += 1
                if collection != "personal_info":
                    sources.update_progress(vault, run.id, {"windows_done": counts["windows"], "windows_total": total})
        else:
            _check_cancel(cancel)
            if not ranges:
                counts["collections_skipped"][collection] = "cursor is after today"
            elif failed:
                counts["collections_skipped"][collection] = "one or more requests could not be read"
            elif held_read:
                counts["collections_skipped"][collection] = "retry requires a verified Oura account"
            elif collection in skipped_by_collection:
                counts["collections_skipped"][collection] = "one or more replies contained skipped documents"
            else:
                if collection not in _UNDATED:
                    advances.append((collection, collection in held))
                counts["collections_read"].append(collection)
        if collection == "sleep":
            offset = _recent_sleep_offset(samples)
            daily_offset = _sleep_bounds_offset(samples, observed_sleep) if observed_sleep else offset
    # Plan from the legacy watermark immediately. Persist remaining seeds only after a read on an eligible account.
    if legacy_starts is not None and not account_holds_read():
        with write_txn(samples):
            if not _marked(samples, _CURSORS_SEEDED):
                for name, start in legacy_starts.items():
                    if name not in cursors:
                        _set_cursor(samples, name, start)
                _mark(samples, _CURSORS_SEEDED)
    if denied and len(denied) == attempted:
        # A run without any readable collection still gives the actionable account error.
        raise next((exc for exc in denied if isinstance(exc, OuraUnauthorized)), denied[0])
    return True


def sync_oura(client, samples, vault, *, backfill_days, today, preference=None, cancel=None, scopes=None) -> ImportResult:
    src = source_for(vault)
    run = sources.begin_run(vault, src, PARSER, PARSER_VERSION)
    counts = {"documents": dict.fromkeys(COLLECTIONS, 0), "documents_skipped": 0, "samples": 0,
              "samples_replaced": 0, "windows": 0, "windows_failed": 0,
              "collections_read": [], "collections_skipped": {}}
    warnings, status = [], "succeeded"
    skipped_by_collection = {}
    advances, publishable = [], set()
    unapproved = [name for name, scope in _COLLECTION_SCOPES.items() if scopes and scope not in scopes]
    collections = [name for name in COLLECTIONS if name not in unapproved]
    if "personal_info" in collections:
        collections.remove("personal_info")
        collections.insert(0, "personal_info")
    if unapproved:
        counts["collections_skipped"].update(dict.fromkeys(unapproved, "scope not approved"))
        warnings.append(f"Oura collections {', '.join(unapproved)} were not approved on Oura's consent page; "
                        "run /caduceus oura connect again to approve it.")
    try:
        with _run_lock(samples, vault, run.id, cancel, waiting_for="another health import or sync"):
            begin_sync = getattr(client, "begin_sync", None)
            if begin_sync is not None:
                begin_sync()
            account_matches = True
            try:
                account_matches = _sync_windows(client, collections, samples, vault, run, src, backfill_days, today,
                                                counts, warnings, cancel, skipped_by_collection, advances, publishable)
                _check_cancel(cancel)
            except _Cancelled:
                advances.clear()
                raise
            finally:
                if account_matches:
                    if advances:
                        with write_txn(samples):
                            for name, was_held in advances:
                                _set_cursor(samples, name, today - _OVERLAP)
                                if was_held:
                                    samples.execute("DELETE FROM settings WHERE key=?", (_CURSOR_HOLD_PREFIX + name,))
                    warnings.extend(_publish_pending(samples, preference, publishable))
            if not account_matches or counts["windows_failed"] or not counts["windows"]:
                status = "failed"
                if collections and counts["windows_failed"] == counts["windows"]:
                    warnings.append("None of Oura's requests could be read. The next sync reads these days again.")
    except _Cancelled:
        status = "cancelled"
    except (OuraCredentialsError, OuraReconnect, OuraForbidden) as exc:
        status = "failed"
        warnings.append(str(exc))
    except Exception:
        status = "failed"
        warnings.append("Oura sync failed. The next sync reads these days again.")
    if skipped_by_collection:
        detail = ", ".join(f"{name} skipped {num} document{'s' if num != 1 else ''}"
                           for name, num in skipped_by_collection.items())
        warnings.append(f"Oura {detail}. Incomplete windows were kept for retry.")
    if status != "succeeded":
        for name in collections:
            if name not in counts["collections_read"]:
                reason = "sync cancelled" if status == "cancelled" else "sync ended before completion"
                counts["collections_skipped"].setdefault(name, reason)
    sources.finish_import(vault, run.id, counts=counts, status=status, errors=warnings)
    return ImportResult(status, run.id, src.id, counts, warnings)
