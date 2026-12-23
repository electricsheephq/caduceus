"""Read-time Oura metrics over frozen documents and the extension's raw rows."""
from bisect import bisect_right
from datetime import date
import json
import sqlite3
from statistics import mean

from ..core.paths import vault_path
from . import oura, trends
from .oura_ext import DAY, EPOCH, SERIES, failed_notes, read_rows, read_samples


# Collection: metric, unit, field path. Contributor values are scores, even when
# their names describe timing or a physiological measurement.
DAY_METRICS = {
    "daily_sleep": (
        ("sleep_deep_sleep", "score", "contributors.deep_sleep"),
        ("sleep_efficiency", "score", "contributors.efficiency"),
        ("sleep_latency", "score", "contributors.latency"),
        ("sleep_rem_sleep", "score", "contributors.rem_sleep"),
        ("sleep_restfulness", "score", "contributors.restfulness"),
        ("sleep_timing", "score", "contributors.timing"),
        ("sleep_total_sleep", "score", "contributors.total_sleep"),
    ),
    "daily_readiness": (
        ("readiness_temperature_trend_deviation", "degC", "temperature_trend_deviation"),
        ("readiness_activity_balance", "score", "contributors.activity_balance"),
        ("readiness_body_temperature", "score", "contributors.body_temperature"),
        ("readiness_hrv_balance", "score", "contributors.hrv_balance"),
        ("readiness_previous_day_activity", "score", "contributors.previous_day_activity"),
        ("readiness_previous_night", "score", "contributors.previous_night"),
        ("readiness_recovery_index", "score", "contributors.recovery_index"),
        ("readiness_resting_heart_rate", "score", "contributors.resting_heart_rate"),
        ("readiness_sleep_balance", "score", "contributors.sleep_balance"),
        ("readiness_sleep_regularity", "score", "contributors.sleep_regularity"),
    ),
    "daily_activity": (
        ("activity_average_met_minutes", "MET·min", "average_met_minutes"),
        ("activity_equivalent_walking_distance", "m", "equivalent_walking_distance"),
        ("activity_high_activity_met_minutes", "MET·min", "high_activity_met_minutes"),
        ("activity_high_activity_time", "min", "high_activity_time"),
        ("activity_inactivity_alerts", "count", "inactivity_alerts"),
        ("activity_low_activity_met_minutes", "MET·min", "low_activity_met_minutes"),
        ("activity_low_activity_time", "min", "low_activity_time"),
        ("activity_medium_activity_met_minutes", "MET·min", "medium_activity_met_minutes"),
        ("activity_medium_activity_time", "min", "medium_activity_time"),
        ("activity_meters_to_target", "m", "meters_to_target"),
        ("activity_non_wear_time", "min", "non_wear_time"),
        ("activity_resting_time", "min", "resting_time"),
        ("activity_sedentary_met_minutes", "MET·min", "sedentary_met_minutes"),
        ("activity_sedentary_time", "min", "sedentary_time"),
        ("activity_target_calories", "kcal", "target_calories"),
        ("activity_target_meters", "m", "target_meters"),
        ("activity_total_calories", "kcal", "total_calories"),
        ("activity_meet_daily_targets", "score", "contributors.meet_daily_targets"),
        ("activity_move_every_hour", "score", "contributors.move_every_hour"),
        ("activity_recovery_time", "score", "contributors.recovery_time"),
        ("activity_stay_active", "score", "contributors.stay_active"),
        ("activity_training_frequency", "score", "contributors.training_frequency"),
        ("activity_training_volume", "score", "contributors.training_volume"),
    ),
    "daily_resilience": (
        ("resilience_sleep_recovery", "score", "contributors.sleep_recovery"),
        ("resilience_daytime_recovery", "score", "contributors.daytime_recovery"),
        ("resilience_stress", "score", "contributors.stress"),
    ),
    "daily_cardiovascular_age": (
        ("cv_pulse_wave_velocity", "m/s", "pulse_wave_velocity"),
    ),
    "sleep": (
        ("night_awake_time", "min", "awake_time"),
        ("night_deep_sleep_duration", "min", "deep_sleep_duration"),
        ("night_efficiency", "%", "efficiency"),
        ("night_latency", "min", "latency"),
        ("night_light_sleep_duration", "min", "light_sleep_duration"),
        ("night_period", "count", "period"),
        ("night_readiness_score_delta", "score", "readiness_score_delta"),
        ("night_rem_sleep_duration", "min", "rem_sleep_duration"),
        ("night_restless_periods", "count", "restless_periods"),
        ("night_sleep_score_delta", "score", "sleep_score_delta"),
        ("night_time_in_bed", "min", "time_in_bed"),
        ("night_total_sleep_duration", "min", "total_sleep_duration"),
    ),
}

