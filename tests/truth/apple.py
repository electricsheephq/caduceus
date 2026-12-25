"""Number truth for Apple Health exports and Health Auto Export (files and live sync), read back with caduceus_trend.

One seed is one invented person: readings with real instants, devices and a home zone, then one to four deliveries (an
Apple export zip or XML, a Health Auto Export file or zip, a live sync) with at most two faults. The expected answer is
worked out from what the deliveries say, never from Caduceus's code. Attribution is separate from the verdict: a wrong
day is a violation first, and only then compared with what each known fault would produce, so a wrong day that no fault
explains is reported as ``unexplained-*``.

Documented rules checked: Apple Health before Health Auto Export per metric and day (README); within a provider the
largest daily total, the average of measurements and the longest night win (phone-app-contract, tool text); asleep
time is the union of asleep stages per device, noon to noon in the reading's own offset, named by its morning
(contracts); a night's summary beats the same source's stages (README); a later export of a day replaces the earlier
one (CHANGELOG 0.3.0); a sync never loses a day silently (README); unit, source, coverage and bucket fields (contracts);
the daily check's windows and thresholds (its docstring).

Assumptions, where the docs are silent:
* An Apple export is a full snapshot, so a reading missing from a newer export was deleted or rewritten.
* "Later export" means exported later, not imported later.
* A reading belongs to the local day it starts on, in the offset written in the file.
* A week or month value is the plain mean of its days' values; ``n_days`` is what discloses a partial bucket.
* A sleep summary is one night's total for its ``date``; it must not be cut in two.
* A sum or night the Apple export caught half-way loses to a later Health Auto Export reading of the whole of it.
* A percentage labelled ``%`` is on the 0-100 scale. A day after today needs a remark.
* Any warning in an import or sync reply counts as "said so"; a note in an answer counts only for the days or the unit it names."""
from __future__ import annotations

import io
import json
import random
import zipfile
from datetime import date, datetime, time, timedelta, timezone
from typing import NamedTuple
from zoneinfo import ZoneInfo

from .common import Home, Violation, close, speaks_of

UTC = timezone.utc
DAY = timedelta(days=1)
ZONES = ("America/New_York", "Europe/London", "Europe/Berlin", "Asia/Tokyo", "Australia/Sydney", "Asia/Kolkata",
         "America/Los_Angeles", "Pacific/Auckland", "America/St_Johns", "UTC")
CLOCK_CHANGES = (date(2025, 10, 5), date(2025, 10, 26), date(2025, 11, 2), date(2026, 3, 8), date(2026, 3, 29),
                 date(2026, 4, 5))
STONE = 6.35029318
MASS = [("kg", 1), ("lb", 0.45359237)]


class Spec(NamedTuple):
    kind: str           # sum, mean or sleep
    unit: str           # the unit the answer must carry
    apple: str          # HealthKit type
    apple_units: list   # (unit text, factor to the answer's unit)
    hae: str
    hae_units: list


def _same(kind, unit, apple, hae, hae_unit=None):
    return Spec(kind, unit, apple, [(unit, 1)], hae, [(hae_unit or unit, 1)])


SPECS = {
    "steps": _same("sum", "count", "StepCount", "step_count"),
    "active_energy": Spec("sum", "kcal", "ActiveEnergyBurned", [("kcal", 1), ("kJ", 1 / 4.184)], "active_energy",
                          [("kcal", 1), ("kJ", 1 / 4.184)]),
    "protein": _same("sum", "g", "DietaryProtein", "protein"),
    "weight": Spec("mean", "kg", "BodyMass", MASS, "weight_body_mass", MASS),
    "lean_mass": Spec("mean", "kg", "LeanBodyMass", MASS, "lean_body_mass", MASS),
    "waist": Spec("mean", "cm", "WaistCircumference", [("cm", 1), ("in", 2.54)], "waist_circumference",
                  [("cm", 1), ("in", 2.54)]),
    "bmi": _same("mean", "count", "BodyMassIndex", "body_mass_index"),
    "body_fat": Spec("mean", "%", "BodyFatPercentage", [("%", 100)], "body_fat_percentage", [("%", 1)]),
    "resting_heart_rate": _same("mean", "count/min", "RestingHeartRate", "resting_heart_rate", "count/min"),
    "heart_rate": _same("mean", "count/min", "HeartRate", "heart_rate", "bpm"),
    "hrv": _same("mean", "ms", "HeartRateVariabilitySDNN", "heart_rate_variability"),
    "vo2max": _same("mean", "mL/min·kg", "VO2Max", "vo2_max", "ml/(kg·min)"),
    "blood_glucose": Spec("mean", "mg/dL", "BloodGlucose", [("mg/dL", 1), ("mmol<180.1558800000541>/L", 18.01559)],
                          "blood_glucose", [("mg/dL", 1), ("mmol/L", 18.01559)]),
    "systolic": _same("mean", "mmHg", "BloodPressureSystolic", "blood_pressure"),
    "diastolic": _same("mean", "mmHg", "BloodPressureDiastolic", "blood_pressure"),
    "sleep_hours": Spec("sleep", "h", "SleepAnalysis", [("", 1)], "sleep_analysis", [("hr", 1)]),
}
ASLEEP = ("Core", "Deep", "REM", "Asleep")
APPLE_STAGE = {"Core": "AsleepCore", "Deep": "AsleepDeep", "REM": "AsleepREM", "Asleep": "AsleepUnspecified",
               "In Bed": "InBed", "Awake": "Awake"}
SERIES_KEYS = {"metric", "unit", "source_policy", "coverage", "calc_version", "bucket", "points", "data_range",
               "window_note", "notes"}
BENIGN = ("Imported an Apple Health XML on its own", "Sleep summaries used instead")


class Reading(NamedTuple):
    metric: str
    source: str
    start: datetime
    end: datetime
    value: float
    stage: str = ""
    device: str = ""
    born: datetime | None = None   # first visible to an export (default: when it ended)
    died: datetime | None = None   # deleted or rewritten at this instant


class Row(NamedTuple):
    """One entry as a file or reply states it. ``value`` is in the answer's unit; ``known`` is False for a unit that is
    real but outside the ones the answer converts."""
    metric: str
    source: str
    device: str
    start: datetime
    end: datetime
    day: str
    value: float
    text: str
    unit: str
    known: bool = True
    stage: str = ""


class Delivery(NamedTuple):
    provider: str          # apple or hae
    at: datetime
    first: str             # days it covers
    last: str
    rows: list             # what it says
    truth: list            # what it would say if it held whole days (differs for since-last exports only)
    shape: str             # xml, zip, daily, raw or sync


# ---------------------------------------------------------------- the person

def _at(tz, day, minutes):
    """A wall-clock moment of ``day`` as an instant."""
    return (datetime.combine(day, time(0), tz) + timedelta(minutes=minutes)).astimezone(UTC)


