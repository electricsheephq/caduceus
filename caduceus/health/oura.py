"""Oura API v2 collections and their projections into the local health vault."""
from __future__ import annotations

import json
import time
from datetime import date, datetime, time as clock_time, timedelta, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from itertools import groupby
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request

from .. import __version__
from ..core import sources
from ..core.contracts import ImportResult
from ..core.db import write_txn
from .apple import _key
from .hae import _Cancelled, _EntryError, _check_cancel, _date, _number, _run_lock, _sync_start, _utc
from .oura_auth import OuraCredentialsError, OuraReconnect, open_request
from .trends import METRICS, recompute_rollups, sleep_morning, type_id

PARSER = "oura_sync"
PARSER_VERSION = "1"
BASE_URL = "https://api.ouraring.com/v2/usercollection/"
USER_AGENT = f"Caduceus/{__version__} (+https://github.com/electricsheephq/caduceus)"
MAX_DOCUMENT = 256 * 1024
MAX_PAGE = 32 * 1024 * 1024
MAX_PAGES = 50
_COLLECTION_SCOPES = {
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
COLLECTIONS = tuple(_COLLECTION_SCOPES)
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


def _retry_after(value):
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            seconds = 1
    return min(60, max(0, seconds))


class OuraClient:
    """The token provider is called again with rejected=<access> after a 401."""

    def __init__(self, token_provider, *, opener=None, sleep=time.sleep):
        self.token_provider = token_provider
        self.opener = opener or open_request
        self.sleep = sleep
        self.skipped_documents = 0

    def _page(self, url, access):
        refreshed = False
        throttled, retries = 0, 0
        while True:
            try:
                request = Request(url, headers={"Authorization": "Bearer " + access, "Accept": "application/json",
                                                "User-Agent": USER_AGENT})
                with self.opener(request, timeout=30) as response:
                    body = response.read(MAX_PAGE + 1)
                if len(body) > MAX_PAGE:
                    raise OuraError("Oura returned a page that was too large to read.")
                page = json.loads(body)
                if not isinstance(page, dict) or not isinstance(page.get("data"), list):
                    raise OuraError("Oura returned an unreadable collection page.")
                return page, access
            except HTTPError as exc:
                with exc:
                    status = exc.code
                    delay = _retry_after(exc.headers.get("Retry-After")) if exc.headers and status == 429 else 1
                if status == 401:
                    if refreshed:
                        raise OuraReconnect("Oura did not accept the refreshed connection. Run /caduceus oura connect.") from None
                    access = self.token_provider(rejected=access)
                    refreshed = True
                elif status == 403:
                    raise OuraForbidden() from None
                elif status == 429 and throttled < 2:
                    throttled += 1
                    self.sleep(delay)
                elif 500 <= status < 600 and retries < 2:
                    self.sleep((2, 6)[retries])
                    retries += 1
                else:
                    raise OuraError(f"The Oura API request failed (HTTP {status}).") from None
            except (OSError, HTTPException, ValueError, RecursionError):
                raise OuraError("The Oura API request could not be read.") from None

    def list(self, collection, start_date, end_date):
        if collection not in COLLECTIONS:
            raise OuraError("Unsupported Oura collection.")
        access = self.token_provider()
        query = {"start_date": str(start_date), "end_date": str(end_date)}
        documents = []
        for _ in range(MAX_PAGES):
            page, access = self._page(BASE_URL + collection + "?" + urlencode(query), access)
            for doc in page["data"]:
                try:
                    size = len(_json(doc).encode())
                except (ValueError, RecursionError):
                    self.skipped_documents += 1
                    continue
                if size > MAX_DOCUMENT:
                    self.skipped_documents += 1
                else:
                    documents.append(doc)
            cursor = page.get("next_token")
            if cursor is None or cursor == "":
                return documents
            if not isinstance(cursor, str):
                raise OuraError("Oura returned an unreadable page cursor.")
            query["next_token"] = cursor
        raise OuraError("Oura returned more than 50 pages for a collection request.")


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


def _recent_sleep_offset(samples):
    for row in samples.execute(
        "SELECT record_json FROM oura_document WHERE collection='sleep' AND day IS NOT NULL "
        "ORDER BY day DESC, json_extract(record_json,'$.bedtime_start') DESC, id DESC"
    ):
        doc = json.loads(row[0])
        if doc.get("type") == "deleted":
            continue
        moment = _localized(doc)
        if moment is not None:
            return moment.utcoffset()
    return timedelta()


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


def _day_samples(collection, doc, day, source_id, fallback):
    moment = _localized(doc)
    offset = moment.utcoffset() if moment is not None else fallback
    start = datetime.combine(day, clock_time.min, timezone(offset))
    for metric, field in _DAY_FIELDS.get(collection, {}).items():
        raw = doc.get(field)
        if metric == "spo2_sleep":
            raw = raw.get("average") if isinstance(raw, dict) else None
        elif metric == "resilience_level":
            raw = _LEVELS.get(raw) if isinstance(raw, str) else None
        value = _numeric(raw)
        if value is not None and metric in ("stress_high_minutes", "recovery_high_minutes"):
            value /= 60
        yield _sample(source_id, metric, day.isoformat(), start, start + timedelta(days=1), offset, value=value)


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


def _sleep_samples(doc, source_id, first, last):
    for start, end, stage in _sleep_ranges(doc):
        while start < end:
            day = sleep_morning(start)
            stop = min(end, datetime.combine(day, clock_time(12), start.tzinfo))
            if first <= day <= last:
                yield _sample(source_id, "sleep_hours", day.isoformat(), start, stop, start.utcoffset(),
                              stage="HKCategoryValueSleepAnalysis" + stage)
            start = stop


def _store_collection(samples, collection, docs, src, first, last, today, counts, cancel):
    documents, periods, derived = {}, [], {}
    for doc in docs:
        _check_cancel(cancel)
        ident = doc.get("id") if isinstance(doc, dict) else None
        if not isinstance(ident, str) or not ident:
            counts["documents_skipped"] += 1
            continue
        day = _day(doc)
        if day is not None and day > today:
            continue
        documents[ident] = (day, doc)
    for day, doc in documents.values():
        if collection == "sleep" and _period_type(doc) is not None:
            periods.append(doc)
            if day is not None and first <= day <= last:
                if day not in derived or _period_rank(doc) > _period_rank(derived[day]):
                    derived[day] = doc
        elif collection != "sleep" and day is not None and first <= day <= last:
            derived[day] = doc

    with write_txn(samples):
        for ident, (day, doc) in documents.items():
            _check_cancel(cancel)
            samples.execute(
                "INSERT INTO oura_document(source_id,collection,document_id,day,record_json,fetched_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(collection,document_id) DO UPDATE SET source_id=excluded.source_id, day=excluded.day, "
                "record_json=excluded.record_json, fetched_at=excluded.fetched_at",
                (src.id, collection, ident, day.isoformat() if day else None, _json(doc),
                 datetime.now(timezone.utc).isoformat()))
        if collection == "sleep":
            # Fully paged sleep replies replace their night window as one atomic write.
            counts["samples_replaced"] += samples.execute(
                "DELETE FROM sample WHERE provider='oura' AND type=? AND local_day BETWEEN ? AND ?",
                (type_id("sleep_hours"), first.isoformat(), last.isoformat())).rowcount
            for doc in periods:
                _check_cancel(cancel)
                _store_samples(samples, _sleep_samples(doc, src.id, first, last), counts)
        if derived:
            fallback = _recent_sleep_offset(samples)
            for day, doc in derived.items():
                _check_cancel(cancel)
                _store_samples(samples, _day_samples(collection, doc, day, src.id, fallback), counts)
    counts["documents"][collection] += len(documents)


def _store_samples(samples, rows, counts):
    for row in rows:
        *_, value, stage, key = row
        if value is None and stage is None:
            counts["samples_replaced"] += samples.execute("DELETE FROM sample WHERE dedupe_key=?", (key,)).rowcount
            continue
        if samples.execute("SELECT 1 FROM sample WHERE dedupe_key=?", (key,)).fetchone():
            counts["samples_replaced"] += 1
        samples.execute(
            "INSERT INTO sample(source_id,type,source_name,unit,start_utc,end_utc,tz_offset_min,local_day,"
            "value,value_text,dedupe_key,provider) VALUES (?,?,'Oura',?,?,?,?,?,?,?,?,'oura') "
            "ON CONFLICT(dedupe_key) DO UPDATE SET source_id=excluded.source_id, start_utc=excluded.start_utc, "
            "end_utc=excluded.end_utc, tz_offset_min=excluded.tz_offset_min, local_day=excluded.local_day, "
            "value=excluded.value", row)
        counts["samples"] += 1


def source_for(vault):
    return sources.virtual_source(vault, PARSER, "oura", "Oura Ring (Oura API)")


def _sync_windows(client, collections, samples, vault, run, src, since, today, counts, warnings, cancel):
    total = ((today - since).days // 90 + 1) * len(collections) if since <= today else 0
    while since <= today:
        end = min(today, since + timedelta(days=89))
        for collection in collections:
            _check_cancel(cancel)
            skipped = getattr(client, "skipped_documents", 0)
            try:
                # A period starting after noon can belong to the following night's rollup.
                start = since - timedelta(days=1) if collection == "sleep" else since
                docs = client.list(collection, start.isoformat(), (end + timedelta(days=1)).isoformat())
            except OuraForbidden:
                raise
            except OuraError:
                counts["windows_failed"] += 1
                warnings.append(f"Oura {collection} {since} to {end}: the request could not be read.")
            else:
                _check_cancel(cancel)
                _store_collection(samples, collection, docs, src, since, end, today, counts, cancel)
            finally:
                counts["documents_skipped"] += getattr(client, "skipped_documents", 0) - skipped
            counts["windows"] += 1
            sources.update_progress(vault, run.id, {"windows_done": counts["windows"], "windows_total": total})
        since = end + timedelta(days=1)


def sync_oura(client, samples, vault, *, backfill_days, today, preference=None, cancel=None, scopes=(),
              reread_days=2) -> ImportResult:
    src = source_for(vault)
    run = sources.begin_run(vault, src, PARSER, PARSER_VERSION)
    counts = {"documents": dict.fromkeys(COLLECTIONS, 0), "documents_skipped": 0, "samples": 0,
              "samples_replaced": 0, "windows": 0, "windows_failed": 0}
    warnings, status = [], "succeeded"
    unapproved = [name for name, scope in _COLLECTION_SCOPES.items() if scopes and scope not in scopes]
    collections = [name for name in COLLECTIONS if name not in unapproved]
    if unapproved:
        warnings.append(f"Oura collections {', '.join(unapproved)} were not approved on Oura's consent page; "
                        "run /caduceus oura connect again to approve it.")
    try:
        with _run_lock(samples, vault, run.id, cancel, waiting_for="another health import or sync"):
            since = _sync_start(vault, run, PARSER, PARSER_VERSION, backfill_days, today, counts, reread_days=reread_days)
            try:
                _sync_windows(client, collections, samples, vault, run, src, since, today, counts, warnings, cancel)
            finally:
                _check_cancel(cancel)
                warnings.extend(recompute_rollups(samples, preference))
            if counts["windows_failed"] or not counts["windows"]:
                status = "failed"  # keep the start so no failed window is skipped on the next run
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
    sources.finish_import(vault, run.id, counts=counts, status=status, errors=warnings)
    return ImportResult(status, run.id, src.id, counts, warnings)


def scores(samples, start, end):
    """One score record per collection/day, from its most recently fetched wellness document."""
    days = {}
    for row in samples.execute(
        "SELECT collection,day,record_json FROM oura_document WHERE category='wellness' AND day BETWEEN ? AND ? "
        f"AND collection IN ({','.join('?' for _ in _SCORE_FIELDS)}) ORDER BY day, fetched_at DESC, id DESC",
        (start.isoformat(), end.isoformat(), *_SCORE_FIELDS),
    ):
        collection, day, raw = row
        day_scores = days.setdefault(day, {"day": day})
        if collection not in day_scores:
            doc = json.loads(raw)
            field = _SCORE_FIELDS[collection]
            value, contributors = doc.get(field), doc.get("contributors")
            day_scores[collection] = {field: value if type(value) in (int, float, str) else None,
                                      "contributors": contributors if isinstance(contributors, dict) else None}
    return {"from": start.isoformat(), "to": end.isoformat(), "days": list(days.values())}
