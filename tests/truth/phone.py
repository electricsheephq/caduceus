"""Number truth for the phone paths (Conduit, EVA01 Connect, caduceus-phone/1) and for choosing between sources.

A person has true days (steps, energy, heart rate, weight, sleep ...). Devices report them to a fake Hermes tool whose
contents change over simulated days: uploads arrive late, days are corrected, metrics vanish or are deleted, calls fail.
Every ``op=sync`` goes through the public tool. The fake tool keeps two ledgers of its own:

* ``want``: what the tool offers at the last sync, for the days the first sync asked for, plus what the contract says
  stays ("leaving something out means unchanged" on source=phone).
* ``served``: the last usable value it actually handed over. It is used only to name the cause of a wrong answer.

Assumptions where the docs are silent:
* A day the app holds inside Caduceus's own history should be in the answer, or the answer or sync should say it isn't.
* For EVA01 and Conduit a metric that is gone from a day the tool still returns is gone (the phone deleted it).
* A day that a source covers only until its export or last upload is unfinished. An answer that uses it instead of
  another stored source's finished day, more than 10 % away, should say so.
* ``unit: "%"`` means 0-100, as in the phone contract.
* ``op=check``: ``recent`` is the mean of the last three days when all are there (weight: at least two of them;
  steps: the last three full days, if today has steps too and the source of each day sent a later one),
  ``baseline`` the mean of the earlier days of the 31-day window (weight: seven to nine days ago).
* A daily total below zero is unusable, and a body fat under 1 % sent on the 0-100 scale is a fraction.
Databases run without disk flushes and apply their schema once per file; nothing else about them is changed.
Not checked: stored workouts (no public tool reads them back), Oura-only metrics, and the brief.
"""
from __future__ import annotations

import json
import random
import re
import sqlite3
from collections import namedtuple
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from statistics import mean, median
from zoneinfo import ZoneInfo

from .common import Home, Violation, close, speaks_of

SURFACE = "phone"
DAY = timedelta(days=1)
# wire name: trend name, unit, is a daily total, HealthKit suffix, HAE name, HAE unit
WIRE = {
    "steps": ("steps", "count", True, "StepCount", "step_count", "count"),
    "active_energy": ("active_energy", "kcal", True, "ActiveEnergyBurned", "active_energy", "kJ"),
    "heart_rate": ("heart_rate", "count/min", False, "HeartRate", "heart_rate", "count/min"),
    "resting_heart_rate": ("resting_heart_rate", "count/min", False, "RestingHeartRate", "resting_heart_rate",
                           "count/min"),
    "heart_rate_variability": ("hrv", "ms", False, "HeartRateVariabilitySDNN", "heart_rate_variability", "ms"),
    "body_mass": ("weight", "kg", False, "BodyMass", "weight_body_mass", "kg"),
    "body_fat_percentage": ("body_fat", "%", False, "BodyFatPercentage", "body_fat_percentage", "%"),
    "vo2_max": ("vo2max", "mL/min·kg", False, "VO2Max", "vo2_max", "ml/(kg·min)"),
    "blood_pressure_systolic": ("systolic", "mmHg", False, "BloodPressureSystolic", None, None),
}
BY_TREND = {row[0]: name for name, row in WIRE.items()}
TOTALS = {"steps", "active_energy", "sleep_hours"}
PROVIDERS = ("apple", "conduit", "eva01", "phone", "hae", "oura")
ZONES = ("Europe/Berlin", "America/New_York", "America/Los_Angeles", "Asia/Bangkok", "Asia/Kolkata", "UTC")
# The answer admits that a day is unfinished or that sources disagree.
ADMITS = re.compile(r"partial|unfinished|incomplete|so far|part of the day|disagree|other source|skipped|refused|"
                    r"last sync|failed", re.I)
Cell = namedtuple("Cell", "value form partial")  # form: how it goes over the wire
Kept = namedtuple("Kept", "value n partial label")
BAD = {"badunit", "text", "novalue", "impossible"}


# ---------------------------------------------------------------- the person

def true_day(rng, base, day):
    """What really happened on one day, shared by every device."""
    weekend = day.weekday() >= 5
    return {
        "steps": float(rng.randint(2500, 14000) + 1500 * weekend),
        "active_energy": round(rng.uniform(180, 900), 1),
        "heart_rate": round(base["heart_rate"] + rng.uniform(-6, 6), 1),
        "resting_heart_rate": round(base["resting_heart_rate"] + rng.uniform(-4, 4), 1),
        "heart_rate_variability": round(rng.uniform(20, 90), 1),
        "body_mass": round(base["body_mass"] + rng.uniform(-1, 1), 1),
        "body_fat_percentage": round(base["body_fat_percentage"] + rng.uniform(-.01, .01), 3),  # a fraction
        "vo2_max": round(rng.uniform(28, 52), 1),
        "blood_pressure_systolic": float(rng.randint(105, 145)),
        "asleep_min": rng.randint(280, 540),
        "wake": time(rng.randint(5, 9), rng.randrange(60)),
    }


class Device:
    def __init__(self, ident, name, zone, truth, metrics, noise, first, last):
        self.id, self.name, self.zone, self.truth = ident, name, zone, truth
        self.metrics, self.noise, self.first, self.last = metrics, noise, first, last
        self.arrive, self.edits, self.moves, self.forms = {}, [], [], {}

    def zone_on(self, today):
        zone = self.zone
        for when, name in self.moves:
            if when <= today:
                zone = name
        return zone

    def today(self, now):
        noon = datetime(now.year, now.month, now.day, 12, tzinfo=timezone.utc)
        return noon.astimezone(ZoneInfo(self.zone_on(now))).date()

    def state(self, now):
        """Everything the tool holds for this device at noon UTC on ``now``: {day: {metric or 'night': Cell}}."""
        today, days = self.today(now), {}
        for day, truth in self.truth.items():
            if not self.first <= day <= min(self.last, today) or self.arrive.get(day, day) > now:
                continue
            open_day = day == today or day == self.last  # its last day ended with the switch to another phone
            row = days[day] = {}
            for name in self.metrics:
                value = truth[name]
                if WIRE[name][2]:
                    value = round(value * self.noise * (.45 if open_day else 1), 1)
                else:  # two devices never measure quite the same
                    value = round(value * (1 + (self.noise - 1) / 20), 4)
                row[name] = Cell(value, self.forms.get(name, "plain"), open_day)
            row["night"] = Cell(truth["asleep_min"], "plain", False)
        for when, day, name, action, value in self.edits:
            if when > now or day not in days or self.arrive.get(day, day) > now:
                continue
            row = days[day]
            if action == "gone":
                row.pop(name, None)
            elif name == "day":
                days[day] = {**{metric: Cell(None, "daydelete", False) for metric in WIRE},
                             "night": row.get("night")}
            elif name in row and row[name].form != "daydelete":
                row[name] = Cell(row[name].value if value is None else value, action, row[name].partial)
        return days