def _person(rng, tz, today, days, metrics):
    """What truly happened: every reading, with instants. ``today`` is only partly over when it is exported."""
    out = []
    phone, watch = "Ada’s iPhone", "Ada’s Apple\u00a0Watch"
    two = rng.random() < 0.6
    late = rng.random() < 0.12
    base = {"weight": rng.uniform(55, 110), "lean_mass": rng.uniform(40, 70), "waist": rng.uniform(65, 110),
            "bmi": rng.uniform(19, 35), "body_fat": rng.uniform(12, 40), "resting_heart_rate": rng.uniform(48, 75),
            "hrv": rng.uniform(20, 90), "vo2max": rng.uniform(28, 55), "blood_glucose": rng.uniform(80, 130)}
    missing = rng.random() < 0.2
    gap = rng.randrange(max(1, days)) if missing else -1
    for back in range(days - 1, -1, -1):
        day = today - back * DAY
        if missing and gap <= back < gap + 9:
            continue
        for metric in metrics:
            kind = SPECS[metric].kind
            if metric in ("steps", "active_energy"):
                for source in ([phone, watch] if two else [phone]):
                    minute = rng.randint(360, 480)
                    for _ in range(rng.randint(2, 4)):
                        length = rng.randint(4, 55)
                        value = rng.randint(80, 4000) if metric == "steps" else round(rng.uniform(3, 220), 3)
                        out.append(Reading(metric, source, _at(tz, day, minute), _at(tz, day, minute + length), value))
                        minute += length + rng.randint(1, 260)
                        if minute > 1380:
                            break
            elif metric == "protein":
                for minute in rng.sample(range(420, 1290), rng.randint(1, 3)):
                    out.append(Reading(metric, "Food Log", _at(tz, day, minute), _at(tz, day, minute),
                                       round(rng.uniform(4, 60), 1)))
            elif metric == "heart_rate":
                for minute in rng.sample(range(0, 1430), rng.randint(2, 5)):
                    out.append(Reading(metric, watch, _at(tz, day, minute), _at(tz, day, minute), rng.randint(45, 160)))
            elif metric == "systolic":
                for minute in rng.sample(range(400, 1300), rng.randint(0, 2)):
                    moment = _at(tz, day, minute)
                    out.append(Reading("systolic", "Cuff", moment, moment, rng.randint(100, 160)))
                    out.append(Reading("diastolic", "Cuff", moment, moment, rng.randint(60, 100)))
            elif kind == "mean":
                for minute in rng.sample(range(380, 1400), rng.choice((0, 1, 1, 1, 2))):
                    source = "Scale" if metric in ("weight", "lean_mass", "bmi", "body_fat") else watch
                    out.append(Reading(metric, source, _at(tz, day, minute), _at(tz, day, minute),
                                       round(base[metric] * rng.uniform(0.97, 1.03), 1)))
            elif metric == "sleep_hours" and rng.random() < 0.93:
                out += _night(rng, tz, day, phone, watch, two, late)
    return out


def _night(rng, tz, day, phone, watch, two, late):
    bed = rng.randint(180, 330) if late else rng.randint(-150, 90)   # minutes from the morning's midnight
    moment, out = bed, []
    for _ in range(rng.randint(2, 5)):
        length = rng.randint(50, 130)
        out.append((rng.choice(("Core", "Core", "Deep", "REM", "Awake")), moment, moment + length))
        moment += length
    if not any(stage in ASLEEP for stage, _, _ in out):
        out.append(("Core", moment, moment + 60))
        moment += 60
    tracker = watch if two else phone
    rows = [Reading("sleep_hours", tracker, _at(tz, day, a), _at(tz, day, b), 0, stage) for stage, a, b in out]
    if two:
        rows.append(Reading("sleep_hours", phone, _at(tz, day, bed - 10), _at(tz, day, moment + 5), 0, "In Bed"))
        if rng.random() < 0.3:
            rows.append(Reading("sleep_hours", phone, _at(tz, day, bed + 15), _at(tz, day, bed + 100), 0, "Asleep"))
    if rng.random() < 0.08:
        start = rng.randint(790, 960)
        rows.append(Reading("sleep_hours", tracker, _at(tz, day, start), _at(tz, day, start + rng.randint(15, 80)), 0,
                            "Core"))
    return rows


def _visible(readings, at):
    return [r for r in readings if (r.born or r.end) <= at and (r.died is None or r.died > at)]


# ---------------------------------------------------------------- deliveries

def _local(moment, tz):
    return moment.astimezone(tz)


def _number(value, factor):
    """The text a phone writes for a value in the answer's unit, and the value that text stands for."""
    text = repr(round(value / factor, 4)) if factor != 1 else repr(value)
    return text, float(text) * factor


def _apple(readings, at, tz, units, shape):
    rows = []
    for r in _visible(readings, at):
        unit, factor, known = units[r.metric]
        text, value = _number(r.value, factor)
        rows.append(Row(r.metric, r.source, r.device, _local(r.start, tz), _local(r.end, tz),
                        _local(r.start, tz).date().isoformat(), value, text, unit, known, r.stage))
    return Delivery("apple", at, "0001-01-01", "9999-12-31", rows, rows, shape)


def _hae(rng_merge, readings, at, tz, units, first, last, shape):
    """Health Auto Export of the days first..last: one entry per day (daily, sync) or every reading (raw)."""
    rows, lo, hi = [], first.isoformat(), last.isoformat()
    seen = _visible(readings, at)
    if shape == "raw":
        for row in _apple(readings, at, tz, units, shape).rows:
            nights = (_morning(row.start), _morning(row.end)) if row.metric == "sleep_hours" else (row.day, row.day)
            if lo <= nights[1] and nights[0] <= hi:
                rows.append(row)
        return Delivery("hae", at, lo, hi, rows, rows, shape)
    groups = {}
    for r in seen:
        if r.metric != "sleep_hours":
            start = _local(r.start, tz)
            if lo <= start.date().isoformat() <= hi:
                groups.setdefault((r.metric, start.date()), []).append(r)
    for (metric, day), group in sorted(groups.items(), key=lambda g: g[0]):
        totals = {}
        for r in group:
            totals.setdefault(r.source, []).append(r.value)
        if SPECS[metric].kind == "sum":   # the phone merges overlapping devices itself; its figure is taken as given
            best = max(sum(v) for v in totals.values())
            value = round(best + rng_merge * (sum(map(sum, totals.values())) - best), 3)
        else:
            value = round(sum(r.value for r in group) / len(group), 4)
        unit, factor, known = units[metric]
        text, value = _number(value, factor)
        moment = datetime.combine(day, time(0), tz)
        rows.append(Row(metric, "|".join(sorted(totals)), "", moment, moment, day.isoformat(), value, text, unit, known))
    for (day, source), (end, hours) in _summaries(seen, tz).items():
        if lo <= day <= hi:
            rows.append(Row("sleep_hours", source, "", end - timedelta(hours=hours), end, day, hours,
                            repr(hours), "hr", True, "summary"))
    return Delivery("hae", at, lo, hi, rows, rows, shape)


