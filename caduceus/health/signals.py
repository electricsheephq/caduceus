"""Computed wellness signals over read-only snapshots, with each source kept separate."""
from bisect import bisect_right
from collections import deque
from datetime import date, datetime, timedelta
import math
import re
from statistics import mean, median

from ..core.policy import text_visible, visible
from . import oura, trends
from .oura_ext import DAY, early_records, read_rows, timestamp_us
from .oura_metrics import DAY_METRICS, _documents, _winners, day_boundaries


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
_MAD_FLOOR = {"bpm": 1.0, "ln(ms)": 0.05, "degC": 0.1, "breaths/min": 0.25, "s": 600}
_APPLE_PROVIDERS = "('apple','conduit','eva01','phone','hae')"
_READINESS_CONTRIBUTORS = frozenset(field.removeprefix("contributors.") for _, _, field in DAY_METRICS["daily_readiness"]
                                   if field.startswith("contributors."))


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


def _score(signal, source, value, unit, prior, *, direction=None):
    result = {"signal": signal, "source": source, "value": value, "unit": unit,
              "baseline_median": None, "z": None, "direction": direction, "have": len(prior)}
    if len(prior) < _MINIMUM:
        return {**result, **_insufficient(len(prior))}
    center = median(prior)
    mad = median(abs(point - center) for point in prior)
    result.update(baseline="full" if len(prior) >= _FULL else "provisional", baseline_median=center)
    if mad and value is not None:
        z = (value - center) / (1.4826 * max(mad, _MAD_FLOOR[unit]))
        if math.isfinite(z):
            result["z"] = z
    if direction is None and value is not None:
        result["direction"] = "up" if value > center else "down" if value < center else "steady"
    return result


def _before(day, days):
    return date.fromordinal(max(date.min.toordinal(), day.toordinal() - days))


def _days(db, collection, first, last, *, projection="record_json"):
    rows = _documents(db, collection, first, last, projection)
    sleep = collection == "sleep"
    winners = _winners(rows, nights=sleep)
    return {date.fromisoformat(day): doc for day, doc in winners.items()
            if not sleep or doc.get("type") == "long_sleep" or (oura._numeric(doc.get("total_sleep_duration")) or 0) >= 10800}


def _local_day(db, now):
    utc_day = now.date()  # the operation supplies UTC
    candidates = [utc_day + delta * DAY for delta in (-1, 0, 1)]

    def apple_offset_us():
        rows = read_rows(db, f"SELECT tz_offset_min FROM sample WHERE provider IN {_APPLE_PROVIDERS} "
                         "AND typeof(tz_offset_min)='integer' AND tz_offset_min BETWEEN -720 AND 840 "
                         "AND julianday(start_utc)<=julianday(?) ORDER BY id DESC LIMIT 1", (now.isoformat(),))
        offset_minutes, = next(iter(rows), (0,))
        return offset_minutes * 60_000_000

    bounds = day_boundaries(db, candidates, fallback_offset=apple_offset_us)
    index = bisect_right(bounds, timestamp_us(now)) - 1
    return candidates[max(0, index)]


def _clock_minutes(moment):
    return 60 * moment.hour + moment.minute + (moment.second + moment.microsecond / 1e6) / 60


def _clock_vector(minutes):
    return (mean(math.cos(point * _ANGLERATE) for point in minutes),
            mean(math.sin(point * _ANGLERATE) for point in minutes))


def _clock_delta(minutes):
    delta = (minutes + 720) % 1440 - 720
    return 720 if delta == -720 and minutes > 0 else delta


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
    signed = _clock_delta(delta)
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
        onset, offset = _clock_minutes(start), _clock_minutes(end)
        interval = end - start + end.utcoffset() - start.utcoffset()
        midpoint = (onset + interval.total_seconds() / 120) % 1440
        midpoint_clock = (datetime.min + timedelta(minutes=midpoint)).time()
        rows.append({"day": day.isoformat(), "source": "oura",
                     "onset": start.time().isoformat(), "offset": end.time().isoformat(),
                     "midpoint": midpoint_clock.isoformat()})
        for name, minutes in (("onset", onset), ("offset", offset), ("midpoint", midpoint)):
            times[name].append(minutes)
        midpoints[day] = midpoint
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


