"""Reproducible daily summaries and descriptive trends, not health advice."""
from __future__ import annotations

import json
import math
import calendar
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
from html import escape
from statistics import mean, median

from ..core.db import write_txn

# 4 reads Cal and st, answers body fat in percent, and lets the largest total win on Apple's unfinished last day.
CALC_VERSION = "trend/4"
ROLLUP_MARK = int(CALC_VERSION.rsplit("/", 1)[1])  # stored as samples.db's user_version by every rollup write
# Friendly name: HealthKit suffix or Oura type, canonical unit, aggregation policy.
METRICS = {
    "weight": ("BodyMass", "kg", "mean"), "bmi": ("BodyMassIndex", "count", "mean"),
    "body_fat": ("BodyFatPercentage", "%", "mean"),
    "lean_mass": ("LeanBodyMass", "kg", "mean"), "waist": ("WaistCircumference", "cm", "mean"),
    "protein": ("DietaryProtein", "g", "max_source_sum"),
    "resting_heart_rate": ("RestingHeartRate", "count/min", "mean"),
    "heart_rate": ("HeartRate", "count/min", "mean"),
    "hrv": ("HeartRateVariabilitySDNN", "ms", "mean"),
    "vo2max": ("VO2Max", "mL/min·kg", "mean"),
    "blood_glucose": ("BloodGlucose", "mg/dL", "mean"),
    "systolic": ("BloodPressureSystolic", "mmHg", "mean"),
    "diastolic": ("BloodPressureDiastolic", "mmHg", "mean"),
    "steps": ("StepCount", "count", "max_source_sum"),
    "active_energy": ("ActiveEnergyBurned", "kcal", "max_source_sum"),
    "sleep_hours": ("SleepAnalysis", "h", "max_source_sum"),
    "readiness_score": ("oura:readiness_score", "score", "mean"),
    "sleep_score": ("oura:sleep_score", "score", "mean"),
    "activity_score": ("oura:activity_score", "score", "mean"),
    "temperature_deviation": ("oura:temperature_deviation", "degC", "mean"),
    "hrv_rmssd_sleep": ("oura:hrv_rmssd_sleep", "ms", "mean"),
    "lowest_heart_rate_sleep": ("oura:lowest_heart_rate_sleep", "count/min", "mean"),
    "average_heart_rate_sleep": ("oura:average_heart_rate_sleep", "count/min", "mean"),
    "breath_rate_sleep": ("oura:breath_rate_sleep", "count/min", "mean"),
    "spo2_sleep": ("oura:spo2_sleep", "%", "mean"),
    "breathing_disturbance_index": ("oura:breathing_disturbance_index", "count", "mean"),
    "stress_high_minutes": ("oura:stress_high_minutes", "min", "mean"),
    "recovery_high_minutes": ("oura:recovery_high_minutes", "min", "mean"),
    "resilience_level": ("oura:resilience_level", "level", "mean"),
    "cardiovascular_age": ("oura:cardiovascular_age", "years", "mean"),
    "vo2max_oura": ("oura:vo2max", "mL/min·kg", "mean"),
}

DEFAULT_PREFERENCE = {metric: ("apple", "conduit", "eva01", "phone", "hae", "oura") for metric in METRICS}
DEFAULT_PREFERENCE["sleep_hours"] = ("oura", "apple", "conduit", "eva01", "phone", "hae")
_PROVIDERS = frozenset(DEFAULT_PREFERENCE["sleep_hours"])
PREFERENCE_WARNING = "Ignored unknown metrics or providers in source_preference."


def parse_preference(entries) -> tuple[dict, list[str]]:
    """Return the effective preference and at most one warning, with no raw config text."""
    preference = dict(DEFAULT_PREFERENCE)
    invalid = not isinstance(entries, list)
    for entry in entries if isinstance(entries, list) else ():
        metric, sep, providers = entry.partition(":") if isinstance(entry, str) else ("", "", "")
        order = [provider.strip() for provider in providers.split(",")]
        if not sep or metric.strip() not in METRICS:
            invalid = True
            continue
        known = tuple(dict.fromkeys(provider for provider in order if provider in _PROVIDERS))
        invalid |= any(provider not in _PROVIDERS for provider in order)
        if known:
            metric = metric.strip()
            preference[metric] = known + tuple(provider for provider in DEFAULT_PREFERENCE[metric]
                                               if provider not in known)
    return preference, [PREFERENCE_WARNING] if invalid else []


def _preference_json(preference) -> str:
    return json.dumps({**DEFAULT_PREFERENCE, **(preference or {})}, sort_keys=True, separators=(",", ":"))