def _summaries(readings, tz):
    """One total per date, as the app gives it: the longest device's main sleep, dated by the day it ends."""
    sessions, best = {}, {}
    for r in sorted((r for r in readings if r.stage), key=lambda r: r.start):
        if r.stage == "In Bed":
            continue
        runs = sessions.setdefault(r.source, [])
        if runs and r.start - runs[-1][-1].end < timedelta(hours=2):
            runs[-1].append(r)
        else:
            runs.append([r])
    for source, runs in sessions.items():
        for run in runs:
            spans = [(r.start, r.end) for r in run if r.stage in ASLEEP]
            hours = round(_union(spans) / 3600, 4)
            if hours:
                end = _local(max(b for _, b in spans), tz)
                day = end.date().isoformat()
                if day not in best or hours > best[day][2]:
                    best[day] = (source, end, hours)
    return {(day, source): (end, hours) for day, (source, end, hours) in best.items()}


def _union(spans):
    total, reach = 0.0, None
    for a, b in sorted(spans):
        a = max(a, reach) if reach is not None else a
        if b > a:
            total += (b - a).total_seconds()
            reach = b
    return total


def _stamp(moment, sep=" "):
    return moment.strftime(f"%Y-%m-%d{sep}%H:%M:%S %z")


def _xml(delivery, extra=()):
    parts = ['<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE HealthData [\n<!ELEMENT HealthData (Record*)>\n]>\n'
             '<HealthData locale="en_US">\n<ExportDate value="' + _stamp(delivery.at.astimezone(UTC)) + '"/>\n']
    for row in [*delivery.rows, *extra]:
        if row.stage:
            head = 'HKCategoryTypeIdentifierSleepAnalysis"'
            value = "HKCategoryValueSleepAnalysis" + APPLE_STAGE[row.stage]
        else:
            head = f'HKQuantityTypeIdentifier{SPECS[row.metric].apple}" unit="{row.unit.replace("<", "&lt;")}"'
            value = row.text
        device = f' device="&lt;&lt;HKDevice: 0x{row.device}&gt;, name:{row.device}&gt;"' if row.device else ""
        parts.append(f'<Record type="{head} sourceName="{row.source}" sourceVersion="1"{device} '
                     f'creationDate="{_stamp(row.end)}" startDate="{_stamp(row.start)}" endDate="{_stamp(row.end)}" '
                     f'value="{value}"/>\n')
    return "".join(parts) + "</HealthData>\n"


def _entries(delivery, extra=()):
    """The rows as Health Auto Export metric objects, in its file shape or (sync) its server shape."""
    metrics, pressure = {}, {}
    sync = delivery.shape == "sync"
    for row in [*delivery.rows, *extra]:
        spec = SPECS[row.metric]
        if sync:
            midnight = datetime.combine(date.fromisoformat(row.day), time(0), row.start.tzinfo)
            night = (midnight + DAY - timedelta(seconds=1))
            entry = {"start": midnight.strftime("%Y-%m-%d %I:%M:%S %p %z"),
                     "end": night.strftime("%Y-%m-%d %I:%M:%S %p %z"), "sources": row.source}
        else:
            entry = {"date": _stamp(row.start), "source": row.source}
        if row.stage == "summary":
            entry.update(totalSleep=row.value, asleep=0, core=row.value, deep=0, rem=0, inBed=0)
            if not sync:
                entry.update(date=row.day + _stamp(row.end)[10:11] + "00:00:00" + _stamp(row.end)[19:],
                             sleepStart=_stamp(row.start), sleepEnd=_stamp(row.end))
        elif row.stage:
            entry.update(start=_stamp(row.start), end=_stamp(row.end), value=row.stage)
        elif row.metric in ("systolic", "diastolic"):
            pressure.setdefault((row.start, row.source), entry)[row.metric] = float(row.text)
            entry = pressure[row.start, row.source]
            if len([k for k in ("systolic", "diastolic") if k in entry]) == 2:
                metrics.setdefault((spec.hae, row.unit), []).append(entry)
            continue
        elif row.metric == "heart_rate":
            entry.update({"Min": float(row.text) - 5, "Avg": float(row.text), "Max": float(row.text) + 9})
        else:
            entry["qty"] = float(row.text)
        metrics.setdefault((spec.hae, row.unit), []).append(entry)
    return {"metrics": [{"name": name, "units": unit, "data": data} for (name, unit), data in metrics.items()]}


def _zip(members):
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in members:
            archive.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), body)
    return raw.getvalue()


# ---------------------------------------------------------------- the right answer

def _morning(moment):
    return (moment.date() + (DAY if moment.hour >= 12 else timedelta(0))).isoformat()


def _split(start, end):
    """An asleep interval as (night, start, end) pieces, noon to noon in the offset it ends in."""
    zone = timezone(end.utcoffset())
    start, end = start.astimezone(zone), end.astimezone(zone)
    while start < end:
        night = _morning(start)
        stop = min(end, datetime.combine(date.fromisoformat(night), time(12), zone))
        yield night, start, stop
        start = stop


def _days(rows, *, by_device=True, cut_summaries=False):
    """{(metric, day): (value, winning sources)} for the rows of one provider."""
    groups, out = {}, {}
    nights, totals = {}, {}
    for row in rows:
        who = (row.source, row.device if by_device else "")
        if row.metric != "sleep_hours":
            groups.setdefault((row.metric, row.day), {}).setdefault(who, []).append(row.value)
        elif row.stage == "summary" and not cut_summaries:
            totals.setdefault(row.day, {})[who] = row.value
        elif row.stage == "summary" or row.stage in ASLEEP:
            for night, a, b in _split(row.start, row.end):
                nights.setdefault((night, who), []).append((a.astimezone(UTC), b.astimezone(UTC)))
    for (metric, day), sources in groups.items():
        if SPECS[metric].kind == "sum":
            sums = {who: sum(values) for who, values in sources.items()}
            best = max(sums.values())
            out[metric, day] = best, {who[0] for who, total in sums.items() if close(total, best)}
        else:
            values = [v for group in sources.values() for v in group]
            out[metric, day] = sum(values) / len(values), {who[0] for who in sources}
    for (night, who), spans in nights.items():
        if who not in totals.get(night, {}):
            totals.setdefault(night, {})[who] = _union(spans) / 3600
    for night, sources in totals.items():
        best = max(sources.values())
        out["sleep_hours", night] = best, {who[0] for who, total in sources.items() if close(total, best)}
    return out


def _covers(delivery, metric, day):
    return delivery.first <= day <= delivery.last


def _newest(deliveries, pick):
    """Per metric and day, what the most recently exported delivery that covers the day says (absent: deleted)."""
    out = {}
    for delivery in sorted(deliveries, key=lambda d: d.at):
        said = _days(pick(delivery))
        out = {key: value for key, value in out.items() if not _covers(delivery, *key)}
        out.update({key: value for key, value in said.items() if _covers(delivery, *key) or key not in out})
    return out


def _half_way(apple, key, hae):
    """The newest Apple export was made before this day (or night) ended, and a later delivery covers it."""
    metric, day = key
    zone = apple.rows[0].start.tzinfo
    end = datetime.combine(date.fromisoformat(day), time(12), zone) if metric == "sleep_hours" else (
        datetime.combine(date.fromisoformat(day) + DAY, time(0), zone))
    return apple.at < end and any(d.at > apple.at and _covers(d, *key) for d in hae)


