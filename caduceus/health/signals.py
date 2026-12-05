"""Computed wellness signals over read-only snapshots, with each source kept separate."""
from bisect import bisect_right
from datetime import date
import math
import re
from statistics import mean, median

from ..core.policy import text_visible, visible
from . import oura, trends
from .oura_ext import DAY, read_rows, timestamp_us
from .oura_metrics import _documents, _winners, day_boundaries


_BASELINE_DAYS = 28
_MINIMUM = 7
_FULL = 14
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_ANGLERATE = math.tau / 1440  # radians per minute of the local clock

_CONFOUNDERS = "Alcohol, travel, late meals, heat or a short night can do this too."
_ASK = ("Your latest readings look a little different from your usual resting pattern. "
        "How are you feeling? Want company or a quiet minute?")
_DISCLAIMER = ("For a clinician. Oura's breathing disturbance index is not events per hour. This is not an ODI, "
               "an AHI or a screening result, and normal averages cannot rule out a sleep breathing problem.")

# Signal name, native field, unit. The log of each HRV statistic has its own series.
_OURA_RECOVERY = (("hrv_rmssd", "average_hrv", "ln(ms)"), ("resting_heart_rate", "lowest_heart_rate", "bpm"),
                  ("sleep_duration", "total_sleep_duration", "s"))
_APPLE_RECOVERY = (("hrv_sdnn", "hrv", "ln(ms)"), ("resting_heart_rate", "resting_heart_rate", "bpm"))
_STRAIN = (("temperature_deviation", "temperature_deviation", "degC", "up"),
           ("resting_heart_rate", "lowest_heart_rate", "bpm", "up"),
           ("hrv_rmssd", "average_hrv", "ln(ms)", "down"), ("respiratory_rate", "average_breath", "breaths/min", "up"))
_BREATHING = (("spo2_average", "SpO2 average", "%"),
              ("breathing_disturbance_index", "Breathing disturbance index", "index"),
              ("respiratory_rate", "Respiratory rate", "breaths/min"))


def _projection(*fields):
    return "json_object(" + ",".join(f"'{field}',json_extract(record_json,'$.{field}')" for field in fields) + ")"


_SLEEP_FIELDS = _projection("type", "bedtime_start", "bedtime_end", "total_sleep_duration", "time_in_bed",
                            "average_hrv", "lowest_heart_rate", "average_breath")


def _insufficient(have, need=_MINIMUM):
    return {"status": "not_enough_data", "have": have, "need": need}


def _numeric(value, *, unit):
    value = oura._numeric(value)
    if unit == "ln(ms)" and value is not None:
        return math.log(value) if value > 0 else None
    return value


def _series(days, field, unit):
    return {day: value for day, record in days.items()
            if (value := _numeric(record.get(field), unit=unit)) is not None}


def _prior(values, day, *, use_valid_days=False):
    first = date.min if use_valid_days else _before(day, _BASELINE_DAYS)
    return [value for label, value in values.items() if first <= label < day][-_BASELINE_DAYS:]


def _score(signal, source, value, unit, prior, *, direction=None):
    result = {"signal": signal, "source": source, "value": value, "unit": unit,
              "baseline_median": None, "z": None, "direction": direction, "have": len(prior)}
    if len(prior) < _MINIMUM:
        return {**result, **_insufficient(len(prior))}
    center = median(prior)
    mad = median(abs(point - center) for point in prior)
    result.update(baseline="full" if len(prior) >= _FULL else "provisional", baseline_median=center)
    if mad and value is not None:
        z = (value - center) / (1.4826 * mad)
        if math.isfinite(z):
            result["z"] = z
    if direction is None and value is not None:
        result["direction"] = "up" if value > center else "down" if value < center else "steady"
    return result


def _before(day, days):
    return date.fromordinal(max(date.min.toordinal(), day.toordinal() - days))


def _days(db, collection, first, last, *, projection="record_json"):
    rows = _documents(db, collection, first, last, projection)
    return {date.fromisoformat(day): record for day, record in _winners(rows, nights=collection == "sleep").items()}


def _local_day(db, now):
    utc_day = now.date()  # the operation supplies UTC
    candidates = [utc_day + delta * DAY for delta in (-1, 0, 1)]
    index = bisect_right(day_boundaries(db, candidates), timestamp_us(now)) - 1
    return candidates[max(0, index)]