def _version(preference=None) -> str:
    return f"{CALC_VERSION}+{sha256(_preference_json(preference).encode()).hexdigest()[:12]}"


def type_id(metric) -> str:
    kind = METRICS[metric][0]
    if kind.startswith("oura:"):
        return kind
    prefix = "HKCategoryTypeIdentifier" if metric == "sleep_hours" else "HKQuantityTypeIdentifier"
    return prefix + kind


def _known_types() -> tuple[str, ...]:
    return tuple(type_id(metric) for metric in METRICS)


def _version_mismatch(samples, preference) -> bool:
    return samples.execute("SELECT 1 FROM daily_rollup WHERE calc_version <> ? LIMIT 1",
                           (_version(preference),)).fetchone() is not None


def rollups_stale(samples, preference=None) -> bool:
    """Check stored versions before the mark, which also covers a completed rebuild with zero rollups."""
    if _version_mismatch(samples, preference):
        return True
    if samples.execute("PRAGMA user_version").fetchone()[0] >= ROLLUP_MARK:
        return False
    if samples.execute("SELECT 1 FROM daily_rollup LIMIT 1").fetchone():
        return False
    types = _known_types()
    return samples.execute(f"SELECT 1 FROM sample WHERE type IN ({','.join('?' * len(types))}) LIMIT 1",
                           types).fetchone() is not None


def sleep_morning(moment: datetime) -> date:
    """Name a noon-to-noon sleep night by its morning, in the supplied offset."""
    return moment.date() + timedelta(days=1 if moment.hour >= 12 else 0)


# SQL that brings a stored reading to its metric's unit; any other unit gives NULL.
_MASS = ("WHEN unit IN ('kg','g','lb','lbs','st') THEN value * CASE unit WHEN 'g' THEN 0.001 WHEN 'lb' THEN 0.45359237 "
         "WHEN 'lbs' THEN 0.45359237 WHEN 'st' THEN 6.35029318 ELSE 1 END")
_CONVERSIONS = {
    "weight": _MASS, "lean_mass": _MASS,
    "blood_glucose": "WHEN unit='mg/dL' THEN value WHEN unit='mmol/L' OR unit GLOB 'mmol<*>/L' THEN value*18.016",
    "active_energy": "WHEN unit IN ('kcal','Cal','kJ') THEN value * CASE unit WHEN 'kJ' THEN 1.0/4.184 ELSE 1 END",
    "waist": "WHEN unit IN ('cm','in','m','mm') THEN value * CASE unit WHEN 'in' THEN 2.54 WHEN 'm' THEN 100 WHEN 'mm' THEN 0.1 ELSE 1 END",
    "protein": "WHEN unit IN ('g','mg') THEN value * CASE unit WHEN 'mg' THEN 0.001 ELSE 1 END",
    "body_fat": "WHEN unit='%' THEN value*100",  # a fraction; Apple's value is stored as the file gives it
}


# The date of each Apple Health export that was read to its end (health/apple.py stores them). Of the Apple rows of one
# type and day, only those of the export with the latest date count; a source without a date comes before all others.
APPLE_EXPORTS = ("SELECT CAST(substr(key,14) AS INTEGER) AS source_id, value AS exported FROM oura_ext_state "
                 "WHERE key GLOB 'apple_export:*'")


def _converted(metric) -> str:
    return "CASE " + _CONVERSIONS.get(metric, f"WHEN unit='{METRICS[metric][1]}' THEN value") + " END"