def _truth(deliveries):
    """{(metric, day): [accepted (value, sources), ...]}; the first is the best answer."""
    apple = [d for d in deliveries if d.provider == "apple" and d.rows]
    hae = [d for d in deliveries if d.provider == "hae"]
    first, second = _newest(apple, lambda d: d.truth), _newest(hae, lambda d: d.truth)
    newest = max(apple, key=lambda d: d.at) if apple else None
    out = {}
    for key in {*first, *second}:
        if key in first and key in second and _half_way(newest, key, hae):
            mean = SPECS[key[0]].kind == "mean"
            out[key] = [second[key], first[key]] if mean else [second[key]]
        else:
            out[key] = [first[key] if key in first else second[key]]
    return out, first, second


# ---------------------------------------------------------------- what each known fault would produce

def _explanations(deliveries, truth, first, second):
    """Ordered (rule, kind, realism, {(metric, day): value or None}) used only to name a wrong day."""
    apple = [d for d in deliveries if d.provider == "apple"]
    hae = [d for d in deliveries if d.provider == "hae"]
    out = []

    def merged(apple_days, hae_days):
        return {key: (apple_days.get(key) or hae_days.get(key) or (None,))[0] for key in {*truth, *apple_days, *hae_days}}

    odd = {row.metric + ":" + row.unit for d in deliveries for row in d.rows if not row.known}
    for name in sorted(odd):
        metric, unit = name.split(":")
        known = [(d, [r for r in d.rows if r.metric != metric or r.known]) for d in deliveries]
        days = merged(*({k: v for d, rows in known if d.provider == p for k, v in _days(rows).items()}
                        for p in ("apple", "hae")))
        provider = "apple" if any(r.metric == metric and not r.known for d in apple for r in d.rows) else "hae"
        out.append((f"{provider}-{metric}-unit-{unit}-dropped", "SILENT_MISSING",
                    "common" if unit == "Cal" else "plausible", {k: v for k, v in days.items() if k[0] == metric}))
    if len(apple) > 1:   # every export only adds: the first copy of a reading stays for ever
        kept = {}
        for d in apple:
            for row in d.rows:
                kept.setdefault((row.metric, row.source, row.start, row.end, row.text, row.stage), row)
        out.append(("apple-newer-export-only-adds", "SILENT_WRONG", "plausible",
                    {k: v for k, v in merged(_days(kept.values()), second).items() if k not in first}))
    if any(row.device for d in apple for row in d.rows):
        out.append(("same-named-devices-added-up", "SILENT_WRONG", "ghost", merged({k: v for d in apple for k, v in _days(d.rows, by_device=False).items()},
                                                                                 second)))
    if apple and hae:
        out.append(("apple-half-day-beats-later-hae", "SILENT_WRONG", "common", merged(first, second)))
        ends = {metric: max(day for name, day in first if name == metric) for metric, _day in first}
        out.append(("apple-last-day-of-one-metric", "SILENT_WRONG", "plausible",
                    {key: second[key][0] for key in first if key in second and key[1] == ends[key[0]]
                     and SPECS[key[0]].kind in ("sum", "sleep") and second[key][0] > first[key][0]}))
    if hae:
        noon = len(out)
        cut = {k: v for d in hae for k, v in _days(d.rows, cut_summaries=True).items() if k[0] == "sleep_hours"}
        out.append(("hae-night-summary-cut-at-noon", "SILENT_WRONG", "common", merged(first, {**{k: v for k, v in second.items() if k[0] != "sleep_hours"}, **cut})))
        last = {}
        for d in hae:   # import order
            last.update(_days(d.rows))
        newest = max(hae, key=lambda d: d.at)
        in_order = all(a.at <= b.at for a, b in zip(hae, hae[1:]))
        emptied = {k: v for k, v in last.items() if _covers(newest, *k) and k not in second}
        out.append(("hae-emptied-day-keeps-old-value", "SILENT_WRONG", "plausible",
                    {k: v[0] for k, v in emptied.items() if k not in first}))
        out.append(out.pop(noon))  # an emptied night explains more than its cut
        for one, two in zip(hae, hae[1:]):  # only what is earlier than everything in the newer file may stay
            old, new = sorted((one, two), key=lambda d: d.at)
            begin = min((r.start for r in new.rows if not r.stage), default=None)
            stays = {(r.metric, r.source, r.start, r.end, r.stage): r for r in
                     [*(r for r in old.rows if r.stage or not in_order or begin and r.start < begin), *new.rows]}
            out.append(("hae-deleted-reading-stays", "SILENT_WRONG", "plausible", merged(first, _days(stays.values()))))
            named = {(r.metric, r.day) for r in new.rows}  # a day without this metric in the newer file stays whole, deleted readings too
            whole = _days([r for r in old.rows if (r.metric, r.day) not in named])
            out.append(("hae-emptied-day-keeps-old-value", "SILENT_WRONG", "plausible",
                        {k: v[0] for k, v in whole.items() if k not in first and _covers(new, *k)}))
        evening = [d._replace(rows=[r for r in d.rows if r.stage == "summary" and r.end.hour >= 12]) for d in hae]
        out.append(("hae-evening-sleep-on-two-days", "SILENT_WRONG", "plausible",  # its stages belong to the next day by the noon rule
                    {k: v[0] for d in evening for k, v in _days(_stages(d)).items()
                     if k[1] in {str(date.fromisoformat(r.day) + DAY) for r in d.rows}}))
        for one, two in zip(hae, hae[1:]):  # an entry that was running at the first export makes the next file start earlier
            begin = min((r.start for r in two.rows if not r.stage), default=None)
            if begin and any(r.start == begin and not r.stage and r.end > one.at > r.start for r in two.rows):
                rows = [r for r in one.rows if r.stage or r.start < begin] + two.rows
                out.append(("hae-running-entry-hides-others", "SILENT_WRONG", "plausible", merged(first, _days(rows))))
            hour = begin and begin.replace(minute=0, second=0, microsecond=0)
            if begin and begin != hour and any(r.start == r.end == hour for r in one.rows):
                rows = [r for r in one.rows if r.stage or r.start < begin and not r.start == r.end == hour] + two.rows
                out.append(("hae-reading-on-the-hour", "SILENT_WRONG", "plausible", merged(first, _days(rows))))
        if any(d.truth is not d.rows for d in hae):
            out.append(("hae-part-day-export-replaces-day", "SILENT_WRONG", "plausible", merged(first, last)))
        if not in_order:
            out.append(("hae-older-export-replaces-newer", "UNSTABLE", "plausible", merged(first, last)))
    return out


# ---------------------------------------------------------------- reading the answers back