# ---------------------------------------------------------------- the fake Hermes tools

class Tool:
    """One path's health tool. ``served[(device, trend metric, day)]`` is the last usable value it handed over."""

    def __init__(self, path, label, devices, cap=None):
        self.path, self.label, self.devices, self.cap = path, label, devices, cap
        self.now, self.calls, self.fail, self.served, self.asked = None, 0, None, {}, {}
        self.before = {}  # what an impossible value replaced
        self.sent = {}  # the last cell that went over the wire, usable or not
        self.wrong_night, self.no_zone, self.duplicate = {}, False, None

    def begin(self, now, fail=None):
        self.now, self.calls, self.fail, self.asked = now, 0, fail, {}

    def display(self, device):
        prefix = {"conduit": "Conduit", "eva01": "EVA01"}.get(self.path, self.label)
        return f"{prefix} ({device.name})"

    def __call__(self, args, session_id=None, **_context):
        assert session_id == "main-1"
        kind = args.get("kind") or args["action"]
        if kind == "overview":
            devices = []
            for device in self.devices:
                item = {"id": device.id, "name": device.name, "time_zone": device.zone_on(self.now)}
                if self.no_zone:
                    item["time_zone"] = None
                if self.path == "conduit":
                    item["metrics"] = {name: {"grains": ["daily"]} for name in device.metrics}
                devices.append(item)
            reply = {"ok": True, "devices": devices}
            if self.path == "phone":
                reply["contract"] = "caduceus-phone/1"
            return json.dumps(reply)
        self.calls += 1
        if self.fail and (self.calls == self.fail[0] or self.fail[2] and self.calls > self.fail[0]):
            mode = self.fail[1]
            if mode == "raise":
                raise RuntimeError("synthetic failure")
            return {"junk": "not json", "empty": json.dumps({"ok": True}),
                    "error": json.dumps({"ok": False, "error": "temporarily_unavailable"})}[mode]
        device = next(d for d in self.devices if d.id == args.get("device_id", args.get("device")))
        if self.path == "conduit":
            start, end = date.fromisoformat(args["from"]), date.fromisoformat(args["to"])
        else:
            start, end = date.fromisoformat(args["start_date"]), date.fromisoformat(args["end_date"]) - DAY
        state = {day: row for day, row in sorted(device.state(self.now).items()) if start <= day <= end}
        if kind == "workouts":
            return json.dumps({"ok": True, "truncated": False, "workouts": []})
        if self.cap and len(state) > self.cap:
            field = "days" if kind == "daily" else "nights"
            return json.dumps({"ok": True, "truncated": True, field: []})
        asked = self.asked.setdefault((device.id, "sleep" if kind == "sleep" else "daily"), set())
        asked.update(start + n * DAY for n in range((end - start).days + 1))
        return json.dumps(self.sleep(device, state) if kind == "sleep" else self.daily(device, state, args))

    def daily(self, device, state, args):
        names = args.get("metrics") or list(WIRE)
        entries, deletes, broken = [], [], False
        for day, row in state.items():
            bucket = {}
            whole = any(cell and cell.form == "daydelete" for cell in row.values())
            for name in names:
                cell = row.get(name)
                if cell is None:
                    continue
                key = (device.id, WIRE[name][0], day)
                if cell.form in ("null", "daydelete"):
                    bucket[name] = None
                    deletes.append(key)
                    continue
                bucket[name] = self.wire(name, cell)
                self.sent[device.id, name, day] = cell
                if cell.form == "impossible" and self.served.get(key, cell).value != cell.value:
                    self.before[key] = self.served.get(key)
                if cell.form == "text":
                    broken = True
                elif self.path == "conduit" and cell.form == "badunit":
                    self.served[key] = Kept(bucket[name]["avg"], 1, cell.partial, self.display(device))
                elif cell.form == "impossible":
                    self.served[key] = Kept(cell.value, 1, cell.partial, self.display(device))
                elif cell.form == "fraction":
                    self.served[key] = Kept(cell.value / 100, 1, cell.partial, self.display(device))
                elif cell.form not in BAD and not (self.path == "conduit" and cell.form == "latest"):
                    self.served[key] = Kept(cell.value, 1, cell.partial, self.display(device))
            if whole:
                entries.append({"date": day.isoformat(), "deleted": True})
                deletes += [(device.id, wire[0], day) for wire in WIRE.values()]  # also one that had vanished before
            elif self.path == "conduit":
                entries.append({"date": day.isoformat(), **bucket})
            else:
                entries.append({"date": day.isoformat(), "metrics": bucket})
        if self.path == "phone" and self.duplicate == self.now and entries:
            entries.append(dict(entries[-1]))
            broken = True
        if not broken:  # contract section 5: a broken entry in the window holds back its deletes
            for key in deletes:
                self.served.pop(key, None)
        return {"ok": True, "truncated": False, "days": entries}

    def wire(self, name, cell):
        _, unit, total, *_ = WIRE[name]
        value = cell.value
        if name == "body_fat_percentage" and cell.form != "fraction" and (
                self.path == "phone" or cell.form in ("percent", "dict")):
            value = round(value * 100, 4)
        field = "sum" if total and self.path != "conduit" else "avg"
        if cell.form == "text":
            return "n/a"
        if cell.form == "badunit":
            return {"avg": round(value * 2.2046, 2), "sum": round(value * 2.2046, 2), "unit": "lb"}
        if cell.form == "novalue":
            return {"min": value, "unit": unit}
        if cell.form == "latest":
            return {"latest": value, "unit": unit}
        if cell.form == "dict" and not (total and self.path == "conduit"):
            return {field: value, "min": value, "max": value, "count": 3, "unit": unit}
        return value

    def sleep(self, device, state):
        entries, deletes = [], []
        for day, row in state.items():
            cell = row.get("night")
            if cell is None:
                continue
            zone = ZoneInfo(device.zone)
            truth = device.truth[day]
            wake_day = day - DAY if truth["wake"].hour >= 18 else day  # contract: at or after 18:00, the next night
            wake = datetime.combine(wake_day, truth["wake"], zone)
            if self.path == "eva01":
                wake = wake.astimezone(timezone.utc)
            named = day.isoformat()
            if self.wrong_night.get(day):
                wake += DAY
            key = (device.id, "sleep_hours", day)
            if cell.value == 0:
                deletes.append(key)
            else:
                self.served[key] = Kept(min(cell.value / 60, 20), 1, False, self.display(device))
            entry = {"wake_time": wake.isoformat()}
            entry.update({"night_ending": named, "asleep": cell.value} if self.path == "conduit"
                         else {"date": named, "asleep_min": cell.value})
            if cell.value == 0 and self.path != "eva01":
                entry.pop("wake_time")
            entries.append(entry)
        for key in deletes:
            self.served.pop(key, None)
        return {"ok": True, "truncated": False, "nights": entries}