# Collection: metric, 0.6.0 sample type, unit.
OTHER_METRICS = {
    "sleep": (("hrv_rmssd", "oura:hrv_rmssd", "ms"),),
    "heartrate": (("heart_rate_oura", "oura:heart_rate", "bpm"),),
    "ring_battery_level": (("ring_battery", "oura:ring_battery", "%"),),
    "session": (("session_minutes", "oura:session_minutes", "min"), ("session_count", "oura:session_count", "count")),
    "workout": (("workout_minutes", "oura:workout_minutes", "min"),
                ("workout_calories", "oura:workout_calories", "kcal"),
                ("workout_distance", "oura:workout_distance", "m")),
}

NEW_METRICS = {name: ("oura:" + name, unit, "mean")
               for fields in DAY_METRICS.values() for name, unit, _ in fields}
NEW_METRICS.update({name: (kind, unit, "mean")
                    for fields in OTHER_METRICS.values() for name, kind, unit in fields})

_FIELDS = {name: (collection, field) for collection, entries in DAY_METRICS.items()
           for name, _, field in entries}
_COLLECTION = {name: collection for collection, entries in OTHER_METRICS.items()
               for name, _, _ in entries}
CORE_NIGHT_METRICS = frozenset(oura._DAY_FIELDS["sleep"])
_DAY_US = 86_400_000_000


def workout_reads(db):
    """{day: five minutes before the latest core sync that surely read that day's workouts}.

    Such a sync skipped no record, returned a workout, covered at most 90 days and has its workouts visible to *db*. The
    first and last day of its window prove nothing, because Oura may filter by UTC start. If the computer's clock was
    set back later, the earliest later start stands in."""
    newest = next(iter(read_rows(db, "SELECT max(fetched_at) FROM oura_document WHERE collection='workout'")), (None,))[0]
    reads = {}
    try:
        with read_samples(vault_path()) as vault:
            for cutoff, since, through in read_rows(vault,
                    "SELECT strftime('%Y-%m-%dT%H:%M:%S',earliest,'-5 minutes'),json_extract(counts_json,'$.since'),"
                    "json_extract(counts_json,'$.through') FROM (SELECT *,min(started_at) OVER "
                    "(ORDER BY id ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING) AS earliest FROM import_run WHERE parser=?) "
                    "WHERE status='succeeded' AND parser_version='1' AND substr(earliest,1,19)<=? "
                    "AND json_extract(counts_json,'$.documents_skipped')=0 "
                    "AND json_extract(counts_json,'$.documents.workout')>0 ORDER BY id", (oura.PARSER, (newest or "")[:19])):
                first = date.fromisoformat(since)
                last = (date.fromisoformat(through) - first).days
                if last < 90:
                    reads.update((str(first + index * DAY), cutoff) for index in range(1, last))
    except sqlite3.Error:
        return {}  # without the sync history every stored record counts
    return reads


def left_oura(reads, day, fetched_at):
    """Every sync refreshes fetched_at, so an older workout did not come back when its day was last read."""
    return day in reads and fetched_at[:19] < reads[day]