def _rollup_rows(samples, preference=None) -> tuple[list[tuple], list[str]]:
    """Every daily rollup computed from the stored samples, and the sleep warnings. Reads only.

    One SQL scan; choose one daily source for sums, all sources for means.
    An Apple reading that a newer export of the same type and day no longer has does not count.
    An Apple export stops part-way through its last day, so where Apple ranks best on that day, a sum or a night
    takes the largest total of any provider instead.

    Unknown units stay in raw samples but do not enter a mixed-unit rollup.
    Sleep unions asleep intervals per night/source, then selects one source.
    """
    order = {**DEFAULT_PREFERENCE, **(preference or {})}
    preference_json = _preference_json(order)
    version = _version(order)
    cases = " ".join(f"WHEN '{type_id(metric)}' THEN '{metric}'" for metric in METRICS if metric != "sleep_hours")
    normal = " ".join(f"WHEN '{metric}' THEN {_converted(metric)}" for metric in METRICS)
    summed = ",".join("'" + m + "'" for m, spec in METRICS.items() if spec[2] == "max_source_sum")
    rows = [tuple(row) for row in samples.execute(
        "WITH prefs AS (SELECT metric.key AS metric, provider.value AS provider, provider.key AS priority "
        "FROM json_each(?) AS metric, json_each(metric.value) AS provider), "
        "mapped AS (SELECT *, CASE type " + cases + " END AS metric FROM sample), "
        "normalized AS (SELECT metric,local_day AS day,source_name,provider, "
        "CASE WHEN provider IN ('apple','conduit','eva01','phone') THEN source_id END AS device_source,CASE metric " + normal + " END AS v "
        "FROM mapped WHERE metric IS NOT NULL), "
        "source_totals AS (SELECT metric,day,source_name,provider,device_source,SUM(v) AS total,COUNT(v) AS n "
        "FROM normalized GROUP BY metric,day,source_name,provider,device_source), "
        "dated AS (SELECT t.*,COALESCE(e.exported,'') AS exported FROM source_totals AS t "
        "LEFT JOIN (" + APPLE_EXPORTS + ") AS e ON t.provider='apple' AND e.source_id=t.device_source), "
        "counted AS (SELECT metric,day,source_name,provider,CASE WHEN provider<>'apple' THEN device_source END AS device_source,"
        "total,n FROM (SELECT *,MAX(exported) OVER (PARTITION BY metric,day) AS newest FROM dated) "
        "WHERE n>0 AND (provider<>'apple' OR exported=newest)), "
        "priorities AS (SELECT s.*, COALESCE(p.priority,CASE WHEN s.provider<>'oura' THEN a.priority END, "
        "json_array_length(json_extract(?, '$.' || s.metric))) "
        "AS priority FROM counted AS s LEFT JOIN prefs AS p ON p.metric=s.metric AND p.provider=s.provider "
        "LEFT JOIN prefs AS a ON a.metric=s.metric AND a.provider='apple'), "
        "preferred AS (SELECT *, CASE WHEN metric IN (" + summed + ") AND day=MAX(CASE WHEN provider='apple' THEN day END) "
        "OVER (PARTITION BY metric) AND MIN(priority) OVER (PARTITION BY metric,day)="
        "MIN(CASE WHEN provider='apple' THEN priority END) OVER (PARTITION BY metric,day) THEN priority ELSE MIN(priority) OVER (PARTITION BY metric,day) END AS best FROM priorities), "
        "per_source AS (SELECT metric,day,priority,source_name,SUM(total) AS total,SUM(n) AS n FROM preferred "
        "WHERE priority=best GROUP BY metric,day,priority,source_name,device_source), "
        "ranked AS (SELECT *,ROW_NUMBER() OVER (PARTITION BY metric,day ORDER BY total DESC,priority,source_name) AS rank FROM per_source), "
        "rollups AS (SELECT metric,day,SUM(total)/SUM(n) AS value,SUM(n) AS n,json_group_array(source_name) AS names FROM per_source "
        "WHERE metric NOT IN (" + summed + ") GROUP BY metric,day "
        "UNION ALL SELECT metric,day,total,n,json_array(source_name) FROM ranked WHERE metric IN (" + summed + ") AND rank=1) "
        "SELECT metric,day,value,n,names,? FROM rollups", (preference_json, preference_json, version))]
    stages = ("1", "3", "4", "5", "HKCategoryValueSleepAnalysisAsleep",
              "HKCategoryValueSleepAnalysisAsleepUnspecified", "HKCategoryValueSleepAnalysisAsleepCore",
              "HKCategoryValueSleepAnalysisAsleepDeep", "HKCategoryValueSleepAnalysisAsleepREM")
    asleep = samples.execute(
        "SELECT tz_offset_min,source_name,start_utc,end_utc,provider,local_day,source_id,value_text IN ("+
        ",".join("?" for _ in stages)+") AS asleep FROM sample "
        "WHERE type='HKCategoryTypeIdentifierSleepAnalysis' AND (asleep OR provider='apple')", stages)
    grouped, best_ranks = {}, {}
    exports, by_export = dict(map(tuple, samples.execute(APPLE_EXPORTS))), {}
    sleep_ranks = {name: rank for rank, name in enumerate(order["sleep_hours"])}
    fallback = sleep_ranks.get("apple", len(sleep_ranks))

    def add_interval(night, source, provider, start, end, device_source=0):
        rank = sleep_ranks.get(provider, len(sleep_ranks) if provider == "oura" else fallback)
        best_ranks[night] = min(rank, best_ranks.get(night, rank))
        grouped.setdefault((night, rank, source, device_source), []).append((start, end))

    for row in asleep:
        offset_min, source, first, last, provider, day, source_id, is_asleep = row
        offset = timezone(timedelta(minutes=offset_min))
        start = datetime.fromisoformat(first).astimezone(offset)
        end = datetime.fromisoformat(last).astimezone(offset)
        if provider in ("conduit", "eva01", "phone"):  # already a summary for the device's named night
            if start < end:
                add_interval(day, source, provider, start, end, source_id)
            continue
        while start < end:
            morning = sleep_morning(start)
            noon = datetime.combine(morning, time(12), tzinfo=offset)
            stop = min(end, noon)
            export = by_export.setdefault((morning.isoformat(), provider), {}).setdefault(exports.get(source_id, ""), [])
            if is_asleep:  # awake or in bed still says that this Apple export has the night
                export.append((start, stop, source))
            start = stop
    for (night, provider), found in by_export.items():
        for start, stop, source in found[max(found)]:
            add_interval(night, source, provider, start, stop)
    last_apple = max((night for night, rank, _, _ in grouped if rank == fallback), default=None)
    nights = {}
    for (night, rank, source, _), intervals in sorted(grouped.items()):  # on a tie the higher rank stays
        if rank != best_ranks[night] and (night != last_apple or best_ranks[night] != fallback):
            continue
        left = right = None
        seconds, n = 0, 0
        for start, end in sorted(intervals):
            if end < start:
                continue
            n += 1
            if right is None or start > right:
                if right is not None:
                    seconds += (right-left).total_seconds()
                left, right = start, end
            else:
                right = max(right, end)
        if right is not None:
            seconds += (right-left).total_seconds()
            if night not in nights or seconds > nights[night][0]:
                nights[night] = (seconds, n, source)
    rows += [("sleep_hours", day, min(seconds/3600, 20), n, json.dumps([source]), version)
             for day, (seconds, n, source) in nights.items()]
    return rows, ["sleep_hours: clipped a night at 20 h" for seconds, _, _ in nights.values() if seconds > 20*3600]