def _clock_minutes(moment):
    return 60 * moment.hour + moment.minute + (moment.second + moment.microsecond / 1e6) / 60


def _clock_vector(minutes):
    return (mean(math.cos(point * _ANGLERATE) for point in minutes),
            mean(math.sin(point * _ANGLERATE) for point in minutes))


def _circular_sd(minutes):
    length = math.hypot(*_clock_vector(minutes))
    return math.sqrt(-2 * math.log(min(1, length))) / _ANGLERATE if length > 1e-12 else None


def _midpoint_difference(midpoints, free_days):
    if not isinstance(free_days, list) or any(not isinstance(day, str) or day.lower() not in _WEEKDAYS
                                             for day in free_days):
        raise ValueError("free_days must list weekday names, for example Saturday and Sunday.")
    weekdays = {_WEEKDAYS.index(day.lower()) for day in free_days}
    free = [value for day, value in midpoints.items() if day.weekday() in weekdays]
    work = [value for day, value in midpoints.items() if day.weekday() not in weekdays]
    if min(len(free), len(work)) < 2:
        return {**_insufficient(min(len(free), len(work)), 2), "free_nights": len(free), "work_nights": len(work)}
    a, b = _clock_vector(free), _clock_vector(work)
    if min(math.hypot(*a), math.hypot(*b)) <= 1e-12:
        return {"status": "unavailable", "reason": "no mean midpoint on the clock"}
    delta = (math.atan2(a[1], a[0]) - math.atan2(b[1], b[0])) / _ANGLERATE
    signed = (delta + 720) % 1440 - 720
    return {"signed_minutes": signed, "absolute_minutes": abs(signed),
            "free_nights": len(free), "work_nights": len(work)}


def sleep_regularity_index(days, *, epoch_seconds=30):
    """Score paired consecutive 24-hour arrays. Missing or partial days break the pairing."""
    if type(epoch_seconds) is not int or epoch_seconds < 30 or 86400 % epoch_seconds:
        raise ValueError("epoch_seconds must divide 24 hours and be at least 30 seconds.")
    count = 86400 // epoch_seconds
    complete = [isinstance(day, (list, tuple)) and len(day) == count and all(state in (0, 1) for state in day)
                for day in days]
    pairs = [(a, b) for i, (a, b) in enumerate(zip(days, days[1:])) if complete[i] and complete[i + 1]]
    if len(pairs) < 5:
        return _insufficient(len(pairs), 5)
    matches = sum(x == y for a, b in pairs for x, y in zip(a, b))
    return {"value": 200 * matches / (len(pairs) * count) - 100,
            "epoch_seconds": epoch_seconds, "day_pairs": len(pairs)}


def sleep_timing(db, now, days, free_days):
    today = _local_day(db, now)
    nights = _days(db, "sleep", _before(today, days - 1), today, projection=_SLEEP_FIELDS)
    times, midpoints, rows = {"onset": [], "offset": [], "midpoint": []}, {}, []
    for day, doc in nights.items():
        start = oura._localized(doc, ("bedtime_start",))
        end = oura._localized(doc, ("bedtime_end",))
        if start is None or end is None or not start < end <= now:
            continue
        midpoint = start + (end - start) / 2
        moments = {"onset": start, "offset": end, "midpoint": midpoint}
        rows.append({"day": day.isoformat(), "source": "oura",
                     **{name: moment.time().isoformat() for name, moment in moments.items()}})
        for name, moment in moments.items():
            times[name].append(_clock_minutes(moment))
        midpoints[day] = _clock_minutes(midpoint)
    count = len(rows)
    sd = {key: _circular_sd(values) for key, values in times.items()} if count >= _MINIMUM else _insufficient(count)
    contributors = ([{"signal": name, "source": "oura", "value": value, "unit": "min",
                      "baseline_median": None, "z": None, "direction": None}
                     for name, value in sd.items()] if count >= _MINIMUM else [])
    result = {"night_count": count, "nights": rows, "circular_sd_minutes": sd, "contributors": contributors,
              "sri": {"status": "unavailable", "reason": "needs 24-hour sleep/wake coverage"},
              "note": "Variability uses the local clock. Lower minutes mean more consistent timing."}
    if free_days is not None:
        result["free_day_difference"] = _midpoint_difference(midpoints, free_days)
    return result