class Checker:
    def __init__(self, seed, faults):
        self.seed, self.faults, self.found, self.told = seed, faults, {}, []

    def add(self, kind, rule, detail, realism="plausible"):
        # A warning about an unread window speaks for that window's days only.
        told = [w for w in self.told if rule.startswith("sync-unreadable") or "no data in the reply" not in w]
        if kind.startswith("SILENT") and told:
            kind, detail = "SYNC_ONLY", f"{detail}; the reply said {told[0][:120]!r}"
        self.found.setdefault(rule, Violation("apple", self.seed, kind, rule, detail[:900], list(self.faults), realism))

    def reply(self, reply, *, may_fail=False):
        if "error" in reply:
            self.add("CRASH", "import-or-sync-error", json.dumps(reply)[:500])
        elif reply.get("status") not in ("succeeded", "skipped"):
            if not may_fail:
                self.add("CRASH", "import-or-sync-failed", json.dumps(reply)[:700])
        else:
            self.told += [w for w in reply.get("warnings", ()) if not w.startswith(BENIGN)]
        return reply


def _coverage(days, start=None, end=None):
    days = sorted(days)
    low = start or (date.fromisoformat(days[0]) if days else None)
    high = end or (date.fromisoformat(days[-1]) if days else None)
    out = {"first_day": days[0] if days else None, "last_day": days[-1] if days else None,
           "days_with_data": len(days), "days_in_range": (high - low).days + 1 if low and high else 0, "gaps": []}
    if low and high:
        run, present = 0, set(days)
        for n in range((high - low).days + 2):
            day = low + n * DAY
            if day <= high and day.isoformat() not in present:
                run += 1
                continue
            if run >= 7:
                out["gaps"].append({"start": (day - run * DAY).isoformat(), "end": (day - DAY).isoformat(), "days": run})
            run = 0
    return out


def _read_days(home, check, metric, truth, explanations, first, second, today):
    """Every daily value of one metric against the truth. Returns the answer's days for the bucket checks."""
    answer = home.trend(op="series", metric=metric, bucket="day")
    if "error" in answer or "points" not in answer:
        check.add("CRASH", "series-error", json.dumps(answer)[:500])
        return None
    points = {p["day"]: p for p in answer["points"]}
    if extra := {k for k in answer if k not in SERIES_KEYS}:
        check.add("MISLABELLED", "unknown-answer-key", f"{metric}: {sorted(extra)}; the checker doesn't know it")
    left_out = any("left out" in note for note in answer.get("notes", ()))
    scale = 1
    if answer["unit"] != SPECS[metric].unit:
        check.add("MISLABELLED", "unit-text", f"{metric}: unit {answer['unit']!r}")
    if metric == "body_fat" and points and all(p["value"] < 1 for p in points.values()):
        scale = 100
        day, point = next(iter(points.items()))
        check.add("MISLABELLED", "body-fat-fraction-labelled-percent",
                  f"body_fat {day}: {truth.get((metric, day), [('?',)])[0][0]} % on the phone, answered as "
                  f"{point['value']} with unit '%'", "common")
    rel = 1e-4 if metric in ("blood_glucose", "sleep_hours") else 1e-6   # rounded factor; hours given to 4 places
    keys = {day for m, day in truth if m == metric}
    for day in sorted(keys | set(points)):
        accepted = truth.get((metric, day), [])
        got = points[day]["value"] * scale if day in points else None
        sources = set(points[day]["sources"]) if day in points else set()
        if day in points and day > today.isoformat() and day in keys and not speaks_of(answer, day):
            limit = (today + DAY).isoformat() if metric == "sleep_hours" else today.isoformat()
            if day > limit:   # an afternoon nap belongs to tomorrow's night by the documented noon rule
                check.add("SILENT_WRONG", "future-day-shown-as-measured",
                          f"{metric}: {got} on {day}, but today is {today}")
        match = next((a for a in accepted if got is not None and close(got, a[0], rel=rel)), None)
        if match is None and (accepted or got is not None):
            other = second.get((metric, day))
            if other and got is not None and close(got, other[0], rel=rel) and (metric, day) in first and any(
                    rule.endswith("-dropped") and rule.startswith("apple-" + metric) for rule, *_ in explanations):
                continue   # Apple's unit was dropped and the other source answered with its own correct reading
            if speaks_of(answer, day) and (got is None or any(  # a note excuses a number only if some file gives it
                    v is not None and close(got, v, rel=rel) for v in (
                        *(p[metric, day][0] for p in (first, second) if (metric, day) in p),
                        *(days.get((metric, day)) for *_, days in explanations)))):
                continue
            want = accepted[0][0] if accepted else None
            detail = f"{metric} {day}: expected {want}, answered {got}"
            for rule, kind, realism, days in explanations:
                if (metric, day) in days:
                    guess = days[metric, day]
                    if (guess is None and got is None) or close(guess, got, rel=rel):
                        if rule.endswith("-dropped") and left_out:
                            break
                        check.add(kind, rule, detail, realism)
                        break
            else:
                check.add("SILENT_MISSING" if got is None else "SILENT_WRONG", "unexplained-" + metric, detail)
        elif match and sources != {"Health Auto Export"}:   # the live sync's entries carry the app's name (contracts)
            named = [match[1]] + [p[metric, day][1] for p in (first, second)
                                  if (metric, day) in p and close(p[metric, day][0], got, rel=rel)]
            if not any(sources == names or (SPECS[metric].kind != "mean" and len(sources) == 1 and sources <= names)
                       for names in named):
                check.add("MISLABELLED", "sources-list", f"{metric} {day}: {sorted(sources)} for {sorted(match[1])}")
    _policy_text(check, metric, answer, points, first, second, scale)
    if answer["coverage"] != _coverage(points):
        check.add("MISLABELLED", "coverage", f"{metric}: {json.dumps(answer['coverage'])}")
    return {day: {**p, "value": p["value"]} for day, p in points.items()}


def _policy_text(check, metric, answer, points, first, second, scale):
    """The stated source policy, taken at its word, must give the stated value on a day two providers cover."""
    text = answer["source_policy"]
    for day, point in points.items():
        a, b = first.get((metric, day)), second.get((metric, day))
        if not (a and b):
            continue
        got = point["value"] * scale
        if text == "all sources averaged" and close(got, a[0]) and not close(a[0], b[0], rel=1e-3):
            claim = "an average of both"
        elif text == "single source with largest daily total" and close(got, a[0]) and b[0] > a[0] * 1.001:
            claim = "the larger total"
        else:
            continue
        check.add("MISLABELLED", "source-policy-hides-provider-order",
                  f"{metric} {day}: Apple Health {a[0]:.6g}, Health Auto Export {b[0]:.6g}, answered {got:.6g} with "
                  f"source_policy {text!r}, which would be {claim}", "common")
        return