def _replace_rollups(samples, rows) -> None:
    samples.execute("DELETE FROM daily_rollup")
    samples.executemany("INSERT INTO daily_rollup(metric,day,value,n,source_name,calc_version) VALUES (?,?,?,?,?,?)",
                        rows)
    samples.execute(f"PRAGMA user_version = {ROLLUP_MARK}")  # in the same transaction as the rows


def recompute_rollups(samples, preference=None):
    """Rebuild every daily rollup inside one write transaction (the end of an import). Returns the sleep warnings."""
    with write_txn(samples):
        rows, warnings = _rollup_rows(samples, preference)
        _replace_rollups(samples, rows)
    return warnings


def rebuild_rollups(samples, preference=None) -> bool:
    """The one-time rebuild of rollups from an older calculation. Every scan runs outside the process's writer lock, so
    other requests carry on; only the swap is a write. If samples arrived during a scan (an import), it scans again,
    still outside the lock; if an import rebuilt the rollups meanwhile, its own result stands. Returns True when it
    replaced the rollups."""
    for _attempt in range(3):
        data_version = samples.execute("PRAGMA data_version").fetchone()[0]
        marker = samples.execute("SELECT max(id) FROM sample").fetchone()[0]
        rows, _warnings = _rollup_rows(samples, preference)
        with write_txn(samples):
            if (samples.execute("PRAGMA user_version").fetchone()[0] >= ROLLUP_MARK
                    and not _version_mismatch(samples, preference)):
                return False  # an import rebuilt them while this scan ran: this scan is obsolete
            if (samples.execute("PRAGMA data_version").fetchone()[0] == data_version
                    and samples.execute("SELECT max(id) FROM sample").fetchone()[0] == marker):
                _replace_rollups(samples, rows)
                return True
    return False  # an import is still adding samples; it builds the rollups when it ends


def _day(value):
    text = str(value)
    try:
        return date.fromisoformat(text[:10]) if len(text) == 10 or text[10:11] in ("T", " ") else None
    except ValueError:
        return None


def _bound(value, *, end=False):
    """Partial query bounds encompass their calendar period; points stay partial."""
    full = _day(value)
    if full is not None:
        return full
    text = str(value)
    try:
        if len(text) == 4 and text.isdigit():
            return date(int(text), 12 if end else 1, 31 if end else 1)
        if len(text) == 7 and text[4] == "-":
            year, month = int(text[:4]), int(text[5:])
            return date(year, month, calendar.monthrange(year, month)[1] if end else 1)
    except ValueError:
        pass
    return None