def answer_notes(db, collection, start=None, end=None, *, shown=lambda record: True):
    """What an answer from this collection must say about data that is missing from it. Workouts that are not *shown*
    to the reader are not mentioned."""
    if collection != "workout":
        return failed_notes(db, collection)
    reads = workout_reads(db)
    rows = read_rows(db, "SELECT day,fetched_at,record_json FROM oura_document WHERE collection='workout' "
                         "AND day BETWEEN ? AND ? ORDER BY day", (str(start or date.min), str(end or date.max)))
    days = [day for day, fetched_at, raw in rows if left_oura(reads, day, fetched_at) and shown(json.loads(raw))]
    if not days:
        return []
    when = f"on {days[0]}" if days[0] == days[-1] else f"between {days[0]} and {days[-1]}"
    return [f"{len(days)} workout{'s' * (len(days) > 1)} {when} left out: Oura's latest sync no longer returned "
            f"{'them' if len(days) > 1 else 'it'}."]


def deleted_nights(db):
    """Days with a night Oura marked as deleted and no other main night. The core sync keeps their HRV, heart rate and breathing."""
    return {day for day, in read_rows(db, "SELECT day FROM oura_document WHERE collection='sleep' GROUP BY day "
                                      "HAVING max(json_extract(record_json,'$.type') IS 'deleted') "
                                      "AND NOT max(json_extract(record_json,'$.type') IN ('long_sleep','sleep'))")}


def _documents(db, collection, first, last, projection="record_json"):
    table, fetched, order = (("oura_ext_document", "NULL", "seq DESC") if collection == "session" else
                             ("oura_document", "fetched_at", "fetched_at DESC,id DESC"))
    reads = workout_reads(db) if collection == "workout" else {}
    for day, raw, fetched_at in read_rows(db, f"SELECT day,{projection},{fetched} FROM {table} WHERE collection=? "
                                          f"AND day BETWEEN ? AND ? ORDER BY day,{order}",
                                          (collection, str(first), str(last))):
        if not left_oura(reads, day, fetched_at):
            yield day, json.loads(raw)


def _winners(rows, *, nights):
    winners = {}
    for day, doc in rows:
        if not nights:
            winners.setdefault(day, doc)
        elif oura._period_type(doc) is not None:
            if day not in winners or oura._period_rank(doc) > oura._period_rank(winners[day]):
                winners[day] = doc
    return winners


def day_boundaries(db, days, *, fallback_offset=None):
    """UTC microsecond boundaries, with a lazy offset in microseconds if Oura has none."""
    projection = "json_object(" + ",".join(
        f"'{field}',json_extract(record_json,'$.{field}')" for field in
        ("type", "bedtime_start", "bedtime_end", "total_sleep_duration", "time_in_bed")) + ")"
    nights = _winners(_documents(db, "sleep", date.min, date.max, projection), nights=True)
    offsets = {}
    for day, night in nights.items():
        moment = oura._localized(night, ("bedtime_start",))
        if moment is not None and -43200 <= moment.utcoffset().total_seconds() <= 50400:
            offsets[date.fromisoformat(day)] = int(moment.utcoffset().total_seconds() * 1_000_000)
    known = list(offsets)
    fallback_offset_us = fallback_offset() if not known and fallback_offset is not None else 0

    def midnight(day):
        offset = offsets[known[max(0, bisect_right(known, day) - 1)]] if known else fallback_offset_us
        return (day - EPOCH.date()).days * _DAY_US - offset

    return [max(midnight(day), midnight(day - DAY)) if day > date.min else midnight(day) for day in days]


def _series_extrema(db, collection):
    query = "SELECT ts_us FROM oura_ext_series WHERE collection=? ORDER BY ts_us"
    min_row = next(iter(read_rows(db, query + " LIMIT 1", (collection,))), None)
    if min_row:
        max_row = db.execute(query + " DESC LIMIT 1", (collection,)).fetchone()
        return min_row[0], max_row[0]
    return ()