def _apple_series(db, end, preference):
    # Read the raw samples: daily_rollup may have selected an Oura provider instead.
    metrics = {trends.type_id(metric): (metric, trends.METRICS[metric][1]) for _, metric, _ in _APPLE_RECOVERY}
    units = [field for kind, (_, unit) in metrics.items() for field in (kind, unit)]
    rows = read_rows(db, "SELECT type,local_day,provider,avg(value) FROM sample "
                     f"LEFT JOIN ({trends.APPLE_EXPORTS}) USING (source_id) WHERE local_day<=? "
                     "AND (type,unit) IN ((?,?),(?,?)) "
                     f"AND provider IN {_APPLE_PROVIDERS} AND value>0 AND value<1e999 "
                     "GROUP BY type,local_day,provider,exported ORDER BY local_day,exported", (str(end), *units))
    selected = {metric: {} for _, metric, _ in _APPLE_RECOVERY}
    for kind, label, provider, value in rows:
        day = trends._bound(label)
        if day is None or oura._numeric(value) is None:
            continue
        metric, _ = metrics[kind]
        priority = preference[metric].index(provider)
        current = selected[metric].get(day)
        if current is None or priority <= current[0]:  # of one day's Apple exports the newest comes last
            selected[metric][day] = (priority, value)
    return {metric: {day: _numeric(value, unit=unit) for day, (_, value) in selected[metric].items()}
            for _, metric, unit in _APPLE_RECOVERY}


def _recovery_scores(signal, source, unit, values, first):
    recent = deque()
    prior = deque(maxlen=_BASELINE_DAYS)
    for day, value in values.items():
        week_start = _before(day, 6)
        while recent and recent[0][0] < week_start:
            prior.append(recent.popleft())
        if source == "oura":
            baseline_start = _before(week_start, _BASELINE_DAYS)
            while prior and prior[0][0] < baseline_start:
                prior.popleft()
        recent.append((day, value))
        if day >= first:
            yield day, _score(signal, source, mean(point for _, point in recent), unit, [point for _, point in prior])


def recovery(db, now, days, preference):
    today = _local_day(db, now)
    first = _before(today, days - 1)
    nights = _days(db, "sleep", _before(first, _BASELINE_DAYS + 6), today, projection=_SLEEP_FIELDS)
    apple = _apple_series(db, today, preference)
    series = [(signal, "oura", unit, _series(nights, field, unit)) for signal, field, unit in _OURA_RECOVERY]
    series.extend((signal, "apple", unit, apple[metric]) for signal, metric, unit in _APPLE_RECOVERY)
    points, latest = {}, []
    for signal, source, unit, values in series:
        last_score = _score(signal, source, None, unit, [])
        for day, score in _recovery_scores(signal, source, unit, values, first):
            last_score = {"day": day.isoformat(), **score}
            points.setdefault(day, []).append(score)
        latest.append(last_score)
    readiness = _days(db, "daily_readiness", first, today)
    raw = readiness[next(reversed(readiness))].get("contributors") if readiness else None
    numeric = {}
    if isinstance(raw, dict):
        numeric = {key: value for key, value in raw.items() if key in _READINESS_CONTRIBUTORS
                   and (type(value) is int or (type(value) is float and math.isfinite(value)))}
    withheld = len(raw) - len(numeric) if isinstance(raw, dict) else int(raw is not None)
    return {"contributors": latest, "days": [{"day": day.isoformat(), "contributors": points[day]} for day in sorted(points)],
            "readiness_contributors": numeric,
            "note": "Each value averages the available readings over seven days and uses its own source baseline.",
            **({"withheld": withheld} if withheld else {})}


def _finalized_night(db, now):
    # Local labels can run backward across time zones. Compare the aware end instants.
    nights = _days(db, "sleep", date.min, now.date() + DAY, projection=_SLEEP_FIELDS)
    ends = {day: ended for day, doc in nights.items()
            if (ended := oura._localized(doc, ("bedtime_end",))) is not None}
    latest = max((day for day, ended in ends.items() if ended <= now), key=ends.get, default=None)
    return latest, ends, nights


def _strain_night(nights, readiness, ends, day):
    first = _before(day, _BASELINE_DAYS)
    prior_days = {label for label in nights if first <= label < day and (label not in ends or ends[label] < ends[day])}
    rows = []
    for signal, field, unit, direction in _STRAIN:
        values = _series(readiness if field == "temperature_deviation" else nights, field, unit)
        prior = [value for label, value in values.items() if label in prior_days]
        row = _score(signal, "oura", values.get(day), unit, prior, direction=direction)
        z = row["z"]
        row["beyond"] = bool(row.get("baseline") == "full" and z is not None
                             and (z > 2 if direction == "up" else z < -2))
        rows.append(row)
    return rows