class Bus:
    """Adds the phone app's declaration events to the tests' fake context, answered at once."""

    def attach(self, ctx, plugin, tool):
        listeners = {}
        ctx.plugins.add(plugin)
        ctx.subscribe = lambda event, callback: listeners.setdefault(event, callback)

        def emit(event, payload):
            if event == "phone_app_query":
                listeners[f"{plugin}:phone_app"](query_id=payload["query_id"], tool=tool, contract="caduceus-phone/1")
            return 1
        ctx.emit = emit


# ---------------------------------------------------------------- files and Oura

def cut_total(value, hour):
    """Three equal chunks of a daily total, at 09:00, 13:00 and 19:00; only those before the export exist."""
    return [(at, round(value / 3, 3)) for at in (9, 13, 19) if at < hour]


def apple_file(person, first, last, hour, store, nap=False):
    """Apple Health export made at ``hour`` on ``last``; adds what it contains to ``store``."""
    zone, rows = ZoneInfo(person.zone), []

    def add(kind, unit, start, end, value, source):
        stamp = "%Y-%m-%d %H:%M:%S %z"
        rows.append(f'<Record type="{kind}" sourceName="{source}" unit="{unit}" startDate="{start.strftime(stamp)}" '
                    f'endDate="{end.strftime(stamp)}" value="{value}"/>')

    day = first
    while day <= last:
        truth, until = person.truth[day], hour if day == last else 24
        partial = until <= 19
        for name in person.metrics:
            trend, unit, total, suffix, *_ = WIRE[name]
            if total:
                for source, share in (("Watch", 1.0), ("iPhone", .8)):
                    chunks = cut_total(truth[name] * share, until)
                    for at, part in chunks:
                        moment = datetime.combine(day, time(at), zone)
                        add("HKQuantityTypeIdentifier" + suffix, unit, moment, moment + timedelta(minutes=20), part,
                            source)
                    if chunks:
                        store[trend, day]["apple", source] = Kept(sum(p for _, p in chunks), len(chunks), partial,
                                                                  source)
            elif until > 8:
                moment = datetime.combine(day, time(8), zone)
                add("HKQuantityTypeIdentifier" + suffix, unit, moment, moment, truth[name], "Watch")
                store[trend, day]["apple", "Watch"] = Kept(truth[name], 1, False, "Watch")
        if until > truth["wake"].hour + 1 and truth["wake"].hour < 12:
            wake = datetime.combine(day, truth["wake"], zone).astimezone(timezone.utc)
            asleep = wake - timedelta(minutes=truth["asleep_min"])
            middle = asleep + timedelta(minutes=truth["asleep_min"] // 2)
            for begin, end, stage in ((asleep, middle, "Core"), (middle, wake, "Deep")):
                add("HKCategoryTypeIdentifierSleepAnalysis", "", begin.astimezone(zone), end.astimezone(zone),
                    "HKCategoryValueSleepAnalysisAsleep" + stage, "Watch")
            store["sleep_hours", day]["apple", "Watch"] = Kept(truth["asleep_min"] / 60, 2, False, "Watch")
        day += DAY
    if nap and hour >= 15:  # an afternoon nap counts for the next morning's night, which the export hasn't seen
        begin = datetime.combine(last, time(13), zone)
        add("HKCategoryTypeIdentifierSleepAnalysis", "", begin, begin + timedelta(hours=1),
            "HKCategoryValueSleepAnalysisAsleepCore", "Watch")
        store["sleep_hours", last + DAY]["apple", "Watch"] = Kept(1.0, 1, True, "Watch")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE HealthData>\n<HealthData locale="en_US">\n'
            f'<ExportDate value="{last} {hour:02d}:00:00 +0000"/>\n' + "\n".join(rows) + "\n</HealthData>\n")


def hae_file(person, first, last, hour, store):
    """Health Auto Export day buckets, exported at ``hour`` on ``last``."""
    zone, metrics, nights = ZoneInfo(person.zone), {}, []
    day = first
    while day <= last:
        truth, partial = person.truth[day], day == last and hour <= 19
        midnight = datetime.combine(day, time.min, zone).strftime("%Y-%m-%d %H:%M:%S %z")
        for name in person.metrics:
            trend, _, total, _, hae, unit = WIRE[name]
            if hae is None:
                continue
            value = round(truth[name] * hour / 24, 2) if total and day == last else truth[name]
            sent = round(value * 4.184, 6) if unit == "kJ" else round(value * 100, 4) if unit == "%" else value
            item = {"date": midnight, "source": "HAE phone"}
            item.update({"Avg": sent, "Min": sent, "Max": sent} if name == "heart_rate" else {"qty": sent})
            metrics.setdefault((hae, unit), []).append(item)
            store[trend, day]["hae", "HAE phone"] = Kept(value, 1, partial and total, "HAE phone")
        if truth["wake"].hour < 12:
            wake = datetime.combine(day, truth["wake"], zone)
            hours = truth["asleep_min"] / 60
            nights.append({"date": midnight, "totalSleep": hours, "source": "HAE phone",
                           "sleepEnd": wake.strftime("%Y-%m-%d %H:%M:%S %z")})
            store["sleep_hours", day]["hae", "HAE phone"] = Kept(hours, 1, False, "HAE phone")
        day += DAY
    body = [{"name": name, "units": unit, "data": data} for (name, unit), data in metrics.items()]
    body.append({"name": "sleep_analysis", "units": "hr", "data": nights})
    return json.dumps({"data": {"metrics": body, "workouts": []}})


class OuraStub:
    """Stands in for the HTTP client: one activity and one sleep document per day."""
    person, now, first = None, None, None

    def __init__(self, *_args, **_kwargs):
        pass

    def list(self, collection, start, end):
        if collection not in ("daily_activity", "sleep"):
            return []
        docs, me = [], OuraStub
        for day, truth in me.person.truth.items():
            if not (start <= day.isoformat() <= end and me.first <= day <= me.now):
                continue
            if collection == "daily_activity":
                share = .4 if day == me.now else 1
                docs.append({"id": f"a{day}", "day": day.isoformat(), "score": 80,
                             "steps": int(truth["steps"] * .9 * share),
                             "active_calories": int(truth["active_energy"] * .95 * share)})
            elif truth["wake"].hour < 12:
                wake = datetime.combine(day, truth["wake"], ZoneInfo(me.person.zone)).astimezone(timezone.utc)
                begin = (wake - timedelta(minutes=truth["asleep_min"])).astimezone(ZoneInfo(me.person.zone))
                docs.append({"id": f"s{day}", "day": day.isoformat(), "type": "long_sleep",
                             "bedtime_start": begin.isoformat(), "bedtime_end": wake.isoformat(),
                             "total_sleep_duration": truth["asleep_min"] * 60})
        return docs


