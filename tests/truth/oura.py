"""Oura: an invented person wears a ring, Oura's service changes its mind, Caduceus syncs now and then and is asked.

``Service`` answers Caduceus's HTTP requests at the opener, so paging, date filters, 401/403/429/500, cut-off replies and
killed syncs are real. Everything it holds is versioned by the instant it became visible in Oura. The right answer is
worked out here, from what Oura holds at the moment of the last sync, with the rules in docs/oura-fields.md,
docs/contracts.md and CHANGELOG. No Caduceus calculation is imported.

Assumptions where the docs are silent:
- After a sync that says ``succeeded``, an answer should match what Oura shows for the days since the back-fill start.
  Days before that start are optional, but a value given for one must be right.
- Documented limits (deleted events stay, "trends use the stored row") still count when the answer itself is silent about
  them. The rulebook asks for an answer that is right or says so.
- A bare ``documents_skipped`` count in a reply that says ``succeeded`` counts as "the sync said so" (SYNC_ONLY).
- The extension pass runs after the reply, so its failures are only in ``/caduceus oura status``: that is not "said so".
- A missing run of days that the answer itself lists under ``coverage.gaps`` is said, not silent.
- An afternoon nap counts to the next morning's ``sleep_hours``, which may stay unlisted until that day comes.
- ``late_nap`` and ``rest`` periods stay out of ``sleep_hours`` (Caduceus's own tests say so; the docs do not).
- Oura filters every dated collection by the record's own day. The end date is inclusive for some people, exclusive for
  others, since both have been reported.

``touched`` records which (collection, day) each fault changed. It only names the cause of a wrong answer; it never
excuses one. A wrong answer nobody touched is reported as ``unexplained-...``."""
from __future__ import annotations

import io
import json
import math
import os
import random
import re
import sqlite3
import threading
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from http.client import IncompleteRead
from pathlib import Path
from statistics import mean, median
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo

from .common import Home, ROOT, Violation, close

UTC, DAY = timezone.utc, timedelta(days=1)
SCOPES = "daily heartrate workout spo2 heart_health stress tag session personal ring_configuration".split()
SCOPE_OF = {"daily_stress": "stress", "daily_resilience": "stress", "daily_spo2": "spo2", "vO2_max": "heart_health",
            "daily_cardiovascular_age": "heart_health", "workout": "workout", "session": "session", "tag": "tag",
            "enhanced_tag": "tag", "heartrate": "heartrate", "ring_battery_level": "ring_configuration",
            "ring_configuration": "ring_configuration", "personal_info": "personal"}
CORE = ("sleep", "daily_sleep", "daily_readiness", "daily_activity", "daily_stress", "daily_resilience", "daily_spo2",
        "daily_cardiovascular_age", "vO2_max", "workout")
EXTRA = ("session", "enhanced_tag", "tag", "sleep_time", "rest_mode_period")
READINGS = {"heartrate": "bpm", "ring_battery_level": "level"}
ZONES = ("America/Los_Angeles", "America/New_York", "Europe/London", "Europe/Berlin", "Asia/Kolkata", "Asia/Bangkok",
         "Asia/Tokyo", "Australia/Sydney", "Pacific/Auckland")
LEVELS = ("limited", "adequate", "solid", "strong", "exceptional")

# The metrics table of docs/oura-fields.md: metric -> (collection, unit). Field paths follow from the names.
DOC_METRICS = {}
for _line in (ROOT / "docs" / "oura-fields.md").read_text(encoding="utf-8").splitlines():
    _cells = _line.split("|")
    if len(_cells) > 4 and _cells[1].strip().startswith("`"):
        for _name, _unit in re.findall(r"`(\w+)` \(([^)]*)\)", _cells[3]):
            DOC_METRICS[_name] = (_cells[1].strip().strip("`"), _unit)
_FIELDS = {"readiness_score": "score", "sleep_score": "score", "activity_score": "score",
           "readiness_temperature_trend_deviation": "temperature_trend_deviation",
           "active_energy": "active_calories", "stress_high_minutes": "stress_high",
           "recovery_high_minutes": "recovery_high", "resilience_level": "level", "spo2_sleep": "spo2_percentage.average",
           "cardiovascular_age": "vascular_age", "cv_pulse_wave_velocity": "pulse_wave_velocity", "vo2max_oura": "vo2_max",
           "hrv_rmssd_sleep": "average_hrv", "lowest_heart_rate_sleep": "lowest_heart_rate",
           "average_heart_rate_sleep": "average_heart_rate", "breath_rate_sleep": "average_breath"}
_ACTIVITY = {"average_met_minutes", "equivalent_walking_distance", "high_activity_met_minutes", "high_activity_time",
             "inactivity_alerts", "low_activity_met_minutes", "low_activity_time", "medium_activity_met_minutes",
             "medium_activity_time", "meters_to_target", "non_wear_time", "resting_time", "sedentary_met_minutes",
             "sedentary_time", "target_calories", "target_meters", "total_calories"}
_READY = ("activity_balance", "body_temperature", "hrv_balance", "previous_day_activity", "previous_night",
          "recovery_index", "resting_heart_rate", "sleep_balance", "sleep_regularity")

# How likely a real user is to meet each cause. The report explains each choice.
REALISM = {
    "late-upload": "plausible", "late-revision": "plausible", "scope-approved-later": "plausible",
    "workout-deleted": "common", "session-deleted": "plausible", "tag-deleted": "plausible",
    "workout-replaced": "plausible", "workout-moved": "plausible", "night-replaced": "plausible",
    "night-deleted": "plausible", "night-gone": "plausible", "score-replaced": "plausible",
    "no-personal-scope": "plausible", "unverified-first-pass": "ghost", "rest-mode-end-unseen": "plausible",
    "oversized": "ghost", "machine-day-behind": "plausible", "other-account": "plausible",
    "sync-failed": "common", "extension-failed": "plausible", "text-only-tag": "plausible",
    "gone-record-still-listed": "plausible", "first-day-partial": "common", "not-read-again": "plausible", "resync-changes-answer": "plausible",
}


# A cause named by an earlier entry, or by a fault, explains a day better than these.
_LAST = ("machine-day-behind", "extension-failed", "sync-failed", "not-read-again")


class Killed(BaseException):
    """The process went away in the middle of a sync."""


class _Memory(sqlite3.Connection):
    """The same SQLite, holding the file's content in memory. It changes the run time, not an answer: one person in
    twenty runs on real files, and any seed can be repeated on them with ``check(seed, files=True)``."""

    def execute(self, sql, *args):
        if sql == "PRAGMA database_list":
            return super().execute("SELECT 0,'main',?", (self.path,))
        return super().execute(sql, *args)


class _Databases:
    """Stands in for ``sqlite3.connect``. A keeper connection holds each database until its person is done."""

    def __init__(self):
        self.connect, self.keepers = sqlite3.connect, {}

    def __call__(self, name, **options):
        path = unquote(name.removeprefix("file://").split("?")[0])
        path = str(Path(path).resolve())
        shared = Path(path).as_uri().replace("file://", "file:") + "?vfs=memdb"
        if path not in self.keepers:
            Path(path).touch()
            self.keepers[path] = self.connect(shared, uri=True, check_same_thread=False)
        handle = self.connect(shared, **{**options, "uri": True, "factory": _Memory})
        handle.path = path
        return handle

    def close(self):
        for keeper in self.keepers.values():
            keeper.close()


def _iso(moment):
    return moment.isoformat()


def _start_day(doc):
    return date.fromisoformat(doc.get("day") or doc["start_day"])


# ---------------------------------------------------------------- Oura's side