def _strain(db, day, nights, ends):
    start = oura._localized(nights[day], ("bedtime_start",))
    earliest_end = ends[day] - timedelta(hours=36)
    previous = max((label for label, end in ends.items()
                    if start is not None and earliest_end <= end < min(start, ends[day])), key=ends.get, default=None)
    first = _before(min(day, previous or day), _BASELINE_DAYS)
    last = max(day, previous or day)
    nights = {key: doc for key, doc in nights.items() if first <= key <= last}
    readiness = {key: doc for key, doc in _days(db, "daily_readiness", first, last).items() if key in nights}
    current = _strain_night(nights, readiness, ends, day)
    prior = _strain_night(nights, readiness, ends, previous) if previous is not None else []
    unusual = sum(row["beyond"] for row in current) >= 2 and sum(row["beyond"] for row in prior) >= 2
    return {"night": day.isoformat(), "unusual": unusual, "contributors": current,
            "previous": {"night": previous.isoformat(), "contributors": prior} if previous is not None else None,
            "note": _CONFOUNDERS}


def strain(db, now):
    day, ends, nights = _finalized_night(db, now)
    if day is None:
        return {**_insufficient(0), "unusual": False, "contributors": [], "note": _CONFOUNDERS}
    return _strain(db, day, nights, ends)


def _stress_context(db, day):
    stress = _days(db, "daily_stress", day, day).get(day, {})
    return {"source": "oura", **{f"{name}_minutes": round(value / 60, 1)
             for name in ("stress_high", "recovery_high") if (value := oura._numeric(stress.get(name))) is not None}}


def checkin(db, now, enabled):
    if not enabled:
        return {"enabled": False}
    day, ends, nights = _finalized_night(db, now)
    if day is None or now - ends[day] > DAY:
        if early := early_records(db, date.today()):
            return {"flag": False, "reason": f"Oura records dated after today by this computer's date: {early}. "
                                             "They are not stored yet. Sync again once that day starts here."}
        return {"flag": False, "reason": "no fresh night"}
    result = _strain(db, day, nights, ends)
    return {"flag": result["unusual"], "night": day.isoformat(), "observed_at": ends[day].isoformat(),
            "contributors": result["contributors"], "context": _stress_context(db, day), "note": _CONFOUNDERS,
            **({"ask": _ASK} if result["unusual"] else {})}


def _quoted_journal(vault, first, last, policy):
    rows = read_rows(vault, "SELECT substr(ts,1,10),text,category FROM journal "
                     "WHERE substr(ts,1,10) BETWEEN ? AND ? ORDER BY ts,id", (str(first), str(last)))
    quoted, withheld = [], 0
    for day, text, category in rows:
        if visible(policy, category, kind="journal") and text_visible(policy, text):
            # Keep user text literal in Markdown, including backticks, HTML and line breaks.
            fence = "`" * max(3, max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
            quoted.append(f"\n{day}\n\n{fence}\n{text}\n{fence}")
        else:
            withheld += 1
    return quoted, withheld


def breathing_review(db, vault, policy, now, days, *, journal_unavailable=False):
    today = _local_day(db, now)
    first = _before(today, days - 1)
    nights = _days(db, "sleep", first, today, projection=_SLEEP_FIELDS)
    spo2 = _days(db, "daily_spo2", first, today)
    points = {name: [] for name, _, _ in _BREATHING}
    lines = ["# Breathing review", "", _DISCLAIMER, "", "## Nightly readings (Oura)", "",
             "| Night | SpO2 average (%) | Breathing disturbance index | Respiratory rate (breaths/min) |",
             "| --- | --- | --- | --- |"]
    count = 0
    for day in sorted(nights.keys() | spo2.keys()):
        doc = nights.get(day, {})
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
        if day not in nights:
            cells[2] = ""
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
    result = {"night_count": count, "contributors": contributors,
              "note": "The breathing review was written on this machine."}
    if journal_unavailable:
        lines.extend(["", "## Your notes: could not be read", ""])
    else:
        quoted, withheld = _quoted_journal(vault, first, today, policy)
        result["withheld"] = withheld
        lines.extend(["", "## Your notes", *quoted, ""])
    return result, "\n".join(lines)