def oura_store(person, now, first, store):
    for day, truth in person.truth.items():
        if first <= day <= now:
            share, partial = (.4, True) if day == now else (1, False)
            store["steps", day]["oura", "Oura"] = Kept(float(int(truth["steps"] * .9 * share)), 1, partial, "Oura")
            store["active_energy", day]["oura", "Oura"] = Kept(float(int(truth["active_energy"] * .95 * share)), 1,
                                                              partial, "Oura")
            if truth["wake"].hour < 12:
                store["sleep_hours", day]["oura", "Oura"] = Kept(truth["asleep_min"] / 60, 1, False, "Oura")


# ---------------------------------------------------------------- the documented choice between sources

def ranking(entries):
    """README and the source_preference setting: the listed providers first, then the default order."""
    order = {}
    for metric in ("sleep_hours", *BY_TREND):
        order[metric] = (("oura",) + PROVIDERS[:-1]) if metric == "sleep_hours" else PROVIDERS
    for entry in entries or ():
        metric, _, names = entry.partition(":")
        listed = [name.strip() for name in names.split(",") if name.strip() in PROVIDERS]
        if metric in order and listed:
            default = (("oura",) + PROVIDERS[:-1]) if metric == "sleep_hours" else PROVIDERS
            order[metric] = tuple(dict.fromkeys(listed + list(default)))
    return order


def choose(metric, cells, order, last_apple=False):
    """The day's documented answer from {(provider, source): Kept}: (value, provider, partial, source names).

    On the last day of Apple Health data, if Apple is the best-ranked source, the largest total of any source answers."""
    if metric == "body_fat":
        cells = {key: kept._replace(value=kept.value * 100) for key, kept in cells.items()}  # sent as a fraction
    provider = min((key[0] for key in cells), key=order[metric].index)
    if metric in TOTALS and last_apple and provider == "apple":
        top = max(kept.value for kept in cells.values())
        provider = min((key[0] for key, kept in cells.items() if close(kept.value, top)), key=order[metric].index)
    mine = [kept for key, kept in cells.items() if key[0] == provider]
    if metric in TOTALS:
        best = max(mine, key=lambda kept: kept.value)
        return best.value, provider, best.partial, {kept.label for kept in mine if close(kept.value, best.value)}
    return (sum(k.value * k.n for k in mine) / sum(k.n for k in mine), provider, all(k.partial for k in mine),
            {k.label for k in mine})


class Store(dict):
    def __missing__(self, key):
        self[key] = {}
        return self[key]


# ---------------------------------------------------------------- one person

class Person:
    def __init__(self, seed):
        rng = self.rng = random.Random(seed)
        self.seed, self.faults = seed, []
        self.zone = rng.choice(ZONES)
        self.path = rng.choice(("eva01", "conduit", "phone"))
        if self.path == "phone" and rng.random() < .1:
            self.zone = "Pacific/Auckland"  # already tomorrow there at noon UTC
        self.mixed = rng.random() < .45
        self.long = rng.random() < .04  # a history longer than the 62-day re-read
        self.start = date(2026, 1, 1) + timedelta(days=rng.randrange(330))
        self.history = rng.randint(75, 95) if self.long else rng.randint(9, 34)
        base = {"heart_rate": rng.uniform(62, 85), "resting_heart_rate": rng.uniform(48, 68),
                "body_mass": rng.uniform(52, 110), "body_fat_percentage": rng.uniform(.12, .38)}
        self.truth = {self.start + n * DAY: true_day(rng, base, self.start + n * DAY) for n in range(self.history + 40)}
        others = [name for name in WIRE if name not in ("steps", "body_fat_percentage")]
        self.metrics = ["steps", *rng.sample(others, rng.randint(1, 3))]
        if rng.random() < .15:
            self.metrics.append("body_fat_percentage")
        first_sync = self.start + (self.history - 1) * DAY
        self.syncs = [first_sync]
        for _ in range(rng.randint(1, 3)):
            self.syncs.append(self.syncs[-1] + rng.choice((1, 1, 1, 2, 3, 5, 8)) * DAY)
        self.backfill = rng.choice((365, 365, 365, 365, 30))
        self.preference = self.pick_preference() if rng.random() < .5 else []
        self.devices = [self.device("dev-a", "iPhone")]
        self.tools = [Tool(self.path, "My Ring", self.devices)]
        self.fails, self.lower_backfill = {}, None
        # Most people have nothing wrong, most of the others one or two things.
        for _ in range(rng.choices((0, 1, 2, 3), (30, 40, 24, 6))[0]):
            self.add_fault()

    def device(self, ident, name, first=None, last=None, noise=1.0):
        device = Device(ident, name, self.zone, self.truth, self.metrics, noise, first or self.start,
                        last or date.max)
        for metric in self.metrics:
            choices = ["plain", "dict", "percent"] if metric == "body_fat_percentage" else ["plain", "dict"]
            device.forms[metric] = self.rng.choice(choices)
        return device

    def pick_preference(self):
        rng, entries = self.rng, []
        for metric in rng.sample(["sleep_hours", *(WIRE[name][0] for name in self.metrics)], 2):
            entries.append(metric + ":" + ",".join(rng.sample(PROVIDERS, rng.randint(1, 4))))
        return entries

    def spot(self, sync=0):
        """A finished day known to the given sync, and never the retired phone's last day."""
        days = [day for day in self.truth if day < self.syncs[sync] - DAY]
        return self.rng.choice(days[-20:])

    def add_fault(self):
        rng, tool, device, syncs = self.rng, self.tools[0], self.devices[0], self.syncs
        path = self.path
        menu = ["late_upload", "correction", "impossible_total", "metric_gone", "sync_fails", "two_devices",
                "replaced", "moved_zone", "refused_value", "cleared_night", "day_sleeper", "long_night"]
        menu += {"phone": ["null_delete", "day_delete", "truncated", "duplicate_day", "broken_value", "lower_backfill",
                           "fraction_sent"],
                 "eva01": ["wrong_night", "no_zone", "broken_value"],
                 "conduit": ["wrong_night", "no_average", "ignored_unit", "broken_value", "no_zone"]}[path]
        if self.long:
            menu = ["empty_first_sync"]
        fault = rng.choice(menu)
        if fault in self.faults:
            return
        self.faults.append(fault)
        when = rng.choice(syncs[1:])
        measured = [name for name in self.metrics if not WIRE[name][2]] or ["steps"]
        if fault == "late_upload":  # the phone was offline while syncs went on: up to 60 days in one upload
            back = syncs[-1]
            span = rng.randint(1, min(12, self.history - 3))
            for n in range(span):
                device.arrive[back - (n + 1) * DAY] = back
        elif fault == "empty_first_sync":
            for day in self.truth:
                if day <= syncs[1]:
                    device.arrive[day] = syncs[1]
        elif fault == "correction":
            for _ in range(rng.randint(1, 3)):
                day, name = self.spot(), rng.choice(self.metrics)
                device.edits.append((when, day, name, device.forms[name],
                                     round(self.truth[day][name] * rng.choice((.7, 1.25)), 3)))
        elif fault == "metric_gone":
            device.edits.append((when, self.spot(), rng.choice(self.metrics), "gone", None))
        elif fault == "cleared_night":
            device.edits.append((when, self.spot(), "night", "plain", 0))
        elif fault == "long_night":
            device.edits.append((date.min, self.spot(), "night", "plain", rng.randint(1210, 1440)))
        elif fault == "day_sleeper":  # night shift: wakes in the afternoon; 18:00 or later is the next day's night
            for day in self.truth:
                self.truth[day]["wake"] = time(rng.choice((14, 15, 17, 18, 19)), rng.randrange(60))
        elif fault in ("null_delete", "day_delete"):
            name = "day" if fault == "day_delete" else rng.choice(self.metrics)
            device.edits.append((when, self.spot(), name, "null", None))
        elif fault in ("refused_value", "broken_value", "no_average", "ignored_unit"):
            action = {"refused_value": "text" if path == "conduit" else rng.choice(("badunit", "novalue")),
                      "broken_value": "text", "no_average": "latest", "ignored_unit": "badunit"}[fault]
            day, name = self.spot(), rng.choice(measured)
            if WIRE[name][2] and action != "text":
                return
            when = rng.choice((date.min, when))  # so from the start, or a correction that can't be used
            device.edits.append((when, day, name, action, round(self.truth[day][name] * .9, 3)))
            if rng.random() < .3 and when < syncs[-1]:
                device.edits.append((syncs[-1], day, name, "plain", None))
        elif fault == "impossible_total":
            device.edits.append((when, self.spot(), "steps", "impossible", -500.0))
        elif fault == "fraction_sent":  # HealthKit gives fractions; an app may forward them on the 0-100 scale
            if "body_fat_percentage" not in self.metrics:
                self.metrics.append("body_fat_percentage")
            device.forms["body_fat_percentage"] = "fraction"
        elif fault == "sync_fails":
            self.fails[rng.randrange(len(syncs))] = (rng.randint(1, 3), rng.choice(("raise", "error", "junk", "empty")),
                                                     rng.random() < .5)
        elif fault == "two_devices":
            self.devices.append(self.device("dev-b", "Old iPad", noise=rng.choice((.6, 1.1))))
        elif fault == "replaced":  # a new phone, or another app on another path, from one day on
            switch = rng.choice(syncs[1:])
            device.last = switch
            if rng.random() < .5:
                self.devices.append(self.device("dev-new", "New iPhone", first=switch - rng.choice((0, 3)) * DAY))
            else:
                other = rng.choice([p for p in ("eva01", "conduit", "phone") if p != path])
                self.tools.append(Tool(other, "New Ring", [self.device("dev-new", "New iPhone", first=switch)]))
        elif fault == "moved_zone":
            device.moves.append((when, rng.choice(ZONES)))
        elif fault == "truncated":
            tool.cap = rng.choice((1, 4, 15))
        elif fault == "duplicate_day":
            tool.duplicate = rng.choice(syncs)
        elif fault == "wrong_night":
            tool.wrong_night[self.spot()] = True
        elif fault == "no_zone":
            tool.no_zone = True
        elif fault == "lower_backfill" and len(syncs) > 2:
            self.fails[1] = (1, "error", True)
            self.lower_backfill = 2
            for n in range(1, 9):  # delivered after the first sync, so only the failed one would have read it
                device.arrive[syncs[0] - n * DAY] = syncs[1]