def coverage(days, start=None, end=None):
    days = sorted({day.isoformat() for value in days if (day := _day(value)) is not None})
    first, last = (days[0], days[-1]) if days else (None, None)
    low = _bound(start) if start else (_day(first) if first else None)
    high = _bound(end, end=True) if end else (_day(last) if last else None)
    if low and high and high < low:
        raise ValueError("end must not precede start")
    gaps = []
    if low and high:
        cursor = low
        for present in [_day(d) for d in days] + [high + timedelta(days=1)]:
            if present < low or present > high + timedelta(days=1):
                continue
            missing = (present - cursor).days
            if missing >= 7:
                gaps.append({"start": cursor.isoformat(), "end": (present - timedelta(days=1)).isoformat(), "days": missing})
            cursor = present + timedelta(days=1)
    return {"first_day": first, "last_day": last, "days_with_data": len(days),
            "days_in_range": (high-low).days + 1 if low and high else 0, "gaps": gaps}


def _metadata(metric, points, start=None, end=None):
    from . import oura_metrics
    if metric in oura_metrics.NEW_METRICS:
        return oura_metrics.metadata(metric, points, start, end)
    if metric not in METRICS:
        raise ValueError("unknown metric: " + str(metric))
    policy = "highest-ranked source with data each day, then " + (
        "the average of its readings" if METRICS[metric][2] == "mean" else
        ("its longest night" if metric == "sleep_hours" else "its largest device total")
        + "; where that is Apple Health on the last day of its data, the largest of all sources")
    return {"metric": metric, "unit": METRICS[metric][1], "source_policy": policy,
            "coverage": coverage([p["day"] for p in points], start, end), "calc_version": CALC_VERSION}


def _points(samples, metric, start=None, end=None):
    from . import oura_metrics
    if metric in oura_metrics.NEW_METRICS:
        return oura_metrics.points(samples, metric, start, end)
    if metric not in METRICS:
        raise ValueError("unknown metric: " + str(metric))
    sql, args = "SELECT * FROM daily_rollup WHERE metric=?", [metric]
    if start:
        sql += " AND day>=?"
        if _bound(start) is None:
            raise ValueError("invalid start date")
        args.append(_bound(start).isoformat())
    if end:
        sql += " AND day<=?"
        if _bound(end, end=True) is None:
            raise ValueError("invalid end date")
        args.append(_bound(end, end=True).isoformat())
    rows = samples.execute(sql + " ORDER BY day", args)
    deleted = oura_metrics.deleted_nights(samples) if metric in oura_metrics.CORE_NIGHT_METRICS else ()
    return [{"day": r["day"], "value": r["value"], "n": r["n"],
             "sources": json.loads(r["source_name"])} for r in rows if r["day"] not in deleted]


def stored_readings(samples, metrics, start=None, end=None) -> list[tuple]:
    """(metric, source_id, source_name, unit, last, apple_last, left_out) for each metric's stored readings, in one scan.
    ``last`` is their last day, or night named by its morning, and ``apple_last`` Apple Health's under that source name.
    ``left_out`` counts those from *start* to *end* whose unit has no conversion. A night needs no unit."""
    kinds = {type_id(metric): metric for metric in metrics}
    if not kinds:
        return []
    cases = " ".join(f"WHEN '{kind}' THEN {_converted(metric)}" for kind, metric in kinds.items()
                     if metric != "sleep_hours")
    sleep = type_id("sleep_hours")
    day = f"CASE type WHEN '{sleep}' THEN date(end_utc,(tz_offset_min*60+43199)||' seconds') ELSE local_day END"
    rows = samples.execute(
        f"WITH daily AS (SELECT type,source_id,source_name,unit,local_day,provider,MAX({day}) AS last,"
        f"SUM(local_day BETWEEN ? AND ? AND value IS NOT NULL "
        f"AND type<>'{sleep}' AND CASE type {cases or 'WHEN 0 THEN 0'} END IS NULL) AS unread FROM sample "
        f"WHERE type IN ({','.join('?' * len(kinds))}) GROUP BY 1,2,3,4,5,6), "
        "dated AS (SELECT d.*,COALESCE(e.exported,'') AS exported FROM daily AS d "
        f"LEFT JOIN ({APPLE_EXPORTS}) AS e ON d.provider='apple' AND e.source_id=d.source_id) "
        "SELECT type,source_id,source_name,unit,MAX(last),MAX(MAX(CASE WHEN provider='apple' THEN last END)) "
        "OVER (PARTITION BY type,source_name),SUM(CASE WHEN provider<>'apple' OR exported=newest THEN unread ELSE 0 END) "
        "FROM (SELECT *,MAX(exported) OVER (PARTITION BY type,local_day) AS newest FROM dated) "
        "GROUP BY 1,2,3,4 ORDER BY 1,2,3,4",
        (str(start or date.min), str(end or date.max), *kinds))
    return [(kinds[row[0]], *tuple(row)[1:]) for row in rows]