def _apple_series(db, end):
    # Read the raw samples: daily_rollup may have selected an Oura provider instead.
    metrics = {trends.type_id(metric): (metric, trends.METRICS[metric][1]) for _, metric, _ in _APPLE_RECOVERY}
    units = [field for kind, (_, unit) in metrics.items() for field in (kind, unit)]
    rows = read_rows(db, "SELECT type,local_day,provider,avg(value) FROM sample WHERE local_day<=? "
                     "AND (type,unit) IN ((?,?),(?,?)) "
                     "AND provider IN ('apple','conduit','hae') AND value>0 AND value<1e999 "
                     "GROUP BY type,local_day,provider ORDER BY local_day", (str(end), *units))
    selected = {metric: {} for _, metric, _ in _APPLE_RECOVERY}
    for kind, label, provider, value in rows:
        day = trends._bound(label)
        if day is None or oura._numeric(value) is None:
            continue
        metric, _ = metrics[kind]
        priority = trends.DEFAULT_PREFERENCE[metric].index(provider)
        current = selected[metric].get(day)
        if current is None or priority < current[0]:
            selected[metric][day] = (priority, value)
    return {metric: {day: _numeric(value, unit=unit) for day, (_, value) in selected[metric].items()}
            for _, metric, unit in _APPLE_RECOVERY}


def _recovery_score(signal, source, unit, values, day):
    first = _before(day, 6)
    recent = [value for label, value in values.items() if first <= label <= day]
    prior = _prior(values, day, use_valid_days=source == "apple")
    return _score(signal, source, mean(recent) if recent else None, unit, prior)


def recovery(db, now, days):
    today = _local_day(db, now)
    first = _before(today, days - 1)
    nights = _days(db, "sleep", _before(first, _BASELINE_DAYS), today, projection=_SLEEP_FIELDS)
    apple = _apple_series(db, today)
    series = [(signal, "oura", unit, _series(nights, field, unit)) for signal, field, unit in _OURA_RECOVERY]
    series.extend((signal, "apple", unit, apple[metric]) for signal, metric, unit in _APPLE_RECOVERY)
    points, latest = {}, []
    for signal, source, unit, values in series:
        scores = []
        for day in values:
            if day >= first:
                score = _recovery_score(signal, source, unit, values, day)
                scores.append({"day": day.isoformat(), **score})
                points.setdefault(day, []).append(score)
        latest.append(scores[-1] if scores else _score(signal, source, None, unit, []))
    last_night = max((day for day in nights if day >= first), default=None)
    readiness = (_days(db, "daily_readiness", last_night, last_night).get(last_night, {})
                 if last_night is not None else {})
    return {"contributors": latest, "days": [{"day": day.isoformat(), "contributors": points[day]} for day in sorted(points)],
            "readiness_contributors": readiness.get("contributors", {}),
            "note": "Each value averages the available readings over seven days and uses its own source baseline."}


def _finalized_night(db, now):
    # The upper day can be ahead of UTC. Look for actual end instants, not a local date alone.
    nights = _days(db, "sleep", date.min, now.date() + DAY, projection=_SLEEP_FIELDS)
    for day in reversed(nights):
        ended = oura._localized(nights[day], ("bedtime_end",))
        if ended is not None and ended <= now:
            return day, ended, nights
    return None, None, nights


def _strain_night(nights, readiness, day):
    rows = []
    for signal, field, unit, direction in _STRAIN:
        values = _series(readiness if field == "temperature_deviation" else nights, field, unit)
        row = _score(signal, "oura", values.get(day), unit, _prior(values, day), direction=direction)
        z = row["z"]
        row["beyond"] = bool(row.get("baseline") == "full" and z is not None
                             and (z > 2 if direction == "up" else z < -2))
        rows.append(row)
    return rows