def _read_bucket(home, check, metric, days, bucket, start, end):
    """A week or month answer, with or without bounds, must be the mean of the daily answers it covers."""
    bounds = {k: v.isoformat() for k, v in (("start", start), ("end", end)) if v}
    answer = home.trend(op="series", metric=metric, bucket=bucket, **bounds)
    where = f"{metric} by {bucket} {bounds}"
    if "points" not in answer:
        check.add("CRASH", "series-error", where + json.dumps(answer)[:400])
        return
    inside = {d: p for d, p in days.items() if bounds.get("start", d) <= d <= bounds.get("end", d)}
    groups = {}
    for day, point in inside.items():
        when = date.fromisoformat(day)
        key = when - when.weekday() * DAY if bucket == "week" else when.replace(day=1) if bucket == "month" else when
        groups.setdefault(key.isoformat(), []).append(point)
    got = {p["day"]: p for p in answer["points"]}
    if list(got) != sorted(groups):
        check.add("SILENT_WRONG", "bucket-keys", f"{where}: {sorted(groups)} answered {list(got)}")
        return
    for key, group in groups.items():
        want = sum(p["value"] for p in group) / len(group)
        if not close(want, got[key]["value"]):
            check.add("SILENT_WRONG", "bucket-value", f"{where} {key}: {want} answered {got[key]['value']}")
        if got[key]["n_days"] != len(group) or set(got[key]["sources"]) != {s for p in group for s in p["sources"]}:
            check.add("MISLABELLED", "bucket-days-or-sources", f"{where} {key}: {json.dumps(got[key])}")
    if answer["coverage"] != _coverage(inside, start, end):
        check.add("MISLABELLED", "coverage", f"{where}: {json.dumps(answer['coverage'])}")
    whole = {"first_day": min(days), "last_day": max(days)} if days else None
    if answer.get("data_range") != whole:
        check.add("MISLABELLED", "data-range", f"{where}: {answer.get('data_range')} for {whole}")
    if bool(answer.get("window_note")) != bool(days and end and end.isoformat() < max(days)):
        check.add("MISLABELLED", "window-note", f"{where}: {answer.get('window_note')}")


def _read_metrics(home, check, series):
    answer = home.trend(op="metrics")
    listed = {row["metric"]: row for row in answer.get("metrics", ())}
    have = {metric for metric, days in series.items() if days}
    if set(listed) != have:
        check.add("SILENT_MISSING", "metrics-list", f"listed {sorted(listed)}, series exist for {sorted(have)}")
    for metric in have & set(listed):
        row, days = listed[metric], series[metric]
        if (row["unit"] != SPECS[metric].unit or row["coverage"] != _coverage(days)
                or set(row["sources"]) != {s for p in days.values() for s in p["sources"]}):
            check.add("MISLABELLED", "metrics-row", f"{metric}: {json.dumps(row)[:600]}")


def _goes_on(deliveries, day, value, today):
    """Whether a provider that counted this steps total for the day also has steps from a later one, from what was sent."""
    said = {(d.provider, key[1]): [] for d in deliveries for key in _days(d.rows) if key[0] == "steps"}
    for d in deliveries:
        for key, (total, _) in _days(d.rows).items():
            if key[0] == "steps":
                said[d.provider, key[1]].append(total)
    counted = {provider for (provider, when), totals in said.items() if when == day and any(close(t, value) for t in totals)}
    ahead = (today + DAY).isoformat()
    return not counted or any(provider in counted and day < when <= ahead for provider, when in said)


def _read_check(home, check, series, today, deliveries):
    """op=check against its stated windows: the last three days, all present, compared with the days before them;
    for steps the last three full days, if today has steps too and whoever counted each day goes on after it."""
    answer = home.trend(op="check")
    limits = {"resting_heart_rate": 10, "sleep_hours": 5, "weight": 2, "steps": 0.4}
    rows = {row["metric"]: row for row in answer.get("checked", ())}
    signals = {row["metric"] for row in answer.get("signals", ())}
    if answer.get("today") != today.isoformat() or set(rows) != set(limits):
        check.add("CRASH", "check-shape", json.dumps(answer)[:500])
        return
    for metric, limit in limits.items():
        days = {(today - date.fromisoformat(d)).days: p["value"] for d, p in series.get(metric, {}).items()}
        skip = int(metric == "steps")
        recent = [v for back, v in days.items() if skip <= back <= 2 + skip]
        before = [v for back, v in days.items() if 3 + skip <= back <= 30]
        if metric == "steps" and (0 not in days or not all(
                _goes_on(deliveries, d, p["value"], today) for d, p in series.get(metric, {}).items()
                if 1 <= (today - date.fromisoformat(d)).days <= 3)):
            recent = []
        if metric == "weight":
            before = [v for back, v in days.items() if 7 <= back <= 9]
            value = sum(recent) / len(recent) if len(recent) >= 2 else None
            usual = sum(before) / len(before) if len(before) >= 2 else None
            alarm = value is not None and usual is not None and abs(value - usual) > limit
        else:
            value = sum(recent) / 3 if len(recent) == 3 else None
            usual = sum(before) / len(before) if before and value is not None else None
            enough = value is not None and len(before) >= 7
            alarm = (value is not None and value < limit if metric == "sleep_hours" else
                     enough and (value - usual > limit if metric == "resting_heart_rate" else value < limit * usual))
        row = rows[metric]
        same = all((want is None and got is None) or (want is not None and close(want, got))
                   for want, got in ((value, row["recent"]), (usual, row["baseline"])))
        if metric == "sleep_hours":
            gap = None if value is None else value - limit
        elif value is None or usual is None or metric != "weight" and not enough:
            gap = None
        else:
            gap = (abs(value - usual) - limit if metric == "weight" else
                   value - usual - limit if metric == "resting_heart_rate" else value - limit * usual)
        tie = gap is not None and abs(gap) < 1e-6  # exactly at the limit: rounding decides
        if not same or alarm != (metric in signals) and not tie:
            check.add("SILENT_WRONG", "check-op", f"{metric}: expected recent {value}, usual {usual}, signal {alarm}; "
                      + json.dumps({k: row[k] for k in ("recent", "baseline", "threshold")}))


# ---------------------------------------------------------------- one person, start to finish

def _units(rng, metrics, provider, odd):
    """One unit per metric for a whole export, as the phone's settings give it."""
    out = {}
    for metric in metrics:
        unit, factor = rng.choice(getattr(SPECS[metric], provider + "_units"))
        out[metric] = unit, factor, True
    if odd == "Cal" and "active_energy" in out and provider == "apple":
        out["active_energy"] = "Cal", 1, False
    if odd == "st" and "weight" in out:
        out["weight"] = "st", STONE, False
    return out


def _server(delivery, *, empty=False, unreadable=(), too_large=None, fail_after=None, inclusive=True):
    """Health Auto Export's MCP server over one delivery's daily rows. Returns the call Hermes would make."""
    calls = []

    def call(_server_name, tool, args, timeout=None):
        if fail_after is not None and len(calls) >= fail_after:
            return {"ok": False, "error": "server stopped"}
        if tool == "get_workouts":
            return {"ok": True, "result": json.dumps({"data": {"workouts": []}})}
        calls.append(args)
        if empty:
            return {"ok": True, "result": json.dumps({"data": {"metrics": []}})}
        if len(calls) in unreadable:
            return {"ok": True, "result": "The request timed out."}
        first, last = args["start"], args["end"]
        if too_large and (date.fromisoformat(last) - date.fromisoformat(first)).days > too_large:
            return {"ok": True, "result": '{"data": {"metr', "truncated": True}
        names = args["metrics"].split(",")
        rows = [r for r in delivery.rows if SPECS[r.metric].hae in names and first <= r.day
                and (r.day <= last if inclusive else r.day < last)]
        return {"ok": True, "result": json.dumps({"data": _entries(delivery._replace(rows=rows))})}
    return call