class Service:
    """Oura's API for one account. ``versions[collection][id]`` is a list of (visible from, record or None)."""

    def __init__(self, person_id, *, end_inclusive, page_size):
        self.person_id, self.end_inclusive, self.page_size = person_id, end_inclusive, page_size
        self.versions = defaultdict(lambda: defaultdict(list))
        self.readings = defaultdict(list)  # (visible from, instant, record)
        self.now, self.trouble, self.reverse = None, {}, False
        self.scopes, self.delivered, self.pages, self.requests = set(SCOPES), [], defaultdict(int), 0
        self.token = 1

    def put(self, collection, record, since):
        self.versions[collection][record["id"]].append((since, record))

    def drop(self, collection, ident, since):
        """Gone for good: an update that was still to come under this id never happens."""
        kept = [item for item in self.versions[collection][ident] if item[0] <= since]
        self.versions[collection][ident] = [*kept, (since, None)]

    def holds(self, collection, now=None):
        """What Oura shows for a collection at ``now``: {id: record}."""
        now, shown = now or self.now, {}
        for ident, history in self.versions[collection].items():
            seen = [item for item in history if item[0] <= now]
            if seen and (record := max(seen, key=lambda item: item[0])[1]) is not None:
                shown[ident] = record
        return shown

    def holds_readings(self, collection, now=None):
        return [(at, record) for since, at, record in self.readings[collection] if since <= (now or self.now)]

    def __call__(self, request, *, timeout=None):
        parts = urlsplit(request.full_url)
        assert parts.hostname == "api.ouraring.com", "the fake Oura serves only Oura's API"
        if parts.path == "/oauth/token":
            self.token += 1
            return self._reply({"access_token": f"at-{self.token}", "refresh_token": "rt", "expires_in": 86400,
                                "token_type": "Bearer"})
        name = parts.path.rsplit("/", 1)[1]
        query = {key: values[0] for key, values in parse_qs(parts.query).items()}
        self.requests += 1
        trouble = self.trouble.get(name)
        if trouble and trouble[0] != "cut" and (trouble[1] is None or trouble[1] > 0):
            if trouble[1] is not None:
                trouble[1] -= 1
            if trouble[0] == "kill":
                raise Killed()
            if trouble[0] == 401:
                if request.get_header("Authorization") == "Bearer at-1":
                    self._refuse(request, 401)
            else:
                self._refuse(request, trouble[0])
        if SCOPE_OF.get(name, "daily") not in self.scopes:
            self._refuse(request, 403)
        if name == "personal_info":
            return self._reply({"id": self.person_id, "email": "invented@example.invalid", "age": 40})
        if name == "ring_configuration":
            return self._reply({"data": [{"id": "ring-1", "size": 9}], "next_token": None})
        records, first, last = self._select(name, query)
        at = int(unquote(query.get("next_token", "0")))
        size = self.page_size or max(1, len(records))
        page, following = records[at:at + size], at + size
        more = following < len(records)
        body = json.dumps({"data": page, "next_token": str(following) if more else None}).encode()
        if trouble and trouble[0] == "cut" and not more:
            if trouble[1] == "json":
                return io.BytesIO(body[:len(body) // 2])
            raise IncompleteRead(body[:10])
        if not more:
            self.delivered.append((name, first, last, records))
        return self._reply(json.loads(body))

    def _select(self, name, query):
        if name in READINGS:
            first, last = (datetime.combine(date.fromisoformat(query[key]), time(), UTC)
                           for key in ("start_datetime", "end_datetime"))
            return [record for at, record in self.holds_readings(name) if first <= at < last], first, last
        first, last = date.fromisoformat(query["start_date"]), date.fromisoformat(query["end_date"])
        if not self.end_inclusive:
            last -= DAY
        records = sorted((record for record in self.holds(name).values() if first <= _start_day(record) <= last),
                         key=lambda record: (str(_start_day(record)), str(record.get("id"))), reverse=self.reverse)
        return records, first, last

    @staticmethod
    def _reply(page):
        return io.BytesIO(json.dumps(page).encode())

    @staticmethod
    def _refuse(request, status):
        raise HTTPError(request.full_url, status, "invented", {"Retry-After": "1"}, io.BytesIO(b"{}"))


class Content:
    """Records for the oracle: collections of {id: record} and reading lists of (instant, record)."""

    def __init__(self, documents, readings):
        self.documents, self.readings = documents, readings
        self._cache = {}

    def once(self, key, work):
        if key not in self._cache:
            self._cache[key] = work()
        return self._cache[key]


def oura_now(service):
    return Content({name: service.holds(name) for name in (*CORE, *EXTRA)},
                   {name: service.holds_readings(name) for name in READINGS})


class Delivered:
    """What a careful reader would know from the replies alone: a complete reply for a range replaces that range."""

    def __init__(self):
        self.documents = {name: {} for name in (*CORE, *EXTRA)}
        self.readings = {name: {} for name in READINGS}

    def take(self, delivered):
        for name, first, last, records in delivered:
            if name in READINGS:
                self.readings[name].update({record["timestamp"]: record for record in records})
                continue
            known = self.documents[name]
            for ident in [key for key, record in known.items() if first <= _start_day(record) <= last]:
                del known[ident]
            known.update({record["id"]: record for record in records if record.get("id")})

    def content(self):
        return Content({name: dict(records) for name, records in self.documents.items()},
                       {name: [(datetime.fromisoformat(stamp), record) for stamp, record in records.items()]
                        for name, records in self.readings.items()})


# ---------------------------------------------------------------- the right answers

def _number(value):
    return float(value) if type(value) in (int, float) and math.isfinite(value) else None


def _path(record, field):
    for part in field.split("."):
        record = record.get(part) if isinstance(record, dict) else None
    return record


def _field(metric):
    if metric in _FIELDS:
        return _FIELDS[metric]
    prefix, _, rest = metric.partition("_")
    if prefix == "night":
        return rest
    if prefix == "activity" and rest in _ACTIVITY:
        return rest
    return "contributors." + rest if prefix in ("sleep", "readiness", "activity", "resilience") else metric


def main_nights(content):
    """The longest long_sleep of each Oura day, or else its longest ``sleep``."""
    def work():
        best = {}
        for record in content.documents["sleep"].values():
            if record.get("type") in ("long_sleep", "sleep"):
                rank = (record["type"] == "long_sleep", record.get("total_sleep_duration") or 0)
                day = _start_day(record)
                if day not in best or rank > best[day][0]:
                    best[day] = rank, record
        return {day: best[day][1] for day in sorted(best)}
    return content.once("nights", work)


def signal_nights(content):
    return {day: record for day, record in main_nights(content).items()
            if record["type"] == "long_sleep" or (record.get("total_sleep_duration") or 0) >= 3 * 3600}


def sleep_hours(content):
    """Asleep five-minute runs, cut at local noon and named by the morning; overlapping periods count once."""
    nights = defaultdict(list)
    for record in content.documents["sleep"].values():
        if record.get("type") not in ("long_sleep", "sleep"):
            continue
        start = datetime.fromisoformat(record["bedtime_start"])
        phases = record.get("sleep_phase_5_min")
        if phases:
            spans = [(start + index * timedelta(minutes=5), start + (index + 1) * timedelta(minutes=5))
                     for index, phase in enumerate(phases) if phase in "123"]
        else:
            spans = [(start, start + timedelta(seconds=record["total_sleep_duration"]))]
        for low, high in spans:
            noon = datetime.combine(low.date(), time(12), low.tzinfo)
            for a, b, label in ((low, min(high, noon), low.date()), (max(low, noon), high, low.date() + DAY)):
                if a < b:
                    nights[label].append((a.astimezone(UTC), b.astimezone(UTC)))
    totals = {}
    for label, spans in nights.items():
        reach, seconds = datetime.min.replace(tzinfo=UTC), 0.0
        for a, b in sorted(spans):
            seconds += max(0.0, (b - max(a, reach)).total_seconds())
            reach = max(reach, b)
        totals[label] = min(20.0, seconds / 3600)
    return totals


def day_start(content, day):
    """Midnight in the main night's offset (nearest earlier night, then nearest later, then UTC), never backwards."""
    nights = main_nights(content)

    def midnight(label):
        known = [night for night in nights if night <= label][-1:] or list(nights)[:1]
        offset = datetime.fromisoformat(nights[known[0]]["bedtime_start"]).utcoffset() if known else timedelta()
        return datetime.combine(label, time(), UTC) - offset

    return content.once(("start", day), lambda: max(midnight(day), midnight(day - DAY)))


def local_day(content, instant):
    label = (instant + 2 * DAY).date()
    while day_start(content, label) > instant:
        label -= DAY
    return label


def reading_days(content, collection):
    def work():
        days = defaultdict(list)
        for instant, record in content.readings[collection]:
            days[local_day(content, instant)].append(record[READINGS[collection]])
        return dict(days)
    return content.once(("readings", collection), work)


def values(content, metric):
    """{day: value} for one metric of docs/oura-fields.md."""
    collection, unit = DOC_METRICS[metric]
    if metric == "sleep_hours":
        return content.once(metric, lambda: sleep_hours(content))
    if collection in READINGS:
        return {day: mean(points) for day, points in reading_days(content, collection).items()}
    if collection in ("session", "workout"):
        totals = defaultdict(float)
        for record in content.documents[collection].values():
            if metric.endswith("_minutes"):
                value = (datetime.fromisoformat(record["end_datetime"])
                         - datetime.fromisoformat(record["start_datetime"])).total_seconds() / 60
            else:
                value = 1 if metric == "session_count" else _number(record.get(metric.split("_", 1)[1]))
            if value is not None:
                totals[_start_day(record)] += value
        return dict(totals)
    if collection == "sleep":
        records = main_nights(content)
    else:
        records = {}
        for record in content.documents[collection].values():
            records[_start_day(record)] = record
    answer = {}
    for day, record in records.items():
        if metric == "hrv_rmssd":
            items = [_number(item) for item in (record.get("hrv") or {}).get("items") or ()]
            value = mean(numbers) if (numbers := [item for item in items if item is not None]) else None
        else:
            raw = _path(record, _field(metric))
            value = LEVELS.index(raw) + 1 if metric == "resilience_level" and raw in LEVELS else _number(raw)
            if value is not None and unit == "min":
                value /= 60
        if value is not None:
            answer[day] = value
    return answer


def _score(value, prior, floor, up):
    """Robust z against the prior values, as docs/contracts.md describes it."""
    if len(prior) < 7:
        return {"baseline_median": None, "z": None, "status": "not_enough_data", "have": len(prior), "beyond": False}
    center = median(prior)
    mad = median(abs(item - center) for item in prior)
    z = (value - center) / (1.4826 * max(mad, floor)) if mad and value is not None else None
    full = len(prior) >= 14
    return {"baseline_median": center, "z": z, "have": len(prior), "baseline": "full" if full else "provisional",
            "beyond": bool(full and z is not None and (z > 2 if up else z < -2))}


def _log(value):
    return math.log(value) if value is not None and value > 0 else None


def _plain(value):
    return value


_RECOVERY = {"hrv_rmssd": ("average_hrv", _log, 0.05), "resting_heart_rate": ("lowest_heart_rate", _plain, 1.0),
             "sleep_duration": ("total_sleep_duration", _plain, 600)}
_STRAIN = {"temperature_deviation": ("temperature_deviation", _plain, 0.1, True),
           "resting_heart_rate": ("lowest_heart_rate", _plain, 1.0, True),
           "hrv_rmssd": ("average_hrv", _log, 0.05, False), "respiratory_rate": ("average_breath", _plain, 0.25, True)}


def _daily(content, collection):
    return {_start_day(record): record for record in content.documents[collection].values()}


def _night_values(records, field, shape):
    found = {day: shape(_number(record.get(field))) for day, record in records.items()}
    return {day: value for day, value in found.items() if value is not None}


def want_recovery(content, now, days):
    today = local_day(content, now)
    wanted = {}
    for signal, (field, shape, floor) in _RECOVERY.items():
        found = _night_values(signal_nights(content), field, shape)
        for day in found:
            if today - (days - 1) * DAY <= day <= today:
                week = [value for label, value in found.items() if day - 6 * DAY <= label <= day]
                prior = [value for label, value in found.items() if day - 34 * DAY <= label <= day - 7 * DAY]
                wanted[str(day), signal] = {"value": mean(week), **_score(mean(week), prior, floor, True)}
    return wanted


def _ends(content):
    return {day: datetime.fromisoformat(record["bedtime_end"]) for day, record in signal_nights(content).items()}


def want_strain(content, now):
    nights, ends = signal_nights(content), _ends(content)
    done = [day for day in ends if ends[day] <= now]
    if not done:
        return None
    last = max(done, key=ends.get)
    start = datetime.fromisoformat(nights[last]["bedtime_start"])
    earlier = [day for day in ends if ends[last] - timedelta(hours=36) <= ends[day] < start]
    previous = max(earlier, key=ends.get, default=None)

    def rows(day):
        scored = {}
        for signal, (field, shape, floor, up) in _STRAIN.items():
            records = _daily(content, "daily_readiness") if field == "temperature_deviation" else nights
            found = {label: value for label, value in _night_values(records, field, shape).items() if label in nights}
            prior = [value for label, value in found.items() if day - 28 * DAY <= label < day and ends[label] < ends[day]]
            scored[signal] = {"value": found.get(day), **_score(found.get(day), prior, floor, up)}
        return scored

    current, before = rows(last), rows(previous) if previous else {}
    unusual = all(sum(row["beyond"] for row in group.values()) >= 2 for group in (current, before))
    return {"night": str(last), "ended": ends[last], "rows": current, "unusual": unusual,
            "previous": str(previous) if previous else None, "before": before}


def _circle(minutes):
    turns = [2 * math.pi * item / 1440 for item in minutes]
    return mean(math.sin(turn) for turn in turns), mean(math.cos(turn) for turn in turns)


def want_timing(content, now, days, free):
    today, clocks = local_day(content, now), {}
    for day, record in signal_nights(content).items():
        start, end = (datetime.fromisoformat(record[key]) for key in ("bedtime_start", "bedtime_end"))
        if today - (days - 1) * DAY <= day <= today and end <= now:
            midnight = datetime.combine(start.date(), time())
            onset, offset = ((item.replace(tzinfo=None) - midnight).total_seconds() / 60 for item in (start, end))
            clocks[day] = onset, offset, (onset + offset) / 2
    wanted = {"count": len(clocks), "sd": None, "free": None}
    if len(clocks) >= 7:
        wanted["sd"] = [math.sqrt(-2 * math.log(math.hypot(*_circle(column)))) * 1440 / (2 * math.pi)
                        for column in zip(*clocks.values())]
    groups = [[clock[2] for day, clock in clocks.items() if (day.strftime("%A") in free) is side] for side in (True, False)]
    if min(map(len, groups)) >= 2:
        angles = [math.atan2(*_circle(group)) * 1440 / (2 * math.pi) for group in groups]
        wanted["free"] = (angles[0] - angles[1] + 720) % 1440 - 720
    return wanted


def _per_day(points):
    """Least-squares change per day."""
    xs = [day.toordinal() for day in points]
    middle, level = mean(xs), mean(points.values())
    return sum((x - middle) * (y - level) for x, y in zip(xs, points.values())) / sum((x - middle) ** 2 for x in xs)


def want_breathing(content, now, days):
    today = local_day(content, now)
    window = lambda found: {day: value for day, value in sorted(found.items())
                            if today - (days - 1) * DAY <= day <= today}
    columns = {"spo2_average": window(values(content, "spo2_sleep")),
               "breathing_disturbance_index": window(values(content, "breathing_disturbance_index")),
               "respiratory_rate": window(_night_values(signal_nights(content), "average_breath", _plain))}
    return columns


# ---------------------------------------------------------------- the person

class Person:
    def __init__(self, seed, *, faults=None):
        self.rng = rng = random.Random(seed)
        self.seed = seed
        self.touched = defaultdict(set)
        self.asked = {}  # collection -> earliest day a core request covered
        self.faults = []
        self.zones = [ZoneInfo(rng.choice(ZONES))]
        length = rng.choice((14, 20, 26, 34, 45))
        # One in four lives through a clock change.
        anchor = rng.choice((date(2026, 3, 29), date(2026, 10, 25), date(2026, 3, 8), date(2026, 4, 5))) \
            if rng.random() < 0.25 else date(2025, 6, 1) + rng.randrange(500) * DAY
        self.first = anchor - rng.randrange(5, length - 4) * DAY
        self.days = [self.first + index * DAY for index in range(length)]
        self.last = self.days[-1]
        self.span = [self.first + index * DAY for index in range(-1, length + 2)]  # what a fault can reach by any calendar
        self.trips = {}
        if rng.random() < 0.15:
            away = ZoneInfo(rng.choice([name for name in ZONES if name != self.zones[0].key]))
            out = rng.randrange(4, length - 2)
            back = out + rng.randrange(2, 12)
            self.trips = {day: away for index, day in enumerate(self.days) if out <= index < back}
            self.faults.append("travel")
        self.shift_worker = rng.random() < 0.04
        self.service = Service("person-a", end_inclusive=rng.random() < 0.5, page_size=rng.choice((None, None, 4, 11)))
        self.zulu = rng.random() < 0.5
        self.unwell = set(self.days[-2:]) if rng.random() < 0.2 else set()
        self.machine = rng.choice(("with-person", "with-person", "home", "UTC"))
        self._live()
        # Caduceus is connected on ``joined`` and then syncs on some mornings, always on the last day.
        joined = rng.randrange(3, max(4, length - 6))
        step = rng.choice((1, 1, 2, 3, 4))
        self.sync_days = sorted({*self.days[joined::step], self.last})
        if len(self.sync_days) > 7:
            self.sync_days = [self.sync_days[0], *self.sync_days[-6:]]
        self.hour = rng.choice((8, 9, 10, 11, 19))
        self.backfill = rng.choice((joined + 3, 60, 120, max(3, joined - 2)))
        self.start = self.machine_day(self.sync_days[0]) - (self.backfill - 1) * DAY
        self.scopes = {day: list(SCOPES) for day in self.sync_days}
        self.trouble = defaultdict(dict)
        self.mode = {}
        names = faults if faults is not None else rng.sample(FAULTS, rng.choice((0, 0, 0, 0, 1, 1, 1, 2, 2)))
        for name in names:
            if FAULT[name](self):
                self.faults.append(name)
        if "no-personal-scope" in self.faults:  # it blocks every edit of a stored session or rest mode
            for tags in self.touched.values():
                if tags & {"session-edited", "rest-mode-end-unseen"}:
                    tags.add("no-personal-scope")

    def zone(self, day):
        return self.trips.get(day, self.zones[0])

    def at(self, day, hour):
        """An instant by the person's own clock."""
        return datetime.combine(day, time(), self.zone(day)).astimezone(UTC) + timedelta(hours=hour)

    def sync_at(self, day):
        return self.at(day, self.hour)

    def machine_day(self, day):
        """``date.today()`` on the computer that runs Caduceus, at that day's sync."""
        zone = {"UTC": UTC, "home": self.zones[0]}.get(self.machine, self.zone(day))
        return self.sync_at(day).astimezone(zone).date()

    def start_of(self, collection):
        """A permission approved later "reads its own back-fill window" (CHANGELOG, 0.6.0), counted from that approval.
        A later sync reads again the days before it, which can reach further back than a short first window."""
        scope = SCOPE_OF.get(collection, "daily")
        approved = next(day for day in self.sync_days if scope in self.scopes[day])
        start = self.machine_day(approved) - (self.backfill - 1) * DAY
        if approved != self.sync_days[0]:  # the ordinary look-back may already reach further than a short window
            before = self.sync_days[self.sync_days.index(approved) - 1]
            start = min(start, self.machine_day(before) - 2 * DAY)
        return min(start, self.asked.get(collection, start))

    def touch(self, collection, day, name):
        self.touched[collection, day].add(name)

    def _live(self):
        for index, day in enumerate(self.days):
            self._night(index, day)
            self._daily(day)
            self._events(day)
            self._readings(day)

    def period(self, day, start, minutes, kind, ident, **extra):
        rng = self.rng
        zone = start.tzinfo
        phases = ""
        while len(phases) < minutes // 5:
            phases += rng.choice("1223342") * rng.randint(1, 9)
        phases = phases[:minutes // 5]
        end = (start.astimezone(UTC) + timedelta(minutes=5 * len(phases))).astimezone(zone)
        asleep = 300 * sum(phase != "4" for phase in phases)
        average = rng.randint(35, 80)
        record = {"id": ident, "day": str(day), "type": kind, "bedtime_start": _iso(start), "bedtime_end": _iso(end),
                  "sleep_phase_5_min": phases, "time_in_bed": 300 * len(phases),
                  "total_sleep_duration": max(300, asleep + rng.randrange(-140, 140)),
                  "deep_sleep_duration": 300 * phases.count("1"), "light_sleep_duration": 300 * phases.count("2"),
                  "rem_sleep_duration": 300 * phases.count("3"), "awake_time": 300 * phases.count("4"),
                  "latency": rng.randrange(0, 1800, 30), "efficiency": rng.randint(70, 98), "period": 0,
                  "restless_periods": rng.randint(40, 300), "average_hrv": average, "average_breath": rng.randint(100, 150) / 8,
                  "lowest_heart_rate": rng.randint(44, 56), "average_heart_rate": rng.randint(560, 640) / 10,
                  "readiness_score_delta": rng.choice((None, 0.0, -3.0)), "sleep_score_delta": rng.choice((None, 0, 2)),
                  "hrv": {"interval": 300.0, "timestamp": _iso(start),
                          "items": [rng.choice((None, average + rng.randint(-9, 9))) for _ in range(5)]},
                  "heart_rate": {"interval": 300.0, "timestamp": _iso(start), "items": [55.0, None, 51.0]}}
        if day in self.unwell:
            record.update(lowest_heart_rate=78, average_hrv=14, average_breath=22.5)
        return {**record, **extra}

    def _night(self, index, day):
        rng, zone, since = self.rng, self.zone(day), self.at(day, 7.9)
        if index == 0:
            return
        if rng.random() > 0.04:
            if self.shift_worker:
                start = self.at(day, 8.5 + rng.random()).astimezone(zone)
                since = self.at(day, 18)
            else:
                start = (self.at(day, 0) - timedelta(minutes=rng.randrange(-90, 150), seconds=rng.randrange(60))).astimezone(zone)
            start = start.replace(microsecond=0)
            minutes = rng.randrange(300, 390)
            short = rng.random() < 0.03
            record = self.period(day, start, rng.randrange(60, 170) if short else minutes,
                                 "sleep" if short else "long_sleep", f"night-{day}")
            if rng.random() < 0.05:
                del record["sleep_phase_5_min"]
            if rng.random() < 0.05:
                record[rng.choice(("average_hrv", "average_breath", "hrv"))] = None
            self.service.put("sleep", record, max(since, datetime.fromisoformat(record["bedtime_end"])))
        if rng.random() < 0.12:
            start = (self.at(day, 13) + timedelta(minutes=rng.randrange(180))).astimezone(zone)
            kind = rng.choice(("sleep", "sleep", "rest"))
            nap = self.period(day, start, rng.randrange(20, 100), kind, f"nap-{day}", period=1)
            self.service.put("sleep", nap, datetime.fromisoformat(nap["bedtime_end"]) + timedelta(minutes=20))

    def _daily(self, day):
        rng, since = self.rng, self.at(day, 7.9)
        score = lambda: rng.randint(40, 99)
        stamp = _iso(datetime.combine(day, time(), self.zone(day)))
        put = self.service.put
        some = lambda value: None if rng.random() < 0.04 else value
        put("daily_sleep", {"id": f"ds-{day}", "day": str(day), "score": some(score()), "timestamp": stamp,
                            "contributors": {name: some(score()) for name in (
                                "deep_sleep", "efficiency", "latency", "rem_sleep", "restfulness", "timing", "total_sleep")}},
            since)
        put("daily_readiness", {"id": f"dr-{day}", "day": str(day), "score": some(score()), "timestamp": stamp,
                                "temperature_deviation": 2.4 if day in self.unwell else rng.randint(-40, 40) / 100,
                                "temperature_trend_deviation": some(rng.randint(-40, 40) / 100),
                                "contributors": {name: some(score()) for name in _READY}}, since)

        def activity(part):
            return {"id": f"da-{day}", "day": str(day), "score": score(), "timestamp": stamp,
                    "steps": rng.randrange(200, 1500) if part else rng.randrange(1500, 19000),
                    "active_calories": rng.randrange(20, 900), "average_met_minutes": rng.randint(10, 30) / 10,
                    "contributors": {name: score() for name in ("meet_daily_targets", "move_every_hour", "recovery_time",
                                                                "stay_active", "training_frequency", "training_volume")},
                    **{name: 60 * rng.randrange(0, 300) if name.endswith("_time") else rng.randrange(0, 3000)
                       for name in sorted(_ACTIVITY - {"average_met_minutes"})}}
        put("daily_activity", activity(True), since)
        put("daily_activity", activity(False), self.at(day, 24))
        put("daily_stress", {"id": f"st-{day}", "day": str(day), "stress_high": 900 * rng.randrange(0, 20),
                             "recovery_high": 900 * rng.randrange(0, 20), "day_summary": "normal"}, since)
        put("daily_spo2", {"id": f"ox-{day}", "day": str(day), "spo2_percentage": some({"average": rng.randint(9300, 9900) / 100}),
                           "breathing_disturbance_index": some(rng.randint(0, 25))}, since)
        if rng.random() < 0.8:
            put("daily_resilience", {"id": f"re-{day}", "day": str(day), "level": rng.choice(LEVELS), "contributors": {
                name: rng.randint(0, 1000) / 10 for name in ("sleep_recovery", "daytime_recovery", "stress")}}, since)
        if rng.random() < 0.3:
            put("daily_cardiovascular_age", {"id": f"cv-{day}", "day": str(day), "vascular_age": rng.randint(25, 60),
                                             "pulse_wave_velocity": rng.randint(50, 90) / 10}, since)
            put("vO2_max", {"id": f"vo-{day}", "day": str(day), "timestamp": stamp, "vo2_max": rng.randint(25, 55)}, since)
        if rng.random() < 0.3:
            put("sleep_time", {"id": f"bt-{day}", "day": str(day), "recommendation": "earlier_bedtime", "status": "ready",
                               "optimal_bedtime": {"day_tz": 0, "start_offset": -3600, "end_offset": 0}}, since)

    def event(self, collection, day, ident, hour, minutes):
        start = self.at(day, hour).astimezone(self.zone(day))
        end = (start.astimezone(UTC) + timedelta(minutes=minutes)).astimezone(self.zone(day))
        record = {"id": ident, "day": str(day), "start_datetime": _iso(start), "end_datetime": _iso(end)}
        if collection == "session":
            return {**record, "type": "meditation", "mood": None}
        return {**record, "activity": "walking", "calories": self.rng.randint(30, 700),
                "distance": self.rng.choice((None, self.rng.randint(300, 9000))), "intensity": "moderate", "source": "confirmed"}

    def _events(self, day):
        rng, put = self.rng, self.service.put
        for collection, chance in (("workout", 0.45), ("session", 0.25)):
            for number in range((rng.random() < chance) + (rng.random() < chance / 3)):
                minutes = rng.randint(8, 95)
                hour = 1 + 5 * rng.random() + 8 * number
                put(collection, self.event(collection, day, f"{collection}-{day}-{number}", hour, minutes),
                    self.at(day, hour) + timedelta(minutes=minutes + 5))
        if rng.random() < 0.3:
            put("enhanced_tag", {"id": f"et-{day}", "tag_type_code": rng.choice(("tag_generic_coffee", "tag_generic_tea", "custom")),
                                 "custom_name": None, "start_time": _iso(self.at(day, 6).astimezone(self.zone(day))),
                                 "end_time": None, "start_day": str(day), "end_day": None, "comment": None}, self.at(day, 6))
        if rng.random() < 0.06:
            put("tag", {"id": f"tg-{day}", "day": str(day), "text": "invented note",
                        "timestamp": _iso(self.at(day, 6).astimezone(self.zone(day))), "tags": ["tag_generic_tea"]}, self.at(day, 6))

    def _readings(self, day):
        rng = self.rng
        for collection, count in (("heartrate", 4), ("ring_battery_level", 1)):
            for _ in range(count):
                instant = self.at(day, 0).replace(microsecond=0) + timedelta(seconds=rng.randrange(86400))
                while any(instant == at for _, at, _ in self.service.readings[collection][-9:]):
                    instant += timedelta(seconds=1)  # one ring gives one reading per instant
                stamp = _iso(instant).replace("+00:00", "Z") if self.zulu else _iso(instant)
                record = {"timestamp": stamp, READINGS[collection]: rng.randint(45, 99)}
                record.update({"source": "awake"} if collection == "heartrate" else {"charging": False, "in_charger": False})
                self.service.readings[collection].append((instant + timedelta(hours=1), instant, record))

    # ------------------------------------------------ changing the past

    def known(self, collection, *, lag):
        """A record a sync has already read, and a moment before a later sync when it changes. ``lag`` bounds, in days,
        how old the record is by then: 2 or less is inside the core sync's look-back."""
        rng, choices = self.rng, []
        for before in self.sync_days[:-1]:
            moment = self.sync_at(before) + timedelta(hours=6)
            low = self.machine_day(before) - lag[1] * DAY
            high = self.machine_day(before) - lag[0] * DAY
            for ident, record in self.service.holds(collection, self.sync_at(before)).items():
                if max(low, self.start) <= _start_day(record) <= high:
                    choices.append((ident, record, moment))
        return rng.choice(choices) if choices else None


FRESH, OLD, ANY = (0, 2), (3, 12), (0, 12)
FAULT = {}


def fault(name):
    def register(work):
        FAULT[name] = work
        return work
    return register


def _change(person, collection, name, lag, edit):
    found = person.known(collection, lag=lag)
    if found is None:
        return False
    ident, record, moment = found
    person.touch(collection, _start_day(record), name)
    replacement = edit(dict(record))
    if replacement is None or replacement["id"] != ident:
        person.service.drop(collection, ident, moment)
    if replacement is not None:
        person.touch(collection, _start_day(replacement), name)
        person.service.put(collection, replacement, moment)
        if collection == "sleep":  # an afternoon part of a period belongs to the next morning's hours
            person.touch(collection, _start_day(replacement) + DAY, name)
    if collection == "sleep":
        person.touch(collection, _start_day(record) + DAY, name)
    return True


@fault("late-upload")
def late_upload(person):
    """The phone and the ring were apart for three to six days. Caduceus synced meanwhile; the days arrive afterwards."""
    span = person.rng.randint(3, 6)
    middle = person.sync_days[1:-1]
    if not middle:
        return False
    back = person.rng.choice(middle)
    moment = person.sync_at(back) + timedelta(hours=1)
    lost = {back - index * DAY for index in range(span)}
    for collection, items in person.service.versions.items():
        for ident, history in items.items():
            day = _start_day(history[0][1])
            if day in lost:
                items[ident] = [(max(since, moment), record) for since, record in history]
                person.touch(collection, day, "late-upload")
                person.touch(collection, day + DAY, "late-upload")
    for collection, history in person.service.readings.items():
        for index, (since, at, record) in enumerate(history):
            if at >= person.at(min(lost), 0) and since < moment:
                history[index] = moment, at, record
                person.touch(collection, at.date(), "late-upload")
    return True


@fault("late-revision")
def late_revision(person):
    """Oura (or the person, in the app) corrects a day after the core sync stopped looking at it."""
    collection = person.rng.choice(("daily_sleep", "daily_readiness", "daily_activity", "sleep", "daily_spo2"))
    return _change(person, collection, "late-revision", OLD, lambda record: _rescore(person, collection, record))


def _rescore(person, collection, record):
    rng = person.rng
    if collection == "sleep":
        start = datetime.fromisoformat(record["bedtime_start"])
        return person.period(_start_day(record), start + timedelta(minutes=rng.randint(5, 40)), rng.randrange(200, 290),
                             record["type"], record["id"])
    if collection == "daily_spo2":
        return {**record, "spo2_percentage": {"average": 91.5}}
    return {**record, "score": rng.choice((None, rng.randint(1, 39))), **({"steps": 123} if collection == "daily_activity" else {})}


@fault("fresh-revision")
def fresh_revision(person):
    collection = person.rng.choice(("daily_sleep", "daily_readiness", "daily_activity", "sleep", "daily_spo2"))
    return _change(person, collection, "fresh-revision", FRESH, lambda record: _rescore(person, collection, record))


@fault("score-replaced")
def score_replaced(person):
    collection = person.rng.choice(("daily_sleep", "daily_readiness", "daily_activity"))
    return _change(person, collection, "score-replaced", FRESH,
                   lambda record: {**_rescore(person, collection, record), "id": record["id"] + "-again"})


@fault("night-replaced")
def night_replaced(person):
    """The night is scored again and comes back under a new id, shorter or longer than before."""
    def edit(record):
        start = datetime.fromisoformat(record["bedtime_start"])
        minutes = person.rng.choice((person.rng.randrange(200, 290), person.rng.randrange(395, 500)))
        return person.period(_start_day(record), start, minutes, record["type"], record["id"] + "-again")
    return _change(person, "sleep", "night-replaced", FRESH, edit)


@fault("night-deleted")
def night_deleted(person):
    """Oura documents ``deleted`` as a sleep type: the record comes back under its id, marked deleted."""
    return _change(person, "sleep", "night-deleted", FRESH, lambda record: {**record, "type": "deleted"})


@fault("night-gone")
def night_gone(person):
    return _change(person, "sleep", "night-gone", FRESH, lambda record: None)


@fault("workout-deleted")
def workout_deleted(person):
    return _change(person, "workout", "workout-deleted", ANY, lambda record: None)


@fault("session-deleted")
def session_deleted(person):
    return _change(person, "session", "session-deleted", ANY, lambda record: None)


@fault("tag-deleted")
def tag_deleted(person):
    return _change(person, "enhanced_tag", "tag-deleted", ANY, lambda record: None)


def _moved(person, collection):
    def edit(record):
        shift = person.rng.choice((-1, 1)) * DAY
        both = {key: _iso(datetime.fromisoformat(record[key]) + shift) for key in ("start_datetime", "end_datetime")}
        return {**record, **both, "day": str(_start_day(record) + shift)}
    return edit


@fault("workout-moved")
def workout_moved(person):
    return _change(person, "workout", "workout-moved", (1, 9), _moved(person, "workout"))


@fault("workout-replaced")
def workout_replaced(person):
    """An edited workout that Oura returns under a new id."""
    return _change(person, "workout", "workout-replaced", ANY,
                   lambda record: person.event("workout", _start_day(record), record["id"] + "-again", 5, 33))


@fault("session-edited")
def session_edited(person):
    return _change(person, "session", "session-edited", (0, 5),
                   lambda record: person.event("session", _start_day(record), record["id"], 5, 41))


@fault("no-personal-scope")
def no_personal_scope(person):
    """The person left "personal info" unticked on Oura's page, then edits a session."""
    if not _change(person, "session", "no-personal-scope", (0, 5),
                   lambda record: person.event("session", _start_day(record), record["id"], 5, 41)):
        return False
    for scopes in person.scopes.values():
        scopes.remove("personal")
    return True


@fault("scope-approved-later")
def scope_approved_later(person):
    scope, collections = person.rng.choice((("stress", ("daily_stress", "daily_resilience")), ("spo2", ("daily_spo2",)),
                                            ("heart_health", ("daily_cardiovascular_age", "vO2_max")), ("workout", ("workout",)),
                                            ("session", ("session",)), ("heartrate", ("heartrate",))))
    if len(person.sync_days) < 3:
        return False
    for day in person.sync_days[:person.rng.randrange(1, len(person.sync_days) - 1)]:
        person.scopes[day].remove(scope)
    for collection in collections:
        for day in person.span:
            person.touch(collection, day, "scope-approved-later")
    return True


@fault("rest-mode-end-unseen")
def rest_mode(person):
    """Rest mode starts, a sync sees it, and it ends some days later under the same id."""
    choices = person.sync_days[:-1]
    begun = person.rng.choice(choices)
    ended = begun + person.rng.randint(1, 14) * DAY
    record = {"id": "rest-1", "start_day": str(begun), "start_time": None, "end_day": None, "end_time": None, "episodes": []}
    person.service.put("rest_mode_period", record, person.at(begun, 1))
    if ended < person.last:
        person.service.put("rest_mode_period", {**record, "end_day": str(ended)}, person.at(ended, 23))
        for day in person.span:
            person.touch("rest_mode_period", day, "rest-mode-end-unseen")
    return True


@fault("oversized")
def oversized(person):
    collection = person.rng.choice(("sleep", "sleep", "workout", "daily_activity"))
    return _change(person, collection, "oversized", FRESH, lambda record: {**record, "movement_30_sec": "1" * 300_000})


@fault("text-only-tag")
def text_only_tag(person):
    day = person.rng.choice(person.sync_days)
    person.service.put("tag", {"id": "tg-words", "day": str(day), "text": "invented words", "tags": [],
                               "timestamp": _iso(person.at(day, 5).astimezone(person.zone(day)))}, person.at(day, 6))
    person.touch("tag", day, "text-only-tag")
    return True


@fault("sync-trouble")
def sync_trouble(person):
    """One sync meets errors, a cut-off reply, a lapsed membership, a dead process or a cancel."""
    rng = person.rng
    day = rng.choice(person.sync_days)
    collection = rng.choice((*CORE, *CORE, "session", "heartrate", "personal_info"))
    kind = rng.choice((500, 500, 503, 429, 401, 403, "cut", "cut", "kill", "cancel", "blip"))
    if kind == "kill" and collection not in CORE:
        kind = 500
    if kind == "cancel":
        person.mode[day] = "cancel"
        collection = rng.choice(CORE)
    elif kind == "blip":
        person.trouble[day][collection] = [rng.choice((500, 429)), 2]
    elif kind == "cut":
        person.trouble[day][collection] = ["cut", rng.choice(("json", "wire"))]
    else:
        person.trouble[day][collection] = [kind, None]
    label = "sync-failed" if collection in CORE else "extension-failed"
    if collection == "personal_info":
        label = "unverified-first-pass"
    if day != (person.sync_days[0] if collection == "personal_info" else person.last):
        return True  # a later sync has to put this right, so it explains no wrong answer
    names = (*CORE, *EXTRA, *READINGS) if collection in CORE or collection == "personal_info" else (collection,)
    for name in names:
        for label_day in person.span:
            person.touch(name, label_day, label)
    return True


@fault("other-account")
def other_account(person):
    """The last sync runs after someone else's Oura account was connected. The docs say it stores nothing."""
    if len(person.sync_days) < 2:
        return False
    person.mode[person.last] = "other-account"
    for collection in CORE:
        # The stranger's 30 days can begin before this person's own.
        for day in {*person.span, *(person.last - n * DAY for n in range(-1, 32))}:
            person.touch(collection, day, "other-account")
    return True


FAULTS = list(FAULT)


# ---------------------------------------------------------------- running Caduceus

@contextmanager
def wired(service_of, files):
    """Point both Oura clients at the fake service, and keep the Keychain, the network, the disk and sleeps out."""
    import caduceus.ops  # noqa: F401  (its modules must subclass and import the real names first)
    from caduceus.health import oura, oura_auth

    real_client, real_fsync, databases = oura.OuraClient, os.fsync, _Databases()
    saved = oura_auth.open_request, oura_auth._credentials
    opener = lambda request, *, timeout=None: service_of()(request, timeout=timeout)

    def client(provider, **options):
        return real_client(provider, **{"opener": opener, "sleep": lambda _seconds: None, **options})

    # ExtensionClient subclasses the real class, so only the name used by the core sync changes.
    oura.OuraClient, oura_auth.open_request = client, opener
    oura_auth._credentials = lambda _ctx, _runner: {"client_id": "invented-id", "client_secret": "invented-secret"}
    if not files:
        sqlite3.connect, os.fsync = databases, lambda _handle: None
    hook, threading.excepthook = threading.excepthook, lambda _args: None
    try:
        yield opener
    finally:
        oura.OuraClient, sqlite3.connect, os.fsync = real_client, databases.connect, real_fsync
        databases.close()
        oura_auth.open_request, oura_auth._credentials = saved
        threading.excepthook = hook


def set_clock(home, now, today):
    """``date.today()`` follows the computer's zone; ``datetime.now()`` is the exact instant and moves on a little at
    every look, as a real clock does (a frozen one would tie every ``fetched_at`` of a sync)."""
    home.freeze(today)
    ticks = [0]
    for module, name, _real in home._undo:
        if name == "datetime":
            class Moment(getattr(module, name)):
                @classmethod
                def now(cls, tz=None):
                    ticks[0] += 1
                    moment = now + ticks[0] * timedelta(microseconds=1)
                    return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)
            setattr(module, name, Moment)


class Run:
    """One person's syncs, then the questions."""

    def __init__(self, person, home, state):
        self.person, self.home, self.state = person, home, state
        self.known, self.found, self.reply = Delivered(), {}, {}
        self.shown, self.ever = [], Delivered()  # what Oura showed at each sync; every record it ever sent, nothing removed
        self.first, self.fitting = Delivered(), Delivered()  # the first version of each record; the replies without oversized records and tomorrow's

    def sync(self, day, *, reverse=False):
        from caduceus.core import jobs
        from caduceus.health import oura_auth

        person, mode = self.person, self.person.mode.get(day)
        service = person.service
        self.now, self.today = person.sync_at(day), person.machine_day(day)
        set_clock(self.home, self.now, self.today)
        if mode == "other-account":
            service = self._stranger(day)
        self.state["service"] = service
        service.now, service.delivered, service.reverse = self.now, [], reverse
        service.trouble = {name: list(item) for name, item in person.trouble.get(day, {}).items()}
        service.token, service.scopes = 1, set(person.scopes[day])
        oura_auth.save_token({"access_token": "at-1", "refresh_token": "rt", "expires_at": 4_000_000_000,
                              "scope": " ".join(person.scopes[day])})
        if mode == "cancel":
            self.reply = self._cancelled(service)
        else:
            self.reply = self.home.capture(op="sync", source="oura")
        jobs.join("oura-sync")
        jobs.join("oura-ext")
        if str(self.reply.get("error", "")).startswith("internal error"):
            self.report("CRASH", "sync-crashed", self.reply["error"])
        # With the "personal info" permission Caduceus recognises another account: none of its numbers may ever appear.
        stranger = mode == "other-account" and "personal" in person.scopes[day]
        for name, _first, _last, records in () if stranger else service.delivered:
            if name in READINGS:
                self.ever.take([(name, _first, _last, records)])
            else:
                self.ever.documents[name].update({record["id"]: record for record in records if record.get("id")})
                for record in records:
                    self.first.documents[name].setdefault(record.get("id"), record)
        if not stranger:
            self.shown.append(oura_now(service))
        if mode == "other-account":
            self.state["service"] = person.service
            person.service.now = self.now
            return
        self.known.take(service.delivered)
        self.fitting.take([(name, first, last, [r for r in records if name in READINGS or len(json.dumps(r)) < 250_000 and not (
            name in CORE and _start_day(r) > self.today)]) for name, first, last, records in service.delivered])
        self.shown += [self.known.content(), self.fitting.content()]
        for name, first, _last, _records in service.delivered:
            if name in CORE:
                first += (name == "sleep") * DAY  # asked a day early for a period that starts after noon
                person.asked[name] = min(first, person.asked.get(name, first))
        rests = service.holds("rest_mode_period").values()
        if self.reply.get("status") == "succeeded" and day not in person.trouble and "daily" in person.scopes[day] and (
                rests and all(record["end_day"] for record in rests)):
            for tags in person.touched.values():  # read again for 62 days, so this sync has seen the end
                tags.discard("rest-mode-end-unseen")
        self._behind()

    def _behind(self):
        """Records for a day that has not started yet on the computer's calendar are dropped by the sync."""
        for tags in self.person.touched.values():  # a later sync reads those days again
            tags.discard("machine-day-behind")
        for collection in CORE + EXTRA:
            # ``sleep_hours`` names a day of its own, so a later day can come from yesterday afternoon's record.
            if collection == "sleep" or any(_start_day(record) > self.today
                                            for record in self.person.service.holds(collection).values()):
                for ahead in (1, 2):
                    self.person.touch(collection, self.today + ahead * DAY, "machine-day-behind")

    def _stranger(self, day):
        other = Person(self.person.seed + 10_000_019, faults=[])
        moved, shift = Service("person-b", end_inclusive=True, page_size=None), self.person.last - other.last
        for collection in CORE:
            for ident, record in other.service.holds(collection, other.at(other.last, 30)).items():
                new_day = str(_start_day(record) + shift)
                moved.put(collection, {**record, "id": "b-" + ident, "day": new_day}, self.now - DAY)
        return moved

    def _cancelled(self, service):
        """Erase cancels a running sync; no public op does it alone, so this one case calls the sync itself."""
        from contextlib import closing

        from caduceus.core.db import open_samples, open_vault
        from caduceus.health import oura

        stop, after = threading.Event(), self.person.rng.randrange(1, 9)

        def opener(request, *, timeout=None):
            if service.requests - before >= after:
                stop.set()
            return service(request, timeout=timeout)

        before = service.requests
        with closing(open_vault()) as vault, closing(open_samples()) as samples:
            client = oura.OuraClient(lambda **_options: "at-1", opener=opener)
            result = oura.sync_oura(client, samples, vault, backfill_days=self.person.backfill, today=self.today,
                                    cancel=stop, scopes=self.person.scopes[self.person.last])
        return result.as_dict()

    # ------------------------------------------------ reporting

    def report(self, kind, rule, detail):
        realism = REALISM.get(rule, "plausible")
        key = kind, rule
        if key not in self.found:
            self.found[key] = Violation("oura", self.person.seed, kind, rule, detail[:700], sorted(self.person.faults), realism)

    def cause(self, collections, days):
        names = set()
        for (collection, day), tags in self.person.touched.items():
            if collection in collections and day in days:
                names |= tags
        names -= {"fresh-revision", "session-edited"}  # a sync that reads the day again has to get these right
        if "not-read-again" in names:
            names.discard("no-personal-scope")
        if len(names) > 1:  # a replaced score is normally read right, so any other cause explains more
            names.discard("score-replaced")
        return sorted(names, key=lambda name: (_LAST.index(name) if name in _LAST else -1, name))

    def said(self, collections, rule):
        """Whether the last sync's own reply mentioned the problem."""
        reply = self.reply
        if reply.get("status") != "succeeded":
            return True
        if any(name in warning for name in collections for warning in reply.get("warnings", ())):
            return True
        return rule == "oversized" and reply["counts"]["documents_skipped"] > 0

    def wrong(self, collections, days, detail, *, missing=False, label="answer"):
        days = set(days)
        if collections & set(READINGS):  # a reading's day ends where the next night's offset puts midnight
            days |= {day + DAY for day in days}
        names = self.cause(collections, days)
        rule = names[0] if names else "unexplained-" + label
        if len(names) > 1:
            detail += f" (also touched by {', '.join(names[1:])})"
        kind = "SYNC_ONLY" if self.said(collections, rule) else "SILENT_MISSING" if missing else "SILENT_WRONG"
        self.report(kind, rule, detail)

    # ------------------------------------------------ the questions

    def ask(self, **args):
        reply = self.home.trend(**args)
        if str(reply.get("error", "")).startswith("internal error"):
            self.report("CRASH", "answer-crashed", json.dumps([args, reply["error"]]))
        return reply

    def judge(self):
        rng = self.person.rng
        # The other account's sync should have stored nothing, so the truth is what was known before it.
        other = self.person.mode.get(self.person.last) == "other-account"
        self.truth = self.known.content() if other else oura_now(self.person.service)
        if not other:
            self._stale()
        self.metrics()
        touched = {collection for (collection, _), tags in self.person.touched.items() if tags - {"machine-day-behind"}}
        names = sorted(DOC_METRICS)
        chosen = rng.sample(names, 5) + ["sleep_hours", "heart_rate_oura"]
        near = [name for name in names if DOC_METRICS[name][0] in touched]
        chosen += rng.sample(near, min(4, len(near)))
        for metric in dict.fromkeys(chosen):
            self.series(metric)
        self.buckets(rng.choice(names), rng.choice(("week", "month")))
        self.compare(rng.choice(near or names))
        self.scores()
        self.tags(rng.choice(names))
        self.records(rng.choice(sorted(touched & {*CORE, *EXTRA}) or CORE + EXTRA))
        for check in rng.sample((self.timing, self.recovery, self.strain, self.breathing, self.checkin), 3):
            check()

    def _stale(self):
        """Days on which even a careful reader of the replies would be behind Oura, because nothing asked again."""
        known = self.known.content()
        for collection in (*CORE, *EXTRA):
            mine, theirs = known.documents[collection], self.truth.documents[collection]
            for ident in {*mine, *theirs}:
                if mine.get(ident) != theirs.get(ident):
                    for record in filter(None, (mine.get(ident), theirs.get(ident))):
                        self.person.touch(collection, _start_day(record), "not-read-again")
        for collection in READINGS:
            read = {instant for instant, _ in known.readings[collection]}
            for instant, _record in self.truth.readings[collection]:
                if instant not in read:
                    self.person.touch(collection, local_day(self.truth, instant), "not-read-again")

    def strict(self, metric):
        """Expected days, and optional ones: before the back-fill start, or tomorrow (this afternoon's nap counts there)."""
        found, start = values(self.truth, metric), self.person.start_of(DOC_METRICS[metric][0])
        tomorrow = self.now.astimezone(self.person.zone(self.person.last)).date() + DAY
        sure = {day: value for day, value in found.items() if start <= day < tomorrow}
        return sure, {day: value for day, value in found.items() if day not in sure}

    def metrics(self):
        reply = self.ask(op="metrics")
        listed = {row["metric"]: row for row in reply.get("metrics", ())}
        for metric in DOC_METRICS:
            wanted, optional = self.strict(metric)
            row = listed.get(metric)
            days = row["coverage"]["days_with_data"] if row else 0
            if not len(wanted) <= days <= len(wanted) + len(optional):
                self.series(metric)
            if row and row["unit"] != DOC_METRICS[metric][1]:
                self.report("MISLABELLED", "unit", f"{metric}: {row['unit']}, documented {DOC_METRICS[metric][1]}")

    def once_right(self, metric, day, value):
        """Whether Oura itself once gave this number for the day: only then can an old or a deleted record explain it."""
        person, contents = self.person, [*self.shown, self.ever.content()]
        if any("personal" not in person.scopes[item] for item in person.sync_days):  # without it a later edit isn't taken
            contents.append(self.first.content())
        return any(close(value, seen) for content in contents if (seen := values(content, metric).get(day)) is not None)

    def sources(self, metric):
        """The collections a metric is worked out from. Heart-rate days also depend on each night's offset."""
        collection = DOC_METRICS[metric][0]
        return {collection, "sleep"} if collection in READINGS else {collection}

    def series(self, metric):
        reply = self.ask(op="series", metric=metric, bucket="day")
        wanted, optional = self.strict(metric)
        got = {date.fromisoformat(point["day"]): point for point in reply.get("points", ())}
        gaps = [(date.fromisoformat(gap["start"]), date.fromisoformat(gap["end"]))
                for gap in reply.get("coverage", {}).get("gaps", ())]
        collections, collection = self.sources(metric), DOC_METRICS[metric][0]
        for day in sorted({*wanted, *optional, *got}):
            truth, answer = {**wanted, **optional}.get(day), got.get(day)
            if answer is None:
                if day in wanted and not any(low <= day <= high for low, high in gaps):
                    self.wrong(collections, [day], f"{metric} {day}: missing, Oura shows {truth:g}", missing=True, label=metric)
            elif (truth is None or not close(answer["value"], truth)) and not self.once_right(metric, day, answer["value"]) and not (
                    day in optional and collection in READINGS):
                self.report("SILENT_WRONG", "unexplained-value-" + metric,
                            f"{metric} {day}: {answer['value']:g}, never shown by Oura, which has {truth}; "
                            f"near: {self.cause(collections, {day})}")
            elif truth is None:
                self.wrong(collections, [day], f"{metric} {day}: {answer['value']:g}, Oura has nothing", label=metric)
            elif not close(answer["value"], truth):
                if day in optional and collection in READINGS:
                    points = reading_days(self.truth, collection)[day]
                    if not min(points) - .01 <= answer["value"] <= max(points) + .01 and not self.once_right(metric, day, answer["value"]):
                        self.report("SILENT_WRONG", "unexplained-value-" + metric,
                                    f"{metric} {day}: {answer['value']:g}, readings {min(points)}-{max(points)}")
                    self.report("SILENT_WRONG", "first-day-partial",
                                f"{metric} {day}: {answer['value']:g} from part of the day, whole day {truth:g}")
                else:
                    self.wrong(collections, [day], f"{metric} {day}: {answer['value']:g}, Oura shows {truth:g}", label=metric)
            elif metric == "heart_rate_oura":
                points = reading_days(self.truth, collection)[day]
                if (answer["min"], answer["max"]) != (min(points), max(points)):
                    self.wrong(collections, [day], f"{metric} {day}: range {answer['min']}-{answer['max']}", label="range")
        if got:
            if reply["unit"] != DOC_METRICS[metric][1]:
                self.report("MISLABELLED", "unit", f"{metric}: {reply['unit']}, documented {DOC_METRICS[metric][1]}")
            cover = reply["coverage"]
            if ([cover["first_day"], cover["last_day"], cover["days_with_data"]] != [str(min(got)), str(max(got)), len(got)]
                    or reply["data_range"] != {"first_day": str(min(got)), "last_day": str(max(got))}):
                self.report("MISLABELLED", "coverage", json.dumps([metric, cover, reply["data_range"]]))
        return got

    def buckets(self, metric, bucket):
        """Weeks and months are means of the days that have a value. Compared with the day answer, which has its own check."""
        days = {date.fromisoformat(point["day"]): point["value"]
                for point in self.ask(op="series", metric=metric, bucket="day").get("points", ())}
        groups = defaultdict(list)
        for day, value in days.items():
            groups[str(day - day.weekday() * DAY if bucket == "week" else day.replace(day=1))].append(value)
        got = {point["day"]: (point["value"], point["n_days"])
               for point in self.ask(op="series", metric=metric, bucket=bucket).get("points", ())}
        if set(got) != set(groups) or any(got[key][1] != len(items) or not close(got[key][0], mean(items))
                                          for key, items in groups.items()):
            self.report("SILENT_WRONG", "unexplained-bucket", json.dumps([metric, bucket, got])[:500])

    def compare(self, metric):
        pivot = self.person.last - self.person.rng.randrange(3, 10) * DAY
        reply = self.ask(op="compare", metric=metric, pivot=str(pivot), before_days=9, after_days=9)
        found = self.strict(metric)[0]
        if metric == "sleep_hours" and self.today > self.person.last:
            return
        for name, low, high in (("before", pivot - 9 * DAY, pivot - DAY), ("after", pivot, pivot + 8 * DAY)):
            wanted = {day: value for day, value in found.items() if low <= day <= high}
            if low < self.person.start_of(DOC_METRICS[metric][0]):
                continue
            side = reply.get(name, {})
            if side.get("n_days") != len(wanted) or (wanted and not close(side["mean"], mean(wanted.values()))):
                self.wrong(self.sources(metric), [low + index * DAY for index in range(9)],
                           f"compare {metric} {name} {low}..{high}: mean {side.get('mean')} of {side.get('n_days')} days, "
                           f"Oura gives {mean(wanted.values()) if wanted else None} of {len(wanted)}", label="compare")

    def scores(self):
        low = max(self.person.start, self.today - 30 * DAY)
        rows = {date.fromisoformat(row["day"]): row
                for row in self.ask(op="scores", **{"from": str(low), "to": str(self.today)}).get("days", ())}
        fields = {"daily_readiness": "score", "daily_sleep": "score", "daily_activity": "score",
                  "daily_resilience": "level", "daily_stress": "day_summary"}
        for collection, field in fields.items():
            wanted = _daily(self.truth, collection)
            for day in (low + index * DAY for index in range((self.today - low).days + 1)):
                if day < self.person.start_of(collection):
                    continue
                record, got = wanted.get(day), rows.get(day, {}).get(collection)
                if (record is None) != (got is None) or record and (
                        got[field] != record[field] or got["contributors"] != record.get("contributors")):
                    self.wrong({collection}, [day], f"scores {collection} {day}: {json.dumps(got)}, Oura shows "
                               f"{record and record[field]}", missing=got is None, label="scores")
        resting = set()
        for record in self.truth.documents["rest_mode_period"].values():
            end = date.fromisoformat(record["end_day"]) if record["end_day"] else self.today
            resting |= {day for day in rows if _start_day(record) <= day <= end}
        for day, row in rows.items():
            if (day in resting) != bool(row.get("rest_mode")):
                self.wrong({"rest_mode_period"}, [day], f"scores rest_mode {day}: {row.get('rest_mode')}", label="rest-mode")
        for day, record in _daily(self.truth, "sleep_time").items():
            if low <= day <= self.today and rows.get(day, {}).get("sleep_time", {}).get("optimal_bedtime") != record["optimal_bedtime"]:
                self.wrong({"sleep_time"}, [day], f"scores sleep_time {day}", missing=True, label="sleep-time")

    def tags(self, metric):
        low = max(self.person.start, self.today - 40 * DAY)
        reply = self.ask(op="tags", metric=metric, **{"from": str(low), "to": str(self.today)})
        got = sorted((event["collection"], event["start_day"], event["end_day"]) for event in reply.get("tags", ()))
        wanted = []
        for collection in ("enhanced_tag", "tag"):
            for record in self.truth.documents[collection].values():
                day = _start_day(record)
                if low <= day <= self.today:
                    wanted.append((collection, str(day), record.get("end_day") or str(day)))
        for item in {*wanted, *got}:
            if wanted.count(item) != got.count(item):
                self.wrong({item[0]}, [date.fromisoformat(item[1])], f"tags {item}: listed {got.count(item)}, "
                           f"Oura has {wanted.count(item)}", missing=got.count(item) < wanted.count(item), label="tags")
        days = {date.fromisoformat(item[1]) for item in got}
        found = {date.fromisoformat(point["day"]): point["value"]
                 for point in self.ask(op="series", metric=metric, bucket="day", start=str(low), end=str(self.today)).get("points", ())}
        sides = [[value for day, value in found.items() if (day in days) is side] for side in (True, False)]
        for name, side in zip(("tagged", "untagged"), sides):
            answer = reply["comparison"][name]
            if answer["n"] != len(side) or (side and not close(answer["mean"], mean(side))):
                self.report("SILENT_WRONG", "unexplained-tag-comparison", json.dumps([metric, name, answer, len(side)]))

    def records(self, collection):
        got, offset = [], 0
        while offset is not None and len(got) < 500:
            page = self.ask(op="oura", collection=collection, limit=50, offset=offset, **{"from": str(self.person.start_of(collection))})
            got += page.get("records", ())
            offset = page.get("next_offset")
        got = {record["id"]: record for record in got if not record.get("conflict_version")}
        wanted = {ident: record for ident, record in self.truth.documents[collection].items()
                  if _start_day(record) >= self.person.start_of(collection) or collection == "rest_mode_period"}
        for ident in sorted({*got, *wanted}):
            mine, theirs = got.get(ident), wanted.get(ident)
            keep = ("day", "score", "steps", "start_datetime", "end_datetime", "end_day", "total_sleep_duration", "type")
            if mine is not None and theirs is None and self.cause({collection}, {_start_day(mine)}):
                self.report("SILENT_WRONG", "gone-record-still-listed", f"op=oura {collection} {ident}: Oura no longer has it")
            elif mine is None or theirs is None or any(mine.get(key) != theirs.get(key) for key in keep):
                self.wrong({collection}, [_start_day(record) for record in (mine, theirs) if record],
                           f"op=oura {collection} {ident}: " + ("not stored" if mine is None else "Oura no longer has it"
                                                               if theirs is None else "an older version"),
                           missing=mine is None, label="records")

    # ------------------------------------------------ signals

    def nights_wrong(self, detail, label, *, collections=("sleep",)):
        ahead = any(_start_day(r) > self.today for name in collections for r in self.person.service.holds(name).values())
        self.wrong(set(collections), [d for d in self.person.span if ahead or d <= self.today], detail, label=label)

    def since_start(self, spare_nights=0):
        """Oura's records from the back-fill start on, which is all a signal can know."""
        kept = {}
        for name, records in self.truth.documents.items():
            low = self.person.start_of(name) - (spare_nights if name == "sleep" else 0) * DAY
            kept[name] = {ident: record for ident, record in records.items() if _start_day(record) >= low}
        return Content(kept, self.truth.readings)

    def _asked(self, check, want):
        """The night before the back-fill start may or may not be stored; accept either, consistently."""
        problems = [check(want(self.since_start(spare))) for spare in (0, 1)]
        return None if not all(problems) else problems[0]

    def timing(self):
        days = self.person.rng.choice((14, 28, 60))
        reply = self.ask(op="sleep_timing", days=days, free_days=["Saturday", "Sunday"])

        def check(want):
            if reply.get("night_count") != want["count"]:
                return f"sleep_timing counts {reply.get('night_count')} nights, Oura has {want['count']}"
            sd = reply["circular_sd_minutes"]
            if want["sd"] and not all(close(sd[name], value, rel=1e-4, abs_=0.01)
                                      for name, value in zip(("onset", "offset", "midpoint"), want["sd"])):
                return f"sleep_timing variability {json.dumps(sd)}, expected {want['sd']}"
            free = reply["free_day_difference"].get("signed_minutes")
            if (free is None) != (want["free"] is None) or free is not None and not close(free, want["free"], abs_=0.01):
                return f"free-day difference {free}, expected {want['free']}"
            return None
        problem = self._asked(check, lambda content: want_timing(content, self.now, days, ("Saturday", "Sunday")))
        if problem:
            self.nights_wrong(problem, "sleep-timing")

    def _rows_differ(self, rows, wanted):
        rows = [row for row in rows if row["source"] == "oura"]
        if sorted(row["signal"] for row in rows) != sorted(wanted):
            return f"signals {[row['signal'] for row in rows]}, expected {[*wanted]}"
        for row in rows:
            want = wanted[row["signal"]]
            for key in ("value", "baseline_median", "z"):
                if (row[key] is None) != (want[key] is None) or row[key] is not None and not close(
                        row[key], want[key], rel=1e-6, abs_=1e-6):
                    return f"{row['signal']} {key} {row[key]}, expected {want[key]}"
            if row["have"] != want["have"] or row.get("baseline") != want.get("baseline") or row.get("status") != want.get("status"):
                return f"{row['signal']} baseline {row['have']} {row.get('baseline')}, expected {want['have']} {want.get('baseline')}"
        return None

    def recovery(self):
        days = self.person.rng.choice((7, 28))
        reply = self.ask(op="recovery", days=days)
        got = {(row["day"], item["signal"]): item for row in reply.get("days", ()) for item in row["contributors"]}

        def check(wanted):
            if set(got) != set(wanted):
                return f"recovery days differ: {sorted(set(got) ^ set(wanted))[:3]}"
            for (day, signal), item in got.items():
                if problem := self._rows_differ([item], {signal: wanted[day, signal]}):
                    return f"recovery {day} {problem}"
            return None
        problem = self._asked(check, lambda content: want_recovery(content, self.now, days))
        if problem:
            self.nights_wrong(problem, "recovery")
        today = local_day(self.truth, self.now)
        ready = {day: record for day, record in _daily(self.since_start(), "daily_readiness").items()
                 if today - (days - 1) * DAY <= day <= today}
        wanted = {key: value for key, value in ready[max(ready)]["contributors"].items() if value is not None} if ready else {}
        if reply.get("readiness_contributors") != wanted:
            self.wrong({"daily_readiness"}, [today - index * DAY for index in range(days)],
                       f"readiness contributors {json.dumps(reply.get('readiness_contributors'))}", label="readiness-contributors")

    def _strain_differs(self, reply, want, rows, *, unusual):
        if want is None:
            return None if reply.get("night") is None else "a night where Oura has none"
        if reply.get("night") != want["night"]:
            return f"strain night {reply.get('night')}, expected {want['night']}"
        if reply[unusual] != want["unusual"]:
            return f"unusual {reply[unusual]}, expected {want['unusual']}"
        return self._rows_differ(rows, want["rows"])

    def strain(self):
        reply = self.ask(op="strain")

        def check(want):
            problem = self._strain_differs(reply, want, reply["contributors"], unusual="unusual")
            if problem or want is None:
                return problem
            previous = (reply["previous"] or {}).get("night")
            if previous != want["previous"]:
                return f"previous night {previous}, expected {want['previous']}"
            return self._rows_differ((reply["previous"] or {}).get("contributors", ()), want["before"])
        problem = self._asked(check, lambda content: want_strain(content, self.now))
        if problem:
            self.nights_wrong(problem, "strain", collections=("sleep", "daily_readiness"))

    def checkin(self):
        reply = self.ask(op="checkin")

        def check(want):
            if want is None or self.now - want["ended"] > DAY:
                return None if reply == {"flag": False, "reason": "no fresh night"} else f"checkin {json.dumps(reply)[:200]}"
            return self._strain_differs(reply, want, reply.get("contributors", ()), unusual="flag")
        problem = self._asked(check, lambda content: want_strain(content, self.now))
        if problem:
            self.nights_wrong(problem, "checkin", collections=("sleep", "daily_readiness"))
        elif reply.get("night"):
            day = date.fromisoformat(reply["night"])
            for name in ("stress_high", "recovery_high"):
                want = values(self.truth, name + "_minutes").get(day)
                got = reply["context"].get(name + "_minutes")
                if (got is None) != (want is None) or got is not None and not close(got, want, abs_=0.051):
                    self.wrong({"daily_stress"}, [day], f"checkin {name} {got}, Oura shows {want}",
                               missing=got is None, label="checkin-stress")

    def breathing(self):
        days = self.person.rng.choice((14, 30))
        reply = self.ask(op="breathing_review", days=days)
        text = next(Path(self.home.data, "reports").glob("breathing-review-*.md")).read_text(encoding="utf-8")
        table = {date.fromisoformat(cells[1].strip()): [cell.strip() for cell in cells[2:5]]
                 for line in text.splitlines() if re.match(r"\| \d{4}-", line) and (cells := line.split("|"))}
        slopes = {row["signal"]: row["value"] for row in reply["contributors"]}

        def check(columns):
            nights = sorted({day for column in columns.values() for day in column})
            if sorted(table) != nights or reply["night_count"] != len(nights):
                return f"breathing review lists {len(table)} nights, Oura has {len(nights)}"
            for day in nights:
                for cell, column in zip(table[day], columns.values()):
                    if (cell in ("", "—")) != (day not in column) or day in column and not close(float(cell), column[day], rel=1e-5):
                        return f"breathing review {day}: {cell}, expected {column.get(day)}"
            for signal, column in columns.items():
                if (signal in slopes) != (len(column) >= 7) or signal in slopes and not close(
                        slopes[signal], _per_day(column), rel=1e-6, abs_=1e-9):
                    return f"breathing review slope {signal} {slopes.get(signal)}"
            return None
        problem = self._asked(check, lambda content: want_breathing(content, self.now, days))
        if problem:
            self.nights_wrong(problem, "breathing", collections=("sleep", "daily_spo2"))

    def again(self):
        """The same Oura data read once more, in the other order, must not change an answer."""
        def look():
            return json.dumps([self.ask(op="metrics"), self.ask(op="scores"), self.ask(op="series", metric="night_total_sleep_duration"),
                               self.ask(op="series", metric="hrv_rmssd_sleep")], sort_keys=True)
        before = look()
        self.sync(self.person.last)
        if (same := look()) != before:
            self.report("UNSTABLE", "resync-changes-answer", "the same Oura data, synced again")
        self.sync(self.person.last, reverse=True)
        if look() != same:
            self.report("UNSTABLE", "record-order-changes-answer", "the same Oura data, synced again in reverse order")


def examine(person, *, files=False):
    state = {"service": person.service}
    with wired(lambda: state["service"], files), Home(config={"oura_backfill_days": person.backfill, "checkin_signal": True}) as home:
        run = Run(person, home, state)
        for day in person.sync_days:
            run.sync(day)
        run.judge()
        if run.reply.get("status") == "succeeded" and not person.mode.get(person.last) and person.rng.random() < 0.15:
            run.again()
    return list(run.found.values())


def check(seed, *, files=None):
    return examine(Person(seed), files=seed % 20 == 0 if files is None else files)