def _utc_day(instant):
    return date.fromordinal(EPOCH.date().toordinal() + instant // _DAY_US)


def data_range(db, metric):
    collection = _COLLECTION.get(metric)
    if collection not in SERIES:
        rows = points(db, metric)
        return (rows[0]["day"], rows[-1]["day"]) if rows else (None, None)
    extrema = _series_extrema(db, collection)
    if not extrema:
        return None, None
    labels = []
    for instant in extrema:
        day = _utc_day(instant)
        candidates = [day + i * DAY for i in (-1, 0, 1, 2)]
        bounds = day_boundaries(db, candidates)
        labels.append(candidates[bisect_right(bounds, instant) - 1].isoformat())
    return tuple(labels)


def _series(db, collection, first, last):
    extrema = _series_extrema(db, collection)
    if not extrema:
        return
    utc_first, utc_last = map(_utc_day, extrema)
    first, last = max(first, utc_first - DAY), min(last, utc_last + DAY)
    days = [first + i * DAY for i in range((last - first).days + 2)]
    bounds = day_boundaries(db, days)
    for day, low, high in zip(days, bounds, bounds[1:]):
        n, average, minimum, maximum = db.execute(
            "SELECT count(*),avg(value),min(value),max(value) FROM oura_ext_series "
            "WHERE collection=? AND ts_us>=? AND ts_us<?", (collection, low, high)).fetchone()
        if n:
            extra = {"min": minimum, "max": maximum} if collection == "heartrate" else {}
            yield {"day": day.isoformat(), "value": average, "n": n, "sources": ["Oura"], **extra}


def _hrv(doc):
    hrv = doc.get("hrv")
    if not isinstance(hrv, dict) or not isinstance(hrv.get("items"), list):
        return None
    if not oura._localized(hrv, ("timestamp",)) or (oura._numeric(hrv.get("interval")) or 0) <= 0:
        return None
    values = [number for item in hrv["items"] if (number := oura._numeric(item)) is not None]
    return mean(values) if values else None


def _event(metric, doc):
    if metric.endswith("_minutes"):
        start, end = [oura._localized(doc, (field,)) for field in ("start_datetime", "end_datetime")]
        return (end - start).total_seconds() / 60 if start is not None and end is not None and end >= start else None
    if metric == "session_count":
        return 1
    return oura._numeric(doc.get(metric.removeprefix("workout_")))


def points(db, metric, start=None, end=None):
    first = trends._bound(start) if start else date.min
    last = trends._bound(end, end=True) if end else date.max
    if first is None or last is None:
        raise ValueError("invalid date range")
    collection, field = _FIELDS.get(metric, (_COLLECTION.get(metric), None))
    if collection in SERIES:
        return list(_series(db, collection, first, last))
    rows = _documents(db, collection, first, last)
    totals = {}
    if collection in ("session", "workout"):
        for day, doc in rows:
            value = _event(metric, doc)
            if value is not None:
                totals[day] = totals.get(day, 0) + value
    else:
        for day, doc in _winners(rows, nights=collection == "sleep").items():
            if field:
                parent, dot, leaf = field.partition(".")
                raw = doc.get(parent)
                value = oura._numeric(raw if not dot else raw.get(leaf) if isinstance(raw, dict) else None)
                if value is not None and NEW_METRICS[metric][1] == "min":
                    value /= 60
            else:
                value = _hrv(doc)
            if value is not None:
                totals[day] = value
    return [{"day": day, "value": value, "n": 1, "sources": ["Oura"]} for day, value in totals.items()]


def collection_of(metric):
    return _COLLECTION.get(metric) or _FIELDS[metric][0]


def metadata(metric, points, start=None, end=None):
    return {"metric": metric, "unit": NEW_METRICS[metric][1], "source_policy": "Oura",
            "coverage": trends.coverage([point["day"] for point in points], start, end), "calc_version": "oura-ext/1"}


def metrics(db):
    return [{**metadata(name, rows), "sources": ["Oura"]}
            for name in sorted(NEW_METRICS) if (rows := points(db, name))]