def metrics(samples) -> list[dict]:
    result = []
    for row in samples.execute("SELECT DISTINCT metric FROM daily_rollup ORDER BY metric"):
        points = _points(samples, row[0])
        result.append({**_metadata(row[0], points), "sources": sorted({s for p in points for s in p["sources"]})})
    return result


def trend(samples, metric, *, start=None, end=None, bucket="week") -> dict:
    if bucket not in ("day", "week", "month"):
        raise ValueError("bucket must be day, week or month")
    points = _points(samples, metric, start, end)
    groups = {}
    for point in points:
        when = _day(point["day"])
        if when is None:
            continue
        key = when if bucket == "day" else (when - timedelta(days=when.weekday()) if bucket == "week" else when.replace(day=1))
        groups.setdefault(key.isoformat(), []).append(point)
    buckets = [{"day": key, "value": mean(p["value"] for p in group), "n_days": len(group),
                "sources": sorted({s for p in group for s in p["sources"]})} for key, group in groups.items()]
    return {**_metadata(metric, points, start, end), "bucket": bucket, "points": buckets}


def _slope(points):
    points = [p for p in points if _day(p["day"]) is not None]
    if len(points) < 2:
        return None
    xs = [(_day(p["day"]) - _day(points[0]["day"])).days for p in points]
    ys = [p["value"] for p in points]
    mx, my = mean(xs), mean(ys)
    denominator = sum((x-mx)**2 for x in xs)
    return 7 * sum((x-mx)*(y-my) for x, y in zip(xs, ys)) / denominator if denominator else None


def _window(points):
    values = [p["value"] for p in points]
    return {"mean": mean(values) if values else None, "median": median(values) if values else None,
            "n_days": len(values), "first": points[0] if points else None, "last": points[-1] if points else None,
            "first_value": values[0] if values else None, "last_value": values[-1] if values else None,
            "weekly_slope": _slope(points)}