def _plan(rng):
    """The route and the faults. More than half the people have none, few have two."""
    route = rng.choices(("apple", "apple2", "hae", "hae2", "sync", "both"), (30, 18, 12, 12, 14, 14))[0]
    menu = {"apple": ["energy-in-Cal", "weight-in-stone", "doubled-entries", "truncated-file", "future-date",
                      "same-named-devices"],
            "apple2": ["energy-in-Cal", "deleted-reading", "condensed-readings", "unit-switch", "older-imported-last",
                       "export-abroad", "imported-again"],
            "hae": ["weight-in-stone", "doubled-entries", "truncated-file", "future-date", "summary-and-stages",
                    "daily-and-hourly-zip"],
            "hae2": ["older-imported-last", "deleted-reading", "since-last-export", "older-last-in-zip",
                     "imported-again"],
            "sync": ["unreadable-reply", "empty-reply", "reply-too-large", "failed-half-way", "synced-abroad", "deleted-reading",
                     "weight-in-stone"],
            "both": ["energy-in-Cal", "older-imported-last", "imported-again"]}[route]
    faults = rng.sample(menu, rng.choices((0, 1, 2), (55, 36, 9))[0])
    if "empty-reply" in faults:   # nothing is left for another server fault to spoil
        faults = ["empty-reply"]
    return route, faults


def check(seed):
    rng = random.Random(seed)
    route, faults = _plan(rng)
    tz = ZoneInfo(rng.choice(ZONES))
    away = ZoneInfo(rng.choice([z for z in ZONES if z != tz.key]))
    today = (rng.choice(CLOCK_CHANGES) + rng.randrange(1, 9) * DAY if rng.random() < 0.35
             else date(2025, 9, 1) + rng.randrange(300) * DAY)
    days = rng.choice((3, 5, 8, 12, 16, 24, 40))
    pool = [m for m in SPECS if m != "diastolic"]
    metrics = rng.sample(pool, rng.randint(1, 3))
    for fault, metric in (("energy-in-Cal", "active_energy"), ("unit-switch", "active_energy"),
                          ("weight-in-stone", "weight"), ("deleted-reading", "weight"), ("condensed-readings", "steps"),
                          ("same-named-devices", "steps"), ("daily-and-hourly-zip", "steps"),
                          ("since-last-export", "steps"), ("summary-and-stages", "sleep_hours")):
        if fault in faults and metric not in metrics:
            metrics.append(metric)
    readings = _person(rng, tz, today, days, metrics)
    if "systolic" in metrics:
        metrics.append("diastolic")
    now = _at(tz, today, rng.randint(840, 1380))
    back = rng.randint(1, max(1, min(6, days - 1)))
    before = _at(tz, today - back * DAY, rng.randint(560, 1300))

    if "deleted-reading" in faults:   # a slipped digit, seen by the first export and then removed on the phone
        slip = _at(tz, today - (back + 1 if route == "apple2" else back) * DAY, 430)
        readings.append(Reading("weight", "Health", slip, slip, 7.5, born=slip, died=before + timedelta(minutes=5)))
    if "condensed-readings" in faults:   # two readings the phone later stores as one
        done = sorted((r for r in readings if r.metric == "steps" and r.end < before), key=lambda r: (r.source, r.start))
        a, b = next(((a, b) for a, b in zip(done, done[1:]) if a.source == b.source and b.start - a.end < DAY / 2
                     and _local(a.start, tz).date() == _local(b.start, tz).date()), (None, None))
        if a:
            gone = before + timedelta(minutes=5)
            readings = [r._replace(died=gone) if r in (a, b) else r for r in readings]
            readings.append(Reading("steps", a.source, a.start, b.end, a.value + b.value, born=gone))
    if "same-named-devices" in faults:
        names = {name: str(n) for n, name in enumerate(sorted({r.source for r in readings}), 1)}
        readings = [r._replace(device=names[r.source], source="Apple Device") if r.metric == "steps" else r
                    for r in readings]
    if "future-date" in faults:
        victim = rng.choice([m for m in metrics if SPECS[m].kind != "sleep"] or ["steps"])
        moment = _at(tz, today + rng.randint(3, 700) * DAY, 600)
        readings.append(Reading(victim, "Old Gadget", moment, moment, 61, born=before))
        if victim in ("systolic", "diastolic"):
            readings.append(Reading("diastolic" if victim == "systolic" else "systolic", "Old Gadget", moment, moment,
                                    61, born=before))
        metrics = list(dict.fromkeys([*metrics, victim]))

    odd = "Cal" if "energy-in-Cal" in faults else "st" if "weight-in-stone" in faults else None
    checker = Checker(seed, faults)
    merge = round(rng.uniform(0, 0.4), 2)
    units = {p: _units(rng, metrics + ["steps"], p, odd) for p in ("apple", "hae")}
    if "sleep_hours" in metrics:
        units["hae"]["sleep_hours"] = "hr", 1, True
    first_day = today - (days - 1) * DAY
    shape = rng.choice(("xml", "zip"))
    config = {"hae_backfill_days": days}
    deliveries, answers = [], {}

    def hae(at, first, last, kind=None, where=tz):
        return _hae(merge, readings, at, where, units["hae"], first, last, kind)

    if route == "apple":
        deliveries = [_apple(readings, now, tz, units["apple"], shape)]
    elif route == "apple2":
        second_units = dict(units["apple"])
        if "unit-switch" in faults:
            units["apple"]["active_energy"], second_units["active_energy"] = ("kcal", 1, True), ("kJ", 1 / 4.184, True)
        deliveries = [_apple(readings, before, tz, units["apple"], shape),
                      _apple(readings, now, away if "export-abroad" in faults else tz, second_units, shape)]
    elif route == "hae":
        kind = "daily" if {"summary-and-stages", "daily-and-hourly-zip"} & set(faults) else rng.choice(("daily", "raw"))
        last = max([today, *(_local(r.start, tz).date() for r in readings)])
        deliveries = [hae(now, first_day, last, kind)]
    elif route == "hae2":
        kind = "daily" if "older-last-in-zip" in faults else rng.choice(("daily", "raw"))
        split = _local(before, tz).date()
        if "since-last-export" in faults:
            one, two = hae(before, first_day, split, "raw"), hae(now, split, today, "raw")
            deliveries = [one, two._replace(rows=[r for r in two.rows if r.end > before or r.stage])]
        else:
            deliveries = [hae(before, first_day, split, kind),
                          hae(now, max(first_day, split - rng.randint(0, 3) * DAY), today, kind)]
    elif route == "sync":
        earlier = today - back * DAY
        deliveries = [hae(before, earlier - days * DAY, earlier, "sync")]
        if rng.random() < 0.6 or "synced-abroad" in faults or "deleted-reading" in faults:
            deliveries.append(hae(now, earlier - 2 * DAY, today, "sync", away if "synced-abroad" in faults else tz))
    else:
        partner = rng.choice(("daily", "sync"))
        apple = _apple(readings, before, tz, units["apple"], shape)
        deliveries = [apple, hae(now, first_day - (DAY if partner == "sync" else timedelta(0)), today, partner)]
        if rng.random() < 0.3:   # the Apple export is the newer one
            deliveries = [hae(before, first_day, _local(before, tz).date(), "daily"),
                          _apple(readings, now, tz, units["apple"], shape)]
    order = list(reversed(deliveries)) if "older-imported-last" in faults else deliveries

    abroad = "export-abroad" in faults
    with Home(config=config, today=today) as home:
        order = _deliver(home, checker, rng, order, faults, tz, today)
        truth, first, second = _truth(order)
        explanations = _explanations(order, truth, first, second)
        if "daily-and-hourly-zip" in faults:
            explanations.append(("hae-daily-and-hourly-added-up", "SILENT_WRONG", "plausible",
                                 {k: 2 * v[0] for k, v in second.items() if k[0] == "steps"}))
        if "older-last-in-zip" in faults:
            explanations.insert(0, ("hae-zip-older-member-wins", "UNSTABLE", "plausible",
                                    _zip_older_last(*order)))
        if "empty-reply" in faults:   # what the server sends while the phone's health data is locked is not known here
            explanations.insert(0, ("sync-empty-reply-counts-as-read", "SILENT_MISSING", "plausible",
                                    {key: None for key in truth}))
        if "unreadable-reply" in faults:
            explanations.insert(0, ("sync-unreadable-window-never-read-again", "SILENT_MISSING", "plausible",
                                    {key: None for key in truth}))
        series = {}
        for metric in dict.fromkeys(metrics):
            if abroad:   # which day a reading made at home belongs to is a judgement; the order test below is not
                answers[metric] = home.trend(op="series", metric=metric, bucket="day").get("points")
                continue
            got = _read_days(home, checker, metric, truth, explanations, first, second, today)
            if got is not None:
                series[metric] = got
        if not abroad:
            metric = rng.choice(list(series) or ["steps"])
            start = first_day + rng.randrange(days) * DAY if rng.random() < 0.5 else None
            end = (start or first_day) + rng.randrange(days) * DAY if rng.random() < 0.5 else None
            _read_bucket(home, checker, metric, series.get(metric, {}), rng.choice(("week", "week", "month", "day")),
                         start, end)
            _read_metrics(home, checker, series)
            _read_check(home, checker, series, today, order)
    if abroad:
        with Home(config=config, today=today) as home:
            _deliver(home, checker, rng, list(reversed(deliveries)), [], tz, today)
            for metric, points in answers.items():
                again = home.trend(op="series", metric=metric, bucket="day").get("points")
                if again != points:
                    shown = [next((p for p in side if p not in other), None)
                             for side, other in ((points, again), (again, points))]
                    checker.add("UNSTABLE", "apple-days-follow-first-imported-zone",
                                f"{metric}: home export then export abroad gives {shown[0]}, the other order {shown[1]}")
    return list(checker.found.values())