def _strain(db, day, nights, now):
    previous = _before(day, 1)
    first = _before(previous, _BASELINE_DAYS)
    nights = {key: doc for key, doc in nights.items() if first <= key <= day}
    readiness = {key: doc for key, doc in _days(db, "daily_readiness", first, day).items() if key in nights}
    current = _strain_night(nights, readiness, day)
    previous_end = oura._localized(nights.get(previous, {}), ("bedtime_end",))
    prior = _strain_night(nights, readiness, previous) if previous < day and previous_end and previous_end <= now else []
    unusual = sum(row["beyond"] for row in current) >= 2 and sum(row["beyond"] for row in prior) >= 2
    return {"night": day.isoformat(), "unusual": unusual, "contributors": current,
            "previous": {"night": previous.isoformat(), "contributors": prior}, "note": _CONFOUNDERS}


def strain(db, now):
    day, _, nights = _finalized_night(db, now)
    if day is None:
        return {**_insufficient(0), "unusual": False, "contributors": [], "note": _CONFOUNDERS}
    return _strain(db, day, nights, now)


def _stress_context(db, day):
    stress = _days(db, "daily_stress", day, day).get(day, {})
    return {"source": "oura", **{f"{name}_minutes": round(value / 60, 1)
             for name in ("stress_high", "recovery_high") if (value := oura._numeric(stress.get(name))) is not None}}


def checkin(db, now, enabled):
    if not enabled:
        return {"enabled": False}
    day, ended, nights = _finalized_night(db, now)
    if ended is None or now - ended > DAY:
        return {"flag": False, "reason": "no fresh night"}
    result = _strain(db, day, nights, now)
    return {"flag": result["unusual"], "night": day.isoformat(), "observed_at": ended.isoformat(),
            "contributors": result["contributors"], "context": _stress_context(db, day), "note": _CONFOUNDERS,
            **({"ask": _ASK} if result["unusual"] else {})}


def _quoted_journal(vault, first, last, policy):
    rows = read_rows(vault, "SELECT substr(ts,1,10),text,category FROM journal "
                     "WHERE substr(ts,1,10) BETWEEN ? AND ? ORDER BY ts,id", (str(first), str(last)))
    for day, text, category in rows:
        if visible(policy, category, kind="journal") and text_visible(policy, text):
            # Keep user text literal in Markdown, including backticks, HTML and line breaks.
            fence = "`" * max(3, max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
            yield f"\n{day}\n\n{fence}\n{text}\n{fence}"


def breathing_review(db, vault, policy, now, days):
    today = _local_day(db, now)
    first = _before(today, days - 1)
    nights = _days(db, "sleep", first, today, projection=_SLEEP_FIELDS)
    spo2 = _days(db, "daily_spo2", first, today)
    points = {name: [] for name, _, _ in _BREATHING}
    lines = ["# Breathing review", "", _DISCLAIMER, "", "## Nightly readings (Oura)", "",
             "| Night | SpO2 average (%) | Breathing disturbance index | Respiratory rate (breaths/min) |",
             "| --- | --- | --- | --- |"]
    count = 0
    for day, doc in nights.items():
        oxygen = spo2.get(day, {})
        percent = oxygen.get("spo2_percentage")
        raw = (percent.get("average") if isinstance(percent, dict) else None,
               oxygen.get("breathing_disturbance_index"), doc.get("average_breath"))
        values = [oura._numeric(value) for value in raw]
        if all(value is None for value in values):
            continue
        label = day.isoformat()
        count += 1
        cells = [f"{value:g}" if value is not None else "—" for value in values]
        lines.append("| " + " | ".join([label, *cells]) + " |")
        for (signal, _, _), value in zip(_BREATHING, values):
            if value is not None:
                points[signal].append({"day": label, "value": value})
    lines.extend(["", "## Trends", ""])
    contributors = []
    for signal, label, unit in _BREATHING:
        series = points[signal]
        if len(series) < _MINIMUM:
            lines.append(f"- {label}  —  {len(series)} of {_MINIMUM} nights needed for a trend")
            continue
        slope = trends._slope(series) / 7  # trends._slope is expressed per week
        lines.append(f"- {label}  —  {slope:+.2f} {unit} per day")
        contributors.append({"signal": signal, "source": "oura", "value": slope, "unit": f"{unit}/day",
                             "baseline_median": None, "z": None,
                             "direction": "up" if slope > 0 else "down" if slope < 0 else "steady"})
    lines.extend(["", "## Your notes", *list(_quoted_journal(vault, first, today, policy)), ""])
    result = {"night_count": count, "contributors": contributors,
              "note": "The breathing review was written on this machine."}
    return result, "\n".join(lines)