def compare_windows(samples, metric, *, pivot, before_days=28, after_days=28) -> dict:
    if before_days < 1 or after_days < 1:
        raise ValueError("window lengths must be positive")
    pivot = _bound(pivot)
    if pivot is None:
        raise ValueError("invalid pivot date")
    low, high = pivot-timedelta(days=before_days), pivot+timedelta(days=after_days-1)
    points = _points(samples, metric, low, high)
    before = [p for p in points if _day(p["day"]) is not None and _day(p["day"]) < pivot]
    after = [p for p in points if _day(p["day"]) is not None and _day(p["day"]) >= pivot]
    half = pivot + timedelta(days=(after_days+1)//2)
    after_summary = _window(after)
    after_summary["halves"] = [_window([p for p in after if _day(p["day"]) < half]),
                               _window([p for p in after if _day(p["day"]) >= half])]
    return {**_metadata(metric, points, low, high), "pivot": pivot.isoformat(),
            "before": _window(before), "after": after_summary,
            "limits": "Descriptive association only; slopes do not establish medication effects."}


def _ended_there(samples, points, today) -> bool:
    """Whether one of these steps totals may be only as far as its source's last sync came: whoever counted that total has
    no steps from a later day. A total without any stored readings is taken as it is; one that differs from its readings is
    from before a sync that still runs or was cut off."""
    if not points:
        return False
    last, totals = {}, {}
    for day, provider, device, _, total in samples.execute(
            "SELECT local_day,provider,CASE WHEN provider IN ('conduit','eva01','phone') THEN source_id END AS device,"
            "source_name,SUM(" + _converted("steps") + ") FROM sample WHERE type=? AND local_day BETWEEN ? AND ? "
            "GROUP BY local_day,provider,CASE WHEN provider<>'hae' THEN source_id END,source_name",
            (type_id("steps"), points[0]["day"], str(today + timedelta(days=1)))):  # a phone can be a day ahead
        if total is not None:
            last[provider, device] = max(day, last.get((provider, device), day))
            totals.setdefault(day, []).append((total, (provider, device)))
    for point in points:
        counted = [source for total, source in totals.get(point["day"], []) if abs(total - point["value"]) < 1e-6 * max(1, total)]
        if point["day"] in totals and all(last[source] <= point["day"] for source in counted):
            return True
    return False


def daily_check(samples, *, thresholds=None, today=None) -> dict:
    """Only signal when each recent calendar window has all required days.

    Threshold overrides: resting_heart_rate (bpm), sleep_hours (h), weight (kg),
    steps (fraction of baseline). Baselines exclude the recent three days. For steps
    those are the last three full days, since today's count is only as far as the day has come. Steps
    from today must be there all the same, and each day's own source needs steps from a later day, as a sign
    that the day arrived in full.
    """
    limits = {"resting_heart_rate": 10, "sleep_hours": 5, "weight": 2, "steps": 0.4}
    limits.update(thresholds or {})
    now = _bound(today, end=True) if today else date.today()
    if now is None:
        raise ValueError("invalid check date")
    signals, checked = [], []
    for metric in limits:
        if metric not in ("resting_heart_rate", "sleep_hours", "weight", "steps"):
            raise ValueError("unknown daily-check threshold: " + metric)
        points = _points(samples, metric, now-timedelta(days=30), now)
        item = _metadata(metric, points, now-timedelta(days=30), now)
        last = now - timedelta(days=metric == "steps")
        first = last - timedelta(days=2)
        recent = [p for p in points if _day(p["day"]) is not None and first <= _day(p["day"]) <= last]
        baseline = [p for p in points if _day(p["day"]) is not None and _day(p["day"]) < first]
        value, reference, triggered = None, None, False
        if metric == "weight":
            earlier = [p for p in baseline if now-timedelta(days=9) <= _day(p["day"]) <= now-timedelta(days=7)]
            value = mean(p["value"] for p in recent) if len(recent) >= 2 else None
            reference = mean(p["value"] for p in earlier) if len(earlier) >= 2 else None
            triggered = value is not None and reference is not None and abs(value-reference) > limits[metric]
        elif len(recent) == 3 and (metric != "steps" or any(_day(p["day"]) == now for p in points)
                                   and not _ended_there(samples, recent, now)):
            value = mean(p["value"] for p in recent)
            reference = mean(p["value"] for p in baseline) if baseline else None
            if metric == "sleep_hours":
                triggered = value < limits[metric]
            elif reference is not None and len(baseline) >= 7:
                triggered = (value-reference > limits[metric] if metric == "resting_heart_rate"
                             else value < limits[metric]*reference)
        item.update({"recent": value, "baseline": reference, "threshold": limits[metric]})
        checked.append(item)
        if triggered:
            signals.append({**item, "message": "Outside the configured descriptive threshold; data may be incomplete."})
    return {"today": now.isoformat(), "signals": signals, "checked": checked,
            "metrics_checked": [item["metric"] for item in checked], "unit": "per metric",
            "source_policy": "daily rollups", "coverage": {p["metric"]: p["coverage"] for p in checked},
            "calc_version": CALC_VERSION}


def check_notes(checked, points, today) -> list[str]:
    """For the reader of daily_check: the days in the steps average, and which recorded metrics could not be compared and why."""
    notes, reasons = [], []
    if any(row["metric"] == "steps" and row["recent"] is not None for row in checked):
        notes.append(f"The recent steps average covers the last three full days, {today - timedelta(days=3)} to "
                     f"{today - timedelta(days=1)}; today is not in it.")
    for row in checked:
        metric = row["metric"]
        if not points[metric]:
            continue  # never recorded, or not for a month: its coverage says so
        first = today - timedelta(days=2 + (metric == "steps"))
        earlier = sum(day is not None and day < first for day in (_day(p["day"]) for p in points[metric]))
        if metric == "weight" and None in (row["recent"], row["baseline"]):
            why = "values on 2 of the last 3 days and on 2 of the days 7 to 9 days ago"
        elif metric == "steps" and row["recent"] is None:
            why = ("steps on each of the last 3 full days, first steps from today, and later steps from the source of each "
                   "of these days, as a sign that the day is complete")
        elif metric != "weight" and row["recent"] is None:
            why = "a value on each of the last 3 days, today included"
        elif metric in ("resting_heart_rate", "steps") and earlier < 7:
            why = "values on at least 7 earlier days"
        else:
            continue
        reasons.append(f"{metric} (needs {why})")
    return notes + (["Not compared: " + "; ".join(reasons) + "."] if reasons else [])


def _tick(value: float) -> str:
    """An axis number people can read: 7,970 or 104.3 or 7.19, never 7969.86 or 104.267."""
    size = abs(value)
    text = f"{value:,.0f}" if size >= 1000 else f"{value:.1f}" if size >= 10 else f"{value:.2f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _when(ordinal: int) -> str:
    day = date.fromordinal(ordinal)
    return f"{day.day} {day.strftime('%b %Y')}"


def trend_svg(points, *, unit, title, markers=()) -> str:
    """Small self-contained time plot, positioned by date. Labels are text, never markup.

    The vertical range spans at least a tenth of the values' size, so day-to-day noise is not drawn as a swing."""
    values = []
    for point in points:
        try:
            value = float(point.get("value"))
        except (TypeError, ValueError, OverflowError):
            continue
        day = _day(point.get("day") or point.get("date"))
        if day is not None and math.isfinite(value) and abs(value) <= 1e12:  # beyond any health value; no overflow
            values.append((day.toordinal(), value))
    values.sort()
    low = min((v for _, v in values), default=0.0)
    high = max((v for _, v in values), default=0.0)
    span = max(high - low, abs(low + high) / 2 * 0.1, 1e-9)
    middle = (low + high) / 2
    low, high = middle - span * 0.55, middle + span * 0.55
    first = values[0][0] if values else 0
    last = values[-1][0] if values else 0
    left, right, top, bottom = 95.0, 700.0, 45.0, 200.0

    def x(day):
        return left + (right - left) * (day - first) / max(1, last - first)

    def y(value):
        return bottom - (bottom - top) * (value - low) / (high - low)

    label = 'font-size="13" fill="#555"'
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 720 260" role="img" '
             'font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif">',
             '<title>' + _xml_text(title) + '</title>', '<rect width="720" height="260" fill="white"/>',
             '<text x="20" y="24" font-size="15" font-weight="600" fill="#222">' + _xml_text(title) + '</text>']
    if values:
        for value in (high, low):
            parts.append(f'<path d="M{left:.0f},{y(value):.2f} L{right:.0f},{y(value):.2f}" stroke="#e4e4e0"/>')
            parts.append(f'<text x="{left - 8:.0f}" y="{y(value) + 4:.2f}" text-anchor="end" {label}>'
                         + _xml_text(f"{_tick(value)} {unit}".strip()) + '</text>')
        parts.append(f'<text x="{left:.0f}" y="250" {label}>' + _xml_text(_when(first)) + '</text>')
        if last != first:
            parts.append(f'<text x="{right:.0f}" y="250" text-anchor="end" {label}>' + _xml_text(_when(last)) + '</text>')
    path = " ".join(("M" if i == 0 else "L") + f"{x(d):.2f},{y(v):.2f}" for i, (d, v) in enumerate(values))
    parts.append('<path d="' + path + '" fill="none" stroke="#226699" stroke-width="2"/>')
    if len(values) <= 24:  # sparse series (lab results): show each measurement
        parts += [f'<circle cx="{x(d):.2f}" cy="{y(v):.2f}" r="3.5" fill="#226699"/>' for d, v in values]
    taken = {222: [], 236: []}  # the two rows of labels under the chart
    for marker in markers:
        parsed = _day(marker.get("day") or marker.get("date"))
        if parsed is None:
            continue
        day = parsed.toordinal()
        if values and first <= day <= last:
            xpos = x(day)
            anchor = ' text-anchor="end"' if xpos + 7.5 * len(str(marker.get("label", ""))) > right + 15 else ""
            parts.append(f'<path d="M{xpos:.2f},40 L{xpos:.2f},{bottom + 5:.0f}" stroke="#777" stroke-dasharray="4 3"/>')
            text, at = _xml_text(marker.get("label", "")), xpos + (-4 if anchor else 4)
            start, end = (at - 7.5 * len(text), at) if anchor else (at, at + 7.5 * len(text))
            row = next((y for y, spans in taken.items() if all(end < a or start > b for a, b in spans)), None)
            if row is None:
                continue  # no room: the line stays, and the table above has the date
            taken[row].append((start, end))
            parts.append(f'<text x="{at:.2f}" y="{row}"{anchor} font-size="13" fill="#333">' + text + '</text>')
    parts.append('</svg>')
    return "".join(parts)


def _xml_text(value):
    return escape("".join(c for c in str(value) if c in "\t\n\r" or
                          0x20 <= ord(c) <= 0xD7FF or 0xE000 <= ord(c) <= 0xFFFD or
                          0x10000 <= ord(c) <= 0x10FFFF))