def _zip_older_last(old, new):
    """Both members hold an entry for the same day and source; the one read last stays."""
    kept = {(r.metric, r.source, r.start, r.stage and r.end): r for r in [*new.rows, *old.rows]}
    return {k: v[0] for k, v in _days(kept.values(), cut_summaries=True).items()}


def _deliver(home, checker, rng, order, faults, tz, today):
    """Hand every delivery to Caduceus as its file or sync. Returns the deliveries as the truth should see them."""
    if "older-last-in-zip" in faults:
        old, new = order[0], order[1]
        members = [("b-new.json", json.dumps({"data": _entries(new)})), ("a-old.json", json.dumps({"data": _entries(old)}))]
        checker.reply(home.capture(op="import", path=str(home.write("health.zip", _zip(members)))))
        return [old, new]
    paths = []
    for number, delivery in enumerate(order):
        if delivery.shape == "sync":
            _sync(home, checker, rng, delivery, faults, number, len(order), today)
            continue
        rows = delivery.rows
        extra = rng.sample(rows, min(len(rows), 4)) if "doubled-entries" in faults else []
        extra = [r for r in extra if r.metric not in ("systolic", "diastolic")]
        if delivery.provider == "apple":
            body, name = _xml(delivery, extra), f"export{number}.xml"
            if delivery.shape == "zip":
                inside = rng.choice(("apple_health_export/export.xml", "apple_health_export/exportar.xml"))
                body, name = _zip([(inside, body)]), f"export{number}.zip"
        else:
            if "summary-and-stages" in faults:
                extra += _stages(delivery)
            body, name = json.dumps({"data": _entries(delivery, extra)}), f"HealthAutoExport-{number}.json"
            if "daily-and-hourly-zip" in faults:
                hourly = _hourly(delivery)
                body, name = _zip([("daily.json", body), ("hourly.json", json.dumps({"data": hourly}))]), "health.zip"
        if "truncated-file" in faults and rows:
            cut = body[:int(len(body) * 0.7)]
            reply = home.capture(op="import", path=str(home.write("cut-" + name, cut)))
            if reply.get("status") == "succeeded":
                checker.add("SILENT_WRONG", "truncated-file-accepted", json.dumps(reply)[:600])
        path = str(home.write(name, body))
        paths.append(path)
        checker.reply(home.capture(op="import", path=path))
    if "imported-again" in faults and paths:
        checker.reply(home.capture(op="import", path=rng.choice(paths)))
    return order


def _stages(delivery):
    """The same nights again as stages of the same source, a little shorter: the summary must win, once."""
    return [r._replace(stage="Core", start=(r.end - timedelta(hours=r.value * 0.8)).replace(microsecond=0))
            for r in delivery.rows if r.stage == "summary"]


def _hourly(delivery):
    """The day's steps again as two hourly entries, as a second automation in the same folder writes them."""
    rows = []
    for r in delivery.rows:
        if r.metric == "steps":
            part = float(int(r.value * 0.6))
            for hour, value in ((9, part), (18, r.value - part)):
                moment = r.start + timedelta(hours=hour)
                rows.append(r._replace(start=moment, end=moment, value=value, text=repr(value)))
    return _entries(delivery._replace(rows=rows))


def _sync(home, checker, rng, delivery, faults, number, total, today):
    when = delivery.at.astimezone(delivery.rows[0].start.tzinfo if delivery.rows else UTC).date()
    home.freeze(date.fromisoformat(delivery.last) if delivery.last <= today.isoformat() else when)
    options = {"inclusive": rng.random() < 0.5}
    if "reply-too-large" in faults:
        options["too_large"] = rng.choice((2, 5))
    if number == 0 and "failed-half-way" in faults:
        home.ctx.call_mcp = _server(delivery, fail_after=rng.randint(0, 2), **options)
        checker.reply(home.capture(op="sync", source="hae"), may_fail=True)
    if number == 0 and "unreadable-reply" in faults:
        options["unreadable"] = (rng.randint(1, 3),)
    options["empty"] = number == 0 and "empty-reply" in faults
    home.ctx.call_mcp = _server(delivery, **options)
    reply = checker.reply(home.capture(op="sync", source="hae"), may_fail="unreadable-reply" in faults)
    if reply.get("status") == "failed" and "unreadable-reply" in faults:
        checker.told += reply.get("warnings", [])[:1]
    home.freeze(today)