def replies(node):
    """Every nested sync result."""
    if isinstance(node, dict):
        if "status" in node:
            yield node
        for value in node.values():
            yield from replies(value)
    elif isinstance(node, list):
        for value in node:
            yield from replies(value)


class Run:
    def __init__(self, person, home):
        self.person, self.home, self.found = person, home, {}
        self.failed_last, self.spoke, self.clipped = {}, {}, False
        self.loaded = []
        self.files = Store()

    def add(self, kind, rule, detail, realism):
        self.found.setdefault((kind, rule), Violation(SURFACE, self.person.seed, kind, rule, detail[:700],
                                                      list(self.person.faults), realism))

    def connect(self):
        home, person = self.home, self.person
        config = home.ctx.config
        config["source_preference"] = person.preference
        for tool in person.tools:
            config[tool.path + "_backfill_days"] = person.backfill
            name = {"eva01": "eva01_health", "conduit": "conduit_health", "phone": "ring_health"}[tool.path]
            home.ctx.tool_handlers[name] = tool
            if tool.path == "phone":
                config["phone_apps"] = [f"ring:ring_health:{tool.label}"]
                Bus().attach(home.ctx, "ring", "ring_health")
            else:
                home.ctx.plugins.add({"eva01": "eva-pocket", "conduit": "conduit_push"}[tool.path])

    def sync(self, tool, now, fail=None):
        tool.begin(now, fail)
        reply = self.home.capture(op="sync", source=tool.path)
        nested = list(replies(reply))
        self.failed_last[tool.path] = any(item["status"] != "succeeded" for item in nested)
        spoke = self.failed_last[tool.path] or any(
            (item.get("counts") or {}).get(key) for item in nested for key in ("entries_skipped", "values_rejected"))
        self.spoke[tool.path] = self.spoke.get(tool.path) or spoke
        self.clipped |= "clipped a night" in json.dumps(reply)
        if "error" in reply and not nested or any(item["status"] in ("running", "busy") for item in nested):
            self.add("CRASH", "sync-did-not-answer", json.dumps(reply), "plausible")
        return reply

    # ---- expected
    def wanted(self):
        """(want, served, why): stores by (metric, day), and the cause of each difference between them."""
        want, served, why = Store(), Store(), {}
        for (metric, day), cells in self.files.items():
            want[metric, day].update(cells)
            served[metric, day].update(cells)
        for tool in self.person.tools:
            for (ident, metric, day), kept in tool.served.items():
                served[metric, day][tool.path, ident] = kept
            for device in tool.devices:
                state = device.state(tool.now)
                start = self.person.syncs[0]  # a phone app's days follow the phone's date
                first = (device.today(start) if tool.path == "phone" else start) - timedelta(days=self.person.backfill - 1)
                for day in self.person.truth:
                    if day > min(device.today(tool.now), device.today(tool.now) if tool.path == "phone" else tool.now):
                        continue  # EVA01 and Conduit go by this machine's date
                    early = day < first  # before the days the first sync asked for: whatever a re-read brought
                    row = state.get(day)
                    for name in (*device.metrics, "night"):
                        metric = "sleep_hours" if name == "night" else WIRE[name][0]
                        key = (tool.path, device.id)
                        kept = tool.served.get((device.id, metric, day))
                        cell = row.get(name) if row else None
                        if early or row is None or cell is None and (tool.path == "phone" or name == "night"):
                            target = kept  # nothing said about it: unchanged
                        elif cell is None or cell.form in ("null", "daydelete") or name == "night" and not cell.value:
                            target = None
                        elif cell.form == "impossible":  # nothing usable: what was there before, if anything
                            target = tool.before.get((device.id, metric, day))
                        else:
                            value = cell.value / 60 if name == "night" else cell.value
                            target = Kept(value, 1, cell.partial, tool.display(device))
                        if name == "night" and day in tool.wrong_night and target:
                            why[metric, day] = ("SILENT_WRONG", tool.path + "-night-date-contradicts-its-wake-time",
                                                "ghost", tool.path)
                            target = None
                        if target is not None:
                            want[metric, day][key] = target
                        if (target is None) != (kept is None) or target and not close(target.value, kept.value):
                            why.setdefault((metric, day), (*self.cause(tool, device, name, day, cell, target, kept),
                                                           tool.path))
        return ({k: v for k, v in want.items() if v}, {k: v for k, v in served.items() if v}, why)

    def cause(self, tool, device, name, day, cell, target, kept):
        silent = "SILENT_MISSING" if kept is None else "SILENT_WRONG"
        if name == "night" and target and target.value > 20:
            return "SYNC_ONLY", "night-clipped-to-20-h", "ghost"
        seen = day in tool.asked.get((device.id, "sleep" if name == "night" else "daily"), ()) or (
            cell is not None and tool.sent.get((device.id, name, day)) == cell)
        if seen and cell is not None and cell.form == "impossible":
            return "SILENT_WRONG", "negative-daily-total-accepted", "ghost"
        if seen and cell is not None and cell.form in BAD:
            if tool.path == "conduit" and cell.form == "badunit":
                return "SILENT_WRONG", "conduit-ignores-a-stated-unit", "ghost"
            return "SYNC_ONLY", "refused-value-missing-or-stale-in-the-answer", "plausible"
        if seen and cell is not None and tool.path == "conduit" and cell.form == "latest":
            return silent, "conduit-drops-a-summary-without-avg", "plausible"
        if cell is not None and cell.form == "fraction":
            return "SILENT_WRONG", "phone-fraction-taken-as-percent", "plausible"
        if not seen:
            if self.failed_last[tool.path]:
                return "SYNC_ONLY", "failed-last-sync-not-mentioned-in-the-answer", "plausible"
            if self.person.lower_backfill:
                return silent, "phone-lowered-backfill-skips-failed-window", "ghost"
            syncs = self.person.syncs  # the last sync reads again from the one before it, if that one brought data
            before = syncs[-1 if len(syncs) == 1 or len(syncs) == 2 and {"sync_fails", "empty_first_sync"} & {*self.person.faults} else -2]
            if (before - day).days >= min(62, self.person.backfill):
                return silent, "data-later-than-the-days-read-again", "plausible"
            if tool.path == "conduit":
                return silent, "conduit-late-data-never-read", "common"
            return silent, tool.path + "-late-data-never-read", "common"
        if cell is None:
            return "SILENT_WRONG", tool.path + "-vanished-metric-keeps-old-value", "plausible"
        if self.failed_last[tool.path]:
            return "SYNC_ONLY", "failed-last-sync-not-mentioned-in-the-answer", "plausible"
        return silent, tool.path + "-value-served-but-not-shown", "common"

    # ---- read back
    def series(self, metric):
        answer = self.home.trend(op="series", metric=metric, bucket="day")
        if "points" not in answer:
            self.add("CRASH", "series-gave-no-points", json.dumps(answer), "common")
            return answer, {}
        return answer, {date.fromisoformat(point["day"]): point for point in answer["points"]}

    def compare_days(self, metrics, entries):
        want, served, why = self.wanted()
        order, daily = ranking(entries), {}
        for metric in metrics:
            answer, points = self.series(metric)
            daily[metric] = answer, points
            last = max((day for (name, day), cells in want.items() if name == metric
                        and any(key[0] == "apple" for key in cells)), default=None)
            days = {day for name, day in want if name == metric} | {day for name, day in served if name == metric}
            for day in sorted(days | set(points)):
                got = points.get(day)
                admits = bool(ADMITS.search(" ".join(speaks_of(answer, day))))
                cells, given = want.get((metric, day)), served.get((metric, day))
                right = choose(metric, cells, order, day == last) if cells else None
                if (got is None) != (right is None) or got and not close(got["value"], right[0]):
                    kept = choose(metric, given, order, day == last) if given else None
                    detail = (f"{metric} {day}: got {got and got['value']}, right {right and right[0]}, "
                              f"last handed over {kept and kept[0]}")
                    explained = (got is None) == (kept is None) and (got is None or close(got["value"], kept[0]))
                    if explained and (metric, day) in why:
                        self.blame(why[metric, day], got is None, admits, detail)
                    else:
                        self.add("SILENT_MISSING" if got is None else "SILENT_WRONG", "day-value-unexplained", detail,
                                 "common")
                    continue
                if got is None:
                    continue
                names = set(got["sources"])
                tied = {kept.label for kept in given.values() if close(kept.value, got["value"])} if metric in TOTALS and given else set()
                if not (names <= right[3] | tied if metric in TOTALS else names == right[3]):
                    kept = choose(metric, given, order, day == last) if given else None
                    if kept and names <= kept[3] and (metric, day) in why:  # right by chance, from the wrong source
                        self.blame(why[metric, day], False, admits, f"{metric} {day}: from {sorted(names)}")
                    else:
                        self.add("MISLABELLED", "wrong-source-names", f"{metric} {day}: {sorted(names)} for {right}",
                                 "common")
                self.chosen_part(metric, day, cells, right, answer, got)
            self.policy(metric, want, order, answer, points)
            self.unit(metric, answer, points)
            self.covers(metric, answer, points)
        self.sent_steps = {day: cells for (name, day), cells in served.items() if name == "steps"}
        return daily

    def day_ended(self, day, point):
        """(whoever counted this steps total sent a later day too, one of them had sent the whole day), from what was sent."""
        mine = {key: kept for key, kept in self.sent_steps.get(day, {}).items() if close(kept.value, point["value"])}
        same = lambda one, other: one == other or one[0] == other[0] == "apple"  # an export holds all of a phone's sources
        later = any(same(key, other) for d, cells in self.sent_steps.items() if day < d <= self.home.today + DAY
                    for other in cells for key in mine)
        return later or not mine, not mine or any(not kept.partial for kept in mine.values())

    def blame(self, cause, missing, admits, detail):
        kind, rule, realism, path = cause
        if kind == "SYNC_ONLY":
            if admits:
                return
            said = self.clipped if rule.startswith("night-clipped") else self.spoke.get(path)
            if not said:
                kind = "SILENT_MISSING" if missing else "SILENT_WRONG"
        self.add(kind, rule, detail, realism)

    def chosen_part(self, metric, day, cells, right, answer, got):
        if metric not in TOTALS or not right[2]:
            return
        full = [kept for key, kept in cells.items() if not kept.partial]
        note = " ".join(speaks_of(answer, day)) + json.dumps(got)
        if ADMITS.search(note):
            return
        better = max(full, key=lambda kept: kept.value, default=None)
        if better and better.value > 1.1 * right[0]:
            self.add("SILENT_WRONG", "unfinished-day-of-a-higher-ranked-source-hides-a-full-day",
                     f"{metric} {day}: answer {got['value']} from {got['sources']}, which stopped during that day; "
                     f"{better.label} has the whole day: {better.value}", "common")
        elif self.person.seed % 20 == 0 and day == self.home.today:
            self.add("MISLABELLED", "today-so-far-counted-as-a-full-day",
                     f"{metric} {day}: {got['value']} at noon, no note that the day is unfinished", "common")

    def policy(self, metric, want, order, answer, points):
        text = answer.get("source_policy", "")
        if re.search(r"rank|prefer|highest|chosen", text, re.I):
            return
        for day in points:
            cells = want.get((metric, day), {})
            if len({key[0] for key in cells}) < 2:
                continue
            value = choose(metric, cells, order)[0]
            others = max(kept.value for kept in cells.values())
            if metric not in TOTALS or others > value * 1.001:
                self.add("MISLABELLED", "source-policy-hides-the-ranking",
                         f"{metric} {day}: policy '{text}' but {points[day]['sources']} was picked by rank over "
                         f"{sorted(kept.label for kept in cells.values())}", "common")
                return

    def unit(self, metric, answer, points):
        unit = "h" if metric == "sleep_hours" else WIRE[BY_TREND[metric]][1]
        if answer.get("unit") != unit and not (metric == "body_fat" and answer.get("unit") in ("fraction", "ratio")):
            self.add("MISLABELLED", "wrong-unit", f"{metric}: {answer.get('unit')}", "common")
        if metric == "body_fat" and answer.get("unit") == "%" and points and max(
                p["value"] for p in points.values()) < 1:
            self.add("MISLABELLED", "body-fat-fraction-labelled-percent",
                     f"a true {next(iter(points.values()))['value'] * 100:.1f} % is returned as "
                     f"{next(iter(points.values()))['value']} with unit '%'", "common")

    def covers(self, metric, answer, points):
        cover, days = answer.get("coverage") or {}, sorted(points)
        if not days:
            return
        gaps = [{"start": str(a + DAY), "end": str(b - DAY), "days": (b - a).days - 1}
                for a, b in zip(days, days[1:]) if (b - a).days > 7]
        right = {"first_day": str(days[0]), "last_day": str(days[-1]), "days_with_data": len(days),
                 "days_in_range": (days[-1] - days[0]).days + 1, "gaps": gaps}
        if cover != right or answer.get("data_range") != {"first_day": str(days[0]), "last_day": str(days[-1])}:
            self.add("MISLABELLED", "wrong-coverage", f"{metric}: {cover} {answer.get('data_range')} for {right}",
                     "common")

    def summaries(self, daily):
        """Weeks, months, op=metrics, op=compare and op=check against the daily points the tool itself returned."""
        rng, home = self.person.rng, self.home
        metric = rng.choice(list(daily))
        _, points = daily[metric]
        values = {day: point["value"] for day, point in points.items()}
        bucket = rng.choice(("week", "month"))
        groups = {}
        for day, value in values.items():
            groups.setdefault(day - timedelta(days=day.weekday()) if bucket == "week" else day.replace(day=1),
                              []).append(value)
        answer = home.trend(op="series", metric=metric, bucket=bucket)
        got = {date.fromisoformat(p["day"]): p for p in answer.get("points", ())}
        if set(got) != set(groups) or any(not close(got[k]["value"], mean(v)) or got[k]["n_days"] != len(v)
                                          for k, v in groups.items()):
            self.add("SILENT_WRONG", "wrong-bucket-average", f"{metric} by {bucket}: {json.dumps(answer)}", "common")

        listed = {item["metric"]: item for item in home.trend(op="metrics").get("metrics", ())}
        have = {name for name, (_, points) in daily.items() if points}
        if set(listed) & set(daily) != have:
            self.add("SILENT_WRONG", "op-metrics-list-differs", f"{sorted(listed)} for {sorted(have)}", "common")
        for name in have & set(listed):
            answer, points = daily[name]
            names = sorted({source for point in points.values() for source in point["sources"]})
            if listed[name]["sources"] != names or any(listed[name][k] != answer[k]
                                                       for k in ("unit", "source_policy", "coverage")):
                self.add("MISLABELLED", "op-metrics-differs-from-series", f"{name}: {listed[name]}", "common")

        if values:
            pivot = rng.choice(sorted(values))
            before, after = rng.randint(1, 30), rng.randint(1, 30)
            answer = home.trend(op="compare", metric=metric, pivot=str(pivot), before_days=before, after_days=after)
            for side, low, high in (("before", pivot - before * DAY, pivot - DAY),
                                    ("after", pivot, pivot + (after - 1) * DAY)):
                inside = [(day, values[day]) for day in sorted(values) if low <= day <= high]
                got = answer.get(side) or {}
                right = [mean(v for _, v in inside), median(v for _, v in inside), inside[0][1], inside[-1][1],
                         slope(inside)] if inside else [None] * 5
                seen = [got.get(key) for key in ("mean", "median", "first_value", "last_value", "weekly_slope")]
                if got.get("n_days") != len(inside) or any(
                        (a is None) != (b is None) or a is not None and not close(a, b, abs_=1e-5)
                        for a, b in zip(right, seen)):
                    self.add("SILENT_WRONG", "wrong-compare", f"{metric} {side} {pivot} {before}/{after}: {seen} for "
                                                              f"{right}", "common")
        self.check_op(daily)

    def check_op(self, daily):
        today = self.home.today
        answer = self.home.trend(op="check")
        limits = {"resting_heart_rate": 10, "sleep_hours": 5, "weight": 2, "steps": .4}
        fired = {item["metric"] for item in answer.get("signals", ())}
        for item in answer.get("checked", ()):
            name = item["metric"]
            values = {day: p["value"] for day, p in daily.get(name, (None, {}))[1].items()}
            last = today - DAY if name == "steps" else today
            recent = [values[d] for d in values if last - 2 * DAY <= d <= last]
            earlier = [values[d] for d in values if today - 30 * DAY <= d < last - 2 * DAY]
            if name == "steps" and len(recent) == 3:
                ended = [self.day_ended(d, daily[name][1][d]) for d in values if last - 2 * DAY <= d <= last]
                if today not in values or not all(later for later, _ in ended):
                    recent = []
                elif item["recent"] is not None and not all(whole for _, whole in ended):
                    self.add("SILENT_WRONG", "unfinished-day-in-the-steps-average", f"{name}: {item}", "common")
            if name == "weight":
                earlier = [values[d] for d in values if today - 9 * DAY <= d <= today - 7 * DAY]
                now = mean(recent) if len(recent) >= 2 else None
                base = mean(earlier) if len(earlier) >= 2 else None
                alarm = now is not None and base is not None and abs(now - base) > 2
            else:
                now = mean(recent) if len(recent) == 3 else None
                base = mean(earlier) if earlier and now is not None else None
                enough = now is not None and len(earlier) >= 7
                alarm = (now is not None and now < 5 if name == "sleep_hours" else
                         enough and now - base > 10 if name == "resting_heart_rate" else enough and now < .4 * base)
            if any((a is None) != (b is None) or a is not None and not close(a, b)
                   for a, b in ((now, item["recent"]), (base, item["baseline"]))) or alarm != (name in fired):
                self.add("SILENT_WRONG", "wrong-check", f"{name}: {item} for {now} {base} {alarm}", "common")
            assert item["threshold"] == limits[name]


def slope(points):
    if len(points) < 2:
        return None
    xs, ys = [day.toordinal() for day, _ in points], [value for _, value in points]
    mx, my = mean(xs), mean(ys)
    return 7 * sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)


def check(seed):
    person = Person(seed)
    rng = person.rng
    from caduceus.core import db
    from caduceus.health import oura, oura_auth, oura_ext

    saved = oura_auth.status, oura.OuraClient, oura_ext.start_extension, db.connect, db.apply_schema

    def quick(path):  # as db.connect, but a throwaway database needs no flush to the disk
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.executescript("PRAGMA synchronous=OFF; PRAGMA journal_mode=MEMORY; PRAGMA foreign_keys=ON;")
        return conn

    def once(conn, kind):  # the same CREATE IF NOT EXISTS scripts on every open: run them on a new file only
        if not conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
            saved[4](conn, kind)

    db.connect, db.apply_schema = quick, once
    with Home(today=person.syncs[0]) as home:
        run = Run(person, home)
        run.connect()
        imports = {}
        if person.mixed:
            for kind in rng.sample(("apple", "hae", "oura"), rng.randint(1, 2)):
                for number in rng.sample(range(len(person.syncs)), rng.choice((1, 1, 2))):  # exported again later
                    imports.setdefault(number, []).append(kind)
            oura_auth.status = lambda *_a, **_k: {"connected": True, "needs_reconnect": False, "scopes": ()}
            oura.OuraClient, oura_ext.start_extension = OuraStub, lambda *_a, **_k: None
        try:
            for number, now in enumerate(person.syncs):
                home.freeze(now)
                if person.lower_backfill and number == 2:
                    home.ctx.config["phone_backfill_days"] = person.lower_backfill
                for kind in imports.get(number, ()):
                    later = range(number + 1, len(person.syncs))
                    load(run, kind, now, not any(kind in imports.get(n, ()) for n in later))
                for tool in person.tools:
                    if tool is not person.tools[0] and tool.devices[0].first > now:
                        continue
                    run.sync(tool, now, person.fails.get(number) if tool is person.tools[0] else None)
            for tool in person.tools:
                if tool.now is None:
                    run.sync(tool, person.syncs[-1])
            metrics = ["sleep_hours", *(WIRE[name][0] for name in person.metrics)]
            daily = run.compare_days(metrics, person.preference)
            run.summaries(daily)
            if rng.random() < .15:  # another order in the settings applies to what is already stored
                person.preference = home.ctx.config["source_preference"] = person.pick_preference()
                run.compare_days(metrics, person.preference)
            elif rng.random() < .15:
                if not any(run.failed_last.values()):
                    for tool in person.tools:
                        run.sync(tool, person.syncs[-1])
                    for metric, (_, points) in daily.items():
                        again = run.series(metric)[1]
                        if set(again) != set(points) or any(not close(again[d]["value"], points[d]["value"])
                                                            for d in points):
                            run.add("UNSTABLE", "same-sync-twice-differs", metric, "common")
            if len(run.loaded) > 1 and not any("oura" in kinds for kinds in imports.values()):
                import_order(run, metrics)
        finally:
            oura_auth.status, oura.OuraClient, oura_ext.start_extension, db.connect, db.apply_schema = saved
    return list(run.found.values())


def import_order(run, metrics):
    """The same files in two orders into two new vaults: different kinds of file must not depend on the order."""
    person, kinds = run.person, {name for name, _ in run.loaded}
    if len(kinds) < 2:
        return
    answers = []
    for files in (run.loaded, sorted(run.loaded, key=lambda item: item[0], reverse=run.loaded[0][0] == "apple.xml")):
        with Home(config={"source_preference": person.preference}, today=person.syncs[-1]) as home:
            for name, body in files:
                home.capture(op="import", path=str(home.write(name, body)))
            answers.append([home.trend(op="series", metric=metric, bucket="day").get("points") for metric in metrics])
    if json.dumps(answers[0]) != json.dumps(answers[1]):
        run.add("UNSTABLE", "file-order-changes-the-answer", json.dumps(answers), "common")


def load(run, kind, now, final):
    person, home = run.person, run.home
    first = max(person.start, now - timedelta(days=person.rng.randint(3, 25)))
    if kind == "oura":
        first = max(person.start, person.syncs[0] - timedelta(days=person.seed % 20))
        OuraStub.person, OuraStub.now, OuraStub.first = person, now, first
        reply = home.capture(op="sync", source="oura")
        oura_store(person, now, first, run.files)
    else:
        hour = person.rng.choice((10, 12, 15, 23))
        nap = kind == "apple" and final and person.rng.random() < .15
        if nap:
            person.faults.append("nap_before_export")
        name, body = kind + (".xml" if kind == "apple" else ".json"), (
            apple_file(person, first, now, hour, run.files, nap) if kind == "apple" else
            hae_file(person, first, now, hour, run.files))
        run.loaded.append((name, body))
        reply = home.capture(op="import", path=str(home.write(name, body)))
    if reply.get("status") != "succeeded":
        run.add("CRASH", kind + "-import-did-not-succeed", json.dumps(reply), "common")
